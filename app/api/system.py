"""系统信息、健康探测、外部服务热配置、开放 API Key 管理与接口状态端点。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time
from typing import Any, Iterable

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import VERSION, get_settings, register_settings_reload_hook
from app.database import get_db

router = APIRouter()
_VERSION = VERSION

# 连通性探测缓存 (状态, 过期时间戳)
_HEALTH_CACHE: dict[str, tuple[str, float]] = {}
_HEALTH_META: dict[str, dict[str, Any]] = {}
_DOUBAN_DETAIL_CACHE: tuple[dict, float] | None = None
_NEODB_DETAIL_CACHE: tuple[dict, float] | None = None
_PT_SIGNIN_DETAIL_CACHE: tuple[dict, float] | None = None
_CACHE_TTL = 30.0  # 30 秒缓存
_NEODB_TTL = 60.0  # NeoDB 公开索引探测 60 秒缓存（force_refresh 可即时跳过）
_PT_SIGNIN_TTL = 60.0  # PT 站点签到矩阵 60 秒缓存（force_refresh 可即时跳过）
_ERROR_RETRY_TTL = 5.0  # 瞬态离线/失败短缓存，便于服务恢复后快速自愈


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def invalidate_health_caches(services: Iterable[str] | None = None) -> None:
    """按目标服务清理进程内健康缓存与元数据（支持全清或按服务专项失效）。"""
    global _DOUBAN_DETAIL_CACHE, _NEODB_DETAIL_CACHE, _PT_SIGNIN_DETAIL_CACHE
    if services is None:
        _HEALTH_CACHE.clear()
        _HEALTH_META.clear()
        _DOUBAN_DETAIL_CACHE = None
        _NEODB_DETAIL_CACHE = None
        _PT_SIGNIN_DETAIL_CACHE = None
        return
    for raw in services:
        k = "moviepilot" if raw == "mp" else str(raw or "").strip().lower()
        _HEALTH_CACHE.pop(k, None)
        _HEALTH_META.pop(k, None)
        if k == "douban":
            _DOUBAN_DETAIL_CACHE = None
        elif k == "neodb":
            _NEODB_DETAIL_CACHE = None
        elif k == "pt_signin":
            _PT_SIGNIN_DETAIL_CACHE = None


def get_health_meta_snapshot() -> dict[str, dict[str, Any]]:
    """返回脱敏的外部服务最近一次探测摘要（供服务配置页与接口状态页共用同一有效结果）。"""
    return {k: dict(v) for k, v in _HEALTH_META.items()}


def _on_settings_file_reloaded(affected_services: set[str]) -> None:
    """多进程场景感知 service_overrides.json 变更时，自动执行本地缓存失效与代次推进。"""
    try:
        from app.services.service_config_service import invalidate_service_runtime_caches

        invalidate_service_runtime_caches(affected_services, mp_url_changed=("moviepilot" in affected_services))
    except Exception:
        invalidate_health_caches(affected_services)


register_settings_reload_hook(_on_settings_file_reloaded)


def _client_ip_from(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host).strip()
    return "unknown"


@router.get("/ready")
async def readiness():
    """容器就绪探测，不访问任何外部服务。"""
    from app.database import async_session

    try:
        async with async_session() as db:
            await db.execute(text("SELECT submitted_at FROM gap_fill_episodes LIMIT 0"))
            await db.execute(text("SELECT history_id FROM dismissed_repair_history LIMIT 0"))
    except Exception:
        raise HTTPException(503, "本地数据库尚未就绪")
    return {"ok": True, "version": VERSION}


@router.get("/version")
async def app_version(request: Request):
    """不依赖外部健康探测的运行版本；首页与本接口共用唯一版本源（已授权时附带脱敏 CD2 接口与网页直达根地址）。"""
    from app.services.admin_auth_service import is_web_auth_enabled, resolve_request_admin_auth

    settings = get_settings()
    auth_required = is_web_auth_enabled(settings) or bool(getattr(settings, "auth_token", None))
    expose_urls = True
    if auth_required:
        expose_urls = bool(resolve_request_admin_auth(request, settings).get("authenticated"))
    return JSONResponse(
        {
            "version": VERSION,
            "cd2_url": ((getattr(settings, "cd2_url", "") or "").strip().rstrip("/")) if expose_urls else "",
            "cd2_web_url": ((getattr(settings, "cd2_web_url", "") or "").strip().rstrip("/")) if expose_urls else "",
        },
        headers={"Cache-Control": "no-store"},
    )


def _record_meta_if_fresh(
    svc_key: str,
    expected_gen: int,
    *,
    cache_status: str | None,
    ttl: float,
    meta: dict[str, Any],
    detail_slot: str | None = None,
    detail_value: dict[str, Any] | None = None,
) -> bool:
    """仅当服务配置代次未发生变化时写入缓存，确保旧版本迟到的探测结果绝不覆盖新版本。"""
    global _DOUBAN_DETAIL_CACHE, _NEODB_DETAIL_CACHE, _PT_SIGNIN_DETAIL_CACHE
    from app.services.service_config_service import get_service_generation

    if get_service_generation(svc_key) != expected_gen:
        return False
    now_ts = time.time()
    if cache_status is not None:
        _HEALTH_CACHE[svc_key] = (cache_status, now_ts + ttl)
    _HEALTH_META[svc_key] = {**meta, "generation": expected_gen}
    if detail_slot == "douban" and detail_value is not None:
        _DOUBAN_DETAIL_CACHE = (detail_value, now_ts + ttl)
    elif detail_slot == "neodb" and detail_value is not None:
        _NEODB_DETAIL_CACHE = (detail_value, now_ts + ttl)
    elif detail_slot == "pt_signin" and detail_value is not None:
        _PT_SIGNIN_DETAIL_CACHE = (detail_value, now_ts + ttl)
    return True


@router.get("/health")
async def health_check(
    force_refresh: bool = Query(default=False, description="强制跳过缓存重新探测"),
    scope: str = Query(
        default="all",
        description="探测范围：all | cd2 | moviepilot | mp | tmdb | douban | neodb | pt_signin",
    ),
) -> dict:
    """健康检查，含五大外部服务连通性状态与 PT 签到核验（支持单项专项重探与代次防覆盖）。"""
    from app.core.runtime_locks import scrub_secret_values
    from app.services.service_config_service import get_service_generation

    settings = get_settings()
    services: dict[str, str] = {}
    now = time.time()

    norm_scope = str(scope or "all").strip().lower()
    if norm_scope == "mp":
        norm_scope = "moviepilot"
    valid_scopes = {"all", "cd2", "moviepilot", "tmdb", "douban", "neodb", "pt_signin"}
    if norm_scope not in valid_scopes:
        norm_scope = "all"

    all_mode = norm_scope == "all"
    cd2_only = norm_scope == "cd2"
    mp_only = norm_scope == "moviepilot"
    tmdb_only = norm_scope == "tmdb"
    douban_only = norm_scope == "douban"
    neodb_only = norm_scope == "neodb"
    pt_signin_only = norm_scope == "pt_signin"
    partial_only = not all_mode

    if force_refresh:
        if all_mode:
            invalidate_health_caches(None)
        elif mp_only:
            invalidate_health_caches(["moviepilot", "pt_signin", "douban", "tmdb"])
        else:
            invalidate_health_caches([norm_scope])

    cd2_url = str(getattr(settings, "cd2_url", "") or "").strip()
    cd2_token = str(getattr(settings, "cd2_token", "") or "").strip()
    mp_url = str(getattr(settings, "mp_url", "") or "").strip()
    mp_token = str(getattr(settings, "mp_token", "") or "").strip()
    tmdb_key = str(getattr(settings, "tmdb_api_key", "") or "").strip()
    neodb_enabled = bool(getattr(settings, "neodb_enabled", True))
    neodb_base_url = str(getattr(settings, "neodb_base_url", "https://neodb.social") or "https://neodb.social").strip()

    async def _check_cd2() -> str:
        if not (all_mode or cd2_only):
            if "cd2" in _HEALTH_CACHE:
                return _HEALTH_CACHE["cd2"][0]
            return "not_configured" if not (cd2_url or cd2_token) else ("incomplete" if not (cd2_url and cd2_token) else "unknown")
        if not force_refresh and "cd2" in _HEALTH_CACHE and _HEALTH_CACHE["cd2"][1] > now:
            return _HEALTH_CACHE["cd2"][0]
        gen = get_service_generation("cd2")
        if not cd2_url and not cd2_token:
            _record_meta_if_fresh(
                "cd2", gen, cache_status=None, ttl=_CACHE_TTL,
                meta={"status": "not_configured", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": "未配置 CD2"},
            )
            return "not_configured"
        if not cd2_url or not cd2_token:
            msg = "缺少 CD2 地址或令牌（需成对配置）"
            _record_meta_if_fresh(
                "cd2", gen, cache_status="error: incomplete", ttl=_ERROR_RETRY_TTL,
                meta={"status": "incomplete", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": msg},
            )
            return "error: incomplete"
        t0 = time.perf_counter()
        try:
            from app.clients.clouddrive2 import CloudDrive2Client

            cd2 = CloudDrive2Client()
            try:
                files = await cd2.list_files("/", force_refresh=True)
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                ok = isinstance(files, list)
                status = "online" if ok else "error"
                reason = "CloudDrive2 根目录可读" if ok else "CD2 返回结构异常"
            finally:
                await cd2.close()
        except Exception as e:
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            safe_err = scrub_secret_values(str(e), [cd2_token])[:80]
            status = f"error: {safe_err}"
            reason = safe_err
        ttl = _CACHE_TTL if status == "online" else _ERROR_RETRY_TTL
        _record_meta_if_fresh(
            "cd2", gen, cache_status=status, ttl=ttl,
            meta={"status": "online" if status == "online" else "error", "raw_status": status, "checked_at": _utc_now_iso(), "latency_ms": latency_ms, "reason": reason},
        )
        return status

    async def _check_mp() -> tuple[str, bool]:
        need_mp_probe = all_mode or mp_only or (
            (douban_only or pt_signin_only or (tmdb_only and not tmdb_key))
            and ("moviepilot" not in _HEALTH_CACHE or _HEALTH_CACHE["moviepilot"][1] <= now)
        )
        if not need_mp_probe:
            if "moviepilot" in _HEALTH_CACHE:
                st = _HEALTH_CACHE["moviepilot"][0]
                return st, st.startswith("online")
            if not mp_url and not mp_token:
                return "not_configured", False
            if not mp_url or not mp_token:
                return "error: incomplete", False
            return "unknown", False
        if not force_refresh and "moviepilot" in _HEALTH_CACHE and _HEALTH_CACHE["moviepilot"][1] > now:
            st = _HEALTH_CACHE["moviepilot"][0]
            return st, st.startswith("online")
        gen = get_service_generation("moviepilot")
        if not mp_url and not mp_token:
            _record_meta_if_fresh(
                "moviepilot", gen, cache_status=None, ttl=_CACHE_TTL,
                meta={"status": "not_configured", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": "未配置 MoviePilot"},
            )
            return "not_configured", False
        if not mp_url or not mp_token:
            _record_meta_if_fresh(
                "moviepilot", gen, cache_status="error: incomplete", ttl=_ERROR_RETRY_TTL,
                meta={"status": "incomplete", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": "缺少 MP 地址或令牌（需成对配置）"},
            )
            return "error: incomplete", False
        t0 = time.perf_counter()
        try:
            from app.clients.moviepilot import MoviePilotClient

            mp = MoviePilotClient()
            try:
                info = await mp.get_system_info()
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                version = info.get("version", "?")
                online = bool(info.get("online"))
                status = f"online (v{version})" if online else "error"
                reason = f"MoviePilot 在线 (v{version})" if online else "MoviePilot 响应异常"
            finally:
                await mp.close()
        except Exception as e:
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            safe_err = scrub_secret_values(str(e), [mp_token])[:80]
            status = f"error: {safe_err}"
            reason = safe_err
            online = False
        ttl = _CACHE_TTL if online else _ERROR_RETRY_TTL
        _record_meta_if_fresh(
            "moviepilot", gen, cache_status=status, ttl=ttl,
            meta={
                "status": "online" if online else "error",
                "raw_status": status,
                "version": version if online else "",
                "checked_at": _utc_now_iso(),
                "latency_ms": latency_ms,
                "reason": reason,
            },
        )
        return status, online

    async def _check_tmdb(mp_online_hint: bool | None = None) -> str:
        need_tmdb = all_mode or tmdb_only or (mp_only and not tmdb_key)
        if not need_tmdb:
            if "tmdb" in _HEALTH_CACHE:
                return _HEALTH_CACHE["tmdb"][0]
            return "unknown" if (tmdb_key or (mp_url and mp_token)) else "not_configured"
        if not force_refresh and "tmdb" in _HEALTH_CACHE and _HEALTH_CACHE["tmdb"][1] > now:
            return _HEALTH_CACHE["tmdb"][0]
        gen = get_service_generation("tmdb")
        if tmdb_key:
            t0 = time.perf_counter()
            try:
                from app.clients.tmdb import TMDBClient

                t_client = TMDBClient()
                try:
                    probe_ok = await t_client.verify_connectivity()
                finally:
                    await t_client.close()
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                status = "online" if probe_ok else "error: TMDB API响应异常"
                reason = "TMDB 直连在线" if probe_ok else "TMDB 直连 API 响应异常"
            except Exception as te:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                safe_err = scrub_secret_values(str(te), [tmdb_key])[:50]
                status = f"error: {safe_err}"
                reason = safe_err
            ttl = _CACHE_TTL if status == "online" else _ERROR_RETRY_TTL
            _record_meta_if_fresh(
                "tmdb", gen, cache_status=status, ttl=ttl,
                meta={"status": "online" if status == "online" else "error", "raw_status": status, "mode": "direct", "checked_at": _utc_now_iso(), "latency_ms": latency_ms, "reason": reason},
            )
            return status
        if mp_online_hint:
            t0 = time.perf_counter()
            try:
                from app.clients.moviepilot import MoviePilotClient

                mp = MoviePilotClient()
                try:
                    seasons = await mp.get_tmdb_seasons(263311)
                finally:
                    await mp.close()
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                ok_proxy = isinstance(seasons, list) and len(seasons) > 0
                status = "online" if ok_proxy else "error"
                reason = "经 MP 代查在线" if ok_proxy else "经 MP 代查不可用"
            except Exception:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                status = "error"
                reason = "经 MP 代查失败"
            ttl = _CACHE_TTL if status == "online" else _ERROR_RETRY_TTL
            _record_meta_if_fresh(
                "tmdb", gen, cache_status=status, ttl=ttl,
                meta={"status": "online_via_mp" if status == "online" else "mp_proxy_unavailable", "raw_status": status, "mode": "mp_proxy", "checked_at": _utc_now_iso(), "latency_ms": latency_ms, "reason": reason},
            )
            return status
        reason = "经 MP 不可用" if (mp_url and mp_token) else "未配置 TMDB Key"
        _record_meta_if_fresh(
            "tmdb", gen, cache_status=None, ttl=_ERROR_RETRY_TTL,
            meta={"status": "mp_proxy_unavailable" if (mp_url and mp_token) else "not_configured", "mode": "mp_proxy" if (mp_url and mp_token) else "unconfigured", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": reason},
        )
        return "not_configured"

    neodb_status: dict = {}

    async def _check_neodb() -> str:
        nonlocal neodb_status
        need_probe = neodb_only or (
            all_mode
            and (
                force_refresh
                or "neodb" not in _HEALTH_CACHE
                or _HEALTH_CACHE["neodb"][1] <= now
                or not _NEODB_DETAIL_CACHE
                or _NEODB_DETAIL_CACHE[1] <= now
            )
        )
        if not need_probe:
            if _NEODB_DETAIL_CACHE:
                neodb_status = _NEODB_DETAIL_CACHE[0]
            if "neodb" in _HEALTH_CACHE:
                return _HEALTH_CACHE["neodb"][0]
            return "disabled" if not neodb_enabled else "unknown"

        gen = get_service_generation("neodb")
        if not neodb_enabled:
            neodb_status = {
                "ok": False,
                "status": "disabled",
                "enabled": False,
                "base_url": neodb_base_url,
                "latency_ms": 0,
                "reason": "NeoDB 补充源已停用",
            }
            _record_meta_if_fresh(
                "neodb", gen, cache_status="disabled", ttl=_NEODB_TTL,
                meta={"status": "disabled", "checked_at": _utc_now_iso(), "latency_ms": 0, "reason": "NeoDB 补充源已停用"},
                detail_slot="neodb", detail_value=neodb_status,
            )
            return "disabled"

        from app.clients.neodb import NeoDBClient

        nd_client = NeoDBClient()
        try:
            neodb_status = await nd_client.check_health(force=force_refresh)
        finally:
            await nd_client.close()
        st_val = str(neodb_status.get("status") or "error")
        ttl = _NEODB_TTL if (neodb_status.get("ok") or st_val in ("disabled", "rate_limited")) else _ERROR_RETRY_TTL
        _record_meta_if_fresh(
            "neodb", gen, cache_status=st_val, ttl=ttl,
            meta={
                "status": st_val,
                "checked_at": _utc_now_iso(),
                "latency_ms": int(neodb_status.get("latency_ms") or 0),
                "reason": str(neodb_status.get("reason") or ""),
            },
            detail_slot="neodb", detail_value=neodb_status,
        )
        return st_val

    if partial_only:
        services["cd2"] = await _check_cd2()
        mp_status, mp_online = await _check_mp()
        services["moviepilot"] = mp_status
        services["tmdb"] = await _check_tmdb(mp_online)
        services["neodb"] = await _check_neodb()
    else:
        if tmdb_key:
            cd2_st, (mp_status, mp_online), tmdb_st, neodb_st = await asyncio.gather(
                _check_cd2(), _check_mp(), _check_tmdb(None), _check_neodb()
            )
        else:
            cd2_st, (mp_status, mp_online), neodb_st = await asyncio.gather(
                _check_cd2(), _check_mp(), _check_neodb()
            )
            tmdb_st = await _check_tmdb(mp_online)
        services["cd2"] = cd2_st
        services["moviepilot"] = mp_status
        services["tmdb"] = tmdb_st
        services["neodb"] = neodb_st

    # 豆瓣 + PT 站点签到核验
    douban_status: dict = {}
    pt_signin_status: dict = {}

    need_douban = (all_mode or douban_only or mp_only) and (
        force_refresh
        or "douban" not in _HEALTH_CACHE
        or _HEALTH_CACHE["douban"][1] <= now
        or not _DOUBAN_DETAIL_CACHE
        or _DOUBAN_DETAIL_CACHE[1] <= now
    )
    cached_pt_was_mp_offline = bool(
        mp_online
        and _PT_SIGNIN_DETAIL_CACHE
        and str((_PT_SIGNIN_DETAIL_CACHE[0] or {}).get("status") or "") == "mp_offline"
    )
    need_pt_signin = (all_mode or pt_signin_only or mp_only) and (
        force_refresh
        or cached_pt_was_mp_offline
        or "pt_signin" not in _HEALTH_CACHE
        or _HEALTH_CACHE["pt_signin"][1] <= now
        or not _PT_SIGNIN_DETAIL_CACHE
        or _PT_SIGNIN_DETAIL_CACHE[1] <= now
    )

    if not need_douban:
        if "douban" in _HEALTH_CACHE:
            services["douban"] = _HEALTH_CACHE["douban"][0]
        else:
            services["douban"] = "unknown"
        douban_status = _DOUBAN_DETAIL_CACHE[0] if _DOUBAN_DETAIL_CACHE else {}

    if not need_pt_signin:
        if "pt_signin" in _HEALTH_CACHE:
            services["pt_signin"] = _HEALTH_CACHE["pt_signin"][0]
        pt_signin_status = _PT_SIGNIN_DETAIL_CACHE[0] if _PT_SIGNIN_DETAIL_CACHE else {}

    if need_douban or need_pt_signin:
        from app.clients import douban_gateway
        from app.services.pt_signin_service import check_pt_signin_health

        db_gen = get_service_generation("douban")
        pt_gen = get_service_generation("pt_signin")
        mp_client = None
        if mp_online and mp_url and mp_token:
            from app.clients.moviepilot import MoviePilotClient

            mp_client = MoviePilotClient()
        try:
            tasks_map: dict[str, Any] = {}
            t_start = time.perf_counter()
            if need_douban:
                tasks_map["douban"] = douban_gateway.check_health(
                    mp_client,
                    mp_online=mp_online,
                    force=force_refresh,
                )
            if need_pt_signin:
                tasks_map["pt_signin"] = check_pt_signin_health(
                    mp_client,
                    mp_online=mp_online,
                    required_days=3,
                )
            keys = list(tasks_map.keys())
            results = await asyncio.gather(*(tasks_map[k] for k in keys))
            res_map = dict(zip(keys, results))
            elapsed_ms = max(1, int(round((time.perf_counter() - t_start) * 1000)))

            if "douban" in res_map:
                douban_status = res_map["douban"]
                services["douban"] = str(douban_status.get("status") or "error")
                _record_meta_if_fresh(
                    "douban", db_gen, cache_status=services["douban"], ttl=_CACHE_TTL,
                    meta={
                        "status": services["douban"],
                        "channel": str(douban_status.get("active_channel") or ""),
                        "checked_at": _utc_now_iso(),
                        "latency_ms": elapsed_ms,
                        "reason": str(douban_status.get("mp_last_error") or douban_status.get("last_fallback_error") or "通道正常"),
                    },
                    detail_slot="douban", detail_value=douban_status,
                )

            if "pt_signin" in res_map:
                pt_signin_status = res_map["pt_signin"]
                pt_st = str(pt_signin_status.get("status") or "error")
                g_cnt = int(pt_signin_status.get("green_count") or 0)
                t_cnt = int(pt_signin_status.get("total_pt_sites") or 0)
                if pt_st == "all_green":
                    pt_svc_val = f"online ({g_cnt}/{t_cnt})"
                elif pt_st == "has_red":
                    pt_svc_val = f"warning ({g_cnt}/{t_cnt})"
                elif pt_st in ("not_installed", "plugin_disabled", "empty", "mp_offline"):
                    pt_svc_val = pt_st
                else:
                    pt_svc_val = "error"
                services["pt_signin"] = pt_svc_val
                pt_ttl = (
                    _PT_SIGNIN_TTL
                    if (pt_signin_status.get("ok") or pt_st in ("not_installed", "plugin_disabled", "empty"))
                    else _ERROR_RETRY_TTL
                )
                _record_meta_if_fresh(
                    "pt_signin", pt_gen, cache_status=pt_svc_val, ttl=pt_ttl,
                    meta={
                        "status": pt_st,
                        "raw_status": pt_svc_val,
                        "checked_at": _utc_now_iso(),
                        "green_count": g_cnt,
                        "total_pt_sites": t_cnt,
                        "red_count": int(pt_signin_status.get("red_count") or 0),
                    },
                    detail_slot="pt_signin", detail_value=pt_signin_status,
                )
        finally:
            if mp_client is not None:
                await mp_client.close()

    return {
        "ok": True,
        "version": _VERSION,
        "scope": norm_scope,
        "services": services,
        "service_meta": get_health_meta_snapshot(),
        "douban_status": douban_status,
        "neodb_status": neodb_status,
        "pt_signin_status": pt_signin_status,
    }


# ── 系统配置管理端点 (/api/system/settings/*，仅供内部管理，不纳入开放 v1) ──


@router.get("/settings/services")
async def get_settings_services(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """返回五项外部服务的脱敏配置、配置来源、版本、CD2 只读根路径与探测摘要。"""
    from app.services.service_config_service import get_services_settings_payload

    return await get_services_settings_payload(db)


@router.post("/settings/services/{service_id}/test")
async def test_settings_service(
    service_id: str,
    payload: dict[str, Any] = Body(default={}),
) -> dict[str, Any]:
    """校验目标与草稿配置，执行隔离限时只读探测并返回分通道结论（不写入磁盘）。"""
    from app.services.service_config_service import ServiceConfigError, test_service_draft

    try:
        return await test_service_draft(service_id, payload or {})
    except ServiceConfigError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.patch("/settings/services/{service_id}")
async def patch_settings_service(
    service_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """按白名单与预期版本热保存或回退服务配置；运行中任务阻断 CD2/MP 地址变化 (409 TASKS_RUNNING)。"""
    from app.services.service_config_service import ServiceConfigError, update_service_config

    try:
        return await update_service_config(
            service_id,
            payload or {},
            db=db,
            client_ip=_client_ip_from(request),
        )
    except ServiceConfigError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.get("/settings/open-keys")
async def get_settings_open_keys(
    request: Request,
    request_id: str | None = Query(default=None, description="按创建请求 ID 查验是否已生效（不回显明文）"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """返回脱敏后的开放 API Key 列表、文件可写性、访问状态与可选创建请求查验。"""
    from app.services.open_api_key_service import list_open_api_keys_admin

    return await list_open_api_keys_admin(request, db=db, request_id=request_id)


@router.post("/settings/open-keys")
async def post_settings_open_keys(
    request: Request,
    payload: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """创建并立即启用一把开放 API Key，仅在首次成功创建时一次性交付明文密钥（禁止缓存）。"""
    from app.services.open_api_key_service import OpenKeyAdminError, create_open_api_key

    try:
        res = await create_open_api_key(request, payload or {}, db=db)
    except OpenKeyAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc
    return JSONResponse(
        content=res,
        status_code=201,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.patch("/settings/open-keys/{key_id}/state")
async def patch_settings_open_key_state(
    key_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default={}),
) -> dict[str, Any]:
    """文件来源开放 API Key 一键启停。"""
    from app.services.open_api_key_service import OpenKeyAdminError, toggle_open_api_key_state

    try:
        return await toggle_open_api_key_state(request, key_id, payload or {})
    except OpenKeyAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.patch("/settings/open-keys/{key_id}/webhook")
async def patch_settings_open_key_webhook(
    key_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default={}),
) -> dict[str, Any]:
    """编辑文件来源开放 API Key 的静态回调地址与签名密钥（仅返回脱敏地址与配置标志）。"""
    from app.services.open_api_key_service import OpenKeyAdminError, update_open_api_key_webhook

    try:
        return await update_open_api_key_webhook(request, key_id, payload or {})
    except OpenKeyAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.patch("/settings/open-keys/{key_id}/issue-policy")
async def patch_settings_open_key_issue_policy(
    key_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default={}),
) -> dict[str, Any]:
    """编辑文件来源开放 API Key 的整剧异常工单策略（兼容模式/正式模式、允许前缀、库范围与受控自动动作开关）。"""
    from app.services.open_api_key_service import OpenKeyAdminError, update_open_api_key_issue_policy

    try:
        return await update_open_api_key_issue_policy(request, key_id, payload or {})
    except OpenKeyAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.delete("/settings/open-keys/{key_id}")
async def delete_settings_open_key(
    key_id: str,
    request: Request,
    expected_version: str | None = Query(default=None),
) -> dict[str, Any]:
    """确认来源与版本后原子移除文件来源开放 API Key（保留历史工单与作业）。"""
    from app.services.open_api_key_service import OpenKeyAdminError, delete_open_api_key

    try:
        return await delete_open_api_key(request, key_id, expected_version=expected_version)
    except OpenKeyAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


@router.get("/settings/api-status")
async def get_settings_api_status(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """返回外部服务最近实测摘要、开放 API 本进程 15 分钟请求统计以及全库工单/作业快照（不主动发起业务请求）。"""
    from app.core.open_api_auth import inspect_open_api_keys_sources
    from app.core.open_api_metrics import open_api_metrics
    from app.models.external_issue import ExternalDirectoryIssue, OpenPtSearchJob

    settings = get_settings()
    key_info = inspect_open_api_keys_sources(settings)
    eff_keys = key_info["effective_principals"]
    now_utc = datetime.now(timezone.utc)
    enabled_keys = [p for p in eff_keys if p.enabled]
    usable_keys = [p for p in enabled_keys if p.expires_at is None or now_utc < p.expires_at]
    expired_enabled = len(enabled_keys) - len(usable_keys)
    config_error = key_info["file_error"] or key_info["env_error"]

    metrics_snap = open_api_metrics.snapshot()

    if config_error:
        open_state = "config_error"
    elif len(enabled_keys) == 0:
        open_state = "disabled"
    elif len(usable_keys) == 0:
        open_state = "all_expired"
    elif metrics_snap["window_total_requests"] == 0:
        open_state = "ready_no_requests"
    else:
        open_state = "active"

    # 外部服务状态（共享健康缓存，与开放 API 状态相互独立）
    health_meta = get_health_meta_snapshot()
    ext_services: list[dict[str, Any]] = []
    for svc_key, label in (
        ("cd2", "CD2"),
        ("moviepilot", "MoviePilot"),
        ("tmdb", "TMDB"),
        ("douban", "豆瓣"),
        ("neodb", "NeoDB"),
    ):
        meta = health_meta.get(svc_key) or {}
        cached_val = _HEALTH_CACHE.get(svc_key, ("", 0.0))[0]
        ext_services.append({
            "id": svc_key,
            "name": label,
            "status": str(meta.get("status") or cached_val or "unknown"),
            "raw_status": str(meta.get("raw_status") or cached_val or "unknown"),
            "checked_at": meta.get("checked_at"),
            "latency_ms": meta.get("latency_ms"),
            "channel": meta.get("channel") or meta.get("mode") or "",
            "reason": str(meta.get("reason") or ""),
        })

    # 全库快照 1：外部异常工单（按当前状态分组，缺失补零）
    snapshot_at = _utc_now_iso()
    issue_states = ("queued", "processing", "pending_internal", "resolved", "rejected", "failed")
    try:
        iss_rows = (
            await db.execute(
                select(ExternalDirectoryIssue.status, func.count(ExternalDirectoryIssue.id)).group_by(
                    ExternalDirectoryIssue.status
                )
            )
        ).all()
        iss_counts = {st: 0 for st in issue_states}
        for st, cnt in iss_rows:
            if st in iss_counts:
                iss_counts[st] = int(cnt or 0)
        issues_snapshot = {
            "available": True,
            "updated_at": snapshot_at,
            "counts": iss_counts,
            "total": sum(iss_counts.values()),
            "terminal_total": iss_counts["resolved"] + iss_counts["rejected"] + iss_counts["failed"],
            "active_total": iss_counts["queued"] + iss_counts["processing"] + iss_counts["pending_internal"],
            "error": "",
        }
    except Exception:
        issues_snapshot = {
            "available": False,
            "updated_at": snapshot_at,
            "counts": {st: 0 for st in issue_states},
            "total": 0,
            "terminal_total": 0,
            "active_total": 0,
            "error": "暂不可用",
        }

    # 全库快照 2：异步 PT 检索作业（按当前状态分组，部分查询失败另行统计不重复计作失败作业）
    job_states = ("queued", "running", "completed", "failed")
    try:
        job_rows = (
            await db.execute(
                select(OpenPtSearchJob.status, func.count(OpenPtSearchJob.id)).group_by(OpenPtSearchJob.status)
            )
        ).all()
        job_counts = {st: 0 for st in job_states}
        for st, cnt in job_rows:
            if st in job_counts:
                job_counts[st] = int(cnt or 0)
        partial_failed_jobs = int(
            (
                await db.scalar(
                    select(func.count(OpenPtSearchJob.id)).where(
                        OpenPtSearchJob.status == "completed",
                        OpenPtSearchJob.failed_queries > 0,
                    )
                )
            )
            or 0
        )
        jobs_snapshot = {
            "available": True,
            "updated_at": snapshot_at,
            "counts": job_counts,
            "partial_failed_jobs": partial_failed_jobs,
            "total": sum(job_counts.values()),
            "error": "",
        }
    except Exception:
        jobs_snapshot = {
            "available": False,
            "updated_at": snapshot_at,
            "counts": {st: 0 for st in job_states},
            "partial_failed_jobs": 0,
            "total": 0,
            "error": "暂不可用",
        }

    return {
        "ok": True,
        "external_services": ext_services,
        "open_api_overview": {
            "mounted": True,
            "mount_path": "/api/open/v1",
            "docs_enabled": bool(getattr(settings, "open_api_docs_enabled", False)),
            "strict_isolation": False,
            "auth_token_configured": bool(getattr(settings, "auth_token", None)),
            "total_keys": len(eff_keys),
            "enabled_keys": len(enabled_keys),
            "usable_keys": len(usable_keys),
            "expired_enabled_keys": expired_enabled,
            "config_error": config_error,
            "state": open_state,
            "process_pid": metrics_snap["process_pid"],
            "stats_started_at": metrics_snap["stats_started_at"],
            "window_minutes": metrics_snap["window_minutes"],
            "window_total_requests": metrics_snap["window_total_requests"],
            "window_2xx_count": metrics_snap["window_2xx_count"],
            "window_4xx_count": metrics_snap["window_4xx_count"],
            "window_5xx_count": metrics_snap["window_5xx_count"],
            "window_success_2xx_ratio": metrics_snap["window_success_2xx_ratio"],
            "last_request_at": metrics_snap["last_request_at"],
            "metrics_incomplete": metrics_snap["metrics_incomplete"],
            "scope_note": "请求窗口仅统计当前进程内存（重启归零，多进程各自独立统计，不宣称全局汇总）；内部就绪不代表外网可达。",
        },
        "endpoints": metrics_snap["endpoints"],
        "external_issues_snapshot": issues_snapshot,
        "pt_search_jobs_snapshot": jobs_snapshot,
    }


# ── 兼容保留既有豆瓣配置/测试、根路径、目录浏览与日志端点 ───────────────


@router.get("/douban/config")
async def get_douban_gateway_config() -> dict:
    """获取豆瓣备选通道（Cloudflare 反代 + Cookie-Editor 导入）的脱敏配置与状态。"""
    from app.clients import douban_gateway

    return {"ok": True, **douban_gateway.get_public_config()}


@router.post("/douban/config")
async def update_douban_gateway_config(payload: dict = Body(default={})) -> dict:
    """保存豆瓣备选通道配置并刷新健康缓存，可选同时执行三通道探测。"""
    from app.clients import douban_gateway
    from app.services.service_config_service import invalidate_service_runtime_caches

    try:
        expected_ver = payload.get("expected_version") if isinstance(payload, dict) else None
        saved = douban_gateway.save_runtime_config(payload or {}, expected_version=expected_ver)
    except RuntimeError as exc:
        msg = str(exc)
        if msg.startswith("VERSION_CONFLICT:"):
            raise HTTPException(status_code=409, detail=msg.split(":", 1)[1].strip())
        raise HTTPException(status_code=500, detail=msg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    invalidate_service_runtime_caches(["douban"])

    if payload and payload.get("run_test"):
        settings = get_settings()
        mp_client = None
        if getattr(settings, "mp_url", "") and getattr(settings, "mp_token", ""):
            from app.clients.moviepilot import MoviePilotClient

            mp_client = MoviePilotClient()
        try:
            test_query = str(payload.get("test_query") or "").strip()
            saved["test"] = await douban_gateway.test_channels(mp_client, test_query=test_query)
        finally:
            if mp_client is not None:
                await mp_client.close()

    return saved


@router.post("/douban/test")
async def test_douban_gateway_channels(payload: dict = Body(default={})) -> dict:
    """立即实测 MoviePilot 主通道、Cloudflare 反代及 Cookie 直连三通道（支持草稿参数与自定义影视剧名称，不落盘）。"""
    from app.clients import douban_gateway

    settings = get_settings()
    mp_client = None
    if getattr(settings, "mp_url", "") and getattr(settings, "mp_token", ""):
        from app.clients.moviepilot import MoviePilotClient

        mp_client = MoviePilotClient()
    try:
        draft = payload if isinstance(payload, dict) and payload else None
        test_query = str((payload or {}).get("test_query") or "").strip() if isinstance(payload, dict) else ""
        return await douban_gateway.test_channels(mp_client, draft=draft, test_query=test_query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if mp_client is not None:
            await mp_client.close()


@router.get("/config/roots")
async def get_roots() -> dict:
    """返回已配置的源路径、归档路径、CD2 接口/网页直达地址（不含任何凭据）与补缺参数。"""
    settings = get_settings()
    return {
        "source_root": settings.source_root,
        "archive_root": settings.archive_root,
        "library_root": settings.library_root,
        "cd2_url": (settings.cd2_url or "").strip().rstrip("/"),
        "cd2_web_url": (getattr(settings, "cd2_web_url", "") or "").strip().rstrip("/"),
        "gap_fill_min_seeders": settings.gap_fill_min_seeders,
        "gap_fill_extra_sites": settings.gap_fill_extra_sites,
        "version": _VERSION,
    }


@router.get("/config/directories")
async def list_directories(path: str = Query(..., description="要浏览的目录路径")) -> dict:
    """前端文件夹浏览器 — 通过 CD2 列出指定路径下的子目录。"""
    settings = get_settings()
    if not settings.cd2_url or not settings.cd2_token:
        return {"path": path, "folders": [], "error": "CloudDrive2 未配置"}

    try:
        from app.clients.clouddrive2 import CloudDrive2Client

        cd2 = CloudDrive2Client()
        items = await cd2.list_subdirectories(path)
        await cd2.close()
        return {
            "path": path,
            "folders": [
                {"name": item["name"], "path": item["path"]}
                for item in items
            ],
        }
    except Exception as e:
        return {"path": path, "folders": [], "error": str(e)[:200]}


@router.get("/logs")
async def get_recent_logs(lines: int = Query(default=100, ge=10, le=1000)) -> dict:
    """读取最近的运行日志（支持前端即时查看或运维排查）。"""
    from pathlib import Path

    settings = get_settings()
    log_file = Path(settings.data_dir) / "logs" / "mediaflow.log"
    if not log_file.exists():
        return {"total_lines": 0, "lines": []}

    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            recent = all_lines[-lines:]
        return {
            "total_lines": len(all_lines),
            "returned_lines": len(recent),
            "lines": [l.rstrip("\r\n") for l in recent],
        }
    except Exception as e:
        return {"total_lines": 0, "returned_lines": 0, "lines": [], "error": str(e)}
