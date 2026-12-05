"""任务与剧季相关 Schema."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class TaskSummary(BaseModel):
    """任务汇总统计."""

    archive_ready: int = 0
    review_needed: int = 0
    review_clean_seasons: int | None = None
    review_merge_only_seasons: int = 0
    download_needed: int = 0
    download_pushed: int = 0
    download_no_resource: int = 0
    airing: int = 0
    archive_check: int = 0
    already_archived: int = 0
    total_seasons: int = 0
    pending_directory_groups: int = 0
    held_seasons: int = 0
    anomaly_decision: int = 0
    anomaly_cleanable: int = 0
    anomaly_pending_evidence: int = 0
    # 源端物理目录与五模块作品季对账指标
    source_dir_count: int = 0
    discovered_show_dirs: int = 0
    active_source_dir_count: int = 0
    merged_extra_dir_count: int = 0
    multi_season_extra_count: int = 0
    terminal_season_count: int = 0
    terminal_dir_count: int = 0
    legacy_sidecar_season_count: int = 0
    legacy_sidecar_dir_count: int = 0
    skipped_empty_dirs: int = 0
    # 独立实盘物理目录账本指标（与作品季数严格分离，不混加）
    top_level_dir_count: int = 0
    physical_season_dir_count: int = 0
    total_file_count: int = 0
    video_file_count: int = 0
    managed_with_video_count: int = 0
    attachment_shell_count: int = 0
    archive_matched_shell_count: int = 0
    unmatched_shell_count: int = 0
    nested_same_id_count: int = 0
    season_attachment_only_count: int = 0
    read_failed_dir_count: int = 0
    unscanned_dir_count: int = 0
    ledger_checked_at: str | None = None
    ledger_diffs: dict[str, Any] | None = None
    inspection_integrity: dict[str, Any] | None = None


class TaskCreate(BaseModel):
    """创建初检任务的请求体."""

    source_path: str
    name: str | None = None  # 为 None 时自动取 path basename
    media_type: str = "auto"


class TaskOut(BaseModel):
    """初检任务输出."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    source_path: str
    media_type: str
    status: str
    created_at: datetime
    updated_at: datetime
    summary: TaskSummary | None = None


class SeasonOut(BaseModel):
    """单季记录输出."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    show_name: str
    show_path: str
    tmdb_id: str | None
    season_number: int
    season_path: str
    total_episodes: int | None
    local_episode_count: int
    recognized_episodes: list[int]
    missing_episodes: list[int]
    duplicate_episodes: list[int]
    status: str
    status_detail: str | None
    archive_target_path: str | None
    season_finished: bool
    evidence: dict[str, Any] | None = None
    conflict: dict[str, Any] | None = None
    mapping: dict[str, Any] | None = None
    gap_fill_state: dict[str, Any] | None = None
    last_checked_at: datetime | None = None
