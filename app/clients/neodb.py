"""NeoDB 公开只读元数据客户端 — 按需跨源 ID 桥接与季集快照兜底。

遵循设计约束：
1. `/api/catalog/fetch` 强制 `follow_redirects=False` 与短超时（<= 5s），仅消费已收录的
   `302 Found`（指向本站 `/api/tv/...`）或 `200`，遇到 `202 Accepted` / `404` / `429` / 超时
   立即跳过，绝不等待上游异步现抓阻塞初检流水线。
2. `/api/catalog/search` 仅接受剧名/原名关键词，禁止传入 URL 字符串。
3. 内置进程内 TTL 缓存（同轮多季共享）与 HTTP 429 冷却退避（默认 120s）。
"""

from __future__ import annotations

import re
import time
from typing import Any
import urllib.parse

import httpx

from app.config import get_settings

_TMDB_SEASON_URL_RE = re.compile(
    r"https?://(?:www\.)?themoviedb\.org/tv/(\d+)/season/(\d+)(?:[/?#]|$)",
    re.IGNORECASE,
)
_TMDB_SHOW_URL_RE = re.compile(
    r"https?://(?:www\.)?themoviedb\.org/tv/(\d+)(?:[/?#]|$)",
    re.IGNORECASE,
)
_DOUBAN_SUBJECT_URL_RE = re.compile(
    r"https?://(?:movie|m)\.douban\.com/(?:movie/)?subject/(\d+)(?:[/?#]|$)",
    re.IGNORECASE,
)
_URL_QUERY_RE = re.compile(
    r"(?:^https?://|themoviedb\.org/|douban\.com/|imdb\.com/|neodb\.social/)",
    re.IGNORECASE,
)

_DEFAULT_CACHE_TTL_SEC = 600.0
_DEFAULT_RATE_LIMIT_COOLDOWN_SEC = 120.0
_USER_AGENT = "Mozilla/5.0 MediaFlow-NeoDB/1.0"

# 进程级短缓存与限流退避（按 base_url 隔离）
_TTL_CACHE: dict[tuple[str, str, str], tuple[float, Any]] = {}
_RATE_LIMIT_UNTIL: dict[str, float] = {}


def reset_state_for_tests() -> None:
    """清空进程内缓存与限流状态，供单元测试隔离使用。"""
    _TTL_CACHE.clear()
    _RATE_LIMIT_UNTIL.clear()


def extract_external_ids(item: dict[str, Any] | None) -> dict[str, Any]:
    """从 NeoDB 条目的 external_resources 提取 TMDB 剧/季 ID 与豆瓣 ID。"""
    result: dict[str, Any] = {"tmdb_id": "", "tmdb_season": None, "douban_id": ""}
    if not isinstance(item, dict):
        return result
    resources = item.get("external_resources") or []
    if not isinstance(resources, list):
        return result
    for entry in resources:
        raw_url = str(entry.get("url") if isinstance(entry, dict) else entry or "").strip()
        if not raw_url:
            continue
        m_sn = _TMDB_SEASON_URL_RE.search(raw_url)
        if m_sn:
            result["tmdb_id"] = m_sn.group(1)
            result["tmdb_season"] = int(m_sn.group(2))
            continue
        m_tv = _TMDB_SHOW_URL_RE.search(raw_url)
        if m_tv and not result["tmdb_id"]:
            result["tmdb_id"] = m_tv.group(1)
            continue
        m_db = _DOUBAN_SUBJECT_URL_RE.search(raw_url)
        if m_db and not result["douban_id"]:
            result["douban_id"] = m_db.group(1)
    return result


def build_neodb_web_url(item: dict[str, Any] | None, base_url: str = "https://neodb.social") -> str:
    """构造规范的 NeoDB 网页直达链接。"""
    if not isinstance(item, dict):
        return ""
    base = str(base_url or "https://neodb.social").rstrip("/")
    rel = str(item.get("url") or "").strip()
    if rel.startswith("https://") or rel.startswith("http://"):
        return rel
    if rel.startswith("/"):
        return f"{base}{rel}"
    raw_id = str(item.get("id") or "").strip()
    if raw_id.startswith("https://") or raw_id.startswith("http://"):
        return raw_id
    uuid = str(item.get("uuid") or "").strip()
    if uuid:
        item_type = str(item.get("type") or "").strip()
        if item_type == "TVSeason":
            return f"{base}/tv/season/{uuid}"
        if item_type == "TVShow":
            return f"{base}/tv/{uuid}"
    return ""


class NeoDBClient:
    """NeoDB 公开只读 API 异步客户端。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        enabled: bool | None = None,
        client: httpx.AsyncClient | None = None,
        cache_ttl_seconds: float = _DEFAULT_CACHE_TTL_SEC,
        rate_limit_cooldown_seconds: float = _DEFAULT_RATE_LIMIT_COOLDOWN_SEC,
    ) -> None:
        settings = get_settings()
        self.enabled = settings.neodb_enabled if enabled is None else bool(enabled)
        self.base_url = str(base_url if base_url is not None else settings.neodb_base_url).strip().rstrip("/") or "https://neodb.social"
        raw_timeout = settings.neodb_timeout_seconds if timeout is None else timeout
        self.timeout = max(1.0, float(raw_timeout or 6.0))
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.rate_limit_cooldown_seconds = max(1.0, float(rate_limit_cooldown_seconds))
        self._owned_client = client is None
        self._client: httpx.AsyncClient | None = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=min(self.timeout, 5.0)),
                headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                follow_redirects=False,
            )
        return self._client

    def is_rate_limited(self) -> bool:
        until = _RATE_LIMIT_UNTIL.get(self.base_url, 0.0)
        return time.monotonic() < until

    def _record_rate_limit(self) -> None:
        _RATE_LIMIT_UNTIL[self.base_url] = time.monotonic() + self.rate_limit_cooldown_seconds

    def _cache_get(self, kind: str, key: str) -> tuple[bool, Any]:
        if self.cache_ttl_seconds <= 0:
            return False, None
        hit = _TTL_CACHE.get((self.base_url, kind, key))
        if not hit:
            return False, None
        expires_at, value = hit
        if time.monotonic() >= expires_at:
            _TTL_CACHE.pop((self.base_url, kind, key), None)
            return False, None
        return True, value

    def _cache_set(self, kind: str, key: str, value: Any) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        _TTL_CACHE[(self.base_url, kind, key)] = (time.monotonic() + self.cache_ttl_seconds, value)

    def _resolve_same_origin_api_path(self, raw_location: str) -> str | None:
        """校验 302 重定向目标是否指向本站 `/api/tv/...` 详情路径。"""
        loc = str(raw_location or "").strip()
        if not loc:
            return None
        parsed_base = urllib.parse.urlparse(self.base_url)
        parsed_loc = urllib.parse.urlparse(loc)
        if parsed_loc.scheme or parsed_loc.netloc:
            if parsed_loc.scheme != parsed_base.scheme or parsed_loc.netloc != parsed_base.netloc:
                return None
            path = parsed_loc.path
        else:
            path = parsed_loc.path
        if not path.startswith("/api/tv/"):
            return None
        return path

    @staticmethod
    def extract_external_ids(item: dict[str, Any] | None) -> dict[str, Any]:
        return extract_external_ids(item)

    async def get_tv_season(self, uuid: str) -> tuple[dict[str, Any] | None, str, str]:
        """按 NeoDB 季 UUID 获取单季详情。"""
        clean_uuid = str(uuid or "").strip().strip("/")
        if not clean_uuid:
            return None, "not_found", "缺少 NeoDB 季 UUID"
        if not self.enabled:
            return None, "disabled", "NeoDB 补充源已禁用"
        cached, val = self._cache_get("season", clean_uuid)
        if cached:
            return val
        if self.is_rate_limited():
            return None, "failed", "NeoDB 触发限流冷却中，已跳过"

        try:
            resp = await self._get_client().get(
                f"{self.base_url}/api/tv/season/{clean_uuid}",
                follow_redirects=False,
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    res = (data, "returned", "读取 NeoDB 季详情成功")
                    self._cache_set("season", clean_uuid, res)
                    return res
                return None, "failed", "NeoDB 季详情响应格式无效"
            if resp.status_code == 404:
                res = (None, "not_found", "NeoDB 季条目不存在 (HTTP 404)")
                self._cache_set("season", clean_uuid, res)
                return res
            if resp.status_code == 429:
                self._record_rate_limit()
                return None, "failed", "NeoDB 触发限流 (HTTP 429)，已自动冷却退避"
            return None, "failed", f"NeoDB 季详情 HTTP {resp.status_code}"
        except httpx.TimeoutException:
            return None, "failed", "NeoDB 季详情请求超时"
        except Exception as exc:
            return None, "failed", f"NeoDB 季详情请求异常: {type(exc).__name__}"

    async def fetch_by_external_url(self, external_url: str) -> tuple[dict[str, Any] | None, str, str]:
        """按外部 URL（如 TMDB 季链接）秒级反查 NeoDB 已收录条目；遇 202 异步抓取立即跳过。"""
        url = str(external_url or "").strip()
        if not url:
            return None, "not_found", "缺少外部链接"
        if not self.enabled:
            return None, "disabled", "NeoDB 补充源已禁用"
        cached, val = self._cache_get("fetch", url)
        if cached:
            return val
        if self.is_rate_limited():
            return None, "failed", "NeoDB 触发限流冷却中，已跳过"

        fetch_timeout = min(self.timeout, 5.0)
        try:
            resp = await self._get_client().get(
                f"{self.base_url}/api/catalog/fetch",
                params={"url": url},
                follow_redirects=False,
                timeout=fetch_timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and (data.get("uuid") or data.get("display_title") or data.get("title")):
                    res = (data, "returned", "命中 NeoDB 外链索引")
                    self._cache_set("fetch", url, res)
                    return res
                return None, "not_found", "NeoDB 外链索引未返回条目"
            if resp.status_code == 302:
                loc = resp.headers.get("location") or ""
                if not loc:
                    try:
                        body = resp.json()
                        if isinstance(body, dict):
                            loc = str(body.get("url") or "")
                    except ValueError:
                        loc = ""
                api_path = self._resolve_same_origin_api_path(loc)
                if not api_path:
                    res = (None, "not_found", "NeoDB 外链重定向目标非剧集条目")
                    self._cache_set("fetch", url, res)
                    return res
                detail_resp = await self._get_client().get(
                    f"{self.base_url}{api_path}",
                    follow_redirects=False,
                    timeout=self.timeout,
                )
                if detail_resp.status_code == 200:
                    data = detail_resp.json()
                    if isinstance(data, dict):
                        res = (data, "returned", "命中 NeoDB 外链索引")
                        self._cache_set("fetch", url, res)
                        return res
                    return None, "failed", "NeoDB 详情响应格式无效"
                if detail_resp.status_code == 429:
                    self._record_rate_limit()
                    return None, "failed", "NeoDB 触发限流 (HTTP 429)，已自动冷却退避"
                return None, "failed", f"NeoDB 外链详情 HTTP {detail_resp.status_code}"
            if resp.status_code == 202:
                # 严格遵守设计红线：遇到 202 异步现抓立即放弃，不轮询不等待
                res = (None, "skipped_async", "NeoDB 尚未收录该外链（HTTP 202 异步抓取已跳过）")
                self._cache_set("fetch", url, res)
                return res
            if resp.status_code in (404, 422):
                res = (None, "not_found", f"NeoDB 未收录该外链 (HTTP {resp.status_code})")
                self._cache_set("fetch", url, res)
                return res
            if resp.status_code == 429:
                self._record_rate_limit()
                return None, "failed", "NeoDB 触发限流 (HTTP 429)，已自动冷却退避"
            return None, "failed", f"NeoDB 外链查询 HTTP {resp.status_code}"
        except httpx.TimeoutException:
            return None, "failed", "NeoDB 外链查询超时"
        except Exception as exc:
            return None, "failed", f"NeoDB 外链查询异常: {type(exc).__name__}"

    async def search_tv(self, query: str) -> tuple[list[dict[str, Any]], str, str]:
        """按剧名或原名检索 NeoDB 剧集候选列表（拒绝 URL 形式关键词）。"""
        q = str(query or "").strip()
        if not q:
            return [], "empty", "搜索词为空"
        if _URL_QUERY_RE.search(q):
            return [], "skipped", "跳过 URL 形式关键词检索"
        if not self.enabled:
            return [], "disabled", "NeoDB 补充源已禁用"
        cached, val = self._cache_get("search", q)
        if cached:
            return val
        if self.is_rate_limited():
            return [], "failed", "NeoDB 触发限流冷却中，已跳过"

        try:
            resp = await self._get_client().get(
                f"{self.base_url}/api/catalog/search",
                params={"query": q, "category": "tv"},
                follow_redirects=False,
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                payload = resp.json()
                raw_items = payload.get("data") if isinstance(payload, dict) else []
                items = [it for it in (raw_items or []) if isinstance(it, dict)]
                res = (items, "returned" if items else "empty", "返回 NeoDB 剧集候选" if items else "NeoDB 搜索无结果")
                self._cache_set("search", q, res)
                return res
            if resp.status_code == 429:
                self._record_rate_limit()
                return [], "failed", "NeoDB 触发限流 (HTTP 429)，已自动冷却退避"
            return [], "failed", f"NeoDB 搜索 HTTP {resp.status_code}"
        except httpx.TimeoutException:
            return [], "failed", "NeoDB 搜索超时"
        except Exception as exc:
            return [], "failed", f"NeoDB 搜索异常: {type(exc).__name__}"

    async def check_health(self, *, force: bool = False, isolated: bool = False) -> dict[str, Any]:
        """轻量探测 NeoDB 公开外链索引接口连通性（不跟随重定向；isolated=True 不读写全局限流状态）。"""
        if not self.enabled:
            return {
                "ok": False,
                "status": "disabled",
                "enabled": False,
                "base_url": self.base_url,
                "latency_ms": 0,
                "reason": "NeoDB 补充源已停用",
            }
        if not isolated:
            if force:
                _RATE_LIMIT_UNTIL.pop(self.base_url, None)
            elif self.is_rate_limited():
                rem = max(1, int(round(_RATE_LIMIT_UNTIL.get(self.base_url, 0.0) - time.monotonic())))
                return {
                    "ok": False,
                    "status": "rate_limited",
                    "enabled": True,
                    "base_url": self.base_url,
                    "latency_ms": 0,
                    "reason": f"触发限流冷却退避中（约 {rem}s 后恢复）",
                }

        probe_timeout = min(self.timeout, 5.0)
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().get(
                f"{self.base_url}/api/catalog/fetch",
                params={"url": "https://www.themoviedb.org/tv/94664/season/1"},
                follow_redirects=False,
                timeout=probe_timeout,
            )
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            if resp.status_code == 302:
                loc = resp.headers.get("location") or ""
                if self._resolve_same_origin_api_path(loc):
                    return {
                        "ok": True,
                        "status": "online",
                        "enabled": True,
                        "base_url": self.base_url,
                        "latency_ms": latency_ms,
                        "reason": "公开元数据通道在线",
                    }
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return {
                        "ok": True,
                        "status": "online",
                        "enabled": True,
                        "base_url": self.base_url,
                        "latency_ms": latency_ms,
                        "reason": "公开元数据通道在线",
                    }
            if resp.status_code == 202 and "application/json" in str(resp.headers.get("content-type") or "").lower():
                return {
                    "ok": True,
                    "status": "online",
                    "enabled": True,
                    "base_url": self.base_url,
                    "latency_ms": latency_ms,
                    "reason": "公开元数据通道在线",
                }
            if resp.status_code == 429:
                if not isolated:
                    self._record_rate_limit()
                return {
                    "ok": False,
                    "status": "rate_limited",
                    "enabled": True,
                    "base_url": self.base_url,
                    "latency_ms": latency_ms,
                    "reason": "NeoDB 触发限流 (HTTP 429)，已自动冷却退避",
                }
            return {
                "ok": False,
                "status": "error",
                "enabled": True,
                "base_url": self.base_url,
                "latency_ms": latency_ms,
                "reason": f"NeoDB HTTP {resp.status_code}",
            }
        except httpx.TimeoutException:
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            return {
                "ok": False,
                "status": "timeout",
                "enabled": True,
                "base_url": self.base_url,
                "latency_ms": latency_ms,
                "reason": "NeoDB 请求超时",
            }
        except Exception as exc:
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            return {
                "ok": False,
                "status": "error",
                "enabled": True,
                "base_url": self.base_url,
                "latency_ms": latency_ms,
                "reason": f"NeoDB 连接失败 ({type(exc).__name__})",
            }

    async def close(self) -> None:
        if self._owned_client and self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None
