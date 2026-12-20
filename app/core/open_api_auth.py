"""开放 API (/api/open/v1) 鉴权、授权、限流与敏感信息擦洗底座。

核心职责：
1. Fail-Closed 路由级认证：支持 X-API-Key 与 Authorization: Bearer，仅比对 SHA-256 哈希（常量时间）。
2. 细粒度 Scope 校验（read:all / pt:search / issue:submit）与可选 CIDR 来源白名单。
3. 按 Key 分桶限流（常规读 QPS 与 PT 实时回源每分钟配额）。
4. 内部 /api/* 严格隔离辅助校验（防止未设置 MF_AUTH_TOKEN 时绕过开放网关直连内部接口）。
5. URL 与错误提示敏感参数擦洗（passkey / downhash / apikey / token / sign / rsskey 等）。
"""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import math
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

VALID_OPEN_SCOPES = frozenset({"read:all", "pt:search", "issue:submit"})

_SENSITIVE_QUERY_KEYS = frozenset({
    "passkey",
    "downhash",
    "apikey",
    "api_key",
    "token",
    "access_token",
    "auth",
    "auth_token",
    "sign",
    "signature",
    "rsskey",
    "secret",
    "cookie",
    "uid_key",
})

_SENSITIVE_PARAM_RE = re.compile(
    r"(?i)\b(passkey|downhash|apikey|api_key|access_token|auth_token|token|auth|sign|signature|rsskey|secret|cookie)=([^&\s\"'<>]+)"
)
_BEARER_INLINE_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-~+/]+=*")

_FORBIDDEN_DICT_KEYS = frozenset({
    "cd2_token",
    "mp_token",
    "auth_token",
    "tmdb_api_key",
    "douban_cookie",
    "douban_proxy_token",
    "webhook_secret",
    "cookie",
    "cookies",
    "passkey",
    "apikey",
    "api_key",
    "rss",
    "rss_url",
    "enclosure",
    "download_url",
    "ua",
    "user_agent",
    "proxy",
})


class OpenApiError(Exception):
    """开放 API 标准业务/鉴权异常，由 open_v1 子应用统一渲染为 error-meta 信封。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: list[dict[str, str]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = scrub_sensitive_text(str(message))
        self.details = details or []
        self.headers = headers or {}


@dataclass(frozen=True)
class OpenApiKeyPrincipal:
    """已通过验证的外部系统调用方身份上下文。"""

    key_id: str
    key_sha256: str
    scopes: frozenset[str]
    enabled: bool = True
    expires_at: datetime | None = None
    allowed_cidrs: tuple[str, ...] = ()
    read_qps: int = 20
    pt_live_per_minute: int = 10
    webhook_url: str | None = None
    webhook_secret: str | None = None
    name: str = ""
    source: str = "env"  # env | file
    created_at: str | None = None
    created_request_id: str | None = None


def scrub_sensitive_text(text: str | None) -> str:
    """擦洗错误消息或任意文本中可能携带的 URL 敏感查询参数与 Bearer Token。"""
    if not text:
        return ""
    cleaned = _SENSITIVE_PARAM_RE.sub(r"\1=***", str(text))
    cleaned = _BEARER_INLINE_RE.sub(r"\1***", cleaned)
    return cleaned


def sanitize_public_url(raw_url: str | None, *, strip_all_query: bool = False) -> str | None:
    """清洗对外输出的 URL：剥离账号密码与敏感 query 参数，仅保留 http/https 链接。"""
    val = str(raw_url or "").strip()
    if not val:
        return None
    try:
        parts = urlsplit(val)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return None
        # 剥离 user:pass@host
        host_port = parts.hostname or ""
        if not host_port:
            return None
        if ":" in host_port and not host_port.startswith("["):
            host_port = f"[{host_port}]"
        if parts.port:
            host_port = f"{host_port}:{parts.port}"
        if strip_all_query or not parts.query:
            safe_query = ""
        else:
            kept: list[tuple[str, str]] = []
            for k, v in parse_qsl(parts.query, keep_blank_values=True):
                if k.strip().lower() in _SENSITIVE_QUERY_KEYS:
                    continue
                kept.append((k, scrub_sensitive_text(v)))
            safe_query = urlencode(kept)
        return urlunsplit((parts.scheme.lower(), host_port, parts.path, safe_query, ""))
    except Exception:
        return None


def scrub_nested_mapping(obj: Any, _depth: int = 0) -> Any:
    """对半结构化字典（如 SeasonRecord.evidence / summary）执行深度敏感键剥离与文本参数擦洗。"""
    if _depth > 12:
        return None
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.strip().lower() in _FORBIDDEN_DICT_KEYS:
                continue
            out[ks] = scrub_nested_mapping(v, _depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub_nested_mapping(item, _depth + 1) for item in obj]
    if isinstance(obj, str):
        return scrub_sensitive_text(obj)
    return obj


def _parse_iso_datetime(val: Any) -> datetime | None:
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _parse_key_entry(
    entry: dict[str, Any],
    idx: int,
    *,
    source: str = "env",
) -> OpenApiKeyPrincipal | None:
    if not isinstance(entry, dict):
        return None
    key_id = str(entry.get("key_id") or f"key_{idx}").strip()
    sha = str(entry.get("key_sha256") or "").strip().lower()
    raw_key = str(entry.get("key") or "").strip()
    if not sha and raw_key:
        # 仅允许内存即时哈希转换，绝不落盘明文
        sha = hashlib.sha256(raw_key.encode("utf-8")).hexdigest().lower()
    if not sha or len(sha) != 64:
        return None
    raw_scopes = entry.get("scopes") or []
    if isinstance(raw_scopes, str):
        raw_scopes = [s.strip() for s in raw_scopes.split(",") if s.strip()]
    scopes = frozenset(str(s).strip() for s in raw_scopes if str(s).strip() in VALID_OPEN_SCOPES)
    enabled = bool(entry.get("enabled", True))
    expires_at = _parse_iso_datetime(entry.get("expires_at"))
    raw_cidrs = entry.get("allowed_cidrs") or []
    if isinstance(raw_cidrs, str):
        raw_cidrs = [c.strip() for c in raw_cidrs.split(",") if c.strip()]
    allowed_cidrs = tuple(str(c).strip() for c in raw_cidrs if str(c).strip())
    rl = entry.get("rate_limit") if isinstance(entry.get("rate_limit"), dict) else {}
    try:
        read_qps = max(1, int(rl.get("read_qps", entry.get("read_qps", 20))))
    except (TypeError, ValueError):
        read_qps = 20
    try:
        pt_live = max(1, int(rl.get("pt_live_per_minute", entry.get("pt_live_per_minute", 10))))
    except (TypeError, ValueError):
        pt_live = 10

    webhook_url = str(entry.get("webhook_url") or "").strip() or None
    if webhook_url:
        try:
            wp = urlsplit(webhook_url)
            if wp.scheme.lower() not in ("http", "https") or not wp.netloc or wp.username is not None or wp.password is not None or "@" in wp.netloc:
                webhook_url = None
        except Exception:
            webhook_url = None
    webhook_secret = str(entry.get("webhook_secret") or "").strip() or None
    name = str(entry.get("name") or key_id).strip()
    created_at = str(entry.get("created_at") or "").strip() or None
    created_request_id = str(entry.get("created_request_id") or "").strip() or None

    return OpenApiKeyPrincipal(
        key_id=key_id,
        key_sha256=sha,
        scopes=scopes,
        enabled=enabled,
        expires_at=expires_at,
        allowed_cidrs=allowed_cidrs,
        read_qps=read_qps,
        pt_live_per_minute=pt_live,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        name=name,
        source=source,
        created_at=created_at,
        created_request_id=created_request_id,
    )


def get_open_api_keys_file_path(settings: Settings | None = None) -> Path:
    """解析开放 API Key 文件路径：优先显式 MF_OPEN_API_KEYS_FILE，默认 ${MF_DATA_DIR}/open_api_keys.json。"""
    cfg = settings or get_settings()
    keys_file_cfg = str(getattr(cfg, "open_api_keys_file", "") or "").strip()
    return Path(keys_file_cfg) if keys_file_cfg else (Path(cfg.data_dir) / "open_api_keys.json")


def inspect_open_api_keys_sources(settings: Settings | None = None) -> dict[str, Any]:
    """分别解析环境变量与文件来源的 Key 记录，标注遮蔽冲突与配置异常（供管理页与状态面板共用）。"""
    cfg = settings or get_settings()
    env_raw_entries: list[dict[str, Any]] = []
    env_error: str | None = None
    env_text = str(getattr(cfg, "open_api_keys", "") or "").strip()
    if env_text:
        try:
            parsed = json.loads(env_text)
            if isinstance(parsed, list):
                env_raw_entries = [x for x in parsed if isinstance(x, dict)]
            elif isinstance(parsed, dict) and isinstance(parsed.get("keys"), list):
                env_raw_entries = [x for x in parsed["keys"] if isinstance(x, dict)]
            else:
                env_error = "MF_OPEN_API_KEYS 格式无效（须为 JSON 数组或包含 keys 数组的对象）"
        except Exception as exc:
            env_error = f"MF_OPEN_API_KEYS 解析失败 ({type(exc).__name__})"

    keys_path = get_open_api_keys_file_path(cfg)
    file_raw_entries: list[dict[str, Any]] = []
    file_format = "missing"
    file_root_obj: dict[str, Any] | None = None
    file_error: str | None = None
    file_version = "rev_0"
    if keys_path.exists():
        if not keys_path.is_file():
            file_error = "指定的 open_api_keys 文件路径不是普通文件"
        else:
            try:
                raw_bytes = keys_path.read_bytes()
                file_version = f"rev_{hashlib.sha256(raw_bytes).hexdigest()[:12]}"
                parsed_file = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(parsed_file, list):
                    file_format = "array"
                    file_raw_entries = [x for x in parsed_file if isinstance(x, dict)]
                elif isinstance(parsed_file, dict) and isinstance(parsed_file.get("keys"), list):
                    file_format = "object"
                    file_root_obj = parsed_file
                    file_raw_entries = [x for x in parsed_file["keys"] if isinstance(x, dict)]
                else:
                    file_error = "open_api_keys 文件结构无效（须为数组或包含 keys 数组的对象）"
            except Exception as exc:
                file_error = f"open_api_keys 文件读取或解析失败 ({type(exc).__name__})"

    # 按原有合并顺序分配存量缺省 key_id，记录遮蔽关系
    env_principals: list[OpenApiKeyPrincipal] = []
    file_items: list[dict[str, Any]] = []
    merged_effective: list[OpenApiKeyPrincipal] = []
    seen_env_ids: set[str] = set()
    seen_all_ids: set[str] = set()
    global_idx = 0

    for entry in env_raw_entries:
        global_idx += 1
        p = _parse_key_entry(entry, global_idx, source="env")
        if p is None:
            continue
        if p.key_id not in seen_all_ids:
            seen_all_ids.add(p.key_id)
            seen_env_ids.add(p.key_id)
            env_principals.append(p)
            merged_effective.append(p)

    for file_idx, entry in enumerate(file_raw_entries):
        global_idx += 1
        effective_id = str(entry.get("key_id") or f"key_{global_idx}").strip()
        p = _parse_key_entry(entry, global_idx, source="file")
        shadowed_by_env = effective_id in seen_env_ids
        duplicate_in_file = (not shadowed_by_env) and (effective_id in seen_all_ids)
        if p is not None and not shadowed_by_env and not duplicate_in_file:
            seen_all_ids.add(p.key_id)
            merged_effective.append(p)
        file_items.append({
            "file_index": file_idx,
            "raw_entry": entry,
            "effective_key_id": effective_id,
            "has_explicit_key_id": bool(str(entry.get("key_id") or "").strip()),
            "principal": p,
            "shadowed": shadowed_by_env,
            "duplicate_in_file": duplicate_in_file,
        })

    return {
        "keys_path": keys_path,
        "file_format": file_format,
        "file_root_obj": file_root_obj,
        "file_version": file_version,
        "file_error": file_error,
        "env_error": env_error,
        "env_principals": env_principals,
        "file_items": file_items,
        "effective_principals": merged_effective,
    }


def load_open_api_keys(settings: Settings | None = None) -> list[OpenApiKeyPrincipal]:
    """从 MF_OPEN_API_KEYS 环境变量与 open_api_keys.json 加载全部已配置 Key（环境变量优先）。"""
    info = inspect_open_api_keys_sources(settings)
    return list(info["effective_principals"])


def has_configured_open_api_keys(settings: Settings | None = None) -> bool:
    """判断当前实例是否已配置至少一把启用的 Open API Key。"""
    return any(p.enabled for p in load_open_api_keys(settings))


def get_Key_by_id(
    key_id: str,
    settings: Settings | None = None,
    *,
    check_expiry: bool = False,
) -> OpenApiKeyPrincipal | None:
    now_utc = datetime.now(timezone.utc) if check_expiry else None
    for p in load_open_api_keys(settings):
        if p.key_id == key_id and p.enabled:
            if check_expiry and p.expires_at is not None and now_utc is not None and now_utc >= p.expires_at:
                return None
            return p
    return None


# ── 分桶滑动窗口限流器 ────────────────────────────────────────

_READ_WINDOWS: dict[str, collections.deque[float]] = {}
_PT_LIVE_WINDOWS: dict[str, collections.deque[float]] = {}


def reset_open_api_rate_limits() -> None:
    """清空内存限流计数（供离线单元测试重置状态）。"""
    _READ_WINDOWS.clear()
    _PT_LIVE_WINDOWS.clear()


def enforce_general_rate_limit(principal: OpenApiKeyPrincipal) -> None:
    """检查常规请求 QPS 配额（1 秒滑动窗口）。"""
    now = time.monotonic()
    dq = _READ_WINDOWS.setdefault(principal.key_id, collections.deque())
    while dq and now - dq[0] >= 1.0:
        dq.popleft()
    if len(dq) >= principal.read_qps:
        raise OpenApiError(
            429,
            "RATE_LIMITED",
            f"请求速率超出限制（上限 {principal.read_qps} QPS）",
            headers={"Retry-After": "1"},
        )
    dq.append(now)


def enforce_pt_live_rate_limit(principal: OpenApiKeyPrincipal) -> None:
    """检查 PT 站点实时回源检索每分钟配额（60 秒滑动窗口；命中本地缓存或快照翻页不扣减）。"""
    now = time.monotonic()
    dq = _PT_LIVE_WINDOWS.setdefault(principal.key_id, collections.deque())
    while dq and now - dq[0] >= 60.0:
        dq.popleft()
    if len(dq) >= principal.pt_live_per_minute:
        retry_after = max(1, math.ceil(60.0 - (now - dq[0])))
        raise OpenApiError(
            429,
            "RATE_LIMITED",
            f"PT 站点实时检索频率超出配额（上限 {principal.pt_live_per_minute} 次/分钟）",
            headers={"Retry-After": str(retry_after)},
        )
    dq.append(now)


# ── IP / CIDR 校验 ────────────────────────────────────────────

def _extract_client_host(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host).strip()
    return ""


def _ip_in_cidrs(host: str, cidrs: tuple[str, ...] | list[str], *, allow_test_hosts: bool = False) -> bool:
    if not host:
        return False
    norm_host = host.strip().lower()
    if allow_test_hosts and norm_host in ("testclient", "localhost", "fixture"):
        return True
    if norm_host == "localhost":
        norm_host = "127.0.0.1"
    try:
        ip_obj = ipaddress.ip_address(norm_host)
    except ValueError:
        return False
    for cidr in cidrs:
        c_str = str(cidr or "").strip()
        if not c_str:
            continue
        try:
            net = ipaddress.ip_network(c_str, strict=False)
            if ip_obj in net:
                return True
        except ValueError:
            continue
    return False


def parse_internal_admin_cidrs(settings: Settings | None = None) -> list[str]:
    cfg = settings or get_settings()
    raw_cidrs = [
        c.strip()
        for c in str(getattr(cfg, "internal_admin_cidrs", "127.0.0.1/32,::1/128") or "").split(",")
        if c.strip()
    ]
    return raw_cidrs or ["127.0.0.1/32", "::1/128"]


def evaluate_internal_admin_access(
    request: Request,
    settings: Settings | None = None,
    *,
    principals: list[OpenApiKeyPrincipal] | None = None,
) -> dict[str, Any]:
    """基于服务端真实 request.client.host 评估首把开放 Key 启用后的内部管理可达性与自锁风险。"""
    cfg = settings or get_settings()
    host = _extract_client_host(request)
    auth_token_configured = bool(getattr(cfg, "auth_token", None))
    strict_isolation = bool(getattr(cfg, "open_api_strict_isolation", True))
    admin_cidrs = parse_internal_admin_cidrs(cfg)
    client_in_cidrs = _ip_in_cidrs(host, admin_cidrs, allow_test_hosts=True) if host else False
    eff_principals = principals if principals is not None else load_open_api_keys(cfg)
    enabled_count = sum(1 for p in eff_principals if p.enabled)

    suggested_cidr = ""
    if host:
        try:
            ip_obj = ipaddress.ip_address(host.strip())
            suggested_cidr = f"{ip_obj.compressed}/128" if ip_obj.version == 6 else f"{ip_obj.compressed}/32"
        except ValueError:
            suggested_cidr = ""

    would_lockout = (
        not auth_token_configured
        and strict_isolation
        and enabled_count == 0
        and not client_in_cidrs
    )
    if would_lockout:
        if suggested_cidr:
            warning_msg = (
                f"当前来源 {host} 不在管理白名单内。启用后将无法访问系统配置，本次未保存。"
                f"请先让部署方将 {suggested_cidr} 加入 MF_INTERNAL_ADMIN_CIDRS 并使其生效，或从已授权地址操作。"
            )
        else:
            warning_msg = (
                f"当前来源 {host or '未知地址'} 无法确认是否在管理白名单内。启用后将无法访问系统配置，本次未保存。"
                "请先确认部署方的 MF_INTERNAL_ADMIN_CIDRS 配置或配置 MF_AUTH_TOKEN，或从已授权地址操作。"
            )
    else:
        warning_msg = ""

    return {
        "client_ip": host,
        "auth_token_configured": auth_token_configured,
        "strict_isolation": strict_isolation,
        "internal_admin_cidrs": admin_cidrs,
        "client_in_admin_cidrs": client_in_cidrs,
        "enabled_key_count": enabled_count,
        "would_lockout_on_first_enable": would_lockout,
        "suggested_cidr": suggested_cidr,
        "warning_message": warning_msg,
    }


def is_internal_request_allowed(request: Request, settings: Settings | None = None) -> bool:
    """当开启 Open API 且未配置全局 MF_AUTH_TOKEN 时，校验内部 /api/* 是否允许该来源访问。"""
    cfg = settings or get_settings()
    if not getattr(cfg, "open_api_strict_isolation", True):
        return True
    if not has_configured_open_api_keys(cfg):
        return True
    raw_cidrs = parse_internal_admin_cidrs(cfg)
    host = _extract_client_host(request)
    return _ip_in_cidrs(host, raw_cidrs, allow_test_hosts=True)


# ── FastAPI OpenAPI 3.1 Security Schemes 与依赖工厂 ───────────

api_key_header_scheme = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ApiKeyHeader",
    description="外部系统专属 API Key（推荐）",
    auto_error=False,
)

bearer_auth_scheme = HTTPBearer(
    scheme_name="BearerAuth",
    bearerFormat="APIKey",
    description="与 X-API-Key 等价的 Authorization: Bearer <api_key> 认证头",
    auto_error=False,
)


def authenticate_open_request(
    request: Request,
    x_api_key: str | None,
    bearer: HTTPAuthorizationCredentials | None,
) -> OpenApiKeyPrincipal:
    """执行 Fail-Closed API Key 验证、过期检查、IP 白名单检查与基础 QPS 限流。"""
    settings = get_settings()
    principals = [p for p in load_open_api_keys(settings) if p.enabled]
    if not principals:
        raise OpenApiError(
            503,
            "OPEN_API_DISABLED",
            "开放 API 尚未启用（未配置有效的 MF_OPEN_API_KEYS）",
        )

    candidate_secret = (x_api_key or "").strip()
    if not candidate_secret and bearer and str(bearer.scheme or "").lower() == "bearer":
        candidate_secret = (bearer.credentials or "").strip()
    if not candidate_secret:
        raise OpenApiError(
            401,
            "UNAUTHORIZED",
            "未提供有效的开放 API 凭证（请通过 X-API-Key 或 Authorization: Bearer 传递）",
        )

    cand_sha = hashlib.sha256(candidate_secret.encode("utf-8")).hexdigest().lower()
    matched: OpenApiKeyPrincipal | None = None
    for p in principals:
        if hmac.compare_digest(cand_sha, p.key_sha256):
            matched = p
            break

    if matched is None:
        raise OpenApiError(401, "UNAUTHORIZED", "API Key 无效或已停用")

    now_utc = datetime.now(timezone.utc)
    if matched.expires_at is not None and now_utc >= matched.expires_at:
        raise OpenApiError(401, "UNAUTHORIZED", "API Key 已过期")

    if matched.allowed_cidrs:
        client_host = _extract_client_host(request)
        if not _ip_in_cidrs(client_host, matched.allowed_cidrs, allow_test_hosts=False):
            raise OpenApiError(
                403,
                "FORBIDDEN_SCOPE",
                f"当前来源地址 ({client_host or 'unknown'}) 不在该 API Key 允许的 IP 白名单内",
            )

    enforce_general_rate_limit(matched)
    request.state.open_api_principal = matched
    return matched


def require_open_scopes(*any_of_scopes: str):
    """生成校验指定 Scope（满足其一即可；不传则仅要求合法 Key）的 FastAPI 依赖。"""
    required_set = frozenset(s for s in any_of_scopes if s)

    async def _dependency(
        request: Request,
        x_api_key: str | None = Depends(api_key_header_scheme),
        bearer: HTTPAuthorizationCredentials | None = Depends(bearer_auth_scheme),
    ) -> OpenApiKeyPrincipal:
        principal = authenticate_open_request(request, x_api_key, bearer)
        if required_set and not (principal.scopes & required_set):
            needed = " | ".join(sorted(required_set))
            raise OpenApiError(
                403,
                "FORBIDDEN_SCOPE",
                f"当前 API Key ({principal.key_id}) 缺少访问该接口所需的权限 Scope: {needed}",
            )
        return principal

    return _dependency
