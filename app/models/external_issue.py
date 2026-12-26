"""外部系统开放 API 持久化模型 — 黑盒目录异常工单与异步 PT 批量检索任务。

注意：不设置指向 tasks.id 或 season_records.id 的级联删除外键，
确保全量重检或任务重建时外部工单历史与审计回执完整保留。
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def new_issue_id() -> str:
    return f"iss_{uuid4().hex[:20]}"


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
    show_path: Mapped[str] = mapped_column(Text, default="", index=True)
    season_path: Mapped[str] = mapped_column(Text, default="", index=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    season_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    symptom_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(
        String(32), default="queued", index=True
    )  # queued | processing | pending_internal | resolved | rejected | failed
    resolution_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detected_problems_json: Mapped[str] = mapped_column(Text, default="[]")
    before_season_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)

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
