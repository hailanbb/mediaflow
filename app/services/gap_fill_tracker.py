"""逐集补缺持久化追踪、对账入库与真实待补计算引擎。

核心原则：
1. 按稳定季键 `(task_id, season_path, identity_key)` 持久化，重检重建 SeasonRecord.id 后仍自动继承，更换作品或映射口径后自动审计隔离（superseded）；
2. 在调起 MP 提交前先落盘意图（intent_submitting），提交后立即落盘脱敏回执（绝不落盘站点 passkey/cookie/私有下载链接）；
3. 默认待补清单严格扣除 `accepted/queued/transfer_pending/submitted_unverified`，保留未命中与部分失败集，支持同页切换“已推送待入库”；
4. 支持一键“核对入库”，联合 MP 下载队列 + 整理队列 + 下载/转移历史 + 双库实体文件核对：已入库则收口，已取消且无实物则退回待补。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.moviepilot import parse_episode_str, parse_season_str
from app.core.identity_resolver import normalize_title_token, translate_search_to_local_episodes
from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task

# 会从“默认待补清单”扣除（阻断本轮及后续重复推种）的集状态
NO_RESOURCE_OUTCOMES = {"zero_hits", "low_seeders", "no_qualified_candidate", "wrong_identity"}

BLOCKING_GAP_FILL_STATES = {
    "intent_submitting",
    "queued",
    "transfer_pending",
    "submitted_unverified",
}

IN_FLIGHT_RECONCILE_STATES = {
    "intent_submitting",
    "queued",
    "transfer_pending",
    "submitted_unverified",
}


def sanitize_text_no_secrets(text: str | None) -> str:
    """过滤潜在站内 passkey/authkey/token 参数，绝不落盘或暴露给前端。"""
    if not text:
        return ""
    cleaned = re.sub(
        r"((?:[?&;\s]|^)(?:passkey|authkey|sign|token|key|secret|pwd|cookie)=)[^&\s;\"']+",
        r"\1[REDACTED]",
        str(text),
        flags=re.IGNORECASE,
    )
    return cleaned


def build_identity_key(
    show_name: str,
    tmdb_id: int | str | None,
    season_number: int,
    mapping: dict[str, Any] | None = None,
) -> str:
    """生成受作品与跨条目映射口径约束的稳定身份键。"""
    tid_str = str(tmdb_id).strip() if tmdb_id is not None and str(tmdb_id).strip().isdigit() else ""
    work_part = f"tmdb:{tid_str}" if tid_str else f"name:{normalize_title_token(show_name)}"
    if mapping and mapping.get("target_tmdb_id"):
        st = int(mapping["target_tmdb_id"])
        ss = int(mapping.get("target_season") or 1)
        nm = str(mapping.get("numbering_mode") or "independent")
        off = int(mapping.get("episode_offset") or 0)
        search_part = f"st:{st}:S{ss}:nm:{nm}:{off}"
    else:
        search_part = f"st:{tid_str or '0'}:S{int(season_number)}:nm:standard:0"
    return f"{work_part}|S{int(season_number)}|{search_part}"


def _norm_path(path: str | None) -> str:
    return (path or "").rstrip("/")


def _extract_mp_download_id(reply: Any) -> str:
    if not isinstance(reply, dict):
        return ""
    for key in ("download_id", "hash", "task_id", "id"):
        val = reply.get(key)
        if val:
            return sanitize_text_no_secrets(str(val))
    data = reply.get("data")
    if isinstance(data, dict):
        for key in ("download_id", "hash", "task_id", "id"):
            val = data.get(key)
            if val:
                return sanitize_text_no_secrets(str(val))
    return ""


async def supersede_changed_identity_records(
    db: AsyncSession,
    task_id: str,
    season_path: str,
    active_identity_key: str,
    new_season_record_id: str,
) -> None:
    """重检新建记录后关联旧记录；若作品或映射口径已改，旧推送标记 superseded 仅作审计不阻塞新口径。"""
    npath = _norm_path(season_path)
    ep_rows = (
        await db.execute(
            select(GapFillEpisode).where(
                GapFillEpisode.task_id == task_id,
                GapFillEpisode.season_path == npath,
                GapFillEpisode.state != "superseded",
            )
        )
    ).scalars().all()
    for row in ep_rows:
        if row.identity_key == active_identity_key:
            row.season_record_id = new_season_record_id
        else:
            row.state = "superseded"
            row.reason = f"{row.reason}（作品/季映射口径已变更，旧记录已自动归档审计）".strip("（）")

    run_rows = (
        await db.execute(
            select(GapFillSeasonRun).where(
                GapFillSeasonRun.task_id == task_id,
                GapFillSeasonRun.season_path == npath,
            )
        )
    ).scalars().all()
    for r in run_rows:
        if r.identity_key == active_identity_key:
            r.season_record_id = new_season_record_id


async def record_submit_intent(
    db: AsyncSession,
    rec: SeasonRecord,
    identity_key: str,
    episodes: list[int],
    *,
    batch_run_id: str,
    search_tmdb_id: int | None,
    search_season_number: int,
    numbering_mode: str,
    torrent_title: str,
    torrent_hash: str,
    site_id: str,
    site_name: str,
    size_bytes: int,
    seeders: int,
    covered_all: list[int],
    diag_summary: dict[str, Any],
) -> list[GapFillEpisode]:
    """在调用 MP submit_download 前先落盘逐集意图，防范提交中崩溃/超时造成状态丢失或重推。"""
    npath = _norm_path(rec.season_path)
    now_dt = datetime.now(timezone.utc)
    safe_title = sanitize_text_no_secrets(torrent_title)
    safe_diag = json.dumps(diag_summary, ensure_ascii=False)
    safe_covered = json.dumps(sorted(set(covered_all)))
    tid = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None

    created_or_updated: list[GapFillEpisode] = []
    for ep_num in sorted(set(episodes)):
        existing = (
            await db.execute(
                select(GapFillEpisode).where(
                    GapFillEpisode.task_id == rec.task_id,
                    GapFillEpisode.season_path == npath,
                    GapFillEpisode.identity_key == identity_key,
                    GapFillEpisode.episode_number == int(ep_num),
                )
            )
        ).scalar_one_or_none()

        if existing:
            existing.season_record_id = rec.id
            existing.show_name = rec.show_name
            existing.tmdb_id = tid
            existing.search_tmdb_id = search_tmdb_id
            existing.season_number = rec.season_number
            existing.search_season_number = search_season_number
            existing.numbering_mode = numbering_mode
            existing.batch_run_id = batch_run_id
            existing.submitted_at = now_dt
            existing.state = "intent_submitting"
            existing.outcome_code = "submitting"
            existing.reason = "正在向 MoviePilot 提交下载请求..."
            existing.torrent_hash = str(torrent_hash or "").casefold()[:120]
            existing.torrent_title = safe_title
            existing.site_id = str(site_id or "")[:64]
            existing.site_name = str(site_name or "")[:120]
            existing.size_bytes = int(size_bytes or 0)
            existing.seeders = int(seeders or 0)
            existing.covered_episodes_json = safe_covered
            existing.search_diag_json = safe_diag
            existing.is_legacy_inferred = False
            existing.updated_at = now_dt
            created_or_updated.append(existing)
        else:
            row = GapFillEpisode(
                task_id=rec.task_id,
                season_record_id=rec.id,
                season_path=npath,
                show_name=rec.show_name,
                tmdb_id=tid,
                search_tmdb_id=search_tmdb_id,
                season_number=rec.season_number,
                search_season_number=search_season_number,
                numbering_mode=numbering_mode,
                identity_key=identity_key,
                episode_number=int(ep_num),
                batch_run_id=batch_run_id,
                submitted_at=now_dt,
                state="intent_submitting",
                outcome_code="submitting",
                reason="正在向 MoviePilot 提交下载请求...",
                torrent_hash=str(torrent_hash or "").casefold()[:120],
                torrent_title=safe_title,
                site_id=str(site_id or "")[:64],
                site_name=str(site_name or "")[:120],
                size_bytes=int(size_bytes or 0),
                seeders=int(seeders or 0),
                covered_episodes_json=safe_covered,
                search_diag_json=safe_diag,
                is_legacy_inferred=False,
            )
            db.add(row)
            created_or_updated.append(row)

    await db.commit()
    return created_or_updated


async def finalize_submit_outcome(
    db: AsyncSession,
    rows: list[GapFillEpisode],
    *,
    outcome_state: str,
    outcome_code: str,
    reason: str,
    reply: Any = None,
) -> None:
    """根据 MP 提交真实返回即时更新落盘状态（受理/超时待核实/明确拒绝）。"""
    mp_id = _extract_mp_download_id(reply)
    safe_reason = sanitize_text_no_secrets(reason)
    now_dt = datetime.now(timezone.utc)
    for row in rows:
        row.state = outcome_state
        row.outcome_code = outcome_code
        row.reason = safe_reason
        if mp_id:
            row.mp_download_id = mp_id
        row.updated_at = now_dt
    await db.commit()


async def record_season_run_snapshot(
    db: AsyncSession,
    rec: SeasonRecord,
    identity_key: str,
    *,
    batch_run_id: str,
    outcome_status: str,
    summary_text: str,
    target_episodes: list[int],
    accepted_episodes: list[int],
    unverified_episodes: list[int],
    failed_episodes: dict[str, Any],
    candidate_count: int = 0,
    max_seeders_seen: int = 0,
    min_seeders_required: int = 2,
    sites_summary: dict[str, Any] | None = None,
    search_diag: dict[str, Any] | None = None,
) -> GapFillSeasonRun:
    """更新当前季的最近一次推送与检索诊断快照，确保整季0命中/做种不足/部分失败/中止均完整保留。"""
    npath = _norm_path(rec.season_path)
    tid = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
    existing = (
        await db.execute(
            select(GapFillSeasonRun).where(
                GapFillSeasonRun.task_id == rec.task_id,
                GapFillSeasonRun.season_path == npath,
                GapFillSeasonRun.identity_key == identity_key,
            )
        )
    ).scalar_one_or_none()

    safe_summary = sanitize_text_no_secrets(summary_text)
    if existing:
        existing.season_record_id = rec.id
        existing.show_name = rec.show_name
        existing.tmdb_id = tid
        existing.season_number = rec.season_number
        existing.batch_run_id = batch_run_id
        existing.outcome_status = outcome_status
        existing.summary_text = safe_summary
        existing.target_episodes_json = json.dumps(sorted(set(target_episodes)))
        existing.accepted_episodes_json = json.dumps(sorted(set(accepted_episodes)))
        existing.unverified_episodes_json = json.dumps(sorted(set(unverified_episodes)))
        existing.failed_episodes_json = json.dumps(failed_episodes, ensure_ascii=False)
        existing.candidate_count = int(candidate_count or 0)
        existing.max_seeders_seen = int(max_seeders_seen or 0)
        existing.min_seeders_required = int(min_seeders_required or 2)
        existing.sites_summary_json = json.dumps(sites_summary or {}, ensure_ascii=False)
        existing.search_diag_json = json.dumps(search_diag or {}, ensure_ascii=False)
        await db.commit()
        return existing

    run = GapFillSeasonRun(
        task_id=rec.task_id,
        season_record_id=rec.id,
        season_path=npath,
        show_name=rec.show_name,
        tmdb_id=tid,
        season_number=rec.season_number,
        identity_key=identity_key,
        batch_run_id=batch_run_id,
        outcome_status=outcome_status,
        summary_text=safe_summary,
        target_episodes_json=json.dumps(sorted(set(target_episodes))),
        accepted_episodes_json=json.dumps(sorted(set(accepted_episodes))),
        unverified_episodes_json=json.dumps(sorted(set(unverified_episodes))),
        failed_episodes_json=json.dumps(failed_episodes, ensure_ascii=False),
        candidate_count=int(candidate_count or 0),
        max_seeders_seen=int(max_seeders_seen or 0),
        min_seeders_required=int(min_seeders_required or 2),
        sites_summary_json=json.dumps(sites_summary or {}, ensure_ascii=False),
        search_diag_json=json.dumps(search_diag or {}, ensure_ascii=False),
    )
    db.add(run)
    await db.commit()
    return run


async def record_unsubmitted_episode_outcomes(
    db: AsyncSession,
    rec: SeasonRecord,
    identity_key: str,
    episodes: list[int],
    *,
    batch_run_id: str,
    outcome_state: str,
    outcome_code: str,
    reason: str,
    search_tmdb_id: int | None = None,
    search_season_number: int = 0,
    numbering_mode: str = "standard",
    diag_summary: dict[str, Any] | None = None,
) -> None:
    """记录未提交成功集数（无结果/做种不足/不符/中止未执行）原因；绝不覆盖已在途阻塞状态。"""
    npath = _norm_path(rec.season_path)
    tid = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
    safe_reason = sanitize_text_no_secrets(reason)
    safe_diag = json.dumps(diag_summary or {}, ensure_ascii=False)
    for ep_num in sorted(set(episodes)):
        existing = (
            await db.execute(
                select(GapFillEpisode).where(
                    GapFillEpisode.task_id == rec.task_id,
                    GapFillEpisode.season_path == npath,
                    GapFillEpisode.identity_key == identity_key,
                    GapFillEpisode.episode_number == int(ep_num),
                )
            )
        ).scalar_one_or_none()
        if existing and existing.state in BLOCKING_GAP_FILL_STATES:
            # 保护已推送待入库集不被“本轮未命中/中止”误覆盖
            continue
        if existing:
            existing.season_record_id = rec.id
            existing.batch_run_id = batch_run_id
            existing.state = outcome_state
            existing.outcome_code = outcome_code
            existing.reason = safe_reason
            existing.search_diag_json = safe_diag
            existing.is_legacy_inferred = False
        else:
            db.add(
                GapFillEpisode(
                    task_id=rec.task_id,
                    season_record_id=rec.id,
                    season_path=npath,
                    show_name=rec.show_name,
                    tmdb_id=tid,
                    search_tmdb_id=search_tmdb_id,
                    season_number=rec.season_number,
                    search_season_number=search_season_number,
                    numbering_mode=numbering_mode,
                    identity_key=identity_key,
                    episode_number=int(ep_num),
                    batch_run_id=batch_run_id,
                    state=outcome_state,
                    outcome_code=outcome_code,
                    reason=safe_reason,
                    search_diag_json=safe_diag,
                    is_legacy_inferred=False,
                )
            )
    await db.commit()


def _parse_json_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _dt_ts(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.timestamp()


async def prefetch_gap_fill_state(db: AsyncSession, task_id: str, records: list[SeasonRecord]) -> dict[str, Any]:
    """批量读取同路径的跨任务分集、本任务的最近检索与兼容回执。"""
    result: dict[str, Any] = {"episodes": {}, "runs": {}, "legacy": {}}
    paths = sorted({_norm_path(r.season_path) for r in records})
    for start in range(0, len(paths), 500):
        batch = paths[start:start + 500]
        episodes = (await db.execute(select(GapFillEpisode).where(
            GapFillEpisode.season_path.in_(batch), GapFillEpisode.state != "superseded"
        ))).scalars().all()
        for row in episodes:
            result["episodes"].setdefault((row.season_path, row.identity_key), []).append(row)
        runs = (await db.execute(select(GapFillSeasonRun).where(
            GapFillSeasonRun.task_id == task_id, GapFillSeasonRun.season_path.in_(batch)
        ).order_by(GapFillSeasonRun.updated_at.desc(), GapFillSeasonRun.id.desc()))).scalars().all()
        for row in runs:
            result["runs"].setdefault((row.season_path, row.identity_key), row)

    # 重检可能重建记录 ID，旧回执还需要按同任务作品名和季号匹配。
    missing_by_work: dict[tuple[str, int], set[str]] = {}
    for rec in records:
        key = (_norm_path(rec.season_path), build_identity_key(
            rec.show_name, rec.tmdb_id, rec.season_number, _parse_json_safe(rec.mapping_json, None)
        ))
        if _parse_json_safe(rec.missing_episodes_json, []) and key not in result["episodes"]:
            missing_by_work.setdefault((normalize_title_token(rec.show_name), rec.season_number), set()).add(rec.id)
    if missing_by_work:
        legacy = (await db.execute(select(OperationLog).where(
            OperationLog.task_id == task_id, OperationLog.action == "download_gap_fill",
            OperationLog.status == "completed"
        ).order_by(OperationLog.created_at.desc(), OperationLog.id.desc()))).scalars().all()
        missing_ids = set().union(*missing_by_work.values())
        for row in legacy:
            detail = _parse_json_safe(row.detail_json, {})
            if not isinstance(detail, dict):
                continue
            season = str(detail.get("season") or "")
            key = (normalize_title_token(str(detail.get("show") or "")), int(season) if season.isdigit() else 0)
            matches = set(missing_by_work.get(key, ()))
            if row.season_record_id in missing_ids:
                matches.add(row.season_record_id)
            for rec_id in matches:
                result["legacy"].setdefault(rec_id, []).append(row)
    return result


async def compute_season_gap_fill_view(
    db: AsyncSession,
    rec: SeasonRecord,
    *,
    prefetched: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算单季真实待补集 vs 已推送待入库状态（合并新持久化表 + 历史 OperationLog 安全兜底）。"""
    physical_missing = sorted({int(x) for x in _parse_json_safe(rec.missing_episodes_json, []) if str(x).isdigit()})
    post_review = _parse_json_safe(rec.evidence_json, {}).get("post_download_review") or {}
    pending_review = post_review.get("state") == "pending"
    mapping = _parse_json_safe(rec.mapping_json, None) or None
    identity_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, mapping)
    npath = _norm_path(rec.season_path)

    if prefetched is not None:
        ep_rows = prefetched["episodes"].get((npath, identity_key), [])
    else:
        ep_rows = (
            await db.execute(
                select(GapFillEpisode).where(
                    GapFillEpisode.season_path == npath,
                    GapFillEpisode.identity_key == identity_key,
                    GapFillEpisode.state != "superseded",
                )
            )
        ).scalars().all()

    # 优先采用当前 task_id 的记录，同时兼顾跨任务针对同一季路径+身份的在途推送防重
    ep_by_num: dict[int, GapFillEpisode] = {}
    valid_rows = [r for r in ep_rows if hasattr(r, "episode_number") and r.episode_number is not None]
    for row in sorted(valid_rows, key=lambda r: (getattr(r, "task_id", None) == rec.task_id, _dt_ts(getattr(r, "updated_at", None) or getattr(r, "created_at", None)), getattr(r, "id", 0))):
        ep_by_num[int(row.episode_number)] = row

    if prefetched is not None:
        run_row = prefetched["runs"].get((npath, identity_key))
    else:
        run_row = (
            await db.execute(
                select(GapFillSeasonRun)
                .where(
                    GapFillSeasonRun.task_id == rec.task_id,
                    GapFillSeasonRun.season_path == npath,
                    GapFillSeasonRun.identity_key == identity_key,
                )
                .order_by(GapFillSeasonRun.updated_at.desc(), GapFillSeasonRun.id.desc())
            )
        ).scalars().first()

    # 历史任务兼容：若尚未落入 GapFillEpisode 新表，尝试安全读取 OperationLog(action="download_gap_fill")
    legacy_inferred_eps: dict[int, dict[str, Any]] = {}
    if not ep_by_num and physical_missing:
        if prefetched is not None:
            op_rows = prefetched["legacy"].get(rec.id, [])
        else:
            op_rows = (
                await db.execute(
                    select(OperationLog)
                    .where(
                        OperationLog.task_id == rec.task_id,
                        OperationLog.action == "download_gap_fill",
                        OperationLog.status == "completed",
                    )
                    .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
                )
            ).scalars().all()
        rec_clean_norm = normalize_title_token(rec.show_name)
        for op in op_rows:
            d = _parse_json_safe(op.detail_json, {})
            if not isinstance(d, dict):
                continue
            if op.season_record_id != rec.id:
                op_show = normalize_title_token(str(d.get("show") or ""))
                op_season = str(d.get("season") or "")
                if not (op_show and op_show == rec_clean_norm and op_season.isdigit() and int(op_season) == rec.season_number):
                    continue
            if d.get("mp_accepted") is False:
                continue
            cov = [int(x) for x in (d.get("covered") or []) if str(x).isdigit()]
            if not cov:
                continue
            for ep in cov:
                if ep in physical_missing and ep not in legacy_inferred_eps:
                    reason_txt = "由历史补缺日志推断（建议点「核对入库」确认队列/实文件）"
                    legacy_inferred_eps[ep] = {
                        "episode": ep,
                        "episode_number": ep,
                        "state": "submitted_unverified",
                        "outcome": "legacy_inferred",
                        "outcome_code": "legacy_inferred",
                        "reason": reason_txt,
                        "sanitized_reason": reason_txt,
                        "torrent_title": sanitize_text_no_secrets(str(d.get("title") or "")),
                        "site": str(d.get("site") or ""),
                        "size_bytes": int(d.get("size_bytes") or 0),
                        "seeders": int(d.get("seeds") or 0),
                        "seeds": int(d.get("seeds") or 0),
                        "is_legacy_inferred": True,
                    }

    run_failed_map: dict[str, Any] = {}
    if run_row:
        parsed_failed = _parse_json_safe(run_row.failed_episodes_json, {})
        if isinstance(parsed_failed, dict):
            run_failed_map = parsed_failed

    blocking_eps: list[int] = []
    queued_eps: list[int] = []
    unverified_eps: list[int] = []
    submitting_eps: list[int] = []
    receipt_unknown_eps: list[int] = []
    in_queue_eps: list[int] = []
    transfer_pending_eps: list[int] = []
    reconciled_in_lib_eps: list[int] = []
    cancelled_freed_eps: list[int] = []
    episodes_detail: list[dict[str, Any]] = []

    phys_set = set(physical_missing)
    all_relevant_eps = sorted(phys_set | set(ep_by_num.keys()))
    for ep_num in all_relevant_eps:
        row = ep_by_num.get(ep_num)
        if row:
            # 若物理缺集中已不再缺少该集且曾经推送过，直接视为物理已覆盖
            if (ep_num not in phys_set and row.state in IN_FLIGHT_RECONCILE_STATES and not pending_review
                    and (not post_review or post_review.get("coverage_verified"))):
                eff_state = "in_library"
                eff_code = "reconciled_in_library"
                eff_reason = "已核对入库（双库已存在实文件）"
            else:
                eff_state = row.state
                eff_code = row.outcome_code
                eff_reason = row.reason

            if eff_state in BLOCKING_GAP_FILL_STATES and ep_num in phys_set:
                blocking_eps.append(ep_num)
                if eff_state in ("submitted_unverified", "intent_submitting"):
                    unverified_eps.append(ep_num)
                    if eff_state == "intent_submitting":
                        submitting_eps.append(ep_num)
                    else:
                        receipt_unknown_eps.append(ep_num)
                else:
                    queued_eps.append(ep_num)
                    if eff_state == "transfer_pending":
                        transfer_pending_eps.append(ep_num)
                    else:
                        in_queue_eps.append(ep_num)
            elif eff_state == "in_library":
                reconciled_in_lib_eps.append(ep_num)
            elif eff_code == "mp_cancelled_freed":
                cancelled_freed_eps.append(ep_num)

            clean_reason = sanitize_text_no_secrets(eff_reason)
            episodes_detail.append({
                "episode": ep_num,
                "episode_number": ep_num,
                "state": eff_state,
                "outcome": eff_code,
                "outcome_code": eff_code,
                "reason": clean_reason,
                "sanitized_reason": clean_reason,
                "mp_download_id": row.mp_download_id,
                "torrent_hash": row.torrent_hash,
                "torrent_title": sanitize_text_no_secrets(row.torrent_title),
                "site": row.site_name or row.site_id,
                "size_bytes": row.size_bytes,
                "seeders": row.seeders,
                "is_legacy_inferred": row.is_legacy_inferred,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            })
        elif ep_num in legacy_inferred_eps:
            item = legacy_inferred_eps[ep_num]
            blocking_eps.append(ep_num)
            unverified_eps.append(ep_num)
            receipt_unknown_eps.append(ep_num)
            episodes_detail.append(item)
        elif ep_num in phys_set:
            f_entry = run_failed_map.get(str(ep_num)) or run_failed_map.get(ep_num)
            if isinstance(f_entry, dict):
                todo_code = str(f_entry.get("code") or f_entry.get("outcome_code") or "todo")
                todo_reason = sanitize_text_no_secrets(str(f_entry.get("reason") or "待补缺失集"))
            elif isinstance(f_entry, str) and f_entry.strip():
                todo_code = str(run_row.outcome_status if run_row else "todo")
                todo_reason = sanitize_text_no_secrets(f_entry.strip())
            else:
                todo_code = "todo"
                todo_reason = "待补缺失集"
            episodes_detail.append({
                "episode": ep_num,
                "episode_number": ep_num,
                "state": "todo",
                "outcome": todo_code,
                "outcome_code": todo_code,
                "reason": todo_reason,
                "sanitized_reason": todo_reason,
                "mp_download_id": "",
                "torrent_hash": "",
                "torrent_title": "",
                "site": "",
                "size_bytes": 0,
                "seeders": 0,
                "is_legacy_inferred": False,
                "updated_at": None,
            })

    actionable_missing = [] if pending_review else sorted(phys_set - set(blocking_eps))
    is_gap_season = rec.status in ("download_needed", "period_missing")
    searched_raw = _parse_json_safe(run_row.target_episodes_json, []) if run_row else []
    searched = {int(ep) for ep in searched_raw if str(ep).isdigit()} if isinstance(searched_raw, list) else set()
    all_ep_rows_no_resource = bool(
        actionable_missing
        and all(
            (ep_by_num.get(ep) is not None and ep_by_num[ep].outcome_code in NO_RESOURCE_OUTCOMES)
            for ep in actionable_missing
        )
    )
    unsearched_eps = sorted(
        ep for ep in actionable_missing
        if (
            run_row is None
            or run_row.outcome_status == "aborted_unstarted"
            or ep not in searched
            or (ep_by_num.get(ep) is not None and ep_by_num[ep].outcome_code == "aborted_unstarted")
        )
    )
    partial_exhausted = False
    if pending_review:
        view_bucket = "pushed_pending"
    elif not is_gap_season:
        view_bucket = "none"
    elif actionable_missing:
        # 仅已搜索且覆盖当前全部可补缺号的确定性无资源结果进入独立页签（兼容原 partial 在途集已全部入库后的剩余无源集自动收口）。
        no_resource = bool(
            run_row
            and not blocking_eps
            and set(actionable_missing) <= searched
            and (
                run_row.outcome_status in NO_RESOURCE_OUTCOMES
                or (run_row.outcome_status == "partial" and all_ep_rows_no_resource)
            )
        )
        # 已有分集在途下载，且剩余全部可补缺号均已逐集检索确认无合格资源：
        # 归入「等待入库／回执」消除待补页反复无效陪跑重搜，同时隔离「无合格资源」批量删源池。
        partial_exhausted = bool(
            blocking_eps
            and run_row
            and run_row.outcome_status in (NO_RESOURCE_OUTCOMES | {"partial"})
            and set(actionable_missing) <= searched
            and all_ep_rows_no_resource
        )
        if no_resource:
            view_bucket = "no_resource"
        elif partial_exhausted:
            view_bucket = "pushed_pending"
        else:
            view_bucket = "todo"
    elif blocking_eps:
        view_bucket = "pushed_pending"
    else:
        view_bucket = "none"

    last_run_info = None
    if run_row:
        last_run_info = {
            "batch_run_id": run_row.batch_run_id,
            "outcome_status": run_row.outcome_status,
            "summary_text": run_row.summary_text,
            "target_episodes": _parse_json_safe(run_row.target_episodes_json, []),
            "accepted_episodes": _parse_json_safe(run_row.accepted_episodes_json, []),
            "unverified_episodes": _parse_json_safe(run_row.unverified_episodes_json, []),
            "failed_episodes": _parse_json_safe(run_row.failed_episodes_json, {}),
            "candidate_count": run_row.candidate_count,
            "max_seeders_seen": run_row.max_seeders_seen,
            "min_seeders_required": run_row.min_seeders_required,
            "sites_summary": _parse_json_safe(run_row.sites_summary_json, {}),
            "search_diag": _parse_json_safe(run_row.search_diag_json, {}),
            "updated_at": run_row.updated_at.isoformat() if run_row.updated_at else None,
        }

    pushed_sorted = sorted(set(blocking_eps))
    queued_sorted = sorted(set(queued_eps))
    unverified_sorted = sorted(set(unverified_eps))
    submitting_sorted = sorted(set(submitting_eps))
    receipt_unknown_sorted = sorted(set(receipt_unknown_eps))
    in_queue_sorted = sorted(set(in_queue_eps))
    transfer_pending_sorted = sorted(set(transfer_pending_eps))
    has_unsearched_new_gap = bool(
        unsearched_eps
        and run_row is not None
        and run_row.outcome_status != "aborted_unstarted"
        and bool(searched)
    )

    from app.core.season_classifier import is_airing_protected as _is_airing_protected
    rec_conf_raw = _parse_json_safe(getattr(rec, "conflict_json", None), {})
    rec_blocking_conf = bool(isinstance(rec_conf_raw, dict) and rec_conf_raw.get("blocking"))
    rec_airing_prot = _is_airing_protected(rec)
    submit_blocked_reason = ""
    if pending_review:
        submit_blocked_reason = "补缺后复核尚未完成，暂不能重新推送"
    elif rec_airing_prot:
        submit_blocked_reason = "本季处于连载留源保护，暂不开放补缺推送"
    elif rec_blocking_conf:
        submit_blocked_reason = "存在未解除的归属冲突，核实前暂不开放补缺"
    elif not is_gap_season:
        submit_blocked_reason = "本季当前归属或文件尚未核实，不按物理差集直接补缺"
    submittable_missing = list(actionable_missing) if not submit_blocked_reason else []

    return {
        "identity_key": identity_key,
        "physical_missing_episodes": physical_missing,
        "actionable_missing_episodes": actionable_missing,
        "submittable_missing_episodes": submittable_missing,
        "submit_blocked_reason": submit_blocked_reason,
        "unsearched_episodes": unsearched_eps,
        "has_unsearched_new_gap": has_unsearched_new_gap,
        "pushed_episodes": pushed_sorted,
        "queued_episodes": queued_sorted,
        "unverified_episodes": unverified_sorted,
        "submitting_episodes": submitting_sorted,
        "receipt_unknown_episodes": receipt_unknown_sorted,
        "in_queue_episodes": in_queue_sorted,
        "transfer_pending_episodes": transfer_pending_sorted,
        "pushed_count": len(pushed_sorted),
        "queued_count": len(queued_sorted),
        "unverified_count": len(unverified_sorted),
        "todo_count": len(actionable_missing),
        "only_unverified_pending": bool(pushed_sorted and len(unverified_sorted) == len(pushed_sorted)),
        "partial_exhausted": partial_exhausted,
        "last_outcome": run_row.outcome_status if run_row else None,
        "reconciled_in_library_episodes": sorted(set(reconciled_in_lib_eps)),
        "cancelled_freed_episodes": sorted(set(cancelled_freed_eps)),
        "view_bucket": view_bucket,
        "post_download_review": post_review,
        "review_pending": pending_review,
        "episodes": episodes_detail,
        "last_run": last_run_info,
    }


def _match_torrent_in_items(
    row: GapFillEpisode,
    items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """按 torrent_hash / mp_download_id / 归一化标题 / 剧名+季号 匹配队列或历史记录。"""
    r_hash = (row.torrent_hash or "").strip().casefold()
    r_id = (row.mp_download_id or "").strip().casefold()
    r_title = normalize_title_token(row.torrent_title)
    r_show = normalize_title_token(re.sub(r"\[tmdbid[=:]\d+\]", "", row.show_name or ""))

    for it in items:
        if not isinstance(it, dict):
            continue
        it_hash = str(it.get("hash") or it.get("download_hash") or it.get("info_hash") or "").strip().casefold()
        it_id = str(it.get("download_id") or it.get("id") or "").strip().casefold()
        if r_hash and it_hash and r_hash == it_hash:
            return it
        if r_id and it_id and r_id == it_id:
            return it
        it_title_raw = str(it.get("title") or it.get("name") or it.get("torrent_name") or "")
        if r_title and normalize_title_token(it_title_raw) == r_title:
            return it
        # 按 tmdb_id + season 匹配历史或队列
        it_tid = str(it.get("tmdb_id") or it.get("tmdbid") or "")
        st_tid = str(row.search_tmdb_id or row.tmdb_id or "")
        if st_tid and it_tid == st_tid:
            it_sn = it.get("season")
            if it_sn is None and it.get("seasons"):
                it_sn = it.get("seasons")
            target_sn = row.search_season_number or row.season_number
            if it_sn is None or int(target_sn) in parse_season_str(it_sn):
                ep_str = str(it.get("episodes") or it.get("episode") or "")
                if ep_str:
                    nums = parse_episode_str(ep_str)
                    mapped_row_ep = row.episode_number
                    if row.numbering_mode != "standard" and row.search_season_number:
                        # 仅当同一集或未偏移时直接对比
                        pass
                    if mapped_row_ep in nums or not nums:
                        return it
                elif r_show and r_show in normalize_title_token(it_title_raw):
                    return it
    return None


async def reconcile_gap_fill_records(
    task_id: str,
    db: AsyncSession,
    *,
    mp_client=None,
    cd2_client=None,
    season_record_id: str | None = None,
    season_record_ids: list[str] | None = None,
    force_release_missing: bool = False,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """对账「已推送待入库」集：联合 MP 下载队列 + 整理队列 + 历史 + 双库实体状态更新收口。"""
    from app.clients.clouddrive2 import CloudDrive2Client
    from app.clients.moviepilot import MoviePilotClient
    from app.config import get_settings
    from app.core.episode_parser import is_video_file, parse_episode
    from app.core.inspector import _verified_video, compute_archive_target, _find_archive_season

    from app.services.post_download_review import (review_after_download, review_pending, set_pending,
                                                   inventory_fingerprint, evidence_of, read_archive_listing, ReviewReader)
    settings = get_settings()
    close_mp = False
    close_cd2 = False
    if mp_client is None and settings.mp_url and settings.mp_token:
        mp_client = MoviePilotClient()
        close_mp = True
    if cd2_client is None and settings.cd2_url:
        cd2_client = CloudDrive2Client()
        close_cd2 = True

    def _emit(stage: str, *, current: int = 0, total: int = 0, show_name: str = "", percent: int = 0) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb({
                "stage": stage,
                "current": current,
                "total": total,
                "current_show": show_name,
                "percent": max(0, min(100, int(percent))),
            })
        except Exception:
            pass

    summary = {
        "ok": True,
        "checked_seasons": 0,
        "reconciled_in_library": 0,
        "released_to_todo": 0,
        "still_pending": 0,
        "mp_query_ok": False,
        "post_review_completed": 0,
        "post_review_pending": 0,
        "post_review_results": [],
        "warnings": [],
    }

    def _has_running_loop() -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    use_concurrency = _has_running_loop()

    try:
        active_downloads: list[dict[str, Any]] = []
        transfer_queue: list[dict[str, Any]] = []
        download_history: list[dict[str, Any]] = []
        transfer_history: list[dict[str, Any]] = []
        mp_query_ok = False
        transfer_query_ok = False

        _emit("正在并发查询 MoviePilot 队列与转移历史...", percent=5)
        if mp_client is not None:
            async def _safe_dl():
                try:
                    return await mp_client.get_active_downloads()
                except Exception as exc:
                    return exc

            async def _safe_tq():
                try:
                    return await mp_client.get_transfer_queue()
                except Exception as exc:
                    return exc

            async def _safe_dh():
                try:
                    if hasattr(mp_client, "get_download_history"):
                        return await mp_client.get_download_history(page=1, count=100)
                    return None
                except Exception as exc:
                    return exc

            async def _safe_th():
                try:
                    return await mp_client.get_transfer_history(page=1, count=100)
                except Exception as exc:
                    return exc

            if use_concurrency:
                dl_res, tq_res, dh_res, th_res = await asyncio.gather(
                    _safe_dl(), _safe_tq(), _safe_dh(), _safe_th()
                )
            else:
                dl_res = await _safe_dl()
                tq_res = await _safe_tq()
                dh_res = await _safe_dh()
                th_res = await _safe_th()
            if isinstance(dl_res, Exception):
                summary["warnings"].append(f"读取 MP 活跃下载队列失败: {type(dl_res).__name__}")
            elif isinstance(dl_res, list):
                active_downloads = dl_res
                mp_query_ok = True

            from app.clients.moviepilot import checked_transfer_queue
            try:
                transfer_queue = checked_transfer_queue(tq_res)
                transfer_query_ok = True
            except (TypeError, ValueError, AttributeError):
                summary["warnings"].append("MP 整理队列不可用，保持在途并暂停释放")

            if isinstance(dh_res, list):
                download_history = dh_res
            if isinstance(th_res, list):
                transfer_history = th_res

        summary["mp_query_ok"] = mp_query_ok

        _emit("正在筛选需核对剧季...", percent=10)
        stmt = select(SeasonRecord).where(SeasonRecord.task_id == task_id)
        if season_record_ids:
            stmt = stmt.where(SeasonRecord.id.in_(season_record_ids))
        elif season_record_id:
            stmt = stmt.where(SeasonRecord.id == season_record_id)
        seasons = list((await db.execute(stmt)).scalars().all())

        # 批量预取所有在途 / 已入库 GapFillEpisode 及历史 download_gap_fill 日志，避免对无关季逐条查询 DB
        all_tracked = list(
            (
                await db.execute(
                    select(GapFillEpisode).where(
                        GapFillEpisode.task_id == task_id,
                        GapFillEpisode.state.in_(list(IN_FLIGHT_RECONCILE_STATES) + ["in_library"]),
                    )
                )
            ).scalars().all()
        )
        tracked_by_key: dict[tuple[str, str], list[GapFillEpisode]] = {}
        for row in all_tracked:
            tracked_by_key.setdefault((row.season_path, row.identity_key), []).append(row)

        legacy_log_record_ids = set(
            (
                await db.execute(
                    select(OperationLog.season_record_id).where(
                        OperationLog.task_id == task_id,
                        OperationLog.action == "download_gap_fill",
                        OperationLog.status == "completed",
                        OperationLog.season_record_id.isnot(None),
                    )
                )
            ).scalars().all()
        )

        candidates: list[dict[str, Any]] = []
        now_dt = datetime.now(timezone.utc)

        for rec in seasons:
            if rec.status in ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived"):
                continue

            mapping = _parse_json_safe(rec.mapping_json, None) or None
            identity_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, mapping)
            npath = _norm_path(rec.season_path)

            tracked_rows = tracked_by_key.get((npath, identity_key), [])
            in_flight_rows = [row for row in tracked_rows if row.state in IN_FLIGHT_RECONCILE_STATES]
            previous_review = evidence_of(rec).get("post_download_review") or {}
            retry_review = review_pending(rec) or bool(any(row.state == "in_library" for row in tracked_rows) and not previous_review)
            # 若尚无新版 DB 记录但存在历史 OperationLog 推断，先物化进 GapFillEpisode 以便完成对账闭环
            if not in_flight_rows and rec.id in legacy_log_record_ids:
                view_snap = await compute_season_gap_fill_view(db, rec)
                if view_snap.get("unverified_episodes"):
                    tid_int = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
                    st_tid = int(mapping["target_tmdb_id"]) if mapping and mapping.get("target_tmdb_id") else tid_int
                    st_sn = int(mapping["target_season"]) if mapping and mapping.get("target_season") else rec.season_number
                    for ep_d in view_snap.get("episodes") or []:
                        if ep_d.get("is_legacy_inferred"):
                            row = GapFillEpisode(
                                task_id=task_id,
                                season_record_id=rec.id,
                                season_path=npath,
                                show_name=rec.show_name,
                                tmdb_id=tid_int,
                                search_tmdb_id=st_tid,
                                season_number=rec.season_number,
                                search_season_number=st_sn,
                                numbering_mode=str((mapping or {}).get("numbering_mode") or "standard"),
                                identity_key=identity_key,
                                episode_number=int(ep_d["episode"]),
                                state="submitted_unverified",
                                outcome_code="legacy_inferred",
                                reason=str(ep_d.get("reason") or ""),
                                torrent_title=str(ep_d.get("torrent_title") or ""),
                                site_name=str(ep_d.get("site") or ""),
                                size_bytes=int(ep_d.get("size_bytes") or 0),
                                seeders=int(ep_d.get("seeds") or 0),
                                is_legacy_inferred=True,
                            )
                            db.add(row)
                            in_flight_rows.append(row)
                    if in_flight_rows:
                        await db.flush()
            if not in_flight_rows and not retry_review:
                continue

            candidates.append({
                "rec": rec,
                "mapping": mapping,
                "in_flight_rows": in_flight_rows,
                "tracked_rows": tracked_rows,
                "retry_review": retry_review,
            })

        total_candidates = len(candidates)
        # 1. 并发强读双库最新物理已覆盖集号（源季目录 + 归档季目录）
        prefetched_cd2: list[tuple[set[int], bool, bool, str | None]] = [
            (set(), False, True, None) for _ in candidates
        ]
        if cd2_client is not None and total_candidates > 0:
            sem = asyncio.Semaphore(5) if use_concurrency else None
            completed_cd2 = 0
            _emit(f"正在并发强读网盘源库与归档库 (0/{total_candidates})...", current=0, total=total_candidates, percent=15)

            async def _fetch_cd2_body(idx: int, cand: dict[str, Any]) -> None:
                nonlocal completed_cd2
                c_rec = cand["rec"]
                c_map = cand["mapping"]
                present: set[int] = set()
                c_checked = False
                a_checked = True
                err_name: str | None = None
                try:
                    src_files = await cd2_client.list_files(c_rec.season_path, force_refresh=True)
                    inventory_fingerprint(src_files)
                    src_eps: set[int] = set()
                    for item in src_files:
                        if item.get("isDirectory") or not is_video_file(item["name"]):
                            continue
                        ep = parse_episode(item["name"], item.get("path", ""), item.get("size", 0))
                        if _verified_video(ep, c_rec.season_number):
                            src_eps.update(ep.episode_numbers)
                    present = set(src_eps)
                    c_checked = True

                    if c_rec.archive_target_path:
                        try:
                            arch_files = await read_archive_listing(cd2_client, c_rec.archive_target_path)
                            inventory_fingerprint(arch_files)
                            arch_sn = int((c_map or {}).get("target_season") or c_rec.season_number)
                            for item in arch_files:
                                if item.get("isDirectory") or not is_video_file(item["name"]):
                                    continue
                                ep = parse_episode(item["name"], item.get("path", ""), item.get("size", 0))
                                if c_map and _verified_video(ep, arch_sn):
                                    present.update(translate_search_to_local_episodes(ep.episode_numbers, c_map))
                                elif _verified_video(ep, c_rec.season_number):
                                    present.update(ep.episode_numbers)
                        except Exception:
                            a_checked = False
                    elif settings.archive_root:
                        expected_arc = compute_archive_target(c_rec.show_path, c_rec.season_path, settings.archive_root, settings.source_root)
                        tmdb_m = re.search(r"\[tmdbid[=:](\d+)\]", c_rec.show_name, re.I)
                        try:
                            probe = ReviewReader(cd2_client, settings.archive_root)
                            actual, _ = await _find_archive_season(probe, {}, expected_arc, c_rec.season_number, tmdb_m)
                            if probe.failed:
                                raise ValueError("归档目录查询不完整")
                            if actual:
                                archive_files = await cd2_client.list_files(actual, force_refresh=True)
                                inventory_fingerprint(archive_files)
                                for item in archive_files:
                                    if item.get("isDirectory") or not is_video_file(item["name"]):
                                        continue
                                    ep = parse_episode(item["name"], item.get("path", ""), item.get("size", 0))
                                    if _verified_video(ep, c_rec.season_number):
                                        present.update(ep.episode_numbers)
                        except Exception:
                            a_checked = False
                except Exception as cd2_err:
                    err_name = type(cd2_err).__name__
                prefetched_cd2[idx] = (present, c_checked, a_checked, err_name)
                completed_cd2 += 1
                _emit(
                    f"正在并发强读网盘源库与归档库 ({completed_cd2}/{total_candidates}): {c_rec.show_name}",
                    current=completed_cd2,
                    total=total_candidates,
                    show_name=c_rec.show_name,
                    percent=15 + int(45 * completed_cd2 / total_candidates),
                )

            async def _fetch_cd2(idx: int, cand: dict[str, Any]) -> None:
                if sem is not None:
                    async with sem:
                        await _fetch_cd2_body(idx, cand)
                else:
                    await _fetch_cd2_body(idx, cand)

            if use_concurrency:
                await asyncio.gather(*[_fetch_cd2(i, c) for i, c in enumerate(candidates)])
            else:
                for i, c in enumerate(candidates):
                    await _fetch_cd2(i, c)

        for idx, cand in enumerate(candidates):
            rec = cand["rec"]
            in_flight_rows = cand["in_flight_rows"]
            tracked_rows = cand["tracked_rows"]
            retry_review = cand["retry_review"]

            summary["checked_seasons"] += 1
            _emit(
                f"正在核验与复核入库状态 ({idx + 1}/{total_candidates}): {rec.show_name}",
                current=idx + 1,
                total=total_candidates,
                show_name=rec.show_name,
                percent=60 + int(35 * (idx + 1) / max(1, total_candidates)),
            )

            present_eps, cd2_checked, archive_checked, cd2_err_name = prefetched_cd2[idx]
            if cd2_err_name:
                summary["warnings"].append(f"核对 {rec.show_name} 网盘文件失败: {cd2_err_name}")

            allow_release = cd2_checked and archive_checked
            arrived = bool(present_eps & {row.episode_number for row in in_flight_rows})
            needs_review = arrived or retry_review
            review_result = None
            if not allow_release:
                set_pending(rec, "源端或归档目录未完整读取，保留下载回执等待核实")
                review_result = {"ok": False, "reason": "目录读取未完成"}
            elif needs_review:
                # MP 的下载列表可能包含做种，明确完成/做种不视为仍在写入。
                matched_downloads = [_match_torrent_in_items(row, active_downloads) for row in tracked_rows or in_flight_rows]
                writing = any(item and str(item.get("state") or item.get("status") or "").casefold()
                              not in {"seeding", "uploading", "stalledup", "pausedup", "completed", "finished"}
                              for item in matched_downloads)
                transferring = any(_match_torrent_in_items(row, transfer_queue) for row in tracked_rows or in_flight_rows)
                if mp_client is not None and (not mp_query_ok or not transfer_query_ok or writing or transferring):
                    set_pending(rec, "下载／整理仍在进行或队列未完整核实")
                    review_result = {"ok": False, "reason": "等待下载整理结束并核实队列"}
                else:
                    set_pending(rec, "正在按最新实物核对身份、重复版本及额外内容")
                    await db.commit()  # 先持久化门禁，网络复核期间不持有之前的写事务
                    review_result = await review_after_download(db, rec, cd2_client=cd2_client, mp_client=mp_client)
            if review_result is not None:
                if review_result.get("ok"):
                    present_eps = set(review_result.get("present_episodes") or [])
                    allow_release = bool(review_result.get("coverage_verified"))
                    summary["post_review_completed"] += 1
                    from app.core.season_classifier import classify_single_record
                    category, _ = classify_single_record(rec)
                    summary["post_review_results"].append({"record_id": rec.id, "category": category,
                                                           "message": rec.status_detail})
                else:
                    present_eps = set()
                    allow_release = False
                    summary["post_review_pending"] += 1
                    summary["warnings"].append(f"{rec.show_name}：{review_result.get('reason') or '补缺后复核待完成'}")

            # 2. 对每条在途集做队列 / 历史 / 实物状态裁决
            for row in in_flight_rows:
                if row.submitted_at is None:
                    # 老库缺少固定提交时间，首次对账时冻结最近一次已知更新时间。
                    row.submitted_at = row.updated_at or row.created_at or now_dt
                row.last_reconciled_at = now_dt
                if row.episode_number in present_eps:
                    row.state = "in_library"
                    row.outcome_code = "reconciled_in_library"
                    row.reason = "经核对入库，源端或归档库已存在该集实文件"
                    summary["reconciled_in_library"] += 1
                    continue

                if not allow_release or not mp_query_ok or not transfer_query_ok:
                    diag = _parse_json_safe(row.search_diag_json, {})
                    if isinstance(diag, dict) and diag.pop("reconcile_miss_count", None):
                        row.search_diag_json = json.dumps(diag, ensure_ascii=False)
                    row.reason = "队列或双库状态未知，保持在途等待复核"
                    summary["still_pending"] += 1
                    continue

                in_queue = _match_torrent_in_items(row, active_downloads)
                if in_queue:
                    row.state = "queued"
                    row.outcome_code = "accepted"
                    row.reason = "MoviePilot 下载队列正在处理中"
                    row_diag = _parse_json_safe(row.search_diag_json, {})
                    if isinstance(row_diag, dict) and row_diag.get("reconcile_miss_count"):
                        row_diag["reconcile_miss_count"] = 0
                        row.search_diag_json = json.dumps(row_diag, ensure_ascii=False)
                    summary["still_pending"] += 1
                    continue

                in_tq = _match_torrent_in_items(row, transfer_queue)
                if in_tq:
                    row.state = "transfer_pending"
                    row.outcome_code = "accepted"
                    row.reason = "已进入 MoviePilot 媒体整理队列，等待网盘实文件入库"
                    row_diag = _parse_json_safe(row.search_diag_json, {})
                    if isinstance(row_diag, dict) and row_diag.get("reconcile_miss_count"):
                        row_diag["reconcile_miss_count"] = 0
                        row.search_diag_json = json.dumps(row_diag, ensure_ascii=False)
                    summary["still_pending"] += 1
                    continue

                dl_hist = _match_torrent_in_items(row, download_history)
                dl_hist_state = str((dl_hist or {}).get("state") or (dl_hist or {}).get("status") or "").casefold()
                if dl_hist and any(k in dl_hist_state for k in ("fail", "cancel", "delete", "error", "abort")):
                    row.state = "cancelled_or_failed"
                    row.outcome_code = "mp_cancelled_freed"
                    row.reason = f"MP 下载历史状态为 {dl_hist_state}，且双库无文件，已退回待补"
                    summary["released_to_todo"] += 1
                    continue

                tr_hist = _match_torrent_in_items(row, transfer_history)
                tr_status = str((tr_hist or {}).get("status") or "").casefold()
                if tr_hist and tr_status in ("true", "1", "success", "completed", "已整理"):
                    # MP 已整理完成但刚切库未出现实文件：先标待整理再观察，但若用户强制对账释放且刚重读 CD2 仍物理缺失 -> 可释放提示
                    if force_release_missing and cd2_checked:
                        row.state = "cancelled_or_failed"
                        row.outcome_code = "mp_cancelled_freed"
                        row.reason = "核对时双库实体目录仍无该集文件，已退回待补清单"
                        summary["released_to_todo"] += 1
                    else:
                        row.state = "transfer_pending"
                        row.reason = "MP 历史显示整理完成，待核实实体文件"
                        summary["still_pending"] += 1
                    continue

                # 队列、整理队列、转移成功记录均未命中 + 实体缺失：
                # 1. 针对 submitted_unverified / intent_submitting 保留观察期（300 秒）
                # 2. 单次队列未命中不能立即重推（需连续 >= 2 次对账未命中或显式 force_release_missing）
                row_diag = _parse_json_safe(row.search_diag_json, {})
                if not isinstance(row_diag, dict):
                    row_diag = {}
                miss_count = int(row_diag.get("reconcile_miss_count") or 0) + 1
                row_diag["reconcile_miss_count"] = miss_count
                row.search_diag_json = json.dumps(row_diag, ensure_ascii=False)

                row_age = now_dt.timestamp() - _dt_ts(row.submitted_at)
                in_observation_window = row.state in ("submitted_unverified", "intent_submitting") and row_age < 300
                if not force_release_missing and (in_observation_window or miss_count < 2):
                    if in_observation_window:
                        row.reason = f"提交回执待确认中（已提交 {int(max(0, row_age))} 秒，对账观察期 300 秒），保持在途锁定防重"
                    else:
                        row.reason = "单次队列对账未命中，保持在途观察防重（再次核对仍未命中将自动退回待补）"
                    summary["still_pending"] += 1
                elif force_release_missing or miss_count >= 2 or row.state in ("submitted_unverified", "intent_submitting"):
                    row.state = "cancelled_or_failed"
                    row.outcome_code = "mp_cancelled_freed"
                    row.reason = "MP 队列已无在途下载且双库未见实文件（已过观察期或连续对账未命中），已自动退回待补"
                    summary["released_to_todo"] += 1
                else:
                    summary["still_pending"] += 1

            await db.commit()
        _emit("正在汇总任务统计...", current=total_candidates, total=total_candidates, percent=98)
        await db.commit()
        _emit("核对入库完成", current=total_candidates, total=total_candidates, percent=100)
    finally:
        if close_mp and mp_client is not None:
            await mp_client.close()
        if close_cd2 and cd2_client is not None:
            await cd2_client.close()

    return summary


def compute_directory_reconciliation(
    summary_records: list[Any],
    active_seasons: list[Any],
    work_records: list[dict[str, Any]],
    counts: dict[str, int],
    prev_summary: dict[str, Any] | None = None,
) -> dict[str, int]:
    """计算源端物理剧集目录与五模块作品季之间的精确对账指标。"""
    def _rec_dir(rec: Any) -> str:
        sp = getattr(rec, "show_path", None) if not isinstance(rec, dict) else rec.get("show_path")
        snp = getattr(rec, "season_path", None) if not isinstance(rec, dict) else rec.get("season_path")
        return _norm_path(sp or snp or "")

    def _rec_status(rec: Any) -> str:
        return str((getattr(rec, "status", None) if not isinstance(rec, dict) else rec.get("status")) or "")

    all_dirs = {d for d in (_rec_dir(r) for r in summary_records) if d}
    active_dirs = {d for d in (_rec_dir(r) for r in active_seasons) if d}
    terminal_only_dirs = all_dirs - active_dirs

    legacy_vc_rows = [r for r in summary_records if _rec_status(r) == "verified_complete"]
    legacy_vc_dirs = {d for d in (_rec_dir(r) for r in legacy_vc_rows) if d} - active_dirs

    merged_extra_dirs = 0
    for w in work_records:
        w_dirs = {_rec_dir(w)}
        for ar in (w.get("associated_records") or []):
            ad = _rec_dir(ar)
            if ad:
                w_dirs.add(ad)
        w_dirs.discard("")
        if len(w_dirs) > 1:
            merged_extra_dirs += len(w_dirs) - 1

    multi_season_extra = max(0, len(active_seasons) - len(active_dirs))
    prev = prev_summary if isinstance(prev_summary, dict) else {}
    discovered_dirs = int(prev.get("discovered_show_dirs") or 0)
    skipped_empty = int(prev.get("skipped_empty_dirs") or 0)
    source_dir_total = max(len(all_dirs), discovered_dirs)
    review_total = int(counts.get("review", 0) or 0)
    review_clean = int(counts.get("review_clean", 0) or 0)

    return {
        "review_merge_only_seasons": max(0, review_total - review_clean),
        "source_dir_count": source_dir_total,
        "discovered_show_dirs": discovered_dirs,
        "active_source_dir_count": len(active_dirs),
        "merged_extra_dir_count": merged_extra_dirs,
        "multi_season_extra_count": multi_season_extra,
        "terminal_season_count": max(0, len(summary_records) - len(active_seasons)),
        "terminal_dir_count": len(terminal_only_dirs),
        "legacy_sidecar_season_count": len(legacy_vc_rows),
        "legacy_sidecar_dir_count": len(legacy_vc_dirs),
        "skipped_empty_dirs": skipped_empty,
        "top_level_dir_count": int(prev.get("top_level_dir_count") or 0),
        "physical_season_dir_count": int(prev.get("physical_season_dir_count") or 0),
        "total_file_count": int(prev.get("total_file_count") or 0),
        "video_file_count": int(prev.get("video_file_count") or 0),
        "managed_with_video_count": int(prev.get("managed_with_video_count") or 0),
        "attachment_shell_count": int(prev.get("attachment_shell_count") or 0),
        "archive_matched_shell_count": int(prev.get("archive_matched_shell_count") or 0),
        "unmatched_shell_count": int(prev.get("unmatched_shell_count") or 0),
        "nested_same_id_count": int(prev.get("nested_same_id_count") or 0),
        "season_attachment_only_count": int(prev.get("season_attachment_only_count") or 0),
        "read_failed_dir_count": int(prev.get("read_failed_dir_count") or 0),
        "unscanned_dir_count": int(prev.get("unscanned_dir_count") or 0),
    }


def _path_under_prefix(target_path: str | None, prefix: str) -> bool:
    tp = _norm_path(target_path)
    pf = _norm_path(prefix)
    if not tp or not pf:
        return False
    return tp == pf or tp.startswith(pf + "/")


def compute_inspection_integrity_summary(
    work_records: list[dict[str, Any]],
    raw_integrity: dict[str, Any] | None,
) -> dict[str, Any]:
    """计算初检核实范围完整性摘要：标明失败目录、保留季数以及哪些分类数字沿用上次结果。"""
    base = raw_integrity if isinstance(raw_integrity, dict) else {}
    raw_failed = list(base.get("failed_directories") or [])
    raw_unscanned = [str(p) for p in (base.get("unscanned_directories") or []) if p]
    root_read_failed = bool(base.get("root_read_failed"))
    checked_at = str(base.get("checked_at") or "")

    failed_dirs: list[dict[str, Any]] = []
    seen_fp: set[str] = set()
    for fd in raw_failed:
        if not isinstance(fd, dict):
            continue
        fp = _norm_path(fd.get("path"))
        if not fp or fp in seen_fp:
            continue
        seen_fp.add(fp)
        failed_dirs.append({
            "path": fp,
            "name": str(fd.get("name") or fp.rsplit("/", 1)[-1] or fp),
            "error": str(fd.get("error") or "目录读取失败"),
            "error_kind": str(fd.get("error_kind") or "read_error"),
            "is_root": bool(fd.get("is_root")),
            "retained_season_count": 0,
        })

    unscanned_dirs = sorted({_norm_path(p) for p in raw_unscanned if _norm_path(p)} - seen_fp)
    unverified_prefixes = set(seen_fp) | set(unscanned_dirs)
    is_complete = bool(base.get("complete", True)) and not failed_dirs and not unscanned_dirs and not root_read_failed

    if is_complete:
        return {
            "complete": True,
            "root_read_failed": False,
            "failed_directories": [],
            "unscanned_directories": [],
            "retained_season_count": 0,
            "verified_season_count": len(work_records),
            "retained_category_counts": {},
            "retained_summary_labels": [],
            "banner_message": "",
            "checked_at": checked_at,
        }

    cat_names = {
        "review": "待复核清理",
        "anomaly": "异常剧集",
        "download": "缺集待补",
        "archive": "齐全可归档",
        "airing": "连载留源",
        "held": "暂不处理",
    }
    retained_cat_counts: dict[str, int] = {}
    retained_total = 0

    for w in work_records:
        cand_paths: list[str] = []
        for k in ("season_path", "show_path"):
            if w.get(k):
                cand_paths.append(str(w[k]))
        for ar in (w.get("associated_records") or []):
            if isinstance(ar, dict):
                for k in ("season_path", "show_path"):
                    if ar.get(k):
                        cand_paths.append(str(ar[k]))
        matched_unverified = False
        for fd in failed_dirs:
            f_pref = fd["path"]
            # 若失败路径精确到 Season 子目录，仅匹配 season_path；若失败路径为剧目录或父目录，则匹配 show_path/season_path
            if any(_path_under_prefix(cp, f_pref) for cp in cand_paths):
                fd["retained_season_count"] = int(fd.get("retained_season_count") or 0) + 1
                matched_unverified = True
        if not matched_unverified and unscanned_dirs:
            if any(_path_under_prefix(cp, up) for cp in cand_paths for up in unscanned_dirs):
                matched_unverified = True
        if matched_unverified:
            w["retained_from_previous"] = True
            retained_total += 1
            mcat = str(w.get("main_category") or "")
            if mcat:
                retained_cat_counts[mcat] = retained_cat_counts.get(mcat, 0) + 1

    verified_total = max(0, len(work_records) - retained_total)
    retained_labels = [
        f"{cat_names.get(cat, cat)} {cnt} 季"
        for cat in ("review", "anomaly", "download", "archive", "airing", "held")
        if (cnt := retained_cat_counts.get(cat, 0)) > 0
    ]

    timeout_cnt = sum(1 for fd in failed_dirs if fd.get("error_kind") == "timeout")
    other_err_cnt = len(failed_dirs) - timeout_cnt
    if failed_dirs:
        if timeout_cnt > 0 and other_err_cnt == 0:
            err_desc = f"{timeout_cnt} 个目录读取超时"
        elif timeout_cnt == 0:
            err_desc = f"{other_err_cnt} 个目录读取失败"
        else:
            err_desc = f"{timeout_cnt} 个目录读取超时、{other_err_cnt} 个目录读取失败"

        if verified_total == 0 and retained_total > 0:
            banner_msg = f"本次初检未完成。{err_desc}，已保留上次核实的 {retained_total} 季。"
        elif verified_total > 0 and retained_total > 0:
            banner_msg = f"本次初检未完成。{err_desc}，本次已更新 {verified_total} 季，已保留上次核实的 {retained_total} 季。"
        elif verified_total > 0:
            banner_msg = f"本次初检未完成。{err_desc}，本次已更新 {verified_total} 季。"
        else:
            banner_msg = f"本次初检未完成。{err_desc}。"
    elif unscanned_dirs:
        if retained_total > 0:
            banner_msg = f"本次初检未完成。尚有 {len(unscanned_dirs)} 个目录未扫描，已保留上次核实的 {retained_total} 季。"
        else:
            banner_msg = f"本次初检未完成。尚有 {len(unscanned_dirs)} 个目录未扫描。"
    else:
        banner_msg = "本次初检未完成，部分范围待重新核实。"

    return {
        "complete": False,
        "root_read_failed": root_read_failed,
        "failed_directories": failed_dirs,
        "unscanned_directories": unscanned_dirs,
        "retained_season_count": retained_total,
        "verified_season_count": verified_total,
        "retained_category_counts": retained_cat_counts,
        "retained_summary_labels": retained_labels,
        "banner_message": banner_msg,
        "checked_at": checked_at,
    }


async def refresh_task_summary(task_id: str, db: AsyncSession) -> dict[str, Any]:
    """统一重算 Task.summary_json（按作品季互斥分流与唯一主待办归并）。"""
    task = await db.get(Task, task_id)
    stmt = select(SeasonRecord).where(SeasonRecord.task_id == task_id)
    res = await db.execute(stmt)
    from app.services.source_cleanup_state import pending_root_cleanup_ids
    summary_records = list(res.scalars().all())
    pending_roots = await pending_root_cleanup_ids(db, summary_records)
    all_seasons = [
        s
        for s in summary_records
        if s.id in pending_roots or s.status not in ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")
    ]

    import inspect as _inspect
    from app.models.directory_group import DirectoryGroup
    from app.core.season_classifier import consolidate_seasons_to_work_records

    scalars_fn = getattr(db, "scalars", None)
    dg_call = (
        scalars_fn(
            select(DirectoryGroup.id).where(
                DirectoryGroup.task_id == task_id,
                DirectoryGroup.status == "pending_confirm",
            )
        )
        if callable(scalars_fn)
        else None
    )
    pending_dir_group_ids = (
        set((await dg_call).all()) if _inspect.isawaitable(dg_call) else set()
    )

    if pending_dir_group_ids:
        from app.services.source_presence import group_sources_absent
        groups = list((await db.scalars(select(DirectoryGroup).where(DirectoryGroup.id.in_(pending_dir_group_ids)))).all())
        pending_dir_group_ids -= {g.id for g in groups if group_sources_absent(_parse_json_safe(g.paths_json, []), summary_records)}

    # 单次汇总只读取一次三类台账；分集查询保留跨任务防重语义。
    gap_seasons = [s for s in all_seasons if s.status in ("download_needed", "period_missing", "airing") or _parse_json_safe(s.missing_episodes_json, [])
                   or (_parse_json_safe(s.evidence_json, {}).get("post_download_review") or {}).get("state") == "pending"]
    prefetched = await prefetch_gap_fill_state(db, task_id, gap_seasons)
    gap_ids = {r.id for r in gap_seasons}

    records_with_gap_view: list[dict[str, Any]] = []
    for s in all_seasons:
        gap_view = None
        if s.id in gap_ids:
            gap_view = await compute_season_gap_fill_view(db, s, prefetched=prefetched)
        records_with_gap_view.append({
            "id": s.id,
            "task_id": s.task_id,
            "show_name": s.show_name,
            "show_path": s.show_path,
            "tmdb_id": s.tmdb_id,
            "season_number": s.season_number,
            "season_path": s.season_path,
            "total_episodes": s.total_episodes,
            "local_episode_count": s.local_episode_count,
            "recognized_episodes": _parse_json_safe(s.recognized_episodes_json, []),
            "missing_episodes": _parse_json_safe(s.missing_episodes_json, []),
            "duplicate_episodes": _parse_json_safe(s.duplicate_episodes_json, []),
            "status": "already_archived" if s.id in pending_roots else s.status,
            "status_detail": s.status_detail,
            "archive_target_path": s.archive_target_path,
            "season_finished": s.season_finished,
            "evidence": _parse_json_safe(getattr(s, "evidence_json", None), {}),
            "conflict": _parse_json_safe(getattr(s, "conflict_json", None), {}),
            "mapping": _parse_json_safe(getattr(s, "mapping_json", None), {}),
            "gap_fill_state": gap_view,
        })

    work_records, counts = consolidate_seasons_to_work_records(records_with_gap_view, pending_dir_group_ids)

    prev_summary = _parse_json_safe(getattr(task, "summary_json", None), {}) if task else {}
    raw_integrity = prev_summary.get("inspection_integrity") if isinstance(prev_summary, dict) else None
    integrity_summary = compute_inspection_integrity_summary(work_records, raw_integrity)
    reconcile_stats = compute_directory_reconciliation(
        summary_records=summary_records,
        active_seasons=all_seasons,
        work_records=work_records,
        counts=counts,
        prev_summary=prev_summary if isinstance(prev_summary, dict) else None,
    )
    summary = {
        "archive_ready": counts["archive"],
        "review_needed": counts["review"],
        "review_clean_seasons": counts.get("review_clean", 0),
        "download_needed": max(0, counts["download"] - counts["download_pushed"]),
        "download_pushed": counts["download_pushed"],
        "download_no_resource": counts["download_no_resource"],
        "airing": counts["airing"],
        "archive_check": counts["anomaly"],
        "already_archived": 0,
        "total_seasons": counts["total_work_seasons"],
        "pending_directory_groups": len(pending_dir_group_ids),
        "held_seasons": counts.get("held", 0),
        "anomaly_decision": counts.get("anomaly_decision", 0),
        "anomaly_cleanable": counts.get("anomaly_cleanable", 0),
        "anomaly_pending_evidence": counts.get("anomaly_pending_evidence", 0),
        **reconcile_stats,
        "inspection_integrity": integrity_summary,
    }
    if isinstance(prev_summary, dict):
        if prev_summary.get("last_airing_transitions"):
            summary["last_airing_transitions"] = prev_summary["last_airing_transitions"]
            summary["still_airing_count"] = counts["airing"]
        if prev_summary.get("ledger_checked_at"):
            summary["ledger_checked_at"] = prev_summary["ledger_checked_at"]
        if prev_summary.get("ledger_diffs"):
            summary["ledger_diffs"] = prev_summary["ledger_diffs"]

    # 若数据库已维护本任务源路径的独立实盘账本，实时同步最新顶层物理目录计数（支持合法清空为 0，区分未盘点）
    if task and getattr(task, "source_path", None) and isinstance(db, AsyncSession):
        try:
            from app.services.directory_ledger_service import query_directory_ledger_and_audits

            live_led = await query_directory_ledger_and_audits(db, scope_root=task.source_path)
            lc = live_led.get("counts") or {}
            verified_empty = bool(live_led.get("ledger_verified_empty"))
            if int(lc.get("top_level_dir_count") or 0) > 0 or live_led.get("checked_at") or verified_empty:
                summary["top_level_dir_count"] = int(lc.get("top_level_dir_count") or 0)
                summary["physical_season_dir_count"] = int(lc.get("physical_season_dir_count") or 0)
                summary["total_file_count"] = int(lc.get("total_file_count") or 0)
                summary["video_file_count"] = int(lc.get("video_file_count") or 0)
                summary["managed_with_video_count"] = int(lc.get("managed_with_video_count") or 0)
                summary["attachment_shell_count"] = int(lc.get("attachment_shell_count") or 0)
                summary["archive_matched_shell_count"] = int(lc.get("archive_matched_shell_count") or 0)
                summary["unmatched_shell_count"] = int(lc.get("unmatched_shell_count") or 0)
                summary["nested_same_id_count"] = int(lc.get("nested_same_id_count") or 0)
                summary["season_attachment_only_count"] = int(lc.get("season_attachment_only_count") or 0)
                summary["read_failed_dir_count"] = int(lc.get("read_failed_count") or 0)
                summary["unscanned_dir_count"] = int(lc.get("unscanned_count") or 0)
                summary["ledger_verified_empty"] = verified_empty
                if live_led.get("checked_at"):
                    summary["ledger_checked_at"] = live_led["checked_at"]
        except Exception:
            pass
    if task:
        task.summary_json = json.dumps(summary, ensure_ascii=False)  # type: ignore[assignment]
    return summary
