"""MoviePilot v2 异步 API 客户端。

基于 tv-workflow-Python 已验证的 REST 调用模式，
改用 httpx.AsyncClient 实现全异步。
自动适配 X-API-KEY 与 JWT Bearer 认证。
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings


class MoviePilotClient:
    """MoviePilot v2.x 异步客户端。"""

    def __init__(self) -> None:
        settings = get_settings()
        self.origin = settings.mp_url.rstrip("/")
        self.token = settings.mp_token
        self._client = httpx.AsyncClient(timeout=30.0, verify=False)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        # JWT（以 ey 开头）使用 Bearer，其他使用 X-API-KEY
        if self.token.startswith("ey") or len(self.token) > 100:
            headers["Authorization"] = f"Bearer {self.token}"
        else:
            headers["X-API-KEY"] = self.token
        return headers

    async def _get(self, path: str, **params: Any) -> Any:
        clean = {k: v for k, v in params.items() if v is not None}
        resp = await self._client.get(
            f"{self.origin}{path}", params=clean, headers=self._headers()
        )
        resp.raise_for_status()
        return resp.json()

    async def _post(self, path: str, json: dict | None = None) -> Any:
        resp = await self._client.post(
            f"{self.origin}{path}", json=json, headers=self._headers()
        )
        resp.raise_for_status()
        return resp.json()

    async def _delete(self, path: str, **params: Any) -> Any:
        clean = {k: v for k, v in params.items() if v is not None}
        resp = await self._client.delete(
            f"{self.origin}{path}", params=clean, headers=self._headers()
        )
        resp.raise_for_status()
        return resp.json()

    # ── 媒体搜索 ─────────────────────────────────────────
    async def search_media(self, title: str, source: str = "douban") -> list[dict]:
        return await self._get("/api/v1/media/search", source=source, title=title)

    async def get_douban_detail(self, douban_id: str) -> dict:
        return await self._get(f"/api/v1/douban/{douban_id}")

    # ── TMDB 剧集信息 ────────────────────────────────────
    async def get_tmdb_seasons(self, tmdb_id: int) -> list[dict]:
        return await self._get(f"/api/v1/tmdb/seasons/{tmdb_id}")

    async def get_tmdb_episodes(self, tmdb_id: int, season: int) -> list[dict]:
        return await self._get(f"/api/v1/tmdb/{tmdb_id}/{season}")

    async def get_media_info(self, tmdb_id: int) -> dict:
        return await self._get(f"/api/v1/media/tmdb:{tmdb_id}", type_name="电视剧")

    # ── 资源搜索 ──────────────────────────────────────────
    async def search_resources(self, tmdb_id: int, season: int | None = None, title: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"mtype": "电视剧"}
        if season is not None:
            params["season"] = season
        if title:
            params["title"] = title
        res = await self._get(f"/api/v1/search/media/tmdb:{tmdb_id}", **params)
        data = res.get("data") if isinstance(res, dict) and "data" in res else res
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("items") or data.get("results") or []
        return []

    # ── 订阅管理 ──────────────────────────────────────────
    async def list_subscriptions(self) -> list[dict]:
        res = await self._get("/api/v1/subscribe/")
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("data") or []
        return []

    async def delete_subscription(self, sub_id: int) -> dict:
        return await self._delete(f"/api/v1/subscribe/{sub_id}")

    # ── 转移队列 ──────────────────────────────────────────
    async def get_transfer_queue(self) -> list[dict]:
        return await self._get("/api/v1/transfer/queue")

    async def manual_transfer(self, source_path: str, target_path: str | None = None, preview: bool = False) -> dict:
        payload: dict[str, Any] = {"in_path": source_path, "preview": preview}
        if target_path:
            payload["target"] = target_path
        return await self._post("/api/v1/transfer/manual", json=payload)

    # ── 下载 ──────────────────────────────────────────────
    async def submit_download(self, media_info: dict, torrent_info: dict) -> dict:
        body = {"media_in": media_info, "torrent_in": torrent_info, "downloader": None, "save_path": None}
        return await self._post("/api/v1/download/", json=body)

    async def get_active_downloads(self) -> list[dict]:
        return await self._get("/api/v1/download/")

    # ── 站点 ──────────────────────────────────────────────
    async def get_sites(self) -> list[dict]:
        res = await self._get("/api/v1/site/")
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("data") or []
        return []

    # ── 系统 ──────────────────────────────────────────────
    async def get_system_info(self) -> dict:
        try:
            res = await self._get("/api/v1/system/env")
            env = res.get("data") if isinstance(res, dict) and "data" in res else res
            version = env.get("VERSION") or env.get("APP_VERSION") or "v2.x" if isinstance(env, dict) else "v2.x"
            return {"version": version, "online": True}
        except Exception:
            return {"version": "unknown", "online": False}

    async def close(self) -> None:
        await self._client.aclose()
