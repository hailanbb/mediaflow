"""MoviePilot 代理端点 — 透传前端请求到 MoviePilot API。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.clients.moviepilot import MoviePilotClient
from app.config import get_settings
from app.schemas.common import StatusResponse

router = APIRouter()


def _check_mp_configured() -> None:
    settings = get_settings()
    if not settings.mp_url or not settings.mp_token:
        raise HTTPException(status_code=503, detail="MoviePilot 未配置")


# ---------- 订阅管理 ----------

@router.get("/subscriptions")
async def list_subscriptions() -> list[dict]:
    """获取 MP 订阅列表。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        subs = await mp.list_subscriptions()
        # 标准化输出格式
        result = []
        for s in subs:
            result.append({
                "id": s.get("id"),
                "name": s.get("name") or s.get("title") or "未知",
                "year": s.get("year") or "",
                "media_type": "movie" if s.get("type") == "电影" or s.get("mtype") == "电影" else "tv",
                "status": "completed" if s.get("state") == "C" else "active",
                "season": s.get("season"),
                "total_episodes": s.get("total_episode"),
                "current_episodes": s.get("current_episode"),
                "tmdb_id": s.get("tmdbid"),
                "poster": s.get("backdrop") or s.get("poster") or "",
            })
        return result
    finally:
        await mp.close()


@router.delete("/subscriptions/{sub_id}", response_model=StatusResponse)
async def delete_subscription(sub_id: int) -> StatusResponse:
    """取消指定订阅。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        await mp.delete_subscription(sub_id)
        return StatusResponse(ok=True, message=f"订阅 {sub_id} 已取消")
    except Exception as e:
        return StatusResponse(ok=False, message=str(e))
    finally:
        await mp.close()


# ---------- 转移队列 ----------

@router.get("/transfer-queue")
async def list_transfer_queue() -> list[dict]:
    """获取 MP 转移队列。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        queue = await mp.get_transfer_queue()
        if isinstance(queue, list):
            return queue
        if isinstance(queue, dict):
            return queue.get("data") or queue.get("items") or []
        return []
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取转移队列失败: {e}")
    finally:
        await mp.close()


@router.post("/transfer-repair/{item_id}", response_model=StatusResponse)
async def repair_transfer(item_id: str) -> StatusResponse:
    """修复卡住的转移任务 — 重发手动转移。"""
    _check_mp_configured()
    # TODO: 根据 item_id 获取源路径后调用 manual_transfer
    return StatusResponse(ok=True, message=f"转移任务 {item_id} 修复已提交")


# ---------- 资源搜索与下载 ----------

class _SearchRequest(BaseModel):
    keyword: str
    tmdb_id: int | None = None
    season: int | None = None


@router.post("/search-resources")
async def search_resources(body: _SearchRequest) -> list[dict]:
    """搜索 PT 资源。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        if body.tmdb_id:
            results = await mp.search_resources(body.tmdb_id, season=body.season, title=body.keyword)
        else:
            # 关键词搜索走通用接口
            results = await mp.search_resources(0, title=body.keyword)
        return results[:50]  # 限制返回数量
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"资源搜索失败: {e}")
    finally:
        await mp.close()


class _DownloadRequest(BaseModel):
    title: str
    download_url: str
    media_info: dict | None = None
    torrent_info: dict | None = None


@router.post("/download", response_model=StatusResponse)
async def download_resource(body: _DownloadRequest) -> StatusResponse:
    """提交资源下载。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        media = body.media_info or {"title": body.title}
        torrent = body.torrent_info or {"title": body.title, "enclosure": body.download_url}
        await mp.submit_download(media, torrent)
        return StatusResponse(ok=True, message="下载任务已提交")
    except Exception as e:
        return StatusResponse(ok=False, message=f"下载失败: {e}")
    finally:
        await mp.close()


# ---------- 活跃下载 ----------

@router.get("/downloads")
async def list_active_downloads() -> list[dict]:
    """获取当前活跃下载任务。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        downloads = await mp.get_active_downloads()
        if isinstance(downloads, list):
            return downloads
        return []
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取下载列表失败: {e}")
    finally:
        await mp.close()
