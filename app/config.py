"""应用配置 - 基于 pydantic-settings，支持环境变量与 .env 文件。"""

from __future__ import annotations

from functools import lru_cache
import os

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

VERSION = "2.6.39"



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

    # ── CloudDrive2 连接 ──────────────────────────────────
    # 使用 gRPC-Web + Token 认证（与现有 tv-workflow 一致）
    cd2_url: str = ""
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

    # ── 补缺选种与站点配置 ────────────────────────────────
    gap_fill_min_seeders: int = 2
    gap_fill_seeder_tier_ratio: float = 0.10
    gap_fill_min_seeder_slack: int = 1
    gap_fill_extra_sites: str = "天空,观众"
    gap_fill_min_resolution: str = ""
    gap_fill_require_chinese: bool = False

    # ── 同一 TMDB ID 多目录复核治理 ────────────────────────
    enable_multi_dir_governance: bool = True

    # ── 外部系统开放 API (/api/open/v1) ─────────────────────
    open_api_keys: str = ""
    open_api_keys_file: str = ""
    open_api_docs_enabled: bool = False
    open_api_strict_isolation: bool = True
    internal_admin_cidrs: str = "127.0.0.1/32,::1/128"
    open_pt_search_cache_ttl_seconds: int = 1200
    open_pt_search_max_concurrency: int = 2


@lru_cache
def get_settings() -> Settings:
    """返回全局单例配置，首次调用时从环境/文件加载。"""
    if os.environ.get("MEDIAFLOW_ISOLATED_TEST") == "1":
        return Settings(_env_file=None)
    return Settings()  # type: ignore[call-arg]
