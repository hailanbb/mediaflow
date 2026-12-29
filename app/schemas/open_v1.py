"""开放 API (/api/open/v1) OpenAPI 3.1 契约模型 — 标准 data-meta / error-meta 信封与白名单 Schema。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class _StrictWhiteListModel(BaseModel):
    """开放 API 白名单基类：自动忽略未声明的多余属性，防止任何上游私有字段透出。"""

    model_config = ConfigDict(extra="ignore")


# ── 标准 data-meta / error-meta 信封 ──────────────────────────

class OpenApiPaginationMeta(_StrictWhiteListModel):
    page: int = Field(ge=1, examples=[1])
    page_size: int = Field(ge=1, le=200, examples=[50])
    total: int = Field(ge=0, examples=[18])
    total_pages: int = Field(ge=0, examples=[1])
    has_next: bool = Field(examples=[False])
    total_raw: int | None = Field(default=None, ge=0, examples=[46])


class OpenApiQueryMeta(_StrictWhiteListModel):
    media_type: Literal["tv", "movie"] = "tv"
    search_mode: Literal["tmdb", "keyword", "snapshot"] = "tmdb"
    tmdb_id: int | None = None
    season: int | None = None
    keyword_fallback_used: bool = False
    effective_site_ids: list[int] = Field(default_factory=list)
    cache_hit: bool = False
    elapsed_ms: float = Field(default=0.0, ge=0.0)


class OpenApiMeta(_StrictWhiteListModel):
    request_id: str = Field(examples=["req_20261219_001"])
    timestamp: str = Field(examples=["2026-12-19T12:00:00Z"])
    pagination: OpenApiPaginationMeta | None = None
    query: OpenApiQueryMeta | None = None


class DataEnvelope(_StrictWhiteListModel, Generic[T]):
    data: T
    meta: OpenApiMeta


class OpenApiErrorDetail(_StrictWhiteListModel):
    field: str = Field(examples=["items.3.target.show_path"])
    reason: str = Field(examples=["目录不在受管范围内"])
    index: int | None = Field(
        default=None,
        ge=0,
        examples=[3],
        description="批量请求中对应原始 items 数组的下标（从 0 开始）；非条目级错误省略",
    )
    code: str | None = Field(
        default=None,
        examples=["PATH_OUT_OF_SANDBOX"],
        description="当前错误明细对应的机器可读错误码",
    )
    external_issue_id: str | None = Field(
        default=None,
        examples=["cd2s-10003"],
        description="外部系统提交的工单号；仅在原始输入存在且为有效非空字符串时返回",
    )


class OpenApiErrorBody(_StrictWhiteListModel):
    code: str = Field(examples=["VALIDATION_ERROR"])
    message: str = Field(examples=["请求参数校验未通过"])
    details: list[OpenApiErrorDetail] = Field(default_factory=list)


class ErrorEnvelope(_StrictWhiteListModel):
    error: OpenApiErrorBody
    meta: OpenApiMeta


def build_open_meta(
    request_id: str | None = None,
    *,
    pagination: OpenApiPaginationMeta | None = None,
    query: OpenApiQueryMeta | None = None,
) -> OpenApiMeta:
    rid = (request_id or "").strip() or f"req_{uuid4().hex[:16]}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return OpenApiMeta(
        request_id=rid,
        timestamp=now_iso,
        pagination=pagination,
        query=query,
    )


# ── 1. 只读查询底座 Schema (R01-R09) ──────────────────────────

class ManagedRootsOut(_StrictWhiteListModel):
    source_root: str = ""
    archive_root: str = ""
    library_root: str = ""


class OpenServiceHealthOut(_StrictWhiteListModel):
    status: str = "unknown"
    checked_at: str | None = None
    latency_ms: int | None = None


class SystemOverviewOut(_StrictWhiteListModel):
    app_name: str = "MediaFlow"
    version: str = Field(examples=["2.6.49"])
    runtime_status: str = "running"
    services_configured: dict[str, bool] = Field(default_factory=dict)
    service_health: dict[str, OpenServiceHealthOut] = Field(
        default_factory=dict, description="最近一次内部探测结果，未探测为 unknown。此接口不访问外部服务。"
    )
    managed_roots: ManagedRootsOut
    caller_key_id: str = ""
    caller_scopes: list[str] = Field(default_factory=list)


class OpenTaskSummaryOut(_StrictWhiteListModel):
    total: int | None = None
    total_seasons: int | None = None
    review_needed: int | None = None
    review_clean_seasons: int | None = None
    archive_check: int | None = Field(default=None, description="异常剧集")
    download_needed: int | None = None
    download_pushed: int | None = None
    download_no_resource: int | None = None
    archive_ready: int | None = None
    airing: int | None = None
    held_seasons: int | None = None
    pending_directory_groups: int | None = None
    anomaly_decision: int | None = None
    anomaly_cleanable: int | None = None
    anomaly_pending_evidence: int | None = None


class OpenTaskItemOut(_StrictWhiteListModel):
    id: str
    name: str
    source_path: str
    media_type: str
    status: str
    summary: OpenTaskSummaryOut = Field(default_factory=OpenTaskSummaryOut)
    created_at: str | None = None
    updated_at: str | None = None


class OpenSeasonItemOut(_StrictWhiteListModel):
    id: str
    task_id: str
    show_name: str
    show_path: str
    season_path: str
    tmdb_id: str | None = None
    season_number: int
    total_episodes: int | None = None
    local_episode_count: int = 0
    recognized_episodes: list[int] = Field(default_factory=list)
    missing_episodes: list[int] = Field(default_factory=list)
    duplicate_episodes: list[int] = Field(default_factory=list)
    status: str
    status_detail: str | None = None
    archive_target_path: str | None = None
    season_finished: bool = False
    last_checked_at: str | None = None
    updated_at: str | None = None


class OpenBroadcastOut(_StrictWhiteListModel):
    status: str = ""
    schedule_verified: bool | None = None
    aired_episodes: list[int] = Field(default_factory=list)
    upcoming_episodes: list[int] = Field(default_factory=list)
    undated_episodes: list[int] = Field(default_factory=list)
    uncollected_aired_episodes: list[int] = Field(default_factory=list)
    source_episodes: list[int] = Field(default_factory=list)
    archived_episodes: list[int] = Field(default_factory=list)
    emby_episodes: list[int] = Field(default_factory=list)
    covered_episodes: list[int] = Field(default_factory=list)


class OpenEpisodeBasisOut(_StrictWhiteListModel):
    identity_basis: str = ""
    total_episodes_source: str = ""
    broadcast_basis: str = ""
    last_successful_read_at: str | None = None


class OpenTotalConflictOut(_StrictWhiteListModel):
    tmdb_total: int | None = None
    douban_total: int | None = None
    douban_id: str | int | None = None
    effective_total: int | None = None
    disputed_tail_episodes: list[int] = Field(default_factory=list)
    tail_deferred: bool | None = None
    tail_basis: str | None = None


class OpenSeasonEvidenceOut(_StrictWhiteListModel):
    meta_status: str = ""
    metadata_binding_verified: bool | None = None
    unit_kind: str = ""
    video_file_count: int | None = None
    tmdb_total: int | None = None
    douban_total: int | None = None
    douban_bound: bool | None = None
    source_only_episodes: list[int] = Field(default_factory=list)
    broadcast_evidence: OpenBroadcastOut | None = None
    evidence_provenance: OpenEpisodeBasisOut | None = None
    source_total_conflict: OpenTotalConflictOut | None = None
    stale_cache_reused: bool | None = None


class OpenConflictOut(_StrictWhiteListModel):
    blocking: bool | None = None
    kind: str = ""
    reason: str = ""
    message: str = ""
    detail: str = ""


class OpenMappingOut(_StrictWhiteListModel):
    id: int | None = None
    mapping_id: str | None = None
    mapping_kind: str = ""
    source_tmdb_id: int | None = None
    source_season: int | None = None
    season_path: str = ""
    target_tmdb_id: int | None = None
    target_season: int | None = None
    target_title: str = ""
    numbering_mode: str = ""
    episode_offset: int = 0
    expected_total_episodes: int | None = None


class OpenConfirmationOut(_StrictWhiteListModel):
    id: int
    season_path: str
    tmdb_id: str
    season_number: int
    identity_confirmed: bool
    confirmed_tmdb_id: int | None = None
    confirmed_season_number: int | None = None
    confirmed_total_episodes: int | None = None
    broadcast_status: str
    note: str = ""


class OpenSeasonDetailOut(OpenSeasonItemOut):
    evidence: OpenSeasonEvidenceOut
    conflict: OpenConflictOut
    mapping: OpenMappingOut = Field(description="最近一次核对时的映射快照")
    effective_mapping: OpenMappingOut | None = Field(default=None, description="当前生效的跨条目映射")
    manual_confirmation: OpenConfirmationOut | None = None


class OpenDirectoryMemberOut(_StrictWhiteListModel):
    norm_path: str
    side: str = ""
    category: str = ""
    raw_name: str = ""
    tmdb_id: str | int | None = None
    seasons: list[int] = Field(default_factory=list)
    episodes_by_season: dict[str, list[int]] = Field(default_factory=dict)


class OpenDirectoryGroupItemOut(_StrictWhiteListModel):
    id: str
    task_id: str
    tmdb_id: str
    category_key: str = ""
    group_kind: str = ""
    title: str = ""
    paths: list[OpenDirectoryMemberOut | str] = Field(default_factory=list)
    suggested_target_path: str = ""
    confirmed_target_path: str = ""
    confirmation_mode: str = ""
    status: str = ""
    season_count: int = 0
    updated_at: str | None = None


class OpenWorkAggregateOut(_StrictWhiteListModel):
    tmdb_id: int
    titles: list[str] = Field(default_factory=list)
    seasons: list[OpenSeasonDetailOut] = Field(default_factory=list)
    directory_groups: list[OpenDirectoryGroupItemOut] = Field(default_factory=list)
    season_mappings: list[OpenMappingOut] = Field(default_factory=list)
    manual_confirmations: list[OpenConfirmationOut] = Field(default_factory=list)


OpenAnomalyKind = Literal["season_anomaly", "review_needed", "directory_group", "empty_shell"]


class OpenAnomalyItemOut(_StrictWhiteListModel):
    kind: OpenAnomalyKind
    record_id: str
    target_path: str
    show_name: str = ""
    tmdb_id: str | None = None
    season_number: int | None = None
    status: str = ""
    detail: str = ""
    updated_at: str | None = None


class OpenDirectoryLedgerItemOut(_StrictWhiteListModel):
    id: str
    dir_path: str
    dir_name: str = ""
    scope_root: str = ""
    tmdb_id: str = ""
    ledger_status: str = ""
    video_count: int = 0
    season_dir_count: int = 0
    attachment_count: int = 0
    matched_archive_path: str = ""
    updated_at: str | None = None


class OpenCleanupAuditItemOut(_StrictWhiteListModel):
    id: str
    dir_path: str
    action: str = ""
    outcome: str = ""
    summary: str = ""
    deleted_files_count: int = 0
    updated_at: str | None = None


class OpenDirectoryLedgerOut(_StrictWhiteListModel):
    ledgers: list[OpenDirectoryLedgerItemOut] = Field(default_factory=list)
    audits: list[OpenCleanupAuditItemOut] = Field(default_factory=list)


class OpenSiteRuleOut(_StrictWhiteListModel):
    category: str
    status: str
    selected_site_ids: list[int]
    version: int


class OpenRepairRuleOut(_StrictWhiteListModel):
    id: str
    scope_kind: str
    show_title: str
    tmdb_id: int | None = None
    season_number: int
    numbering_mode: str
    episode_offset: int


class OpenGovernanceRulesOut(_StrictWhiteListModel):
    season_mappings: list[OpenMappingOut] = Field(default_factory=list)
    manual_confirmations: list[OpenConfirmationOut] = Field(default_factory=list)
    gap_fill_site_rules: list[OpenSiteRuleOut] = Field(default_factory=list)
    transfer_repair_rules: list[OpenRepairRuleOut] = Field(default_factory=list)


# ── 2. 黑盒剧集目录异常工单 Schema (I01-I04) ──────────────────

IssueStatusLiteral = Literal[
    "queued",
    "processing",
    "pending_internal",
    "resolved",
    "rejected",
    "failed",
]

IssueResolutionCodeLiteral = Literal[
    "NO_ISSUE_FOUND",
    "AUTO_REFRESHED",
    "AUTO_SCRAPED",
    "INTERNAL_HANDLED",
    "REJECTED_INTERNAL",
    "INVALID_TARGET",
    "EXECUTION_ERROR",
]

IssueSymptomCategoryLiteral = Literal[
    "unknown",
    "episode_count",
    "duplicate_files",
    "wrong_match",
    "missing_metadata",
    "redundant_dir",
]


class _OpenRequest(BaseModel):
    """拒绝拼错或未授权的动作参数，不能在忽略字段后按默认策略受理。"""

    model_config = ConfigDict(extra="forbid")


class IssueTargetInput(_OpenRequest):
    scope: Literal["show_tree"] | None = Field(
        default=None,
        description="显式核查范围；传入 show_tree 表示按整剧目录树逐季核查（须与 show_path 配合，禁止混传 season_path/season_number）",
    )
    season_path: str | None = Field(default=None, max_length=1024)
    show_path: str | None = Field(default=None, max_length=1024)
    tmdb_id: int | None = Field(default=None, ge=1, le=9223372036854775807)
    season_number: int | None = Field(default=None, ge=0, le=999)
    expected_directory_id: str | None = Field(
        default=None,
        max_length=256,
        description="可选同 CD2 实例剧根目录稳定对象 ID 断言（仅在双端确认稳定互认时传入）",
    )


class IssueSymptomInput(_OpenRequest):
    category: IssueSymptomCategoryLiteral = "unknown"
    summary: str = Field(default="", max_length=1000)
    episodes: list[int] = Field(default_factory=list, max_length=500)


class IssueCreateRequest(_OpenRequest):
    external_issue_id: str | None = Field(default=None, max_length=128)
    target: IssueTargetInput
    symptom: IssueSymptomInput = Field(default_factory=IssueSymptomInput)
    wait_seconds: int = Field(default=10, ge=0, le=15)
    notify_webhook: bool = True


class IssueBatchCreateRequest(_OpenRequest):
    items: list[IssueCreateRequest] = Field(min_length=1, max_length=20)


class IssueTargetOut(_StrictWhiteListModel):
    show_path: str = ""
    season_path: str = ""
    tmdb_id: int | None = None
    season_number: int | None = None


class IssueResultOut(_StrictWhiteListModel):
    resolution_code: IssueResolutionCodeLiteral
    detected_problems: list[str] = Field(default_factory=list)
    summary: str = ""
    before_season_status: str | None = None
    after_season_status: str | None = None
    local_episode_count: int | None = None
    total_episodes: int | None = None
    missing_episodes: list[int] = Field(default_factory=list)
    duplicate_episodes: list[int] = Field(default_factory=list)
    finished_at: str | None = None


class IssueRecordOut(_StrictWhiteListModel):
    issue_id: str
    external_issue_id: str | None = None
    status: IssueStatusLiteral
    is_terminal: bool
    deduplicated: bool = False
    storage_zone: Literal["source_root", "archive_root"]
    target: IssueTargetOut
    result: IssueResultOut | None = None
    created_at: str
    updated_at: str


class IssueBatchAcceptedOut(_StrictWhiteListModel):
    accepted_count: int = Field(ge=0)
    deduplicated_count: int = Field(ge=0)
    items: list[IssueRecordOut] = Field(default_factory=list)


# ── 3. PT 站影视剧资源检索与裁决 Schema (P01-P05) ─────────────

EpisodeScopeKindLiteral = Literal[
    "movie",
    "single_episode",
    "multi_episode",
    "verified_season_pack",
    "claimed_pack",
    "multi_season",
    "season_only",
    "conflict",
    "unknown",
]


class PtSiteItemOut(_StrictWhiteListModel):
    id: int | str
    name: str
    domain: str = ""
    url: str = ""
    is_active: bool = True
    public: bool = False
    pri: int | None = None
    comment: str = ""


class PtSiteCatalogOut(_StrictWhiteListModel):
    sites: list[PtSiteItemOut] = Field(default_factory=list)
    mp_default_indexer_site_ids: list[int] = Field(default_factory=list)
    mediaflow_anime_site_ids: list[int] = Field(default_factory=list)
    mediaflow_non_anime_site_ids: list[int] = Field(default_factory=list)
    fetched_at: str


class PtSearchRequest(_OpenRequest):
    snapshot_id: str | None = Field(default=None, max_length=64)
    media_type: Literal["tv", "movie"] = "tv"
    tmdb_id: int | None = Field(default=None, ge=1, le=9223372036854775807)
    keyword: str = Field(default="", max_length=256)
    season: int | None = Field(default=None, ge=0, le=999)
    year: str | None = Field(default=None, pattern=r"^\d{4}$")
    aliases: list[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=20)
    expected_total_episodes: int | None = Field(default=None, ge=1, le=2000)

    site_policy: Literal["mp_default", "explicit", "mediaflow_rule"] = "mp_default"
    site_ids: list[Annotated[int, Field(gt=0)]] | None = Field(default=None, max_length=50)
    category: Literal["anime", "non_anime"] | None = None

    keyword_fallback: bool = False
    verify_identity: bool = True
    min_seeders: int = Field(default=0, ge=0)
    min_resolution: Literal["", "480p", "720p", "1080p", "2160p"] = ""
    require_chinese: bool = False
    scope_filter: list[EpisodeScopeKindLiteral] | None = None
    dedup_cross_site: bool = False

    sort_by: Literal[
        "seeders_desc",
        "mp_order",
        "size_asc",
        "size_desc",
        "resolution_desc",
        "score_desc",
    ] = "seeders_desc"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)
    include_arbiter: bool | None = None

    cache_mode: Literal["prefer_cache", "bypass_cache"] = "prefer_cache"
    timeout_seconds: int = Field(default=25, ge=5, le=55)
    fallback_to_async: bool = True


class PtTorrentMetaOut(_StrictWhiteListModel):
    title: str
    subtitle: str = ""
    site_id: int | None = None
    site_name: str = ""
    site_sources: list[str] = Field(default_factory=list)
    size_bytes: int | None = None
    size_display: str | None = None
    seeders: int | None = None
    peers: int | None = None
    grabs: int | None = None
    pubdate: str | None = None
    labels: list[str] = Field(default_factory=list)
    volume_factor: str = ""
    page_url: str | None = None
    has_download_enclosure: bool = False


class PtMediaTagsOut(_StrictWhiteListModel):
    resolution: str | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    hdr: list[str] = Field(default_factory=list)
    has_chinese: bool = False
    release_group: str | None = None


class PtRecognizedMediaOut(_StrictWhiteListModel):
    media_type: str = ""
    tmdb_id: int | None = None
    douban_id: str | None = None
    title: str = ""
    en_title: str = ""
    year: str | None = None


class PtEpisodeScopeOut(_StrictWhiteListModel):
    scope_kind: EpisodeScopeKindLiteral
    season_number: int | None = None
    episodes: list[int] = Field(default_factory=list)
    episode_ranges_text: str = ""
    evidence_source: Literal[
        "file_list",
        "structured_meta",
        "title_inferred",
        "title_claimed",
        "unknown",
    ] = "unknown"
    verify_note: str = ""
    conflict_warning: str | None = None


class PtIdentityCheckOut(_StrictWhiteListModel):
    verified: bool = True
    reason: str = ""


class PtResourceItemOut(_StrictWhiteListModel):
    torrent_fingerprint: str
    data_incomplete: bool = False
    torrent: PtTorrentMetaOut
    media_tags: PtMediaTagsOut
    recognized_media: PtRecognizedMediaOut
    episode_scope: PtEpisodeScopeOut
    identity_check: PtIdentityCheckOut


class PtPackConflictVariantOut(_StrictWhiteListModel):
    count: int
    unit: str
    sites: list[str] = Field(default_factory=list)


class PtPackConflictOut(_StrictWhiteListModel):
    message: str = ""
    candidates: list[PtPackConflictVariantOut] = Field(default_factory=list)


class PtCompletePackConsensusOut(_StrictWhiteListModel):
    has_consensus: bool = False
    count: int | None = None
    unit: str | None = None
    sites: list[str] = Field(default_factory=list)
    matched_torrents: int = 0
    sample: str = ""
    conflict: PtPackConflictOut | None = None


class PtArbiterStatsOut(_StrictWhiteListModel):
    total_verified: int = 0
    verified_season_pack_count: int = 0
    claimed_pack_count: int = 0
    single_or_multi_ep_count: int = 0
    rejected_by_identity_count: int = 0
    returned_sites: list[str] = Field(default_factory=list)


class PtArbiterSummaryOut(_StrictWhiteListModel):
    complete_pack_consensus: PtCompletePackConsensusOut
    max_observed_episode: int | None = None
    covered_episodes_union: list[int] = Field(default_factory=list)
    stats: PtArbiterStatsOut


class PtSearchDataOut(_StrictWhiteListModel):
    status: Literal["completed", "queued", "running"] = "completed"
    job_id: str | None = None
    snapshot_id: str | None = None
    snapshot_expires_at: str | None = None
    arbiter_summary: PtArbiterSummaryOut | None = None
    items: list[PtResourceItemOut] = Field(default_factory=list)


class PtSearchJobCreateRequest(_OpenRequest):
    queries: list[PtSearchRequest] = Field(min_length=1, max_length=20)
    notify_webhook: bool = True


class PtSearchJobQueryResultOut(_StrictWhiteListModel):
    snapshot_id: str | None = None
    snapshot_expires_at: str | None = None
    pagination: OpenApiPaginationMeta | None = None
    index: int
    ok: bool = True
    error_code: str | None = None
    error_message: str | None = None
    query_meta: OpenApiQueryMeta | None = None
    total_matched: int = 0
    arbiter_summary: PtArbiterSummaryOut | None = None
    items: list[PtResourceItemOut] = Field(default_factory=list)


class PtSearchJobOut(_StrictWhiteListModel):
    job_id: str
    status: Literal["queued", "running", "completed", "failed"]
    is_terminal: bool
    total_queries: int
    completed_queries: int
    failed_queries: int
    results: list[PtSearchJobQueryResultOut] = Field(default_factory=list)
    error_message: str | None = None
    created_at: str
    updated_at: str
    finished_at: str | None = None


class PtTorrentAnalyzeItemInput(_StrictWhiteListModel):
    title: str = Field(min_length=1, max_length=1024)
    subtitle: str = Field(default="", max_length=1024)
    size_bytes: int | None = Field(default=None, ge=0)
    seeders: int | None = Field(default=None, ge=0)
    site_name: str = Field(default="", max_length=128)
    tmdb_id: int | None = Field(default=None, ge=1, le=9223372036854775807)


class PtTorrentAnalyzeRequest(_StrictWhiteListModel):
    media_type: Literal["tv", "movie"] = "tv"
    show_title: str = Field(default="", max_length=256)
    aliases: list[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=20)
    tmdb_id: int | None = Field(default=None, ge=1, le=9223372036854775807)
    season: int | None = Field(default=1, ge=0, le=999)
    year: str | None = Field(default=None, pattern=r"^\d{4}$")
    expected_total_episodes: int | None = Field(default=None, ge=1, le=2000)
    torrents: list[PtTorrentAnalyzeItemInput] = Field(min_length=1, max_length=200)


class PtTorrentAnalyzeOut(_StrictWhiteListModel):
    arbiter_summary: PtArbiterSummaryOut | None = None
    items: list[PtResourceItemOut] = Field(default_factory=list)
