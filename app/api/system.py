"""系统信息、配置查询、目录浏览端点。"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.config import get_settings

router = APIRouter()
_VERSION = "0.1.0"


@router.get("/health")
async def health_check() -> dict:
    """健康检查，含各外部服务连通性状态。"""
    settings = get_settings()
    services: dict[str, str] = {}

    # CD2 连通性
    if settings.cd2_url and settings.cd2_token:
        try:
            from app.clients.clouddrive2 import CloudDrive2Client
            cd2 = CloudDrive2Client()
            info = await cd2.get_file_info("/")
            services["cd2"] = "online" if info else "error"
            await cd2.close()
        except Exception as e:
            services["cd2"] = f"error: {str(e)[:80]}"
    else:
        services["cd2"] = "not_configured"

    # MoviePilot 连通性
    if settings.mp_url and settings.mp_token:
        try:
            from app.clients.moviepilot import MoviePilotClient
            mp = MoviePilotClient()
            info = await mp.get_system_info()
            services["moviepilot"] = f"online (v{info.get('version', '?')})" if info.get("online") else "error"
            await mp.close()
        except Exception as e:
            services["moviepilot"] = f"error: {str(e)[:80]}"
    else:
        services["moviepilot"] = "not_configured"

    # TMDB
    services["tmdb"] = "configured" if settings.tmdb_api_key else "not_configured"

    return {"ok": True, "version": _VERSION, "services": services}


@router.get("/config/roots")
async def get_roots() -> dict:
    """返回已配置的源路径与归档路径。"""
    settings = get_settings()
    return {
        "source_root": settings.source_root,
        "archive_root": settings.archive_root,
        "library_root": settings.library_root,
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
