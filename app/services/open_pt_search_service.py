"""开放 API PT 站影视剧资源检索服务 (Live Search, Snapshot Cache, Shielded Singleflight & Async Batch Jobs).

核心保障：
1. 纯只读检索：绝不向 MoviePilot 提交任何下载任务，绝不暴露 enclosure/download_url/passkey。
2. Singleflight + asyncio.shield：并发相同查询共享单次 MP 回源，单个客户端断连不影响同行请求。
3. snapshot_id 本地快照分页：翻页 0 上游请求、0 数据漂移。
4. 全局并发信号量与按 Key 实时回源配额，批量作业 2 秒串行节流防 PT 站反爬风控。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.moviepilot import MoviePilotClient
from app.config import get_settings
from app.core.open_api_auth import (
    OpenApiError,
    OpenApiKeyPrincipal,
    enforce_pt_live_rate_limit,
    get_Key_by_id,
    scrub_sensitive_text,
)
from app.database import async_session
from app.models.external_issue import OpenPtSearchJob, new_pt_job_id
from app.schemas.open_v1 import (
    OpenApiPaginationMeta,
    OpenApiQueryMeta,
    PtArbiterSummaryOut,
    PtResourceItemOut,
    PtSearchDataOut,
    PtSearchJobCreateRequest,
    PtSearchJobOut,
    PtSearchJobQueryResultOut,
    PtSearchRequest,
    PtSiteCatalogOut,
    PtSiteItemOut,
)
from app.services.download_service import get_gap_fill_site_rules
from app.services.open_torrent_arbiter import (
    normalize_pt_candidate,
    summarize_tv_torrents_arbiter,
)

log = logging.getLogger("mediaflow.open_pt_search")

_RESOLUTION_ORDER = {
    "2160p": 4,
    "1080p": 3,
    "1080i": 3,
    "720p": 2,
    "576p": 1,
    "480p": 1,
}


@dataclass
class _PtSearchSnapshot:
    snapshot_id: str
    query_key: str
    created_monotonic: float
    expires_monotonic: float
    expires_iso: str
    media_type: str
    search_mode: str
    tmdb_id: int | None
    season: int | None
    keyword_fallback_used: bool
    effective_site_ids: list[int]
    elapsed_ms: float
    total_raw: int
    items: list[PtResourceItemOut]
    arbiter_summary: PtArbiterSummaryOut | None


_SNAPSHOTS_BY_ID: dict[str, _PtSearchSnapshot] = {}
_SNAPSHOT_ID_BY_QKEY: dict[str, str] = {}
_INFLIGHT_TASKS: dict[str, asyncio.Task[_PtSearchSnapshot]] = {}
_LIVE_SEMAPHORE: asyncio.Semaphore | None = None
_LIVE_SEMAPHORE_LIMIT: int = 0
_BG_JOB_TASKS: dict[str, asyncio.Task[None]] = {}

_MAX_SNAPSHOTS = 256


def clear_open_pt_search_caches() -> None:
    """清空内存检索快照与信号量（供离线测试隔离状态）。"""
    _SNAPSHOTS_BY_ID.clear()
    _SNAPSHOT_ID_BY_QKEY.clear()
    _INFLIGHT_TASKS.clear()
    global _LIVE_SEMAPHORE, _LIVE_SEMAPHORE_LIMIT
    _LIVE_SEMAPHORE = None
    _LIVE_SEMAPHORE_LIMIT = 0


def _get_live_semaphore() -> asyncio.Semaphore:
    global _LIVE_SEMAPHORE, _LIVE_SEMAPHORE_LIMIT
    limit = max(1, int(get_settings().open_pt_search_max_concurrency or 2))
    if _LIVE_SEMAPHORE is None or _LIVE_SEMAPHORE_LIMIT != limit:
        _LIVE_SEMAPHORE = asyncio.Semaphore(limit)
        _LIVE_SEMAPHORE_LIMIT = limit
    return _LIVE_SEMAPHORE


def _prune_expired_snapshots() -> None:
    now = time.monotonic()
    expired_ids = [sid for sid, snap in _SNAPSHOTS_BY_ID.items() if snap.expires_monotonic <= now]
    for sid in expired_ids:
        snap = _SNAPSHOTS_BY_ID.pop(sid, None)
        if snap and _SNAPSHOT_ID_BY_QKEY.get(snap.query_key) == sid:
            _SNAPSHOT_ID_BY_QKEY.pop(snap.query_key, None)
    while len(_SNAPSHOTS_BY_ID) > _MAX_SNAPSHOTS:
        oldest_sid = next(iter(_SNAPSHOTS_BY_ID))
        snap = _SNAPSHOTS_BY_ID.pop(oldest_sid, None)
        if snap and _SNAPSHOT_ID_BY_QKEY.get(snap.query_key) == oldest_sid:
            _SNAPSHOT_ID_BY_QKEY.pop(snap.query_key, None)


def _ensure_mp_configured() -> None:
    settings = get_settings()
    if not (settings.mp_url and settings.mp_token):
        raise OpenApiError(503, "UPSTREAM_NOT_CONFIGURED", "MediaFlow 尚未配置 MoviePilot 连接参数")


async def list_sanitized_pt_sites(db: AsyncSession) -> PtSiteCatalogOut:
    """获取严格脱敏后的 PT 站点目录、MP 默认索引站点与 MediaFlow 动漫/非动漫分类站点规则。"""
    _ensure_mp_configured()
    mp = MoviePilotClient()
    try:
        sites_raw = await mp.get_sites(sanitize=True)
        idx_res = await mp.get_indexer_sites()
        rules_res = await get_gap_fill_site_rules(db, mp=mp)
    except OpenApiError:
        raise
    except Exception as exc:
        raise OpenApiError(502, "UPSTREAM_ERROR", f"读取 MoviePilot 站点目录失败: {exc}") from exc
    finally:
        await mp.close()

    sites = [
        PtSiteItemOut(
            id=s.get("id", ""),
            name=str(s.get("name") or ""),
            domain=str(s.get("domain") or ""),
            url=str(s.get("url") or ""),
            is_active=bool(s.get("is_active", True)),
            public=bool(s.get("public", False)),
            pri=int(s["pri"]) if s.get("pri") is not None and str(s.get("pri")).lstrip("-").isdigit() else None,
            comment=scrub_sensitive_text(str(s.get("comment") or "")),
        )
        for s in sites_raw
        if isinstance(s, dict)
    ]

    mp_default_ids = [int(x) for x in (idx_res.get("value") or []) if str(x).lstrip("-").isdigit()]
    rules_map = rules_res.get("rules") if isinstance(rules_res, dict) else {}
    anime_rule = rules_map.get("anime") if isinstance(rules_map, dict) else {}
    non_anime_rule = rules_map.get("non_anime") if isinstance(rules_map, dict) else {}

    anime_ids = [
        int(x) for x in ((anime_rule or {}).get("selected_site_ids") or [])
        if str(x).lstrip("-").isdigit()
    ]
    non_anime_ids = [
        int(x) for x in ((non_anime_rule or {}).get("selected_site_ids") or [])
        if str(x).lstrip("-").isdigit()
    ]

    return PtSiteCatalogOut(
        sites=sites,
        mp_default_indexer_site_ids=mp_default_ids,
        mediaflow_anime_site_ids=anime_ids,
        mediaflow_non_anime_site_ids=non_anime_ids,
        fetched_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def validate_pt_search_request(req: PtSearchRequest) -> None:
    """校验新建 PT 检索请求的业务参数合法性。"""
    if req.snapshot_id:
        return
    if req.tmdb_id is None and not req.keyword.strip():
        raise OpenApiError(400, "INVALID_ARGUMENT", "未传 snapshot_id 时，必须至少提供 tmdb_id 或非空 keyword")
    if req.site_policy == "explicit":
        if not req.site_ids:
            raise OpenApiError(
                400,
                "INVALID_ARGUMENT",
                "site_policy='explicit' 时必须提供非空 site_ids，严禁空列表退化为全站扫描",
            )
    elif req.site_policy == "mediaflow_rule":
        if req.category not in ("anime", "non_anime"):
            raise OpenApiError(
                400,
                "INVALID_ARGUMENT",
                "site_policy='mediaflow_rule' 时必须指定 category ('anime' 或 'non_anime')",
            )


async def _resolve_effective_sites(req: PtSearchRequest) -> list[int] | None:
    """根据 site_policy 解析实际发往 MP 的站点 ID 列表（None 表示交由 MP 默认索引站点决定）。"""
    if req.site_policy == "mp_default":
        return None
    if req.site_policy == "explicit":
        seen: set[int] = set()
        ordered: list[int] = []
        for s in req.site_ids or []:
            iv = int(s)
            if iv not in seen:
                seen.add(iv)
                ordered.append(iv)
        if not ordered:
            raise OpenApiError(400, "INVALID_ARGUMENT", "site_ids 未包含有效的整数站点 ID")
        return ordered

    # mediaflow_rule：使用独立短只读会话读取站点规则，不跨越后续 MP 搜索网络等待
    mp = MoviePilotClient()
    try:
        async with async_session() as db_read:
            rules_res = await get_gap_fill_site_rules(db_read, mp=mp)
    finally:
        await mp.close()

    rules_map = rules_res.get("rules") if isinstance(rules_res, dict) else {}
    cat_rule = (rules_map or {}).get(req.category or "") or {}
    selected = [
        int(x) for x in (cat_rule.get("selected_site_ids") or [])
        if str(x).lstrip("-").isdigit()
    ]
    if not selected:
        raise OpenApiError(
            400,
            "INVALID_ARGUMENT",
            f"MediaFlow 尚未为分类 '{req.category}' 配置有效的站点列表",
        )
    return selected


def _build_canonical_query_key(req: PtSearchRequest, effective_sites: list[int] | None) -> str:
    eff_season = req.season if req.media_type == "tv" else None
    payload = {
        "media_type": req.media_type,
        "tmdb_id": req.tmdb_id,
        "keyword": req.keyword.strip().casefold(),
        "season": eff_season,
        "year": req.year or "",
        "aliases": sorted(a.strip().casefold() for a in req.aliases if a.strip()),
        "expected_total_episodes": req.expected_total_episodes,
        "site_policy": req.site_policy,
        "sites": list(effective_sites) if effective_sites is not None else "mp_default",
        "keyword_fallback": bool(req.keyword_fallback),
        "verify_identity": bool(req.verify_identity),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _resolution_rank_from_tag(res: str | None) -> int:
    if not res:
        return 0
    low = res.lower()
    if low in _RESOLUTION_ORDER:
        return _RESOLUTION_ORDER[low]
    if low.endswith("p") and low[:-1].isdigit():
        h = int(low[:-1])
        if h >= 1800:
            return 4
        if h >= 950:
            return 3
        if h >= 680:
            return 2
        return 1
    return 0


def _score_item(item: PtResourceItemOut) -> float:
    res_rank = _resolution_rank_from_tag(item.media_tags.resolution)
    res_score = {4: 900, 3: 1000, 2: -300, 1: -800}.get(res_rank, 0)
    cn_score = 400 if item.media_tags.has_chinese else 0
    seeds = item.torrent.seeders or 0
    seed_score = (200 + min(seeds, 80)) if seeds >= 5 else (seeds * 25)
    pack_bonus = 350 if item.episode_scope.scope_kind == "verified_season_pack" else 0
    return float(res_score + cn_score + seed_score + pack_bonus)


def _apply_filters_dedup_sort_and_slice(
    snap: _PtSearchSnapshot,
    req: PtSearchRequest,
    *,
    cache_hit: bool,
) -> tuple[PtSearchDataOut, OpenApiPaginationMeta, OpenApiQueryMeta]:
    min_res_rank = _RESOLUTION_ORDER.get(req.min_resolution, 0) if req.min_resolution else 0
    scope_allow = set(req.scope_filter) if req.scope_filter else None

    filtered: list[PtResourceItemOut] = []
    for item in snap.items:
        if req.verify_identity and not item.identity_check.verified:
            continue
        if req.min_seeders > 0 and (item.torrent.seeders is None or item.torrent.seeders < req.min_seeders):
            continue
        if req.require_chinese and not item.media_tags.has_chinese:
            continue
        if min_res_rank > 0 and _resolution_rank_from_tag(item.media_tags.resolution) < min_res_rank:
            continue
        if scope_allow is not None and item.episode_scope.scope_kind not in scope_allow:
            continue
        filtered.append(item)

    if req.dedup_cross_site:
        merged_map: dict[tuple[str, int], PtResourceItemOut] = {}
        for item in filtered:
            norm_t = re.sub(r"\s+", " ", item.torrent.title).strip().casefold()
            dedup_key = (norm_t, item.torrent.size_bytes or 0)
            existing = merged_map.get(dedup_key)
            if existing is None:
                merged_map[dedup_key] = item.model_copy(deep=True)
            else:
                for src in item.torrent.site_sources or [item.torrent.site_name]:
                    if src and src != "未标站点" and src not in existing.torrent.site_sources:
                        existing.torrent.site_sources.append(src)
                if (item.torrent.seeders or 0) > (existing.torrent.seeders or 0):
                    sources_union = list(existing.torrent.site_sources)
                    best_copy = item.model_copy(deep=True)
                    for s in best_copy.torrent.site_sources:
                        if s not in sources_union:
                            sources_union.append(s)
                    best_copy.torrent.site_sources = sources_union
                    merged_map[dedup_key] = best_copy
        filtered = list(merged_map.values())

    if req.sort_by == "seeders_desc":
        filtered.sort(key=lambda x: (x.torrent.seeders if x.torrent.seeders is not None else -1, x.torrent.size_bytes or 0), reverse=True)
    elif req.sort_by == "size_asc":
        filtered.sort(key=lambda x: (x.torrent.size_bytes is None, x.torrent.size_bytes or 0))
    elif req.sort_by == "size_desc":
        filtered.sort(key=lambda x: (x.torrent.size_bytes or -1), reverse=True)
    elif req.sort_by == "resolution_desc":
        filtered.sort(
            key=lambda x: (_resolution_rank_from_tag(x.media_tags.resolution), x.torrent.seeders or 0),
            reverse=True,
        )
    elif req.sort_by == "score_desc":
        filtered.sort(key=_score_item, reverse=True)
    # "mp_order" 保留原始顺序

    total_after = len(filtered)
    total_pages = math.ceil(total_after / req.page_size) if total_after > 0 else 0
    start_idx = (req.page - 1) * req.page_size
    sliced = filtered[start_idx : start_idx + req.page_size]

    include_arb = req.include_arbiter if req.include_arbiter is not None else (snap.media_type == "tv")
    arb_out = snap.arbiter_summary if include_arb else None

    data_out = PtSearchDataOut(
        status="completed",
        job_id=None,
        snapshot_id=snap.snapshot_id,
        snapshot_expires_at=snap.expires_iso,
        arbiter_summary=arb_out,
        items=sliced,
    )
    page_meta = OpenApiPaginationMeta(
        page=req.page,
        page_size=req.page_size,
        total=total_after,
        total_pages=total_pages,
        has_next=req.page < total_pages,
        total_raw=snap.total_raw,
    )
    query_meta = OpenApiQueryMeta(
        media_type=snap.media_type,  # type: ignore[arg-type]
        search_mode="snapshot" if req.snapshot_id else snap.search_mode,  # type: ignore[arg-type]
        tmdb_id=snap.tmdb_id,
        season=snap.season,
        keyword_fallback_used=snap.keyword_fallback_used,
        effective_site_ids=list(snap.effective_site_ids),
        cache_hit=cache_hit,
        elapsed_ms=0.0 if cache_hit else snap.elapsed_ms,
    )
    return data_out, page_meta, query_meta


async def _execute_live_mp_fetch(
    req: PtSearchRequest,
    query_key: str,
    effective_sites: list[int] | None,
) -> _PtSearchSnapshot:
    """在全局并发信号量保护下向 MoviePilot 执行一次真实检索并构建规范化本地快照。"""
    sem = _get_live_semaphore()
    try:
        await asyncio.wait_for(sem.acquire(), timeout=5.0)
    except asyncio.TimeoutError as exc:
        raise OpenApiError(
            429,
            "RATE_LIMITED",
            "全局 PT 实时检索并发通道已满，请稍后重试",
            headers={"Retry-After": "5"},
        ) from exc

    t0 = time.monotonic()
    try:
        mp = MoviePilotClient()
        try:
            eff_season = req.season if req.media_type == "tv" else None
            kw = req.keyword.strip()
            search_mode = "tmdb" if (req.tmdb_id and req.tmdb_id > 0) else "keyword"
            fallback_used = False

            raw_results = await mp.search_resources(
                tmdb_id=req.tmdb_id,
                season=eff_season,
                title=kw or None,
                sites=effective_sites,
                media_type=req.media_type,
            )

            if (
                not raw_results
                and search_mode == "tmdb"
                and req.keyword_fallback
                and kw
            ):
                fallback_used = True
                raw_results = await mp.search_resources(
                    tmdb_id=None,
                    season=eff_season,
                    title=kw,
                    sites=effective_sites,
                    media_type=req.media_type,
                )
        except OpenApiError:
            raise
        except httpx.TimeoutException as exc:
            raise OpenApiError(504, "UPSTREAM_TIMEOUT", f"MoviePilot 资源检索超时: {exc}") from exc
        except Exception as exc:
            raise OpenApiError(502, "UPSTREAM_ERROR", f"MoviePilot 资源检索失败: {exc}") from exc
        finally:
            await mp.close()

        if not isinstance(raw_results, list):
            raise OpenApiError(502, "UPSTREAM_ERROR", "MoviePilot 返回了非列表检索结果")

        expected_titles = [t for t in [kw, *req.aliases] if t.strip()]
        normalized_all: list[PtResourceItemOut] = []
        valid_raw: list[dict[str, Any]] = []
        for row in raw_results:
            if not isinstance(row, dict):
                continue
            valid_raw.append(row)
            try:
                item = normalize_pt_candidate(
                    row,
                    media_type=req.media_type,
                    search_tmdb_id=req.tmdb_id,
                    target_season=eff_season,
                    expected_year=req.year or "",
                    expected_titles=expected_titles or None,
                    expected_total_episodes=req.expected_total_episodes,
                    verify_identity=True if fallback_used else req.verify_identity,
                    keyword_fallback=fallback_used or (search_mode == "keyword"),
                )
                normalized_all.append(item)
            except Exception as item_exc:
                log.warning("单条 PT 候选解析异常已隔离: %s", item_exc)

        arbiter: PtArbiterSummaryOut | None = None
        if req.media_type == "tv":
            arbiter = summarize_tv_torrents_arbiter(
                valid_raw,
                normalized_all,
                show_title=kw,
                aliases=req.aliases,
                tmdb_id=req.tmdb_id,
                season_num=eff_season,
                year=req.year or "",
                expected_total_episodes=req.expected_total_episodes,
            )

        ttl = max(30, int(get_settings().open_pt_search_cache_ttl_seconds or 1200))
        now_m = time.monotonic()
        exp_dt = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        snap = _PtSearchSnapshot(
            snapshot_id=f"snap_{uuid4().hex[:16]}",
            query_key=query_key,
            created_monotonic=now_m,
            expires_monotonic=now_m + ttl,
            expires_iso=exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            media_type=req.media_type,
            search_mode=search_mode,
            tmdb_id=req.tmdb_id,
            season=eff_season,
            keyword_fallback_used=fallback_used,
            effective_site_ids=list(effective_sites or []),
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
            total_raw=len(valid_raw),
            items=normalized_all,
            arbiter_summary=arbiter,
        )
        _prune_expired_snapshots()
        _SNAPSHOTS_BY_ID[snap.snapshot_id] = snap
        _SNAPSHOT_ID_BY_QKEY[query_key] = snap.snapshot_id
        return snap
    finally:
        sem.release()


def _get_or_spawn_singleflight(
    req: PtSearchRequest,
    query_key: str,
    effective_sites: list[int] | None,
) -> tuple[asyncio.Task[_PtSearchSnapshot], bool]:
    existing = _INFLIGHT_TASKS.get(query_key)
    if existing is not None and not existing.done():
        return existing, True

    task = asyncio.create_task(_execute_live_mp_fetch(req, query_key, effective_sites))
    _INFLIGHT_TASKS[query_key] = task

    def _cleanup(fut: asyncio.Task[_PtSearchSnapshot]) -> None:
        if _INFLIGHT_TASKS.get(query_key) is fut:
            _INFLIGHT_TASKS.pop(query_key, None)
        # 消费潜在未读取异常，防止后台任务无人等待时产生 Task exception was never retrieved 警告
        if not fut.cancelled():
            _ = fut.exception()

    task.add_done_callback(_cleanup)
    return task, False


async def execute_open_pt_search(
    req: PtSearchRequest,
    principal: OpenApiKeyPrincipal,
) -> tuple[int, PtSearchDataOut, OpenApiPaginationMeta | None, OpenApiQueryMeta | None, dict[str, str]]:
    """执行单次 PT 资源检索（支持快照零开销翻页、20 分钟缓存、Shielded Singleflight 与超时转 202）。"""
    _prune_expired_snapshots()
    validate_pt_search_request(req)

    # 模式 A：快照翻页（0 上游开销、不扣减实时回源配额）
    if req.snapshot_id:
        snap = _SNAPSHOTS_BY_ID.get(req.snapshot_id.strip())
        if snap is None or snap.expires_monotonic <= time.monotonic():
            raise OpenApiError(
                410,
                "SNAPSHOT_EXPIRED",
                f"检索快照 ({req.snapshot_id}) 已过期或不存在，请重新发起第 1 页查询",
            )
        data_out, page_meta, query_meta = _apply_filters_dedup_sort_and_slice(snap, req, cache_hit=True)
        return 200, data_out, page_meta, query_meta, {}

    # 模式 B：新建或复用缓存查询
    _ensure_mp_configured()
    effective_sites = await _resolve_effective_sites(req)
    query_key = _build_canonical_query_key(req, effective_sites)

    if req.cache_mode == "prefer_cache":
        cached_sid = _SNAPSHOT_ID_BY_QKEY.get(query_key)
        if cached_sid:
            snap = _SNAPSHOTS_BY_ID.get(cached_sid)
            if snap is not None and snap.expires_monotonic > time.monotonic():
                data_out, page_meta, query_meta = _apply_filters_dedup_sort_and_slice(snap, req, cache_hit=True)
                return 200, data_out, page_meta, query_meta, {}

    shared_task, joined_inflight = _get_or_spawn_singleflight(req, query_key, effective_sites)
    if not joined_inflight:
        try:
            enforce_pt_live_rate_limit(principal)
        except OpenApiError:
            shared_task.cancel()
            _INFLIGHT_TASKS.pop(query_key, None)
            raise

    try:
        snap = await asyncio.wait_for(asyncio.shield(shared_task), timeout=float(req.timeout_seconds))
    except asyncio.TimeoutError as exc:
        if not req.fallback_to_async:
            raise OpenApiError(504, "UPSTREAM_TIMEOUT", f"PT 站点检索超过 {req.timeout_seconds}s 未返回") from exc
        # 平滑降级为异步作业（底层 shared_task 继续运行不中断！）
        job_id = await _create_fallback_async_job_for_inflight(req, principal, shared_task)
        location = f"/api/open/v1/pt/search/jobs/{job_id}"
        accepted_data = PtSearchDataOut(
            status="running",
            job_id=job_id,
            snapshot_id=None,
            snapshot_expires_at=None,
            arbiter_summary=None,
            items=[],
        )
        return 202, accepted_data, None, None, {"Location": location}

    data_out, page_meta, query_meta = _apply_filters_dedup_sort_and_slice(snap, req, cache_hit=False)
    return 200, data_out, page_meta, query_meta, {}


# ── 静态绑定终态 Webhook 投递通用工具 ─────────────────────────

async def _send_webhook_http_post(url: str, body_bytes: bytes, headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        return await client.post(url, content=body_bytes, headers=headers)


async def deliver_static_webhook(
    api_key_id: str,
    event_name: str,
    envelope_payload: dict[str, Any],
    *,
    expected_webhook_url: str | None = None,
) -> str:
    """向 API Key 静态绑定的 webhook_url 发送终态通知（禁止重定向，每次投递前复核 Key/有效期/目标）。"""
    from app.core.runtime_locks import normalize_comparable_url

    def _resolve_active_target() -> tuple[OpenApiKeyPrincipal | None, str]:
        principal = get_Key_by_id(api_key_id, check_expiry=True)
        if principal is None or not principal.webhook_url:
            return None, "not_configured"
        if expected_webhook_url:
            if normalize_comparable_url(principal.webhook_url) != normalize_comparable_url(expected_webhook_url):
                return None, "skipped"
        return principal, "ok"

    principal, check_st = _resolve_active_target()
    if principal is None:
        return check_st

    body_bytes = json.dumps(envelope_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    delivery_id = f"dlv_{uuid4().hex[:16]}"
    is_test = os.environ.get("MEDIAFLOW_ISOLATED_TEST") == "1"
    backoffs = (0.01, 0.02, 0.05) if is_test else (5.0, 30.0, 120.0)

    for attempt in range(len(backoffs) + 1):
        # 每次重试前重新核验 Key 是否仍启用、未过期且回调目标未变更
        live_principal, live_st = _resolve_active_target()
        if live_principal is None or not live_principal.webhook_url:
            return "skipped" if live_st == "skipped" else "not_configured"
        ts_str = str(int(time.time()))
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "X-MediaFlow-Event": event_name,
            "X-MediaFlow-Delivery-Id": delivery_id,
            "X-MediaFlow-Timestamp": ts_str,
        }
        if live_principal.webhook_secret:
            sig_msg = f"{ts_str}.".encode("utf-8") + body_bytes
            sig_hex = hmac.new(live_principal.webhook_secret.encode("utf-8"), sig_msg, hashlib.sha256).hexdigest()
            headers["X-MediaFlow-Signature"] = f"sha256={sig_hex}"
        try:
            resp = await _send_webhook_http_post(live_principal.webhook_url, body_bytes, headers)
            if 200 <= resp.status_code < 300:
                return "delivered"
        except Exception as exc:
            log.warning(
                "Webhook 投递尝试 #%d 失败 [%s]: %s",
                attempt + 1,
                event_name,
                scrub_sensitive_text(f"{type(exc).__name__}"),
            )
        if attempt < len(backoffs):
            await asyncio.sleep(backoffs[attempt])
    return "failed"


# ── 异步批量 PT 检索作业 (P03 / P04) ──────────────────────────

def _fmt_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def serialize_pt_search_job(job: OpenPtSearchJob) -> PtSearchJobOut:
    try:
        raw_results = json.loads(job.results_json or "[]")
    except Exception:
        raw_results = []
    results = [PtSearchJobQueryResultOut.model_validate(r) for r in raw_results if isinstance(r, dict)]
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return PtSearchJobOut(
        job_id=job.id,
        status=job.status,  # type: ignore[arg-type]
        is_terminal=job.status in ("completed", "failed"),
        total_queries=job.total_queries,
        completed_queries=job.completed_queries,
        failed_queries=job.failed_queries,
        results=results,
        error_message=job.error_message,
        created_at=_fmt_dt(job.created_at) or now_str,
        updated_at=_fmt_dt(job.updated_at) or now_str,
        finished_at=_fmt_dt(job.finished_at),
    )


async def _create_fallback_async_job_for_inflight(
    req: PtSearchRequest,
    principal: OpenApiKeyPrincipal,
    shared_task: asyncio.Task[_PtSearchSnapshot],
) -> str:
    job_id = new_pt_job_id()
    has_wh = bool(principal.webhook_url)
    async with async_session() as db:
        job = OpenPtSearchJob(
            id=job_id,
            api_key_id=principal.key_id,
            status="running",
            total_queries=1,
            completed_queries=0,
            failed_queries=0,
            queries_json=json.dumps([req.model_dump(mode="json")], ensure_ascii=False),
            results_json="[]",
            notify_webhook=True,
            webhook_status="pending" if has_wh else "not_configured",
            webhook_target_url=principal.webhook_url or "",
        )
        db.add(job)
        await db.commit()

    async def _await_and_finalize() -> None:
        try:
            snap = await asyncio.shield(shared_task)
            data_out, page_meta, query_meta = _apply_filters_dedup_sort_and_slice(snap, req, cache_hit=False)
            res_item = PtSearchJobQueryResultOut(
                index=0,
                ok=True,
                query_meta=query_meta,
                total_matched=page_meta.total,
                arbiter_summary=data_out.arbiter_summary,
                items=data_out.items,
            )
            async with async_session() as db_w:
                row = await db_w.get(OpenPtSearchJob, job_id)
                if row:
                    row.status = "completed"
                    row.completed_queries = 1
                    row.results_json = json.dumps([res_item.model_dump(mode="json")], ensure_ascii=False)
                    row.finished_at = datetime.now(timezone.utc)
                    await db_w.commit()
        except Exception as exc:
            err_code = exc.code if isinstance(exc, OpenApiError) else "UPSTREAM_ERROR"
            err_msg = exc.message if isinstance(exc, OpenApiError) else scrub_sensitive_text(str(exc))
            res_item = PtSearchJobQueryResultOut(
                index=0,
                ok=False,
                error_code=err_code,
                error_message=err_msg,
            )
            async with async_session() as db_w:
                row = await db_w.get(OpenPtSearchJob, job_id)
                if row:
                    row.status = "failed"
                    row.failed_queries = 1
                    row.error_message = err_msg
                    row.results_json = json.dumps([res_item.model_dump(mode="json")], ensure_ascii=False)
                    row.finished_at = datetime.now(timezone.utc)
                    await db_w.commit()
        finally:
            _BG_JOB_TASKS.pop(job_id, None)

    _BG_JOB_TASKS[job_id] = asyncio.create_task(_await_and_finalize())
    return job_id


async def _run_batch_pt_search_job(job_id: str, principal: OpenApiKeyPrincipal) -> None:
    from app.schemas.open_v1 import build_open_meta

    try:
        async with async_session() as db_r:
            job = await db_r.get(OpenPtSearchJob, job_id)
            if not job:
                return
            queries_raw = json.loads(job.queries_json or "[]")
            notify_wh = bool(job.notify_webhook)
            pinned_wh_url = str(getattr(job, "webhook_target_url", "") or "").strip() or None
            job.status = "running"
            await db_r.commit()

        queries = [PtSearchRequest.model_validate(q) for q in queries_raw]
        results: list[dict[str, Any]] = []
        completed_cnt = 0
        failed_cnt = 0
        is_test = os.environ.get("MEDIAFLOW_ISOLATED_TEST") == "1"
        throttle_sec = 0.0 if is_test else 2.0

        for idx, q in enumerate(queries):
            if idx > 0 and throttle_sec > 0:
                await asyncio.sleep(throttle_sec)
            try:
                validate_pt_search_request(q)
                _ensure_mp_configured()
                eff_sites = await _resolve_effective_sites(q)
                qkey = _build_canonical_query_key(q, eff_sites)
                snap: _PtSearchSnapshot | None = None
                cache_hit = False
                if q.cache_mode == "prefer_cache":
                    sid = _SNAPSHOT_ID_BY_QKEY.get(qkey)
                    if sid and sid in _SNAPSHOTS_BY_ID and _SNAPSHOTS_BY_ID[sid].expires_monotonic > time.monotonic():
                        snap = _SNAPSHOTS_BY_ID[sid]
                        cache_hit = True
                if snap is None:
                    shared_task, _ = _get_or_spawn_singleflight(q, qkey, eff_sites)
                    snap = await asyncio.shield(shared_task)
                data_out, page_meta, query_meta = _apply_filters_dedup_sort_and_slice(snap, q, cache_hit=cache_hit)
                item_out = PtSearchJobQueryResultOut(
                    index=idx,
                    ok=True,
                    query_meta=query_meta,
                    total_matched=page_meta.total,
                    arbiter_summary=data_out.arbiter_summary,
                    items=data_out.items,
                )
                completed_cnt += 1
            except Exception as q_exc:
                code = q_exc.code if isinstance(q_exc, OpenApiError) else "UPSTREAM_ERROR"
                msg = q_exc.message if isinstance(q_exc, OpenApiError) else scrub_sensitive_text(str(q_exc))
                item_out = PtSearchJobQueryResultOut(
                    index=idx,
                    ok=False,
                    error_code=code,
                    error_message=msg,
                )
                failed_cnt += 1
            results.append(item_out.model_dump(mode="json"))

            async with async_session() as db_step:
                row = await db_step.get(OpenPtSearchJob, job_id)
                if row:
                    row.completed_queries = completed_cnt
                    row.failed_queries = failed_cnt
                    row.results_json = json.dumps(results, ensure_ascii=False)
                    await db_step.commit()

        final_out: PtSearchJobOut | None = None
        async with async_session() as db_fin:
            row = await db_fin.get(OpenPtSearchJob, job_id)
            if row:
                row.status = "failed" if (failed_cnt == len(queries) and completed_cnt == 0) else "completed"
                row.completed_queries = completed_cnt
                row.failed_queries = failed_cnt
                row.results_json = json.dumps(results, ensure_ascii=False)
                row.finished_at = datetime.now(timezone.utc)
                await db_fin.commit()
                await db_fin.refresh(row)
                final_out = serialize_pt_search_job(row)

        if notify_wh and final_out is not None and (pinned_wh_url or principal.webhook_url):
            wh_payload = {
                "data": final_out.model_dump(mode="json"),
                "meta": build_open_meta().model_dump(mode="json", exclude_none=True),
            }
            wh_status = await deliver_static_webhook(
                principal.key_id,
                "pt_search_job.terminal",
                wh_payload,
                expected_webhook_url=pinned_wh_url or principal.webhook_url,
            )
            async with async_session() as db_wh:
                row = await db_wh.get(OpenPtSearchJob, job_id)
                if row:
                    row.webhook_status = wh_status
                    await db_wh.commit()
    except Exception as fatal_exc:
        log.exception("批量 PT 检索作业执行异常 [%s]: %s", job_id, fatal_exc)
        async with async_session() as db_err:
            row = await db_err.get(OpenPtSearchJob, job_id)
            if row:
                row.status = "failed"
                row.error_message = scrub_sensitive_text(str(fatal_exc))
                row.finished_at = datetime.now(timezone.utc)
                await db_err.commit()
    finally:
        _BG_JOB_TASKS.pop(job_id, None)


async def create_pt_search_batch_job(
    req: PtSearchJobCreateRequest,
    principal: OpenApiKeyPrincipal,
    idempotency_key: str | None = None,
) -> PtSearchJobOut:
    """创建异步批量 PT 检索作业（支持 24h Idempotency-Key 幂等控制）。"""
    _ensure_mp_configured()
    for q in req.queries:
        if q.snapshot_id:
            raise OpenApiError(400, "INVALID_ARGUMENT", "批量异步检索作业不支持传入 snapshot_id")
        validate_pt_search_request(q)

    idem = (idempotency_key or "").strip() or None
    req_hash = hashlib.sha256(
        json.dumps(req.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    async with async_session() as db:
        if idem:
            existing = await db.scalar(select(OpenPtSearchJob).where(OpenPtSearchJob.idempotency_key == idem))
            if existing is not None:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
                created = existing.created_at
                if created and created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if created and created >= cutoff:
                    if existing.request_hash != req_hash:
                        raise OpenApiError(409, "IDEMPOTENCY_CONFLICT", "同一 Idempotency-Key 请求参数不一致")
                    return serialize_pt_search_job(existing)
                existing.idempotency_key = None
                await db.flush()

        job_id = new_pt_job_id()
        has_wh = bool(principal.webhook_url and req.notify_webhook)
        job = OpenPtSearchJob(
            id=job_id,
            idempotency_key=idem,
            request_hash=req_hash,
            api_key_id=principal.key_id,
            status="queued",
            total_queries=len(req.queries),
            completed_queries=0,
            failed_queries=0,
            queries_json=json.dumps([q.model_dump(mode="json") for q in req.queries], ensure_ascii=False),
            results_json="[]",
            notify_webhook=req.notify_webhook,
            webhook_status="pending" if has_wh else "not_configured",
            webhook_target_url=principal.webhook_url or "",
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
        out = serialize_pt_search_job(job)

    _BG_JOB_TASKS[job_id] = asyncio.create_task(_run_batch_pt_search_job(job_id, principal))
    return out


async def get_pt_search_batch_job(db: AsyncSession, job_id: str) -> PtSearchJobOut:
    job = await db.get(OpenPtSearchJob, job_id)
    if not job:
        raise OpenApiError(404, "TARGET_NOT_FOUND", f"异步 PT 检索任务 ({job_id}) 不存在")
    return serialize_pt_search_job(job)
