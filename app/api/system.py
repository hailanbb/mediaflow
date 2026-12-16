"""系统信息、配置查询、目录浏览端点。"""

from __future__ import annotations

import asyncio
import time
from fastapi import APIRouter, Body, HTTPException, Query

from app.config import get_settings, VERSION

router = APIRouter()
_VERSION = VERSION

# 连通性探测缓存 (状态, 过期时间戳)
_HEALTH_CACHE: dict[str, tuple[str, float]] = {}
_DOUBAN_DETAIL_CACHE: tuple[dict, float] | None = None
_NEODB_DETAIL_CACHE: tuple[dict, float] | None = None
_PT_SIGNIN_DETAIL_CACHE: tuple[dict, float] | None = None
_CACHE_TTL = 30.0  # 30 秒缓存
_NEODB_TTL = 60.0  # NeoDB 公开索引探测 60 秒缓存（force_refresh 可即时跳过）
_PT_SIGNIN_TTL = 60.0  # PT 站点签到矩阵 60 秒缓存（force_refresh 可即时跳过）
_ERROR_RETRY_TTL = 5.0  # 瞬态离线/失败短缓存，便于服务恢复后快速自愈


@router.get("/ready")
async def readiness():
    """容器就绪探测，不访问任何外部服务。"""
    from app.database import async_session
    from sqlalchemy import text
    try:
        async with async_session() as db:
            await db.execute(text("SELECT submitted_at FROM gap_fill_episodes LIMIT 0"))
            await db.execute(text("SELECT history_id FROM dismissed_repair_history LIMIT 0"))
    except Exception:
        raise HTTPException(503, "本地数据库尚未就绪")
    return {"ok": True, "version": VERSION}


@router.get("/version")
async def app_version():
    """不依赖外部健康探测的运行版本；首页与本接口共用唯一版本源（附带脱敏 CD2 Web 根地址供目录直达）。"""
    from fastapi.responses import JSONResponse
    settings = get_settings()
    return JSONResponse(
        {"version": VERSION, "cd2_url": (settings.cd2_url or "").strip().rstrip("/")},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/health")
async def health_check(
    force_refresh: bool = Query(default=False, description="强制跳过 30s 缓存重新探测"),
    scope: str = Query(default="all", description="探测范围：all | douban | neodb | pt_signin"),
) -> dict:
    """健康检查，含各外部服务连通性状态与 PT 站点自动签到 3 日健康核验（支持 scope 专项极速重探）。"""
    global _DOUBAN_DETAIL_CACHE, _NEODB_DETAIL_CACHE, _PT_SIGNIN_DETAIL_CACHE
    settings = get_settings()
    services: dict[str, str] = {}
    now = time.time()
    norm_scope = str(scope or "all").strip().lower()
    douban_only = norm_scope == "douban"
    neodb_only = norm_scope == "neodb"
    pt_signin_only = norm_scope == "pt_signin"
    partial_only = douban_only or neodb_only or pt_signin_only
    if force_refresh:
        if douban_only:
            _HEALTH_CACHE.pop("douban", None)
            _DOUBAN_DETAIL_CACHE = None
        elif neodb_only:
            _HEALTH_CACHE.pop("neodb", None)
            _NEODB_DETAIL_CACHE = None
        elif pt_signin_only:
            _HEALTH_CACHE.pop("pt_signin", None)
            _PT_SIGNIN_DETAIL_CACHE = None
        else:
            _HEALTH_CACHE.clear()
            _DOUBAN_DETAIL_CACHE = None
            _NEODB_DETAIL_CACHE = None
            _PT_SIGNIN_DETAIL_CACHE = None

    async def _check_cd2() -> str:
        if partial_only and "cd2" in _HEALTH_CACHE:
            return _HEALTH_CACHE["cd2"][0]
        if not partial_only and "cd2" in _HEALTH_CACHE and _HEALTH_CACHE["cd2"][1] > now:
            return _HEALTH_CACHE["cd2"][0]
        if partial_only:
            return "online" if (settings.cd2_url and settings.cd2_token) else "not_configured"
        if settings.cd2_url and settings.cd2_token:
            try:
                from app.clients.clouddrive2 import CloudDrive2Client
                cd2 = CloudDrive2Client()
                try:
                    files = await cd2.list_files("/", force_refresh=True)
                    status = "online" if isinstance(files, list) else "error"
                finally:
                    await cd2.close()
            except Exception as e:
                status = f"error: {str(e)[:80]}"
            _HEALTH_CACHE["cd2"] = (status, now + _CACHE_TTL)
            return status
        return "not_configured"

    async def _check_mp() -> tuple[str, bool]:
        if "moviepilot" in _HEALTH_CACHE and (douban_only or neodb_only or _HEALTH_CACHE["moviepilot"][1] > now):
            st = _HEALTH_CACHE["moviepilot"][0]
            return st, st.startswith("online")
        if neodb_only:
            configured = bool(settings.mp_url and settings.mp_token)
            return ("online" if configured else "not_configured"), configured
        if settings.mp_url and settings.mp_token:
            try:
                from app.clients.moviepilot import MoviePilotClient
                mp = MoviePilotClient()
                try:
                    info = await mp.get_system_info()
                    version = info.get("version", "?")
                    online = bool(info.get("online"))
                    status = f"online (v{version})" if online else "error"
                finally:
                    await mp.close()
            except Exception as e:
                status = f"error: {str(e)[:80]}"
                online = False
            _HEALTH_CACHE["moviepilot"] = (status, now + (_CACHE_TTL if online else _ERROR_RETRY_TTL))
            return status, online
        return "not_configured", False

    async def _check_tmdb(mp_online_hint: bool | None = None) -> str:
        if partial_only and "tmdb" in _HEALTH_CACHE:
            return _HEALTH_CACHE["tmdb"][0]
        if not partial_only and "tmdb" in _HEALTH_CACHE and _HEALTH_CACHE["tmdb"][1] > now:
            return _HEALTH_CACHE["tmdb"][0]
        if partial_only:
            return "online" if settings.tmdb_api_key else "not_configured"
        if settings.tmdb_api_key:
            try:
                from app.clients.tmdb import TMDBClient
                t_client = TMDBClient()
                try:
                    probe_ok = await t_client.verify_connectivity()
                finally:
                    await t_client.close()
                status = "online" if probe_ok else "error: TMDB API响应异常"
            except Exception as te:
                status = f"error: {str(te)[:50]}"
            _HEALTH_CACHE["tmdb"] = (status, now + _CACHE_TTL)
            return status
        if mp_online_hint:
            try:
                from app.clients.moviepilot import MoviePilotClient
                mp = MoviePilotClient()
                try:
                    seasons = await mp.get_tmdb_seasons(263311)
                finally:
                    await mp.close()
                status = "online" if isinstance(seasons, list) and len(seasons) > 0 else "error"
            except Exception:
                status = "error"
            _HEALTH_CACHE["tmdb"] = (status, now + _CACHE_TTL)
            return status
        return "not_configured"

    neodb_status: dict = {}

    async def _check_neodb() -> str:
        global _NEODB_DETAIL_CACHE
        nonlocal neodb_status
        need_probe = neodb_only or (
            not partial_only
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
            return "online" if settings.neodb_enabled else "disabled"

        from app.clients.neodb import NeoDBClient
        nd_client = NeoDBClient()
        try:
            neodb_status = await nd_client.check_health(force=force_refresh)
        finally:
            await nd_client.close()
        st_val = str(neodb_status.get("status") or "error")
        ttl = _NEODB_TTL if (neodb_status.get("ok") or st_val in ("disabled", "rate_limited")) else _ERROR_RETRY_TTL
        _HEALTH_CACHE["neodb"] = (st_val, now + ttl)
        _NEODB_DETAIL_CACHE = (neodb_status, now + ttl)
        return st_val

    if partial_only:
        services["cd2"] = await _check_cd2()
        mp_status, mp_online = await _check_mp()
        services["moviepilot"] = mp_status
        services["tmdb"] = await _check_tmdb(mp_online)
        services["neodb"] = await _check_neodb()
    else:
        # 并发探测 CD2、MoviePilot、独立 TMDB 与 NeoDB，消除全串行等待
        if settings.tmdb_api_key:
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

    # 4 & 5. 豆瓣通道连通性 + PT 站点自动签到连续 3 日健康核验（共用同一 MoviePilotClient 并发探测）
    douban_status: dict = {}
    pt_signin_status: dict = {}

    need_douban = not (pt_signin_only or neodb_only) and (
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
    need_pt_signin = not (douban_only or neodb_only) and (
        force_refresh
        or cached_pt_was_mp_offline
        or "pt_signin" not in _HEALTH_CACHE
        or _HEALTH_CACHE["pt_signin"][1] <= now
        or not _PT_SIGNIN_DETAIL_CACHE
        or _PT_SIGNIN_DETAIL_CACHE[1] <= now
    )

    if not need_douban and _DOUBAN_DETAIL_CACHE:
        services["douban"] = _HEALTH_CACHE.get("douban", ("online", 0.0))[0]
        douban_status = _DOUBAN_DETAIL_CACHE[0]
    elif pt_signin_only or neodb_only:
        services["douban"] = _HEALTH_CACHE.get("douban", ("online", 0.0))[0]
        douban_status = _DOUBAN_DETAIL_CACHE[0] if _DOUBAN_DETAIL_CACHE else {}

    if not need_pt_signin and _PT_SIGNIN_DETAIL_CACHE:
        services["pt_signin"] = _HEALTH_CACHE.get("pt_signin", ("unknown", 0.0))[0]
        pt_signin_status = _PT_SIGNIN_DETAIL_CACHE[0]
    elif douban_only or neodb_only:
        if "pt_signin" in _HEALTH_CACHE:
            services["pt_signin"] = _HEALTH_CACHE["pt_signin"][0]
        pt_signin_status = _PT_SIGNIN_DETAIL_CACHE[0] if _PT_SIGNIN_DETAIL_CACHE else {}

    if need_douban or need_pt_signin:
        from app.clients import douban_gateway
        from app.services.pt_signin_service import check_pt_signin_health

        mp_client = None
        if mp_online and settings.mp_url and settings.mp_token:
            from app.clients.moviepilot import MoviePilotClient
            mp_client = MoviePilotClient()
        try:
            tasks: dict[str, Any] = {}
            if need_douban:
                tasks["douban"] = douban_gateway.check_health(
                    mp_client,
                    mp_online=mp_online,
                    force=force_refresh,
                )
            if need_pt_signin:
                tasks["pt_signin"] = check_pt_signin_health(
                    mp_client,
                    mp_online=mp_online,
                    required_days=3,
                )
            keys = list(tasks.keys())
            results = await asyncio.gather(*(tasks[k] for k in keys))
            res_map = dict(zip(keys, results))

            if "douban" in res_map:
                douban_status = res_map["douban"]
                services["douban"] = str(douban_status.get("status") or "error")
                _HEALTH_CACHE["douban"] = (services["douban"], now + _CACHE_TTL)
                _DOUBAN_DETAIL_CACHE = (douban_status, now + _CACHE_TTL)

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
                _HEALTH_CACHE["pt_signin"] = (pt_svc_val, now + pt_ttl)
                _PT_SIGNIN_DETAIL_CACHE = (pt_signin_status, now + pt_ttl)
        finally:
            if mp_client is not None:
                await mp_client.close()

    return {
        "ok": True,
        "version": _VERSION,
        "services": services,
        "douban_status": douban_status,
        "neodb_status": neodb_status,
        "pt_signin_status": pt_signin_status,
    }


@router.get("/douban/config")
async def get_douban_gateway_config() -> dict:
    """获取豆瓣备选通道（Cloudflare 反代 + Cookie-Editor 导入）的脱敏配置与状态。"""
    from app.clients import douban_gateway
    return {"ok": True, **douban_gateway.get_public_config()}


@router.post("/douban/config")
async def update_douban_gateway_config(payload: dict = Body(default={})) -> dict:
    """保存豆瓣备选通道配置并刷新健康缓存，可选同时执行三通道探测。"""
    global _DOUBAN_DETAIL_CACHE
    from app.clients import douban_gateway

    try:
        saved = douban_gateway.save_runtime_config(payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _HEALTH_CACHE.pop("douban", None)
    _DOUBAN_DETAIL_CACHE = None

    if payload and payload.get("run_test"):
        settings = get_settings()
        mp_client = None
        if settings.mp_url and settings.mp_token:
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
    if settings.mp_url and settings.mp_token:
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
    """返回已配置的源路径、归档路径、CD2 Web 地址（不含任何凭据）与补缺参数。"""
    settings = get_settings()
    return {
        "source_root": settings.source_root,
        "archive_root": settings.archive_root,
        "library_root": settings.library_root,
        "cd2_url": (settings.cd2_url or "").strip().rstrip("/"),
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
