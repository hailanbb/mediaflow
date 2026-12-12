"""订阅治理专属：统一三阶段数据采集流水线（MoviePilot + CD2 实盘 + 站点补缺资源）与一键批量补缺/退订服务。

设计原则：
- 严格零侵入既有 `download_service.py` 的剧季状态机与 `SeasonRecord` 流程，仅复用其作为单一事实来源的
  站点规则解析、作品身份/年份别名核验、MediaInfo 校验回填、做种档位、同档省容量与散集/整季/电影选种纯函数；
- 统一采集闭环：
  1. 阶段 1/3：拉取 MoviePilot 最新订阅并融合本地 TMDB/初检缓存；
  2. 阶段 2/3：全盘扫描 CD2 源目录与归档目录实盘库存，生成全分类诊断快照；
  3. 阶段 3/3：自动对「部分已下·断更（剧集）」与「往年老片死种（电影）」并发搜寻 PT 站点可补缺资源，
     实时写回持久化快照，供分类页直接展示并一键执行「批量补缺下载」或「批量取消订阅」；
- 进入「订阅清理」视图时仅秒读持久化快照（cached_only=True），绝不自动触发耗时远程请求。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.moviepilot import (
    subscription_season as _subscription_season,
    MoviePilotClient,
    is_valid_download_payload,
)
from app.clients.tmdb import TMDBClient
from app.config import get_settings
from app.core.subscription_cleaner import diagnose_subscription, evaluate_subscriptions
from app.models.metadata_cache import MetadataCache
from app.models.operation import OperationLog
from app.services.download_service import (
    _candidate_seeders,
    _dedup_evaluations,
    _evaluate_raw_candidates,
    _format_bytes,
    _pick_best_season_pack,
    _plan_standalone_downloads,
    ensure_candidate_media_info,
    fetch_mp_media_context,
    resolve_category_gap_fill_sites,
    select_best_movie_candidate,
)
from app.services.gap_fill_tracker import sanitize_text_no_secrets
from app.services.subscription_cd2_index import (
    build_cd2_subscription_inventory,
    enrich_subscriptions_with_cd2_and_cache,
)

log = logging.getLogger("mediaflow.subscription_governance")

UNIFIED_RESOURCE_CACHE_KEY = "sub_resource_audit_cache_v1"
UNIFIED_SNAPSHOT_CACHE_KEY = "sub_unified_snapshot_v1"

# 进程级内存缓存与任务状态
_memory_resource_cache: dict[str, dict[str, Any]] | None = None
_memory_unified_snapshot: dict[str, Any] | None = None

_unified_query_state: dict[str, Any] = {
    "job_id": "",
    "media_type": "all",
    "status": "idle",        # idle | running | completed | stopped | failed
    "stage": "",             # mp_fetch | cd2_scan | resource_search | done
    "stage_label": "尚未执行查询",
    "progress_pct": 0,
    "message": "请点击「查询最新订阅数据」获取 MoviePilot、CD2 实盘与站点可补缺资源",
    "data_ready": False,
    "aborted": False,
    "resource_total": 0,
    "resource_processed": 0,
    "resource_downloadable": 0,
    "resource_no_source": 0,
    "queried_at": None,
    "snapshot_version": 0,
}
_unified_query_task: asyncio.Task | None = None

# 所有批量执行操作（批量取消订阅 / 批量补缺下载 / 批量变更状态）的统一实时进度跟踪器
_batch_action_state: dict[str, Any] = {
    "action_id": "",
    "action_type": "",     # "unsubscribe" | "gap_fill_push" | "status_update"
    "action_label": "",
    "status": "idle",      # "idle" | "running" | "completed" | "failed"
    "total": 0,
    "processed": 0,
    "success_count": 0,
    "fail_count": 0,
    "progress_pct": 0,
    "current_title": "",
    "message": "",
    "updated_at": None,
}


def update_batch_action_progress(
    *,
    action_type: str | None = None,
    action_label: str | None = None,
    status: str | None = None,
    total: int | None = None,
    processed: int | None = None,
    success_count: int | None = None,
    fail_count: int | None = None,
    progress_pct: int | None = None,
    current_title: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    if action_type is not None:
        _batch_action_state["action_type"] = action_type
    if action_label is not None:
        _batch_action_state["action_label"] = action_label
    if status is not None:
        if status == "running" and _batch_action_state.get("status") != "running":
            _batch_action_state["action_id"] = f"ba-{uuid.uuid4().hex[:8]}"
        _batch_action_state["status"] = status
    if total is not None:
        _batch_action_state["total"] = total
    if processed is not None:
        _batch_action_state["processed"] = processed
    if success_count is not None:
        _batch_action_state["success_count"] = success_count
    if fail_count is not None:
        _batch_action_state["fail_count"] = fail_count
    eff_total = _batch_action_state.get("total") or 0
    if progress_pct is not None:
        _batch_action_state["progress_pct"] = max(0, min(100, int(progress_pct)))
    elif eff_total > 0 and processed is not None:
        raw_pct = int(100 * processed / max(1, eff_total))
        _batch_action_state["progress_pct"] = 100 if _batch_action_state.get("status") == "completed" else min(99, max(0, raw_pct))
    if current_title is not None:
        _batch_action_state["current_title"] = current_title
    if message is not None:
        _batch_action_state["message"] = message
    _batch_action_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return dict(_batch_action_state)


def get_batch_action_status() -> dict[str, Any]:
    return dict(_batch_action_state)

# 兼容保留：独立批量审计任务仓库
_audit_jobs: dict[str, dict[str, Any]] = {}
_audit_tasks: dict[str, asyncio.Task] = {}
_MAX_AUDIT_JOBS = 10


def _prune_old_audits() -> None:
    if len(_audit_jobs) <= _MAX_AUDIT_JOBS:
        return
    ordered = sorted(_audit_jobs.items(), key=lambda kv: kv[1].get("created_at", ""))
    for aid, _ in ordered[:-_MAX_AUDIT_JOBS]:
        t = _audit_tasks.get(aid)
        if t is None or t.done():
            _audit_jobs.pop(aid, None)
            _audit_tasks.pop(aid, None)


def _resource_cache_keys_for_sub(
    *,
    sub_id: int | str | None,
    media_type: str | None,
    tmdb_id: int | str | None,
    season: int | None,
) -> list[str]:
    keys: list[str] = []
    if sub_id is not None and str(sub_id).strip():
        keys.append(f"id:{str(sub_id).strip()}")
    tid = str(tmdb_id or "").strip()
    if tid and tid != "None":
        mt = (media_type or "tv").strip().lower()
        sn = _subscription_season(season) if mt == "tv" else 0
        keys.append(f"tmdb:{mt}:{tid}:{sn}")
    return keys


def _has_valid_download_payloads(entry: dict[str, Any] | None) -> bool:
    """校验可下载缓存条目是否携带非空 media_info 与 torrent_info（复用 MoviePilot 入口校验契约）。"""
    if not isinstance(entry, dict):
        return False
    payloads = entry.get("_selected_payloads")
    if not isinstance(payloads, list) or not payloads:
        return False
    return all(
        isinstance(p, dict) and is_valid_download_payload(p.get("media_info"), p.get("torrent_info"))
        for p in payloads
    )


def _sanitize_poisoned_resource_cache(cache_data: dict[str, Any]) -> bool:
    """自愈清理历史缺少 media_info 的脏 downloadable 缓存，避免 UI 误显示异片资源及触发 500。"""
    changed = False
    for k, v in list(cache_data.items()):
        if not isinstance(v, dict):
            continue
        status = v.get("audit_status")
        reason = str(v.get("reason") or "")
        legacy_error = status == "no_resource" and ("media_info 为空" in reason or reason.startswith("旧缓存缺少"))
        if legacy_error or (status == "downloadable" and not _has_valid_download_payloads(v)):
            clean_v = dict(v)
            clean_v["audit_status"] = "unchecked"
            clean_v["selected_torrents"] = []
            clean_v["_selected_payloads"] = []
            clean_v["plan_summary"] = ""
            clean_v["reason"] = "旧缓存缺少有效的 TMDB/媒体识别信息（防止误下同名异片），请重新查询核验"
            cache_data[k] = clean_v
            changed = True
    return changed


async def load_resource_audit_cache(db: AsyncSession) -> dict[str, dict[str, Any]]:
    """从 SQLite metadata_cache 加载已搜寻过的站点补缺资源缓存。"""
    global _memory_resource_cache
    if _memory_resource_cache is not None:
        return _memory_resource_cache
    try:
        row = (
            await db.execute(
                select(MetadataCache).where(MetadataCache.cache_key == UNIFIED_RESOURCE_CACHE_KEY)
            )
        ).scalar_one_or_none()
        if row and row.payload_json:
            parsed = json.loads(row.payload_json)
            if isinstance(parsed, dict):
                if _sanitize_poisoned_resource_cache(parsed):
                    try:
                        row.payload_json = json.dumps(parsed, ensure_ascii=False)
                        await db.commit()
                    except Exception:
                        await db.rollback()
                _memory_resource_cache = parsed
                return _memory_resource_cache
    except Exception as exc:
        log.warning("加载订阅站点资源缓存失败: %s", exc)
    _memory_resource_cache = {}
    return _memory_resource_cache


async def save_resource_audit_cache(db: AsyncSession, cache_data: dict[str, dict[str, Any]]) -> None:
    """持久化站点补缺资源缓存至 metadata_cache。"""
    global _memory_resource_cache
    _memory_resource_cache = cache_data
    try:
        payload_str = json.dumps(cache_data, ensure_ascii=False)
        row = (
            await db.execute(
                select(MetadataCache).where(MetadataCache.cache_key == UNIFIED_RESOURCE_CACHE_KEY)
            )
        ).scalar_one_or_none()
        if row:
            row.payload_json = payload_str
            row.verified = True
            row.status = "ok"
            row.updated_at = datetime.now()
        else:
            db.add(
                MetadataCache(
                    cache_key=UNIFIED_RESOURCE_CACHE_KEY,
                    source="sub_resource_audit",
                    media_id="global",
                    season_number=0,
                    payload_json=payload_str,
                    verified=True,
                    status="ok",
                )
            )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.warning("保存订阅站点资源缓存失败: %s", exc)


def _store_item_in_resource_cache(
    cache_data: dict[str, dict[str, Any]],
    res_item: dict[str, Any],
) -> None:
    if not res_item or not res_item.get("id"):
        return
    entry = dict(res_item)
    entry["checked_at"] = entry.get("checked_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    keys = _resource_cache_keys_for_sub(
        sub_id=entry.get("id"),
        media_type=entry.get("media_type"),
        tmdb_id=entry.get("tmdb_id"),
        season=entry.get("season"),
    )
    for k in keys:
        cache_data[k] = entry


RESOURCE_DOWNLOADABLE_CACHE_TTL_SECONDS = 4 * 3600  # 4 小时：防止 PT 站短时效签名直链隔天失效


def _is_downloadable_cache_fresh(
    entry: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    ttl_seconds: int = RESOURCE_DOWNLOADABLE_CACHE_TTL_SECONDS,
) -> bool:
    """判断 downloadable 种子缓存是否仍在有效期内（防止短时效签名链接过期）。"""
    if not isinstance(entry, dict):
        return False
    checked_raw = str(entry.get("checked_at") or "").strip()
    if not checked_raw:
        return False
    try:
        checked_dt = datetime.strptime(checked_raw[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    cur = now or datetime.now()
    age = (cur - checked_dt).total_seconds()
    return 0 <= age <= ttl_seconds


def _lookup_item_in_resource_cache(
    cache_data: dict[str, dict[str, Any]],
    *,
    sub_id: int | str | None,
    media_type: str | None,
    tmdb_id: int | str | None,
    season: int | None,
) -> dict[str, Any] | None:
    expected = _resource_cache_keys_for_sub(
        sub_id=sub_id, media_type=media_type, tmdb_id=tmdb_id, season=season
    )
    for key in expected:
        hit = cache_data.get(key)
        if not isinstance(hit, dict) or (media_type and hit.get("media_type") != media_type):
            continue
        identity = _resource_cache_keys_for_sub(
            sub_id=hit.get("id"), media_type=hit.get("media_type"),
            tmdb_id=hit.get("tmdb_id"), season=hit.get("season"),
        )
        if media_type == "tv" and not _subscription_season(season) and hit.get("audit_status") in ("no_resource", "downloadable"):
            continue
        if not all(part in identity for part in expected):
            continue
        if media_type and not tmdb_id and hit.get("tmdb_id"):
            continue
        if hit.get("audit_status") in ("no_resource", "downloadable") and not _is_downloadable_cache_fresh(hit):
            return {**hit, "audit_status": "unchecked", "selected_torrents": [], "_selected_payloads": [],
                    "plan_summary": "", "reason": "资源核验已过期，请重新查询所选站点"}
        return hit
    return None


async def load_unified_snapshot(db: AsyncSession) -> dict[str, Any] | None:
    """加载上次统一查询生成的完整订阅快照。"""
    global _memory_unified_snapshot
    if _memory_unified_snapshot is not None:
        return _memory_unified_snapshot
    try:
        row = (
            await db.execute(
                select(MetadataCache).where(MetadataCache.cache_key == UNIFIED_SNAPSHOT_CACHE_KEY)
            )
        ).scalar_one_or_none()
        if row and row.payload_json:
            parsed = json.loads(row.payload_json)
            if isinstance(parsed, dict) and isinstance(parsed.get("subscriptions"), list):
                _memory_unified_snapshot = parsed
                if parsed.get("queried_at") and not _unified_query_state.get("queried_at"):
                    _unified_query_state["queried_at"] = parsed["queried_at"]
                    _unified_query_state["data_ready"] = True
                return _memory_unified_snapshot
    except Exception as exc:
        log.warning("加载统一订阅快照失败: %s", exc)
    return None


async def save_unified_snapshot(db: AsyncSession, snapshot: dict[str, Any], *, strict: bool = False) -> None:
    """保存统一查询生成的完整订阅快照至 SQLite。"""
    global _memory_unified_snapshot
    _memory_unified_snapshot = snapshot
    try:
        payload_str = json.dumps(snapshot, ensure_ascii=False)
        row = (
            await db.execute(
                select(MetadataCache).where(MetadataCache.cache_key == UNIFIED_SNAPSHOT_CACHE_KEY)
            )
        ).scalar_one_or_none()
        if row:
            row.payload_json = payload_str
            row.verified = True
            row.status = "ok"
            row.updated_at = datetime.now()
        else:
            db.add(
                MetadataCache(
                    cache_key=UNIFIED_SNAPSHOT_CACHE_KEY,
                    source="sub_unified_snapshot",
                    media_id="global",
                    season_number=0,
                    payload_json=payload_str,
                    verified=True,
                    status="ok",
                )
            )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.warning("保存统一订阅快照失败: %s", exc)
        _memory_unified_snapshot = None
        if strict:
            raise


def _recalculate_snapshot_stats(items: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """根据标准化订阅条目列表重新计算 overall / tv / movie 统计指标。"""
    tv_items = [x for x in items if x.get("media_type") == "tv"]
    mov_items = [x for x in items if x.get("media_type") == "movie"]

    tv_stats = {
        "total": len(tv_items),
        "high": sum(1 for x in tv_items if x.get("clean_confidence") == "high"),
        "medium": sum(1 for x in tv_items if x.get("clean_confidence") == "medium"),
        "protected": sum(1 for x in tv_items if x.get("clean_confidence") == "low"),
        "clean_eligible": sum(1 for x in tv_items if x.get("clean_eligible")),
        "short_tv_stalled": sum(1 for x in tv_items if x.get("clean_rule") == "short_tv_stalled"),
        "partial_stalled": sum(1 for x in tv_items if x.get("clean_rule") == "stalled"),
        "never_downloaded": sum(1 for x in tv_items if x.get("clean_rule") == "zombie"),
        "low_quality": sum(1 for x in tv_items if x.get("is_low_quality")),
        "low_quality_cleanable": sum(
            1 for x in tv_items if x.get("is_low_quality") and x.get("clean_eligible")
        ),
        "gap_fill_candidates": sum(1 for x in tv_items if x.get("can_gap_fill")),
        "partial_stalled_downloadable": sum(
            1
            for x in tv_items
            if x.get("clean_rule") == "stalled" and x.get("resource_status") == "downloadable"
        ),
        "partial_stalled_no_resource": sum(
            1
            for x in tv_items
            if x.get("clean_rule") == "stalled"
            and x.get("resource_status") == "no_resource"
        ),
        "partial_stalled_checked": sum(
            1
            for x in tv_items
            if x.get("clean_rule") == "stalled"
            and x.get("resource_status") not in (None, "", "unchecked")
        ),
        "active_partial_gap": sum(
            1
            for x in tv_items
            if x.get("clean_confidence") == "low"
            and (x.get("current_episodes") or 0) > 0
            and ((x.get("lack_episodes") or 0) > 0 or x.get("lack_episodes") is None)
        ),
        "active_downloadable": sum(
            1
            for x in tv_items
            if x.get("clean_confidence") == "low"
            and x.get("resource_status") == "downloadable"
        ),
        "active_checked": sum(
            1
            for x in tv_items
            if x.get("clean_confidence") == "low"
            and x.get("resource_status") not in (None, "", "unchecked")
        ),
    }

    movie_stats = {
        "total": len(mov_items),
        "high": sum(1 for x in mov_items if x.get("clean_confidence") == "high"),
        "medium": sum(1 for x in mov_items if x.get("clean_confidence") == "medium"),
        "protected": sum(1 for x in mov_items if x.get("clean_confidence") == "low"),
        "clean_eligible": sum(1 for x in mov_items if x.get("clean_eligible")),
        "upcoming_protected": sum(1 for x in mov_items if x.get("clean_rule") == "upcoming_protect"),
        "douban_stale": sum(1 for x in mov_items if x.get("clean_rule") == "douban_stale"),
        "old_zombie": sum(1 for x in mov_items if x.get("clean_rule") in ("zombie", "douban_stale")),
        "low_quality": sum(1 for x in mov_items if x.get("is_low_quality")),
        "low_quality_cleanable": sum(
            1 for x in mov_items if x.get("is_low_quality") and x.get("clean_eligible")
        ),
        "gap_fill_candidates": sum(1 for x in mov_items if x.get("can_gap_fill")),
        "old_zombie_downloadable": sum(
            1
            for x in mov_items
            if x.get("clean_rule") in ("zombie", "douban_stale")
            and x.get("resource_status") == "downloadable"
        ),
        "old_zombie_no_resource": sum(
            1
            for x in mov_items
            if x.get("clean_rule") in ("zombie", "douban_stale")
            and x.get("resource_status") == "no_resource"
        ),
        "old_zombie_checked": sum(
            1
            for x in mov_items
            if x.get("clean_rule") in ("zombie", "douban_stale")
            and x.get("resource_status") not in (None, "", "unchecked")
        ),
    }

    overall = {
        "total": len(items),
        "high": tv_stats["high"] + movie_stats["high"],
        "medium": tv_stats["medium"] + movie_stats["medium"],
        "protected": tv_stats["protected"] + movie_stats["protected"],
        "clean_eligible": tv_stats["clean_eligible"] + movie_stats["clean_eligible"],
    }
    return overall, tv_stats, movie_stats


async def assemble_subscriptions_payload(
    db: AsyncSession,
    raw_subs: list[dict[str, Any]],
    *,
    save_as_snapshot: bool = True,
    queried_at: str | None = None,
) -> dict[str, Any]:
    """将原始 MP 订阅与 CD2 实盘快照、TMDB 缓存及已搜寻的站点资源缓存融合，生成标准化响应。"""
    enriched_subs, cd2_meta = await enrich_subscriptions_with_cd2_and_cache(db, raw_subs)
    eval_result = evaluate_subscriptions(enriched_subs)
    res_cache = await load_resource_audit_cache(db)

    items_out: list[dict[str, Any]] = []
    for s, diag in zip(enriched_subs, eval_result["items"]):
        tid = s.get("tmdbid") or s.get("tmdb_id")
        cached_res = _lookup_item_in_resource_cache(
            res_cache,
            sub_id=diag.sub_id,
            media_type=diag.media_type,
            tmdb_id=tid,
            season=diag.season,
        )
        res_status = cached_res.get("audit_status") if cached_res else "unchecked"
        res_torrents = cached_res.get("selected_torrents") or [] if cached_res else []
        res_summary = (
            (cached_res.get("plan_summary") or cached_res.get("reason") or "")
            if cached_res
            else ""
        )
        res_reason = (cached_res.get("reason") or "") if cached_res else ""
        res_missing = (cached_res.get("missing_episodes") or []) if cached_res else []
        res_checked_at = cached_res.get("checked_at") if cached_res else None

        items_out.append({
            "id": diag.sub_id,
            "name": diag.name,
            "year": diag.year,
            "media_type": diag.media_type,
            "season": diag.season,
            "total_episodes": diag.total_episodes,
            "current_episodes": diag.completed_episodes,
            "lack_episodes": diag.lack_episodes,
            "state": diag.state,
            "username": diag.username,
            "tmdb_id": tid,
            "poster": s.get("backdrop") or s.get("poster") or "",
            # 智能清理决策字段
            "clean_eligible": diag.clean_eligible,
            "clean_confidence": diag.clean_confidence,
            "clean_rule": diag.clean_rule,
            "clean_rule_name": diag.clean_rule_name,
            "clean_reason": diag.clean_reason,
            "days_inactive": diag.days_inactive,
            "created_days_ago": diag.created_days_ago,
            "is_protected": diag.is_protected,
            "is_short_tv": diag.is_short_tv,
            "short_drama_reason": diag.short_drama_reason,
            "is_douban_sync": diag.is_douban_sync,
            "release_stage": diag.release_stage,
            "in_library_status": diag.in_library_status,
            "version_target_satisfied": diag.version_target_satisfied,
            # v2.5.63+ 扩展维度：停滞分桶、异常特征、CD2 实盘真相
            "stalled_kind": diag.stalled_kind,
            "can_gap_fill": diag.can_gap_fill,
            "is_low_quality": diag.is_low_quality,
            "low_quality_flags": diag.low_quality_flags,
            "low_quality_reasons": diag.low_quality_reasons,
            "data_source": diag.data_source,
            "cd2_verified": diag.cd2_verified,
            "cd2_in_library": diag.cd2_in_library,
            "cd2_source_episodes": diag.cd2_source_episodes,
            "cd2_archive_episodes": diag.cd2_archive_episodes,
            "cd2_total_episodes": diag.cd2_total_episodes,
            "cd2_video_file_count": s.get("cd2_video_file_count"),
            "cd2_paths": diag.cd2_paths,
            "mp_completed_episodes": diag.mp_completed_episodes,
            # v2.5.64 统一站点资源搜寻结果字段
            "resource_status": res_status,
            "resource_plan_summary": res_summary,
            "resource_reason": res_reason,
            "resource_torrents": res_torrents,
            "resource_missing_episodes": res_missing,
            "resource_checked_at": res_checked_at,
        })

    overall, tv_stats, movie_stats = _recalculate_snapshot_stats(items_out)
    q_time = queried_at or _unified_query_state.get("queried_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    snapshot = {
        "has_snapshot": True,
        "queried_at": q_time,
        "overall": overall,
        "tv": tv_stats,
        "movie": movie_stats,
        "cd2_meta": cd2_meta,
        "unified_query": get_unified_query_status(),
        "total": overall["total"],
        "high_confidence_count": overall["high"],
        "medium_confidence_count": overall["medium"],
        "protected_count": overall["protected"],
        "clean_eligible_total": overall["clean_eligible"],
        "subscriptions": items_out,
    }
    if save_as_snapshot:
        await save_unified_snapshot(db, snapshot)
    return snapshot


async def get_cached_or_empty_subscriptions_payload(
    db: AsyncSession,
    media_type: str | None = None,
) -> dict[str, Any]:
    """仅读取本地持久化快照（进入订阅清理页面时调用，绝不触发外部请求）。"""
    snap = await load_unified_snapshot(db)
    if not snap:
        empty_stats = {
            "total": 0,
            "high": 0,
            "medium": 0,
            "protected": 0,
            "clean_eligible": 0,
            "short_tv_stalled": 0,
            "partial_stalled": 0,
            "never_downloaded": 0,
            "low_quality": 0,
            "low_quality_cleanable": 0,
            "gap_fill_candidates": 0,
            "partial_stalled_downloadable": 0,
            "partial_stalled_no_resource": 0,
            "partial_stalled_checked": 0,
            "active_partial_gap": 0,
            "active_downloadable": 0,
            "active_checked": 0,
            "upcoming_protected": 0,
            "douban_stale": 0,
            "old_zombie": 0,
            "old_zombie_downloadable": 0,
            "old_zombie_no_resource": 0,
            "old_zombie_checked": 0,
        }
        return {
            "has_snapshot": False,
            "queried_at": None,
            "overall": {"total": 0, "high": 0, "medium": 0, "protected": 0, "clean_eligible": 0},
            "tv": dict(empty_stats),
            "movie": dict(empty_stats),
            "cd2_meta": {"cd2_synced": False, "cd2_synced_at": None},
            "unified_query": get_unified_query_status(),
            "total": 0,
            "high_confidence_count": 0,
            "medium_confidence_count": 0,
            "protected_count": 0,
            "clean_eligible_total": 0,
            "subscriptions": [],
        }

    # 将最新的站点资源缓存实时叠加到快照条目上
    res_cache = await load_resource_audit_cache(db)
    all_items = [dict(item) for item in snap.get("subscriptions") or []]
    for item in all_items:
        cached_res = _lookup_item_in_resource_cache(
            res_cache,
            sub_id=item.get("id"),
            media_type=item.get("media_type"),
            tmdb_id=item.get("tmdb_id"),
            season=item.get("season"),
        )
        cached_res = cached_res or {}
        item["resource_status"] = cached_res.get("audit_status") or "unchecked"
        item["resource_plan_summary"] = cached_res.get("plan_summary") or cached_res.get("reason") or ""
        item["resource_reason"] = cached_res.get("reason") or ""
        item["resource_torrents"] = cached_res.get("selected_torrents") or []
        item["resource_missing_episodes"] = cached_res.get("missing_episodes") or []
        item["resource_checked_at"] = cached_res.get("checked_at")

    overall, tv_stats, movie_stats = _recalculate_snapshot_stats(all_items)
    filtered_items = (
        [x for x in all_items if x.get("media_type") == media_type]
        if media_type
        else all_items
    )
    out = dict(snap)
    out["has_snapshot"] = True
    out["overall"] = overall
    out["tv"] = tv_stats
    out["movie"] = movie_stats
    out["unified_query"] = get_unified_query_status()
    out["total"] = overall["total"]
    out["high_confidence_count"] = overall["high"]
    out["medium_confidence_count"] = overall["medium"]
    out["protected_count"] = overall["protected"]
    out["clean_eligible_total"] = overall["clean_eligible"]
    out["subscriptions"] = filtered_items
    return out


async def mutate_unified_snapshot_on_delete(db: AsyncSession, deleted_ids: list[int]) -> None:
    """退订完成后立即从本地持久化快照中移除对应条目并重算分类统计，无需重新全量请求外部系统。"""
    if not deleted_ids:
        return
    snap = await load_unified_snapshot(db)
    if not snap or not isinstance(snap.get("subscriptions"), list):
        return
    del_set = {int(x) for x in deleted_ids if str(x).isdigit()}
    remaining = [x for x in snap["subscriptions"] if int(x.get("id") or 0) not in del_set]
    overall, tv_stats, movie_stats = _recalculate_snapshot_stats(remaining)
    snap["subscriptions"] = remaining
    snap["overall"] = overall
    snap["tv"] = tv_stats
    snap["movie"] = movie_stats
    snap["total"] = overall["total"]
    snap["high_confidence_count"] = overall["high"]
    snap["medium_confidence_count"] = overall["medium"]
    snap["protected_count"] = overall["protected"]
    snap["clean_eligible_total"] = overall["clean_eligible"]
    await save_unified_snapshot(db, snap, strict=True)


async def mutate_unified_snapshot_on_state_change(
    db: AsyncSession, sub_ids: list[int], new_state: str
) -> None:
    """暂停/恢复状态变更后立即同步更新本地持久化快照。"""
    if not sub_ids:
        return
    snap = await load_unified_snapshot(db)
    if not snap or not isinstance(snap.get("subscriptions"), list):
        return
    id_set = {int(x) for x in sub_ids if str(x).isdigit()}
    for item in snap["subscriptions"]:
        if int(item.get("id") or 0) in id_set:
            item["state"] = new_state
    await save_unified_snapshot(db, snap, strict=True)


def _is_anime_subscription(sub: dict[str, Any]) -> bool:
    """判断订阅作品是否应走「动漫」补缺站点规则。"""
    paths = sub.get("cd2_paths") or []
    if any("/动漫/" in str(p) for p in paths):
        return True
    genres = sub.get("tmdb_genre_ids") or sub.get("genre_ids") or []
    for g in genres:
        try:
            if int(g) == 16:
                return True
        except (TypeError, ValueError):
            pass
    return False


# 兼容测试与历史外部引用，电影选种与身份/年份/别名校验已统一收敛至 download_service.py
_select_best_movie_candidate = select_best_movie_candidate


async def _search_subscription_resources_with_fallback(
    mp: Any,
    *,
    tid_num: int,
    name: str,
    media_type: str,
    type_name: str,
    season: int | None = None,
    initial_year: str = "",
    search_kwargs: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any], list[str], str]:
    """统一执行「TMDB 精确检索 -> 无果时拉取 MP 媒体别名/年份并关键词回退检索」两阶段检索。"""
    kwargs = dict(search_kwargs or {})
    if season is not None:
        kwargs["season"] = season

    raw = await mp.search_resources(
        tmdb_id=tid_num,
        title=name,
        media_type=media_type,
        **kwargs,
    )
    mp_media: dict[str, Any] = {}
    keyword_fallback = False
    eff_year = str(initial_year or "").strip()
    expected_titles: list[str] = [name] if name else []

    if not raw and name:
        keyword_fallback = True
        mp_media, mp_aliases, mp_year = await fetch_mp_media_context(
            mp, tid_num, type_name=type_name
        )
        if not (eff_year.isdigit() and len(eff_year) == 4) and mp_year:
            eff_year = mp_year
        for av in mp_aliases:
            if av and av not in expected_titles:
                expected_titles.append(av)

        kw_queries = list(
            dict.fromkeys(
                q
                for q in (
                    name,
                    str(mp_media.get("original_title") or "").strip(),
                    str(mp_media.get("en_title") or "").strip(),
                )
                if q
            )
        )
        raw_accum: list[dict[str, Any]] = []
        for q_kw in kw_queries[:2]:
            sub_raw = await mp.search_resources(
                title=q_kw,
                media_type=media_type,
                **kwargs,
            )
            if isinstance(sub_raw, list) and sub_raw:
                raw_accum.extend(sub_raw)
        raw = raw_accum

    return (
        list(raw) if isinstance(raw, list) else [],
        keyword_fallback,
        mp_media,
        expected_titles,
        eff_year,
    )


def _is_movie_in_active_downloads(
    active_downloads: list[dict[str, Any]],
    tmdb_id: str,
    title: str,
) -> bool:
    title_cf = (title or "").strip().casefold()
    for dl in active_downloads:
        st = str(dl.get("state") or dl.get("status") or "").lower()
        if st in ("seeding", "uploading", "completed", "finished", "done"):
            continue
        dl_tid = str(dl.get("tmdb_id") or dl.get("tmdbid") or "").strip()
        dl_name = str(dl.get("title") or dl.get("name") or "").casefold()
        if tmdb_id and dl_tid and dl_tid == tmdb_id:
            return True
        if title_cf and len(title_cf) >= 2 and title_cf in dl_name:
            return True
    return False


_ACTIVE_TV_SEASON_RE = re.compile(
    r"(?:^|[^a-z0-9])s0*(\d{1,2})(?:[^0-9]|$)|第\s*0*(\d{1,2})\s*季",
    re.IGNORECASE,
)


def _is_tv_season_in_active_downloads(
    active_downloads: list[dict[str, Any]],
    tmdb_id: str,
    title: str,
    season: int | None,
) -> bool:
    """检查指定剧集与季号是否已在 MoviePilot 活跃下载队列中（忽略已完成/纯做种任务）。"""
    title_cf = (title or "").strip().casefold()
    for dl in active_downloads:
        if not isinstance(dl, dict):
            continue
        st = str(dl.get("state") or dl.get("status") or "").lower()
        if st in ("seeding", "uploading", "completed", "finished", "done"):
            continue
        media_obj = (
            dl.get("media")
            if isinstance(dl.get("media"), dict)
            else (dl.get("media_info") if isinstance(dl.get("media_info"), dict) else {})
        )
        dl_tid = str(
            dl.get("tmdb_id")
            or dl.get("tmdbid")
            or media_obj.get("tmdb_id")
            or media_obj.get("tmdbid")
            or ""
        ).strip()
        dl_name = str(dl.get("title") or dl.get("name") or media_obj.get("title") or "").strip()
        dl_name_cf = dl_name.casefold()

        identity_match = False
        if tmdb_id and dl_tid and dl_tid == tmdb_id:
            identity_match = True
        elif not dl_tid and title_cf and len(title_cf) >= 2 and title_cf in dl_name_cf:
            identity_match = True
        if not identity_match:
            continue

        raw_sn = dl.get("season") if dl.get("season") is not None else media_obj.get("season")
        dl_season: int | None = None
        if raw_sn is not None and str(raw_sn).strip().isdigit():
            dl_season = int(str(raw_sn).strip())
        else:
            m_sn = _ACTIVE_TV_SEASON_RE.search(dl_name)
            if m_sn:
                dl_season = int(m_sn.group(1) or m_sn.group(2))
        if dl_season is not None:
            if dl_season == season:
                return True
        elif season == 1:
            return True
    return False


def _sanitize_audit_item_for_response(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


async def _audit_single_subscription_item(
    sub: dict[str, Any],
    *,
    mp: MoviePilotClient,
    tmdb: TMDBClient,
    category_plans: dict[str, dict[str, Any]],
    active_downloads: list[dict[str, Any]] | None,
    sem: asyncio.Semaphore,
    is_aborted_fn,
    min_seeders: int,
    tier_ratio: float,
    min_slack: int,
    min_resolution: str,
    require_chinese: bool,
) -> dict[str, Any]:
    """对单条订阅执行补缺站点搜寻与最优种子决策。"""
    if is_aborted_fn():
        return {}

    diag = diagnose_subscription(sub)
    sid = diag.sub_id
    name = diag.name
    year = diag.year
    tid_str = str(sub.get("tmdbid") or sub.get("tmdb_id") or "").strip()
    tid_num = int(tid_str) if tid_str.isdigit() else 0
    poster = str(sub.get("backdrop") or sub.get("poster") or "")
    is_movie = diag.media_type == "movie"
    season = _subscription_season(diag.season) if not is_movie else None

    base_item: dict[str, Any] = {
        "id": sid,
        "sub_id": sid,
        "name": name,
        "year": year,
        "media_type": diag.media_type,
        "season": season,
        "tmdb_id": tid_num or None,
        "poster": poster,
        "clean_rule": diag.clean_rule,
        "clean_rule_name": diag.clean_rule_name,
        "completed_episodes": diag.completed_episodes,
        "total_episodes": diag.total_episodes,
        "cd2_verified": diag.cd2_verified,
        "data_source": diag.data_source,
        "audit_status": "no_resource",
        "missing_episodes": [],
        "covered_episodes": [],
        "selected_torrents": [],
        "max_seeders_seen": 0,
        "candidate_count": 0,
        "plan_summary": "",
        "reason": "",
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_selected_payloads": [],
    }

    if tid_num <= 0:
        base_item["audit_status"] = "skipped"
        base_item["reason"] = "缺少有效 TMDB ID，无法精准匹配站点资源"
        return base_item

    if not is_movie and not season:
        base_item.update(audit_status="skipped", reason="特别篇或季号待核实，请核对季号与缺集清单")
        return base_item
    if active_downloads is None:
        base_item.update(audit_status="error", reason="活跃下载队列读取失败，请恢复连接后重新查询")
        return base_item
    cat = "anime" if _is_anime_subscription(sub) else "non_anime"
    plan = category_plans.get(cat) or {}
    if not plan.get("ready"):
        base_item.update(audit_status="skipped", reason=plan.get("reason") or "补缺站点尚未就绪，请核对站点设置")
        return base_item
    sites_param = plan.get("sites_param")
    ordered_ids = plan.get("active_ordered_ids") or []
    allowed_site_ids = set(ordered_ids) if ordered_ids else None
    site_priority_map = plan.get("site_priority_map") or {}

    search_kwargs: dict[str, Any] = {"sites": sites_param} if sites_param else {}

    async with sem:
        if is_aborted_fn():
            return {}
        try:
            if is_movie:
                if _is_movie_in_active_downloads(active_downloads, tid_str, name):
                    base_item["audit_status"] = "already_queued"
                    base_item["reason"] = "该电影当前已在 MoviePilot 活跃下载队列中"
                    return base_item

                raw, keyword_fallback, mp_media, expected_titles, eff_year = (
                    await _search_subscription_resources_with_fallback(
                        mp,
                        tid_num=tid_num,
                        name=name,
                        media_type="movie",
                        type_name="电影",
                        initial_year=str(year or ""),
                        search_kwargs=search_kwargs,
                    )
                )
                base_item["candidate_count"] = len(raw)

                best, max_s, rej = select_best_movie_candidate(
                    raw,
                    tmdb_id_num=tid_num,
                    min_seeders=min_seeders,
                    tier_ratio=tier_ratio,
                    min_slack=min_slack,
                    min_resolution=min_resolution,
                    require_chinese=require_chinese,
                    allowed_site_ids=allowed_site_ids,
                    site_priority_map=site_priority_map,
                    expected_year=eff_year,
                    expected_titles=expected_titles,
                    keyword_fallback=keyword_fallback,
                )
                base_item["max_seeders_seen"] = max_s

                if not best:
                    base_item["audit_status"] = "no_resource"
                    if not raw:
                        base_item["reason"] = "本轮查询的站点未找到该电影的种子"
                    else:
                        base_item["reason"] = (
                            f"检索到 {len(raw)} 个原始结果，但无合格资源（最高做种 {max_s}，原因：{' / '.join(rej) or '不满足条件'}）"
                        )
                    return base_item

                cand = best["cand"]
                t_info = cand.get("torrent_info") or {}
                m_info, mp_media = await ensure_candidate_media_info(
                    mp,
                    cand.get("media_info"),
                    tmdb_id_num=tid_num,
                    type_name="电影",
                    cached_mp_media=mp_media,
                    prefer_complete=True,
                )
                if not is_valid_download_payload(m_info, t_info):
                    base_item["audit_status"] = "error"
                    base_item["reason"] = "命中候选种子，但未能获取有效的 MoviePilot 媒体识别信息 (media_info 为空)"
                    return base_item

                base_item["audit_status"] = "downloadable"
                base_item["selected_torrents"] = [{
                    "title": str(t_info.get("title") or name),
                    "site_name": best["site_name"],
                    "seeders": best["seeders"],
                    "size_display": _format_bytes(best["size_bytes"]),
                    "is_season_pack": False,
                    "covered_episodes": [],
                }]
                base_item["plan_summary"] = (
                    f"[{best['site_name']}] 做种 {best['seeders']} · {_format_bytes(best['size_bytes'])}"
                )
                base_item["reason"] = f"命中合格电影资源（做种 {best['seeders']} ≥ 门槛 {min_seeders}）"
                base_item["_selected_payloads"] = [{"media_info": m_info, "torrent_info": t_info}]
                return base_item
            else:
                sn = _subscription_season(season)
                if sn is None:
                    base_item.update(audit_status="unchecked", reason="缺少明确季号，请重新核实订阅")
                    return base_item
                if _is_tv_season_in_active_downloads(active_downloads, tid_str, name, sn):
                    base_item["audit_status"] = "already_queued"
                    base_item["reason"] = f"该剧 S{sn:02d} 当前已在 MoviePilot 活跃下载队列中，已自动跳过防重复推送"
                    return base_item

                total_eps = diag.total_episodes or 0
                is_ongoing_or_active = (
                    diag.clean_rule in ("active", "airing_protect")
                    or bool(sub.get("is_airing"))
                    or (sub.get("season_finished") is False)
                )
                aired_target_eps: list[int] | None = None

                if is_ongoing_or_active or total_eps <= 0 or total_eps == 99:
                    ep_list = None
                    try:
                        s_det = await tmdb.get_season_detail(tid_num, sn)
                        ep_list = s_det.get("episodes") if isinstance(s_det, dict) else None
                    except Exception:
                        ep_list = None

                    if isinstance(ep_list, list) and ep_list:
                        today_str = datetime.now().strftime("%Y-%m-%d")
                        all_ep_nums = [
                            int(e.get("episode_number"))
                            for e in ep_list
                            if isinstance(e, dict) and int(e.get("episode_number") or 0) > 0
                        ]
                        dated_eps = [
                            e for e in ep_list
                            if isinstance(e, dict)
                            and int(e.get("episode_number") or 0) > 0
                            and e.get("air_date")
                        ]
                        if dated_eps:
                            aired = sorted({
                                int(e.get("episode_number"))
                                for e in dated_eps
                                if str(e.get("air_date"))[:10] <= today_str
                            })
                            if is_ongoing_or_active:
                                if not aired:
                                    base_item["audit_status"] = "skipped"
                                    base_item["reason"] = "本季尚未开播（TMDB 分集播期均在未来），暂无需补缺"
                                    return base_item
                                aired_target_eps = aired
                                if total_eps <= 0 or total_eps == 99:
                                    total_eps = max(all_ep_nums) if all_ep_nums else max(aired)
                                    base_item["total_episodes"] = total_eps
                            elif aired and (total_eps <= 0 or total_eps == 99):
                                total_eps = max(aired)
                                base_item["total_episodes"] = total_eps
                        else:
                            if is_ongoing_or_active:
                                yr_ok = str(year or "").isdigit() and int(str(year)) < datetime.now().year
                                if not (yr_ok and total_eps > 0 and total_eps != 99):
                                    base_item["audit_status"] = "skipped"
                                    base_item["reason"] = "TMDB 暂无分集播出日期，为避免误下未播集已暂缓自动搜种"
                                    return base_item
                            elif all_ep_nums and (total_eps <= 0 or total_eps == 99):
                                total_eps = max(all_ep_nums)
                                base_item["total_episodes"] = total_eps
                    elif is_ongoing_or_active:
                        cached_aired = sub.get("tmdb_aired_episodes")
                        if isinstance(cached_aired, list) and cached_aired:
                            aired_target_eps = sorted({int(x) for x in cached_aired if int(x) > 0})
                            if total_eps <= 0 or total_eps == 99:
                                total_eps = max(aired_target_eps)
                                base_item["total_episodes"] = total_eps
                        else:
                            yr_ok = str(year or "").isdigit() and int(str(year)) < datetime.now().year
                            if not (yr_ok and total_eps > 0 and total_eps != 99):
                                base_item["audit_status"] = "skipped"
                                base_item["reason"] = "未能获取分集播期证据，为防误推未播集暂缓补缺（可稍后重试）"
                                return base_item

                if (total_eps <= 0 or total_eps == 99) and not aired_target_eps:
                    base_item["audit_status"] = "skipped"
                    base_item["reason"] = "总集数未知或仍为 99 占位符，无法确定精准缺集号"
                    return base_item

                owned_set = set(diag.cd2_episode_numbers or [])
                if not owned_set and diag.completed_episodes and not diag.cd2_verified:
                    bound_ep = total_eps if (total_eps > 0 and total_eps != 99) else (max(aired_target_eps) if aired_target_eps else diag.completed_episodes)
                    owned_set = set(range(1, min(diag.completed_episodes, bound_ep) + 1))

                if aired_target_eps is not None:
                    missing_eps = [ep for ep in aired_target_eps if ep not in owned_set]
                    base_item["missing_episodes"] = missing_eps
                    if not missing_eps:
                        base_item["audit_status"] = "skipped"
                        base_item["reason"] = f"截至今日已播出的 {len(aired_target_eps)} 集在 CD2 均已收齐（其余集数待播），无需补缺"
                        return base_item
                    if total_eps <= 0 or total_eps == 99:
                        total_eps = max(aired_target_eps)
                else:
                    missing_eps = [ep for ep in range(1, total_eps + 1) if ep not in owned_set]
                    base_item["missing_episodes"] = missing_eps
                    if not missing_eps:
                        base_item["audit_status"] = "skipped"
                        base_item["reason"] = f"本季 1–{total_eps} 集已全部齐备，无需补缺（可直接退订）"
                        return base_item

                raw, tv_keyword_fallback, tv_mp_media, tv_expected_titles, tv_eff_year = (
                    await _search_subscription_resources_with_fallback(
                        mp,
                        tid_num=tid_num,
                        name=name,
                        media_type="tv",
                        type_name="电视剧",
                        season=sn,
                        initial_year=str(year or ""),
                        search_kwargs=search_kwargs,
                    )
                )
                base_item["candidate_count"] = len(raw)
                max_s = max((_candidate_seeders(c) for c in raw), default=0)
                base_item["max_seeders_seen"] = max_s

                st_evals, sp_evals, rej = _evaluate_raw_candidates(
                    raw,
                    tmdb_id_num=tid_num,
                    season_num=sn,
                    total_eps=total_eps,
                    missing_eps=missing_eps,
                    by_period=False,
                    parts_mode=False,
                    part_episode_mapping=None,
                    keyword_fallback=tv_keyword_fallback,
                    min_seeders=min_seeders,
                    min_resolution=min_resolution,
                    require_chinese=require_chinese,
                    allowed_site_ids=allowed_site_ids,
                    site_priority_map=site_priority_map,
                    expected_titles=tv_expected_titles,
                    expected_year=tv_eff_year,
                )
                st_evals = _dedup_evaluations(st_evals)
                sp_evals = _dedup_evaluations(sp_evals)

                standalone_plan, standalone_note = _plan_standalone_downloads(
                    st_evals,
                    missing_eps,
                    tier_ratio=tier_ratio,
                    min_slack=min_slack,
                )
                covered_st = {ep for ev in standalone_plan for ep in ev.covered_missing}
                all_st_covered = bool(standalone_plan) and set(missing_eps).issubset(covered_st)

                selected_evals = []
                plan_note = ""
                if len(missing_eps) > 3 and sp_evals:
                    best_sp, sp_note = _pick_best_season_pack(sp_evals, tier_ratio=tier_ratio, min_slack=min_slack)
                    if best_sp:
                        selected_evals = [best_sp]
                        plan_note = sp_note or "缺集超过3集，优先整季包方案"
                if not selected_evals:
                    if all_st_covered:
                        selected_evals = standalone_plan
                        plan_note = standalone_note
                    elif sp_evals:
                        best_sp, sp_note = _pick_best_season_pack(sp_evals, tier_ratio=tier_ratio, min_slack=min_slack)
                        if best_sp:
                            selected_evals = [best_sp]
                            plan_note = sp_note or "散集无法补全，已回退合格整季包"
                    if not selected_evals and standalone_plan:
                        selected_evals = standalone_plan
                        plan_note = standalone_note

                if not selected_evals:
                    base_item["audit_status"] = "no_resource"
                    if not raw:
                        base_item["reason"] = f"缺 {len(missing_eps)} 集，本轮查询的站点未找到 S{sn:02d} 种子"
                    else:
                        top_rej = " / ".join(list(dict.fromkeys(rej))[:3]) or "未覆盖缺集或做种不足"
                        base_item["reason"] = (
                            f"缺 {len(missing_eps)} 集，搜到 {len(raw)} 个结果但无合格方案（最高做种 {max_s}：{top_rej}）"
                        )
                    return base_item

                tv_payloads: list[dict[str, Any]] = []
                for ev in selected_evals:
                    t_ev = ev.cand.get("torrent_info") or {}
                    m_ev, tv_mp_media = await ensure_candidate_media_info(
                        mp,
                        ev.cand.get("media_info"),
                        tmdb_id_num=tid_num,
                        type_name="电视剧",
                        cached_mp_media=tv_mp_media,
                        prefer_complete=True,
                    )
                    if not is_valid_download_payload(m_ev, t_ev):
                        tv_payloads = []
                        break
                    tv_payloads.append({
                        "media_info": m_ev,
                        "torrent_info": t_ev,
                        "covered_episodes": sorted({int(ep) for ep in (ev.covered_missing or []) if int(ep) > 0}),
                        "torrent_episodes": sorted({int(ep) for ep in (getattr(ev, "covered_all", None) or ev.covered_missing or []) if int(ep) > 0}),
                        "is_season_pack": bool(ev.is_season_pack),
                        "site_name": str(ev.site_name or ""),
                        "title": str(t_ev.get("title") or name),
                    })

                if not tv_payloads:
                    base_item["audit_status"] = "error"
                    base_item["reason"] = "命中候选剧集种子，但未能获取有效的 MoviePilot 媒体识别信息 (media_info 为空)"
                    return base_item

                covered = sorted({ep for ev in selected_evals for ep in ev.covered_missing})
                base_item["audit_status"] = "downloadable"
                base_item["covered_episodes"] = covered
                base_item["selected_torrents"] = [
                    {
                        "title": str((ev.cand.get("torrent_info") or {}).get("title") or name),
                        "site_name": ev.site_name,
                        "seeders": ev.seeders,
                        "size_display": _format_bytes(ev.size_bytes),
                        "is_season_pack": ev.is_season_pack,
                        "covered_episodes": list(ev.covered_missing),
                    }
                    for ev in selected_evals
                ]
                top_site = selected_evals[0].site_name if selected_evals else "PT"
                base_item["plan_summary"] = (
                    f"[{top_site}] 选定 {len(selected_evals)} 个种子，可补 {len(covered)}/{len(missing_eps)} 缺集"
                    + ("（整季包）" if any(ev.is_season_pack for ev in selected_evals) else "（散集）")
                )
                base_item["reason"] = plan_note or base_item["plan_summary"]
                base_item["_selected_payloads"] = tv_payloads
                return base_item
        except Exception as exc:
            base_item["audit_status"] = "error"
            base_item["reason"] = f"检索异常: {type(exc).__name__}: {exc}"
            return base_item


# ============================================================================
# 统一三阶段查询流水线（按钮「查询最新订阅数据」唯一入口）
# ============================================================================

def get_unified_query_status() -> dict[str, Any]:
    return dict(_unified_query_state)


def abort_unified_subscription_query() -> dict[str, Any]:
    if _unified_query_state.get("status") != "running":
        return {"ok": False, "message": "当前没有正在运行的订阅查询任务"}
    _unified_query_state["aborted"] = True
    _unified_query_state["message"] = "正在停止站点资源搜寻，已获取的 MoviePilot、CD2 与站点数据将完整保留..."
    return {"ok": True, "message": "已发出停止指令，已获取的数据已保存"}


async def _run_unified_query_worker(
    job_id: str,
    db_session_factory,
    *,
    media_type: str = "all",
    search_resources: bool = True,
    reuse_resource_cache: bool = True,
) -> None:
    settings = get_settings()
    min_seeders = max(1, int(getattr(settings, "gap_fill_min_seeders", 2) or 2))
    tier_ratio = float(getattr(settings, "gap_fill_seeder_tier_ratio", 0.10) or 0.10)
    min_slack = max(1, int(getattr(settings, "gap_fill_min_seeder_slack", 1) or 1))
    min_resolution = str(getattr(settings, "gap_fill_min_resolution", "") or "")
    require_chinese = bool(getattr(settings, "gap_fill_require_chinese", False))

    media_type_clean = (media_type or "all").lower().strip()
    if media_type_clean not in ("all", "tv", "movie"):
        media_type_clean = "all"
    type_label = (
        "电视剧" if media_type_clean == "tv"
        else ("电影" if media_type_clean == "movie" else "剧集与电影")
    )

    mp = MoviePilotClient()
    tmdb = TMDBClient()
    sem = asyncio.Semaphore(3)

    try:
        # ── 阶段 1/3：获取 MoviePilot 最新订阅清单 ──────────────────────
        _unified_query_state.update({
            "stage": "mp_fetch",
            "stage_label": f"阶段 1/3 · 获取 {type_label}订阅",
            "progress_pct": 8,
            "message": f"正在从 MoviePilot 拉取最新{type_label}订阅列表...",
        })
        raw_subs = await mp.list_subscriptions()
        if _unified_query_state.get("aborted"):
            _unified_query_state.update({
                "status": "stopped",
                "stage": "done",
                "message": "查询已停止",
            })
            return

        _unified_query_state.update({
            "progress_pct": 18,
            "message": f"已获取 MoviePilot 共 {len(raw_subs)} 条订阅，准备扫描 CD2 {type_label}实盘库存...",
        })

        # ── 阶段 2/3：全盘扫描 CD2 实盘库存（源目录 + 归档目录） ─────────
        _unified_query_state.update({
            "stage": "cd2_scan",
            "stage_label": f"阶段 2/3 · 扫描 CD2 实盘库存 ({type_label})",
            "progress_pct": 20,
            "message": f"正在扫描 CD2 受控目录，核实{type_label}实盘状态...",
        })

        def _cd2_progress(pct: int, stage: str, msg: str, scanned: int, total: int, tv_cnt: int, mov_cnt: int) -> None:
            mapped_pct = 20 + int((max(0, min(pct, 100)) * 30) / 100)
            _unified_query_state.update({
                "stage": "cd2_scan",
                "stage_label": f"阶段 2/3 · 扫描 CD2 实盘库存 ({type_label})",
                "progress_pct": mapped_pct,
                "message": f"[阶段 2/3] {msg}",
            })

        await build_cd2_subscription_inventory(
            db_session_factory,
            scope=media_type_clean,
            raw_subs=raw_subs,
            progress_cb=_cd2_progress,
        )

        # 基于 CD2 快照进行初步注入，识别存在 99 集占位符或总集数未知且 CD2 已有实存的剧集并向 TMDB 纠偏
        async with db_session_factory() as db:
            enriched_subs, _ = await enrich_subscriptions_with_cd2_and_cache(db, raw_subs)

        fix_pairs: list[tuple[int, int]] = []
        if media_type_clean != "movie":
            seen_fix_pairs: set[tuple[int, int]] = set()
            for s in enriched_subs:
                if _unified_query_state.get("aborted"):
                    break
                if diagnose_subscription(s).media_type != "tv":
                    continue
                raw_tot = s.get("total_episode") or s.get("total_episodes")
                if s.get("cd2_verified") and int(s.get("cd2_total_episodes") or 0) > 0:
                    if (raw_tot is None or int(raw_tot) in (0, 99)) and not s.get("tmdb_season_episodes"):
                        tid_raw = str(s.get("tmdbid") or s.get("tmdb_id") or "").strip()
                        if tid_raw.isdigit():
                            sn_val = _subscription_season(s.get("season"))
                            if not sn_val:
                                continue
                            pair = (int(tid_raw), sn_val)
                            if pair not in seen_fix_pairs:
                                seen_fix_pairs.add(pair)
                                fix_pairs.append(pair)

        if fix_pairs and not _unified_query_state.get("aborted"):
            _unified_query_state.update({
                "progress_pct": 52,
                "message": f"[阶段 2/3] 正在通过 TMDB 纠正 {len(fix_pairs)} 部剧集的真实季总集数（消除 99 集占位符）...",
            })
            tmdb_sem = asyncio.Semaphore(5)
            today_str = datetime.now().strftime("%Y-%m-%d")
            cutoff_str = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")

            async def _fetch_tmdb_season_meta(tid_int: int, sn_val: int) -> tuple[int, int, dict[str, Any]] | None:
                if _unified_query_state.get("aborted"):
                    return None
                async with tmdb_sem:
                    try:
                        det = await tmdb.get_season_detail(tid_int, sn_val)
                    except Exception:
                        return None
                if not isinstance(det, dict):
                    return None
                eps = det.get("episodes")
                if not isinstance(eps, list) or not eps:
                    return None
                ep_nums = [
                    int(e.get("episode_number"))
                    for e in eps
                    if isinstance(e, dict) and e.get("episode_number") and int(e.get("episode_number")) > 0
                ]
                if not ep_nums:
                    return None
                ep_count = max(len(ep_nums), max(ep_nums))
                aired_eps = [
                    e for e in eps
                    if isinstance(e, dict) and e.get("air_date") and str(e.get("air_date"))[:10] <= today_str
                ]
                all_have_air = all(isinstance(e, dict) and bool(e.get("air_date")) for e in eps)
                max_air = max(
                    (str(e.get("air_date"))[:10] for e in eps if isinstance(e, dict) and e.get("air_date")),
                    default="",
                )
                finished_flag = bool(ep_count >= 2 and all_have_air and max_air and max_air <= cutoff_str)
                return tid_int, sn_val, {
                    "tmdb_id": tid_int,
                    "season_number": sn_val,
                    "episode_count": ep_count,
                    "aired_count": len(aired_eps),
                    "season_finished": finished_flag,
                    "last_air_date": max_air,
                }

            season_meta_results = await asyncio.gather(
                *(_fetch_tmdb_season_meta(tid_i, sn_i) for tid_i, sn_i in fix_pairs),
                return_exceptions=True,
            )
            valid_metas = [r for r in season_meta_results if isinstance(r, tuple) and len(r) == 3]
            if valid_metas:
                async with db_session_factory() as db:
                    for tid_i, sn_i, payload in valid_metas:
                        ck = f"tmdb_tv_season:{tid_i}:{sn_i}"
                        p_str = json.dumps(payload, ensure_ascii=False)
                        row = (
                            await db.execute(select(MetadataCache).where(MetadataCache.cache_key == ck))
                        ).scalar_one_or_none()
                        if row:
                            row.payload_json = p_str
                            row.verified = True
                            row.status = "ok"
                            row.updated_at = datetime.now()
                        else:
                            db.add(
                                MetadataCache(
                                    cache_key=ck,
                                    source="tmdb_tv_season",
                                    media_id=str(tid_i),
                                    season_number=sn_i,
                                    payload_json=p_str,
                                    verified=True,
                                    status="ok",
                                )
                            )
                    await db.commit()

        # 用最新 CD2 实盘库存与 TMDB 季纠偏缓存重新组装并持久化全分类快照
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        async with db_session_factory() as db:
            enriched_subs, _ = await enrich_subscriptions_with_cd2_and_cache(db, raw_subs)
            await assemble_subscriptions_payload(db, raw_subs, save_as_snapshot=True, queried_at=now_str)
            res_cache = await load_resource_audit_cache(db)
            if not reuse_resource_cache:
                if media_type_clean == "all":
                    res_cache.clear()
                elif media_type_clean == "tv":
                    for k in list(res_cache.keys()):
                        if ":tv:" in k or k.endswith(":tv"):
                            res_cache.pop(k, None)
                elif media_type_clean == "movie":
                    for k in list(res_cache.keys()):
                        if ":movie:" in k or k.endswith(":movie"):
                            res_cache.pop(k, None)
                await save_resource_audit_cache(db, res_cache)

        _unified_query_state.update({
            "data_ready": True,
            "queried_at": now_str,
            "progress_pct": 55,
            "snapshot_version": int(_unified_query_state.get("snapshot_version") or 0) + 1,
        })

        if not search_resources or _unified_query_state.get("aborted"):
            _unified_query_state.update({
                "status": "stopped" if _unified_query_state.get("aborted") else "completed",
                "stage": "done",
                "stage_label": "查询完成",
                "progress_pct": 100,
                "message": f"已完成 MoviePilot 与 CD2 {type_label}实盘数据同步（共 {len(raw_subs)} 条订阅）",
            })
            return

        # ── 阶段 3/3：通过 MoviePilot 搜寻断更剧集与老片死种的 PT 站点资源 ──
        target_subs: list[dict[str, Any]] = []
        for s in enriched_subs:
            diag = diagnose_subscription(s)
            if media_type_clean in ("all", "tv") and diag.media_type == "tv" and diag.clean_rule == "stalled":
                target_subs.append(s)
            elif media_type_clean in ("all", "movie") and diag.media_type == "movie" and diag.clean_rule in ("zombie", "douban_stale"):
                target_subs.append(s)

        # 电影数量少优先排前面，剧集按已收集集数降序（越接近收齐的越优先搜寻补缺）
        target_subs.sort(
            key=lambda s: (
                0 if str(s.get("type") or "") in ("电影", "movie") else 1,
                -int(s.get("cd2_total_episodes") or 0),
            )
        )

        total_targets = len(target_subs)
        _unified_query_state.update({
            "stage": "resource_search",
            "stage_label": f"阶段 3/3 · 搜寻{type_label}可补缺资源",
            "resource_total": total_targets,
            "resource_processed": 0,
            "resource_downloadable": 0,
            "resource_no_source": 0,
            "progress_pct": 56 if total_targets > 0 else 100,
            "message": (
                f"[阶段 3/3] 正在通过 MoviePilot 搜寻 {total_targets} 部{type_label}「部分已下·断更 / 老片死种」的站点资源..."
                if total_targets > 0
                else f"全部数据查询完成（当前无需要搜寻站点资源的{type_label}断更条目）"
            ),
        })

        if total_targets == 0:
            _unified_query_state.update({
                "status": "completed",
                "stage": "done",
                "stage_label": "查询完成",
                "progress_pct": 100,
            })
            return

        category_plans: dict[str, dict[str, Any]] = {}
        async with db_session_factory() as db:
            for cat in ("non_anime", "anime"):
                try:
                    category_plans[cat] = await resolve_category_gap_fill_sites(db, mp, cat)
                except Exception as exc:
                    category_plans[cat] = {"ready": False, "reason": f"站点规则解析失败: {exc}"}
            await db.commit()

        active_downloads: list[dict[str, Any]] | None = None
        try:
            fetched = await mp.get_active_downloads()
            if isinstance(fetched, list):
                active_downloads = fetched
        except Exception:
            pass

        processed = 0
        dl_cnt = 0
        no_cnt = 0

        async def _audit_one_target(sub: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
            if _unified_query_state.get("aborted"):
                return None, False
            diag = diagnose_subscription(sub)
            tid = sub.get("tmdbid") or sub.get("tmdb_id")
            cached_hit = None
            if reuse_resource_cache:
                cached_hit = _lookup_item_in_resource_cache(
                    res_cache,
                    sub_id=diag.sub_id,
                    media_type=diag.media_type,
                    tmdb_id=tid,
                    season=diag.season,
                )
            plan = category_plans.get("anime" if _is_anime_subscription(sub) else "non_anime") or {}
            policy = [plan.get("active_ordered_ids") or [], plan.get("sites_param"), min_seeders,
                      tier_ratio, min_slack, min_resolution, require_chinese, diag.total_episodes,
                      diag.completed_episodes, sorted(map(str, diag.cd2_episode_numbers or [])), diag.cd2_verified]
            if active_downloads is None:
                queued = True
            elif diag.media_type == "movie":
                queued = _is_movie_in_active_downloads(active_downloads, str(tid), diag.name)
            else:
                queued = _is_tv_season_in_active_downloads(active_downloads, str(tid), diag.name, _subscription_season(diag.season))
            if (cached_hit and plan.get("ready") and not queued and cached_hit.get("_search_policy") == policy
                    and cached_hit.get("audit_status") == "downloadable"
                    and _has_valid_download_payloads(cached_hit)):
                return cached_hit, False

            res_item = await _audit_single_subscription_item(
                sub,
                mp=mp,
                tmdb=tmdb,
                category_plans=category_plans,
                active_downloads=active_downloads,
                sem=sem,
                is_aborted_fn=lambda: bool(_unified_query_state.get("aborted")),
                min_seeders=min_seeders,
                tier_ratio=tier_ratio,
                min_slack=min_slack,
                min_resolution=min_resolution,
                require_chinese=require_chinese,
            )
            if res_item:
                res_item["_search_policy"] = policy
            return (res_item or None), True

        BATCH_SIZE = 3
        for start_idx in range(0, total_targets, BATCH_SIZE):
            if _unified_query_state.get("aborted"):
                break
            batch = target_subs[start_idx:start_idx + BATCH_SIZE]
            batch_results = await asyncio.gather(*(_audit_one_target(s) for s in batch))

            batch_network = False
            last_name = ""
            aborted_hit = False
            for res_item, used_net in batch_results:
                if not res_item:
                    aborted_hit = True
                    continue
                if used_net:
                    _store_item_in_resource_cache(res_cache, res_item)
                    batch_network = True
                processed += 1
                last_name = str(res_item.get("name") or last_name)
                st = res_item.get("audit_status")
                if st == "downloadable":
                    dl_cnt += 1
                elif st == "no_resource":
                    no_cnt += 1

            if processed > 0:
                pct = 55 + int((processed * 45) / max(1, total_targets))
                _unified_query_state.update({
                    "resource_processed": processed,
                    "resource_downloadable": dl_cnt,
                    "resource_no_source": no_cnt,
                    "progress_pct": min(99, pct),
                    "message": (
                        f"[阶段 3/3] 正在搜寻站点补缺资源：{last_name} "
                        f"({processed}/{total_targets} · 已命中 {dl_cnt} 部可补缺 / {no_cnt} 部无源)"
                    ),
                })

            # 中间结果每两批发布一次，末批由收尾统一持久化。
            if batch_network and processed % 6 == 0 and start_idx + BATCH_SIZE < total_targets:
                async with db_session_factory() as db:
                    await save_resource_audit_cache(db, res_cache)
                    await assemble_subscriptions_payload(
                        db, raw_subs, save_as_snapshot=True, queried_at=now_str
                    )
                _unified_query_state["snapshot_version"] = (
                    int(_unified_query_state.get("snapshot_version") or 0) + 1
                )

            if aborted_hit or _unified_query_state.get("aborted"):
                break

        # 收尾落盘
        async with db_session_factory() as db:
            await save_resource_audit_cache(db, res_cache)
            await assemble_subscriptions_payload(db, raw_subs, save_as_snapshot=True, queried_at=now_str)

        was_aborted = bool(_unified_query_state.get("aborted"))
        _unified_query_state.update({
            "status": "stopped" if was_aborted else "completed",
            "stage": "done",
            "stage_label": "已停止（保留已获数据）" if was_aborted else "查询完成",
            "progress_pct": 100,
            "snapshot_version": int(_unified_query_state.get("snapshot_version") or 0) + 1,
            "message": (
                f"查询{'已停止（已查数据完整保留）' if was_aborted else '全部完成'}："
                f"CD2 实盘已对齐，断更/老片站点已查 {processed}/{total_targets} 部"
                f"（命中 {dl_cnt} 部可一键补缺下载，{no_cnt} 部无合格源）"
            ),
        })
    except Exception as exc:
        log.exception("统一订阅数据查询任务失败")
        _unified_query_state.update({
            "status": "failed",
            "stage": "done",
            "stage_label": "查询异常",
            "message": f"查询最新订阅数据失败: {exc}",
        })
    finally:
        await mp.close()
        await tmdb.close()


def start_unified_subscription_query(
    db_session_factory,
    *,
    media_type: str = "all",
    search_resources: bool = True,
    reuse_resource_cache: bool = True,
) -> dict[str, Any]:
    """启动统一三阶段订阅数据采集任务（若已在运行则直接返回当前状态）。"""
    global _unified_query_task
    if (
        _unified_query_state.get("status") == "running"
        and _unified_query_task is not None
        and not _unified_query_task.done()
    ):
        return get_unified_query_status()

    job_id = f"uq-{uuid.uuid4().hex[:8]}"
    media_type_clean = (media_type or "all").lower().strip()
    if media_type_clean not in ("all", "tv", "movie"):
        media_type_clean = "all"
    type_label = (
        "电视剧" if media_type_clean == "tv"
        else ("电影" if media_type_clean == "movie" else "剧集与电影")
    )
    _unified_query_state.update({
        "job_id": job_id,
        "media_type": media_type_clean,
        "status": "running",
        "stage": "mp_fetch",
        "stage_label": f"阶段 1/3 · 获取 {type_label}订阅",
        "progress_pct": 5,
        "message": f"正在启动{type_label}订阅查询：连接 MoviePilot、CD2 与补缺站点...",
        "aborted": False,
        "resource_total": 0,
        "resource_processed": 0,
        "resource_downloadable": 0,
        "resource_no_source": 0,
    })
    _unified_query_task = asyncio.create_task(
        _run_unified_query_worker(
            job_id,
            db_session_factory,
            media_type=media_type_clean,
            search_resources=search_resources,
            reuse_resource_cache=reuse_resource_cache,
        )
    )
    return get_unified_query_status()


# ============================================================================
# 兼容保留与复用：专项批量资源梳理 & 一键批量补缺下载推送
# ============================================================================

def get_batch_audit_status(audit_id: str) -> dict[str, Any] | None:
    job = _audit_jobs.get(audit_id)
    if not job:
        return None
    items = [_sanitize_audit_item_for_response(x) for x in job.get("items", [])]
    downloadable = [x for x in items if x.get("audit_status") == "downloadable"]
    no_resource = [x for x in items if x.get("audit_status") == "no_resource"]
    already_queued = [x for x in items if x.get("audit_status") == "already_queued"]
    return {
        "audit_id": job["audit_id"],
        "media_type": job["media_type"],
        "bucket": job.get("bucket", ""),
        "status": job["status"],
        "aborted": job["aborted"],
        "total": job["total"],
        "processed": job["processed"],
        "progress_pct": int(100 * job["processed"] / max(1, job["total"])) if job["total"] > 0 else 100,
        "message": job["message"],
        "downloadable_count": len(downloadable),
        "no_resource_count": len(no_resource),
        "already_queued_count": len(already_queued),
        "downloadable_items": downloadable,
        "no_resource_items": no_resource,
        "unverified_items": [x for x in items if x.get("audit_status") in ("skipped", "error", "unchecked", "unverified")],
        "already_queued_items": already_queued,
        "created_at": job["created_at"],
    }


def abort_batch_resource_audit(audit_id: str) -> dict[str, Any]:
    job = _audit_jobs.get(audit_id)
    if not job:
        return {"ok": False, "message": "未找到对应的批量梳理任务"}
    job["aborted"] = True
    if job["status"] == "running":
        job["message"] = "正在中止剩余条目的梳理，已扫出的结果将完整保留..."
    return {"ok": True, "message": "已发出中止指令，已扫描出的条目仍可一键补缺或退订"}


async def _run_batch_audit_worker(
    audit_id: str,
    db_session_factory,
    media_type: str,
    target_subs: list[dict[str, Any]],
) -> None:
    job = _audit_jobs[audit_id]
    settings = get_settings()
    min_seeders = max(1, int(getattr(settings, "gap_fill_min_seeders", 2) or 2))
    tier_ratio = float(getattr(settings, "gap_fill_seeder_tier_ratio", 0.10) or 0.10)
    min_slack = max(1, int(getattr(settings, "gap_fill_min_seeder_slack", 1) or 1))
    min_resolution = str(getattr(settings, "gap_fill_min_resolution", "") or "")
    require_chinese = bool(getattr(settings, "gap_fill_require_chinese", False))

    mp = MoviePilotClient()
    tmdb = TMDBClient()
    sem = asyncio.Semaphore(3)

    try:
        category_plans: dict[str, dict[str, Any]] = {}
        async with db_session_factory() as db:
            res_cache = await load_resource_audit_cache(db)
            for cat in ("non_anime", "anime"):
                try:
                    category_plans[cat] = await resolve_category_gap_fill_sites(db, mp, cat)
                except Exception as exc:
                    category_plans[cat] = {"ready": False, "reason": f"站点规则解析失败: {exc}"}
            await db.commit()

        active_downloads: list[dict[str, Any]] | None = None
        try:
            fetched = await mp.get_active_downloads()
            if isinstance(fetched, list):
                active_downloads = fetched
        except Exception as q_err:
            log.warning("批量梳理获取 MP 下载队列失败（条目待核实）: %s", q_err)

        for idx, sub in enumerate(target_subs):
            if job["aborted"]:
                break
            res_item = await _audit_single_subscription_item(
                sub,
                mp=mp,
                tmdb=tmdb,
                category_plans=category_plans,
                active_downloads=active_downloads,
                sem=sem,
                is_aborted_fn=lambda: bool(job["aborted"]),
                min_seeders=min_seeders,
                tier_ratio=tier_ratio,
                min_slack=min_slack,
                min_resolution=min_resolution,
                require_chinese=require_chinese,
            )
            if res_item:
                job["items"].append(res_item)
                _store_item_in_resource_cache(res_cache, res_item)
            job["processed"] = idx + 1
            dl_cnt = sum(1 for x in job["items"] if x.get("audit_status") == "downloadable")
            job["message"] = f"已梳理 {job['processed']}/{job['total']} 项，已筛出 {dl_cnt} 部存在合格可补缺资源..."

        async with db_session_factory() as db:
            await save_resource_audit_cache(db, res_cache)

        dl_cnt = sum(1 for x in job["items"] if x.get("audit_status") == "downloadable")
        no_cnt = sum(1 for x in job["items"] if x.get("audit_status") == "no_resource")
        job["status"] = "aborted" if job["aborted"] else "completed"
        job["message"] = (
            f"梳理{'已中止' if job['aborted'] else '完成'}：共检查 {job['processed']}/{job['total']} 项，"
            f"筛出 {dl_cnt} 部可一键补缺下载，{no_cnt} 部在所选站点暂无合格资源"
        )
    except Exception as exc:
        log.exception("批量资源梳理任务失败")
        job["status"] = "failed"
        job["message"] = f"批量资源梳理失败: {exc}"
    finally:
        await mp.close()
        await tmdb.close()


async def start_batch_resource_audit(
    db: AsyncSession,
    db_session_factory,
    *,
    media_type: str = "tv",
    bucket: str = "partial_stalled",
    sub_ids: list[int] | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """启动异步批量资源梳理任务（复用补缺选种引擎筛查可下载资源）。"""
    _prune_old_audits()

    mp = MoviePilotClient()
    try:
        raw_subs = await mp.list_subscriptions()
    finally:
        await mp.close()

    enriched_subs, _ = await enrich_subscriptions_with_cd2_and_cache(db, raw_subs)
    res_cache = await load_resource_audit_cache(db)

    selected_subs: list[dict[str, Any]] = []
    sub_id_set = set(sub_ids or [])

    for s in enriched_subs:
        diag = diagnose_subscription(s)
        if media_type != "all" and diag.media_type != media_type:
            continue
        if sub_id_set:
            if diag.sub_id in sub_id_set:
                selected_subs.append(s)
            continue

        if media_type == "tv":
            if bucket == "partial_stalled" and diag.clean_rule == "stalled":
                selected_subs.append(s)
            elif bucket == "never_downloaded" and diag.clean_rule == "zombie":
                selected_subs.append(s)
            elif bucket == "all_stalled" and diag.clean_rule in ("stalled", "zombie"):
                selected_subs.append(s)
            elif (
                bucket == "active_partial"
                and diag.clean_confidence == "low"
                and diag.clean_rule != "airing_protect"
                and diag.completed_episodes > 0
                and (diag.lack_episodes is None or diag.lack_episodes > 0)
            ):
                selected_subs.append(s)
            elif (
                bucket == "active_all"
                and diag.clean_confidence == "low"
                and diag.clean_rule != "airing_protect"
                and (diag.lack_episodes is None or diag.lack_episodes > 0)
            ):
                selected_subs.append(s)
        else:
            if bucket in ("old_zombie", "all_stalled") and diag.clean_rule in ("zombie", "douban_stale"):
                selected_subs.append(s)
            elif bucket == "never_downloaded" and diag.clean_rule in ("zombie", "douban_stale", "active") and diag.in_library_status != "in_library":
                selected_subs.append(s)

    if selected_subs and not sub_id_set:
        def _audit_priority_sort_key(raw_s: dict[str, Any]) -> tuple[int, int, int]:
            d = diagnose_subscription(raw_s)
            cached = _lookup_item_in_resource_cache(
                res_cache,
                sub_id=d.sub_id,
                media_type=d.media_type,
                tmdb_id=raw_s.get("tmdbid") or raw_s.get("tmdb_id"),
                season=d.season,
            )
            c_status = (cached or {}).get("audit_status") or "unchecked"
            # 优先重查已过期/未核实/报错的条目，再按 MP 计数领先与缺集规模排序
            already_checked_rank = 0 if c_status in ("unchecked", "error", "skipped") else 1
            mp_ahead_rank = 0 if (d.mp_completed_episodes or 0) > (d.completed_episodes or 0) else 1
            lack_score = -(d.lack_episodes if (d.lack_episodes and d.lack_episodes != 99) else 0)
            return (already_checked_rank, mp_ahead_rank, lack_score)

        selected_subs.sort(key=_audit_priority_sort_key)

    max_n = max(1, min(int(limit or 40), 250))
    selected_subs = selected_subs[:max_n]

    audit_id = f"sa-{uuid.uuid4().hex[:10]}"
    _audit_jobs[audit_id] = {
        "audit_id": audit_id,
        "media_type": media_type,
        "bucket": bucket,
        "status": "running" if selected_subs else "completed",
        "aborted": False,
        "total": len(selected_subs),
        "processed": 0,
        "message": (
            f"正在使用补缺站点规则批量梳理 {len(selected_subs)} 部作品的可用资源..."
            if selected_subs
            else "当前分类下没有需要梳理的条目"
        ),
        "items": [],
        "created_at": datetime.now().isoformat(),
    }

    if selected_subs:
        _audit_tasks[audit_id] = asyncio.create_task(
            _run_batch_audit_worker(audit_id, db_session_factory, media_type, selected_subs)
        )

    return get_batch_audit_status(audit_id) or {"audit_id": audit_id, "status": "completed", "total": 0}


async def audit_single_subscription_live(
    db: AsyncSession,
    sub_id: int,
) -> dict[str, Any]:
    """针对单条订阅（含活跃连载、断更或零进度）实时执行一次补缺选种引擎筛查，并同步写回统一站点缓存。"""
    settings = get_settings()
    min_seeders = max(1, int(getattr(settings, "gap_fill_min_seeders", 2) or 2))
    tier_ratio = float(getattr(settings, "gap_fill_seeder_tier_ratio", 0.10) or 0.10)
    min_slack = max(1, int(getattr(settings, "gap_fill_min_seeder_slack", 1) or 1))
    min_resolution = str(getattr(settings, "gap_fill_min_resolution", "") or "")
    require_chinese = bool(getattr(settings, "gap_fill_require_chinese", False))

    mp = MoviePilotClient()
    tmdb = TMDBClient()
    try:
        raw_subs = await mp.list_subscriptions()
        target_raw = next(
            (s for s in raw_subs if int(s.get("id") or s.get("sub_id") or 0) == int(sub_id)),
            None,
        )
        if not target_raw:
            return {"ok": False, "audit_status": "error", "message": f"订阅 #{sub_id} 已不存在"}

        enriched_list, _ = await enrich_subscriptions_with_cd2_and_cache(db, [target_raw])
        sub = enriched_list[0]
        cat = "anime" if _is_anime_subscription(sub) else "non_anime"
        category_plans: dict[str, dict[str, Any]] = {}
        try:
            category_plans[cat] = await resolve_category_gap_fill_sites(db, mp, cat)
        except Exception as exc:
            category_plans[cat] = {"ready": False, "reason": f"站点规则解析失败: {exc}"}

        active_downloads: list[dict[str, Any]] | None = None
        try:
            fetched = await mp.get_active_downloads()
            if isinstance(fetched, list):
                active_downloads = fetched
        except Exception as q_err:
            log.warning("单条查源获取 MP 下载队列失败: %s", q_err)

        res_item = await _audit_single_subscription_item(
            sub,
            mp=mp,
            tmdb=tmdb,
            category_plans=category_plans,
            active_downloads=active_downloads,
            sem=asyncio.Semaphore(1),
            is_aborted_fn=lambda: False,
            min_seeders=min_seeders,
            tier_ratio=tier_ratio,
            min_slack=min_slack,
            min_resolution=min_resolution,
            require_chinese=require_chinese,
        )
        res_cache = await load_resource_audit_cache(db)
        _store_item_in_resource_cache(res_cache, res_item)
        await save_resource_audit_cache(db, res_cache)
        sanitized = _sanitize_audit_item_for_response(res_item)
        return {
            "ok": True,
            **sanitized,
            "message": sanitized.get("plan_summary") or sanitized.get("reason") or "已完成站点资源核查",
        }
    finally:
        await mp.close()
        await tmdb.close()


def _release_episodes(title: str) -> set[int]:
    # 结构化字段接受裸数字，发布名则只认可明确的集号标记。
    from app.clients.moviepilot import parse_episode_str
    episodes = set()
    for m in re.finditer(r"(?i)(?:S\d{1,3}[ ._-]*|(?<![a-z]))(?:EP?|第)\s*(\d{1,4})(?:\s*[-~～至到]\s*(?:EP?)?(\d{1,4}))?(?!\d)", title):
        episodes.update(parse_episode_str(m.group(1) + ("-" + m.group(2) if m.group(2) else "")))
    # 动画常用「作品 - 10 [WebRip ...]」，不接收分辨率或年份。
    if not episodes:
        m = re.search(r"\s+-\s+(\d{1,3})(?:v\d+)?(?=\s*\[|$)", title, re.I)
        if m and int(m[1]) not in {360, 480, 576, 720}:
            episodes.add(int(m[1]))
    return episodes


def _extract_payload_covered_episodes(
    payload: dict[str, Any],
    idx: int,
    item: dict[str, Any],
) -> list[int]:
    """提取单个候选种子的实际覆盖集号（兼容存量缓存与直传载荷，绝不盲目扩为整季）。"""
    from app.clients.moviepilot import parse_episode_str

    raw_cov = payload.get("covered_episodes")
    if isinstance(raw_cov, (list, tuple, set)) and raw_cov:
        eps = sorted({int(x) for x in raw_cov if str(x).isdigit() and int(x) > 0})
        if eps:
            return eps

    sel_torrents = item.get("selected_torrents")
    if isinstance(sel_torrents, list) and 0 <= idx < len(sel_torrents):
        st_obj = sel_torrents[idx]
        if isinstance(st_obj, dict):
            st_cov = st_obj.get("covered_episodes")
            if isinstance(st_cov, (list, tuple, set)) and st_cov:
                eps = sorted({int(x) for x in st_cov if str(x).isdigit() and int(x) > 0})
                if eps:
                    return eps

    t_info = payload.get("torrent_info") if isinstance(payload.get("torrent_info"), dict) else {}
    meta_info = t_info.get("meta_info") if isinstance(t_info.get("meta_info"), dict) else {}
    meta_eps = meta_info.get("episode_list")
    parsed_set: set[int] = set()
    if isinstance(meta_eps, (list, tuple, set)) and meta_eps:
        parsed_set = {int(x) for x in meta_eps if str(x).isdigit() and int(x) > 0}
    if not parsed_set:
        parsed_set = {
            int(x)
            for x in (parse_episode_str(t_info["episodes"]) if t_info.get("episodes") else _release_episodes(str(t_info.get("title") or "")))
            if int(x) > 0
        }

    missing_set = {
        int(x) for x in (item.get("missing_episodes") or []) if str(x).isdigit() and int(x) > 0
    }
    if parsed_set:
        hit = sorted(parsed_set & missing_set) if missing_set else sorted(parsed_set)
        return hit

    all_payloads = item.get("_selected_payloads") or []
    if isinstance(all_payloads, list) and len(all_payloads) == 1:
        item_cov = [int(x) for x in (item.get("covered_episodes") or []) if str(x).isdigit() and int(x) > 0]
        if item_cov:
            return sorted(set(item_cov))
        if missing_set and bool(payload.get("is_season_pack")):
            return sorted(missing_set)
    return []


_POST_SUBMIT_RECONCILE_DELAY_SECONDS = 1.2
_MULTI_TORRENT_SUBMIT_PACE_SECONDS = 0.45
_MAGNET_BTIH_RE = re.compile(r"xt=urn:btih:([A-Za-z0-9]{32,40})", re.IGNORECASE)
_LEADING_GROUP_TAG_RE = re.compile(r"^(?:\[[^\[\]]{1,32}\]|【[^【】]{1,32}】|\([^()]{1,24}\))\s*")
_TRAILING_MEDIA_EXT_RE = re.compile(r"\.(?:mkv|mp4|avi|ts|m2ts|mov|torrent)$", re.IGNORECASE)
_EPISODE_TOKEN_STRIP_RE = re.compile(
    r"(?:\bS(\d{1,2})E\d{1,3}(?:[-~]E?\d{1,3})?\b|\bEP?\d{1,3}(?:[-~]EP?\d{1,3})?\b|\s-\s*\d{1,3}(?:v\d)?\b)",
    re.IGNORECASE,
)


def _extract_magnet_btih_hex(url: str) -> str:
    """提取磁力链接中的 40 位小写十六进制 InfoHash（自动转换 32 位 Base32 编码）。"""
    if not url or "btih:" not in url.lower():
        return ""
    m = _MAGNET_BTIH_RE.search(url)
    if not m:
        return ""
    raw = m.group(1).strip()
    if len(raw) == 40 and all(c in "0123456789abcdefABCDEF" for c in raw):
        return raw.lower()
    if len(raw) == 32:
        import base64

        try:
            return base64.b32decode(raw.upper()).hex().lower()
        except Exception:
            return ""
    return ""


def _normalize_release_stem(title: str, *, strip_episode: bool = False) -> str:
    """归一化种子/下载器任务标题（消除点号与空格差异、扩展名差异；可选剥离分集号仅保留季号与压制特征）。"""
    s = _TRAILING_MEDIA_EXT_RE.sub("", str(title or "").strip())
    if strip_episode:
        s = _EPISODE_TOKEN_STRIP_RE.sub(lambda m: f"S{m.group(1)}" if m.group(1) else " ", s)
    s = re.sub(r"[\._:\-\[\]【】()（）/]+", " ", s)
    return re.sub(r"\s+", " ", s).strip().casefold()


def _extract_torrent_title_aliases(p_title: str) -> list[str]:
    """从双语/多别名 PT 种子标题（如 `[LoliHouse] 装备我最强 / Tempal: Item no Chikara - 10 [...]`）提取作品名候选，用于匹配 media=None 的下载器原始任务。"""
    s = _TRAILING_MEDIA_EXT_RE.sub("", str(p_title or "").strip())
    while True:
        ns = _LEADING_GROUP_TAG_RE.sub("", s).strip()
        if ns == s:
            break
        s = ns
    # 截断至季集号或分辨率规格之前
    cut = re.split(
        r"(?:\s-\s*\d{1,3}(?:v\d)?\b|\bS\d{1,2}(?:E\d{1,3})?\b|\[(?:WebRip|WEB-DL|BD|1080|2160|720)|\b(?:1080p|2160p|720p|4K|WEB-DL|WebRip|BluRay)\b)",
        s,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    aliases: list[str] = []
    for part in cut.split("/"):
        cleaned = re.sub(r"\(\d{4}\)", " ", part)
        norm = re.sub(r"[\._:\-\[\]【】()（）]+", " ", cleaned)
        norm = re.sub(r"\s+", " ", norm).strip().casefold()
        if not norm:
            continue
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in norm)
        if (has_cjk and len(norm) >= 2) or (not has_cjk and len(norm) >= 4):
            if norm not in aliases:
                aliases.append(norm)
    return aliases


def _is_reconcilable_submit_failure(msg: str) -> bool:
    """判断 MP 返回的提交失败是否有可能是‘下载器已入队但 MP 内部回执超时/判重’导致的假失败。"""
    low = str(msg or "").strip().lower()
    if not low:
        return True
    if any(tok in low for tok in ("缺少有效的", "404", "not found", "未配置")):
        return False
    return any(
        tok in low
        for tok in ("任务添加失败", "添加下载", "下载提交失败", "未返回成功", "already", "exist", "已存在", "timeout", "超时")
    )


def _is_uncertain_submit_error(exc: BaseException) -> bool:
    """判断提交异常是否属于‘结果待确认’（超时或传输中断，MP 可能已接收），与明确业务拒绝区分。"""
    import httpx

    if isinstance(exc, (ValueError, RuntimeError)):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (408, 502, 503, 504)
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException, httpx.TransportError)):
        return True
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return any(tok in cls_name or tok in msg for tok in ("timeout", "timed out", "deadline exceeded", "超时"))


def _is_payload_in_mp_queue_or_history(
    payload: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    item_is_movie: bool,
    item_tid: str,
    item_name: str,
    item_season: int | None,
    covered_eps: list[int],
    ignore_completed_seeding: bool = False,
) -> bool:
    """核对某个候选种子请求是否已出现在 MoviePilot 活跃队列或下载记录中。"""
    from app.clients.moviepilot import parse_episode_str

    t_info = payload.get("torrent_info") if isinstance(payload.get("torrent_info"), dict) else {}
    p_url = str(t_info.get("enclosure") or t_info.get("download_url") or "").strip()
    p_btih = _extract_magnet_btih_hex(p_url)
    p_title = str(t_info.get("title") or payload.get("title") or "").strip()
    p_title_cf = re.sub(r"\s+", " ", p_title).casefold()
    p_norm_full = _normalize_release_stem(p_title, strip_episode=False)
    p_aliases = _extract_torrent_title_aliases(p_title)
    name_cf = (item_name or "").strip().casefold()
    cov_set = set(covered_eps or [])

    failed_states = {"failed", "fail", "error", "cancelled", "canceled", "aborted", "abort", "deleted", "delete"}
    done_states = {"seeding", "uploading", "completed", "finished", "done"}

    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        st = str(rec.get("state") or rec.get("status") or "").strip().lower()
        if st in failed_states:
            continue
        if ignore_completed_seeding and st in done_states:
            continue

        r_url = str(rec.get("enclosure") or rec.get("download_url") or "").strip()
        if p_url and r_url and p_url == r_url:
            return True

        r_hash = str(rec.get("hash") or "").strip().lower()
        r_title = str(
            rec.get("torrent_name")
            or rec.get("title")
            or rec.get("name")
            or ""
        ).strip()
        if p_btih and (p_btih == r_hash or p_btih == r_title.lower()):
            return True

        r_title_cf = re.sub(r"\s+", " ", r_title).casefold()
        if p_title_cf and len(p_title_cf) >= 4 and r_title_cf and p_title_cf == r_title_cf:
            return True

        r_eps = set(parse_episode_str(str(rec.get("episodes") or ""))) or set(_release_episodes(r_title))
        r_norm_full = _normalize_release_stem(r_title, strip_episode=False)
        if p_norm_full and len(p_norm_full) >= 8 and p_norm_full == r_norm_full:
            # 防止单集种子在下载器中目录名不含集号时（如 Red.Light.Elegy.S01...）误把 E02 当成 E03
            if not cov_set or not r_eps or cov_set.issubset(r_eps):
                if not cov_set or r_eps or bool(payload.get("is_season_pack")):
                    return True

        media_obj = (
            rec.get("media")
            if isinstance(rec.get("media"), dict)
            else (rec.get("media_info") if isinstance(rec.get("media_info"), dict) else {})
        )
        r_tid = str(
            rec.get("tmdb_id")
            or rec.get("tmdbid")
            or media_obj.get("tmdb_id")
            or media_obj.get("tmdbid")
            or ""
        ).strip()
        r_media_name = str(media_obj.get("title") or rec.get("media_title") or rec.get("title") or rec.get("name") or "").strip().casefold()

        identity_ok = False
        if item_tid and r_tid and r_tid == item_tid:
            identity_ok = True
        elif not r_tid and name_cf and len(name_cf) >= 2 and (name_cf in r_media_name or name_cf in r_title_cf):
            identity_ok = True
        elif not r_tid and p_aliases and r_norm_full:
            if any(alias in r_norm_full for alias in p_aliases):
                identity_ok = True
        if not identity_ok:
            continue

        if item_is_movie:
            return True

        raw_sn = rec.get("season") if rec.get("season") is not None else media_obj.get("season")
        if raw_sn is None and rec.get("seasons"):
            m_sns = _ACTIVE_TV_SEASON_RE.search(str(rec.get("seasons")))
            if m_sns:
                raw_sn = m_sns.group(1) or m_sns.group(2)
        dl_season: int | None = None
        if raw_sn is not None and str(raw_sn).strip().isdigit():
            dl_season = int(str(raw_sn).strip())
        elif raw_sn is not None:
            m_raw = _ACTIVE_TV_SEASON_RE.search(str(raw_sn))
            if m_raw:
                dl_season = int(m_raw.group(1) or m_raw.group(2))
        if dl_season is None:
            m_sn = _ACTIVE_TV_SEASON_RE.search(r_title)
            if m_sn:
                dl_season = int(m_sn.group(1) or m_sn.group(2))
        if dl_season is not None and item_season is not None and dl_season != item_season:
            continue

        if cov_set:
            if r_eps and cov_set.issubset(r_eps):
                return True
            if not r_eps and bool(payload.get("is_season_pack")) and p_norm_full and r_norm_full and (p_norm_full in r_norm_full or r_norm_full in p_norm_full):
                return True
            # 若队列中已有覆盖整季的同季整季包（无单集号且标题明确含 Sxx），亦视为已在下载
            if not r_eps and dl_season is not None and dl_season == item_season:
                p_stem = _normalize_release_stem(p_title, strip_episode=True)
                r_stem = _normalize_release_stem(r_title, strip_episode=True)
                if p_stem and r_stem and (p_stem == r_stem or any(alias in r_stem for alias in p_aliases)):
                    # 仅在非同压制组多散集共用外层目录名、或明确为 Complete/全集/整季包时命中
                    if any(tok in r_title_cf for tok in ("complete", "全集", "合集")) or bool(payload.get("is_season_pack")):
                        return True
        else:
            if not r_eps:
                return True
    return False


def _count_active_matching_stem(records: list[dict[str, Any]], target_stem: str) -> int:
    """统计活跃下载队列中与指定去集号压制词干完全一致的非失败任务数（用于识别下载器剥离集号后的多集同名目录任务）。"""
    if not target_stem or len(target_stem) < 12:
        return 0
    failed_states = {"failed", "fail", "error", "cancelled", "canceled", "aborted", "abort", "deleted", "delete"}
    done_states = {"seeding", "uploading", "completed", "finished", "done"}
    seen_hashes: set[str] = set()
    matched = 0
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        st = str(rec.get("state") or rec.get("status") or "").strip().lower()
        if st in failed_states or st in done_states:
            continue
        r_title = str(rec.get("torrent_name") or rec.get("title") or rec.get("name") or "").strip()
        r_stem = _normalize_release_stem(r_title, strip_episode=True)
        if not r_stem:
            continue
        if r_stem == target_stem or r_stem.endswith(" " + target_stem):
            h = str(rec.get("hash") or f"idx:{matched}:{r_title}").strip().lower()
            if h not in seen_hashes:
                seen_hashes.add(h)
                matched += 1
    return matched


def reconcile_resource_cache_with_active_downloads(
    res_cache: dict[str, Any],
    active_downloads: list[dict[str, Any]],
    dl_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """根据 MoviePilot 当前真实活跃下载队列对账修正本地补缺缓存，自动清除此前因回执超时/假失败残留的已入队分集。"""
    items_map = res_cache.get("items") if isinstance(res_cache, dict) and isinstance(res_cache.get("items"), dict) else res_cache
    if not isinstance(items_map, dict) or not isinstance(active_downloads, list):
        return {"updated_count": 0, "updated_items": []}

    combined_records = list(active_downloads) + list(dl_history or [])
    seen_ids: set[int] = set()
    updated_items: list[dict[str, Any]] = []

    for key, item in list(items_map.items()):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("sub_id")
        if raw_id is None or not str(raw_id).isdigit():
            continue
        sid = int(raw_id)
        if sid in seen_ids:
            continue
        st = str(item.get("audit_status") or "")
        sel_list = list(item.get("_selected_payloads") or [])
        unv_list = list(item.get("_pending_unverified_payloads") or [])
        if st not in ("downloadable", "unverified") or (not sel_list and not unv_list):
            continue
        seen_ids.add(sid)

        item_is_movie = str(item.get("media_type") or "").lower() == "movie"
        item_tid = str(item.get("tmdb_id") or item.get("tmdbid") or "").strip()
        item_name = str(item.get("name") or "")
        item_season = _subscription_season(item.get("season")) if not item_is_movie else None
        if not item_is_movie and item_season is None:
            continue

        all_pending = unv_list + sel_list
        # 统计该剧本次记录中各压制词干对应的总期望种子数（含之前已成功接收的分集）
        prev_receipts = list(item.get("last_torrent_receipts") or [])
        stem_expected_total: dict[str, int] = {}
        if prev_receipts:
            for r in prev_receipts:
                rs = _normalize_release_stem(str(r.get("title") or ""), strip_episode=True)
                if rs:
                    stem_expected_total[rs] = stem_expected_total.get(rs, 0) + 1
        else:
            for p in all_pending:
                ps = _normalize_release_stem(str((p.get("torrent_info") or {}).get("title") or ""), strip_episode=True)
                if ps:
                    stem_expected_total[ps] = stem_expected_total.get(ps, 0) + 1

        def _payload_confirmed(p: dict[str, Any], idx: int, *, check_history: bool) -> bool:
            cov = [] if item_is_movie else _extract_payload_covered_episodes(p, idx, item)
            recs = combined_records if check_history else active_downloads
            if _is_payload_in_mp_queue_or_history(
                {**p, "covered_episodes": cov},
                recs,
                item_is_movie=item_is_movie,
                item_tid=item_tid,
                item_name=item_name,
                item_season=item_season,
                covered_eps=cov,
                ignore_completed_seeding=not check_history,
            ):
                return True
            p_stem = _normalize_release_stem(str((p.get("torrent_info") or {}).get("title") or ""), strip_episode=True)
            exp_cnt = stem_expected_total.get(p_stem, 0)
            if p_stem and exp_cnt > 0 and _count_active_matching_stem(active_downloads, p_stem) >= exp_cnt:
                return True
            return False

        rem_unv = [p for i, p in enumerate(unv_list) if not _payload_confirmed(p, i, check_history=True)]
        rem_sel = [p for i, p in enumerate(sel_list) if not _payload_confirmed(p, i, check_history=False)]
        if len(rem_unv) == len(unv_list) and len(rem_sel) == len(sel_list):
            continue

        confirmed_eps: set[int] = set()
        for i, p in enumerate(unv_list):
            if p not in rem_unv and not item_is_movie:
                confirmed_eps.update(_extract_payload_covered_episodes(p, i, item))
        for i, p in enumerate(sel_list):
            if p not in rem_sel and not item_is_movie:
                confirmed_eps.update(_extract_payload_covered_episodes(p, i, item))

        item["_pending_unverified_payloads"] = rem_unv
        item["_selected_payloads"] = rem_sel
        if not rem_unv and not rem_sel:
            item["audit_status"] = "already_queued"
            ep_note = f"（已确认入队集号 {sorted(confirmed_eps)}）" if confirmed_eps else ""
            item["reason"] = f"经与 MoviePilot 实时下载队列对账，所选补缺任务均已在下载队列中{ep_note}"
        else:
            rem_eps: set[int] = set()
            for i, p in enumerate(rem_unv + rem_sel):
                if not item_is_movie:
                    rem_eps.update(_extract_payload_covered_episodes(p, i, item))
            # 同步裁剪展示用的 selected_torrents 列表，仅保留仍未入队的候选
            rem_titles = {
                str((p.get("torrent_info") or {}).get("title") or p.get("title") or "").strip()
                for p in (rem_unv + rem_sel)
            }
            if item.get("selected_torrents") and rem_titles:
                item["selected_torrents"] = [
                    st_row for st_row in item["selected_torrents"]
                    if str(st_row.get("title") or "").strip() in rem_titles
                ]
            item["audit_status"] = "unverified" if rem_unv else "downloadable"
            item["reason"] = (
                f"经队列对账已确认集号 {sorted(confirmed_eps)} 在下载中；尚余集号 {sorted(rem_eps)} 待补推"
                if confirmed_eps and rem_eps
                else item.get("reason") or ""
            )
        _store_item_in_resource_cache(res_cache, item)
        updated_items.append({
            "sub_id": sid,
            "name": item_name,
            "season": item_season,
            "new_status": item["audit_status"],
            "confirmed_episodes": sorted(confirmed_eps),
            "remaining_count": len(rem_unv) + len(rem_sel),
        })

    return {"updated_count": len(updated_items), "updated_items": updated_items}


async def sync_resource_cache_with_mp_queue(db: AsyncSession) -> dict[str, Any]:
    """实时连接 MoviePilot 下载队列与历史记录，自动校准本地补缺资源缓存中已入队条目的状态。"""
    mp = MoviePilotClient()
    try:
        active_downloads = await mp.get_active_downloads()
        dl_history = await mp.get_download_history(page=1, count=80) if hasattr(mp, "get_download_history") else []
    finally:
        await mp.close()

    res_cache = await load_resource_audit_cache(db)
    rec_out = reconcile_resource_cache_with_active_downloads(
        res_cache,
        list(active_downloads or []),
        list(dl_history or []),
    )
    if rec_out.get("updated_count", 0) > 0:
        await save_resource_audit_cache(db, res_cache)
        await db.commit()
    return {"ok": True, **rec_out}


async def execute_batch_subscription_gap_fill(
    db: AsyncSession,
    *,
    audit_id: str | None = None,
    sub_ids: list[int],
) -> dict[str, Any]:
    """针对前面已通过 MoviePilot 搜寻出的合格站点资源，一键批量推送补缺下载。

    严格遵循逐种子回执与实际覆盖集号约束：
    - 区分「明确接收 (accepted)」「明确拒绝 (rejected)」「结果待确认 (unverified)」；
    - 仅对明确接收的集号清理冲突整理历史（explicit_only=True，保护同季其他集记录）；
    - 提交超时等结果待确认情况先核对队列与下载记录，保留原请求供后续复查，严禁立即换种重推防重复下载。
    """
    target_set = {int(x) for x in (sub_ids or []) if str(x).isdigit()}
    if not target_set:
        return {"ok": False, "message": "未勾选任何需要推送下载的作品"}

    job = None
    if audit_id and audit_id != "unified":
        job = _audit_jobs.get(audit_id)
        if not job:
            return {"ok": False, "message": "本次梳理记录已失效，请重新梳理后推送"}

    res_cache = await load_resource_audit_cache(db)
    snap = await load_unified_snapshot(db)
    snap_map = {
        int(row["id"]): row for row in (snap or {}).get("subscriptions", [])
        if str(row.get("id")).isdigit() and int(row["id"]) in target_set
    }
    targets: list[dict[str, Any]] = []
    poisoned_blocked = False
    if job is not None:
        targets = [
            item
            for item in job.get("items", [])
            if int(item.get("id") or 0) in target_set
            and item.get("audit_status") in ("downloadable", "unverified")
            and (item.get("_selected_payloads") or item.get("_pending_unverified_payloads"))
            and (item.get("media_type") == "movie" or _subscription_season(item.get("season")))
        ]
    else:
        for sid in target_set:
            s_meta = snap_map.get(sid) or {}
            hit = _lookup_item_in_resource_cache(
                res_cache,
                sub_id=sid,
                media_type=s_meta.get("media_type"),
                tmdb_id=s_meta.get("tmdb_id"),
                season=s_meta.get("season"),
            )
            if hit and str(hit.get("reason") or "").startswith("旧缓存缺少"):
                poisoned_blocked = True
                continue
            if (
                s_meta and s_meta.get("tmdb_id") and hit
                and hit.get("audit_status") in ("downloadable", "unverified")
                and (hit.get("_selected_payloads") or hit.get("_pending_unverified_payloads"))
            ):
                targets.append(hit)

    if not targets:
        if poisoned_blocked:
            return {
                "ok": False,
                "message": "所选条目旧版缓存命中了同名异片或缺少有效媒体识别信息（已自动拦截以防误下及 MP 500），请先点击「查询最新订阅数据」重新核验",
            }
        return {"ok": False, "message": "所选条目中没有已搜到合格种子的可下载方案，请先执行「查询最新订阅数据」"}

    total_targets = len(targets)
    update_batch_action_progress(
        action_type="gap_fill_push",
        action_label="批量补缺下载推送",
        status="running",
        total=total_targets,
        processed=0,
        success_count=0,
        fail_count=0,
        progress_pct=0,
        current_title="",
        message=f"正在准备向 MoviePilot 批量推送 {total_targets} 部作品的补缺下载任务...",
    )

    mp = MoviePilotClient()
    tmdb_fallback: TMDBClient | None = None
    fallback_category_plans: dict[str, dict[str, Any]] | None = None
    pushed_count = 0
    partial_count = 0
    unverified_count = 0
    retried_success_count = 0
    skipped_active_count = 0
    failed_count = 0
    cleared_transfer_total = 0
    cache_dirty = False
    details: list[dict[str, Any]] = []
    pending_op_logs: list[OperationLog] = []
    cached_download_history: list[dict[str, Any]] | None = None
    is_mock_mp = hasattr(mp.get_active_downloads, "assert_awaited")

    async def _get_dl_history(force: bool = False) -> list[dict[str, Any]]:
        nonlocal cached_download_history
        if cached_download_history is None or force:
            if hasattr(mp, "get_download_history"):
                try:
                    cached_download_history = list(await mp.get_download_history(page=1, count=50) or [])
                except Exception:
                    cached_download_history = []
            else:
                cached_download_history = []
        return cached_download_history

    async def _submit_payloads_with_receipts(
        payloads: list[dict[str, Any]],
        *,
        item: dict[str, Any],
        item_is_movie: bool,
        item_tid: str,
        item_name: str,
        item_season: int | None,
        cur_active_downloads: list[dict[str, Any]],
    ) -> dict[str, Any]:
        nonlocal active_downloads
        receipts: list[dict[str, Any]] = []
        accepted_eps: set[int] = set()
        rejected_eps: set[int] = set()
        unverified_eps: set[int] = set()
        accepted_payloads: list[dict[str, Any]] = []
        rejected_payloads: list[dict[str, Any]] = []
        unverified_payloads: list[dict[str, Any]] = []
        already_queued_count = 0
        sites_seen: list[str] = []
        p_titles: list[str] = []
        errs: list[str] = []
        failed_keys: set[tuple[str, str]] = set()
        submitted_attempts_in_item = 0

        # 统计当前作品同压制词干的批次总种子数，用于识别下载器剥离集号后的多集同名目录任务
        batch_stem_totals: dict[str, int] = {}
        for pl in payloads:
            ps = _normalize_release_stem(str((pl.get("torrent_info") or {}).get("title") or pl.get("title") or ""), strip_episode=True)
            if ps:
                batch_stem_totals[ps] = batch_stem_totals.get(ps, 0) + 1

        async def _recheck_landed_in_mp(
            enriched_pl: dict[str, Any],
            t_title_str: str,
            cov_ep_list: list[int],
            hashes_before: set[str],
        ) -> bool:
            nonlocal active_downloads, cur_active_downloads
            if not is_mock_mp and _POST_SUBMIT_RECONCILE_DELAY_SECONDS > 0:
                await asyncio.sleep(_POST_SUBMIT_RECONCILE_DELAY_SECONDS)
            try:
                fresh_q = await mp.get_active_downloads()
                if isinstance(fresh_q, list):
                    active_downloads = fresh_q
                    cur_active_downloads = fresh_q
            except Exception:
                fresh_q = cur_active_downloads
            dl_hist = await _get_dl_history(force=True)
            if _is_payload_in_mp_queue_or_history(
                enriched_pl,
                list(fresh_q or []) + list(dl_hist or []),
                item_is_movie=item_is_movie,
                item_tid=item_tid,
                item_name=item_name,
                item_season=item_season,
                covered_eps=cov_ep_list,
                ignore_completed_seeding=False,
            ):
                return True
            # 二次判定：核对提交前后活跃队列是否新增了同压制词干的新 Hash（解决单集种子目录名无集号且 media=None 的假失败）
            p_stem = _normalize_release_stem(t_title_str, strip_episode=True)
            if p_stem and len(p_stem) >= 10:
                for rec in fresh_q or []:
                    if not isinstance(rec, dict):
                        continue
                    rh = str(rec.get("hash") or "").strip().lower()
                    if not rh or rh in hashes_before:
                        continue
                    r_title = str(rec.get("torrent_name") or rec.get("title") or rec.get("name") or "").strip()
                    r_stem = _normalize_release_stem(r_title, strip_episode=True)
                    if r_stem and (r_stem == p_stem or r_stem.endswith(" " + p_stem) or p_stem in r_stem):
                        return True
            return False

        for p_idx, payload in enumerate(payloads):
            m_info = payload.get("media_info") or {}
            t_info = payload.get("torrent_info") or {}
            cov_eps = [] if item_is_movie else _extract_payload_covered_episodes(payload, p_idx, item)
            enriched_payload = {
                **payload,
                "covered_episodes": cov_eps,
            }
            site_label = str(
                payload.get("site_name") or t_info.get("site_name") or t_info.get("site") or "PT"
            ).strip()
            if site_label and site_label not in sites_seen:
                sites_seen.append(site_label)
            t_title = str(t_info.get("title") or payload.get("title") or item_name).strip()
            m_title = str(m_info.get("title") or "").strip()
            if m_title:
                p_titles.append(m_title)
            pkey = (str(t_info.get("enclosure") or "").strip(), t_title)
            p_stem = _normalize_release_stem(t_title, strip_episode=True)

            # 若该具体种子已在当前队列（或下载历史对账命中原待确认请求），直接免重推
            check_records = list(cur_active_downloads)
            if payload.get("_was_unverified"):
                check_records = check_records + await _get_dl_history()
            stem_all_present = (
                bool(p_stem)
                and batch_stem_totals.get(p_stem, 0) > 0
                and _count_active_matching_stem(cur_active_downloads, p_stem) >= batch_stem_totals[p_stem]
            )
            if stem_all_present or _is_payload_in_mp_queue_or_history(
                enriched_payload,
                check_records,
                item_is_movie=item_is_movie,
                item_tid=item_tid,
                item_name=item_name,
                item_season=item_season,
                covered_eps=cov_eps,
                ignore_completed_seeding=not bool(payload.get("_was_unverified")),
            ):
                already_queued_count += 1
                receipts.append({
                    "title": t_title,
                    "site": site_label,
                    "covered_episodes": cov_eps,
                    "status": "already_queued",
                    "message": "队列或下载记录中已找到原任务，跳过重复推送",
                })
                continue

            if submitted_attempts_in_item > 0 and not is_mock_mp and _MULTI_TORRENT_SUBMIT_PACE_SECONDS > 0:
                await asyncio.sleep(_MULTI_TORRENT_SUBMIT_PACE_SECONDS)
            submitted_attempts_in_item += 1

            hashes_before_submit = {
                str(r.get("hash") or "").strip().lower()
                for r in (cur_active_downloads or [])
                if isinstance(r, dict) and r.get("hash")
            }

            try:
                reply = await mp.submit_download(m_info, t_info)
                if isinstance(reply, dict) and reply.get("success") is True:
                    accepted_payloads.append(enriched_payload)
                    accepted_eps.update(cov_eps)
                    receipts.append({
                        "title": t_title,
                        "site": site_label,
                        "covered_episodes": cov_eps,
                        "status": "accepted",
                        "message": sanitize_text_no_secrets(str(reply.get("message") or "MoviePilot 已接收")),
                    })
                else:
                    raw_msg = str(reply.get("message") if isinstance(reply, dict) else reply or "MP 未返回成功")
                    msg = sanitize_text_no_secrets(raw_msg)
                    if _is_reconcilable_submit_failure(msg) and await _recheck_landed_in_mp(
                        enriched_payload, t_title, cov_eps, hashes_before_submit
                    ):
                        accepted_payloads.append(enriched_payload)
                        accepted_eps.update(cov_eps)
                        receipts.append({
                            "title": t_title,
                            "site": site_label,
                            "covered_episodes": cov_eps,
                            "status": "accepted",
                            "confirmed_after_reject": True,
                            "message": f"MP 返回「{msg}」，但经实时复核下载队列已确认任务入队下载",
                        })
                    else:
                        rejected_payloads.append(enriched_payload)
                        rejected_eps.update(cov_eps)
                        errs.append(f"[{site_label}] {msg}")
                        failed_keys.add(pkey)
                        receipts.append({
                            "title": t_title,
                            "site": site_label,
                            "covered_episodes": cov_eps,
                            "status": "rejected",
                            "message": msg,
                        })
            except Exception as exc:
                clean_err = sanitize_text_no_secrets(str(exc))
                if _is_uncertain_submit_error(exc):
                    # 提交超时或传输未知：延迟后核对最新活跃队列与下载历史，防止 MP 实际已接收后重复推送
                    found_in_mp = await _recheck_landed_in_mp(
                        enriched_payload, t_title, cov_eps, hashes_before_submit
                    )
                    if found_in_mp:
                        accepted_payloads.append(enriched_payload)
                        accepted_eps.update(cov_eps)
                        receipts.append({
                            "title": t_title,
                            "site": site_label,
                            "covered_episodes": cov_eps,
                            "status": "accepted",
                            "confirmed_after_timeout": True,
                            "message": "提交响应超时，经核对队列/下载记录已找到原任务，确认接收",
                        })
                    else:
                        unverified_payload = {
                            **enriched_payload,
                            "_was_unverified": True,
                            "submitted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                        unverified_payloads.append(unverified_payload)
                        unverified_eps.update(cov_eps)
                        u_msg = f"提交超时，结果待确认（{clean_err}）；已保留原请求供后续复查，暂不换种重推"
                        errs.append(f"[{site_label}] {u_msg}")
                        receipts.append({
                            "title": t_title,
                            "site": site_label,
                            "covered_episodes": cov_eps,
                            "status": "unverified",
                            "message": u_msg,
                        })
                elif _is_reconcilable_submit_failure(clean_err) and await _recheck_landed_in_mp(
                    enriched_payload, t_title, cov_eps, hashes_before_submit
                ):
                    accepted_payloads.append(enriched_payload)
                    accepted_eps.update(cov_eps)
                    receipts.append({
                        "title": t_title,
                        "site": site_label,
                        "covered_episodes": cov_eps,
                        "status": "accepted",
                        "confirmed_after_reject": True,
                        "message": f"MP 返回「{clean_err}」，但经实时复核下载队列已确认任务入队下载",
                    })
                else:
                    rejected_payloads.append(enriched_payload)
                    rejected_eps.update(cov_eps)
                    errs.append(f"[{site_label}] {clean_err}")
                    failed_keys.add(pkey)
                    receipts.append({
                        "title": t_title,
                        "site": site_label,
                        "covered_episodes": cov_eps,
                        "status": "rejected",
                        "message": clean_err,
                    })

        return {
            "receipts": receipts,
            "accepted_payloads": accepted_payloads,
            "rejected_payloads": rejected_payloads,
            "unverified_payloads": unverified_payloads,
            "already_queued_count": already_queued_count,
            "accepted_episodes": sorted(accepted_eps),
            "rejected_episodes": sorted(rejected_eps - accepted_eps),
            "unverified_episodes": sorted(unverified_eps - accepted_eps),
            "sites_seen": sites_seen,
            "payload_titles": p_titles,
            "errors": errs,
            "failed_keys": failed_keys,
        }

    try:
        try:
            active_downloads = await mp.get_active_downloads()
        except Exception:
            msg = "未能读取 MoviePilot 活跃下载队列，本次未推送。请恢复连接后重试。"
            update_batch_action_progress(status="failed", fail_count=total_targets, message=msg)
            return {"ok": False, "message": msg, "pushed_count": 0, "failed_count": total_targets}

        for idx, item in enumerate(targets):
            item_name = str(item.get("name") or f"#{item.get('id')}")
            item_is_movie = str(item.get("media_type") or "").lower() == "movie"
            item_tid = str(item.get("tmdb_id") or item.get("tmdbid") or "").strip()
            item_season = _subscription_season(item.get("season")) if not item_is_movie else None
            if not item_is_movie and item_season is None:
                failed_count += 1
                details.append({"sub_id": item["id"], "name": item_name, "ok": False,
                                "status": "rejected", "error": "未确认季号，未推送"})
                continue

            update_batch_action_progress(
                processed=idx,
                current_title=item_name,
                progress_pct=int(100 * idx / max(1, total_targets)),
                message=f"正在推送第 {idx + 1}/{total_targets} 部（已完成 {idx} 部）：《{item_name}》...",
            )

            # 组装待处理种子：优先核对上次提交超时的 _pending_unverified_payloads，再拼接尚未推送的 _selected_payloads
            prev_unverified = list(item.get("_pending_unverified_payloads") or [])
            base_selected = list(item.get("_selected_payloads") or [])
            if prev_unverified:
                seen_pkeys = {
                    (
                        str((p.get("torrent_info") or {}).get("enclosure") or "").strip(),
                        str((p.get("torrent_info") or {}).get("title") or "").strip(),
                    )
                    for p in prev_unverified
                }
                combined_payloads = [
                    {**p, "_was_unverified": True} for p in prev_unverified
                ] + [
                    p
                    for p in base_selected
                    if (
                        str((p.get("torrent_info") or {}).get("enclosure") or "").strip(),
                        str((p.get("torrent_info") or {}).get("title") or "").strip(),
                    )
                    not in seen_pkeys
                ]
            else:
                combined_payloads = base_selected

            # 电影或单整季包在无待核对分集时，若整部已在活跃队列则直接跳过
            if item_is_movie and _is_movie_in_active_downloads(active_downloads, item_tid, item_name):
                skipped_active_count += 1
                item["audit_status"] = "already_queued"
                item["_pending_unverified_payloads"] = []
                item["reason"] = "该电影当前已在 MoviePilot 活跃下载队列中，已跳过重复推送"
                _store_item_in_resource_cache(res_cache, item)
                cache_dirty = True
                details.append({
                    "sub_id": item["id"],
                    "name": item["name"],
                    "ok": True,
                    "status": "already_queued",
                    "skipped_active": True,
                    "pushed": 0,
                    "cleared_transfer_count": 0,
                    "torrent_receipts": [],
                })
                continue

            if (
                not item_is_movie
                and not prev_unverified
                and len(combined_payloads) <= 1
                and _is_tv_season_in_active_downloads(active_downloads, item_tid, item_name, item_season)
                and not _extract_payload_covered_episodes(combined_payloads[0], 0, item)
            ):
                skipped_active_count += 1
                item["audit_status"] = "already_queued"
                item["reason"] = f"该剧 S{(item_season):02d} 当前已在 MoviePilot 活跃下载队列中，已跳过重复推送"
                _store_item_in_resource_cache(res_cache, item)
                cache_dirty = True
                details.append({
                    "sub_id": item["id"],
                    "name": item["name"],
                    "ok": True,
                    "status": "already_queued",
                    "skipped_active": True,
                    "pushed": 0,
                    "cleared_transfer_count": 0,
                    "torrent_receipts": [],
                })
                continue

            outcome = await _submit_payloads_with_receipts(
                combined_payloads,
                item=item,
                item_is_movie=item_is_movie,
                item_tid=item_tid,
                item_name=item_name,
                item_season=item_season,
                cur_active_downloads=active_downloads,
            )

            sub_accepted = len(outcome["accepted_payloads"])
            sub_rejected = len(outcome["rejected_payloads"])
            sub_unverified = len(outcome["unverified_payloads"])
            sub_already_q = int(outcome["already_queued_count"])
            sub_errs = list(outcome["errors"])
            sites_tried = list(outcome["sites_seen"])
            payload_titles = list(outcome["payload_titles"])
            failed_keys = set(outcome["failed_keys"])
            accepted_eps = set(outcome["accepted_episodes"])
            receipts = list(outcome["receipts"])
            retried_live = False

            # 若所有待推项均已在队列或下载记录中找到（如上次超时任务本次复查确认已在队列），不再重复推送
            if sub_accepted == 0 and sub_rejected == 0 and sub_unverified == 0 and sub_already_q > 0:
                skipped_active_count += 1
                item["audit_status"] = "already_queued"
                item["_pending_unverified_payloads"] = []
                item["reason"] = "经核对 MoviePilot 队列/下载记录，原任务已在下载中，无需重复推送"
                _store_item_in_resource_cache(res_cache, item)
                cache_dirty = True
                details.append({
                    "sub_id": item["id"],
                    "name": item["name"],
                    "ok": True,
                    "status": "already_queued",
                    "skipped_active": True,
                    "pushed": 0,
                    "cleared_transfer_count": 0,
                    "torrent_receipts": receipts,
                })
                continue

            # 仅当全部候选均被【明确拒绝】（0 接收、0 待确认、0 已在队列）时，才允许实时重搜换种重试；
            # 一旦存在提交超时（unverified），严禁立即换种以防重复下载！
            if (
                sub_accepted == 0
                and sub_unverified == 0
                and sub_already_q == 0
                and sub_rejected > 0
                and item_tid.isdigit()
            ):
                log.warning(
                    "[订阅补缺 %s] 缓存种子被明确拒绝（站点: %s），自动触发实时重搜回退: %s",
                    item_name,
                    "/".join(sites_tried) or "未知",
                    "; ".join(sub_errs),
                )
                try:
                    if fallback_category_plans is None:
                        fallback_category_plans = {}
                        for cat_key in ("non_anime", "anime"):
                            try:
                                fallback_category_plans[cat_key] = await resolve_category_gap_fill_sites(
                                    db, mp, cat_key
                                )
                            except Exception:
                                fallback_category_plans[cat_key] = {"ready": False}
                    if tmdb_fallback is None:
                        tmdb_fallback = TMDBClient()

                    s_snap = snap_map.get(int(item["id"])) or {}
                    retry_sub: dict[str, Any] = dict(s_snap)
                    retry_sub.setdefault("id", item["id"])
                    retry_sub.setdefault("name", item_name)
                    retry_sub.setdefault("year", item.get("year") or "")
                    if s_snap.get("cd2_paths") and "cd2_paths" not in retry_sub:
                        retry_sub["cd2_paths"] = list(s_snap["cd2_paths"])
                    if s_snap.get("tmdb_genre_ids") and "tmdb_genre_ids" not in retry_sub:
                        retry_sub["tmdb_genre_ids"] = list(s_snap["tmdb_genre_ids"])
                    retry_sub["type"] = "电影" if item_is_movie else "电视剧"
                    retry_sub["media_type"] = "movie" if item_is_movie else "tv"
                    retry_sub["tmdbid"] = int(item_tid)
                    retry_sub["tmdb_id"] = int(item_tid)
                    if not item_is_movie:
                        retry_sub["season"] = item_season
                        if item.get("total_episodes"):
                            retry_sub["total_episode"] = item["total_episodes"]
                        if item.get("cd2_verified") is not None:
                            retry_sub["cd2_verified"] = bool(item["cd2_verified"])
                        if s_snap.get("cd2_episode_numbers") is not None:
                            retry_sub["cd2_episode_numbers"] = list(s_snap["cd2_episode_numbers"])
                        elif item.get("missing_episodes") and item.get("total_episodes"):
                            miss_set = set(item["missing_episodes"])
                            retry_sub["cd2_episode_numbers"] = [
                                e for e in range(1, int(item["total_episodes"]) + 1) if e not in miss_set
                            ]
                            retry_sub["cd2_total_episodes"] = len(retry_sub["cd2_episode_numbers"])

                    settings = get_settings()
                    fresh_item = await _audit_single_subscription_item(
                        retry_sub,
                        mp=mp,
                        tmdb=tmdb_fallback,
                        category_plans=fallback_category_plans,
                        active_downloads=active_downloads,
                        sem=asyncio.Semaphore(1),
                        is_aborted_fn=lambda: False,
                        min_seeders=max(1, int(settings.gap_fill_min_seeders or 2)),
                        tier_ratio=0.10,
                        min_slack=1,
                        min_resolution="any",
                        require_chinese=False,
                    )
                    if fresh_item and fresh_item.get("audit_status") == "downloadable" and fresh_item.get("_selected_payloads"):
                        fresh_payloads = [
                            p
                            for p in fresh_item.get("_selected_payloads") or []
                            if (
                                str((p.get("torrent_info") or {}).get("enclosure") or "").strip(),
                                str((p.get("torrent_info") or {}).get("title") or "").strip(),
                            )
                            not in failed_keys
                        ]
                        if fresh_payloads:
                            retried_live = True
                            r_out = await _submit_payloads_with_receipts(
                                fresh_payloads,
                                item=fresh_item,
                                item_is_movie=item_is_movie,
                                item_tid=item_tid,
                                item_name=item_name,
                                item_season=item_season,
                                cur_active_downloads=active_downloads,
                            )
                            for s_lbl in r_out["sites_seen"]:
                                if s_lbl not in sites_tried:
                                    sites_tried.append(s_lbl)
                            receipts.extend(r_out["receipts"])
                            if len(r_out["accepted_payloads"]) > 0 or len(r_out["unverified_payloads"]) > 0:
                                sub_accepted = len(r_out["accepted_payloads"])
                                sub_rejected = len(r_out["rejected_payloads"])
                                sub_unverified = len(r_out["unverified_payloads"])
                                accepted_eps.update(r_out["accepted_episodes"])
                                outcome = r_out
                                if sub_accepted > 0:
                                    retried_success_count += 1
                                payload_titles = r_out["payload_titles"] or payload_titles
                                item["selected_torrents"] = fresh_item.get("selected_torrents") or []
                                item["plan_summary"] = fresh_item.get("plan_summary") or ""
                                item["_selected_payloads"] = fresh_payloads
                                item["checked_at"] = fresh_item.get("checked_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            elif r_out["errors"]:
                                sub_errs.append("实时重搜重试仍失败：" + "; ".join(r_out["errors"]))
                    elif fresh_item and fresh_item.get("audit_status") == "no_resource":
                        retried_live = True
                        fresh_reason = str(fresh_item.get("reason") or "实时重搜当前无合格可用资源")
                        sub_errs.append(f"实时重搜结果：{fresh_reason}")
                        item["audit_status"] = "no_resource"
                        item["reason"] = fresh_reason
                        item["plan_summary"] = ""
                        item["selected_torrents"] = []
                        item["_selected_payloads"] = []
                        item["_pending_unverified_payloads"] = []
                        item["checked_at"] = fresh_item.get("checked_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        _store_item_in_resource_cache(res_cache, item)
                        cache_dirty = True
                except Exception as retry_exc:
                    log.warning("[订阅补缺 %s] 失败后实时重搜异常: %s", item_name, retry_exc)

            # 仅对【明确接收 (accepted)】的覆盖集号清理冲突整理历史（explicit_only=True，保护同季其他集记录）
            item_cleared_transfer = 0
            sorted_accepted_eps = sorted(accepted_eps)
            if sub_accepted > 0 and not item_is_movie and sorted_accepted_eps and hasattr(mp, "clear_transfer_history_for_episodes"):
                try:
                    aliases = list(dict.fromkeys([t for t in [item_name, *payload_titles] if t]))
                    try:
                        clean_res = await mp.clear_transfer_history_for_episodes(
                            title=item_name,
                            season=item_season,
                            episodes=sorted_accepted_eps,
                            explicit_only=True,
                            tmdb_id=item_tid or None,
                            title_aliases=aliases,
                        )
                    except TypeError:
                        clean_res = await mp.clear_transfer_history_for_episodes(
                            title=item_name,
                            season=item_season,
                            episodes=sorted_accepted_eps,
                            explicit_only=True,
                        )
                    if isinstance(clean_res, dict):
                        item_cleared_transfer = int(clean_res.get("cleared_count") or 0)
                        cleared_transfer_total += item_cleared_transfer
                        if item_cleared_transfer > 0:
                            log.info(
                                "[订阅补缺 %s S%02d] 仅针对已接收集号 %s 清理了 %d 条冲突转移记录（保护同季其他集）",
                                item_name,
                                item_season,
                                sorted_accepted_eps,
                                item_cleared_transfer,
                            )
                except Exception as clean_err:
                    log.warning(
                        "[订阅补缺 %s] 清理指定集号转移历史异常（不阻断下载）: %s",
                        item_name,
                        clean_err,
                    )

            # 区分完全接收、部分接收、待确认与全部失败，持久化未决原请求供后续复查
            has_partial_issue = (sub_rejected > 0 or sub_unverified > 0)
            if sub_accepted > 0 and not has_partial_issue:
                pushed_count += 1
                item_status = "accepted"
                item["audit_status"] = "already_queued"
                item["_pending_unverified_payloads"] = []
                item["reason"] = (
                    f"已成功接收 {sub_accepted} 个补缺种子"
                    + (f"（覆盖集号 {sorted_accepted_eps}）" if sorted_accepted_eps else "")
                    + ("（原缓存失效，已自动重搜换种成功）" if retried_live else "")
                    + (f"（已清理对应集 {item_cleared_transfer} 条冲突整理记录）" if item_cleared_transfer > 0 else "")
                )
            elif sub_accepted > 0 and has_partial_issue:
                pushed_count += 1
                partial_count += 1
                if sub_unverified > 0:
                    unverified_count += 1
                item_status = "partial"
                item["audit_status"] = "unverified" if sub_unverified > 0 else "downloadable"
                item["_pending_unverified_payloads"] = list(outcome["unverified_payloads"])
                item["_selected_payloads"] = list(outcome["rejected_payloads"])
                parts_desc = [f"已接收 {sub_accepted} 个（集号 {sorted_accepted_eps}）"]
                if sub_unverified > 0:
                    parts_desc.append(f"待确认 {sub_unverified} 个（集号 {outcome['unverified_episodes']}）")
                if sub_rejected > 0:
                    parts_desc.append(f"被拒绝 {sub_rejected} 个（集号 {outcome['rejected_episodes']}）")
                item["reason"] = "部分推送完成：" + "，".join(parts_desc)
            elif sub_unverified > 0:
                unverified_count += 1
                item_status = "unverified"
                item["audit_status"] = "unverified"
                item["_pending_unverified_payloads"] = list(outcome["unverified_payloads"])
                item["_selected_payloads"] = list(outcome["rejected_payloads"])
                item["reason"] = (
                    f"提交超时，{sub_unverified} 个种子结果待确认"
                    + (f"（另有 {sub_rejected} 个种子被拒绝）" if sub_rejected > 0 else "")
                    + "；已保留原请求，再次推送前将先核对队列防重"
                )
            else:
                failed_count += 1
                item_status = "rejected"

            item["last_torrent_receipts"] = receipts
            _store_item_in_resource_cache(res_cache, item)
            cache_dirty = True

            if sub_accepted > 0 or sub_unverified > 0:
                # 延后至全部网络请求结束后统一短事务写入，避免循环内 SELECT 触发 autoflush 导致 SQLite 长时间写锁
                pending_op_logs.append(OperationLog(
                    action="subscription_gap_fill_push",
                    status="completed" if (sub_accepted > 0 and not has_partial_issue) else "partial",
                    detail_json=json.dumps({
                        "audit_id": audit_id or "unified",
                        "sub_id": item["id"],
                        "name": item["name"],
                        "media_type": item["media_type"],
                        "season": item.get("season"),
                        "status": item_status,
                        "pushed_torrents": sub_accepted,
                        "rejected_torrents": sub_rejected,
                        "unverified_torrents": sub_unverified,
                        "accepted_episodes": sorted_accepted_eps,
                        "rejected_episodes": outcome["rejected_episodes"],
                        "unverified_episodes": outcome["unverified_episodes"],
                        "retried_live": retried_live,
                        "cleared_transfer_count": item_cleared_transfer,
                        "torrent_receipts": receipts,
                    }, ensure_ascii=False),
                ))
                details.append({
                    "sub_id": item["id"],
                    "name": item["name"],
                    "ok": sub_accepted > 0 and sub_rejected == 0 and sub_unverified == 0,
                    "status": item_status,
                    "pushed": sub_accepted,
                    "accepted_count": sub_accepted,
                    "rejected_count": sub_rejected,
                    "unverified_count": sub_unverified,
                    "accepted_episodes": sorted_accepted_eps,
                    "rejected_episodes": outcome["rejected_episodes"],
                    "unverified_episodes": outcome["unverified_episodes"],
                    "sites": sites_tried,
                    "retried_live": retried_live,
                    "cleared_transfer_count": item_cleared_transfer,
                    "torrent_receipts": receipts,
                    "error": "; ".join(sub_errs) if sub_errs else "",
                })
            else:
                err_text = "; ".join(sub_errs) or "推送失败"
                log.warning(
                    "[订阅补缺 %s] 推送最终失败（站点: %s）: %s",
                    item_name,
                    "/".join(sites_tried) or "未知",
                    err_text,
                )
                details.append({
                    "sub_id": item["id"],
                    "name": item["name"],
                    "ok": False,
                    "status": "rejected",
                    "pushed": 0,
                    "accepted_count": 0,
                    "rejected_count": sub_rejected,
                    "unverified_count": 0,
                    "accepted_episodes": [],
                    "rejected_episodes": outcome["rejected_episodes"],
                    "unverified_episodes": [],
                    "sites": sites_tried,
                    "retried_live": retried_live,
                    "cleared_transfer_count": 0,
                    "torrent_receipts": receipts,
                    "error": err_text,
                })

            update_batch_action_progress(
                processed=idx + 1,
                success_count=pushed_count,
                fail_count=failed_count,
                progress_pct=min(99, int(100 * (idx + 1) / max(1, total_targets))),
                message=(
                    f"已完成 {idx + 1}/{total_targets} 部：《{item_name}》 "
                    f"(已接收 {pushed_count} · 待确认 {unverified_count} · 失败 {failed_count})"
                ),
            )

        if cache_dirty or pending_op_logs or pushed_count > 0 or unverified_count > 0 or skipped_active_count > 0:
            for op_entry in pending_op_logs:
                db.add(op_entry)
            await save_resource_audit_cache(db, res_cache)
            await db.commit()

        summary_parts = [f"接收成功 {pushed_count} 部"]
        if partial_count > 0:
            summary_parts.append(f"其中 {partial_count} 部为部分成功")
        if unverified_count > 0:
            summary_parts.append(f"结果待确认 {unverified_count} 部（已保留原请求防重）")
        if retried_success_count > 0:
            summary_parts.append(f"换种重试成功 {retried_success_count} 部")
        if cleared_transfer_total > 0:
            summary_parts.append(f"按已接收集号清理冲突整理记录 {cleared_transfer_total} 条")
        if skipped_active_count > 0:
            summary_parts.append(f"已在队列跳过 {skipped_active_count} 部")
        if failed_count > 0:
            summary_parts.append(f"拒绝/失败 {failed_count} 部")
        msg = "批量补缺推送结果：" + "，".join(summary_parts)

        update_batch_action_progress(
            status="completed",
            processed=total_targets,
            success_count=pushed_count,
            fail_count=failed_count,
            progress_pct=100,
            message=msg,
        )
        return {
            "ok": (pushed_count > 0 or skipped_active_count > 0) and not (failed_count or unverified_count or partial_count),
            "partial_success": bool((pushed_count or skipped_active_count) and (failed_count or unverified_count or partial_count)),
            "pushed_count": pushed_count,
            "partial_count": partial_count,
            "unverified_count": unverified_count,
            "retried_success_count": retried_success_count,
            "skipped_active_count": skipped_active_count,
            "cleared_transfer_count": cleared_transfer_total,
            "failed_count": failed_count,
            "message": msg,
            "details": details,
        }
    except Exception as exc:
        update_batch_action_progress(
            status="failed",
            message=f"批量补缺下载异常: {exc}",
        )
        raise
    finally:
        await mp.close()
        if tmdb_fallback is not None:
            await tmdb_fallback.close()
