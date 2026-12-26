"""开放 API (/api/open/v1) 进程内定长 15 分钟滑动窗口指标收集器。

设计红线：
1. 纯进程内存定长结构：15 个按分钟轮转槽位（当前分钟 + 前 14 分钟） × 固定路由表（+ UNMATCHED 桶），
   绝不按原始路径、IP 或任意 Key 动态扩容，绝不写 SQLite 或磁盘；
2. 进程重启自动归零，对外明确标注 process_pid 与统计起点，不宣称多进程全局汇总；
3. 在开放子应用边界统计全部业务请求（含 401/403/429/503/202/5xx），排除 /openapi.json 与 /docs；
4. 绝不记录请求头、查询参数、正文、种子链接或异常原文；任何统计异常仅标记 metrics_incomplete=True，绝不阻塞业务。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import os
import threading
import time
from typing import Any, Callable

WINDOW_MINUTES = 15
UNMATCHED_ROUTE_KEY = "UNMATCHED"

# 固定延迟直方图桶上界（毫秒）
LATENCY_BUCKET_BOUNDS_MS: tuple[float, ...] = (
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
    math.inf,
)


@dataclass(frozen=True)
class OpenRouteSpec:
    method: str
    path: str
    scopes: tuple[str, ...]
    summary: str

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


FIXED_OPEN_V1_ROUTES: tuple[OpenRouteSpec, ...] = (
    OpenRouteSpec("GET", "/system/overview", ("read:all",), "系统概览与服务配置摘要"),
    OpenRouteSpec("GET", "/tasks", ("read:all",), "初检任务列表"),
    OpenRouteSpec("GET", "/seasons", ("read:all",), "最新有效剧季分页查询"),
    OpenRouteSpec("GET", "/seasons/by-path", ("read:all",), "按目录路径反查剧季"),
    OpenRouteSpec("GET", "/works/{tmdb_id}", ("read:all",), "按 TMDB ID 聚合作品"),
    OpenRouteSpec("GET", "/anomalies", ("read:all",), "待处置异常汇总"),
    OpenRouteSpec("GET", "/directory-ledger", ("read:all",), "实盘目录账本快照"),
    OpenRouteSpec("GET", "/directory-groups", ("read:all",), "多目录治理组列表"),
    OpenRouteSpec("GET", "/governance-rules", ("read:all",), "治理与补缺规则摘要"),
    OpenRouteSpec("POST", "/issues", ("issue:submit",), "提交单条目录异常工单"),
    OpenRouteSpec("POST", "/issues/batch", ("issue:submit",), "批量提交目录异常工单"),
    OpenRouteSpec("GET", "/issues/{issue_id}", ("issue:submit", "read:all"), "查询单条异常工单结果"),
    OpenRouteSpec("GET", "/issues", ("issue:submit", "read:all"), "分页查询异常工单"),
    OpenRouteSpec("GET", "/pt/sites", ("pt:search", "read:all"), "脱敏 PT 站点目录"),
    OpenRouteSpec("POST", "/pt/search", ("pt:search",), "PT 站点资源检索（同步/转异步）"),
    OpenRouteSpec("POST", "/pt/search/jobs", ("pt:search",), "创建异步批量 PT 检索作业"),
    OpenRouteSpec("GET", "/pt/search/jobs/{job_id}", ("pt:search", "read:all"), "查询异步 PT 检索作业"),
    OpenRouteSpec("POST", "/pt/torrents/analyze", ("pt:search", "read:all"), "离线种子标题解析裁决"),
)

FIXED_ROUTE_KEYS: frozenset[str] = frozenset(r.key for r in FIXED_OPEN_V1_ROUTES)
EXCLUDED_PATHS: frozenset[str] = frozenset({"/openapi.json", "/docs"})


def classify_status_error_category(status_code: int) -> str:
    code = int(status_code)
    if code == 401:
        return "auth_failed"
    if code == 403:
        return "forbidden_scope_or_cidr"
    if code == 404:
        return "not_found"
    if code == 405:
        return "method_not_allowed"
    if code == 409:
        return "conflict"
    if code == 410:
        return "snapshot_expired"
    if code == 422:
        return "validation_error"
    if code == 429:
        return "rate_limited"
    if code == 503:
        return "service_unavailable"
    if code >= 500:
        return "server_error"
    if code >= 400:
        return "client_error"
    return ""


@dataclass
class _RouteCounters:
    total: int = 0
    s2xx: int = 0
    s202: int = 0
    s401: int = 0
    s403: int = 0
    s429: int = 0
    s4xx_other: int = 0
    s5xx: int = 0
    hist: list[int] = field(default_factory=lambda: [0] * len(LATENCY_BUCKET_BOUNDS_MS))

    def reset(self) -> None:
        self.total = 0
        self.s2xx = 0
        self.s202 = 0
        self.s401 = 0
        self.s403 = 0
        self.s429 = 0
        self.s4xx_other = 0
        self.s5xx = 0
        for i in range(len(self.hist)):
            self.hist[i] = 0

    def record(self, status_code: int, latency_ms: float) -> None:
        self.total += 1
        if 200 <= status_code < 300:
            self.s2xx += 1
            if status_code == 202:
                self.s202 += 1
        elif status_code == 401:
            self.s401 += 1
        elif status_code == 403:
            self.s403 += 1
        elif status_code == 429:
            self.s429 += 1
        elif 400 <= status_code < 500:
            self.s4xx_other += 1
        elif status_code >= 500:
            self.s5xx += 1

        lat = max(0.0, float(latency_ms))
        for idx, bound in enumerate(LATENCY_BUCKET_BOUNDS_MS):
            if lat <= bound:
                self.hist[idx] += 1
                break


@dataclass
class _MinuteSlot:
    minute_epoch: int = -1
    routes: dict[str, _RouteCounters] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.routes:
            self.routes = {k: _RouteCounters() for k in FIXED_ROUTE_KEYS}
            self.routes[UNMATCHED_ROUTE_KEY] = _RouteCounters()

    def ensure_minute(self, minute_epoch: int) -> None:
        if self.minute_epoch != minute_epoch:
            self.minute_epoch = minute_epoch
            for c in self.routes.values():
                c.reset()


@dataclass
class _LatestRouteInfo:
    last_status_code: int | None = None
    last_at: float | None = None
    last_error_at: float | None = None
    last_error_category: str = ""


def _estimate_p95_from_hist(hist: list[int], total: int) -> float | None:
    if total <= 0:
        return None
    target = math.ceil(total * 0.95)
    cumulative = 0
    prev_bound = 0.0
    for idx, count in enumerate(hist):
        cumulative += count
        bound = LATENCY_BUCKET_BOUNDS_MS[idx]
        if cumulative >= target:
            if math.isinf(bound):
                return round(prev_bound, 1)
            # 在当前直方图桶内做线性插值估算
            prev_cum = cumulative - count
            if count <= 0:
                return round(bound, 1)
            frac = (target - prev_cum) / count
            est = prev_bound + frac * (bound - prev_bound)
            return round(est, 1)
        prev_bound = bound
    return round(LATENCY_BUCKET_BOUNDS_MS[-2], 1)


def _fmt_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class OpenApiMetricsCollector:
    """固定 15 槽进程内指标收集器（支持可注入时钟以便精确单测）。"""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock or time.time
        self._lock = threading.Lock()
        self._slots: list[_MinuteSlot] = [_MinuteSlot() for _ in range(WINDOW_MINUTES)]
        self._latest: dict[str, _LatestRouteInfo] = {k: _LatestRouteInfo() for k in FIXED_ROUTE_KEYS}
        self._latest[UNMATCHED_ROUTE_KEY] = _LatestRouteInfo()
        self._started_at: float = self._clock()
        self._last_request_at: float | None = None
        self._metrics_incomplete: bool = False
        self._pid: int = os.getpid()

    def set_clock(self, clock: Callable[[], float]) -> None:
        with self._lock:
            self._clock = clock

    def reset(self, *, clock: Callable[[], float] | None = None) -> None:
        with self._lock:
            if clock is not None:
                self._clock = clock
            for slot in self._slots:
                slot.minute_epoch = -1
                for c in slot.routes.values():
                    c.reset()
            for info in self._latest.values():
                info.last_status_code = None
                info.last_at = None
                info.last_error_at = None
                info.last_error_category = ""
            self._started_at = self._clock()
            self._last_request_at = None
            self._metrics_incomplete = False

    def mark_incomplete(self) -> None:
        with self._lock:
            self._metrics_incomplete = True

    def now(self) -> float:
        return float(self._clock())

    def record(self, method: str, route_template: str | None, status_code: int, latency_ms: float) -> None:
        """记录单次开放 API 业务请求（永不抛出异常，永不动态新增桶键）。"""
        try:
            now_ts = float(self._clock())
            minute_epoch = int(now_ts // 60)
            norm_method = str(method or "GET").upper()
            cand_key = f"{norm_method} {route_template}" if route_template else UNMATCHED_ROUTE_KEY
            route_key = cand_key if cand_key in FIXED_ROUTE_KEYS else UNMATCHED_ROUTE_KEY
            code = int(status_code)
            err_cat = classify_status_error_category(code) if code >= 400 else ""

            with self._lock:
                slot = self._slots[minute_epoch % WINDOW_MINUTES]
                slot.ensure_minute(minute_epoch)
                slot.routes[route_key].record(code, latency_ms)

                latest = self._latest[route_key]
                latest.last_status_code = code
                latest.last_at = now_ts
                if code >= 400:
                    latest.last_error_at = now_ts
                    latest.last_error_category = err_cat
                self._last_request_at = now_ts
        except Exception:
            try:
                with self._lock:
                    self._metrics_incomplete = True
            except Exception:
                pass

    def snapshot(self) -> dict[str, Any]:
        """汇总当前分钟 + 前 14 分钟窗口内的请求统计与延迟 P95。"""
        now_ts = float(self._clock())
        cur_min = int(now_ts // 60)
        min_valid = cur_min - (WINDOW_MINUTES - 1)

        with self._lock:
            agg: dict[str, _RouteCounters] = {k: _RouteCounters() for k in FIXED_ROUTE_KEYS}
            agg[UNMATCHED_ROUTE_KEY] = _RouteCounters()

            for slot in self._slots:
                if min_valid <= slot.minute_epoch <= cur_min:
                    for rkey, rc in slot.routes.items():
                        dst = agg[rkey]
                        dst.total += rc.total
                        dst.s2xx += rc.s2xx
                        dst.s202 += rc.s202
                        dst.s401 += rc.s401
                        dst.s403 += rc.s403
                        dst.s429 += rc.s429
                        dst.s4xx_other += rc.s4xx_other
                        dst.s5xx += rc.s5xx
                        for i in range(len(dst.hist)):
                            dst.hist[i] += rc.hist[i]

            latest_copy = {
                k: _LatestRouteInfo(
                    last_status_code=v.last_status_code,
                    last_at=v.last_at,
                    last_error_at=v.last_error_at,
                    last_error_category=v.last_error_category,
                )
                for k, v in self._latest.items()
            }
            started_at = self._started_at
            last_req_at = self._last_request_at
            incomplete = self._metrics_incomplete
            pid = self._pid

        endpoints: list[dict[str, Any]] = []
        window_total = 0
        window_2xx = 0
        window_4xx = 0
        window_5xx = 0

        def _row_from(method: str, path: str, scopes: list[str], summary: str, rkey: str) -> dict[str, Any]:
            nonlocal window_total, window_2xx, window_4xx, window_5xx
            c = agg[rkey]
            lat_p95 = _estimate_p95_from_hist(c.hist, c.total)
            lt = latest_copy[rkey]
            window_total += c.total
            window_2xx += c.s2xx
            window_4xx += c.s401 + c.s403 + c.s429 + c.s4xx_other
            window_5xx += c.s5xx
            return {
                "route_key": rkey,
                "method": method,
                "path": path,
                "scopes": scopes,
                "summary": summary,
                "requests_15m": c.total,
                "success_2xx_count": c.s2xx,
                "accepted_202_count": c.s202,
                "success_2xx_ratio": round(c.s2xx / c.total, 4) if c.total > 0 else None,
                "p95_ms": lat_p95,
                "last_status_code": lt.last_status_code,
                "last_at": _fmt_ts(lt.last_at),
                "last_error_at": _fmt_ts(lt.last_error_at),
                "last_error_category": lt.last_error_category,
                "status_buckets": {
                    "2xx": c.s2xx,
                    "202": c.s202,
                    "401": c.s401,
                    "403": c.s403,
                    "429": c.s429,
                    "4xx_other": c.s4xx_other,
                    "5xx": c.s5xx,
                },
            }

        for spec in FIXED_OPEN_V1_ROUTES:
            endpoints.append(_row_from(spec.method, spec.path, list(spec.scopes), spec.summary, spec.key))

        unmatched_c = agg[UNMATCHED_ROUTE_KEY]
        unmatched_lt = latest_copy[UNMATCHED_ROUTE_KEY]
        if unmatched_c.total > 0 or unmatched_lt.last_at is not None:
            endpoints.append(
                _row_from("*", "(未匹配路由)", [], "未匹配到已知 v1 路由的 404/405 请求", UNMATCHED_ROUTE_KEY)
            )

        return {
            "process_pid": pid,
            "stats_started_at": _fmt_ts(started_at),
            "window_minutes": WINDOW_MINUTES,
            "window_total_requests": window_total,
            "window_2xx_count": window_2xx,
            "window_4xx_count": window_4xx,
            "window_5xx_count": window_5xx,
            "window_success_2xx_ratio": round(window_2xx / window_total, 4) if window_total > 0 else None,
            "last_request_at": _fmt_ts(last_req_at),
            "metrics_incomplete": incomplete,
            "slot_count": len(self._slots),
            "tracked_bucket_count": len(FIXED_ROUTE_KEYS) + 1,
            "endpoints": endpoints,
        }


# 单进程内全局收集器实例
open_api_metrics = OpenApiMetricsCollector()
