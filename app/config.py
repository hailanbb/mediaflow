"""应用配置 - 基于 pydantic-settings，支持环境变量、.env 文件与本地运行时覆盖。"""

from __future__ import annotations

from functools import lru_cache
import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Callable

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

VERSION = "2.6.50"

_log = logging.getLogger("mediaflow.config")

# service_overrides.json 允许覆盖的外部服务字段白名单（豆瓣继续独占 douban_gateway.json）
SERVICE_OVERRIDE_WHITELIST: frozenset[str] = frozenset({
    "cd2_url",
    "cd2_web_url",
    "cd2_token",
    "mp_url",
    "mp_token",
    "tmdb_api_key",
    "neodb_enabled",
    "neodb_base_url",
    "neodb_timeout_seconds",
})

_SETTINGS_RELOAD_HOOKS: list[Callable[[set[str]], None]] = []
_LAST_OVERRIDE_STATE: dict[str, Any] = {
    "sig": None,
    "overrides": {},
    "version": 0,
    "error": None,
}



class Settings(BaseSettings):
    """MediaFlow 全局配置。所有字段均可通过 MF_ 前缀的环境变量覆盖。"""

    model_config = SettingsConfigDict(env_prefix="MF_", env_file=".env")

    # ── 基础 ──────────────────────────────────────────────
    app_name: str = "MediaFlow"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 18080
    data_dir: str = "/app/data"
    auth_token: str | None = None
    # Web 管理员 (admin) 登录门禁开关；None 时生产环境默认开启，隔离离线单测 (MEDIAFLOW_ISOLATED_TEST=1) 默认关闭
    web_auth_enabled: bool | None = None
    # 可选：额外受信任的反向代理访问来源（逗号分隔，支持完整 Origin 如 https://mf.example.com:8920 或域名 mf.example.com）
    trusted_origins: str = ""

    # ── CloudDrive2 连接 ──────────────────────────────────
    # 使用 gRPC-Web + Token 认证（与现有 tv-workflow 一致）
    cd2_url: str = ""
    # 可选：浏览器点击卡片「源端/归档目标/直达源目录」时跳转的 CD2 网页端根地址（外网访问推荐配置，留空回退 cd2_url）
    cd2_web_url: str = ""
    cd2_token: str = ""

    # ── MoviePilot 连接 ───────────────────────────────────
    # 使用 X-API-KEY 认证
    mp_url: str = ""
    mp_token: str = ""

    # ── TMDB ──────────────────────────────────────────────
    tmdb_api_key: str = "ed74a00b26fb863a58d378b2e97131b1"

    # ── 豆瓣备选通道与故障自动切换 ──────────────────────────
    douban_proxy_base: str = ""
    douban_proxy_token: str = ""
    douban_cookie: str = ""
    douban_failover_cooldown_seconds: int = 300

    # ── NeoDB 按需元数据桥接与兜底 ──────────────────────────
    neodb_enabled: bool = True
    neodb_base_url: str = "https://neodb.social"
    neodb_timeout_seconds: float = 6.0

    # ── 路径映射 ──────────────────────────────────────────
    source_root: str = ""       # 源目录根路径，如 /115/Library_incs/nas
    archive_root: str = ""      # 归档目录根路径，如 /115/Library_incs/nas.finish
    library_root: str = ""      # 媒体库根路径（Emby/Jellyfin 扫描根），如 /115/Library_incs/nas.finish

    # 只声明已经过实测的后端能力。不会改变现有密钥、网盘或下载器设置。
    automation_source_mount: str = ""
    automation_archive_mount: str = ""
    automation_mp_source: str = ""    # 已验证 MP 不覆盖的源端根映射
    automation_daily_gib: int = 20
    automation_daily_items: int = 10
    automation_reserve_gib: int = 10
    automation_download_root: str = ""  # 经验证保留原件的下载卷挂载点
    automation_preserve_downloads: bool = False
    automation_preserve_subscriptions: bool = False

    # ── 补缺选种与站点配置 ────────────────────────────────
    gap_fill_min_seeders: int = 2
    gap_fill_seeder_tier_ratio: float = 0.10
    gap_fill_min_seeder_slack: int = 1
    gap_fill_extra_sites: str = "天空,观众"
    gap_fill_min_resolution: str = ""
    gap_fill_require_chinese: bool = False

    # ── 同一 TMDB ID 多目录复核治理 ────────────────────────
    enable_multi_dir_governance: bool = True
    # ── 复核清理对象绑定开关（关闭后回退到仅允许查看差异与严格无交换拦截）──
    clean_object_binding_enabled: bool = True

    # ── 外部系统开放 API (/api/open/v1) ─────────────────────
    open_api_keys: str = ""
    open_api_keys_file: str = ""
    open_api_docs_enabled: bool = False
    # 以下两项自 v2.6.42 起保留为兼容字段，不再对内部管理接口施加来源 IP 白名单拦截
    open_api_strict_isolation: bool = False
    internal_admin_cidrs: str = ""
    open_pt_search_cache_ttl_seconds: int = 1200
    open_pt_search_max_concurrency: int = 2


def service_overrides_path(data_dir: str | Path | None = None) -> Path:
    """返回外部服务本地覆盖文件路径 (${MF_DATA_DIR}/service_overrides.json)。"""
    if data_dir is not None:
        return Path(data_dir) / "service_overrides.json"
    base = _load_base_settings()
    return Path(base.data_dir) / "service_overrides.json"


def register_settings_reload_hook(cb: Callable[[set[str]], None]) -> None:
    """注册多进程/热加载检测到 service_overrides.json 变化后的缓存失效回调。"""
    if cb not in _SETTINGS_RELOAD_HOOKS:
        _SETTINGS_RELOAD_HOOKS.append(cb)


def get_service_overrides_load_error() -> str | None:
    """返回最近一次读取 service_overrides.json 的异常信息（无异常为 None）。"""
    return _LAST_OVERRIDE_STATE.get("error")


def _load_base_settings() -> Settings:
    if os.environ.get("MEDIAFLOW_ISOLATED_TEST") == "1":
        return Settings(_env_file=None)
    return Settings()  # type: ignore[call-arg]


@lru_cache(maxsize=1)
def _cached_base_settings() -> Settings:
    return _load_base_settings()


def get_base_settings() -> Settings:
    """返回仅包含默认值、.env 与进程环境变量的基础配置（不含 service_overrides.json 叠加）。"""
    return _cached_base_settings()


def _stat_signature(path: Path) -> tuple[bool, int, int, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns), int(getattr(st, "st_ino", 0)))
    except OSError:
        return (False, 0, 0, 0, 0)


def _read_service_overrides_raw(path: Path) -> tuple[dict[str, Any], int, str | None]:
    if not path.exists():
        return {}, 0, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        msg = f"service_overrides.json 解析失败: {type(exc).__name__}"
        _log.error("%s (%s)", msg, path)
        return {}, 0, msg
    if not isinstance(raw, dict):
        msg = "service_overrides.json 根节点必须为 JSON 对象"
        _log.error("%s (%s)", msg, path)
        return {}, 0, msg
    raw_overrides = raw.get("overrides")
    if raw_overrides is None:
        raw_overrides = {}
    if not isinstance(raw_overrides, dict):
        msg = "service_overrides.json 缺少有效的 overrides 对象"
        _log.error("%s (%s)", msg, path)
        return {}, 0, msg
    try:
        ver = int(raw.get("version") or 0)
    except (TypeError, ValueError):
        ver = 0
    filtered: dict[str, Any] = {}
    for k, v in raw_overrides.items():
        if k not in SERVICE_OVERRIDE_WHITELIST:
            continue
        if k == "neodb_enabled":
            if isinstance(v, bool):
                filtered[k] = v
            elif isinstance(v, str):
                filtered[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                filtered[k] = bool(v)
        elif k == "neodb_timeout_seconds":
            try:
                fv = float(v)
                if math.isfinite(fv) and fv >= 1.0:
                    filtered[k] = fv
            except (TypeError, ValueError):
                pass
        else:
            filtered[k] = "" if v is None else str(v)
    return filtered, ver, None


@lru_cache(maxsize=4)
def _cached_settings_bundle(
    base_obj_id: int,
    ov_path_str: str,
    file_sig: tuple[bool, int, int, int, int],
) -> tuple[Settings, dict[str, Any], int, str | None]:
    base = _cached_base_settings()
    ov_path = Path(ov_path_str)
    overrides, ver, err = _read_service_overrides_raw(ov_path)
    if overrides:
        effective = base.model_copy(update=overrides)
    else:
        effective = base
    return effective, overrides, ver, err


def _services_for_fields(fields: set[str]) -> set[str]:
    affected: set[str] = set()
    for f in fields:
        if f.startswith("cd2_"):
            affected.add("cd2")
        elif f.startswith("mp_"):
            affected.update({"moviepilot", "pt_signin", "douban", "tmdb"})
        elif f == "tmdb_api_key":
            affected.add("tmdb")
        elif f.startswith("neodb_"):
            affected.add("neodb")
    return affected


def get_settings() -> Settings:
    """返回全局有效配置（默认值 < .env < 环境变量 < service_overrides.json），并自动感知跨进程文件变更。"""
    base = _cached_base_settings()
    ov_path = Path(base.data_dir) / "service_overrides.json"
    file_sig = _stat_signature(ov_path)
    full_sig = (id(base), str(ov_path), file_sig)
    prev_sig = _LAST_OVERRIDE_STATE.get("sig")
    prev_overrides = dict(_LAST_OVERRIDE_STATE.get("overrides") or {})

    effective, overrides, ver, err = _cached_settings_bundle(id(base), str(ov_path), file_sig)
    _LAST_OVERRIDE_STATE["sig"] = full_sig
    _LAST_OVERRIDE_STATE["overrides"] = dict(overrides)
    _LAST_OVERRIDE_STATE["version"] = ver
    _LAST_OVERRIDE_STATE["error"] = err

    if prev_sig is not None and prev_sig != full_sig:
        changed_fields: set[str] = set()
        for k in set(prev_overrides.keys()) | set(overrides.keys()):
            if prev_overrides.get(k, object()) != overrides.get(k, object()):
                changed_fields.add(k)
        affected_svcs = _services_for_fields(changed_fields) if changed_fields else {"cd2", "moviepilot", "tmdb", "neodb"}
        for hook in list(_SETTINGS_RELOAD_HOOKS):
            try:
                hook(affected_svcs)
            except Exception:
                pass

    return effective


def _clear_settings_cache() -> None:
    _cached_base_settings.cache_clear()
    _cached_settings_bundle.cache_clear()
    _LAST_OVERRIDE_STATE["sig"] = None
    _LAST_OVERRIDE_STATE["error"] = None


get_settings.cache_clear = _clear_settings_cache  # type: ignore[attr-defined]
get_settings.cache_info = _cached_settings_bundle.cache_info  # type: ignore[attr-defined]
