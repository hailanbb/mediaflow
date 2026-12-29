"""外部系统开放 API 持久化模型 — 黑盒目录异常工单与异步 PT 批量检索任务。

注意：不设置指向 tasks.id 或 season_records.id 的级联删除外键，
确保全量重检或任务重建时外部工单历史与审计回执完整保留。
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_issue_id() -> str:
    return f"iss_{uuid4().hex[:20]}"


def new_issue_finding_id() -> str:
    return f"fnd_{uuid4().hex[:20]}"


def new_issue_job_id() -> str:
    return f"ijob_{uuid4().hex[:18]}"


def new_issue_action_id() -> str:
    return f"iact_{uuid4().hex[:18]}"


def new_issue_alias_id() -> str:
    return f"ial_{uuid4().hex[:18]}"


def new_pt_job_id() -> str:
    return f"ptjob_{uuid4().hex[:18]}"


class IssueSubmission(Base):
    """单次受理的幂等回执。一个工单可被同一调用方的多个请求或批次复用。"""

    __tablename__ = "open_issue_submissions"

    key_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    issue_ids_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ExternalDirectoryIssue(Base):
    """外部系统提交的剧集目录异常工单（外部仅提单与查结果，内部全权闭环）。"""

    __tablename__ = "external_directory_issues"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_issue_id)
    external_issue_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True, index=True)
    request_hash: Mapped[str] = mapped_column(String(64), default="")
    api_key_id: Mapped[str] = mapped_column(String(64), default="", index=True)

    storage_zone: Mapped[str] = mapped_column(String(32), default="source_root")  # source_root | archive_root
    requested_scope: Mapped[str] = mapped_column(String(32), default="legacy", index=True)  # legacy | show_tree
    requested_show_path: Mapped[str] = mapped_column(Text, default="", index=True)
    show_path: Mapped[str] = mapped_column(Text, default="", index=True)
    season_path: Mapped[str] = mapped_column(Text, default="", index=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    season_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_directory_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    observed_directory_id: Mapped[str | None] = mapped_column(String(256), nullable=True)

    symptom_json: Mapped[str] = mapped_column(Text, default="{}")
    policy_snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    inspection_summary_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(
        String(32), default="queued", index=True
    )  # queued | processing | pending_internal | resolved | rejected | failed
    resolution_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detected_problems_json: Mapped[str] = mapped_column(Text, default="[]")
    before_season_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    worker_lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    worker_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_generation: Mapped[int] = mapped_column(Integer, default=0)
    state_version: Mapped[int] = mapped_column(Integer, default=1)

    notify_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    webhook_status: Mapped[str] = mapped_column(
        String(32), default="not_configured"
    )  # not_configured | pending | sending | delivered | failed | skipped
    webhook_target_url: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utc_now, onupdate=_utc_now, index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExternalIssueAlias(Base):
    """整剧工单外部单号映射（含首次受理主单号与复用别名，支持 I04 精确反查并防止同号改正文）。"""

    __tablename__ = "external_issue_aliases"
    __table_args__ = (
        UniqueConstraint("api_key_id", "external_issue_id", name="uq_issue_alias_key_ext"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_issue_alias_id)
    api_key_id: Mapped[str] = mapped_column(String(64), index=True)
    external_issue_id: Mapped[str] = mapped_column(String(128), index=True)
    issue_id: Mapped[str] = mapped_column(String(36), index=True)
    request_hash: Mapped[str] = mapped_column(String(64), default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, index=True)


class ExternalIssueFinding(Base):
    """整剧异常工单内部核查明细（逐目录/逐季/逐对象证据与复验状态，外部保持黑盒不透出内部结构）。"""

    __tablename__ = "external_issue_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_issue_finding_id)
    issue_id: Mapped[str] = mapped_column(String(36), index=True)
    scope_type: Mapped[str] = mapped_column(String(32), default="season")  # root | season | specials | aux | illegal | container
    season_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relative_path: Mapped[str] = mapped_column(Text, default=".")
    target_path: Mapped[str] = mapped_column(Text, default="")
    rule_code: Mapped[str] = mapped_column(String(64), default="")
    cd2spect_code: Mapped[str] = mapped_column(String(64), default="")
    problem_code: Mapped[str] = mapped_column(String(64), default="", index=True)
    object_key: Mapped[str] = mapped_column(Text, default="")
    finding_status: Mapped[str] = mapped_column(
        String(32), default="confirmed", index=True
    )  # unchecked | confirmed | pending_action | pending_reverify | verified_resolved | waived_no_action | insufficient_evidence
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    action_taken: Mapped[str] = mapped_column(String(64), default="")
    waive_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)


class ExternalIssueJob(Base):
    """整剧异常工单持久化任务队列（支持受理原子入队、重启续跑与局部操作触发的后台复验）。"""

    __tablename__ = "external_issue_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_issue_job_id)
    issue_id: Mapped[str] = mapped_column(String(36), index=True)
    job_type: Mapped[str] = mapped_column(String(32), default="initial_inspect")  # initial_inspect | reverify | verify_action
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)  # queued | running | completed | failed | superseded
    trigger_reason: Mapped[str] = mapped_column(Text, default="")
    affected_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExternalIssueAction(Base):
    """整剧工单受控写动作唯一执行回执（准备/发送中/待核验/已验证/不确定，防止重启重复调用 MP）。"""

    __tablename__ = "external_issue_actions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_issue_action_id)
    issue_id: Mapped[str] = mapped_column(String(36), index=True)
    action_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    action_type: Mapped[str] = mapped_column(String(64), default="")
    target_path: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(
        String(32), default="prepared", index=True
    )  # prepared | dispatching | pending_verify | verified | uncertain | blocked | failed
    expected_files_json: Mapped[str] = mapped_column(Text, default="[]")
    pre_snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    post_snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    receipt_json: Mapped[str] = mapped_column(Text, default="{}")
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OpenPtSearchJob(Base):
    """开放 API 异步 PT 资源检索任务（支持慢查询平滑降级与批量串行节流检索）。"""

    __tablename__ = "open_pt_search_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_pt_job_id)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True, index=True)
    request_hash: Mapped[str] = mapped_column(String(64), default="")
    api_key_id: Mapped[str] = mapped_column(String(64), default="", index=True)

    status: Mapped[str] = mapped_column(
        String(32), default="queued", index=True
    )  # queued | running | completed | failed
    total_queries: Mapped[int] = mapped_column(Integer, default=1)
    completed_queries: Mapped[int] = mapped_column(Integer, default=0)
    failed_queries: Mapped[int] = mapped_column(Integer, default=0)

    queries_json: Mapped[str] = mapped_column(Text, default="[]")
    results_json: Mapped[str] = mapped_column(Text, default="[]")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    notify_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    webhook_status: Mapped[str] = mapped_column(
        String(32), default="not_configured"
    )  # not_configured | pending | sending | delivered | failed | skipped
    webhook_target_url: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
