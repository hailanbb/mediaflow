"""外部服务热配置管理服务（CD2 / MoviePilot / TMDB / 豆瓣 / NeoDB）。

核心职责：
1. 管理 `${MF_DATA_DIR}/service_overrides.json` 的白名单读写、版本乐观锁、跨进程文件锁、原子落盘与受控回退；
2. 豆瓣继续委托 `douban_gateway.json` 为唯一运行时覆盖源；
3. 提供草稿隔离只读探测（含 CD2 根路径可读性、MP 信息与站点目录、TMDB 直连/MP代查、豆瓣三通道、NeoDB）；
4. 仅在存在运行中初检任务且 CD2/MP 归一化地址实际变化时，在 `TASK_CONFIG_CRITICAL_LOCK` 临界区内拦截（409 TASKS_RUNNING）；
5. 保存后即时清缓存重载 `get_settings()`、核对实际生效值、失效关联运行态缓存并推进探测代次，防止旧结果回写新版本。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import time
from typing import Any, Iterable

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import (
    SERVICE_OVERRIDE_WHITELIST,
    Settings,
    get_base_settings,
    get_service_overrides_load_error,
    get_settings,
    service_overrides_path,
)
from app.core.runtime_locks import (
    TASK_CONFIG_CRITICAL_LOCK,
    atomic_write_json,
    atomic_write_text,
    cross_process_file_lock,
    has_running_inspection_tasks,
    normalize_comparable_url,
    record_config_audit,
    scrub_secret_values,
    validate_http_url,
)

log = logging.getLogger("mediaflow.service_config")

SERVICE_IDS: tuple[str, ...] = ("cd2", "moviepilot", "tmdb", "douban", "neodb")

SERVICE_FIELD_MAP: dict[str, tuple[str, ...]] = {
    "cd2": ("cd2_url", "cd2_web_url", "cd2_token"),
    "moviepilot": ("mp_url", "mp_token"),
    "tmdb": ("tmdb_api_key",),
    "douban": (
        "douban_proxy_base",
        "douban_proxy_token",
        "douban_cookie",
        "douban_failover_cooldown_seconds",
    ),
    "neodb": ("neodb_enabled", "neodb_base_url", "neodb_timeout_seconds"),
}

SECRET_FIELDS: frozenset[str] = frozenset({
    "cd2_token",
    "mp_token",
    "tmdb_api_key",
    "douban_proxy_token",
    "douban_cookie",
})

URL_FIELDS: frozenset[str] = frozenset({
    "cd2_url",
    "cd2_web_url",
    "mp_url",
    "douban_proxy_base",
    "neodb_base_url",
})

# 每个外部服务单调递增的配置代次：用于丢弃保存前发起、保存后迟到的旧健康探测结果
_SERVICE_GENERATIONS: dict[str, int] = {
    "cd2": 1,
    "moviepilot": 1,
    "tmdb": 1,
    "douban": 1,
    "neodb": 1,
    "pt_signin": 1,
}


class ServiceConfigError(Exception):
    """服务配置操作结构化异常，由 API 层统一转换为 HTTP 响应（绝不携带明文凭据）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.extra = dict(extra or {})

    def to_detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def canonical_service_id(raw_id: str) -> str:
    key = str(raw_id or "").strip().lower()
    if key == "mp":
        return "moviepilot"
    if key not in SERVICE_IDS:
        raise ServiceConfigError(404, "UNKNOWN_SERVICE", f"不支持的服务标识: {raw_id}")
    return key


def get_service_generation(service_key: str) -> int:
    key = "moviepilot" if service_key == "mp" else str(service_key or "").strip().lower()
    return int(_SERVICE_GENERATIONS.get(key, 1))


def bump_service_generations(service_keys: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for raw in service_keys:
        k = "moviepilot" if raw == "mp" else str(raw or "").strip().lower()
        if k in _SERVICE_GENERATIONS:
            _SERVICE_GENERATIONS[k] += 1
            out[k] = _SERVICE_GENERATIONS[k]
    return out


def invalidate_service_runtime_caches(
    changed_services: Iterable[str],
    *,
    mp_url_changed: bool = False,
) -> list[str]:
    """按设计方案第 3.2 节失效受影响的服务健康缓存、客户端状态缓存并推进代次。"""
    targets: set[str] = set()
    for raw in changed_services:
        k = "moviepilot" if raw == "mp" else str(raw or "").strip().lower()
        if k == "cd2":
            targets.add("cd2")
        elif k == "moviepilot":
            targets.update({"moviepilot", "pt_signin", "douban", "tmdb"})
        elif k == "tmdb":
            targets.add("tmdb")
        elif k == "douban":
            targets.add("douban")
        elif k == "neodb":
            targets.add("neodb")

    if not targets:
        return []

    bump_service_generations(targets)

    # 1. 失效 system.py 中的健康探测缓存与元数据
    try:
        from app.api import system as system_api

        system_api.invalidate_health_caches(targets)
    except Exception:
        pass

    # 2. 失效豆瓣网关状态缓存
    if "douban" in targets:
        try:
            from app.clients import douban_gateway

            if "moviepilot" in targets:
                douban_gateway._STATE["mp_cooldown_until"] = 0.0
                douban_gateway._STATE["mp_last_error"] = ""
            douban_gateway._SEARCH_CACHE.clear()
            douban_gateway._DETAIL_CACHE.clear()
            douban_gateway._SUGGEST_META_CACHE.clear()
        except Exception:
            pass

    # 3. 失效 NeoDB 进程内缓存与限流退避
    if "neodb" in targets:
        try:
            from app.clients import neodb as neodb_client

            neodb_client.reset_state_for_tests()
        except Exception:
            pass

    # 4. 失效与 MoviePilot 绑定的站点/检索/订阅内存缓存
    if "moviepilot" in targets:
        try:
            from app.services import open_pt_search_service

            open_pt_search_service.clear_open_pt_search_caches()
        except Exception:
            pass
        if mp_url_changed:
            try:
                from app.services import subscription_governance_service

                subscription_governance_service._memory_resource_cache = None
            except Exception:
                pass

    return sorted(targets)


def _load_overrides_doc_checked(ov_path: Path) -> tuple[dict[str, Any], str | None]:
    if not ov_path.exists():
        return {"version": 0, "overrides": {}, "previous_by_service": {}}, None
    try:
        data = json.loads(ov_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {}, f"service_overrides.json 解析失败 ({type(exc).__name__})"
    if not isinstance(data, dict):
        return {}, "service_overrides.json 根节点必须为 JSON 对象"
    ov = data.get("overrides")
    if ov is None:
        ov = {}
    if not isinstance(ov, dict):
        return {}, "service_overrides.json 的 overrides 字段格式无效"
    prev_map = data.get("previous_by_service")
    if not isinstance(prev_map, dict):
        prev_map = {}
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    return {
        "version": max(0, version),
        "overrides": {k: v for k, v in ov.items() if k in SERVICE_OVERRIDE_WHITELIST},
        "previous_by_service": prev_map,
        "updated_at": data.get("updated_at"),
    }, None


def _field_source(
    field_name: str,
    overrides: dict[str, Any],
    base_settings: Settings,
) -> str:
    if field_name in overrides:
        return "local_override"
    env_key = f"MF_{field_name.upper()}"
    if env_key in os.environ:
        return "env"
    default_val = Settings.model_fields[field_name].default
    if getattr(base_settings, field_name, default_val) != default_val:
        return "env"
    return "default"


def _summarize_service_source(sources: dict[str, str], *, is_douban: bool = False) -> str:
    vals = set(sources.values())
    if is_douban and "runtime_file" in vals:
        return "runtime_file"
    if "local_override" in vals:
        return "local_override"
    if "env" in vals:
        return "env"
    return "default"


def _resolve_candidate_field(
    field_name: str,
    raw_action: Any,
    raw_value: Any,
    *,
    current_effective: Any,
    base_value: Any,
    current_overrides: dict[str, Any],
) -> tuple[bool, Any, str]:
    """解析单字段变更：返回 `(has_override_change, effective_val, mode)`。

    mode: "keep" | "replace" | "clear" | "inherit"
    """
    mode = str(raw_action or "").strip().lower()
    if not mode:
        if raw_value is None:
            mode = "keep"
        else:
            mode = "replace"

    if mode not in ("keep", "replace", "clear", "inherit"):
        raise ServiceConfigError(400, "INVALID_FIELD_ACTION", f"字段 {field_name} 的操作类型无效: {mode}")

    if mode == "keep":
        return False, current_effective, "keep"
    if mode == "inherit":
        return True, base_value, "inherit"
    if mode == "clear":
        if field_name == "neodb_enabled":
            return True, False, "clear"
        if field_name == "neodb_timeout_seconds":
            return True, float(base_value), "inherit"
        return True, "", "clear"

    # mode == "replace"
    if field_name in URL_FIELDS:
        try:
            clean_url = validate_http_url(raw_value, field_label=field_name, allow_empty=True)
        except ValueError as exc:
            raise ServiceConfigError(400, "INVALID_URL", str(exc)) from exc
        return True, clean_url, "replace"
    if field_name == "neodb_enabled":
        if isinstance(raw_value, bool):
            return True, raw_value, "replace"
        if isinstance(raw_value, str):
            norm = raw_value.strip().lower()
            if norm in ("true", "1", "yes", "on"):
                return True, True, "replace"
            if norm in ("false", "0", "no", "off"):
                return True, False, "replace"
        raise ServiceConfigError(400, "INVALID_VALUE", "neodb_enabled 必须为布尔值")
    if field_name == "neodb_timeout_seconds":
        try:
            num = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ServiceConfigError(400, "INVALID_VALUE", "NeoDB 超时时间必须为数字") from exc
        if not math.isfinite(num) or num < 1.0 or num > 60.0:
            raise ServiceConfigError(400, "INVALID_VALUE", "NeoDB 超时时间必须为有限数字且在 1 至 60 秒之间")
        return True, round(num, 2), "replace"
    if field_name in SECRET_FIELDS:
        sec_val = str(raw_value or "").strip()
        if not sec_val:
            raise ServiceConfigError(400, "EMPTY_SECRET", f"替换 {field_name} 时新凭据不能为空；如需清空请选择清除操作")
        return True, sec_val, "replace"
    return True, str(raw_value or "").strip(), "replace"


def _parse_service_payload(
    service_id: str,
    payload: dict[str, Any],
    *,
    effective_settings: Settings,
    base_settings: Settings,
    current_overrides: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """解析请求中的字段与操作模式，返回 `(candidate_effective, field_modes, next_overrides_delta)`。"""
    allowed_fields = set(SERVICE_FIELD_MAP[service_id])
    raw_fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    raw_actions = payload.get("actions") if isinstance(payload.get("actions"), dict) else {}

    # 同时兼容顶层直传字段名（仅限白名单，拒绝越权字段）
    meta_keys = {
        "fields",
        "actions",
        "expected_version",
        "action",
        "test_query",
        "run_reprobe",
        "raw_cookie",
        "clear_cookie",
        "clear_proxy_token",
        "inherit_proxy_base",
        "inherit_proxy_token",
        "inherit_cookie",
        "inherit_cooldown",
    }
    top_field_candidates = {k: v for k, v in payload.items() if k not in meta_keys}

    unknown = (set(raw_fields.keys()) | set(raw_actions.keys()) | set(top_field_candidates.keys())) - allowed_fields
    if unknown:
        raise ServiceConfigError(
            400,
            "FIELD_NOT_ALLOWED",
            f"服务 {service_id} 不允许修改以下字段: {', '.join(sorted(unknown))}",
        )

    merged_raw_values = {**top_field_candidates, **raw_fields}
    candidate_effective: dict[str, Any] = {}
    field_modes: dict[str, str] = {}
    override_ops: dict[str, Any] = {}  # value or _DELETE_SENTINEL

    for fname in SERVICE_FIELD_MAP[service_id]:
        cur_val = getattr(effective_settings, fname)
        base_val = getattr(base_settings, fname)
        act = raw_actions.get(fname)
        val = merged_raw_values.get(fname) if fname in merged_raw_values else None
        changed, eff_val, mode = _resolve_candidate_field(
            fname,
            act,
            val,
            current_effective=cur_val,
            base_value=base_val,
            current_overrides=current_overrides,
        )
        candidate_effective[fname] = eff_val
        field_modes[fname] = mode
        if changed:
            if mode == "inherit":
                override_ops[fname] = None  # sentinel: pop from overrides
            else:
                override_ops[fname] = eff_val

    # 地址变更时强制阻止将旧令牌发往新目标
    url_token_pairs = {
        "cd2": ("cd2_url", "cd2_token", "CloudDrive2"),
        "moviepilot": ("mp_url", "mp_token", "MoviePilot"),
    }
    if service_id in url_token_pairs:
        u_field, t_field, label = url_token_pairs[service_id]
        old_url = normalize_comparable_url(getattr(effective_settings, u_field, ""))
        new_url = normalize_comparable_url(candidate_effective.get(u_field, ""))
        old_tok = str(getattr(effective_settings, t_field, "") or "").strip()
        tok_mode = field_modes.get(t_field, "keep")
        if new_url and old_url and new_url != old_url and old_tok and tok_mode == "keep":
            raise ServiceConfigError(
                400,
                "TOKEN_REQUIRED_ON_URL_CHANGE",
                f"{label} 服务地址已变更，为防止旧令牌发送到新地址，请重新输入匹配令牌、明确清除令牌或恢复继承",
            )

    return candidate_effective, field_modes, override_ops


async def get_services_settings_payload(db: AsyncSession | None = None) -> dict[str, Any]:
    """返回五项外部服务的脱敏配置、来源、运行/保存版本、CD2 根路径与最新探测摘要。"""
    from app.api import system as system_api
    from app.clients import douban_gateway

    settings = get_settings()
    base_settings = get_base_settings()
    ov_path = service_overrides_path(settings.data_dir)
    doc, doc_err = _load_overrides_doc_checked(ov_path)
    overrides = doc.get("overrides") or {}
    saved_ver = int(doc.get("version") or 0)
    prev_map = doc.get("previous_by_service") or {}

    load_err = doc_err or get_service_overrides_load_error()
    douban_pub = douban_gateway.get_public_config()
    health_meta = system_api.get_health_meta_snapshot()
    running_flag, running_ids = await has_running_inspection_tasks(db)

    cd2_sources = {f: _field_source(f, overrides, base_settings) for f in SERVICE_FIELD_MAP["cd2"]}
    mp_sources = {f: _field_source(f, overrides, base_settings) for f in SERVICE_FIELD_MAP["moviepilot"]}
    tmdb_sources = {f: _field_source(f, overrides, base_settings) for f in SERVICE_FIELD_MAP["tmdb"]}
    neodb_sources = {f: _field_source(f, overrides, base_settings) for f in SERVICE_FIELD_MAP["neodb"]}
    douban_sources = douban_pub.get("field_sources") or {}

    cd2_roots = [
        {"key": "source_root", "label": "源库 (source_root)", "path": str(settings.source_root or "").strip()},
        {"key": "archive_root", "label": "归档 (archive_root)", "path": str(settings.archive_root or "").strip()},
        {"key": "library_root", "label": "媒体库 (library_root)", "path": str(settings.library_root or "").strip()},
    ]

    cd2_url_val = str(settings.cd2_url or "").strip().rstrip("/")
    cd2_web_url_val = str(settings.cd2_web_url or "").strip().rstrip("/")
    cd2_has_tok = bool(str(settings.cd2_token or "").strip())
    mp_url_val = str(settings.mp_url or "").strip().rstrip("/")
    mp_has_tok = bool(str(settings.mp_token or "").strip())
    tmdb_has_key = bool(str(settings.tmdb_api_key or "").strip())

    services_out = {
        "cd2": {
            "id": "cd2",
            "name": "CD2",
            "display_name": "CloudDrive2",
            "config": {
                "cd2_url": cd2_url_val,
                "cd2_web_url": cd2_web_url_val,
                "has_cd2_token": cd2_has_tok,
                "paired_ready": bool(cd2_url_val and cd2_has_tok),
                "roots": cd2_roots,
            },
            "field_sources": cd2_sources,
            "source_summary": _summarize_service_source(cd2_sources),
            "running_version": saved_ver,
            "saved_version": saved_ver,
            "has_previous": "cd2" in prev_map,
            "generation": get_service_generation("cd2"),
            "health": health_meta.get("cd2") or {},
        },
        "moviepilot": {
            "id": "moviepilot",
            "name": "MoviePilot",
            "display_name": "MoviePilot",
            "config": {
                "mp_url": mp_url_val,
                "has_mp_token": mp_has_tok,
                "paired_ready": bool(mp_url_val and mp_has_tok),
            },
            "field_sources": mp_sources,
            "source_summary": _summarize_service_source(mp_sources),
            "running_version": saved_ver,
            "saved_version": saved_ver,
            "has_previous": "moviepilot" in prev_map,
            "generation": get_service_generation("moviepilot"),
            "health": health_meta.get("moviepilot") or {},
        },
        "tmdb": {
            "id": "tmdb",
            "name": "TMDB",
            "display_name": "TMDB",
            "config": {
                "has_tmdb_api_key": tmdb_has_key,
                "mode": "direct" if tmdb_has_key else ("mp_proxy" if (mp_url_val and mp_has_tok) else "unconfigured"),
                "explicitly_cleared": ("tmdb_api_key" in overrides and overrides.get("tmdb_api_key") == ""),
            },
            "field_sources": tmdb_sources,
            "source_summary": _summarize_service_source(tmdb_sources),
            "running_version": saved_ver,
            "saved_version": saved_ver,
            "has_previous": "tmdb" in prev_map,
            "generation": get_service_generation("tmdb"),
            "health": health_meta.get("tmdb") or {},
        },
        "douban": {
            "id": "douban",
            "name": "豆瓣",
            "display_name": "豆瓣主备通道",
            "config": {
                "douban_proxy_base": douban_pub.get("proxy_base") or "",
                "has_douban_proxy_token": bool(douban_pub.get("has_proxy_token")),
                "cookie_summary": douban_pub.get("cookie_summary") or {},
                "douban_failover_cooldown_seconds": int(douban_pub.get("failover_cooldown_seconds") or 300),
                "runtime_status": douban_pub.get("status") or {},
            },
            "field_sources": douban_sources,
            "source_summary": _summarize_service_source(douban_sources, is_douban=True),
            "running_version": int(douban_pub.get("version") or 0),
            "saved_version": int(douban_pub.get("version") or 0),
            "has_previous": bool(douban_pub.get("has_previous")),
            "generation": get_service_generation("douban"),
            "health": health_meta.get("douban") or {},
            "file_error": douban_pub.get("file_error"),
        },
        "neodb": {
            "id": "neodb",
            "name": "NeoDB",
            "display_name": "NeoDB 元数据兜底",
            "config": {
                "neodb_enabled": bool(settings.neodb_enabled),
                "neodb_base_url": str(settings.neodb_base_url or "https://neodb.social").strip().rstrip("/"),
                "neodb_timeout_seconds": float(settings.neodb_timeout_seconds or 6.0),
            },
            "field_sources": neodb_sources,
            "source_summary": _summarize_service_source(neodb_sources),
            "running_version": saved_ver,
            "saved_version": saved_ver,
            "has_previous": "neodb" in prev_map,
            "generation": get_service_generation("neodb"),
            "health": health_meta.get("neodb") or {},
        },
    }

    return {
        "ok": True,
        "services": services_out,
        "override_version": saved_ver,
        "override_file_error": load_err,
        "running_tasks": {
            "active": running_flag,
            "count": len(running_ids),
            "task_ids": running_ids,
        },
        "pt_signin": health_meta.get("pt_signin") or {},
    }


def _classify_cd2_path_error(exc: Exception, secrets: list[str]) -> tuple[str, str]:
    from app.clients.clouddrive2 import GrpcError

    if isinstance(exc, httpx.TimeoutException):
        return "timeout", "读取超时"
    if isinstance(exc, GrpcError):
        msg_l = str(exc.message or "").lower()
        if exc.status == 5 or "not found" in msg_l or "不存在" in msg_l or "no such" in msg_l:
            return "not_found", "路径不存在"
        if exc.status in (7, 16) or "permission" in msg_l or "unauth" in msg_l or "denied" in msg_l:
            return "permission_denied", "无权限访问"
        if exc.status == 4 or "deadline" in msg_l or "timeout" in msg_l:
            return "timeout", "gRPC 读取超时"
        return "error", scrub_secret_values(f"gRPC 错误 [{exc.status}]", secrets)
    raw = str(exc or "")
    raw_l = raw.lower()
    if "401" in raw_l or "403" in raw_l or "unauth" in raw_l or "permission" in raw_l:
        return "permission_denied", "鉴权失败或无权限"
    if "404" in raw_l or "not found" in raw_l:
        return "not_found", "路径不存在"
    if "timeout" in raw_l or "timed out" in raw_l:
        return "timeout", "读取超时"
    return "error", scrub_secret_values(f"读取失败 ({type(exc).__name__})", secrets)


async def probe_cd2_with_roots(
    *,
    origin: str,
    token: str,
    roots: list[tuple[str, str, str]],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """对 CD2 执行根目录 gRPC-Web 探测与三个已配置根路径的只读可读性测试（不返回文件列表、不建目录）。"""
    from app.clients.clouddrive2 import CloudDrive2Client

    clean_origin = str(origin or "").strip().rstrip("/")
    clean_token = str(token or "").strip()
    secrets = [clean_token] if clean_token else []

    if not clean_origin and not clean_token:
        return {
            "ok": False,
            "connection_ok": False,
            "status": "not_configured",
            "latency_ms": 0,
            "error_category": "not_configured",
            "message": "CD2 地址和访问令牌均未配置",
            "roots": [
                {"key": k, "label": lbl, "path": p, "status": "not_tested" if p else "not_configured", "message": "连接未配置，未测试" if p else "未配置"}
                for k, lbl, p in roots
            ],
        }
    if not clean_origin or not clean_token:
        missing = "服务地址" if not clean_origin else "访问令牌"
        return {
            "ok": False,
            "connection_ok": False,
            "status": "incomplete",
            "latency_ms": 0,
            "error_category": "incomplete_pair",
            "message": f"CD2 缺少{missing}（地址与令牌需成对配置）",
            "roots": [
                {"key": k, "label": lbl, "path": p, "status": "not_tested" if p else "not_configured", "message": "配置不完整，未测试" if p else "未配置"}
                for k, lbl, p in roots
            ],
        }

    cd2 = CloudDrive2Client(origin=clean_origin, token=clean_token, timeout=timeout)
    t0 = time.perf_counter()
    try:
        root_files = await asyncio.wait_for(cd2.list_files("/", force_refresh=True), timeout=timeout)
        latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
        if not isinstance(root_files, list):
            return {
                "ok": False,
                "connection_ok": False,
                "status": "error",
                "latency_ms": latency_ms,
                "error_category": "invalid_response",
                "message": "CD2 根目录返回结构异常",
                "roots": [
                    {"key": k, "label": lbl, "path": p, "status": "not_tested" if p else "not_configured", "message": "连接失败，未测试" if p else "未配置"}
                    for k, lbl, p in roots
                ],
            }

        path_results: list[dict[str, Any]] = []
        all_configured_ok = True
        for key, label, path_val in roots:
            norm_p = str(path_val or "").strip()
            if not norm_p:
                path_results.append({
                    "key": key,
                    "label": label,
                    "path": "",
                    "status": "not_configured",
                    "message": "未配置",
                })
                continue
            pt0 = time.perf_counter()
            try:
                sub = await asyncio.wait_for(cd2.list_files(norm_p, force_refresh=True), timeout=timeout)
                p_lat = max(1, int(round((time.perf_counter() - pt0) * 1000)))
                if isinstance(sub, list):
                    path_results.append({
                        "key": key,
                        "label": label,
                        "path": norm_p,
                        "status": "readable",
                        "latency_ms": p_lat,
                        "message": "可读" + ("（空目录）" if len(sub) == 0 else ""),
                    })
                else:
                    all_configured_ok = False
                    path_results.append({
                        "key": key,
                        "label": label,
                        "path": norm_p,
                        "status": "error",
                        "latency_ms": p_lat,
                        "message": "目录响应异常",
                    })
            except asyncio.TimeoutError:
                all_configured_ok = False
                path_results.append({
                    "key": key,
                    "label": label,
                    "path": norm_p,
                    "status": "timeout",
                    "latency_ms": max(1, int(round((time.perf_counter() - pt0) * 1000))),
                    "message": "超时",
                })
            except Exception as p_exc:
                all_configured_ok = False
                p_status, p_msg = _classify_cd2_path_error(p_exc, secrets)
                path_results.append({
                    "key": key,
                    "label": label,
                    "path": norm_p,
                    "status": p_status,
                    "latency_ms": max(1, int(round((time.perf_counter() - pt0) * 1000))),
                    "message": p_msg,
                })

        return {
            "ok": all_configured_ok,
            "connection_ok": True,
            "status": "online" if all_configured_ok else "path_error",
            "latency_ms": latency_ms,
            "error_category": "" if all_configured_ok else "root_path_unreadable",
            "message": "CD2 连接正常，已配置根路径均可读" if all_configured_ok else "CD2 连接成功，但部分根路径不可读",
            "roots": path_results,
        }
    except asyncio.TimeoutError:
        latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
        return {
            "ok": False,
            "connection_ok": False,
            "status": "timeout",
            "latency_ms": latency_ms,
            "error_category": "timeout",
            "message": "CD2 根目录探测超时",
            "roots": [
                {"key": k, "label": lbl, "path": p, "status": "not_tested" if p else "not_configured", "message": "连接失败，未测试" if p else "未配置"}
                for k, lbl, p in roots
            ],
        }
    except Exception as exc:
        latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
        err_cat, err_msg = _classify_cd2_path_error(exc, secrets)
        return {
            "ok": False,
            "connection_ok": False,
            "status": "auth_failed" if err_cat == "permission_denied" else ("timeout" if err_cat == "timeout" else "error"),
            "latency_ms": latency_ms,
            "error_category": err_cat,
            "message": f"CD2 连接失败：{err_msg}",
            "roots": [
                {"key": k, "label": lbl, "path": p, "status": "not_tested" if p else "not_configured", "message": "连接失败，未测试" if p else "未配置"}
                for k, lbl, p in roots
            ],
        }
    finally:
        await cd2.close()


async def test_service_draft(service_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """使用临时隔离客户端对单服务草稿执行限时只读测试（不落盘、不污染运行态缓存）。"""
    svc = canonical_service_id(service_id)
    body = payload if isinstance(payload, dict) else {}
    settings = get_settings()
    base_settings = get_base_settings()
    ov_path = service_overrides_path(settings.data_dir)
    doc, _ = _load_overrides_doc_checked(ov_path)
    overrides = doc.get("overrides") or {}

    if svc == "douban":
        from app.clients import douban_gateway
        from app.clients.moviepilot import MoviePilotClient

        draft = _translate_douban_payload(body)
        test_query = str(body.get("test_query") or "").strip()
        mp_client = MoviePilotClient(timeout=10.0) if (settings.mp_url and settings.mp_token) else None
        t0 = time.perf_counter()
        try:
            res = await douban_gateway.test_channels(mp_client, draft=draft, test_query=test_query)
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            channels = res.get("results") or {}
            mp_ch = channels.get("moviepilot") or {}
            cf_ch = channels.get("cf_proxy") or {}
            ck_ch = channels.get("direct_cookie") or {}
            fallback_ok = bool(cf_ch.get("ok") or ck_ch.get("ok"))
            mp_ok = bool(mp_ch.get("ok"))
            if mp_ok:
                status = "online"
                msg = "MoviePilot 豆瓣主通道在线"
            elif fallback_ok:
                status = "fallback_available"
                fb_names = [lbl for ok_f, lbl in ((cf_ch.get("ok"), "Cloudflare 反代"), (ck_ch.get("ok"), "Cookie 直连")) if ok_f]
                msg = f"备用可用（{' / '.join(fb_names)}）；MP 主通道异常：{mp_ch.get('reason') or '不可用'}"
            else:
                status = "error"
                msg = mp_ch.get("reason") or cf_ch.get("reason") or ck_ch.get("reason") or "所有豆瓣通道均不可用"
            return {
                "ok": bool(res.get("ok")),
                "service": "douban",
                "status": status,
                "latency_ms": latency_ms,
                "fallback_available": fallback_ok,
                "mp_primary_ok": mp_ok,
                "mp_failure_reason": "" if mp_ok else str(mp_ch.get("reason") or ""),
                "message": msg,
                "channels": channels,
                "parse_preview": res.get("parse_preview"),
                "test_query": res.get("test_query") or "",
            }
        except ValueError as exc:
            raise ServiceConfigError(400, "INVALID_DOUBAN_DRAFT", str(exc)) from exc
        finally:
            if mp_client is not None:
                await mp_client.close()

    candidate, _, _ = _parse_service_payload(
        svc,
        body,
        effective_settings=settings,
        base_settings=base_settings,
        current_overrides=overrides,
    )

    if svc == "cd2":
        roots = [
            ("source_root", "源库", str(settings.source_root or "").strip()),
            ("archive_root", "归档", str(settings.archive_root or "").strip()),
            ("library_root", "媒体库", str(settings.library_root or "").strip()),
        ]
        res = await probe_cd2_with_roots(
            origin=str(candidate.get("cd2_url") or ""),
            token=str(candidate.get("cd2_token") or ""),
            roots=roots,
            timeout=10.0,
        )
        cand_web = str(candidate.get("cd2_web_url") or "").strip().rstrip("/")
        return {
            "service": "cd2",
            "cd2_web_url": cand_web,
            "cd2_web_url_note": (
                f"网页直达地址格式有效（{cand_web}），请通过浏览器点击「试开网页端」确认外网可达性"
                if cand_web
                else "未单独指定网页直达地址（内网沿用服务地址，外网访问时自动按当前域名推断）"
            ),
            **res,
        }

    if svc == "moviepilot":
        from app.clients.moviepilot import MoviePilotClient

        cand_url = str(candidate.get("mp_url") or "").strip().rstrip("/")
        cand_tok = str(candidate.get("mp_token") or "").strip()
        if not cand_url and not cand_tok:
            return {
                "ok": False,
                "service": "moviepilot",
                "status": "not_configured",
                "latency_ms": 0,
                "error_category": "not_configured",
                "message": "MoviePilot 地址和访问令牌均未配置",
            }
        if not cand_url or not cand_tok:
            missing = "服务地址" if not cand_url else "访问令牌"
            return {
                "ok": False,
                "service": "moviepilot",
                "status": "incomplete",
                "latency_ms": 0,
                "error_category": "incomplete_pair",
                "message": f"MoviePilot 缺少{missing}（地址与令牌需成对配置）",
            }

        mp = MoviePilotClient(origin=cand_url, token=cand_tok, timeout=10.0)
        try:
            info = await mp.probe_system_info()
            url_changed = (
                bool(settings.mp_url)
                and normalize_comparable_url(cand_url) != normalize_comparable_url(settings.mp_url)
            )
            site_catalog = {"ok": False, "status": "not_tested", "site_count": 0, "reason": "MP 未连通，未测试站点目录"}
            if info["online"]:
                try:
                    sites = await asyncio.wait_for(mp.get_sites(sanitize=True), timeout=10.0)
                    if isinstance(sites, list):
                        site_catalog = {
                            "ok": True,
                            "status": "readable",
                            "site_count": len(sites),
                            "reason": f"站点目录可读（共 {len(sites)} 个站点）",
                        }
                    else:
                        site_catalog = {
                            "ok": False,
                            "status": "invalid",
                            "site_count": 0,
                            "reason": "站点目录返回结构异常",
                        }
                except Exception as s_exc:
                    site_catalog = {
                        "ok": False,
                        "status": "error",
                        "site_count": 0,
                        "reason": scrub_secret_values(f"站点目录不可读 ({type(s_exc).__name__})", [cand_tok]),
                    }
            return {
                "ok": bool(info["online"]),
                "service": "moviepilot",
                "status": info["status"],
                "version": info["version"],
                "latency_ms": info["latency_ms"],
                "error_category": info["error_category"],
                "message": info["reason"],
                "site_catalog": site_catalog,
                "url_changed_notice": (
                    "切换 MoviePilot 地址后，补缺站点规则、PT 签到状态及元数据通道将按新实例重新读取。"
                    if url_changed
                    else ""
                ),
            }
        finally:
            await mp.close()

    if svc == "tmdb":
        from app.clients.moviepilot import MoviePilotClient
        from app.clients.tmdb import TMDBClient

        cand_key = str(candidate.get("tmdb_api_key") or "").strip()
        if cand_key:
            t0 = time.perf_counter()
            t_client = TMDBClient(api_key=cand_key, timeout=10.0)
            try:
                ok_direct = await asyncio.wait_for(t_client.verify_connectivity(), timeout=10.0)
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                return {
                    "ok": bool(ok_direct),
                    "service": "tmdb",
                    "mode": "direct",
                    "status": "online" if ok_direct else "error",
                    "latency_ms": latency_ms,
                    "error_category": "" if ok_direct else "direct_failed",
                    "message": "TMDB 直连 API Key 验证通过" if ok_direct else "TMDB 直连验证失败（请核对 API Key 或网络连通性；直连失败不按 MP 代查记为成功）",
                }
            except asyncio.TimeoutError:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                return {
                    "ok": False,
                    "service": "tmdb",
                    "mode": "direct",
                    "status": "timeout",
                    "latency_ms": latency_ms,
                    "error_category": "timeout",
                    "message": "TMDB 直连探测超时",
                }
            except Exception as exc:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                return {
                    "ok": False,
                    "service": "tmdb",
                    "mode": "direct",
                    "status": "error",
                    "latency_ms": latency_ms,
                    "error_category": "direct_failed",
                    "message": scrub_secret_values(f"TMDB 直连异常 ({type(exc).__name__})", [cand_key]),
                }
            finally:
                await t_client.close()

        # 无直连 Key 时，仅在当前 MP 可用时探测 MP 代查并明确标注来源
        if settings.mp_url and settings.mp_token:
            t0 = time.perf_counter()
            mp = MoviePilotClient(timeout=10.0)
            try:
                seasons = await asyncio.wait_for(mp.get_tmdb_seasons(263311), timeout=10.0)
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                ok_proxy = isinstance(seasons, list) and len(seasons) > 0
                return {
                    "ok": ok_proxy,
                    "service": "tmdb",
                    "mode": "mp_proxy",
                    "status": "online_via_mp" if ok_proxy else "mp_proxy_unavailable",
                    "latency_ms": latency_ms,
                    "error_category": "" if ok_proxy else "mp_proxy_failed",
                    "message": "无直连 Key，经 MoviePilot 代查可用" if ok_proxy else "无直连 Key，经 MoviePilot 代查不可用",
                }
            except asyncio.TimeoutError:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                return {
                    "ok": False,
                    "service": "tmdb",
                    "mode": "mp_proxy",
                    "status": "mp_proxy_unavailable",
                    "latency_ms": latency_ms,
                    "error_category": "timeout",
                    "message": "无直连 Key，经 MoviePilot 代查超时",
                }
            except Exception:
                latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
                return {
                    "ok": False,
                    "service": "tmdb",
                    "mode": "mp_proxy",
                    "status": "mp_proxy_unavailable",
                    "latency_ms": latency_ms,
                    "error_category": "mp_proxy_failed",
                    "message": "无直连 Key，经 MoviePilot 代查失败",
                }
            finally:
                await mp.close()

        return {
            "ok": False,
            "service": "tmdb",
            "mode": "unconfigured",
            "status": "not_configured",
            "latency_ms": 0,
            "error_category": "not_configured",
            "message": "未配置 TMDB API Key 且 MoviePilot 不可用",
        }

    # neodb
    from app.clients.neodb import NeoDBClient

    nd_enabled = bool(candidate.get("neodb_enabled"))
    nd_url = str(candidate.get("neodb_base_url") or "https://neodb.social").strip().rstrip("/") or "https://neodb.social"
    nd_timeout = float(candidate.get("neodb_timeout_seconds") or 6.0)
    if not nd_enabled:
        return {
            "ok": True,
            "service": "neodb",
            "status": "disabled",
            "enabled": False,
            "base_url": nd_url,
            "timeout_seconds": nd_timeout,
            "latency_ms": 0,
            "error_category": "",
            "message": "NeoDB 已停用（不会发起定时探测）",
        }

    nd = NeoDBClient(base_url=nd_url, timeout=nd_timeout, enabled=True)
    try:
        res = await nd.check_health(force=True, isolated=True)
        return {
            "ok": bool(res.get("ok")),
            "service": "neodb",
            "status": str(res.get("status") or "error"),
            "enabled": True,
            "base_url": nd_url,
            "timeout_seconds": nd_timeout,
            "latency_ms": int(res.get("latency_ms") or 0),
            "error_category": "" if res.get("ok") else str(res.get("status") or "error"),
            "message": str(res.get("reason") or ""),
        }
    finally:
        await nd.close()


def _translate_douban_payload(body: dict[str, Any]) -> dict[str, Any]:
    """将统一服务配置格式（fields + actions）转换为 douban_gateway 原生格式。"""
    fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
    actions = body.get("actions") if isinstance(body.get("actions"), dict) else {}
    out: dict[str, Any] = {}

    # proxy_base
    pb_act = str(actions.get("douban_proxy_base") or "").strip().lower()
    if pb_act == "inherit" or body.get("inherit_proxy_base"):
        out["inherit_proxy_base"] = True
    elif pb_act == "clear":
        out["proxy_base"] = ""
    elif "douban_proxy_base" in fields:
        out["proxy_base"] = fields["douban_proxy_base"]
    elif "douban_proxy_base" in body:
        out["proxy_base"] = body["douban_proxy_base"]
    elif "proxy_base" in body:
        out["proxy_base"] = body["proxy_base"]

    # proxy_token
    pt_act = str(actions.get("douban_proxy_token") or "").strip().lower()
    if pt_act == "inherit" or body.get("inherit_proxy_token"):
        out["inherit_proxy_token"] = True
    elif pt_act == "clear" or body.get("clear_proxy_token"):
        out["clear_proxy_token"] = True
    elif "douban_proxy_token" in fields and str(fields["douban_proxy_token"] or "").strip():
        out["proxy_token"] = fields["douban_proxy_token"]
    elif "douban_proxy_token" in body and str(body["douban_proxy_token"] or "").strip():
        out["proxy_token"] = body["douban_proxy_token"]
    elif "proxy_token" in body and str(body["proxy_token"] or "").strip():
        out["proxy_token"] = body["proxy_token"]

    # cookie
    ck_act = str(actions.get("douban_cookie") or "").strip().lower()
    if ck_act == "inherit" or body.get("inherit_cookie"):
        out["inherit_cookie"] = True
    elif ck_act == "clear" or body.get("clear_cookie"):
        out["clear_cookie"] = True
    elif "douban_cookie" in fields and str(fields["douban_cookie"] or "").strip():
        out["raw_cookie"] = fields["douban_cookie"]
    elif "douban_cookie" in body and str(body["douban_cookie"] or "").strip():
        out["raw_cookie"] = body["douban_cookie"]
    elif "raw_cookie" in body and str(body["raw_cookie"] or "").strip():
        out["raw_cookie"] = body["raw_cookie"]

    # cooldown
    cd_act = str(actions.get("douban_failover_cooldown_seconds") or "").strip().lower()
    if cd_act == "inherit" or body.get("inherit_cooldown"):
        out["inherit_cooldown"] = True
    elif "douban_failover_cooldown_seconds" in fields and fields["douban_failover_cooldown_seconds"] is not None:
        out["failover_cooldown_seconds"] = fields["douban_failover_cooldown_seconds"]
    elif "douban_failover_cooldown_seconds" in body and body["douban_failover_cooldown_seconds"] is not None:
        out["failover_cooldown_seconds"] = body["douban_failover_cooldown_seconds"]
    elif "failover_cooldown_seconds" in body and body["failover_cooldown_seconds"] is not None:
        out["failover_cooldown_seconds"] = body["failover_cooldown_seconds"]

    if "test_query" in body:
        out["test_query"] = body["test_query"]
    return out


async def update_service_config(
    service_id: str,
    payload: dict[str, Any],
    *,
    db: AsyncSession | None = None,
    client_ip: str = "unknown",
) -> dict[str, Any]:
    """保存或回退指定外部服务配置并完成热加载、实际生效值校验与关联缓存失效。"""
    svc = canonical_service_id(service_id)
    body = payload if isinstance(payload, dict) else {}
    is_rollback = str(body.get("action") or "").strip().lower() == "rollback"
    expected_version = body.get("expected_version")
    if expected_version is not None:
        try:
            expected_version = int(expected_version)
        except (TypeError, ValueError) as exc:
            raise ServiceConfigError(400, "INVALID_VERSION", "expected_version 必须为整数") from exc

    # 豆瓣委托原网关文件
    if svc == "douban":
        from app.clients import douban_gateway

        pub_before = douban_gateway.get_public_config()
        old_ver = int(pub_before.get("version") or 0)
        translated = {} if is_rollback else _translate_douban_payload(body)
        try:
            saved = douban_gateway.save_runtime_config(
                translated,
                expected_version=expected_version,
                rollback=is_rollback,
            )
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("VERSION_CONFLICT:"):
                record_config_audit(
                    client_ip=client_ip, target="service:douban", action="rollback" if is_rollback else "update",
                    old_version=old_ver, outcome="conflict", error_code="VERSION_CONFLICT",
                )
                raise ServiceConfigError(409, "VERSION_CONFLICT", msg.split(":", 1)[1].strip()) from exc
            raise ServiceConfigError(500, "FILE_CORRUPT", msg) from exc
        except ValueError as exc:
            raise ServiceConfigError(400, "VALIDATION_ERROR", str(exc)) from exc

        affected = invalidate_service_runtime_caches(["douban"])
        new_ver = int(saved.get("version") or 0)
        record_config_audit(
            client_ip=client_ip,
            target="service:douban",
            action="rollback" if is_rollback else "update",
            changed_fields=sorted(translated.keys()) if not is_rollback else ["rollback"],
            old_version=old_ver,
            new_version=new_ver,
            outcome="ok",
        )
        full_state = await get_services_settings_payload(db)
        return {
            "ok": True,
            "service": "douban",
            "version": new_ver,
            "hot_reloaded": True,
            "reprobe_status": "pending",
            "affected_services": affected,
            "parse_result": saved.get("parse_result"),
            "service_state": full_state["services"]["douban"],
        }

    # CD2 / MoviePilot / TMDB / NeoDB -> service_overrides.json
    settings = get_settings()
    ov_path = service_overrides_path(settings.data_dir)

    async def _commit_locked() -> tuple[int, int, list[str], bool]:
        with cross_process_file_lock(ov_path):
            cur_settings = get_settings()
            base_settings = get_base_settings()
            doc, doc_err = _load_overrides_doc_checked(ov_path)
            if doc_err:
                raise ServiceConfigError(500, "FILE_CORRUPT", f"{doc_err}，禁止当作空配置覆盖")

            cur_ver = int(doc.get("version") or 0)
            if expected_version is not None and cur_ver != expected_version:
                raise ServiceConfigError(
                    409,
                    "VERSION_CONFLICT",
                    f"服务配置已被其他窗口更新为 v{cur_ver}，已保留你的草稿，请先核对最新配置后再提交",
                    extra={"current_version": cur_ver},
                )

            cur_overrides = dict(doc.get("overrides") or {})
            prev_map = dict(doc.get("previous_by_service") or {})
            svc_fields = SERVICE_FIELD_MAP[svc]

            # 保存本次操作前该服务的覆盖切片（区分显式存在与继承缺省）
            prev_slice: dict[str, Any] = {
                "present": {f: cur_overrides[f] for f in svc_fields if f in cur_overrides},
            }

            if is_rollback:
                if svc not in prev_map or not isinstance(prev_map.get(svc), dict):
                    raise ServiceConfigError(400, "NO_PREVIOUS_VERSION", f"服务 {svc} 当前没有可恢复的上一版记录")
                target_present = prev_map[svc].get("present")
                if not isinstance(target_present, dict):
                    target_present = {}
                next_overrides = dict(cur_overrides)
                for f in svc_fields:
                    if f in target_present:
                        next_overrides[f] = target_present[f]
                    else:
                        next_overrides.pop(f, None)
                candidate_effective = {
                    f: next_overrides[f] if f in next_overrides else getattr(base_settings, f)
                    for f in svc_fields
                }
                changed_field_names = list(svc_fields)
            else:
                candidate_effective, field_modes, override_ops = _parse_service_payload(
                    svc,
                    body,
                    effective_settings=cur_settings,
                    base_settings=base_settings,
                    current_overrides=cur_overrides,
                )
                next_overrides = dict(cur_overrides)
                changed_field_names = []
                for f, op_val in override_ops.items():
                    changed_field_names.append(f)
                    if op_val is None:
                        next_overrides.pop(f, None)
                    else:
                        next_overrides[f] = op_val

            # 检查是否触发 CD2 / MP 实际地址变更
            url_field = "cd2_url" if svc == "cd2" else ("mp_url" if svc == "moviepilot" else "")
            url_actually_changed = False
            if url_field:
                old_norm_url = normalize_comparable_url(getattr(cur_settings, url_field, ""))
                new_norm_url = normalize_comparable_url(candidate_effective.get(url_field, ""))
                url_actually_changed = old_norm_url != new_norm_url

            if url_actually_changed:
                running, running_ids = await has_running_inspection_tasks(db)
                if running:
                    raise ServiceConfigError(
                        409,
                        "TASKS_RUNNING",
                        "有任务正在运行，请等待任务结束后再修改地址",
                        extra={"running_task_ids": running_ids},
                    )

            # 预校验完整候选配置
            try:
                candidate_settings = base_settings.model_copy(update=next_overrides)
            except Exception as exc:
                raise ServiceConfigError(400, "INVALID_CANDIDATE_CONFIG", f"候选配置校验失败 ({type(exc).__name__})") from exc

            new_ver = cur_ver + 1
            prev_map[svc] = prev_slice
            next_doc = {
                "version": new_ver,
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "overrides": next_overrides,
                "previous_by_service": prev_map,
            }

            existed_before = ov_path.exists()
            prev_raw_text = ov_path.read_text(encoding="utf-8") if existed_before else None

            try:
                atomic_write_json(ov_path, next_doc)
                get_settings.cache_clear()
                reloaded = get_settings()
                # 严格核对实际生效值是否与候选配置完全一致（含显式清空 "" 与 False）
                for f in svc_fields:
                    expected_v = getattr(candidate_settings, f)
                    actual_v = getattr(reloaded, f)
                    if actual_v != expected_v:
                        raise RuntimeError(f"热加载核验不一致: 字段 {f} 未生效")
            except Exception as exc:
                # 写入或重载失败：严格回滚原文件并重建缓存
                try:
                    if existed_before and prev_raw_text is not None:
                        atomic_write_text(ov_path, prev_raw_text)
                    elif ov_path.exists():
                        ov_path.unlink()
                except Exception:
                    pass
                get_settings.cache_clear()
                get_settings()
                if isinstance(exc, ServiceConfigError):
                    raise
                raise ServiceConfigError(
                    500,
                    "RELOAD_FAILED",
                    f"保存或热加载失败，已自动恢复原配置 ({type(exc).__name__})",
                ) from exc

            return cur_ver, new_ver, changed_field_names, url_actually_changed

    # CD2 / MP 变更须与任务启动共用临界区，避免检查与写盘间隙新任务启动
    try:
        if svc in ("cd2", "moviepilot"):
            async with TASK_CONFIG_CRITICAL_LOCK:
                old_ver, new_ver, changed_fields, url_changed = await _commit_locked()
        else:
            old_ver, new_ver, changed_fields, url_changed = await _commit_locked()
    except ServiceConfigError as exc:
        record_config_audit(
            client_ip=client_ip,
            target=f"service:{svc}",
            action="rollback" if is_rollback else "update",
            outcome="blocked",
            error_code=exc.code,
        )
        raise

    affected = invalidate_service_runtime_caches(
        [svc],
        mp_url_changed=(svc == "moviepilot" and url_changed),
    )
    record_config_audit(
        client_ip=client_ip,
        target=f"service:{svc}",
        action="rollback" if is_rollback else "update",
        changed_fields=changed_fields,
        old_version=old_ver,
        new_version=new_ver,
        outcome="ok",
    )

    full_state = await get_services_settings_payload(db)
    return {
        "ok": True,
        "service": svc,
        "version": new_ver,
        "hot_reloaded": True,
        "url_changed": url_changed,
        "reprobe_status": "pending",
        "affected_services": affected,
        "service_state": full_state["services"][svc],
    }
