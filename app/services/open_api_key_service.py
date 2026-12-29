"""开放 API Key 可视化管理服务（复用现有 JSON 文件、原子并发安全与脱敏展示）。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets
from typing import Any

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.open_api_auth import (
    DEFAULT_ISSUE_RULES_VERSION,
    OpenIssuePolicy,
    VALID_ISSUE_POLICY_MODES,
    VALID_ISSUE_STORAGE_ZONES,
    VALID_OPEN_SCOPES,
    evaluate_internal_admin_access,
    get_open_api_keys_file_path,
    inspect_open_api_keys_sources,
)
from app.core.directory_governance import normalize_dir_path
from app.core.runtime_locks import (
    atomic_write_json,
    cross_process_file_lock,
    mask_url_for_display,
    normalize_comparable_url,
    record_config_audit,
    validate_http_url,
)
from app.models.external_issue import ExternalDirectoryIssue, OpenPtSearchJob

# 进程内已删 Key ID 记录（辅以对象文件元数据，确保旧 ID 永不复用于新建条目）
_RECENTLY_DELETED_KEY_IDS: set[str] = set()

SCOPE_DESCRIPTIONS: dict[str, str] = {
    "read:all": "读取概览、任务、剧季、目录及其他允许读取的数据，范围较广。",
    "pt:search": "PT 站点、资源搜索、批量检索及相关结果。",
    "issue:submit": "外部异常提单与获准的结果查询，不开放内部处置。",
}


class OpenKeyAdminError(Exception):
    """开放 API Key 管理操作结构化异常。"""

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


def _check_file_writable(keys_path: Path) -> tuple[bool, str]:
    try:
        if keys_path.exists():
            if not keys_path.is_file():
                return False, "配置路径不是常规文件"
            if not os.access(keys_path, os.W_OK):
                return False, "文件当前不可写（权限不足）"
            if not os.access(keys_path.parent, os.W_OK):
                return False, "文件所在目录不可写，无法执行原子替换"
            return True, ""
        parent = keys_path.parent
        probe = parent
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if not probe.exists() or not os.access(probe, os.W_OK):
            return False, "目标目录不可写，无法创建 open_api_keys.json"
        return True, ""
    except OSError as exc:
        return False, f"文件可写性检测失败 ({type(exc).__name__})"


def _parse_and_validate_scopes(raw_scopes: Any) -> list[str]:
    if isinstance(raw_scopes, str):
        items = [s.strip() for s in raw_scopes.split(",") if s.strip()]
    elif isinstance(raw_scopes, (list, tuple, set)):
        items = [str(s).strip() for s in raw_scopes if str(s).strip()]
    else:
        items = []
    if not items:
        raise OpenKeyAdminError(400, "SCOPES_REQUIRED", "请至少选择一个权限域 (scopes)")
    invalid = [s for s in items if s not in VALID_OPEN_SCOPES]
    if invalid:
        raise OpenKeyAdminError(400, "INVALID_SCOPE", f"包含无效的权限域: {', '.join(invalid)}")
    ordered = []
    for s in ("read:all", "pt:search", "issue:submit"):
        if s in items:
            ordered.append(s)
    return ordered


def _parse_and_validate_cidrs(raw_cidrs: Any) -> list[str]:
    if raw_cidrs is None or raw_cidrs == "":
        return []
    if isinstance(raw_cidrs, str):
        items = [c.strip() for c in raw_cidrs.replace("\n", ",").split(",") if c.strip()]
    elif isinstance(raw_cidrs, (list, tuple)):
        items = [str(c).strip() for c in raw_cidrs if str(c).strip()]
    else:
        raise OpenKeyAdminError(400, "INVALID_CIDRS", "allowed_cidrs 格式无效")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        try:
            net = ipaddress.ip_network(raw, strict=False)
            norm = str(net)
        except ValueError as exc:
            raise OpenKeyAdminError(400, "INVALID_CIDR", f"网段或 IP 格式无效: {raw}") from exc
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _parse_and_validate_expires_at(raw_val: Any) -> str | None:
    text = str(raw_val or "").strip()
    if not text:
        return None
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise OpenKeyAdminError(400, "INVALID_EXPIRES_AT", "到期时间格式无效，须为带时区的 ISO-8601 时间") from exc
    if dt.tzinfo is None:
        raise OpenKeyAdminError(400, "MISSING_TIMEZONE", "到期时间必须包含明确时区（如 +08:00 或 Z）")
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc <= datetime.now(timezone.utc):
        raise OpenKeyAdminError(400, "EXPIRES_IN_PAST", "到期时间必须晚于当前时间")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_and_validate_rate_limit(raw_rl: Any) -> dict[str, int]:
    rl = raw_rl if isinstance(raw_rl, dict) else {}
    try:
        read_qps = int(rl.get("read_qps", 20))
        pt_live = int(rl.get("pt_live_per_minute", 10))
    except (TypeError, ValueError) as exc:
        raise OpenKeyAdminError(400, "INVALID_RATE_LIMIT", "限流配额必须为整数") from exc
    if not (1 <= read_qps <= 1000):
        raise OpenKeyAdminError(400, "INVALID_RATE_LIMIT", "常规请求速率 read_qps 须在 1–1000 之间")
    if not (1 <= pt_live <= 600):
        raise OpenKeyAdminError(400, "INVALID_RATE_LIMIT", "PT 实时请求配额 pt_live_per_minute 须在 1–600 之间")
    return {"read_qps": read_qps, "pt_live_per_minute": pt_live}


def _parse_and_validate_issue_policy(raw_policy: Any, *, scopes: list[str] | None = None) -> dict[str, Any] | None:
    """校验并规范化开放 API Key 绑定的异常工单处理策略（整剧模式须显式绑定受管前缀与存储域）。"""
    if raw_policy is None:
        return None
    if not isinstance(raw_policy, dict):
        raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "issue_policy 必须为对象结构")

    mode = str(raw_policy.get("mode") or "legacy").strip()
    if mode not in VALID_ISSUE_POLICY_MODES:
        raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", f"无效的工单处理模式: {mode}")

    if mode != "legacy" and scopes is not None and "issue:submit" not in scopes:
        raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "启用整剧核查模式要求 Key 具备 issue:submit 权限")

    settings = get_settings()
    src_root = normalize_dir_path(settings.source_root) if settings.source_root else ""
    arc_root = normalize_dir_path(settings.archive_root) if settings.archive_root else ""
    managed_roots = [r for r in (src_root, arc_root) if r and r != "/"]

    raw_prefixes = raw_policy.get("allowed_prefixes")
    if raw_prefixes is None or raw_prefixes == "":
        prefix_list: list[str] = []
    elif isinstance(raw_prefixes, str):
        prefix_list = [p.strip() for p in raw_prefixes.replace("\n", ",").split(",") if p.strip()]
    elif isinstance(raw_prefixes, (list, tuple)):
        prefix_list = [str(p).strip() for p in raw_prefixes if str(p).strip()]
    else:
        raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "allowed_prefixes 格式无效")

    cleaned_prefixes: list[str] = []
    for raw_p in prefix_list:
        if "\\" in raw_p or any(ord(c) < 32 for c in raw_p) or not raw_p.startswith("/"):
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", f"目录前缀必须是以 '/' 开头的绝对路径: {raw_p}")
        segs = [s for s in raw_p.split("/") if s]
        if any(s in (".", "..") for s in segs):
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", f"目录前缀禁止包含 '.' 或 '..' 穿越片段: {raw_p}")
        norm_p = normalize_dir_path(raw_p)
        if not norm_p or norm_p == "/":
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "目录前缀不能为根路径 '/'")
        if managed_roots and not any(norm_p == r or norm_p.startswith(r + "/") for r in managed_roots):
            raise OpenKeyAdminError(
                400,
                "INVALID_ISSUE_POLICY",
                f"目录前缀 ({norm_p}) 不在 MediaFlow 受管 source_root 或 archive_root 范围内",
            )
        if norm_p not in cleaned_prefixes:
            cleaned_prefixes.append(norm_p)

    raw_zones = raw_policy.get("allowed_zones")
    if raw_zones is None:
        cleaned_zones = ["source_root", "archive_root"]
    else:
        if isinstance(raw_zones, str):
            z_items = [z.strip() for z in raw_zones.split(",") if z.strip()]
        elif isinstance(raw_zones, (list, tuple)):
            z_items = [str(z).strip() for z in raw_zones if str(z).strip()]
        else:
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "allowed_zones 格式无效")
        invalid_z = [z for z in z_items if z not in VALID_ISSUE_STORAGE_ZONES]
        if invalid_z:
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", f"包含无效的存储域: {', '.join(invalid_z)}")
        cleaned_zones = [z for z in ("source_root", "archive_root") if z in z_items]

    if mode != "legacy":
        if not cleaned_prefixes:
            raise OpenKeyAdminError(400, "ISSUE_POLICY_PREFIX_REQUIRED", "启用整剧模式前须至少绑定 1 条允许核查的 TV 目录前缀")
        if not cleaned_zones:
            raise OpenKeyAdminError(400, "ISSUE_POLICY_ZONE_REQUIRED", "启用整剧模式前须至少允许 1 个受管存储域")

    rules_version = str(raw_policy.get("rules_version") or DEFAULT_ISSUE_RULES_VERSION).strip()[:64] or DEFAULT_ISSUE_RULES_VERSION
    mp_storage = str(raw_policy.get("mp_storage") or "local").strip()[:64] or "local"

    raw_map = raw_policy.get("mp_path_prefix_map")
    cleaned_map: dict[str, str] = {}
    if raw_map is not None:
        if not isinstance(raw_map, dict):
            raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "mp_path_prefix_map 必须为键值对象")
        for k, v in raw_map.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if not ks or not vs or "\\" in ks or "\\" in vs or not ks.startswith("/") or not vs.startswith("/"):
                raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "MP 路径前缀映射键值须为 '/' 开头的绝对路径")
            if any(seg in (".", "..") for seg in ks.split("/") + vs.split("/")):
                raise OpenKeyAdminError(400, "INVALID_ISSUE_POLICY", "MP 路径前缀映射禁止包含 '.' 或 '..'")
            cleaned_map[normalize_dir_path(ks)] = normalize_dir_path(vs)

    return {
        "mode": mode,
        "allowed_prefixes": cleaned_prefixes,
        "allowed_zones": cleaned_zones,
        "rules_version": rules_version,
        "auto_preserve_video": raw_policy.get("auto_preserve_video") is True,
        "allow_source_refresh": bool(raw_policy.get("allow_source_refresh") is True),
        "allow_source_scrape": bool(raw_policy.get("allow_source_scrape") is True),
        "allow_archive_scrape": bool(raw_policy.get("allow_archive_scrape") is True),
        "allow_root_nfo_scrape": bool(raw_policy.get("allow_root_nfo_scrape") is True),
        "allow_root_poster_scrape": bool(raw_policy.get("allow_root_poster_scrape") is True),
        "allow_episode_nfo_scrape": bool(raw_policy.get("allow_episode_nfo_scrape") is True),
        "mp_path_mapping_verified": bool(raw_policy.get("mp_path_mapping_verified") is True),
        "mp_non_overwrite_verified": bool(raw_policy.get("mp_non_overwrite_verified") is True),
        "mp_storage": mp_storage,
        "mp_path_prefix_map": cleaned_map,
    }


def _build_sanitized_key_item(
    *,
    key_id: str,
    name: str,
    source: str,
    readonly: bool,
    shadowed: bool,
    enabled: bool,
    scopes: list[str],
    allowed_cidrs: list[str],
    expires_at: datetime | None,
    read_qps: int,
    pt_live_per_minute: int,
    webhook_url: str | None,
    has_webhook_secret: bool,
    created_at: str | None,
    created_request_id: str | None,
    issue_policy: OpenIssuePolicy | None = None,
    active_issue_count: int = 0,
    active_job_count: int = 0,
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    expired = bool(expires_at is not None and now_utc >= expires_at)
    if shadowed:
        state_code = "shadowed"
    elif not enabled:
        state_code = "disabled"
    elif expired:
        state_code = "expired"
    else:
        state_code = "active"
    pol = issue_policy or OpenIssuePolicy()
    return {
        "key_id": key_id,
        "name": name or key_id,
        "source": source,
        "readonly": readonly,
        "shadowed": shadowed,
        "enabled": enabled,
        "expired": expired,
        "state": state_code,
        "scopes": scopes,
        "allowed_cidrs": allowed_cidrs,
        "any_source": len(allowed_cidrs) == 0,
        "expires_at": expires_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if expires_at else None,
        "rate_limit": {
            "read_qps": read_qps,
            "pt_live_per_minute": pt_live_per_minute,
        },
        "webhook_configured": bool(webhook_url),
        "webhook_url_masked": mask_url_for_display(webhook_url) if webhook_url else "",
        "has_webhook_secret": bool(webhook_url and has_webhook_secret),
        "created_at": created_at,
        "created_request_id": created_request_id,
        "issue_policy": pol.to_dict(),
        "active_issue_count": active_issue_count,
        "active_job_count": active_job_count,
    }


async def _fetch_active_counts_by_key(db: AsyncSession | None) -> tuple[dict[str, int], dict[str, int]]:
    issue_counts: dict[str, int] = {}
    job_counts: dict[str, int] = {}
    if db is None:
        return issue_counts, job_counts
    try:
        iss_rows = (
            await db.execute(
                select(ExternalDirectoryIssue.api_key_id, func.count(ExternalDirectoryIssue.id))
                .where(ExternalDirectoryIssue.status.in_(("queued", "processing", "pending_internal")))
                .group_by(ExternalDirectoryIssue.api_key_id)
            )
        ).all()
        for kid, cnt in iss_rows:
            if kid:
                issue_counts[str(kid)] = int(cnt or 0)

        job_rows = (
            await db.execute(
                select(OpenPtSearchJob.api_key_id, func.count(OpenPtSearchJob.id))
                .where(OpenPtSearchJob.status.in_(("queued", "running")))
                .group_by(OpenPtSearchJob.api_key_id)
            )
        ).all()
        for kid, cnt in job_rows:
            if kid:
                job_counts[str(kid)] = int(cnt or 0)
    except Exception:
        pass
    return issue_counts, job_counts


def _materialize_legacy_ids_and_serialize(
    file_items: list[dict[str, Any]],
    *,
    file_format: str,
    file_root_obj: dict[str, Any] | None,
    deleted_key_id: str | None = None,
) -> Any:
    """在写回文件前先固定所有存量缺 ID 条目的有效 key_id，并原样保留文件格式与其他未知字段。"""
    serialized_entries: list[dict[str, Any]] = []
    for item in file_items:
        raw = dict(item["raw_entry"])
        if not item.get("has_explicit_key_id"):
            raw["key_id"] = item["effective_key_id"]
        serialized_entries.append(raw)

    if file_format == "array":
        return serialized_entries

    root_obj = dict(file_root_obj) if isinstance(file_root_obj, dict) else {}
    root_obj["keys"] = serialized_entries
    if deleted_key_id:
        revoked = list(root_obj.get("_retired_key_ids") or [])
        if deleted_key_id not in revoked:
            revoked.append(deleted_key_id)
        root_obj["_retired_key_ids"] = revoked[-200:]
    return root_obj


def _assert_not_corrupt_and_writable(info: dict[str, Any]) -> None:
    if info.get("file_error"):
        raise OpenKeyAdminError(
            500,
            "KEYS_FILE_CORRUPT",
            f"开放 API Key 配置文件读取失败，禁止覆盖写入：{info['file_error']}",
        )
    writable, reason = _check_file_writable(info["keys_path"])
    if not writable:
        raise OpenKeyAdminError(500, "KEYS_FILE_NOT_WRITABLE", reason)


def _assert_expected_version(info: dict[str, Any], expected_version: str | None) -> None:
    exp = str(expected_version or "").strip()
    if exp and exp != info["file_version"]:
        raise OpenKeyAdminError(
            409,
            "VERSION_CONFLICT",
            "开放 API Key 配置已被其他窗口修改，请刷新列表后再重试",
            extra={"current_version": info["file_version"]},
        )


def _enforce_anti_lockout_if_needed(
    request: Request,
    info: dict[str, Any],
    *,
    target_enables_key: bool,
) -> dict[str, Any]:
    """保留兼容入口：v2.6.42 已取消内部来源 IP 白名单与防自锁拦截，直接返回访问上下文。"""
    settings = get_settings()
    return evaluate_internal_admin_access(
        request,
        settings,
        principals=info["effective_principals"],
    )


async def list_open_api_keys_admin(
    request: Request,
    db: AsyncSession | None = None,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """返回脱敏后的开放 API Key 列表、文件状态、防自锁预判信息与可选创建请求 ID 查验。"""
    settings = get_settings()
    info = inspect_open_api_keys_sources(settings)
    writable, write_err = _check_file_writable(info["keys_path"])
    issue_counts, job_counts = await _fetch_active_counts_by_key(db)
    access = evaluate_internal_admin_access(
        request,
        settings,
        principals=info["effective_principals"],
    )

    rows: list[dict[str, Any]] = []
    for p in info["env_principals"]:
        rows.append(
            _build_sanitized_key_item(
                key_id=p.key_id,
                name=p.name,
                source="env",
                readonly=True,
                shadowed=False,
                enabled=p.enabled,
                scopes=sorted(p.scopes),
                allowed_cidrs=list(p.allowed_cidrs),
                expires_at=p.expires_at,
                read_qps=p.read_qps,
                pt_live_per_minute=p.pt_live_per_minute,
                webhook_url=p.webhook_url,
                has_webhook_secret=bool(p.webhook_secret),
                created_at=p.created_at,
                created_request_id=p.created_request_id,
                issue_policy=p.issue_policy,
                active_issue_count=issue_counts.get(p.key_id, 0),
                active_job_count=job_counts.get(p.key_id, 0),
            )
        )

    for fi in info["file_items"]:
        p = fi.get("principal")
        if p is None:
            continue
        is_shadowed = bool(fi.get("shadowed") or fi.get("duplicate_in_file"))
        rows.append(
            _build_sanitized_key_item(
                key_id=p.key_id,
                name=p.name,
                source="file",
                readonly=is_shadowed,
                shadowed=is_shadowed,
                enabled=p.enabled,
                scopes=sorted(p.scopes),
                allowed_cidrs=list(p.allowed_cidrs),
                expires_at=p.expires_at,
                read_qps=p.read_qps,
                pt_live_per_minute=p.pt_live_per_minute,
                webhook_url=p.webhook_url,
                has_webhook_secret=bool(p.webhook_secret),
                created_at=p.created_at,
                created_request_id=p.created_request_id,
                issue_policy=p.issue_policy,
                active_issue_count=issue_counts.get(p.key_id, 0),
                active_job_count=job_counts.get(p.key_id, 0),
            )
        )

    matched_request = None
    q_req_id = str(request_id or "").strip()
    if q_req_id:
        hit = next((r for r in rows if r.get("created_request_id") == q_req_id), None)
        matched_request = (
            {
                "found": True,
                "key_id": hit["key_id"],
                "name": hit["name"],
                "enabled": hit["enabled"],
                "created_at": hit["created_at"],
            }
            if hit
            else {"found": False, "request_id": q_req_id}
        )

    return {
        "ok": True,
        "keys": rows,
        "version": info["file_version"],
        "file_path": str(info["keys_path"]),
        "file_format": info["file_format"],
        "file_writable": writable,
        "file_write_error": write_err,
        "file_error": info["file_error"],
        "env_error": info["env_error"],
        "scope_descriptions": SCOPE_DESCRIPTIONS,
        "access_context": access,
        "matched_request": matched_request,
    }


async def create_open_api_key(
    request: Request,
    payload: dict[str, Any],
    db: AsyncSession | None = None,
) -> dict[str, Any]:
    """创建并立即启用一把文件开放 API Key（仅本次返回一次性明文 secret，本地只存 SHA-256 摘要）。"""
    body = payload if isinstance(payload, dict) else {}
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 80:
        raise OpenKeyAdminError(400, "INVALID_NAME", "Key 名称不能为空且长度不得超过 80 个字符")

    scopes = _parse_and_validate_scopes(body.get("scopes"))
    allowed_cidrs = _parse_and_validate_cidrs(body.get("allowed_cidrs"))
    expires_at_iso = _parse_and_validate_expires_at(body.get("expires_at"))
    rate_limit = _parse_and_validate_rate_limit(body.get("rate_limit"))
    issue_policy_dict = _parse_and_validate_issue_policy(body.get("issue_policy"), scopes=scopes)

    try:
        webhook_url = validate_http_url(body.get("webhook_url"), field_label="回调地址", allow_empty=True)
    except ValueError as exc:
        raise OpenKeyAdminError(400, "INVALID_WEBHOOK_URL", str(exc)) from exc
    webhook_secret = str(body.get("webhook_secret") or "").strip() if webhook_url else ""
    if webhook_url and not webhook_secret:
        raise OpenKeyAdminError(400, "WEBHOOK_SECRET_REQUIRED", "启用终态回调需要同时填写签名密钥")

    req_id = str(body.get("request_id") or "").strip()[:80] or None
    expected_version = body.get("expected_version")

    settings = get_settings()
    keys_path = get_open_api_keys_file_path(settings)
    client_ip = request.client.host if (request.client and request.client.host) else "unknown"

    with cross_process_file_lock(keys_path):
        info = inspect_open_api_keys_sources(settings)
        _assert_not_corrupt_and_writable(info)
        _assert_expected_version(info, expected_version)

        # 查重创建请求 ID（防止响应丢失后重复创建且绝不回显旧明文）
        if req_id:
            for fi in info["file_items"]:
                if str(fi["raw_entry"].get("created_request_id") or "").strip() == req_id:
                    raise OpenKeyAdminError(
                        409,
                        "DUPLICATE_REQUEST_ID",
                        "该创建请求已生效，明文 Key 不可再次查看；请停用后重新生成",
                        extra={"existing_key_id": fi["effective_key_id"]},
                    )

        # 首把 Key 防自锁硬检查（通过后才生成秘密与写盘）
        try:
            _enforce_anti_lockout_if_needed(request, info, target_enables_key=True)
        except OpenKeyAdminError as exc:
            record_config_audit(
                client_ip=client_ip,
                target="open_key:new",
                action="create",
                old_version=info["file_version"],
                outcome="blocked",
                error_code=exc.code,
            )
            raise

        # 收集所有已占用与已退役 ID 及摘要，杜绝碰撞或复分配旧 ID
        used_ids: set[str] = set(_RECENTLY_DELETED_KEY_IDS)
        used_shas: set[str] = set()
        for p in info["env_principals"]:
            used_ids.add(p.key_id)
            used_shas.add(p.key_sha256)
        for fi in info["file_items"]:
            used_ids.add(fi["effective_key_id"])
            if fi.get("principal"):
                used_shas.add(fi["principal"].key_sha256)
        if isinstance(info.get("file_root_obj"), dict):
            for rid in info["file_root_obj"].get("_retired_key_ids") or []:
                used_ids.add(str(rid))

        # 生成唯一 key_id 与 32 字节安全随机 secret（只存 SHA-256 摘要）
        key_id = ""
        for _ in range(16):
            cand = f"mfk_{secrets.token_hex(6)}"
            if cand not in used_ids:
                key_id = cand
                break
        if not key_id:
            raise OpenKeyAdminError(500, "KEY_ID_GENERATION_FAILED", "无法生成唯一的 Key ID")

        raw_secret = ""
        key_sha256 = ""
        for _ in range(8):
            cand_sec = f"mfk_{secrets.token_urlsafe(32)}"
            cand_sha = hashlib.sha256(cand_sec.encode("utf-8")).hexdigest().lower()
            if cand_sha not in used_shas:
                raw_secret = cand_sec
                key_sha256 = cand_sha
                break
        if not raw_secret:
            raise OpenKeyAdminError(500, "SECRET_GENERATION_FAILED", "无法生成唯一随机密钥")

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_entry: dict[str, Any] = {
            "key_id": key_id,
            "name": name,
            "key_sha256": key_sha256,
            "enabled": True,
            "scopes": scopes,
            "allowed_cidrs": allowed_cidrs,
            "rate_limit": rate_limit,
            "created_at": created_at,
        }
        if expires_at_iso:
            new_entry["expires_at"] = expires_at_iso
        if req_id:
            new_entry["created_request_id"] = req_id
        if webhook_url:
            new_entry["webhook_url"] = webhook_url
            if webhook_secret:
                new_entry["webhook_secret"] = webhook_secret
        if issue_policy_dict is not None:
            new_entry["issue_policy"] = issue_policy_dict

        next_file_items = list(info["file_items"]) + [
            {
                "raw_entry": new_entry,
                "effective_key_id": key_id,
                "has_explicit_key_id": True,
            }
        ]
        target_format = info["file_format"] if info["file_format"] in ("array", "object") else "object"
        to_write = _materialize_legacy_ids_and_serialize(
            next_file_items,
            file_format=target_format,
            file_root_obj=info.get("file_root_obj"),
        )
        atomic_write_json(keys_path, to_write)
        after_info = inspect_open_api_keys_sources(settings)

    record_config_audit(
        client_ip=client_ip,
        target=f"open_key:{key_id}",
        action="create",
        changed_fields=["name", "scopes", "allowed_cidrs", "expires_at", "rate_limit"] + (["webhook_url"] if webhook_url else []),
        old_version=info["file_version"],
        new_version=after_info["file_version"],
        outcome="ok",
    )

    from app.core.open_api_auth import parse_open_issue_policy

    exp_dt = datetime.fromisoformat(expires_at_iso.replace("Z", "+00:00")) if expires_at_iso else None
    key_out = _build_sanitized_key_item(
        key_id=key_id,
        name=name,
        source="file",
        readonly=False,
        shadowed=False,
        enabled=True,
        scopes=scopes,
        allowed_cidrs=allowed_cidrs,
        expires_at=exp_dt,
        read_qps=rate_limit["read_qps"],
        pt_live_per_minute=rate_limit["pt_live_per_minute"],
        webhook_url=webhook_url or None,
        has_webhook_secret=bool(webhook_secret),
        created_at=created_at,
        created_request_id=req_id,
        issue_policy=parse_open_issue_policy(issue_policy_dict),
    )
    return {
        "ok": True,
        "key": key_out,
        "secret": raw_secret,
        "version": after_info["file_version"],
        "one_time_notice": "此密钥仅展示一次，关闭后无法找回，请立即复制并安全保存。",
    }


def _find_mutable_file_item(info: dict[str, Any], key_id: str) -> dict[str, Any]:
    kid = str(key_id or "").strip()
    if any(p.key_id == kid for p in info["env_principals"]):
        raise OpenKeyAdminError(403, "ENV_KEY_READONLY", f"环境变量 Key ({kid}) 为只读项，不支持通过页面修改或删除")
    matches = [fi for fi in info["file_items"] if fi["effective_key_id"] == kid]
    if not matches:
        raise OpenKeyAdminError(404, "KEY_NOT_FOUND", f"未找到指定的开放 API Key: {kid}")
    target = matches[0]
    if target.get("shadowed") or target.get("duplicate_in_file"):
        raise OpenKeyAdminError(409, "KEY_SHADOWED", f"文件条目 {kid} 与高优先级条目冲突被遮蔽，不支持页面操作")
    return target


async def toggle_open_api_key_state(
    request: Request,
    key_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """一键启停文件来源的开放 API Key（启用首把时强制复核防自锁条件）。"""
    body = payload if isinstance(payload, dict) else {}
    if "enabled" not in body or not isinstance(body["enabled"], bool):
        raise OpenKeyAdminError(400, "INVALID_STATE", "必须明确提交布尔字段 enabled")
    target_enabled = bool(body["enabled"])
    expected_version = body.get("expected_version")

    settings = get_settings()
    keys_path = get_open_api_keys_file_path(settings)
    client_ip = request.client.host if (request.client and request.client.host) else "unknown"

    with cross_process_file_lock(keys_path):
        info = inspect_open_api_keys_sources(settings)
        _assert_not_corrupt_and_writable(info)
        _assert_expected_version(info, expected_version)
        target = _find_mutable_file_item(info, key_id)

        if target_enabled:
            try:
                _enforce_anti_lockout_if_needed(request, info, target_enables_key=True)
            except OpenKeyAdminError as exc:
                record_config_audit(
                    client_ip=client_ip,
                    target=f"open_key:{key_id}",
                    action="enable",
                    old_version=info["file_version"],
                    outcome="blocked",
                    error_code=exc.code,
                )
                raise

        target["raw_entry"]["enabled"] = target_enabled
        to_write = _materialize_legacy_ids_and_serialize(
            info["file_items"],
            file_format=info["file_format"],
            file_root_obj=info.get("file_root_obj"),
        )
        atomic_write_json(keys_path, to_write)
        after_info = inspect_open_api_keys_sources(settings)

    record_config_audit(
        client_ip=client_ip,
        target=f"open_key:{key_id}",
        action="enable" if target_enabled else "disable",
        changed_fields=["enabled"],
        old_version=info["file_version"],
        new_version=after_info["file_version"],
        outcome="ok",
    )

    updated_p = next((p for p in after_info["effective_principals"] if p.key_id == key_id), None)
    remaining_enabled = sum(1 for p in after_info["effective_principals"] if p.enabled)
    impact_notice = ""
    if not target_enabled and remaining_enabled == 0:
        impact_notice = "已停用最后一把开放 API Key：开放接口 /api/open/v1 将返回 503（未启用状态）。"
    elif updated_p and target_enabled and updated_p.expires_at and datetime.now(timezone.utc) >= updated_p.expires_at:
        impact_notice = "该 Key 已超过有效期，虽已标记启用但鉴权仍会返回 401，建议重新签发新 Key。"

    return {
        "ok": True,
        "key_id": key_id,
        "enabled": target_enabled,
        "expired": bool(updated_p and updated_p.expires_at and datetime.now(timezone.utc) >= updated_p.expires_at),
        "remaining_enabled_keys": remaining_enabled,
        "impact_notice": impact_notice,
        "version": after_info["file_version"],
    }


async def update_open_api_key_webhook(
    request: Request,
    key_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """编辑文件 Key 的静态终态回调地址与签名密钥（变更目标须重新输入或明确清除旧密钥）。"""
    body = payload if isinstance(payload, dict) else {}
    expected_version = body.get("expected_version")
    try:
        new_url = validate_http_url(body.get("webhook_url"), field_label="回调地址", allow_empty=True)
    except ValueError as exc:
        raise OpenKeyAdminError(400, "INVALID_WEBHOOK_URL", str(exc)) from exc

    secret_action = str(body.get("secret_action") or "").strip().lower()
    raw_secret = str(body.get("webhook_secret") or "").strip()
    if not secret_action:
        if body.get("clear_webhook_secret"):
            secret_action = "clear"
        elif raw_secret:
            secret_action = "replace"
        else:
            secret_action = "keep"
    if secret_action not in ("keep", "replace", "clear"):
        raise OpenKeyAdminError(400, "INVALID_SECRET_ACTION", f"无效的回调密钥操作: {secret_action}")

    settings = get_settings()
    keys_path = get_open_api_keys_file_path(settings)
    client_ip = request.client.host if (request.client and request.client.host) else "unknown"

    with cross_process_file_lock(keys_path):
        info = inspect_open_api_keys_sources(settings)
        _assert_not_corrupt_and_writable(info)
        _assert_expected_version(info, expected_version)
        target = _find_mutable_file_item(info, key_id)

        old_url = str(target["raw_entry"].get("webhook_url") or "").strip()
        old_secret = str(target["raw_entry"].get("webhook_secret") or "").strip()

        if not new_url:
            target["raw_entry"].pop("webhook_url", None)
            target["raw_entry"].pop("webhook_secret", None)
            final_has_secret = False
        else:
            url_changed = bool(old_url) and normalize_comparable_url(new_url) != normalize_comparable_url(old_url)
            if url_changed and old_secret and secret_action == "keep":
                raise OpenKeyAdminError(
                    400,
                    "WEBHOOK_SECRET_REQUIRED_ON_URL_CHANGE",
                    "回调地址已变更，为防止旧签名密钥用于新目标，请重新输入新密钥或明确清除旧密钥",
                )
            if secret_action == "keep" and not old_secret:
                raise OpenKeyAdminError(400, "WEBHOOK_SECRET_REQUIRED", "请选“替换为新密钥”并填写签名密钥")
            target["raw_entry"]["webhook_url"] = new_url
            if secret_action == "clear":
                target["raw_entry"].pop("webhook_secret", None)
                final_has_secret = False
            elif secret_action == "replace":
                if not raw_secret:
                    raise OpenKeyAdminError(400, "EMPTY_WEBHOOK_SECRET", "替换回调密钥时新密钥不能为空")
                target["raw_entry"]["webhook_secret"] = raw_secret
                final_has_secret = True
            else:
                final_has_secret = bool(old_secret)

        to_write = _materialize_legacy_ids_and_serialize(
            info["file_items"],
            file_format=info["file_format"],
            file_root_obj=info.get("file_root_obj"),
        )
        atomic_write_json(keys_path, to_write)
        after_info = inspect_open_api_keys_sources(settings)

    record_config_audit(
        client_ip=client_ip,
        target=f"open_key:{key_id}",
        action="update_webhook",
        changed_fields=["webhook_url", "webhook_secret"] if secret_action != "keep" or not new_url else ["webhook_url"],
        old_version=info["file_version"],
        new_version=after_info["file_version"],
        outcome="ok",
    )

    return {
        "ok": True,
        "key_id": key_id,
        "webhook_configured": bool(new_url),
        "webhook_url_masked": mask_url_for_display(new_url) if new_url else "",
        "has_webhook_secret": final_has_secret,
        "version": after_info["file_version"],
    }


async def delete_open_api_key(
    request: Request,
    key_id: str,
    *,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """原子移除文件来源的开放 API Key（保留历史工单与作业，不复分配旧 ID）。"""
    settings = get_settings()
    keys_path = get_open_api_keys_file_path(settings)
    client_ip = request.client.host if (request.client and request.client.host) else "unknown"

    with cross_process_file_lock(keys_path):
        info = inspect_open_api_keys_sources(settings)
        _assert_not_corrupt_and_writable(info)
        _assert_expected_version(info, expected_version)
        target = _find_mutable_file_item(info, key_id)

        # 删除前确保剩余存量条目都固定其现有 key_id，防止后续重排编号
        remaining_items = [fi for fi in info["file_items"] if fi is not target]
        _RECENTLY_DELETED_KEY_IDS.add(target["effective_key_id"])
        to_write = _materialize_legacy_ids_and_serialize(
            remaining_items,
            file_format=info["file_format"],
            file_root_obj=info.get("file_root_obj"),
            deleted_key_id=target["effective_key_id"],
        )
        atomic_write_json(keys_path, to_write)
        after_info = inspect_open_api_keys_sources(settings)

    record_config_audit(
        client_ip=client_ip,
        target=f"open_key:{key_id}",
        action="delete",
        changed_fields=["deleted"],
        old_version=info["file_version"],
        new_version=after_info["file_version"],
        outcome="ok",
    )

    remaining_enabled = sum(1 for p in after_info["effective_principals"] if p.enabled)
    return {
        "ok": True,
        "deleted_key_id": key_id,
        "remaining_enabled_keys": remaining_enabled,
        "version": after_info["file_version"],
    }


async def update_open_api_key_issue_policy(
    request: Request,
    key_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """原子更新文件来源开放 API Key 的异常工单整剧对接策略（前缀范围、库权限与受控自动动作开关）。"""
    from app.core.open_api_auth import parse_open_issue_policy

    body = payload if isinstance(payload, dict) else {}
    expected_version = body.get("expected_version")
    raw_policy = body.get("issue_policy") if isinstance(body.get("issue_policy"), dict) else body

    settings = get_settings()
    keys_path = get_open_api_keys_file_path(settings)
    client_ip = request.client.host if (request.client and request.client.host) else "unknown"

    with cross_process_file_lock(keys_path):
        info = inspect_open_api_keys_sources(settings)
        _assert_not_corrupt_and_writable(info)
        _assert_expected_version(info, expected_version)
        target = _find_mutable_file_item(info, key_id)

        p = target.get("principal")
        scopes = sorted(p.scopes) if p is not None else []
        validated = _parse_and_validate_issue_policy(raw_policy, scopes=scopes)
        assert validated is not None
        if validated["mode"] == "legacy" and not validated["allowed_prefixes"]:
            target["raw_entry"].pop("issue_policy", None)
        else:
            target["raw_entry"]["issue_policy"] = validated

        to_write = _materialize_legacy_ids_and_serialize(
            info["file_items"],
            file_format=info["file_format"],
            file_root_obj=info.get("file_root_obj"),
        )
        atomic_write_json(keys_path, to_write)
        after_info = inspect_open_api_keys_sources(settings)

    record_config_audit(
        client_ip=client_ip,
        target=f"open_key:{key_id}",
        action="update_issue_policy",
        changed_fields=["issue_policy"],
        old_version=info["file_version"],
        new_version=after_info["file_version"],
        outcome="ok",
    )
    return {
        "ok": True,
        "key_id": key_id,
        "issue_policy": parse_open_issue_policy(validated).to_dict(),
        "version": after_info["file_version"],
    }
