"""独立于扫描任务生命周期的目录清理审计回执与源端实盘目录账本模型 (v2.6.12).

设计目标（对应 R5 / R6 / P1 / P2 / A10 / A11）：
1. 任务删除（DELETE /api/tasks/{id}）仅移除扫描视图，不级联抹除未完成或已完成的目录清理审计回执；
2. 维护按源端分类根路径索引的顶层物理目录账本（路径 + CD2 ID + 状态 + 文件计数 + 核验时间），
   明确区分：仍有视频已纳管、纯附件外壳、同 ID 嵌套目录、季仅附件、空目录、读取失败、待识别。
"""

from __future__ import annotations

import json
import posixpath
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _norm_audit_path(path: str | None) -> str:
    raw = str(path or "").strip().replace("\\", "/").rstrip("/")
    if not raw:
        return ""
    return posixpath.normpath(raw)


class DirectoryCleanupAudit(Base):
    """独立于初检任务的剧集目录归档/收尾/清理审计账本."""

    __tablename__ = "directory_cleanup_audits"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=lambda: uuid4().hex
    )
    source_show_path: Mapped[str] = mapped_column(
        String(1024), index=True, comment="规范化源剧集根目录路径"
    )
    source_scope_root: Mapped[str] = mapped_column(
        String(1024), index=True, default="", comment="所属初检源根或全局源根路径"
    )
    show_name: Mapped[str] = mapped_column(String(512), default="")
    tmdb_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    action: Mapped[str] = mapped_column(
        String(64),
        default="archive_season",
        comment="archive_season / show_root_cleanup / clean_source_redundant / nested_shell_cleanup / directory_merge",
    )
    season_state: Mapped[str] = mapped_column(
        String(32),
        default="none",
        comment="season_archived / season_cleaned / none",
    )
    root_state: Mapped[str] = mapped_column(
        String(32),
        default="root_cleanup_pending",
        comment="root_cleanup_pending / root_cleaned / root_retained_expected / cleanup_failed",
    )
    archive_target_path: Mapped[str] = mapped_column(
        String(1024), default="", comment="已核实对应的归档剧根或归档季路径"
    )
    associated_seasons_json: Mapped[str] = mapped_column(
        Text, default="[]", comment="关联季度列表 JSON，如 [1, 2]"
    )
    detail_json: Mapped[str] = mapped_column(
        Text, default="{}", comment="迁移公共资产、保留文件、阻断原因、批次号等结构化回执"
    )
    origin_task_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, comment="产生该回执的原初检任务 ID（无外键级联删除）"
    )
    last_verified_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class SourceDirectoryLedger(Base):
    """源目录顶层物理目录实盘盘点账本（不把目录数与作品季数混加，读失败绝不标空）."""

    __tablename__ = "source_directory_ledgers"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=lambda: uuid4().hex
    )
    scope_root: Mapped[str] = mapped_column(
        String(1024), index=True, comment="盘点根路径（如 /115/Library_incs/nas/电视剧/综艺）"
    )
    dir_path: Mapped[str] = mapped_column(
        String(1024), index=True, comment="顶层物理目录规范路径"
    )
    dir_name: Mapped[str] = mapped_column(String(512), default="")
    cd2_id: Mapped[str] = mapped_column(
        String(128), default="", comment="CloudDrive2 目录节点 ID（用于改名/移位对账）"
    )
    tmdb_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    ledger_status: Mapped[str] = mapped_column(
        String(32),
        default="unscanned",
        comment="managed / attachment_shell / nested_same_id / season_attachment_only / category_container / empty_dir / read_failed / unscanned / deleted_verified",
    )
    archive_matched: Mapped[bool] = mapped_column(Boolean, default=False)
    archive_show_path: Mapped[str] = mapped_column(String(1024), default="")
    physical_season_count: Mapped[int] = mapped_column(Integer, default=0)
    video_file_count: Mapped[int] = mapped_column(Integer, default=0)
    total_file_count: Mapped[int] = mapped_column(Integer, default=0)
    detail_json: Mapped[str] = mapped_column(
        Text, default="{}", comment="嵌套子路径、失败原因、附件列表、归档季视频数、跨轮差异标记"
    )
    origin_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


async def record_directory_cleanup_audit(
    db: Any,
    *,
    source_show_path: str,
    source_scope_root: str = "",
    show_name: str = "",
    tmdb_id: str | int | None = None,
    action: str = "archive_season",
    season_state: str = "season_archived",
    root_state: str = "root_cleanup_pending",
    archive_target_path: str = "",
    associated_seasons: list[int] | None = None,
    detail: dict[str, Any] | None = None,
    origin_task_id: str | None = None,
) -> DirectoryCleanupAudit | None:
    """幂等更新或创建某源剧集根目录的最新清理/归档收尾审计状态（兼容测试 Mock Session）."""
    if not isinstance(db, AsyncSession):
        return None
    norm_show = _norm_audit_path(source_show_path)
    if not norm_show:
        return None
    norm_scope = _norm_audit_path(source_scope_root)
    now_utc = datetime.now(timezone.utc)
    now_naive = now_utc.replace(tzinfo=None)
    now_iso = now_utc.isoformat(timespec="seconds")
    seasons_clean = sorted({int(s) for s in (associated_seasons or []) if str(s).lstrip("-").isdigit()})
    tid_str = str(tmdb_id).strip() if tmdb_id is not None and str(tmdb_id).strip() else None
    detail_dict = dict(detail or {}) if isinstance(detail, dict) else {}
    event_entry = {
        "event_id": uuid4().hex[:12],
        "timestamp": now_iso,
        "action": action,
        "season_state": season_state,
        "root_state": root_state,
        "source_show_path": norm_show,
        "archive_target_path": _norm_audit_path(archive_target_path),
        "associated_seasons": list(seasons_clean),
        "plan_id": str(detail_dict.get("plan_id") or ""),
        "origin_task_id": origin_task_id or "",
        "reason": str(detail_dict.get("reason") or detail_dict.get("error") or ""),
        "deleted_files": int(detail_dict.get("deleted_files") or 0),
        "deleted_dirs": int(detail_dict.get("deleted_dirs") or 0),
        "migrated_assets": list(detail_dict.get("migrated_assets") or [])[:20],
    }

    existing = (
        await db.scalars(
            select(DirectoryCleanupAudit)
            .where(DirectoryCleanupAudit.source_show_path == norm_show)
            .order_by(DirectoryCleanupAudit.updated_at.desc())
        )
    ).first()

    if existing is not None:
        try:
            prev_seasons = json.loads(existing.associated_seasons_json or "[]")
            if isinstance(prev_seasons, list):
                seasons_clean = sorted(
                    set(seasons_clean) | {int(s) for s in prev_seasons if str(s).lstrip("-").isdigit()}
                )
        except Exception:
            pass
        prev_events: list[dict[str, Any]] = []
        try:
            prev_det = json.loads(existing.detail_json or "{}")
            if isinstance(prev_det, dict) and isinstance(prev_det.get("events"), list):
                prev_events = [e for e in prev_det["events"] if isinstance(e, dict)]
        except Exception:
            prev_events = []
        merged_detail = dict(detail_dict)
        merged_detail["events"] = [*prev_events, event_entry][-50:]
        existing.action = action
        existing.season_state = season_state
        existing.root_state = root_state
        if norm_scope:
            existing.source_scope_root = norm_scope
        if show_name:
            existing.show_name = show_name
        if tid_str:
            existing.tmdb_id = tid_str
        if archive_target_path:
            existing.archive_target_path = _norm_audit_path(archive_target_path)
        existing.associated_seasons_json = json.dumps(seasons_clean, ensure_ascii=False)
        existing.detail_json = json.dumps(merged_detail, ensure_ascii=False)
        if origin_task_id:
            existing.origin_task_id = origin_task_id
        existing.last_verified_at = now_naive
        existing.updated_at = now_naive
        return existing

    init_detail = dict(detail_dict)
    init_detail["events"] = [event_entry]
    entry = DirectoryCleanupAudit(
        id=uuid4().hex,
        source_show_path=norm_show,
        source_scope_root=norm_scope,
        show_name=show_name or posixpath.basename(norm_show),
        tmdb_id=tid_str,
        action=action,
        season_state=season_state,
        root_state=root_state,
        archive_target_path=_norm_audit_path(archive_target_path),
        associated_seasons_json=json.dumps(seasons_clean, ensure_ascii=False),
        detail_json=json.dumps(init_detail, ensure_ascii=False),
        origin_task_id=origin_task_id,
        last_verified_at=now_naive,
    )
    db.add(entry)
    return entry
