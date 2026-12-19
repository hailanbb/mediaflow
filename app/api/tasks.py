"""初检任务 CRUD 端点."""

from __future__ import annotations

import json
import logging
import posixpath
import re
import uuid
import time
import hashlib
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Literal

from collections import Counter

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.source_presence import source_entry, record_source_absent
from app.config import get_settings
from app.core.directory_governance import (
    build_physical_dir_entry,
    classify_tmdb_directory_group,
    confirm_directory_group,
    enrich_directory_groups_from_db,
    extract_dir_tmdb_id,
    normalize_dir_path,
    resolve_category_key,
    serialize_directory_group,
    sync_directory_groups_for_task,
)
from app.core.identity_resolver import (
    build_season_mapping_payload,
    get_verified_metadata_snapshot,
    reevaluate_offline_conflict,
    resolve_active_season_mapping,
)
from app.core.inspector import diagnose_season, metadata_reference_note, unverified_metadata_candidates
from app.core.manual_confirmation import (
    evaluate_confirmation_outcome,
    orm_confirmation_to_dict,
    resolve_active_manual_confirmation,
)
from app.database import get_db
from app.models.directory_group import DirectoryGroup
from app.models.manual_confirmation import ManualSeasonConfirmation
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.season_mapping import SeasonMapping
from app.models.task import Task
from app.schemas.common import StatusResponse
from app.schemas.task import TaskCreate, TaskOut, TaskSummary
from app.services.gap_fill_tracker import (
    build_identity_key,
    compute_season_gap_fill_view,
    prefetch_gap_fill_state,
    reconcile_gap_fill_records,
    refresh_task_summary,
    supersede_changed_identity_records,
)

router = APIRouter()
log = logging.getLogger(__name__)


def _task_to_out(task: Task, extra_summary: dict[str, Any] | None = None) -> TaskOut:
    """将 ORM Task 转为 API 输出，解析 summary_json。"""
    summary = None
    if task.summary_json:
        try:
            d = json.loads(task.summary_json)
            if isinstance(d, dict) and extra_summary:
                d = {**d, **extra_summary}
            summary = TaskSummary(**d)
        except Exception:
            pass
    from app.services.task_service import TASK_CANCELLED
    stopping = task.id in TASK_CANCELLED and task.status in ("running", "paused")
    return TaskOut(
        id=task.id,
        name=task.name,
        source_path=task.source_path,
        media_type=task.media_type,
        status="stopping" if stopping else task.status,
        created_at=task.created_at,
        updated_at=task.updated_at,
        summary=summary,
    )


async def _compute_missing_reconcile_map(db: AsyncSession, tasks_list: list[Task]) -> dict[str, dict[str, Any]]:
    """对历史未持久源目录对账字段的任务，执行轻量只读补算（不占用写锁）。"""
    need_ids: list[str] = []
    raw_by_id: dict[str, dict[str, Any]] = {}
    for t in tasks_list:
        if not t.summary_json:
            continue
        try:
            d = json.loads(t.summary_json)
        except Exception:
            continue
        if isinstance(d, dict) and "source_dir_count" not in d:
            need_ids.append(t.id)
            raw_by_id[t.id] = d
    if not need_ids:
        return {}

    from app.core.season_classifier import consolidate_seasons_to_work_records
    from app.services.gap_fill_tracker import compute_directory_reconciliation
    from app.services.source_cleanup_state import pending_root_cleanup_ids

    all_srs = list((await db.execute(select(SeasonRecord).where(SeasonRecord.task_id.in_(need_ids)))).scalars().all())
    all_dgs = list(
        (
            await db.execute(
                select(DirectoryGroup).where(
                    DirectoryGroup.task_id.in_(need_ids),
                    DirectoryGroup.status == "pending_confirm",
                )
            )
        ).scalars().all()
    )
    srs_by_tid: dict[str, list[SeasonRecord]] = {}
    for r in all_srs:
        srs_by_tid.setdefault(r.task_id, []).append(r)
    dg_ids_by_tid: dict[str, set[str]] = {}
    for g in all_dgs:
        dg_ids_by_tid.setdefault(g.task_id, set()).add(g.id)

    out: dict[str, dict[str, Any]] = {}
    terminal_set = {"manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived"}
    for tid in need_ids:
        recs = srs_by_tid.get(tid, [])
        if not recs:
            continue
        p_roots = await pending_root_cleanup_ids(db, recs)
        active_recs = [r for r in recs if r.id in p_roots or r.status not in terminal_set]
        work_recs, counts = consolidate_seasons_to_work_records(active_recs, dg_ids_by_tid.get(tid, set()))
        out[tid] = compute_directory_reconciliation(
            summary_records=recs,
            active_seasons=active_recs,
            work_records=work_recs,
            counts=counts,
            prev_summary=raw_by_id.get(tid),
        )
    return out


@router.get("/", response_model=list[TaskOut])
async def list_tasks(db: AsyncSession = Depends(get_db)) -> list[TaskOut]:
    """列出全部初检任务."""
    result = await db.execute(
        select(Task).order_by(Task.created_at.desc())
    )
    tasks_list = list(result.scalars().all())
    extra_map = await _compute_missing_reconcile_map(db, tasks_list)
    return [_task_to_out(t, extra_map.get(t.id)) for t in tasks_list]


@router.post("/", response_model=TaskOut, status_code=201)
async def create_task(
    body: TaskCreate, db: AsyncSession = Depends(get_db)
) -> TaskOut:
    """创建新的初检任务."""
    name = body.name or PurePosixPath(body.source_path.rstrip("/")).name
    task = Task(
        id=uuid.uuid4().hex,
        name=name,
        source_path=body.source_path,
        media_type=body.media_type,
        status="pending",
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return _task_to_out(task)


class DirectoryLedgerRefreshRequest(BaseModel):
    scope_root: str | None = ""
    refresh_all_known: bool = False


class EmptyShellPreviewRequest(BaseModel):
    paths: list[str] = []
    scope_root: str | None = ""


class EmptyShellExecuteRequest(BaseModel):
    plan_id: str
    selected_paths: list[str] | None = None
    scope_root: str | None = ""


class ClearCleanupAuditsRequest(BaseModel):
    scope_root: str | None = ""
    keep_pending: bool = True
    include_retained: bool = False
    dry_run: bool = False
    expected_audit_version: str | None = ""


@router.get("/audit/directory-ledger")
async def get_global_directory_ledger(
    scope_root: str = "",
    include_deleted: bool = False,
    summary_only: bool = False,
    filter_status: str = "",
    search: str = "",
    archive_match: str = "",
    sort_by: str = "default",
    offset: int = 0,
    limit: int = 0,
    audit_offset: int = 0,
    audit_limit: int = 200,
    audit_state: str = "",
    audit_search: str = "",
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """读取独立于初检任务的实盘物理目录账本与清理审计回执（支持分页、搜索、排序与过滤）."""
    from app.services.directory_ledger_service import query_directory_ledger_and_audits

    return await query_directory_ledger_and_audits(
        db,
        scope_root=scope_root,
        include_deleted=include_deleted,
        summary_only=summary_only,
        filter_status=filter_status,
        search=search,
        archive_match=archive_match,
        sort_by=sort_by,
        offset=offset,
        limit=limit,
        audit_offset=audit_offset,
        audit_limit=audit_limit,
        audit_state=audit_state,
        audit_search=audit_search,
    )


@router.post("/audit/directory-ledger/refresh")
async def refresh_global_directory_ledger_endpoint(
    body: DirectoryLedgerRefreshRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """直接读取 CD2 实时刷新指定源目录范围或全部已登记分类的顶层物理目录账本（R5/A10/A11）."""
    from app.services.directory_ledger_service import (
        refresh_all_known_directory_ledgers,
        refresh_live_directory_ledger,
    )

    settings = get_settings()
    norm_source_root = normalize_dir_path(settings.source_root) if settings.source_root else ""
    req_scope = normalize_dir_path(body.scope_root) if body.scope_root else ""

    if body.refresh_all_known or not req_scope or (norm_source_root and req_scope == norm_source_root):
        try:
            return await refresh_all_known_directory_ledgers(db)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        return await refresh_live_directory_ledger(db, scope_root=req_scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/audit/directory-ledger/inspect")
async def inspect_directory_ledger_item(
    path: str,
    child_offset: int = 0,
    child_limit: int = 80,
    subdir_path: str = "",
) -> dict[str, Any]:
    """实时只读透视单个实盘目录及其直接子目录内容（先全量计数再分页，完整汇报读取错误与深度边界）."""
    from app.services.directory_ledger_service import inspect_directory_contents

    try:
        return await inspect_directory_contents(
            dir_path=path,
            child_offset=child_offset,
            child_limit=child_limit,
            subdir_path=subdir_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 CD2 目录内容失败: {exc}") from exc


@router.post("/audit/directory-ledger/empty-shell/preview")
async def preview_empty_shell_cleanup_endpoint(
    body: EmptyShellPreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """生成零视频空壳/纯空目录安全清理预览计划（含逐文件清单与硬保护拦截）."""
    from app.services.directory_ledger_service import build_empty_shell_cleanup_preview

    try:
        return await build_empty_shell_cleanup_preview(
            db, paths=body.paths, scope_root=body.scope_root or ""
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/audit/directory-ledger/empty-shell/execute")
async def execute_empty_shell_cleanup_endpoint(
    body: EmptyShellExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """按预览令牌执行零视频空壳/纯空目录的由内到外安全清理."""
    from app.services.directory_ledger_service import execute_empty_shell_cleanup_plan

    return await execute_empty_shell_cleanup_plan(
        db,
        plan_id=body.plan_id,
        selected_paths=body.selected_paths,
        scope_root=body.scope_root or "",
    )


@router.post("/audit/directory-ledger/audits/clear")
async def clear_directory_cleanup_audits_endpoint(
    body: ClearCleanupAuditsRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """安全清除本地已完结的历史目录清理审计回执（支持干跑预览与版本核验，绝不删网盘文件）."""
    from app.services.directory_ledger_service import clear_completed_cleanup_audits

    return await clear_completed_cleanup_audits(
        db,
        scope_root=body.scope_root or "",
        keep_pending=body.keep_pending,
        include_retained=body.include_retained,
        dry_run=body.dry_run,
        expected_audit_version=body.expected_audit_version or "",
    )


@router.get("/audit/orphan-directory-groups")
async def get_orphan_directory_groups_audit(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只读核查存量孤儿 DirectoryGroup 记录及其引用关系，不修改数据库 (P2.2)."""
    from app.services.directory_ledger_service import inspect_orphan_directory_groups

    return await inspect_orphan_directory_groups(db)


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(task_id: str, db: AsyncSession = Depends(get_db)) -> TaskOut:
    """获取单个任务."""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    extra_map = await _compute_missing_reconcile_map(db, [task])
    return _task_to_out(task, extra_map.get(task.id))


@router.delete("/{task_id}", response_model=StatusResponse)
async def delete_task(
    task_id: str, db: AsyncSession = Depends(get_db)
) -> StatusResponse:
    """删除任务及其所有关联剧季记录与目录组."""
    from sqlalchemy import delete
    from app.models.season import SeasonRecord
    from app.models.directory_group import DirectoryGroup
    from app.models.operation import OperationLog
    from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun

    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from app.services.task_service import (
        TASK_RUNNING_WORKERS,
        TASK_PROGRESS,
        TASK_CANCELLED,
        TASK_STOP_EVENTS,
    )
    worker = TASK_RUNNING_WORKERS.pop(task_id, None)
    if worker and not worker.done():
        worker.cancel()
    TASK_STOP_EVENTS.pop(task_id, None)
    TASK_CANCELLED.discard(task_id)
    TASK_PROGRESS.pop(task_id, None)

    # R6 / P2.1 / A11: 任务删除只结束扫描视图：
    # 1) 作废并清除短期预览计划令牌，防止已删任务的旧预览令牌被复用为执行授权；
    # 2) 已执行的真实媒体操作回执保留（解除 task_id / season_record_id 绑定，不删除审计历史），
    #    同时独立表 DirectoryCleanupAudit 与 SourceDirectoryLedger 完整留存。
    await db.execute(
        delete(OperationLog).where(
            OperationLog.task_id == task_id,
            OperationLog.status == "previewed",
        )
    )
    await db.execute(
        update(OperationLog)
        .where(OperationLog.task_id == task_id)
        .values(task_id=None, season_record_id=None)
    )
    await db.execute(delete(SeasonRecord).where(SeasonRecord.task_id == task_id))
    await db.execute(delete(DirectoryGroup).where(DirectoryGroup.task_id == task_id))
    await db.execute(delete(GapFillEpisode).where(GapFillEpisode.task_id == task_id))
    await db.execute(delete(GapFillSeasonRun).where(GapFillSeasonRun.task_id == task_id))
    await db.execute(delete(Task).where(Task.id == task_id))
    await db.commit()
    return StatusResponse(ok=True, message="扫描任务视图已删除（独立目录账本与历史清理审计回执已保留）")


@router.get("/{task_id}/directory-ledger")
async def get_task_directory_ledger(
    task_id: str,
    include_deleted: bool = False,
    filter_status: str = "",
    search: str = "",
    archive_match: str = "",
    sort_by: str = "default",
    offset: int = 0,
    limit: int = 0,
    audit_offset: int = 0,
    audit_limit: int = 200,
    audit_state: str = "",
    audit_search: str = "",
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """读取当前任务范围的独立实盘物理目录账本、任务差异对照与清理审计记录（范围由服务端锁定）."""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not str(task.source_path or "").strip():
        raise HTTPException(status_code=400, detail="当前任务未绑定有效源目录路径，无法定位任务实盘范围")
    from app.services.directory_ledger_service import query_directory_ledger_and_audits

    return await query_directory_ledger_and_audits(
        db,
        scope_root=task.source_path,
        include_deleted=include_deleted,
        filter_status=filter_status,
        search=search,
        archive_match=archive_match,
        sort_by=sort_by,
        offset=offset,
        limit=limit,
        audit_offset=audit_offset,
        audit_limit=audit_limit,
        audit_state=audit_state,
        audit_search=audit_search,
        task_id=task.id,
    )


@router.post("/{task_id}/directory-ledger/refresh")
async def refresh_task_directory_ledger_endpoint(
    task_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """实时强读 CD2 刷新本任务源路径的顶层物理目录账本，并同步更新任务头部实盘统计."""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from app.services.directory_ledger_service import refresh_live_directory_ledger

    view = await refresh_live_directory_ledger(
        db, scope_root=task.source_path, task_id=task.id
    )
    summary = await refresh_task_summary(task.id, db)
    await db.commit()
    view["task_summary"] = summary
    return view


class RetryDirectoryRequest(BaseModel):
    path: str


@router.post("/{task_id}/retry-directory")
async def retry_task_directory(
    task_id: str,
    body: RetryDirectoryRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """仅重试指定失败目录范围的初检，成功则更新该范围并保留任务其他目录已核实结果。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS, retry_task_directory_inspection
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="初检正在运行中，请等待当前扫描结束后再重试")
    target_path = normalize_dir_path(body.path or "")
    if not target_path:
        raise HTTPException(status_code=400, detail="请指定需要重试的目录路径")
    try:
        res = await retry_task_directory_inspection(task_id, target_path, db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.refresh(task)
    task_out = _task_to_out(task)
    summary_obj = task_out.summary.model_dump() if task_out.summary else {}
    integrity = summary_obj.get("inspection_integrity") or {}
    still_failed = any(
        normalize_dir_path(fd.get("path") or "") == target_path
        for fd in (integrity.get("failed_directories") or [])
        if isinstance(fd, dict)
    )
    return {
        "ok": not still_failed and not res.root_read_failed,
        "retried_path": target_path,
        "updated_seasons": 0 if res.root_read_failed else len(res.seasons),
        "failed_directories": integrity.get("failed_directories") or [],
        "banner_message": integrity.get("banner_message") or "",
        "errors": res.errors,
        "task": task_out.model_dump(mode="json"),
    }


@router.post("/{task_id}/reinspect", response_model=TaskOut)
async def reinspect_task(
    task_id: str, db: AsyncSession = Depends(get_db)
) -> TaskOut:
    """将任务标记为待重新初检."""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    task.status = "pending"  # type: ignore[assignment]
    # 保留已有 summary_json 作为 fallback 快照，避免重检立即中止时丢失已有数字
    await db.commit()
    await db.refresh(task)
    return _task_to_out(task)



def _safe_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


class _PendingRootSeasonView:
    """只读轻量分类视图：按需单次解析并缓存 JSON 字段，覆盖剧根收尾状态且不污染底层 ORM 实例。"""

    __slots__ = (
        "raw",
        "status",
        "status_detail",
        "_force_root",
        "_evidence",
        "_conflict",
        "_rec_eps",
        "_miss_eps",
        "_dup_eps",
    )

    def __init__(self, raw: SeasonRecord, *, force_pending_root: bool = False) -> None:
        self.raw = raw
        self._force_root = force_pending_root
        self.status = "already_archived" if force_pending_root else raw.status
        self.status_detail = (
            "本季已清理，旧回执显示剧集外层未清完；可继续核验并收尾"
            if force_pending_root
            else raw.status_detail
        )
        self._evidence: dict[str, Any] | None = None
        self._conflict: dict[str, Any] | None = None
        self._rec_eps: list[Any] | None = None
        self._miss_eps: list[Any] | None = None
        self._dup_eps: list[Any] | None = None

    @property
    def evidence_json(self) -> dict[str, Any]:
        if self._evidence is None:
            ev = _safe_json(getattr(self.raw, "evidence_json", None), {})
            ev_dict = dict(ev) if isinstance(ev, dict) else {}
            if self._force_root:
                ev_dict["source_root_followup"] = True
            self._evidence = ev_dict
        return self._evidence

    @property
    def evidence(self) -> dict[str, Any]:
        return self.evidence_json

    @property
    def conflict_json(self) -> dict[str, Any]:
        if self._conflict is None:
            c = _safe_json(getattr(self.raw, "conflict_json", None), {})
            self._conflict = c if isinstance(c, dict) else {}
        return self._conflict

    @property
    def recognized_episodes_json(self) -> list[Any]:
        if self._rec_eps is None:
            v = _safe_json(getattr(self.raw, "recognized_episodes_json", None), [])
            self._rec_eps = v if isinstance(v, list) else []
        return self._rec_eps

    @property
    def missing_episodes_json(self) -> list[Any]:
        if self._miss_eps is None:
            v = _safe_json(getattr(self.raw, "missing_episodes_json", None), [])
            self._miss_eps = v if isinstance(v, list) else []
        return self._miss_eps

    @property
    def duplicate_episodes_json(self) -> list[Any]:
        if self._dup_eps is None:
            v = _safe_json(getattr(self.raw, "duplicate_episodes_json", None), [])
            self._dup_eps = v if isinstance(v, list) else []
        return self._dup_eps

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw, name)


def _format_utc_iso(dt: datetime | None) -> str | None:
    """将数据库 UTC 时间规范化为带 +00:00 偏移的 ISO 字符串，避免 SQLite 丢弃 tzinfo 造成 8 小时显示漂移 (C04)。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


async def _serialize_season_record(
    db: AsyncSession, r: SeasonRecord, *, ledger: dict | None = None,
    preferences: dict[str, str] | None = None, task: Task | None = None,
    precomputed_gap_view: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.core.season_classifier import resolve_record_gap_category
    gap_view = (
        precomputed_gap_view
        if precomputed_gap_view is not None
        else await compute_season_gap_fill_view(db, r, prefetched=ledger)
    )
    gap_cat_info = await resolve_record_gap_category(db, r, preferences=preferences, task=task)
    ev_obj = _safe_json(getattr(r, "evidence_json", None), {})
    ev_dict = ev_obj if isinstance(ev_obj, dict) else {}
    ev_prov = ev_dict.get("evidence_provenance") if isinstance(ev_dict.get("evidence_provenance"), dict) else {}
    last_checked_iso = _format_utc_iso(getattr(r, "last_checked_at", None))
    last_ok_iso = str(ev_prov.get("last_successful_read_at") or "") or (
        last_checked_iso if r.status != "read_failed" else None
    )
    return {
        "id": r.id,
        "show_name": r.show_name,
        "show_path": r.show_path,
        "tmdb_id": r.tmdb_id,
        "season_number": r.season_number,
        "season_path": r.season_path,
        "total_episodes": r.total_episodes,
        "local_episode_count": r.local_episode_count,
        "recognized_episodes": _safe_json(r.recognized_episodes_json, []),
        "missing_episodes": _safe_json(r.missing_episodes_json, []),
        "duplicate_episodes": _safe_json(r.duplicate_episodes_json, []),
        "status": r.status,
        "status_detail": r.status_detail,
        "archive_target_path": r.archive_target_path,
        "season_finished": r.season_finished,
        "evidence": ev_dict,
        "conflict": _safe_json(getattr(r, "conflict_json", None), {}),
        "mapping": _safe_json(getattr(r, "mapping_json", None), {}),
        "gap_fill_state": gap_view,
        "gap_category": gap_cat_info.get("category") or "pending",
        "gap_category_source": gap_cat_info.get("source") or "pending",
        "gap_category_reason": gap_cat_info.get("reason") or "",
        "is_outer_root_followup": bool(
            ev_dict.get("source_root_followup")
            or (ev_dict.get("source_season_cleanup") or {}).get("verified")
        ),
        "last_checked_at": last_checked_iso,
        "last_successful_checked_at": last_ok_iso,
    }


async def _load_task_work_plans(
    db: AsyncSession,
    task: Task,
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """加载任务下全部非终态作品季归并计划，供整表与单季核对共用同一套分组与外层收尾口径。"""
    from app.core.season_classifier import plan_work_season_groups
    from app.models.directory_group import DirectoryGroup
    from app.services.source_cleanup_state import pending_root_cleanup_ids

    terminal_tuple = ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")
    stmt = (
        select(SeasonRecord)
        .where(
            SeasonRecord.task_id == task.id,
            SeasonRecord.status.not_in(tuple(s for s in terminal_tuple if s != "cleaned_redundant")),
        )
        .order_by(SeasonRecord.show_name, SeasonRecord.season_number)
    )
    records = list((await db.execute(stmt)).scalars().all())
    if not records:
        return [], set(), set()

    pending_roots = await pending_root_cleanup_ids(db, records)
    records = [r for r in records if r.status != "cleaned_redundant" or r.id in pending_roots]
    if not records:
        return [], set(), pending_roots

    pending_dg = (
        await db.execute(
            select(DirectoryGroup.id).where(
                DirectoryGroup.task_id == task.id,
                DirectoryGroup.status == "pending_confirm",
            )
        )
    ).scalars().all()
    pending_dir_group_ids = {str(x) for x in pending_dg if x}

    light_records = [
        _PendingRootSeasonView(r, force_pending_root=(r.id in pending_roots))
        for r in records
    ]
    matched_plans = plan_work_season_groups(light_records, pending_dir_group_ids)
    return matched_plans, pending_dir_group_ids, pending_roots


async def _materialize_work_plans(
    db: AsyncSession,
    task: Task,
    matched_plans: list[dict[str, Any]],
    pending_dir_group_ids: set[str],
    pending_roots: set[str],
    *,
    gap_views_by_id: dict[str, dict[str, Any]] | None = None,
    ledger: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """整表与单季核对共用的卡片构卡函数：保证同一时点逐字段完全一致。"""
    from app.core.season_classifier import (
        materialize_work_season_group,
        prefetch_gap_preferences,
    )
    from app.services.gap_fill_tracker import compute_inspection_integrity_summary

    if not matched_plans:
        return []

    gap_views = dict(gap_views_by_id or {})
    need_gap_by_id: dict[str, SeasonRecord] = {}
    primary_raw_list: list[SeasonRecord] = []
    seen_primary_ids: set[str] = set()

    for p in matched_plans:
        raw_primary = getattr(p["primary_rec"], "raw", p["primary_rec"])
        if raw_primary.id not in seen_primary_ids:
            seen_primary_ids.add(raw_primary.id)
            primary_raw_list.append(raw_primary)
        if raw_primary.id not in gap_views:
            need_gap_by_id[raw_primary.id] = raw_primary
        if p["best_cat"] in ("download", "airing") or p["airing_protected"]:
            for it_rec, _, _ in p["active_items"]:
                raw_it = getattr(it_rec, "raw", it_rec)
                if raw_it.id not in gap_views:
                    need_gap_by_id[raw_it.id] = raw_it
        else:
            for it_rec, it_cat, _ in p["items"]:
                if it_cat == "download":
                    raw_it = getattr(it_rec, "raw", it_rec)
                    if raw_it.id not in gap_views:
                        need_gap_by_id[raw_it.id] = raw_it

    if need_gap_by_id:
        missing_gap_list = list(need_gap_by_id.values())
        ledger = await prefetch_gap_fill_state(db, task.id, missing_gap_list)
        for raw_r in missing_gap_list:
            gap_views[raw_r.id] = await compute_season_gap_fill_view(db, raw_r, prefetched=ledger)

    preferences = await prefetch_gap_preferences(db, primary_raw_list)

    work_records: list[dict[str, Any]] = []
    for p in matched_plans:
        raw_primary = getattr(p["primary_rec"], "raw", p["primary_rec"])
        ser = await _serialize_season_record(
            db,
            raw_primary,
            ledger=ledger,
            preferences=preferences,
            task=task,
            precomputed_gap_view=gap_views.get(raw_primary.id),
        )
        if raw_primary.id in pending_roots:
            ser["status"] = "already_archived"
            ser["status_detail"] = "本季已清理，旧回执显示剧集外层未清完；可继续核验并收尾"
            ser["evidence"]["source_root_followup"] = True
        work_records.append(
            materialize_work_season_group(
                p,
                pending_dir_group_ids,
                primary_serialized=ser,
                gap_views_by_id=gap_views,
            )
        )

    raw_summary = _safe_json(task.summary_json, {})
    if isinstance(raw_summary, dict) and isinstance(raw_summary.get("inspection_integrity"), dict):
        compute_inspection_integrity_summary(work_records, raw_summary.get("inspection_integrity"))

    return work_records


@router.get("/{task_id}/seasons")
async def get_task_seasons(
    task_id: str,
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
    *,
    gap_view: Literal["todo", "no_resource", "pushed_pending"] | None = None,
) -> list[dict]:
    """返回作品季清单：先执行轻量跨目录归并与分类筛选，确定命中页签成员后再按需生成完整卡片明细。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    terminal_tuple = ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")
    if status and status in terminal_tuple:
        return []

    from app.core.season_classifier import resolve_group_download_gap_state

    # ── 阶段 1：轻量分类与跨目录全局归并（不执行 _serialize_season_record 重明细生成） ──
    matched_plans, pending_dir_group_ids, pending_roots = await _load_task_work_plans(db, task)
    if not matched_plans:
        return []

    if status:
        status_to_cat = {
            "airing": "airing",
            "archive": "archive",
            "archive_ready": "archive",
            "period_ready": "archive",
            "download": "download",
            "download_needed": "download",
            "period_missing": "download",
            "review": "review",
            "anomaly": "anomaly",
            "held": "held",
        }
        groups = {
            "archive_ready": ("archive_ready", "period_ready"),
            "review_needed": ("review_needed", "period_review", "identity_review", "already_archived"),
            "download_needed": ("download_needed", "period_missing"),
        }
        if status in status_to_cat:
            target_cat = status_to_cat[status]
            matched_plans = [p for p in matched_plans if p["effective_main_category"] == target_cat]
        else:
            allowed_st = groups.get(status, (status,))
            matched_plans = [
                p for p in matched_plans
                if p["effective_status"] in allowed_st and p["effective_main_category"] != "airing"
            ]

    gap_views_by_id: dict[str, dict[str, Any]] = {}
    ledger: dict[str, Any] | None = None

    if gap_view is not None:
        matched_plans = [p for p in matched_plans if p["effective_main_category"] == "download"]
        if not matched_plans:
            return []
        dl_raw_by_id: dict[str, SeasonRecord] = {}
        for p in matched_plans:
            for it_rec, _, _ in p["active_items"]:
                raw_r = getattr(it_rec, "raw", it_rec)
                dl_raw_by_id[raw_r.id] = raw_r
        dl_raw_list = list(dl_raw_by_id.values())
        ledger = await prefetch_gap_fill_state(db, task_id, dl_raw_list)
        for raw_r in dl_raw_list:
            gap_views_by_id[raw_r.id] = await compute_season_gap_fill_view(db, raw_r, prefetched=ledger)
        matched_plans = [
            p
            for p in matched_plans
            if resolve_group_download_gap_state(p, gap_views_by_id).get("view_bucket") == gap_view
        ]

    if not matched_plans:
        return []

    # ── 阶段 2：仅对页签命中作品季预取台账/偏好并生成完整卡片明细（与单季核对共用） ──
    return await _materialize_work_plans(
        db,
        task,
        matched_plans,
        pending_dir_group_ids,
        pending_roots,
        gap_views_by_id=gap_views_by_id,
        ledger=ledger,
    )


@router.get("/{task_id}/seasons/card")
async def get_single_work_season_card(
    task_id: str,
    record_id: str,
    record_ids: str = "",
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只读读取单张已保存作品季卡片与最新任务摘要，用于构卡异常后的无副作用重载（不触发重查）。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    extra_ids = [x.strip() for x in str(record_ids or "").split(",") if x.strip()]
    all_ids = list(dict.fromkeys([str(record_id).strip(), *extra_ids]))
    meta = await _serialize_single_work_record(
        db, task_id, str(record_id).strip(), record_ids=all_ids, return_meta=True
    )
    summary = _safe_json(task.summary_json, {}) if task.summary_json else {}
    return {
        "ok": True,
        "task_id": task_id,
        "record_id": str(record_id).strip(),
        "primary_record_id": meta.get("primary_record_id") or str(record_id).strip(),
        "disposition": meta.get("disposition") or "reload_required",
        "updated_record": meta.get("work_card"),
        "summary": summary if isinstance(summary, dict) else {},
    }


class RecalculateRequest(BaseModel):
    record_ids: list[str] = []
    fetch_remote: bool = False
    mode: Literal["standard", "files_only", "deep"] = "standard"


def _build_cached_meta_from_record(rec: SeasonRecord) -> dict[str, Any]:
    """从已有季记录构造 files_only 轻量核查可复用的元数据快照（不改原资料取证时间）。"""
    ev = _safe_json(getattr(rec, "evidence_json", None), {})
    if not isinstance(ev, dict):
        ev = {}
    b_ev = dict(ev.get("broadcast_evidence") or {}) if isinstance(ev.get("broadcast_evidence"), dict) else {}
    sf = dict(ev.get("source_fusion") or {}) if isinstance(ev.get("source_fusion"), dict) else {}
    info: dict[str, Any] = {
        "total": rec.total_episodes,
        "finished": bool(rec.season_finished) if rec.season_finished is not None else False,
        "season_listed": bool(rec.total_episodes or b_ev),
        "partial_listing": bool(b_ev.get("partial_listing")),
        "broadcast_evidence": b_ev,
        "source_fusion": sf,
        "season_year": str(ev.get("season_year") or b_ev.get("season_year") or ""),
        "episode_titles": dict(ev.get("episode_titles") or b_ev.get("episode_titles") or {}),
        "raw_episodes_brief": list(ev.get("raw_episodes_brief") or []),
        "tmdb_total": ev.get("tmdb_total") or sf.get("tmdb_total"),
        "raw_tmdb_total": ev.get("raw_tmdb_total"),
        "douban_total": ev.get("douban_total") or sf.get("douban_total"),
        "douban_id": sf.get("douban_id"),
        "bound": bool(ev.get("douban_bound") or sf.get("douban_bound")),
        "episodes_from_mp": bool(ev.get("episodes_from_mp")),
        "stale_cache_reused": False,
        "reused_metadata_at": str((ev.get("evidence_provenance") or {}).get("last_successful_read_at") or _format_utc_iso(getattr(rec, "last_checked_at", None)) or ""),
    }
    if ev.get("mp_pack_evidence"):
        info["mp_pack_evidence"] = dict(ev["mp_pack_evidence"])
    return info


async def _apply_in_place_recalculate(
    db: AsyncSession,
    rec: SeasonRecord,
    *,
    fetch_remote: bool = False,
    mode: str = "standard",
    cd2_client=None,
    mp_client=None,
    tmdb_client=None,
    timings_out: dict[str, Any] | None = None,
) -> bool:
    """只读重算单季状态（保留 record.id、不删除源/归档端文件、不修改 manually_handled）。"""
    if rec.status in ("manually_handled", "cleaned_redundant", "source_absent", "archived"):
        return False
    if rec.status == "verified_complete" and not fetch_remote:
        ev_vc = _safe_json(getattr(rec, "evidence_json", None), {})
        dual_vc = (ev_vc.get("dual_archive_info") or {}) if isinstance(ev_vc, dict) else {}
        arc_eps_vc = {int(x) for x in (dual_vc.get("archived_episodes") or []) if str(x).isdigit() and int(x) > 0}
        tot_vc = int(rec.total_episodes or 0)
        src_p_vc = normalize_dir_path(rec.season_path or "")
        dst_p_vc = normalize_dir_path(rec.archive_target_path or "")
        if (
            rec.season_finished is True
            and int(rec.local_episode_count or 0) == 0
            and tot_vc > 0
            and dst_p_vc
            and dst_p_vc != src_p_vc
            and set(range(1, tot_vc + 1)) <= arc_eps_vc
        ):
            rec.status = "already_archived"
            rec.status_detail = (
                f"归档库全 {tot_vc}/{tot_vc} 集正片已齐，"
                "当前源季仅残留元数据附件（无视频文件），可执行「清理已归档源端」回收残留目录。"
            )
            return True
        return False

    recognized = [int(x) for x in _safe_json(rec.recognized_episodes_json, []) if str(x).isdigit()]
    duplicates = [int(x) for x in _safe_json(rec.duplicate_episodes_json, []) if str(x).isdigit()]
    tid_int = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
    active_map = await resolve_active_season_mapping(
        db, tid_int, rec.season_number, rec.show_path, rec.season_path
    )

    diag = None
    remote_error = ""
    if fetch_remote:
        try:
            from app.clients.clouddrive2 import CloudDrive2Client
            from app.clients.moviepilot import MoviePilotClient
            from app.clients.tmdb import TMDBClient
            from app.config import get_settings
            from app.core.inspector import run_inspection

            settings = get_settings()
            owns_cd2 = cd2_client is None
            owns_mp = mp_client is None
            owns_tmdb = tmdb_client is None
            cd2 = cd2_client or CloudDrive2Client()
            mp = mp_client or MoviePilotClient()
            tmdb = tmdb_client or TMDBClient()
            source_absent_closed = False
            try:
                previous_conflict = _safe_json(rec.conflict_json, {})
                if previous_conflict.get("kind") == "post_download_content":
                    from app.services.post_download_review import review_after_download
                    outcome = await review_after_download(db, rec, cd2_client=cd2, mp_client=mp)
                    current_evidence = _safe_json(rec.evidence_json, {})
                    if outcome.get("ok"):
                        current_evidence.pop("last_remote_recheck_error", None)
                    else:
                        current_evidence["last_remote_recheck_error"] = outcome.get("reason") or "补缺后复核未完成"
                    rec.evidence_json = json.dumps(current_evidence, ensure_ascii=False)
                    return bool(outcome.get("ok"))
                cached_meta_arg = None
                if mode == "files_only" and (rec.total_episodes or _safe_json(rec.evidence_json, {}).get("broadcast_evidence")):
                    cached_meta_arg = {int(rec.season_number): _build_cached_meta_from_record(rec)}
                try:
                    res = await run_inspection(
                        task_id=rec.task_id,
                        source_path=rec.show_path,
                        cd2_client=cd2,
                        mp_client=mp,
                        tmdb_client=tmdb,
                        archive_root=settings.archive_root,
                        global_source_root=settings.source_root,
                        only_season_path=rec.season_path,
                        db=db,
                        recheck_mode=mode,
                        cached_season_meta=cached_meta_arg,
                        timings_out=timings_out,
                    )
                except TypeError:
                    res = await run_inspection(
                        task_id=rec.task_id,
                        source_path=rec.show_path,
                        cd2_client=cd2,
                        mp_client=mp,
                        tmdb_client=tmdb,
                        archive_root=settings.archive_root,
                        global_source_root=settings.source_root,
                        only_season_path=rec.season_path,
                        db=db,
                    )
                diag = next((s for s in res.seasons if s.season_path == rec.season_path), None)
                if diag is None and settings.source_root:
                    prior_ev = _safe_json(getattr(rec, "evidence_json", None), {})
                    has_pending_pres = bool(
                        isinstance(prior_ev, dict)
                        and (prior_ev.get("source_root_preservation") or prior_ev.get("source_cleanup_auxiliary"))
                    )
                    try:
                        show_hit = await source_entry(cd2, rec.show_path, settings.source_root)
                    except Exception:
                        show_hit = "unknown"
                    if show_hit is None and not has_pending_pres:
                        await record_source_absent(db, rec, show_absent=True)
                        source_absent_closed = True
                    elif show_hit not in (None, "unknown"):
                        try:
                            season_hit = await source_entry(cd2, rec.season_path, settings.source_root)
                        except Exception:
                            season_hit = "unknown"
                        if season_hit is None:
                            try:
                                res_shell = await run_inspection(
                                    task_id=rec.task_id,
                                    source_path=rec.show_path,
                                    cd2_client=cd2,
                                    mp_client=mp,
                                    tmdb_client=tmdb,
                                    archive_root=settings.archive_root,
                                    global_source_root=settings.source_root,
                                    only_season_path=None,
                                    db=db,
                                    recheck_mode=mode,
                                )
                            except TypeError:
                                res_shell = await run_inspection(
                                    task_id=rec.task_id,
                                    source_path=rec.show_path,
                                    cd2_client=cd2,
                                    mp_client=mp,
                                    tmdb_client=tmdb,
                                    archive_root=settings.archive_root,
                                    global_source_root=settings.source_root,
                                    only_season_path=None,
                                    db=db,
                                )
                            diag = next(
                                (s for s in res_shell.seasons if int(s.season_number) == int(rec.season_number)),
                                None,
                            )
                            if diag is None and res_shell.seasons and not has_pending_pres:
                                await record_source_absent(db, rec, show_absent=False)
                                source_absent_closed = True
            finally:
                if owns_cd2:
                    await cd2.close()
                if owns_mp:
                    await mp.close()
                if owns_tmdb:
                    await tmdb.close()
            if source_absent_closed:
                rec.last_checked_at = datetime.now(timezone.utc)
                return True
        except Exception as exc:
            remote_error = f"{type(exc).__name__}: {exc}"
            log.warning("远程实时核查重算未完成 [任务 %s 季记录 %s (%s)]: %s", rec.task_id, rec.id, rec.show_name, exc, exc_info=True)
            diag = None

    now_dt = datetime.now(timezone.utc)
    if fetch_remote and (diag is None or (diag.evidence or {}).get("meta_status") == "fetch_failed"):
        evidence = _safe_json(getattr(rec, "evidence_json", None), {})
        evidence["last_remote_recheck_error"] = remote_error or ((diag.evidence or {}).get("meta_error") if diag else "") or "未取得本季核查结果"
        rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
        return False
    if diag is not None:
        rec.tmdb_id = diag.tmdb_id
        rec.total_episodes = diag.total_episodes
        rec.local_episode_count = diag.local_episode_count
        rec.recognized_episodes_json = json.dumps(diag.recognized_episodes)
        rec.missing_episodes_json = json.dumps(diag.missing_episodes)
        rec.duplicate_episodes_json = json.dumps(diag.duplicate_episodes)
        rec.status = diag.status
        rec.status_detail = diag.status_detail
        rec.archive_target_path = diag.archive_target_path
        rec.season_finished = diag.season_finished
        rec.evidence_json = json.dumps(diag.evidence or {}, ensure_ascii=False)
        rec.conflict_json = json.dumps(diag.conflict or {}, ensure_ascii=False)
        rec.mapping_json = json.dumps(diag.mapping or {}, ensure_ascii=False)
        rec.last_checked_at = now_dt
        active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, diag.mapping or None)
        await supersede_changed_identity_records(db, rec.task_id, rec.season_path, active_key, rec.id)
        return True

    # 离线 / 仅依据数据库缓存与有效单季映射执行安全只读重算
    conflict = _safe_json(getattr(rec, "conflict_json", None), {})
    evidence = _safe_json(getattr(rec, "evidence_json", None), {})

    # 同季有效人工确认优先于映射重算；否则映射分支提前返回会遗留旧异常证据。
    # 确认仍由 evaluate_confirmation_outcome 检查混放、显式异作品 ID 和集号矛盾。
    manual_conf = await resolve_active_manual_confirmation(
        db,
        tmdb_id=rec.tmdb_id,
        season_number=rec.season_number,
        season_path=rec.season_path,
        show_path=rec.show_path,
    )
    if manual_conf:
        dual_info_mc = (evidence or {}).get("dual_archive_info") or {}
        arc_eps_mc = [int(x) for x in (dual_info_mc.get("archived_episodes") or []) if str(x).isdigit()]
        ms_mc = (evidence or {}).get("mediaserver_check") or {}
        emby_eps_mc = (
            [int(x) for x in (ms_mc.get("season_episodes") or []) if str(x).isdigit()]
            if ms_mc.get("trusted_match") is not False
            else []
        )
        eval_recognized = list(recognized)
        scope_paths_mc = list(manual_conf.get("scope_paths") or [])
        if len(scope_paths_mc) > 1 and rec.task_id:
            peer_rows = list(
                (
                    await db.scalars(
                        select(SeasonRecord).where(
                            SeasonRecord.task_id == rec.task_id,
                            SeasonRecord.season_path.in_(scope_paths_mc),
                        )
                    )
                ).all()
            )
            for pr in peer_rows:
                eval_recognized.extend(
                    int(x) for x in _safe_json(pr.recognized_episodes_json, []) if str(x).isdigit()
                )
            eval_recognized = sorted(set(eval_recognized))
        m_outcome = evaluate_confirmation_outcome(
            conf=manual_conf,
            tmdb_id=rec.tmdb_id,
            season_number=rec.season_number,
            recognized_episodes=eval_recognized,
            archived_episodes=arc_eps_mc,
            emby_episodes=emby_eps_mc,
            duplicate_episodes=duplicates,
            current_total_episodes=rec.total_episodes,
            current_season_finished=rec.season_finished,
            current_status=rec.status,
            current_status_detail=rec.status_detail or "",
            evidence=evidence,
            conflict=conflict if isinstance(conflict, dict) else {},
            pending_dir_group=bool(((evidence or {}).get("directory_group") or {}).get("requires_confirm")),
        )
        rec.status = m_outcome["status"]
        rec.status_detail = m_outcome["status_detail"]
        rec.total_episodes = m_outcome["total_episodes"]
        rec.season_finished = m_outcome["season_finished"]
        rec.missing_episodes_json = json.dumps(m_outcome["missing_episodes"])
        evidence = dict(evidence or {})
        if m_outcome.get("identity_cleared"):
            if isinstance(conflict, dict) and conflict.get("blocking") and conflict.get("kind") != "mixed_works":
                rec.conflict_json = json.dumps(
                    {**conflict, "blocking": False, "resolved_by_manual_confirmation": True},
                    ensure_ascii=False,
                )
            evidence["meta_status"] = "manual_confirmed" if rec.total_episodes else "total_episodes_pending"
        b_ev_mc = dict(evidence.get("broadcast_evidence") or {})
        if manual_conf.get("broadcast_status") == "airing":
            b_ev_mc.update(status="airing", schedule_verified=True, source="manual_confirmation")
            evidence["broadcast_evidence"] = b_ev_mc
        elif manual_conf.get("broadcast_status") == "finished" and not m_outcome["contradiction"].get("has_contradiction"):
            b_ev_mc.update(status="finished", schedule_verified=True, source="manual_confirmation")
            evidence["broadcast_evidence"] = b_ev_mc
        evidence["manual_confirmation"] = {
            **manual_conf,
            "contradiction": m_outcome["contradiction"],
        }
        evidence["last_recalculated_at"] = now_dt.isoformat()
        rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
        if rec.last_checked_at is None:
            rec.last_checked_at = now_dt
        if active_map:
            rec.mapping_json = json.dumps(active_map, ensure_ascii=False)
        active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, active_map)
        await supersede_changed_identity_records(db, rec.task_id, rec.season_path, active_key, rec.id)
        return True

    if active_map:
        target_tid = active_map.get("target_tmdb_id")
        target_sn = int(active_map.get("target_season") or 1)
        cached_m = None
        if target_tid:
            cached_m = await get_verified_metadata_snapshot(
                db, f"tmdb:{int(target_tid)}:S{target_sn}"
            ) or await get_verified_metadata_snapshot(
                db, f"tmdb_season:{int(target_tid)}:S{target_sn}"
            )
        cached_tot = int(cached_m.get("total") or cached_m.get("episode_count") or 0) if cached_m else 0
        tot = active_map.get("expected_total_episodes") or (cached_tot if cached_tot > 0 else rec.total_episodes)
        b_ev = (evidence or {}).get("broadcast_evidence") if isinstance(evidence, dict) else None
        was_verified_airing = (
            rec.status == "airing"
            or (isinstance(b_ev, dict) and b_ev.get("status") in ("airing", "upcoming"))
            or (rec.season_finished is False and rec.total_episodes is not None and rec.status not in ("identity_review", "unknown"))
        )
        default_fin = False if was_verified_airing else True
        finished = bool(
            (cached_m or {}).get("finished", default_fin) if cached_m else default_fin
        )
        rec.total_episodes = tot
        rec.season_finished = finished
        missing = [ep for ep in range(1, tot + 1) if ep not in set(recognized)] if tot else []
        rec.missing_episodes_json = json.dumps(missing)
        new_status, new_detail = diagnose_season(
            recognized=recognized,
            total_episodes=tot,
            season_finished=finished,
            has_duplicates=bool(duplicates),
            duplicate_episodes=duplicates,
            allow_bonus_specials=True,
        )
        rec.status = new_status
        label = active_map.get("target_title") or active_map.get("target_original_title") or f"TMDB:{target_tid}"
        rec.status_detail = f"已按单季跨条目/改绑映射 ({label} S{target_sn:02d}) 重算：{new_detail}"
        rec.mapping_json = json.dumps(active_map, ensure_ascii=False)
        if isinstance(conflict, dict) and conflict.get("blocking"):
            rec.conflict_json = json.dumps(
                {**conflict, "blocking": False, "resolved_by_mapping": True, "previous_conflict": conflict},
                ensure_ascii=False,
            )
        evidence = dict(evidence or {})
        evidence["last_recalculated_at"] = now_dt.isoformat()
        rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
        if rec.last_checked_at is None:
            rec.last_checked_at = now_dt
        active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, active_map)
        await supersede_changed_identity_records(db, rec.task_id, rec.season_path, active_key, rec.id)
        return True

    # 无激活映射：按最新规则重新评估既有冲突/前冲突，消除外文译名误报并保留真实错配拦截
    cached_tv = await get_verified_metadata_snapshot(db, f"tmdb_tv:{int(tid_int)}") if tid_int else None
    cached_aliases = await get_verified_metadata_snapshot(db, f"tmdb_aliases:{int(tid_int)}") if tid_int else None
    if isinstance(cached_aliases, dict) and cached_aliases.get("aliases"):
        cached_tv = dict(cached_tv or {})
        cached_tv["aliases"] = list(
            dict.fromkeys([*(cached_tv.get("aliases") or []), *(cached_aliases.get("aliases") or [])])
        )
        if cached_aliases.get("en_name") and not cached_tv.get("en_name"):
            cached_tv["en_name"] = cached_aliases["en_name"]

    prev_conflict = (conflict or {}).get("previous_conflict") if isinstance(conflict, dict) else None
    candidate_conflict = (
        prev_conflict
        if (isinstance(prev_conflict, dict) and prev_conflict.get("blocking"))
        else (conflict if isinstance(conflict, dict) and conflict.get("blocking") else None)
    )
    conflict_cleared = False
    if isinstance(candidate_conflict, dict) and candidate_conflict.get("blocking"):
        still_blocking, eval_conflict, _ = reevaluate_offline_conflict(
            show_name=rec.show_name,
            tmdb_id=rec.tmdb_id,
            season_number=rec.season_number,
            conflict=candidate_conflict,
            evidence=evidence,
            primary_work_snapshot=cached_tv,
        )
        if still_blocking:
            rec.conflict_json = json.dumps(eval_conflict, ensure_ascii=False)
            rec.mapping_json = "{}"
            rec.status = "identity_review"
            rec.status_detail = eval_conflict.get("reason") or eval_conflict.get("message") or rec.status_detail
            evidence = dict(evidence or {})
            evidence["last_recalculated_at"] = now_dt.isoformat()
            rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
            if rec.last_checked_at is None:
                rec.last_checked_at = now_dt
            active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, None)
            await supersede_changed_identity_records(db, rec.task_id, rec.season_path, active_key, rec.id)
            return True
        rec.conflict_json = "{}"
        conflict_cleared = True

    reference_candidates = unverified_metadata_candidates(evidence, rec.tmdb_id, rec.season_number)
    if reference_candidates:
        rec.status = "unknown"
        rec.total_episodes = None
        rec.season_finished = False
        rec.missing_episodes_json = "[]"
        rec.status_detail = metadata_reference_note(rec.tmdb_id, rec.season_number, reference_candidates, recognized)
        evidence["meta_status"] = "metadata_unverified"
        evidence["broadcast_evidence"] = {
            "status": "evidence_pending", "schedule_verified": False,
            "missing_evidence_reason": "候选资料尚未确认与目录作品对应",
        }
        evidence["matched_work"] = {**(evidence.get("matched_work") or {}), "seasons_present": []}
        evidence["last_recalculated_at"] = now_dt.isoformat()
        rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
        return True

    cached_season = (
        (
            await get_verified_metadata_snapshot(db, f"tmdb:{int(tid_int)}:S{rec.season_number}")
            or await get_verified_metadata_snapshot(db, f"tmdb_season:{tid_int}:S{rec.season_number}")
        )
        if tid_int
        else None
    )
    if cached_season and cached_season.get("candidate_id"):
        cached_season = None
    cached_tot = int(cached_season.get("total") or cached_season.get("episode_count") or 0) if cached_season else 0
    tot = cached_tot if cached_tot > 0 else rec.total_episodes
    finished = bool(cached_season.get("finished", rec.season_finished)) if cached_season else bool(rec.season_finished)
    present_seasons = list(
        (cached_tv or {}).get("seasons")
        or ((evidence or {}).get("matched_work") or {}).get("seasons_present")
        or []
    )
    dual_info = (evidence or {}).get("dual_archive_info") or {}
    archived_eps = {int(x) for x in (dual_info.get("archived_episodes") or []) if str(x).isdigit()}

    evidence = dict(evidence or {})
    b_ev = dict(evidence.get("broadcast_evidence") or {})
    cached_b_ev = dict((cached_season or {}).get("broadcast_evidence") or {}) if isinstance(cached_season, dict) else {}
    orig_fetched_at = b_ev.get("fetched_at") or cached_b_ev.get("fetched_at") or (rec.last_checked_at.isoformat() if rec.last_checked_at else "")
    eff_b_ev = {**cached_b_ev, **b_ev}
    if orig_fetched_at:
        eff_b_ev["fetched_at"] = orig_fetched_at

    # 检查旧排期是否已跨过今日 (Section 3 & Section 4)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    upc_sched = list(eff_b_ev.get("upcoming_schedule") or [])
    if upc_sched:
        past_upc = [x for x in upc_sched if str(x.get("air_date") or "9999-99-99")[:10] <= today_iso]
        if past_upc:
            eff_b_ev["schedule_expired_past_today"] = True
            if len(past_upc) == len(upc_sched) and not finished:
                eff_b_ev["status"] = "evidence_pending"
                eff_b_ev["missing_evidence_reason"] = "上次排期已跨过今日，需重新初检核实最新播期与入库情况"

    # L04: 旧记录仅靠 180 天推定、或只有 season_finished=false 且无核实排期依据时，转入证据待决
    is_legacy_unverified_false = (
        rec.season_finished is False
        and rec.status != "airing"
        and not eff_b_ev.get("schedule_verified")
        and eff_b_ev.get("status") not in ("airing", "upcoming", "finished")
        and not (rec.status == "review_needed" and "连载中" in str(rec.status_detail or ""))
    )
    if (
        eff_b_ev.get("status") == "evidence_pending"
        or eff_b_ev.get("heuristic_180d_blocked")
        or is_legacy_unverified_false
    ):
        pend_reason = eff_b_ev.get("missing_evidence_reason") or "旧记录缺少本季分集播期或终集依据"
        eff_b_ev["status"] = "evidence_pending"
        eff_b_ev["schedule_verified"] = False
        eff_b_ev["missing_evidence_reason"] = pend_reason
        rec.status = "period_review"
        rec.season_finished = False
        rec.missing_episodes_json = "[]"
        rec.status_detail = f"证据待决 · 安全保留：{pend_reason}（已用上次初检资料重新核算）"
    elif tot and tot > 0:
        combined_eps = sorted(set(recognized) | archived_eps) if archived_eps else recognized
        sf_info = (
            (evidence.get("source_fusion") or {})
            if isinstance(evidence.get("source_fusion"), dict)
            else (((cached_season or {}).get("source_fusion") or {}) if isinstance(cached_season, dict) else {})
        )
        sf_db_tot = int(
            sf_info.get("douban_total")
            or ((cached_season or {}).get("douban_total") if isinstance(cached_season, dict) else 0)
            or 0
        )
        sf_tmdb_tot = int(
            sf_info.get("tmdb_total")
            or ((cached_season or {}).get("tmdb_total") if isinstance(cached_season, dict) else 0)
            or tot
            or 0
        )
        if sf_db_tot > 0 and sf_tmdb_tot > sf_db_tot:
            tail_set = set(range(sf_db_tot + 1, sf_tmdb_tot + 1))
            undated_ign = {int(x) for x in (eff_b_ev.get("undated_extra_ignored") or []) if str(x).isdigit()}
            undated_eps = {int(x) for x in (eff_b_ev.get("undated_episodes") or []) if str(x).isdigit()}
            pos_comb = [e for e in combined_eps if isinstance(e, int) and e > 0]
            if (tail_set <= undated_ign or tail_set <= undated_eps) and max(pos_comb, default=0) <= sf_db_tot:
                tot = sf_db_tot
                if isinstance(evidence.get("source_total_conflict"), dict):
                    evidence["source_total_conflict"] = {
                        **evidence["source_total_conflict"],
                        "effective_total": tot,
                        "tail_deferred": True,
                        "tail_basis": f"尾集 {', '.join(f'E{e:02d}' for e in sorted(tail_set))} 因两来源总数冲突且缺少已核实排播日期暂缓补缺",
                    }
        expected_set = set(range(1, tot + 1))
        aired_in_ev = [int(x) for x in (eff_b_ev.get("aired_episodes") or []) if str(x).isdigit() and int(x) > 0]
        if not finished and aired_in_ev:
            missing = [ep for ep in sorted(set(aired_in_ev)) if ep not in set(combined_eps)]
        else:
            missing = [ep for ep in range(1, tot + 1) if ep not in set(combined_eps)]
        rec.total_episodes = tot
        rec.season_finished = finished
        rec.missing_episodes_json = json.dumps(missing)
        try:
            from sqlalchemy import update as _sa_update
            from app.models.gap_fill import GapFillEpisode
            await db.execute(
                _sa_update(GapFillEpisode)
                .where(
                    GapFillEpisode.season_record_id == rec.id,
                    GapFillEpisode.episode_number > tot,
                    GapFillEpisode.state.in_(("low_seeders", "no_qualified_candidate", "zero_hits", "search_error", "pending")),
                )
                .values(state="superseded")
            )
        except Exception:
            pass
        # L06: 仅当已证实本季播毕 (finished=True) 时，才允许提前进入 already_archived 或 archive_ready
        if finished and archived_eps and expected_set <= archived_eps and recognized and set(recognized) <= archived_eps:
            rec.status = "already_archived"
            rec.status_detail = f"归档库已包含源端正片集号 {sorted(set(recognized))}，可复核源端重复版本"
        elif (
            finished
            and rec.status == "archive_check"
            and int(rec.local_episode_count or 0) == 0
            and not recognized
            and archived_eps
            and expected_set <= archived_eps
            and dual_info.get("primary_path")
            and normalize_dir_path(dual_info.get("primary_path") or "") != normalize_dir_path(rec.season_path or "")
        ):
            rec.status = "already_archived"
            rec.status_detail = (
                f"归档库全 {tot}/{tot} 集正片已齐，"
                "当前源季仅残留元数据附件（无视频文件），可执行「清理已归档源端」回收残留目录。"
            )
        elif finished and archived_eps and not missing and not duplicates and (set(recognized) - archived_eps):
            rec.status = "archive_ready"
            rec.status_detail = f"两库合计已齐，源端含增量集 {sorted(set(recognized) - archived_eps)}"
        else:
            new_status, new_detail = diagnose_season(
                recognized=combined_eps,
                total_episodes=tot,
                season_finished=finished,
                has_duplicates=bool(duplicates),
                duplicate_episodes=duplicates,
                allow_bonus_specials=True,
            )
            rec.status = new_status
            rec.status_detail = new_detail
    elif conflict_cleared:
        if present_seasons and rec.season_number not in [int(s) for s in present_seasons if str(s).isdigit()]:
            rec.status = "unknown"
            present_text = "、".join(f"S{int(s):02d}" for s in present_seasons if str(s).isdigit())
            rec.status_detail = f"主条目 TMDB {tid_int or '?'} 仅收录 {present_text}，当前季表未收录 S{rec.season_number:02d}，请人工核对片源来源。"
        elif recognized:
            rec.status = "unknown"
            rec.status_detail = "已解除外文发行名误报冲突，待重新匹配官方集数后核算。"

    if eff_b_ev:
        evidence["broadcast_evidence"] = eff_b_ev
    evidence["last_recalculated_at"] = now_dt.isoformat()
    rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
    rec.mapping_json = "{}"
    if rec.last_checked_at is None:
        rec.last_checked_at = now_dt
    active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, None)
    await supersede_changed_identity_records(db, rec.task_id, rec.season_path, active_key, rec.id)
    return True


async def _rebuild_offline_directory_groups(
    db: AsyncSession,
    task_id: str,
    rows: list[SeasonRecord],
) -> list[dict[str, Any]]:
    """根据任务当前数据库季记录与已有归档库索引快照重建同 TMDB 多目录/异名目录组。"""
    settings = get_settings()
    if not settings.enable_multi_dir_governance:
        synced = await sync_directory_groups_for_task(db, task_id, [])
        return [serialize_directory_group(g) for g in synced]

    existing_groups = list(
        (await db.scalars(select(DirectoryGroup).where(DirectoryGroup.task_id == task_id))).all()
    )
    entries_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}

    # 1. 保留此前初检发现并持久化下来的归档库物理目录及源目录已知的 stable_id（防止离线重算丢失异名归档对比或误变签名失效）
    known_src_stable_ids: dict[tuple[str, str], str] = {}
    for eg in existing_groups:
        try:
            old_entries = json.loads(eg.paths_json or "[]")
        except Exception:
            old_entries = []
        arc_entries = []
        for e in old_entries:
            if not isinstance(e, dict) or not e.get("norm_path"):
                continue
            eside = str(e.get("side") or "")
            epath = normalize_dir_path(e.get("norm_path") or "")
            if eside == "archive":
                arc_entries.append(e)
            elif eside == "source" and e.get("stable_id"):
                known_src_stable_ids[(eg.category_key, epath)] = str(e["stable_id"]).strip()
        if arc_entries:
            entries_by_key.setdefault((eg.category_key, eg.tmdb_id), []).extend(arc_entries)

    # 2. 按当前任务下激活的 SeasonRecord 重建源端物理剧集目录与季集覆盖
    by_show: dict[str, list[SeasonRecord]] = {}
    for rec in rows:
        if rec.status in ("source_absent", "cleaned_redundant", "archived"):
            continue
        by_show.setdefault(normalize_dir_path(rec.show_path), []).append(rec)

    for norm_show, recs in by_show.items():
        if not norm_show:
            continue
        rep = recs[0]
        tid_str = str(rep.tmdb_id or extract_dir_tmdb_id(rep.show_name) or "").strip()
        if not tid_str.isdigit():
            continue
        cat_key = resolve_category_key(norm_show, settings.source_root, settings.archive_root)
        seasons_cov = sorted({int(r.season_number) for r in recs})
        ep_cov = {
            str(r.season_number): sorted(
                {int(x) for x in _safe_json(r.recognized_episodes_json, []) if str(x).isdigit()}
            )
            for r in recs
        }
        entries_by_key.setdefault((cat_key, tid_str), []).append(
            build_physical_dir_entry(
                side="source",
                category=cat_key,
                show_path=norm_show,
                tmdb_id=tid_str,
                stable_id=known_src_stable_ids.get((cat_key, norm_show), ""),
                seasons=seasons_cov,
                episodes_by_season=ep_cov,
            )
        )
        # 若 dual_archive_info 记录了物理归档主目录，一并纳入（仅存在于归档且非源同路径时）
        for r in recs:
            ev = _safe_json(getattr(r, "evidence_json", None), {})
            dual = (ev or {}).get("dual_archive_info") or {}
            p_arc = normalize_dir_path(dual.get("primary_path") or "")
            if p_arc and p_arc != "/" and normalize_dir_path(r.season_path) != norm_show:
                arc_show = normalize_dir_path(p_arc.rsplit("/", 1)[0])
                arc_cat = resolve_category_key(arc_show, settings.source_root, settings.archive_root)
                if arc_show and arc_show != norm_show and arc_cat == cat_key:
                    entries_by_key[(cat_key, tid_str)].append(
                        build_physical_dir_entry(
                            side="archive",
                            category=cat_key,
                            show_path=arc_show,
                            tmdb_id=tid_str,
                            seasons=[r.season_number],
                            episodes_by_season={
                                str(r.season_number): [
                                    int(x) for x in (dual.get("archived_episodes") or []) if str(x).isdigit()
                                ]
                            },
                        )
                    )

    detected: list[dict[str, Any]] = []
    for (_, _), ents in sorted(entries_by_key.items()):
        grp = classify_tmdb_directory_group(ents)
        if grp:
            detected.append(grp)

    synced = await sync_directory_groups_for_task(db, task_id, detected)
    return await enrich_directory_groups_from_db(
        db, task_id, [serialize_directory_group(g) for g in synced]
    )


async def _run_task_reevaluate_impl(
    db: AsyncSession,
    task_id: str,
    req: RecalculateRequest,
) -> dict[str, Any]:
    from app.services.task_service import TASK_RUNNING_WORKERS
    task = await db.get(Task, task_id)
    if task and (task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS):
        raise HTTPException(status_code=409, detail="请在初检结束后重新核查")
    stmt = select(SeasonRecord).where(SeasonRecord.task_id == task_id)
    all_rows = list((await db.execute(stmt)).scalars().all())
    target_set = set(req.record_ids) if req.record_ids else None

    preserved_statuses = ("manually_handled", "cleaned_redundant", "source_absent", "archived")
    terminal_statuses = ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")
    active_before = [r for r in all_rows if r.status not in terminal_statuses]
    before_counts = dict(Counter(r.status for r in active_before))

    previous_statuses = {r.id: r.status for r in all_rows}
    refreshed_ids = set()
    updated_count = 0
    preserved_handled = 0
    changes: list[dict[str, Any]] = []
    remote_failures: list[dict[str, str]] = []
    t0_total = time.monotonic()
    timings_ms: dict[str, Any] = {}
    eligible_targets = [
        r for r in all_rows
        if (target_set is None or r.id in target_set) and r.status not in preserved_statuses
    ]
    shared_cd2 = shared_mp = shared_tmdb = None
    if req.fetch_remote and len(eligible_targets) > 1:
        from app.clients.clouddrive2 import CloudDrive2Client
        from app.clients.moviepilot import MoviePilotClient
        from app.clients.tmdb import TMDBClient
        shared_cd2 = CloudDrive2Client()
        shared_mp = MoviePilotClient()
        shared_tmdb = TMDBClient()
    try:
        for rec in all_rows:
            if target_set is not None and rec.id not in target_set:
                continue
            if rec.status in preserved_statuses:
                preserved_handled += 1
                continue
            prev_status = rec.status
            prev_conflict = _safe_json(getattr(rec, "conflict_json", None), {})
            rec_timings: dict[str, Any] = {}
            _recalc_kwargs: dict[str, Any] = {"fetch_remote": req.fetch_remote}
            if req.mode != "standard":
                _recalc_kwargs["mode"] = req.mode
            if shared_cd2 is not None:
                _recalc_kwargs.update(
                    cd2_client=shared_cd2,
                    mp_client=shared_mp,
                    tmdb_client=shared_tmdb,
                )
            if timings_ms is not None and req.fetch_remote and len(eligible_targets) > 1:
                _recalc_kwargs["timings_out"] = rec_timings
            try:
                recalc_ok = await _apply_in_place_recalculate(db, rec, **_recalc_kwargs)
            except TypeError:
                recalc_ok = await _apply_in_place_recalculate(db, rec, fetch_remote=req.fetch_remote)
            if recalc_ok:
                updated_count += 1
                refreshed_ids.add(rec.id)
                for tk, tv in rec_timings.items():
                    if isinstance(tv, (int, float)):
                        timings_ms[tk] = round(timings_ms.get(tk, 0.0) + float(tv), 1)
                new_conflict = _safe_json(getattr(rec, "conflict_json", None), {})
                if prev_status != rec.status or bool(prev_conflict.get("blocking")) != bool(new_conflict.get("blocking")):
                    changes.append(
                        {
                            "id": rec.id,
                            "show_name": rec.show_name,
                            "season_number": rec.season_number,
                            "before_status": prev_status,
                            "after_status": rec.status,
                            "detail": rec.status_detail,
                        }
                    )
            elif req.fetch_remote:
                ev = _safe_json(rec.evidence_json, {})
                remote_failures.append({"id": rec.id, "error": ev.get("last_remote_recheck_error") or "核查未完成"})
            elif rec.status == "verified_complete":
                preserved_handled += 1
    finally:
        if shared_cd2 is not None:
            await shared_cd2.close()
        if shared_mp is not None:
            await shared_mp.close()
        if shared_tmdb is not None:
            await shared_tmdb.close()

    if target_set is not None and len(target_set) == 1:
        groups = list((await db.scalars(select(DirectoryGroup).where(DirectoryGroup.task_id == task_id))).all())
        dir_groups = await enrich_directory_groups_from_db(
            db, task_id, [serialize_directory_group(g) for g in groups]
        )
    else:
        dir_groups = await _rebuild_offline_directory_groups(db, task_id, all_rows)
    active_after = [r for r in all_rows if r.status not in terminal_statuses]
    after_counts = dict(Counter(r.status for r in active_after))
    t0_commit = time.monotonic()
    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    timings_ms["db_commit_ms"] = round((time.monotonic() - t0_commit) * 1000, 1)
    timings_ms["total_ms"] = round((time.monotonic() - t0_total) * 1000, 1)
    from app.core.season_classifier import get_record_work_context, MODULE_LABELS
    failure_by_id = {row['id']: row['error'] for row in remote_failures}
    record_results = []
    requested_rows = [r for r in all_rows if target_set and r.id in target_set]
    for rec in requested_rows:
        category = 'closed' if rec.status in terminal_statuses else str((await get_record_work_context(db, rec)).get('main_category') or 'anomaly')
        record_results.append(dict(
            id=rec.id, show_name=rec.show_name, season_number=rec.season_number,
            before_status=previous_statuses[rec.id], after_status=rec.status,
            category=category, category_label=MODULE_LABELS.get(category, '已结案'),
            outcome='failed' if rec.id in failure_by_id else ('checked' if rec.id in refreshed_ids else 'skipped'),
            detail=failure_by_id.get(rec.id) or rec.status_detail or '未取得新的判断依据',
        ))
    expired_hint = ""
    for r in active_after:
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        if ((ev_r.get("broadcast_evidence") or {}) if isinstance(ev_r, dict) else {}).get("schedule_expired_past_today"):
            expired_hint = "；部分剧季旧播期已跨过今日，建议点击「重新初检」更新"
            break
    mode_prefix = "已用上次初检资料重新核算" if not req.fetch_remote else "已完成远程重查与重新核算"
    if remote_failures:
        mode_prefix = f"本次有 {len(remote_failures)} 季核查未完成，已保留原判断与文件"
    return {
        "ok": True,
        "updated_count": updated_count,
        "record_results": record_results,
        "remote_failures": remote_failures,
        "preserved_handled": preserved_handled,
        "before_counts": before_counts,
        "after_counts": after_counts,
        "changes": changes,
        "directory_groups": dir_groups,
        "summary": task_summary,
        "timings_ms": timings_ms,
        "server_time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "message": (
            f"{mode_prefix}（重算 {updated_count} 季，状态/冲突变更 {len(changes)} 项，"
            f"保留已处理记录 {preserved_handled} 季，多目录待确认组 {task_summary.get('pending_directory_groups', 0)} 个）{expired_hint}"
        ),
    }


@router.post("/{task_id}/recalculate")
async def recalculate_task(
    task_id: str,
    body: RecalculateRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只读重新核算并按新规则重评估归属提示（保留手动处理、跨条目映射与已推送回执）。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _run_task_reevaluate_impl(db, task_id, body or RecalculateRequest())


@router.post("/{task_id}/reevaluate")
async def reevaluate_task_identities(
    task_id: str,
    body: RecalculateRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只读重新评估本任务归属提示（返回前后状态差异与多目录组级索引，不改动网盘与下载队列）。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _run_task_reevaluate_impl(db, task_id, body or RecalculateRequest())


class DirectoryGroupConfirmRequest(BaseModel):
    mode: str  # "use_archive_target" | "intentional_coexist"
    target_path: str = ""


_LAZY_PROBED_ARCHIVE_GROUP_PATHS: set[tuple[str, str]] = set()


@router.get("/{task_id}/directory-groups")
async def list_task_directory_groups(
    task_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """列出任务下检测到的同 TMDB 多目录 / 异名目录组级复核卡。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    groups = list(
        (
            await db.scalars(
                select(DirectoryGroup)
                .where(DirectoryGroup.task_id == task_id)
                .order_by(DirectoryGroup.status, DirectoryGroup.tmdb_id)
            )
        ).all()
    )

    # 针对历史已落库但归档条目尚未采集季度信息的待确认组，做一次轻量懒探测补齐（无需重跑初检即可展示「已存 S01」）
    settings = get_settings()
    norm_arc_root = normalize_dir_path(settings.archive_root or "") if settings.archive_root else ""
    if groups and settings.cd2_url and settings.cd2_token and norm_arc_root and norm_arc_root != "/":
        need_probe: list[tuple[DirectoryGroup, list[dict[str, Any]]]] = []
        for grp in groups:
            if grp.status != "pending_confirm":
                continue
            try:
                ents = json.loads(grp.paths_json or "[]")
            except Exception:
                ents = []
            if not isinstance(ents, list):
                continue
            has_unprobed = any(
                isinstance(e, dict)
                and e.get("side") == "archive"
                and not e.get("seasons")
                and normalize_dir_path(e.get("norm_path") or "").startswith(norm_arc_root + "/")
                and (grp.id, normalize_dir_path(e.get("norm_path") or "")) not in _LAZY_PROBED_ARCHIVE_GROUP_PATHS
                for e in ents
            )
            if has_unprobed:
                need_probe.append((grp, ents))

        if need_probe:
            from app.clients.clouddrive2 import CloudDrive2Client
            from app.core.directory_governance import probe_archive_entry_seasons
            import inspect as _inspect

            cd2 = CloudDrive2Client()
            any_updated = False
            try:
                for grp, ents in need_probe:
                    grp_changed = False
                    for ent in ents:
                        if not isinstance(ent, dict) or ent.get("side") != "archive" or ent.get("seasons"):
                            continue
                        apath = normalize_dir_path(ent.get("norm_path") or "")
                        if not apath.startswith(norm_arc_root + "/"):
                            continue
                        _LAZY_PROBED_ARCHIVE_GROUP_PATHS.add((grp.id, apath))
                        sns, eps_map = await probe_archive_entry_seasons(cd2, apath)
                        if sns:
                            ent["seasons"] = sns
                            ent["episodes_by_season"] = eps_map
                            grp_changed = True
                    if grp_changed:
                        grp.paths_json = json.dumps(ents, ensure_ascii=False)
                        any_updated = True
                if any_updated and hasattr(db, "commit"):
                    c_res = db.commit()
                    if _inspect.isawaitable(c_res):
                        await c_res
            except Exception:
                pass
            finally:
                await cd2.close()

    enriched = await enrich_directory_groups_from_db(
        db, task_id, [serialize_directory_group(g) for g in groups]
    )
    return {
        "ok": True,
        "groups": enriched,
    }


@router.post("/{task_id}/directory-groups/{group_id}/confirm")
async def confirm_task_directory_group(
    task_id: str,
    group_id: str,
    body: DirectoryGroupConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """确认同一 TMDB 多目录/异名目录的目标归档路径或标记有意共存（绝不自动移动或删除文件）。"""
    task = await db.get(Task, task_id)
    group = await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise HTTPException(status_code=404, detail="多目录确认组不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后确认目录组")
    try:
        updated = await confirm_directory_group(
            db, group, mode=body.mode, target_path=body.target_path
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    summary = await refresh_task_summary(task_id, db)
    await db.commit()
    await db.refresh(updated)
    from app.services.open_issue_service import resolve_linked_external_issues
    raw_grp_paths = _safe_json(updated.paths_json, [])
    grp_show_paths = [
        (p.get("show_path") or p.get("path") or "") if isinstance(p, dict) else str(p)
        for p in (raw_grp_paths if isinstance(raw_grp_paths, list) else [])
    ]
    await resolve_linked_external_issues(
        db, show_paths=grp_show_paths, summary_note="已在内部工作台完成同 TMDB 多目录组确认"
    )
    enriched = await enrich_directory_groups_from_db(
        db, task_id, [serialize_directory_group(updated)]
    )
    return {
        "ok": True,
        "group": enriched[0],
        "summary": summary,
        "message": (
            f"已确认 TMDB {updated.tmdb_id} 目标归档目录：{updated.confirmed_target_path}（未自动移动或删除文件）"
            if updated.confirmation_mode == "use_archive_target"
            else f"已将 TMDB {updated.tmdb_id} 的目录组标记为“有意共存”（仍保留覆盖与清理保护）"
        ),
    }


class DirectoryGroupMergePreviewRequest(BaseModel):
    target_path: str = ""
    source_target_path: str = ""
    season_number: int | None = None
    season_numbers: list[int] | None = None
    all_seasons: bool | None = None
    smart_collision: bool = True
    selected_prefix: str = ""


class DirectoryGroupMergeExecuteRequest(BaseModel):
    plan_id: str = ""
    target_path: str = ""
    source_target_path: str = ""
    season_number: int | None = None
    season_numbers: list[int] | None = None
    all_seasons: bool | None = None
    smart_collision: bool = True
    selected_prefix: str = ""


def _resolve_merge_season_scope(body: DirectoryGroupMergePreviewRequest | DirectoryGroupMergeExecuteRequest) -> tuple[int, list[int] | None, bool]:
    if body.season_numbers:
        return int(body.season_numbers[0]), list(body.season_numbers), False
    if body.all_seasons is not None:
        return int(body.season_number or 1), None, bool(body.all_seasons)
    # 兼容旧 M10 单季调用：仅显式传 season_number 且未传 all_seasons 时按单季处理；否则默认全季
    if body.season_number is not None:
        return int(body.season_number), None, False
    return 1, None, True


@router.post("/{task_id}/directory-groups/{group_id}/merge-preview")
async def preview_task_directory_group_merge(
    task_id: str,
    group_id: str,
    body: DirectoryGroupMergePreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """生成同 TMDB 多目录源端合并与前缀统一的只读预览计划 (M01–M14, v2.5.83 支持全季与空壳自动识别)。"""
    task = await db.get(Task, task_id)
    group = await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise HTTPException(status_code=404, detail="多目录确认组不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后合并目录组")

    from app.core.directory_merge import build_directory_merge_plan
    from app.clients.clouddrive2 import CloudDrive2Client
    eff_sn, eff_sns, eff_all = _resolve_merge_season_scope(body)
    cd2 = CloudDrive2Client()
    try:
        plan = await build_directory_merge_plan(
            db,
            task_id,
            group_id,
            target_path=body.target_path,
            source_target_path=body.source_target_path,
            season_number=eff_sn,
            season_numbers=eff_sns,
            all_seasons=eff_all,
            smart_collision=body.smart_collision,
            selected_prefix=body.selected_prefix,
            cd2_client=cd2,
        )
        await db.commit()
        return {"ok": True, "plan": plan}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await cd2.close()


@router.post("/{task_id}/directory-groups/{group_id}/merge-execute")
async def execute_task_directory_group_merge(
    task_id: str,
    group_id: str,
    body: DirectoryGroupMergeExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一次确认执行源端目录合并、前缀重命名、旧目录清理与云盘刷新 (M01–M14, v2.5.83)。"""
    task = await db.get(Task, task_id)
    group = await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise HTTPException(status_code=404, detail="多目录确认组不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后合并目录组")

    from app.core.directory_merge import build_directory_merge_plan, execute_directory_merge
    from app.clients.clouddrive2 import CloudDrive2Client
    eff_sn, eff_sns, eff_all = _resolve_merge_season_scope(body)
    cd2 = CloudDrive2Client()
    try:
        grp_ev = json.loads(group.evidence_json or "{}") if getattr(group, "evidence_json", None) else {}
        plan = grp_ev.get("latest_merge_plan")
        if not plan or (body.plan_id and plan.get("plan_id") != body.plan_id) or not plan.get("can_execute"):
            plan = await build_directory_merge_plan(
                db,
                task_id,
                group_id,
                target_path=body.target_path,
                source_target_path=body.source_target_path,
                season_number=eff_sn,
                season_numbers=eff_sns,
                all_seasons=eff_all,
                smart_collision=body.smart_collision,
                selected_prefix=body.selected_prefix,
                cd2_client=cd2,
            )

        res = await execute_directory_merge(
            db,
            task_id,
            group_id,
            plan_id=plan.get("plan_id", ""),
            cd2_client=cd2,
        )
        if isinstance(res, dict) and res.get("ok"):
            from app.services.open_issue_service import resolve_linked_external_issues
            raw_grp_paths = _safe_json(group.paths_json, [])
            grp_show_paths = [
                (p.get("show_path") or p.get("path") or "") if isinstance(p, dict) else str(p)
                for p in (raw_grp_paths if isinstance(raw_grp_paths, list) else [])
            ]
            await resolve_linked_external_issues(
                db, show_paths=grp_show_paths, summary_note="已在内部工作台完成同 TMDB 多目录合并清理"
            )
        return res
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await cd2.close()


class DirectoryGroupCleanSeasonRequest(BaseModel):
    season_record_id: str


@router.post("/{task_id}/directory-groups/{group_id}/clean-source-season")
async def clean_directory_group_source_season(
    task_id: str,
    group_id: str,
    body: DirectoryGroupCleanSeasonRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """通过已确认的多目录归档目标，对指定源端单季执行严格覆盖核验与安全清理。"""
    task = await db.get(Task, task_id)
    group = await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise HTTPException(status_code=404, detail="多目录确认组不存在")

    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec or rec.task_id != task_id or str(rec.tmdb_id or '') != str(group.tmdb_id or ''):
        raise HTTPException(status_code=404, detail="源季不属于当前目录组")
    if group.status != "confirmed" or group.confirmation_mode != "use_archive_target" or not group.confirmed_target_path:
        raise HTTPException(status_code=400, detail="该目录组尚未确认唯一的有效归档目标目录，禁止删除源端")

    if group.invalidated_reason:
        raise HTTPException(status_code=400, detail=f"该目录组确认已失效：{group.invalidated_reason}，请先重新确认")

    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="源季记录不存在")

    from app.core.season_classifier import get_record_work_main_category
    if rec.status == "airing" or rec.season_finished is False or (await get_record_work_main_category(db, rec)) == "airing":
        raise HTTPException(status_code=409, detail="当前作品季处于「连载留源」状态，严禁清理源端")

    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        entries = []
    source_paths = {
        normalize_dir_path(e.get("norm_path") or "")
        for e in entries
        if isinstance(e, dict) and e.get("side") == "source"
    }
    if normalize_dir_path(rec.show_path) not in source_paths:
        raise HTTPException(status_code=400, detail="该源季不属于当前目录组的源端路径")

    presence = await reconcile_source_presence(task_id, rec.id, db)
    if presence.get('source_absent'):
        return dict(presence, success=True)
    if rec.status in ('already_archived', 'cleaned_redundant'):
        from app.api.archive import _clean_source_redundant_impl, _ArchiveRequest
        result = await _clean_source_redundant_impl(_ArchiveRequest(season_record_ids=[rec.id]), db)
        return dict(ok=result.ok, success=result.ok, message=result.message)

    settings = get_settings()
    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    norm_archive_root = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""
    norm_src = posixpath.normpath(rec.season_path)
    norm_confirmed_target = posixpath.normpath(group.confirmed_target_path)

    # 门禁 1: 路径隔离与根目录范围检查
    if not norm_source_root or not (norm_src.startswith(norm_source_root + "/") and norm_src != norm_source_root):
        raise HTTPException(status_code=400, detail="源季路径非受控源根严格子目录，安全拦截")

    if not norm_archive_root or not (norm_confirmed_target.startswith(norm_archive_root + "/") and norm_confirmed_target != norm_archive_root):
        raise HTTPException(status_code=400, detail="已确认归档目标非受控归档根严格子目录，安全拦截")

    if norm_src == norm_confirmed_target or norm_src.startswith(norm_confirmed_target + "/") or norm_confirmed_target.startswith(norm_src + "/"):
        raise HTTPException(status_code=400, detail="严重危险拦截：源路径与归档目标路径重叠，拒绝删除")

    # 门禁 2: 实盘文件核验
    from app.clients.clouddrive2 import CloudDrive2Client
    from app.core.episode_parser import is_video_file, is_subtitle_file, parse_episode
    from app.core.inspector import _parse_season_number, _verified_video
    from app.core.segments import segment_number

    cd2 = CloudDrive2Client()
    try:
        target_seasons = await cd2.list_files(norm_confirmed_target, force_refresh=True)
        target_season_dirs = [
            it for it in target_seasons
            if it.get("isDirectory") and _parse_season_number(it.get("name") or "") == rec.season_number
        ]
        if not target_season_dirs:
            raise HTTPException(status_code=400, detail=f"已确认归档目标中未找到第 S{rec.season_number:02d} 季目录，无法核实全季覆盖")
        archive_season_path = target_season_dirs[0]["path"]

        src_files = await cd2.list_files(rec.season_path, force_refresh=True)
        target_files = await cd2.list_files(archive_season_path, force_refresh=True)

        if any(f.get("isDirectory") for f in src_files):
            sub_names = [f["name"] for f in src_files if f.get("isDirectory")]
            raise HTTPException(status_code=400, detail=f"源季内存在子目录 ({sub_names})，需要先人工核实，安全拦截")

        src_video_eps: set[int] = set()
        src_subs: list[dict] = []
        for sf in src_files:
            sf_name = sf.get("name", "")
            if is_video_file(sf_name):
                p_sf = parse_episode(sf_name, sf.get("path", ""), sf.get("size", 0))
                if _verified_video(p_sf, rec.season_number) and not segment_number(sf_name):
                    src_video_eps.update(p_sf.episode_numbers)
                else:
                    raise HTTPException(status_code=400, detail=f"源端含无法确认或分段的正片视频 ({sf_name})，安全拦截")
            elif is_subtitle_file(sf_name):
                src_subs.append(sf)

        target_video_eps: set[int] = set()
        target_sub_sizes = {}
        for tf in target_files:
            if tf.get("isDirectory"):
                continue
            tf_name = tf.get("name", "")
            if is_video_file(tf_name):
                p_tf = parse_episode(tf_name, tf.get("path", ""), tf.get("size", 0))
                if _verified_video(p_tf, rec.season_number) and not segment_number(tf_name):
                    target_video_eps.update(p_tf.episode_numbers)
            elif is_subtitle_file(tf_name):
                target_sub_sizes[tf_name.casefold()] = tf.get("size")

        tot = int(rec.total_episodes or 0)
        if tot <= 0:
            raise HTTPException(status_code=400, detail="该季官方总集数未知，无法断定归档端单独齐全")
        expected_all = set(range(1, tot + 1))
        if not (expected_all <= target_video_eps):
            missing_in_target = sorted(expected_all - target_video_eps)
            raise HTTPException(status_code=400, detail=f"已确认归档目标未全季齐全（缺少集数: {missing_in_target}），不满足删除条件")

        if src_video_eps and not (src_video_eps <= target_video_eps):
            uncovered = sorted(src_video_eps - target_video_eps)
            raise HTTPException(status_code=400, detail=f"源端含有归档目标未包含的集数 {uncovered}，拒绝删除")

        for sub in src_subs:
            s_name = sub.get("name", "")
            if s_name.casefold() not in target_sub_sizes:
                try:
                    await cd2.move_file(sub.get("path"), archive_season_path, skip_existing=True)
                except Exception:
                    pass

        try:
            del_res = await cd2.delete_file(rec.season_path)
            if isinstance(del_res, dict) and not del_res.get("success", True):
                raise HTTPException(status_code=500, detail=f"网盘删除源季目录失败: {del_res.get('message') or '未知错误'}")
            elif del_res is False:
                raise HTTPException(status_code=500, detail="网盘删除源季目录失败")
        except HTTPException:
            raise
        except Exception as del_err:
            raise HTTPException(status_code=500, detail=f"网盘删除源季目录失败: {del_err}")

        op = OperationLog(
            task_id=task_id,
            season_record_id=rec.id,
            action="clean_source_redundant",
            status="completed",
            detail_json=json.dumps({
                "mode": "directory_group_verified_clean",
                "show": rec.show_name,
                "season": rec.season_number,
                "source_path": rec.season_path,
                "archive_target_path": archive_season_path,
                "deleted_video_count": len(src_video_eps),
                "target_video_count": len(target_video_eps),
            }, ensure_ascii=False),
        )
        db.add(op)
        rec.status = "cleaned_redundant"
        rec.status_detail = f"已通过多目录归档覆盖核验清理源端残留（已确认归档目标 {len(target_video_eps)}/{tot} 全季齐全）"
        summary = await refresh_task_summary(task_id, db)
        await db.commit()

        reloaded_group = await db.get(DirectoryGroup, group_id)
        enriched = await enrich_directory_groups_from_db(
            db, task_id, [serialize_directory_group(reloaded_group)] if reloaded_group else []
        )
        return {
            "ok": True,
            "success": True,
            "message": f"已成功安全清理源端 {rec.show_name} S{rec.season_number:02d} 季目录",
            "group": enriched[0] if enriched else None,
            "summary": summary,
        }
    finally:
        await cd2.close()


class SeasonMappingUpsertRequest(BaseModel):
    target_tmdb_id: int | None = None
    target_douban_id: str = ""
    target_season: int = 1
    target_title: str = ""
    target_original_title: str = ""
    search_keywords: list[str] = []
    archive_aliases: list[str] = []
    numbering_mode: str = "independent"
    episode_offset: int = 0
    expected_total_episodes: int | None = None
    mapping_kind: str = "cross_entry_alias"
    evidence_note: str = ""


@router.post("/{task_id}/seasons/{record_id}/season-mapping")
async def upsert_season_mapping(
    task_id: str,
    record_id: str,
    body: SeasonMappingUpsertRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """绑定或确认单季跨条目映射/单季作品改绑（仅影响当前这一季，同剧其他季不受影响）。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    if (body.target_tmdb_id is None or body.target_tmdb_id <= 0) and (
        body.expected_total_episodes is None or body.expected_total_episodes <= 0
    ):
        raise HTTPException(status_code=400, detail="请至少提供有效的目标 TMDB ID 或目标总集数")

    prev_conflict = _safe_json(getattr(rec, "conflict_json", None), {})
    existing_active = (
        await db.execute(
            select(SeasonMapping).where(
                SeasonMapping.scope_key == rec.season_path,
                SeasonMapping.is_active.is_(True),
            )
        )
    ).scalars().all()
    for old_m in existing_active:
        old_m.is_active = False

    src_tid = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
    new_row = SeasonMapping(
        scope_key=rec.season_path,
        source_tmdb_id=src_tid,
        source_season=rec.season_number,
        show_path=rec.show_path,
        season_path=rec.season_path,
        mapping_kind=body.mapping_kind or "cross_entry_alias",
        target_tmdb_id=body.target_tmdb_id,
        target_douban_id=str(body.target_douban_id or "").strip(),
        target_season=max(1, int(body.target_season or 1)),
        target_title=str(body.target_title or "").strip(),
        target_original_title=str(body.target_original_title or "").strip(),
        search_keywords_json=json.dumps([k.strip() for k in body.search_keywords if str(k).strip()], ensure_ascii=False),
        archive_aliases_json=json.dumps([a.strip() for a in body.archive_aliases if str(a).strip()], ensure_ascii=False),
        numbering_mode=body.numbering_mode or "independent",
        episode_offset=int(body.episode_offset or 0),
        expected_total_episodes=body.expected_total_episodes,
        evidence_note=str(body.evidence_note or "").strip(),
        created_by="user",
        is_active=True,
    )
    db.add(new_row)
    await db.flush()

    mapping_payload = build_season_mapping_payload(
        {
            "mapping_id": f"user:{new_row.id}",
            "source_tmdb_id": src_tid,
            "source_season": rec.season_number,
            "mapping_kind": new_row.mapping_kind,
            "target_tmdb_id": new_row.target_tmdb_id,
            "target_douban_id": new_row.target_douban_id,
            "target_season": new_row.target_season,
            "target_title": new_row.target_title,
            "target_original_title": new_row.target_original_title,
            "search_keywords": body.search_keywords,
            "archive_aliases": body.archive_aliases,
            "numbering_mode": new_row.numbering_mode,
            "episode_offset": new_row.episode_offset,
            "expected_total_episodes": new_row.expected_total_episodes,
            "evidence_note": new_row.evidence_note,
            "created_by": "user",
        }
    )

    if isinstance(prev_conflict, dict) and prev_conflict.get("blocking"):
        rec.conflict_json = json.dumps(
            {**prev_conflict, "blocking": False, "resolved_by_mapping": True, "previous_conflict": prev_conflict},
            ensure_ascii=False,
        )

    await _apply_in_place_recalculate(db, rec, fetch_remote=False)
    # _apply_in_place_recalculate 会读 resolve_active_season_mapping 写入 mapping_json；若请求含 expected_total_episodes 一并确保最新
    rec.mapping_json = json.dumps(mapping_payload, ensure_ascii=False)
    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    from app.services.open_issue_service import resolve_linked_external_issues
    await resolve_linked_external_issues(
        db, season_paths=[rec.season_path], summary_note="已在内部工作台确认跨条目/作品季映射"
    )

    return {
        "ok": True,
        "season": await _serialize_season_record(db, rec),
        "summary": task_summary,
        "message": f"已为 {rec.show_name} S{rec.season_number:02d} 单独确认跨条目/作品映射（仅作用于本季）",
    }


@router.delete("/{task_id}/seasons/{record_id}/season-mapping")
async def delete_season_mapping(
    task_id: str,
    record_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一键撤销单季跨条目映射/改绑（仅恢复当前这一季，不影响同剧其他季）。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    rows = (
        await db.execute(
            select(SeasonMapping).where(
                SeasonMapping.scope_key == rec.season_path,
                SeasonMapping.is_active.is_(True),
            )
        )
    ).scalars().all()
    for row in rows:
        row.is_active = False

    # 也标记禁用可能由内置 seed 激活记录（若用户撤销的是 seed 映射，创建一条 is_active=False 用户撤销覆盖或仅清空 mapping_json 后重算）
    seed_override = _safe_json(getattr(rec, "mapping_json", None), {})
    await _apply_in_place_recalculate(db, rec, fetch_remote=False)
    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()

    return {
        "ok": True,
        "season": await _serialize_season_record(db, rec),
        "summary": task_summary,
        "revoked_count": len(rows) or (1 if seed_override else 0),
        "message": f"已撤销 {rec.show_name} S{rec.season_number:02d} 的单季映射，已恢复本季原口径状态",
    }


class ReconcileGapFillRequest(BaseModel):
    season_record_ids: list[str] = []
    force_release_missing: bool = False


@router.post("/{task_id}/reconcile-gap-fill")
async def reconcile_task_gap_fill(
    task_id: str,
    body: ReconcileGapFillRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一键“核对入库”：联合 MP 下载队列、整理队列、下载/转移历史与双库实体文件刷新入库状态。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    req = body or ReconcileGapFillRequest()
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后核对入库并复核")
    reconcile_summary = await reconcile_gap_fill_records(
        db=db,
        task_id=task_id,
        season_record_ids=req.season_record_ids or None,
        force_release_missing=req.force_release_missing,
    )
    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()

    return {
        "ok": True,
        "reconcile": reconcile_summary,
        "summary": task_summary,
        "message": (
            f"核对入库完成：检查 {reconcile_summary['checked_seasons']} 季，"
            f"确认入库 {reconcile_summary['reconciled_in_library']} 集，"
            f"仍在队列/待整理 {reconcile_summary['still_pending']} 集，"
            f"退回待补 {reconcile_summary['released_to_todo']} 集；"
            f"完成补缺后复核 {reconcile_summary['post_review_completed']} 季，"
            f"复核待完成 {reconcile_summary['post_review_pending']} 季（暂不归档或重推）"
        ),
    }


_RECONCILE_JOBS: dict[str, dict[str, Any]] = {}
_RECONCILE_TASK_JOBS: dict[str, str] = {}


def _reconcile_job_path(job_id: str):
    from pathlib import Path
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(job_id or "")) or "unknown"
    return Path(get_settings().data_dir) / "reconcile_jobs" / f"{safe_id}.json"


def _persist_reconcile_job(job_state: dict[str, Any]) -> None:
    try:
        target = _reconcile_job_path(str(job_state.get("job_id") or ""))
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        snapshot = {**job_state, "snapshot_saved": True}
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        job_state["snapshot_saved"] = True
    except (OSError, ValueError, TypeError):
        job_state["snapshot_saved"] = False
        log.exception("核对入库快照写入失败，重启后可能无法恢复该回执，任务 %s", job_state.get("job_id"))


def _load_persisted_reconcile_job(job_id: str) -> dict[str, Any] | None:
    try:
        target = _reconcile_job_path(job_id)
        if not target.exists():
            return None
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return None
        if loaded.get("status") == "running":
            restart_msg = "后台服务在核对期间发生重启，请重新点击「核对入库」"
            loaded.update({
                "status": "failed",
                "stage": restart_msg,
                "error": restart_msg,
                "message": restart_msg,
            })
            _persist_reconcile_job(loaded)
        _RECONCILE_JOBS[job_id] = loaded
        return loaded
    except Exception:
        return None


@router.post("/{task_id}/reconcile-gap-fill-start")
async def start_reconcile_gap_fill(
    task_id: str,
    body: ReconcileGapFillRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """异步启动“核对入库”，立即返回 job_id 供前端轮询进度。"""
    import asyncio
    from app.database import async_session
    from app.services.task_service import TASK_RUNNING_WORKERS

    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后核对入库并复核")

    existing_job_id = _RECONCILE_TASK_JOBS.get(task_id)
    if existing_job_id and existing_job_id in _RECONCILE_JOBS:
        existing = _RECONCILE_JOBS[existing_job_id]
        if existing.get("status") == "running":
            return {"ok": True, **existing}

    req = body or ReconcileGapFillRequest()
    job_id = uuid.uuid4().hex[:12]
    job_state: dict[str, Any] = {
        "job_id": job_id,
        "task_id": task_id,
        "status": "running",
        "stage": "正在启动核对入库任务...",
        "current": 0,
        "total": 0,
        "current_show": "",
        "percent": 2,
        "message": "",
        "reconcile": None,
        "summary": None,
        "error": None,
    }
    _RECONCILE_JOBS[job_id] = job_state
    _RECONCILE_TASK_JOBS[task_id] = job_id
    _persist_reconcile_job(job_state)

    def _on_progress(prog: dict[str, Any]) -> None:
        job_state.update({
            "stage": prog.get("stage") or job_state["stage"],
            "current": prog.get("current", 0),
            "total": prog.get("total", 0),
            "current_show": prog.get("current_show", ""),
            "percent": prog.get("percent", job_state["percent"]),
        })

    async def _runner() -> None:
        try:
            async with async_session() as bg_db:
                reconcile_summary = await reconcile_gap_fill_records(
                    db=bg_db,
                    task_id=task_id,
                    season_record_ids=req.season_record_ids or None,
                    force_release_missing=req.force_release_missing,
                    progress_cb=_on_progress,
                )
                task_summary = await refresh_task_summary(task_id, bg_db)
                await bg_db.commit()
                msg = (
                    f"核对入库完成：检查 {reconcile_summary['checked_seasons']} 季，"
                    f"确认入库 {reconcile_summary['reconciled_in_library']} 集，"
                    f"仍在队列/待整理 {reconcile_summary['still_pending']} 集，"
                    f"退回待补 {reconcile_summary['released_to_todo']} 集；"
                    f"完成补缺后复核 {reconcile_summary['post_review_completed']} 季，"
                    f"复核待完成 {reconcile_summary['post_review_pending']} 季（暂不归档或重推）"
                )
                job_state.update({
                    "status": "completed",
                    "stage": "核对入库完成",
                    "percent": 100,
                    "reconcile": reconcile_summary,
                    "summary": task_summary,
                    "message": msg,
                })
                _persist_reconcile_job(job_state)
        except Exception as exc:
            job_state.update({
                "status": "failed",
                "stage": f"核对入库失败: {exc}",
                "error": str(exc),
                "message": f"核对入库失败: {exc}",
            })
            _persist_reconcile_job(job_state)

    asyncio.create_task(_runner())
    return {"ok": True, **job_state}


@router.get("/{task_id}/reconcile-gap-fill-status/{job_id}")
async def get_reconcile_gap_fill_status(task_id: str, job_id: str) -> dict[str, Any]:
    """查询“核对入库”后台任务实时进度。"""
    job = _RECONCILE_JOBS.get(job_id) or _load_persisted_reconcile_job(job_id)
    if not job or job.get("task_id") != task_id:
        raise HTTPException(status_code=404, detail="核对任务不存在或已过期")
    return {"ok": True, **job}


@router.post("/{task_id}/seasons/{record_id}/handled", response_model=StatusResponse)
async def mark_season_handled(task_id: str, record_id: str, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    """用户确认手动处置完成后，从当前任务所有清单中隐藏该季。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")
    if rec.status == "manually_handled":
        return StatusResponse(ok=True, message="该条目已标记为手动处理")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后标记手动处理")
    from app.core.season_classifier import get_record_work_context
    work = await get_record_work_context(db, rec)
    work_cat = work.get("main_category")
    if work.get("airing_protected"):
        raise HTTPException(status_code=409, detail="连载留源剧季无需且不可标记为手动处理")
    recognized = json.loads(rec.recognized_episodes_json or "[]")
    is_anomaly = (
        work_cat == "anomaly"
        or rec.status in ("already_archived", "unknown", "archive_check", "period_review", "identity_review")
        or (not rec.total_episodes and rec.status != "airing")
        or (rec.status not in ("archive_ready", "airing") and bool(rec.total_episodes) and max(recognized, default=0) > rec.total_episodes)
    )
    if not is_anomaly:
        raise HTTPException(status_code=409, detail="仅异常剧集可标记为手动处理")
    part_ids = list(work.get("participating_record_ids") or [record_id])
    if record_id not in part_ids:
        part_ids.append(record_id)
    previous = rec.status
    changed = await db.execute(update(SeasonRecord).where(
        SeasonRecord.id.in_(part_ids), SeasonRecord.task_id == task_id
    ).values(status="manually_handled"))
    if not changed.rowcount:
        await db.refresh(rec)
        if rec.status != "manually_handled":
            raise HTTPException(status_code=409, detail="条目状态已更新，请刷新清单")
    if changed.rowcount:
        part_rows = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.id.in_(part_ids)))).all())
        for pr in part_rows:
            db.add(OperationLog(
                task_id=task_id, season_record_id=pr.id, action="manually_handled", status="completed",
                detail_json=json.dumps({"season_path": pr.season_path, "show_name": pr.show_name,
                                        "season_number": pr.season_number, "previous_status": previous}, ensure_ascii=False),
            ))
    await db.refresh(rec)
    from app.api.archive import _refresh_task_summary
    await _refresh_task_summary(task_id, db)
    await db.commit()
    from app.services.open_issue_service import resolve_linked_external_issues
    handled_paths = [pr.season_path for pr in part_rows] if changed.rowcount else [rec.season_path]
    await resolve_linked_external_issues(
        db, season_paths=handled_paths, summary_note="已在内部工作台标记为手动处理完成"
    )
    return StatusResponse(ok=True, message="已标记为手动处理，并从任务清单中移除")


class ManualConfirmRequest(BaseModel):
    confirm_current_identity: bool = False
    target_tmdb_id: int | None = None
    target_season: int | None = None
    target_title: str = ""
    target_first_air_year: str = ""
    douban_url: str = ""
    douban_id: str = ""
    episode_mapping: dict[str, int] | None = None
    apply_file_changes: bool = True
    correction_fingerprint: str = ""
    total_episodes: int | None = None
    broadcast_status: str = "unknown"  # "finished" | "airing" | "unknown"
    note: str = ""


class HoldSeasonRequest(BaseModel):
    reason: str = ""


class RefreshModifiedRequest(BaseModel):
    record_ids: list[str] = []
    paths: list[str] = []


async def _collect_work_season_records(db: AsyncSession, rec: SeasonRecord) -> tuple[list[SeasonRecord], dict[str, Any]]:
    from app.core.season_classifier import get_record_work_context
    work = await get_record_work_context(db, rec)
    part_ids = list(work.get("participating_record_ids") or [rec.id])
    if rec.id not in part_ids:
        part_ids.append(rec.id)
    rows = list(
        (
            await db.scalars(
                select(SeasonRecord).where(
                    SeasonRecord.task_id == rec.task_id,
                    SeasonRecord.id.in_(part_ids),
                )
            )
        ).all()
    )
    return (rows or [rec]), work


async def _build_correction_plan_for_record(
    db: AsyncSession,
    rec: SeasonRecord,
    body: ManualConfirmRequest,
    cd2: Any = None,
) -> tuple[dict[str, Any], str | None]:
    import re
    from app.core.directory_merge import list_files_robust
    from app.core.episode_parser import extract_douban_subject_id
    from app.core.manual_confirmation import build_manual_correction_plan

    douban_sid = extract_douban_subject_id(body.douban_url) or extract_douban_subject_id(body.douban_id)

    plan_args = dict(
        show_name=rec.show_name, show_path=rec.show_path or "", season_path=rec.season_path or "",
        current_tmdb_id=rec.tmdb_id, current_season=rec.season_number,
        target_tmdb_id=body.target_tmdb_id, target_title=body.target_title,
        target_first_air_year=body.target_first_air_year, target_season=body.target_season,
        douban_id=douban_sid, episode_mapping=body.episode_mapping,
    )
    draft = build_manual_correction_plan(**plan_args)
    if not (draft.get("identity_changed") or draft.get("season_changed") or body.episode_mapping):
        # 纯事实确认不访问云盘，避免把云盘响应延迟混入保存资料。
        return draft, douban_sid

    from app.clients.clouddrive2 import CloudDrive2Client
    owned_client = cd2 is None
    if owned_client:
        cd2 = CloudDrive2Client()
    try:
        # 两处目录都必须读取成功。读取失败不能冒充“无文件变更”。
        root_entries = await list_files_robust(cd2, rec.show_path)
        season_files = await list_files_robust(cd2, rec.season_path)
        db_siblings = list((await db.scalars(select(SeasonRecord).where(
            SeasonRecord.task_id == rec.task_id, SeasonRecord.show_path == rec.show_path,
            SeasonRecord.season_number != rec.season_number,
        ))).all())
        sibling_seasons = {f"Season {sib.season_number}" for sib in db_siblings}
        for entry in root_entries:
            match = re.match(r"(?i)^(?:Season\s*|S)(\d{1,2})$", entry.get("name", ""))
            if entry.get("isDirectory") and match and int(match.group(1)) != int(rec.season_number):
                sibling_seasons.add(entry["name"])
        plan = build_manual_correction_plan(**plan_args, season_files=season_files,
                                            sibling_seasons=sorted(sibling_seasons))
        inventory = sorted((
            {k: entry.get(k) for k in ("path", "name", "isDirectory", "size", "id", "modified")}
            for entry in season_files
        ), key=lambda entry: str(entry.get("path") or entry.get("name")))
        basis = {k: v for k, v in plan.items() if k != "plan_id"}
        basis["source_inventory"] = inventory
        plan["correction_fingerprint"] = hashlib.sha256(
            json.dumps(basis, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        return plan, douban_sid
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="无法读取修正范围，请稍后重新预览；未执行文件修改") from exc
    finally:
        if owned_client:
            await cd2.close()


@router.post("/{task_id}/seasons/{record_id}/manual-confirm/preview")
async def preview_manual_season_confirmation(
    task_id: str,
    record_id: str,
    body: ManualConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """预览人工确认与单季实物修正计划（展示新剧名、目标目录、文件名变化和预计模块，不写入）。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    if body.total_episodes is not None and body.total_episodes <= 0:
        raise HTTPException(status_code=400, detail="本季总集数必须为大于 0 的正整数或留空表示尚不清楚")

    part_rows, work = await _collect_work_season_records(db, rec)
    scope_paths = [r.season_path for r in part_rows if r.season_path]
    union_rec: set[int] = set()
    union_arc: set[int] = set()
    union_emby: set[int] = set()
    union_dups: set[int] = set()
    pending_dg = False
    for r in part_rows:
        union_rec.update(int(x) for x in _safe_json(r.recognized_episodes_json, []) if str(x).isdigit() and int(x) > 0)
        union_dups.update(int(x) for x in _safe_json(r.duplicate_episodes_json, []) if str(x).isdigit() and int(x) > 0)
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        dual_r = (ev_r.get("dual_archive_info") or {}) if isinstance(ev_r, dict) else {}
        union_arc.update(int(x) for x in (dual_r.get("archived_episodes") or []) if str(x).isdigit() and int(x) > 0)
        ms_r = (ev_r.get("mediaserver_check") or {}) if isinstance(ev_r, dict) else {}
        if ms_r.get("trusted_match") is not False:
            union_emby.update(int(x) for x in (ms_r.get("season_episodes") or []) if str(x).isdigit() and int(x) > 0)
        if ((ev_r.get("directory_group") or {}) if isinstance(ev_r, dict) else {}).get("requires_confirm"):
            pending_dg = True

    eff_tid = body.target_tmdb_id or (int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None)
    eff_sn = body.target_season or rec.season_number
    draft_conf = {
        "identity_confirmed": bool(body.confirm_current_identity or body.target_tmdb_id),
        "confirmed_tmdb_id": eff_tid,
        "confirmed_season_number": eff_sn,
        "confirmed_total_episodes": body.total_episodes,
        "broadcast_status": body.broadcast_status or "unknown",
        "note": body.note,
    }
    outcome = evaluate_confirmation_outcome(
        conf=draft_conf,
        tmdb_id=eff_tid,
        season_number=eff_sn,
        recognized_episodes=sorted(union_rec),
        archived_episodes=sorted(union_arc),
        emby_episodes=sorted(union_emby),
        duplicate_episodes=sorted(union_dups),
        current_total_episodes=rec.total_episodes,
        current_season_finished=rec.season_finished,
        current_status=rec.status,
        current_status_detail=rec.status_detail or "",
        evidence=_safe_json(getattr(rec, "evidence_json", None), {}),
        conflict=_safe_json(getattr(rec, "conflict_json", None), {}),
        pending_dir_group=pending_dg,
    )

    correction_plan, douban_sid = await _build_correction_plan_for_record(db, rec, body, cd2=None)

    return {
        "ok": True,
        "scope_paths": scope_paths,
        "recognized_episodes": sorted(union_rec),
        "archived_episodes": sorted(union_arc),
        "emby_episodes": sorted(union_emby),
        "douban_id": douban_sid or "",
        "correction_plan": correction_plan,
        "predicted_category": outcome["predicted_category"],
        "predicted_category_label": outcome["predicted_category_label"],
        "predicted_status": outcome["status"],
        "predicted_detail": outcome["status_detail"],
        "blocking_reason": outcome["blocking_reason"],
        "contradiction": outcome["contradiction"],
    }


# 单进程内的进行中互斥与只读进度；不充当跨进程锁或断点续做凭证。
_MANUAL_SAVE_PROGRESS: dict[tuple[str, str], dict[str, Any]] = {}


@router.get("/{task_id}/seasons/{record_id}/manual-confirm/progress")
async def manual_confirmation_progress(task_id: str, record_id: str) -> dict[str, Any]:
    state = _MANUAL_SAVE_PROGRESS.get((task_id, record_id))
    if not state:
        return {"running": False, "known": False}
    return {**{k: v for k, v in state.items() if k not in ("started", "ended")}, "known": True,
            "elapsed_seconds": round(state.get("ended", time.monotonic()) - state["started"], 1)}


@router.post("/{task_id}/seasons/{record_id}/manual-confirm")
async def save_manual_season_confirmation(
    task_id: str, record_id: str, body: ManualConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    key = (task_id, record_id)
    if _MANUAL_SAVE_PROGRESS.get(key, {}).get("running"):
        raise HTTPException(status_code=409, detail="本条目正在保存，请等待回执，不要重复提交")
    for previous in list(_MANUAL_SAVE_PROGRESS):
        if len(_MANUAL_SAVE_PROGRESS) < 128:
            break
        if not _MANUAL_SAVE_PROGRESS[previous].get("running"):
            del _MANUAL_SAVE_PROGRESS[previous]
    state = {"running": True, "started": time.monotonic(), "stage": "正在核对确认范围",
             "completed": 0, "total": 0}
    _MANUAL_SAVE_PROGRESS[key] = state
    try:
        result = await _save_manual_season_confirmation(task_id, record_id, body, db)
        state["stage"] = "保存完成" if result.get("ok") else "修正未完成，请核查回执"
        state["ok"] = bool(result.get("ok"))
        return result
    except Exception:
        state.update(stage="保存未完成，请核查结果后再操作", ok=False)
        raise
    finally:
        state["running"] = False
        state["ended"] = time.monotonic()
        log.info("人工确认保存结束：耗时 %.2f 秒，阶段=%s，文件进度=%s/%s",
                 time.monotonic() - state["started"], state["stage"], state["completed"], state["total"])


async def _save_manual_season_confirmation(
    task_id: str,
    record_id: str,
    body: ManualConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """保存单季人工确认事实；若有身份/季号/映射修正则同步执行实物迁移改名、NFO与台账迁移并核验分流 (G17-G19)。"""
    from app.core.manual_confirmation import execute_manual_correction_plan
    from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
    from app.services.gap_fill_tracker import build_identity_key

    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后保存人工确认")

    if body.total_episodes is not None and body.total_episodes <= 0:
        raise HTTPException(status_code=400, detail="本季总集数必须为大于 0 的正整数或留空表示尚不清楚")

    from app.core.episode_parser import extract_douban_subject_id
    douban_sid = extract_douban_subject_id(body.douban_url) or extract_douban_subject_id(body.douban_id)

    has_any_choice = bool(
        body.confirm_current_identity
        or (body.target_tmdb_id and body.target_tmdb_id > 0)
        or (body.target_season and int(body.target_season) != int(rec.season_number))
        or (body.total_episodes is not None and body.total_episodes > 0)
        or body.broadcast_status in ("finished", "airing")
        or bool(douban_sid)
        or bool(body.episode_mapping)
    )
    if not has_any_choice:
        raise HTTPException(
            status_code=400,
            detail="请至少明确确认一项事实（如当前作品与季号正确、豆瓣条目、本季总集数或播出状态），全未选择不能作为有效确认提交",
        )

    part_rows, _ = await _collect_work_season_records(db, rec)
    scope_paths = [r.season_path for r in part_rows if r.season_path]
    union_rec = sorted({
        int(x)
        for r in part_rows
        for x in _safe_json(r.recognized_episodes_json, [])
        if str(x).isdigit() and int(x) > 0
    })

    # 1. 生成并可选执行单季实物修正计划（仅在身份/名称/季号/集号映射变更且 apply_file_changes=True 时写文件 · G17/G18/G19）
    old_season_path = rec.season_path
    old_show_path = rec.show_path
    old_identity_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number)
    correction_receipt: dict[str, Any] = {"has_file_changes": False, "ok": True}

    from app.clients.clouddrive2 import CloudDrive2Client

    cd2_fix: CloudDrive2Client | None = None
    needs_fs_check = bool(
        body.apply_file_changes
        and (
            (body.target_tmdb_id and str(body.target_tmdb_id) != str(rec.tmdb_id or ""))
            or bool((body.target_title or "").strip())
            or (body.target_season and int(body.target_season) != int(rec.season_number or 0))
            or bool(body.episode_mapping)
        )
    )
    if needs_fs_check:
        cd2_fix = CloudDrive2Client()
    try:
        state = _MANUAL_SAVE_PROGRESS.get((task_id, record_id))
        if state is not None:
            state["stage"] = "正在核验文件修正范围" if needs_fs_check else "正在保存资料确认"
        correction_plan, _ = await _build_correction_plan_for_record(db, rec, body, cd2=cd2_fix)
        if body.apply_file_changes and correction_plan.get("has_file_changes"):
            if not body.correction_fingerprint or body.correction_fingerprint != correction_plan.get("correction_fingerprint"):
                raise HTTPException(status_code=409, detail="文件修正范围尚未确认或已经变化，请重新预览后确认")
            def report_progress(stage: str, completed: int, total: int) -> None:
                state = _MANUAL_SAVE_PROGRESS.get((task_id, record_id))
                if state is not None:
                    state.update(stage=stage, completed=completed, total=total)
            exec_res = await execute_manual_correction_plan(correction_plan, cd2_client=cd2_fix,
                                                            progress=report_progress)
            correction_receipt = {**correction_plan, **exec_res}
            if not exec_res.get("ok"):
                # 部分失败：记录已完成与剩余步骤，保持「修正未完成」，绝不假装成功
                ev_fail = _safe_json(getattr(rec, "evidence_json", None), {})
                if not isinstance(ev_fail, dict):
                    ev_fail = {}
                ev_fail["correction_state"] = {
                    "plan_id": correction_plan.get("plan_id"),
                    "completed_steps": exec_res.get("completed_steps") or [],
                    "remaining_steps": exec_res.get("remaining_steps") or [],
                    "errors": exec_res.get("errors") or [],
                }
                rec.status = "correction_incomplete"
                rec.status_detail = f"修正未完成：已完成 {len(exec_res.get('completed_steps') or [])} 步，剩余 {len(exec_res.get('remaining_steps') or [])} 步待恢复"
                rec.evidence_json = json.dumps(ev_fail, ensure_ascii=False)
                await refresh_task_summary(task_id, db)
                await db.commit()
                return {
                    "ok": False,
                    "partial_failure": True,
                    "correction_receipt": correction_receipt,
                    "message": rec.status_detail,
                }

            # 实物修正核验通过：更新记录路径、身份与季号，并迁移关联补缺台账/回执 (G17, G18)
            rec.show_name = correction_plan["new_show_name"]
            rec.show_path = correction_plan["new_show_path"]
            rec.season_path = correction_plan["new_season_path"]
            rec.season_number = int(correction_plan["new_season_number"])
            if correction_plan.get("new_tmdb_id"):
                rec.tmdb_id = str(correction_plan["new_tmdb_id"])

            new_identity_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number)
            # 迁移补缺分集台账与批次运行记录，保留原身份关联以防重发已受理下载
            if old_season_path:
                gf_eps = list((await db.scalars(
                    select(GapFillEpisode).where(
                        GapFillEpisode.task_id == task_id,
                        GapFillEpisode.season_path == old_season_path.rstrip("/"),
                    )
                )).all())
                for gfe in gf_eps:
                    gfe.season_path = rec.season_path.rstrip("/")
                    gfe.season_number = rec.season_number
                    gfe.show_name = rec.show_name
                    gfe.tmdb_id = rec.tmdb_id
                    if new_identity_key != old_identity_key:
                        gfe.identity_key = new_identity_key
                        gfe.reason = f"{gfe.reason or ''} [原身份:{old_identity_key}]".strip()

                gf_runs = list((await db.scalars(
                    select(GapFillSeasonRun).where(
                        GapFillSeasonRun.task_id == task_id,
                        GapFillSeasonRun.season_path == old_season_path.rstrip("/"),
                    )
                )).all())
                for gfr in gf_runs:
                    gfr.season_path = rec.season_path.rstrip("/")
                    gfr.season_number = rec.season_number
                    gfr.show_name = rec.show_name
                    gfr.tmdb_id = rec.tmdb_id
                    if new_identity_key != old_identity_key:
                        gfr.identity_key = new_identity_key

            # 更新 scope_paths 指向新路径
            scope_paths = [rec.season_path if p == old_season_path else p for p in scope_paths]
    finally:
        if cd2_fix is not None:
            await cd2_fix.close()

    state = _MANUAL_SAVE_PROGRESS.get((task_id, record_id))
    if state is not None:
        state["stage"] = "正在保存确认并更新分流"

    # 若用户在人工确认中修正了目标 TMDB ID 或季号（跨条目映射），同步写入 SeasonMapping
    cur_tid_int = int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None
    is_remapped = bool(
        (body.target_tmdb_id and body.target_tmdb_id != cur_tid_int)
        or (body.target_season and int(body.target_season) != int(rec.season_number))
        or bool(douban_sid)
    )
    if is_remapped and (body.target_tmdb_id or douban_sid):
        for r in part_rows:
            old_maps = (
                await db.scalars(
                    select(SeasonMapping).where(
                        SeasonMapping.scope_key == r.season_path,
                        SeasonMapping.is_active.is_(True),
                    )
                )
            ).all()
            for om in old_maps:
                om.is_active = False
            db.add(
                SeasonMapping(
                    scope_key=r.season_path,
                    source_tmdb_id=cur_tid_int,
                    source_season=r.season_number,
                    show_path=r.show_path,
                    season_path=r.season_path,
                    mapping_kind="manual_confirm_remap",
                    target_tmdb_id=int(body.target_tmdb_id or cur_tid_int or 0) or None,
                    target_douban_id=douban_sid or "",
                    target_season=int(body.target_season or r.season_number),
                    target_title=str(body.target_title or "").strip(),
                    expected_total_episodes=body.total_episodes,
                    evidence_note=str(body.note or "").strip(),
                    created_by="user",
                    is_active=True,
                )
            )
        await db.flush()

    eff_tid = body.target_tmdb_id or cur_tid_int
    eff_sn = int(body.target_season or rec.season_number)

    # 停用同作用范围的旧 ManualSeasonConfirmation
    lookup_paths = list(set(scope_paths + ([old_season_path] if old_season_path else [])))
    old_confs = (
        await db.scalars(
            select(ManualSeasonConfirmation).where(
                ManualSeasonConfirmation.is_active.is_(True),
                ManualSeasonConfirmation.season_path.in_(lookup_paths),
            )
        )
    ).all()
    for oc in old_confs:
        oc.is_active = False

    new_conf = ManualSeasonConfirmation(
        scope_key=rec.season_path,
        task_id=task_id,
        season_record_id=rec.id,
        show_path=rec.show_path,
        season_path=rec.season_path,
        scope_paths_json=json.dumps(scope_paths, ensure_ascii=False),
        show_name=rec.show_name,
        tmdb_id=str(rec.tmdb_id or ""),
        season_number=rec.season_number,
        identity_confirmed=bool(body.confirm_current_identity or body.target_tmdb_id or douban_sid),
        confirmed_tmdb_id=eff_tid,
        confirmed_season_number=eff_sn,
        confirmed_total_episodes=body.total_episodes,
        broadcast_status=body.broadcast_status if body.broadcast_status in ("finished", "airing") else "unknown",
        note=str(body.note or "").strip(),
        source="manual_confirmation",
        recognized_snapshot_json=json.dumps(union_rec),
        is_active=True,
    )
    db.add(new_conf)
    await db.flush()

    # 若此前同卡合并了多个目录的集数，对主记录与关联记录同步更新
    for r in part_rows:
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        if isinstance(ev_r, dict):
            ev_r.pop("hold_for_task", None)
            ev_r.pop("correction_state", None)
            if douban_sid:
                ev_r["douban_binding"] = {"subject_id": douban_sid, "season_number": eff_sn}
            if correction_receipt.get("has_file_changes"):
                ev_r["last_correction_receipt"] = {
                    "plan_id": correction_receipt.get("plan_id"),
                    "old_show_path": old_show_path,
                    "old_season_path": old_season_path,
                    "new_show_path": rec.show_path,
                    "new_season_path": rec.season_path,
                    "moved_count": len(correction_receipt.get("completed_steps") or []),
                    "updated_nfos": correction_receipt.get("updated_nfos") or [],
                }
            r.evidence_json = json.dumps(ev_r, ensure_ascii=False)
        await _apply_in_place_recalculate(db, r, fetch_remote=False)

    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    await db.refresh(rec)
    from app.services.open_issue_service import resolve_linked_external_issues
    await resolve_linked_external_issues(
        db, season_paths=[rec.season_path], summary_note="已在内部工作台保存人工确认与集数/身份校准"
    )

    from app.core.season_classifier import get_record_work_context
    updated_work = await get_record_work_context(db, rec)
    cat_key = str(updated_work.get("main_category") or "anomaly")
    from app.core.manual_confirmation import CATEGORY_LABELS
    cat_label = CATEGORY_LABELS.get(cat_key, cat_key)

    recorded_parts: list[str] = []
    if new_conf.identity_confirmed:
        recorded_parts.append(f"作品归属 TMDB:{eff_tid or '原目录'} S{eff_sn:02d}")
    if douban_sid:
        recorded_parts.append(f"豆瓣:{douban_sid}")
    if new_conf.confirmed_total_episodes:
        recorded_parts.append(f"本季共 {new_conf.confirmed_total_episodes} 集")
    if new_conf.broadcast_status == "finished":
        recorded_parts.append("已播毕")
    elif new_conf.broadcast_status == "airing":
        recorded_parts.append("仍在连载")
    if correction_receipt.get("has_file_changes"):
        recorded_parts.append(f"已迁移改名 {len(correction_receipt.get('completed_steps') or [])} 个文件")

    return {
        "ok": True,
        "confirmation": orm_confirmation_to_dict(new_conf),
        "correction_receipt": correction_receipt,
        "season": updated_work,
        "summary": task_summary,
        "target_category": cat_key,
        "target_category_label": cat_label,
        "message": f"已保存人工确认（{' · '.join(recorded_parts)}），当前条目已更新至「{cat_label}」",
    }


@router.delete("/{task_id}/seasons/{record_id}/manual-confirm")
async def revoke_manual_season_confirmation(
    task_id: str,
    record_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """撤销单季人工确认，按当前可用证据重新计算分流（不删除文件）。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后撤销人工确认")

    part_rows, _ = await _collect_work_season_records(db, rec)
    scope_paths = [r.season_path for r in part_rows if r.season_path]

    confs = (
        await db.scalars(
            select(ManualSeasonConfirmation).where(
                ManualSeasonConfirmation.is_active.is_(True),
                ManualSeasonConfirmation.season_path.in_(scope_paths),
            )
        )
    ).all()
    for c in confs:
        c.is_active = False

    # 同时停用由 manual_confirm_remap 写入的单季映射
    remap_rows = (
        await db.scalars(
            select(SeasonMapping).where(
                SeasonMapping.scope_key.in_(scope_paths),
                SeasonMapping.mapping_kind == "manual_confirm_remap",
                SeasonMapping.is_active.is_(True),
            )
        )
    ).all()
    for rm in remap_rows:
        rm.is_active = False
    await db.flush()

    for r in part_rows:
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        if isinstance(ev_r, dict):
            ev_r.pop("manual_confirmation", None)
            if ev_r.get("meta_status") in ("manual_confirmed", "total_episodes_pending"):
                ref_cands = unverified_metadata_candidates(ev_r, r.tmdb_id, r.season_number)
                ev_r["meta_status"] = "metadata_unverified" if ref_cands else "no_candidate"
                r.total_episodes = None
                r.season_finished = False
            b_ev_r = ev_r.get("broadcast_evidence")
            if isinstance(b_ev_r, dict) and b_ev_r.get("source") == "manual_confirmation":
                b_ev_r["status"] = "evidence_pending"
                b_ev_r["schedule_verified"] = False
            r.evidence_json = json.dumps(ev_r, ensure_ascii=False)
        await _apply_in_place_recalculate(db, r, fetch_remote=False)

    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    from app.core.season_classifier import get_record_work_context
    updated_work = await get_record_work_context(db, rec)
    return {
        "ok": True,
        "revoked_count": len(confs),
        "season": updated_work,
        "summary": task_summary,
        "message": f"已撤销 {rec.show_name} S{rec.season_number:02d} 的人工确认，已按当前可用证据重新分流",
    }


@router.post("/{task_id}/seasons/{record_id}/hold")
async def hold_season_for_task(
    task_id: str,
    record_id: str,
    body: HoldSeasonRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """暂不处理，不再提示：移出本轮五模块待办计数，保留原问题与原状态，已扫描总量不变。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后操作暂不处理")

    part_rows, work = await _collect_work_season_records(db, rec)
    scope_paths = [r.season_path for r in part_rows if r.season_path]
    now_iso = datetime.now(timezone.utc).isoformat()
    req_reason = (body.reason if body else "") or rec.status_detail or "本轮暂不处理，安全保留原样"

    hold_payload = {
        "active": True,
        "task_id": task_id,
        "held_at": now_iso,
        "reason": req_reason,
        "original_status": rec.status,
        "original_detail": rec.status_detail,
        "original_sub_category": work.get("anomaly_sub_category") or "pending_evidence",
        "scope_paths": scope_paths,
    }
    for r in part_rows:
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        if not isinstance(ev_r, dict):
            ev_r = {}
        ev_r["hold_for_task"] = hold_payload
        r.evidence_json = json.dumps(ev_r, ensure_ascii=False)

    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    return {
        "ok": True,
        "hold_info": hold_payload,
        "summary": task_summary,
        "message": f"已将 {rec.show_name} S{rec.season_number:02d} 移入「暂不处理」（可随时恢复处理）",
    }


@router.delete("/{task_id}/seasons/{record_id}/hold")
async def restore_held_season(
    task_id: str,
    record_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """从「暂不处理」恢复处理，根据当前证据重新分流且不产生重复主卡。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")

    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后恢复处理")

    part_rows, _ = await _collect_work_season_records(db, rec)
    for r in part_rows:
        ev_r = _safe_json(getattr(r, "evidence_json", None), {})
        if isinstance(ev_r, dict):
            ev_r.pop("hold_for_task", None)
            r.evidence_json = json.dumps(ev_r, ensure_ascii=False)
        await _apply_in_place_recalculate(db, r, fetch_remote=False)

    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()
    from app.core.season_classifier import get_record_work_context
    restored_work = await get_record_work_context(db, rec)
    return {
        "ok": True,
        "season": restored_work,
        "summary": task_summary,
        "message": f"已恢复 {rec.show_name} S{rec.season_number:02d} 的待办处理",
    }


@router.post("/{task_id}/retry-failed")
async def retry_task_failed_seasons(
    task_id: str,
    body: RecalculateRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """仅重试本任务中初检请求失败/超时的剧季及其关联记录，不无差别重跑已成功剧季。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后重试失败项")

    all_rows = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.task_id == task_id))).all())
    req_ids = set((body.record_ids if body else []) or [])
    target_ids: list[str] = []
    for r in all_rows:
        if r.status in ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived"):
            continue
        ev = _safe_json(getattr(r, "evidence_json", None), {})
        is_failed = (
            (ev.get("meta_status") in ("fetch_failed", "query_failed"))
            or bool(ev.get("last_remote_recheck_error"))
            or bool(((ev.get("broadcast_evidence") or {}) if isinstance(ev, dict) else {}).get("last_check_incomplete"))
        )
        if (req_ids and r.id in req_ids) or (not req_ids and is_failed):
            target_ids.append(r.id)

    if not target_ids:
        return {
            "ok": True,
            "updated_count": 0,
            "remote_failures": [],
            "succeeded_ids": [],
            "message": "当前没有需要重试的失败项",
        }

    res = await _run_task_reevaluate_impl(
        db, task_id, RecalculateRequest(record_ids=target_ids, fetch_remote=True)
    )
    failed_id_set = {f["id"] for f in (res.get("remote_failures") or [])}
    res["succeeded_ids"] = [rid for rid in target_ids if rid not in failed_id_set]
    res["retried_ids"] = target_ids
    return res


@router.post("/{task_id}/seasons/{record_id}/reconcile-source")
async def reconcile_source_presence(task_id: str, record_id: str, db: AsyncSession = Depends(get_db)):
    """五模块共用的外部删除对账；仅强读源目录和更新记录，不删移媒体。"""
    task = await db.get(Task, task_id)
    rec = await db.get(SeasonRecord, record_id)
    if not task or not rec or rec.task_id != task_id:
        raise HTTPException(status_code=404, detail="剧季记录不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    from app.api.archive import _RECOMMENDED_TASK_LOCKS
    lock = _RECOMMENDED_TASK_LOCKS.get(task_id)
    if task.status in ('running', 'paused', 'stopping') or task_id in TASK_RUNNING_WORKERS or (lock and lock.locked()):
        raise HTTPException(status_code=409, detail="当前任务正在处理，请完成后核对源目录")
    from app.clients.clouddrive2 import CloudDrive2Client
    cd2 = CloudDrive2Client()
    try:
        settings = get_settings()
        root = settings.source_root
        arc = (settings.archive_root or '').rstrip('/')
        if arc and (rec.season_path == arc or rec.season_path.startswith(arc + '/')):
            raise ValueError('记录指向归档库，不能按源目录对账')
        if await source_entry(cd2, rec.season_path, root) is not None:
            return dict(
                ok=True,
                source_absent=False,
                reconcile_outcome="still_exists",
                checked_path=rec.season_path,
                message="原源目录仍存在，本次没有改动。未改变记录或文件。",
            )
        ev = _safe_json(rec.evidence_json, {})
        if ev.get('source_root_preservation') or ev.get('source_cleanup_auxiliary'):
            return dict(
                ok=False,
                source_absent=False,
                reconcile_outcome="outer_shell_pending",
                checked_path=rec.season_path,
                show_path=rec.show_path,
                message="本季目录已不存在，剧集外层或附件保全回执仍待核实；请查看外层，不必重新删除本季。",
            )
        if rec.status in ('already_archived', 'cleaned_redundant') and await source_entry(cd2, rec.show_path, root) is not None:
            return dict(
                ok=False,
                source_absent=False,
                reconcile_outcome="outer_shell_pending",
                checked_path=rec.season_path,
                show_path=rec.show_path,
                message="本季目录已不存在，剧集外层仍在；请查看外层继续收尾，不必重新删除本季。",
            )
        if rec.status != 'source_absent':
            await record_source_absent(db, rec, show_absent=await source_entry(cd2, rec.show_path, settings.source_root) is None)
            await refresh_task_summary(task_id, db)
            await db.commit()
        return dict(
            ok=True,
            source_absent=True,
            reconcile_outcome="confirmed_absent",
            checked_path=rec.season_path,
            message="原目录已不存在，本条已移出待办。未执行删除，下载任务保持原状，归档状态未改变。",
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=f"源端读取失败，保留待办：{exc}") from exc
    finally:
        await cd2.close()


@router.post("/{task_id}/refresh-modified")
async def refresh_task_modified_scope(
    task_id: str,
    body: RefreshModifiedRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """按需刷新用户在外部修改过的文件、目录或 TMDB ID 范围（自动发现同父目录下改名后的新路径，不默认重跑整任务）。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from app.services.task_service import TASK_RUNNING_WORKERS
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="请在初检结束后刷新修改结果")

    all_rows = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.task_id == task_id))).all())
    req_ids = set(body.record_ids or [])
    req_paths = {normalize_dir_path(p) for p in (body.paths or []) if p}

    target_rows: list[SeasonRecord] = []
    for r in all_rows:
        if r.id in req_ids or normalize_dir_path(r.season_path) in req_paths or normalize_dir_path(r.show_path) in req_paths:
            part_rows, _ = await _collect_work_season_records(db, r)
            for pr in part_rows:
                if pr not in target_rows:
                    target_rows.append(pr)

    if not target_rows:
        raise HTTPException(status_code=400, detail="请指定需要刷新修改结果的剧季记录或路径范围")

    from app.clients.clouddrive2 import CloudDrive2Client
    from app.clients.moviepilot import MoviePilotClient
    from app.clients.tmdb import TMDBClient
    from app.core.inspector import _parse_season_number, run_inspection

    settings = get_settings()
    cd2 = CloudDrive2Client()
    mp = MoviePilotClient()
    tmdb = TMDBClient()
    refreshed_ids: list[str] = []
    failed_items: list[dict[str, str]] = []
    now_dt = datetime.now(timezone.utc)

    try:
        for rec in target_rows:
            old_show_path = rec.show_path
            old_season_path = rec.season_path
            inspect_show_path = old_show_path
            inspect_season_path = old_season_path

            # 检查原季路径是否仍在；若用户在外部修改了剧名或 [tmdbid=...]，在父目录下定位新目录
            try:
                cur_files = await cd2.list_files(old_season_path, force_refresh=True)
            except Exception as exc:
                if not (isinstance(exc, FileNotFoundError) or getattr(exc, 'status', None) == 5):
                    failed_items.append({'id': rec.id, 'error': str(exc)})
                    continue
                cur_files = []

            try:
                original_exists = await source_entry(cd2, old_season_path, settings.source_root) is not None
            except Exception as exc:
                failed_items.append({'id': rec.id, 'error': str(exc)})
                continue
            if not cur_files and old_show_path:
                parent_dir = posixpath.dirname(normalize_dir_path(old_show_path))
                try:
                    siblings = await cd2.list_files(parent_dir, force_refresh=True)
                except Exception as exc:
                    failed_items.append({'id': rec.id, 'error': str(exc)})
                    continue
                old_clean = re.sub(r"\[.*?\]|\(\d{4}\)", "", rec.show_name or "").strip().casefold()
                for sib in siblings:
                    if not sib.get("isDirectory"):
                        continue
                    sname = str(sib.get("name") or "")
                    spath = normalize_dir_path(sib.get("path") or f"{parent_dir}/{sname}")
                    sclean = re.sub(r"\[.*?\]|\(\d{4}\)", "", sname).strip().casefold()
                    if old_clean and sclean and (old_clean == sclean or old_clean in sclean or sclean in old_clean):
                        try:
                            sub_items = await cd2.list_files(spath, force_refresh=True)
                        except Exception:
                            sub_items = []
                        season_dir_hit = next(
                            (
                                it for it in sub_items
                                if it.get("isDirectory") and _parse_season_number(it.get("name") or "") == rec.season_number
                            ),
                            None,
                        )
                        if season_dir_hit:
                            inspect_show_path = spath
                            inspect_season_path = normalize_dir_path(
                                season_dir_hit.get("path") or f"{spath}/{season_dir_hit.get('name')}"
                            )
                            break

            if not original_exists and inspect_season_path == old_season_path:
                prior = _safe_json(rec.evidence_json, {})
                if prior.get('source_root_preservation') or prior.get('source_cleanup_auxiliary'):
                    failed_items.append({'id': rec.id, 'error': '附件保全回执仍须核验，请继续清理剧集外层'})
                    continue
                if rec.status in ('already_archived', 'cleaned_redundant') and await source_entry(cd2, old_show_path, settings.source_root) is not None:
                    failed_items.append({'id': rec.id, 'error': '本季目录已不存在，剧集外层仍在；请使用继续清理剧集外层完成保全核验'})
                    continue
                await record_source_absent(db, rec, show_absent=await source_entry(cd2, rec.show_path, settings.source_root) is None)
                refreshed_ids.append(rec.id)
                continue

            try:
                res = await run_inspection(
                    task_id=rec.task_id,
                    source_path=inspect_show_path,
                    cd2_client=cd2,
                    mp_client=mp,
                    tmdb_client=tmdb,
                    archive_root=settings.archive_root,
                    global_source_root=settings.source_root,
                    only_season_path=inspect_season_path,
                    db=db,
                )
                diag = next(
                    (
                        s for s in res.seasons
                        if normalize_dir_path(s.season_path) == normalize_dir_path(inspect_season_path)
                        or s.season_number == rec.season_number
                    ),
                    None,
                )
            except Exception as exc:
                diag = None
                ev_old = _safe_json(getattr(rec, "evidence_json", None), {})
                ev_old["last_remote_recheck_error"] = f"{type(exc).__name__}: {exc}"
                rec.evidence_json = json.dumps(ev_old, ensure_ascii=False)
                failed_items.append({"id": rec.id, "path": old_season_path, "error": str(exc)})
                continue

            if diag is None or (diag.evidence or {}).get("meta_status") == "fetch_failed":
                ev_old = _safe_json(getattr(rec, "evidence_json", None), {})
                err_msg = ((diag.evidence or {}).get("meta_error") if diag else "") or "外部修改路径读取未完成"
                ev_old["last_remote_recheck_error"] = err_msg
                rec.evidence_json = json.dumps(ev_old, ensure_ascii=False)
                failed_items.append({"id": rec.id, "path": inspect_season_path, "error": err_msg})
                continue

            rec.show_name = diag.show_name
            rec.show_path = diag.show_path
            rec.season_path = diag.season_path
            rec.tmdb_id = str(diag.tmdb_id) if diag.tmdb_id is not None else None
            rec.total_episodes = diag.total_episodes
            rec.local_episode_count = diag.local_episode_count
            rec.recognized_episodes_json = json.dumps(diag.recognized_episodes)
            rec.missing_episodes_json = json.dumps(diag.missing_episodes)
            rec.duplicate_episodes_json = json.dumps(diag.duplicate_episodes)
            rec.status = diag.status
            rec.status_detail = diag.status_detail
            rec.archive_target_path = diag.archive_target_path
            rec.season_finished = diag.season_finished
            rec.evidence_json = json.dumps(diag.evidence or {}, ensure_ascii=False)
            rec.conflict_json = json.dumps(diag.conflict or {}, ensure_ascii=False)
            rec.mapping_json = json.dumps(diag.mapping or {}, ensure_ascii=False)
            rec.last_checked_at = now_dt
            refreshed_ids.append(rec.id)
    finally:
        await cd2.close()
        await mp.close()
        await tmdb.close()

    all_after = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.task_id == task_id))).all())
    dir_groups = await _rebuild_offline_directory_groups(db, task_id, all_after)
    task_summary = await refresh_task_summary(task_id, db)
    await db.commit()

    return {
        "ok": len(refreshed_ids) > 0 and len(failed_items) == 0,
        "refreshed_ids": refreshed_ids,
        "failed_items": failed_items,
        "directory_groups": dir_groups,
        "summary": task_summary,
        "message": (
            f"已刷新外部修改范围：成功更新 {len(refreshed_ids)} 季"
            + (f"，{len(failed_items)} 季未完成（保留原有效证据与取证时间）" if failed_items else "")
        ),
    }


# ── 单季异步快速核对、在途去重合并与分阶段回执 (v2.6.36 Section 4.3 / C01-C03) ─────────

_SEASON_RECHECK_JOBS: dict[str, dict[str, Any]] = {}
_SEASON_RECHECK_ACTIVE_KEYS: dict[tuple[str, tuple[str, ...], str, str], str] = {}
_SEASON_RECHECK_TASKS: dict[str, Any] = {}


class SeasonRecheckCreateRequest(BaseModel):
    record_ids: list[str]
    mode: Literal["standard", "files_only", "deep"] = "standard"


def _compute_recheck_input_version(records: list[SeasonRecord]) -> str:
    """计算目标季记录集合的输入版本指纹（用于去重与写回前乐观并发校验 C03）。"""
    parts: list[str] = []
    for r in sorted(records, key=lambda x: str(x.id)):
        ev = _safe_json(getattr(r, "evidence_json", None), {})
        mc = ev.get("manual_confirmation") if isinstance(ev, dict) else None
        fp = ev.get("asset_fingerprint") if isinstance(ev, dict) else ""
        parts.append(
            json.dumps(
                [
                    r.id,
                    r.status,
                    r.tmdb_id,
                    r.total_episodes,
                    r.season_path,
                    r.recognized_episodes_json,
                    r.mapping_json,
                    r.conflict_json,
                    fp,
                    mc,
                    _format_utc_iso(getattr(r, "last_checked_at", None)),
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _prune_old_season_recheck_jobs(max_keep: int = 100) -> None:
    if len(_SEASON_RECHECK_JOBS) <= max_keep:
        return
    terminal = [
        (jid, job.get("finished_at") or job.get("created_at") or "")
        for jid, job in _SEASON_RECHECK_JOBS.items()
        if job.get("status") in ("completed", "failed", "superseded")
    ]
    terminal.sort(key=lambda x: x[1])
    for jid, _ in terminal[: max(0, len(_SEASON_RECHECK_JOBS) - max_keep)]:
        _SEASON_RECHECK_JOBS.pop(jid, None)
        _SEASON_RECHECK_TASKS.pop(jid, None)


def _public_recheck_job(job: dict[str, Any], *, deduplicated: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    out["deduplicated"] = deduplicated
    return out


async def _serialize_single_work_record(
    db: AsyncSession,
    task_id: str,
    primary_record_id: str,
    *,
    record_ids: list[str] | None = None,
    return_meta: bool = False,
) -> dict[str, Any] | None:
    """复用完整列表构卡流程构造目标作品季的最新卡片视图，确保与整表逐字段完全一致。"""
    task = await db.get(Task, task_id)
    if not task:
        return {"work_card": None, "disposition": "reload_required", "primary_record_id": primary_record_id} if return_meta else None

    target_ids = [str(x) for x in ([primary_record_id] + list(record_ids or [])) if x]
    target_id_set = set(target_ids)
    plans, pending_dg, pending_roots = await _load_task_work_plans(db, task)

    def _plan_contains(plan: dict[str, Any], ids: set[str]) -> bool:
        for r, _, _ in plan.get("active_items") or []:
            raw_r = getattr(r, "raw", r)
            if str(getattr(raw_r, "id", "")) in ids:
                return True
        for r, _, _ in plan.get("items") or []:
            raw_r = getattr(r, "raw", r)
            if str(getattr(raw_r, "id", "")) in ids:
                return True
        return False

    target_plan = next((p for p in plans if _plan_contains(p, {str(primary_record_id)})), None)
    if target_plan is None and target_id_set:
        target_plan = next((p for p in plans if _plan_contains(p, target_id_set)), None)

    if target_plan is not None:
        cards = await _materialize_work_plans(db, task, [target_plan], pending_dg, pending_roots)
        work_card = cards[0] if cards else None
        raw_prim = getattr(target_plan["primary_rec"], "raw", target_plan["primary_rec"])
        new_prim_id = str(getattr(raw_prim, "id", "") or primary_record_id)
        if return_meta:
            return {
                "work_card": work_card,
                "disposition": "updated" if work_card is not None else "reload_required",
                "primary_record_id": new_prim_id,
            }
        return work_card

    # 目标分组不在活跃计划中时，核实数据库真实状态以区分「明确已结案」与「需重载」
    db_rows = list((await db.scalars(
        select(SeasonRecord).where(
            SeasonRecord.task_id == task_id,
            SeasonRecord.id.in_(list(target_id_set)),
        )
    )).all())
    terminal_statuses = {"manually_handled", "verified_complete", "source_absent", "archived"}
    all_terminal = bool(db_rows) and all(
        (r.status in terminal_statuses)
        or (r.status == "cleaned_redundant" and r.id not in pending_roots)
        for r in db_rows
    )
    disp = "closed" if all_terminal else "reload_required"
    if return_meta:
        return {"work_card": None, "disposition": disp, "primary_record_id": primary_record_id}
    return None


def _build_recheck_diagnostic(
    job_id: str,
    failed_step: str,
    error_code: str,
    exc: BaseException | None = None,
    *,
    hint: str = "",
) -> dict[str, Any]:
    """构造脱敏诊断对象：不包含 Python 堆栈、完整 URL 或凭据，仅提供可复制短编号与排障指引。"""
    return {
        "diagnostic_id": f"{job_id}:{failed_step or 'unknown'}",
        "job_id": job_id,
        "failed_step": failed_step or "unknown",
        "error_code": error_code or "INTERNAL_ERROR",
        "exception_type": type(exc).__name__ if exc is not None else "",
        "hint": hint or "可复制诊断编号联系排查，或先点击重载最新结果。",
    }


async def _run_season_recheck_job(job_id: str, *, session_factory=None) -> None:
    """后台执行单季快速核对：先只读拉取，再短事务校验版本后提交，严禁跨协程共享数据库会话。"""
    import asyncio
    from app.database import async_session as _default_session_factory
    from app.core.season_classifier import MODULE_LABELS, get_record_work_context

    job = _SEASON_RECHECK_JOBS.get(job_id)
    if not job:
        return
    sf = session_factory or _default_session_factory
    t0_wall = job.get("_started_monotonic") or time.monotonic()
    task_id = job["task_id"]
    record_ids: list[str] = list(job["record_ids"])
    primary_id = job["primary_record_id"]
    mode = job["mode"]
    expected_version = job["input_version"]
    dedup_key = job.get("_dedup_key")
    current_step = "read_snapshot"

    try:
        job["timings_ms"]["queue_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
        job["status"] = "checking"
        job["stage"] = "files_and_primary"
        job["stage_label"] = (
            "正在强读本季文件" if mode == "files_only" else "正在核对本季文件和排期"
        )

        # 阶段 1：短只读会话读取目标记录快照（不持锁执行远程 I/O）
        async with sf() as db_read:
            rows = list((await db_read.scalars(
                select(SeasonRecord).where(
                    SeasonRecord.task_id == task_id,
                    SeasonRecord.id.in_(record_ids),
                )
            )).all())
            if not rows:
                job["status"] = "failed"
                job["stage"] = "failed"
                job["commit_state"] = "not_committed"
                job["view_state"] = "retained"
                job["record_disposition"] = "retained"
                job["failed_step"] = "read_snapshot"
                job["error_code"] = "RECORD_NOT_FOUND"
                job["stage_label"] = "未找到目标剧季记录"
                job["error"] = "目标剧季记录已不存在"
                job["message"] = "目标剧季记录已不存在，请刷新任务列表。"
                job["diagnostic"] = _build_recheck_diagnostic(
                    job_id, "read_snapshot", "RECORD_NOT_FOUND", hint="请先刷新任务列表确认该季最新状态。"
                )
                job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                return
            primary_before = next((r for r in rows if r.id == primary_id), rows[0])
            before_ctx = await get_record_work_context(db_read, primary_before)
            before_module = str(before_ctx.get("main_category") or "")
            before_rec_eps = sorted({
                int(x) for x in _safe_json(primary_before.recognized_episodes_json, [])
                if str(x).isdigit() and int(x) > 0
            })
            before_status = str(primary_before.status or "")
            job["before_module"] = before_module
            job["before_status"] = before_status

        # 阶段 2：只读远程采集（独立会话 + 单调计时；files_only 直接完成，deep 模式下先发布 partial）
        current_step = "fetch_remote"
        rec_timings: dict[str, Any] = {}
        from app.clients.clouddrive2 import CloudDrive2Client
        from app.clients.moviepilot import MoviePilotClient
        from app.clients.tmdb import TMDBClient
        from app.core.inspector import run_inspection

        settings = get_settings()
        cd2 = CloudDrive2Client()
        mp = MoviePilotClient()
        tmdb = TMDBClient()
        diags_by_id: dict[str, Any] = {}
        absent_by_id: dict[str, bool] = {}
        errors_by_id: dict[str, str] = {}

        try:
            async with sf() as db_probe:
                probe_rows = list((await db_probe.scalars(
                    select(SeasonRecord).where(
                        SeasonRecord.task_id == task_id,
                        SeasonRecord.id.in_(record_ids),
                    )
                )).all())
                for rec in probe_rows:
                    if rec.status in ("manually_handled", "cleaned_redundant", "source_absent", "archived"):
                        continue
                    cached_meta = (
                        {int(rec.season_number): _build_cached_meta_from_record(rec)}
                        if mode == "files_only" and (rec.total_episodes or _safe_json(rec.evidence_json, {}).get("broadcast_evidence"))
                        else None
                    )
                    if mode == "deep":
                        # 深度核对先快速出文件与主源 partial 预览，再跑完整跨源与整季包
                        t0_fast = time.monotonic()
                        try:
                            fast_res = await run_inspection(
                                task_id=rec.task_id,
                                source_path=rec.show_path,
                                cd2_client=cd2,
                                mp_client=mp,
                                tmdb_client=tmdb,
                                archive_root=settings.archive_root,
                                global_source_root=settings.source_root,
                                only_season_path=rec.season_path,
                                db=db_probe,
                                persist_metadata=False,
                                recheck_mode="files_only" if cached_meta else "standard",
                                cached_season_meta=cached_meta,
                            )
                            fast_diag = next((s for s in fast_res.seasons if s.season_path == rec.season_path), None)
                            if fast_diag is not None:
                                first_ms = round((time.monotonic() - t0_wall) * 1000, 1)
                                job["status"] = "partial"
                                job["stage"] = "supplemental_sources"
                                job["stage_label"] = "文件已核对，仍在等待补充资料"
                                job["timings_ms"]["first_result_ms"] = first_ms
                                job["partial_result"] = {
                                    "record_id": rec.id,
                                    "local_episode_count": fast_diag.local_episode_count,
                                    "recognized_episodes": list(fast_diag.recognized_episodes or []),
                                    "first_result_ms": first_ms,
                                }
                        except Exception:
                            pass
                        rec_timings["fast_phase_ms"] = round((time.monotonic() - t0_fast) * 1000, 1)

                    try:
                        res = await run_inspection(
                            task_id=rec.task_id,
                            source_path=rec.show_path,
                            cd2_client=cd2,
                            mp_client=mp,
                            tmdb_client=tmdb,
                            archive_root=settings.archive_root,
                            global_source_root=settings.source_root,
                            only_season_path=rec.season_path,
                            db=db_probe,
                            persist_metadata=True,
                            recheck_mode=mode,
                            cached_season_meta=cached_meta,
                            timings_out=rec_timings,
                        )
                        diag = next((s for s in res.seasons if s.season_path == rec.season_path), None)
                        if diag is None and settings.source_root:
                            show_hit = await source_entry(cd2, rec.show_path, settings.source_root)
                            if show_hit is None:
                                absent_by_id[rec.id] = True
                            else:
                                season_hit = await source_entry(cd2, rec.season_path, settings.source_root)
                                if season_hit is None:
                                    absent_by_id[rec.id] = False
                        if diag is not None and (diag.evidence or {}).get("meta_status") == "fetch_failed":
                            errors_by_id[rec.id] = "资料源查询未完成"
                        elif diag is not None:
                            diags_by_id[rec.id] = diag
                        elif rec.id not in absent_by_id:
                            errors_by_id[rec.id] = "未取得本季最新核查结果"
                    except Exception as exc:
                        log.warning("单季采集异常 [job=%s rec=%s]: %s", job_id, rec.id, exc)
                        errors_by_id[rec.id] = f"目录或资料源读取失败（{type(exc).__name__}）"
        finally:
            await cd2.close()
            await mp.close()
            await tmdb.close()

        job["timings_ms"].update(rec_timings)
        checked_cnt = len(diags_by_id) + len(absent_by_id)
        failed_cnt = len(errors_by_id)
        job["stage_results"] = {
            "checked_count": checked_cnt,
            "failed_count": failed_cnt,
            "errors": errors_by_id,
        }

        if not diags_by_id and not absent_by_id:
            job["status"] = "failed"
            job["stage"] = "failed"
            job["commit_state"] = "not_committed"
            job["view_state"] = "retained"
            job["record_disposition"] = "retained"
            job["failed_step"] = "fetch_remote"
            job["error_code"] = "FETCH_FAILED"
            job["stage_label"] = "本次未取得有效结果，仍显示上次核查记录"
            job["error"] = "；".join(errors_by_id.values()) or "远程核对未返回有效结果"
            job["message"] = "本次未取得有效结果，仍显示上次核查记录。"
            job["diagnostic"] = _build_recheck_diagnostic(
                job_id, "fetch_remote", "FETCH_FAILED", hint="采集阶段未写入数据库，确认服务连通后可重试核对。"
            )
            job["timings_ms"]["total_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
            job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return

        # 阶段 3：短事务写回前的乐观并发版本校验 (C03：防止迟到结果覆盖人工确认或最新变动)
        current_step = "db_commit"
        t0_commit = time.monotonic()
        async with sf() as db_write:
            fresh_rows = list((await db_write.scalars(
                select(SeasonRecord).where(
                    SeasonRecord.task_id == task_id,
                    SeasonRecord.id.in_(record_ids),
                )
            )).all())
            current_version = _compute_recheck_input_version(fresh_rows)
            if current_version != expected_version:
                job["status"] = "superseded"
                job["stage"] = "superseded"
                job["commit_state"] = "superseded"
                job["view_state"] = "reload_required"
                job["record_disposition"] = "retained"
                job["stage_label"] = "已有新核查结果"
                job["message"] = "核对期间资料发生变化，已保留较新结果。"
                job["timings_ms"]["total_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
                job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                return

            now_dt = datetime.now(timezone.utc)
            for rec in fresh_rows:
                if rec.id in absent_by_id:
                    await record_source_absent(db_write, rec, show_absent=absent_by_id[rec.id])
                    rec.last_checked_at = now_dt
                elif rec.id in diags_by_id:
                    diag = diags_by_id[rec.id]
                    rec.tmdb_id = diag.tmdb_id
                    rec.total_episodes = diag.total_episodes
                    rec.local_episode_count = diag.local_episode_count
                    rec.recognized_episodes_json = json.dumps(diag.recognized_episodes)
                    rec.missing_episodes_json = json.dumps(diag.missing_episodes)
                    rec.duplicate_episodes_json = json.dumps(diag.duplicate_episodes)
                    rec.status = diag.status
                    rec.status_detail = diag.status_detail
                    rec.archive_target_path = diag.archive_target_path
                    rec.season_finished = diag.season_finished
                    rec.evidence_json = json.dumps(diag.evidence or {}, ensure_ascii=False)
                    rec.conflict_json = json.dumps(diag.conflict or {}, ensure_ascii=False)
                    rec.mapping_json = json.dumps(diag.mapping or {}, ensure_ascii=False)
                    rec.last_checked_at = now_dt
                    active_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, diag.mapping or None)
                    await supersede_changed_identity_records(db_write, rec.task_id, rec.season_path, active_key, rec.id)

            summary = await refresh_task_summary(task_id, db_write)
            await db_write.commit()
            job["timings_ms"]["db_commit_ms"] = round((time.monotonic() - t0_commit) * 1000, 1)

            # 提交成功即刻固定保存状态，后续构卡失败绝不得误报“资料未变更” (R03)
            job["commit_state"] = "saved"
            job["summary"] = summary
            job["result_version"] = _compute_recheck_input_version(fresh_rows)
            primary_after = next((r for r in fresh_rows if r.id == primary_id), fresh_rows[0])
            job["after_status"] = str(primary_after.status or "")

            # 阶段 4：构建最新单卡视图（异常完全与提交结果隔离）
            current_step = "serialize_card"
            try:
                card_meta = await _serialize_single_work_record(
                    db_write, task_id, primary_id, record_ids=record_ids, return_meta=True
                )
            except Exception as ser_exc:
                log.warning("单季核对已提交但构卡异常 [job=%s task=%s]: %s", job_id, task_id, ser_exc, exc_info=True)
                job["status"] = "completed"
                job["stage"] = "serialize_failed"
                job["stage_label"] = "本季核对结果已保存，卡片未能更新"
                job["view_state"] = "reload_required"
                job["record_disposition"] = "reload_required"
                job["failed_step"] = "serialize_card"
                job["error_code"] = "CARD_BUILD_ERROR"
                job["updated_record"] = None
                job["error"] = ""
                job["message"] = "本季核对结果已保存，卡片未能更新。无需再次核对。"
                job["diagnostic"] = _build_recheck_diagnostic(
                    job_id,
                    "serialize_card",
                    "CARD_BUILD_ERROR",
                    ser_exc,
                    hint="核对数据已写入数据库，请点击「重新加载卡片」读取最新状态，无需再次核对。",
                )
                job["timings_ms"]["total_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
                job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                return

            updated_work = card_meta.get("work_card")
            card_disp = str(card_meta.get("disposition") or "reload_required")
            new_primary_id = str(card_meta.get("primary_record_id") or primary_id)
            job["primary_record_id"] = new_primary_id

            after_module = str((updated_work or {}).get("main_category") or ("closed" if card_disp == "closed" else ""))
            after_rec_eps = sorted({
                int(x) for x in _safe_json(primary_after.recognized_episodes_json, [])
                if str(x).isdigit() and int(x) > 0
            })
            added_eps = sorted(set(after_rec_eps) - set(before_rec_eps))
            removed_eps = sorted(set(before_rec_eps) - set(after_rec_eps))
            diff_parts: list[str] = []
            if added_eps:
                diff_parts.append("新增 " + "、".join(f"E{e:02d}" for e in added_eps[:6]))
            if removed_eps:
                diff_parts.append("减少 " + "、".join(f"E{e:02d}" for e in removed_eps[:6]))
            moved_module = bool(before_module and after_module and before_module != after_module)
            if moved_module:
                after_lbl = MODULE_LABELS.get(after_module, "已结案" if after_module == "closed" else after_module)
                diff_parts.append(f"已移至「{after_lbl}」")
            elif primary_after.status != before_status:
                diff_parts.append("状态已更新")
            diff_summary = "，".join(diff_parts) if diff_parts else "没有变化"

            if card_disp == "closed":
                final_disp = "closed"
                view_state = "closed"
            elif card_disp == "reload_required":
                final_disp = "reload_required"
                view_state = "reload_required"
            elif moved_module:
                final_disp = "moved"
                view_state = "ready"
            else:
                final_disp = "updated"
                view_state = "ready"

            partial_note = (
                f"已核对 {checked_cnt} 个目录，另 {failed_cnt} 个未读全（保留原判断）"
                if failed_cnt > 0
                else ""
            )
            if view_state == "reload_required":
                msg = "本季核对结果已保存，卡片未能定位最新分组。无需再次核对，请重新加载卡片。"
            elif partial_note:
                msg = f"{partial_note}；{diff_summary}"
            else:
                msg = f"核对完成：{diff_summary}"

            job["status"] = "completed"
            job["stage"] = "completed"
            job["stage_label"] = "核对完成" if view_state != "reload_required" else "结果已保存，请重新加载"
            job["view_state"] = view_state
            job["record_disposition"] = final_disp
            job["after_module"] = after_module
            job["after_module_label"] = MODULE_LABELS.get(after_module, "已结案" if after_module == "closed" else after_module)
            job["diff_summary"] = diff_summary
            job["updated_record"] = updated_work
            job["message"] = msg
            job["timings_ms"]["total_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
            job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    except Exception as exc:
        log.warning("单季异步核对异常 [job=%s task=%s step=%s]: %s", job_id, task_id, current_step, exc, exc_info=True)
        already_saved = job.get("commit_state") == "saved"
        if already_saved:
            job["status"] = "completed"
            job["stage"] = "serialize_failed"
            job["view_state"] = "reload_required"
            job["record_disposition"] = "reload_required"
            job["failed_step"] = current_step
            job["error_code"] = "POST_COMMIT_ERROR"
            job["stage_label"] = "本季核对结果已保存，卡片未能更新"
            job["error"] = ""
            job["message"] = "本季核对结果已保存，卡片未能更新。无需再次核对。"
            job["diagnostic"] = _build_recheck_diagnostic(
                job_id, current_step, "POST_COMMIT_ERROR", exc,
                hint="核对数据已写入数据库，请点击「重新加载卡片」读取最新结果。",
            )
        else:
            job["status"] = "failed"
            job["stage"] = "failed"
            job["commit_state"] = "not_committed"
            job["view_state"] = "retained"
            job["record_disposition"] = "retained"
            job["failed_step"] = current_step
            job["error_code"] = "COMMIT_ERROR" if current_step == "db_commit" else "RECHECK_ERROR"
            job["stage_label"] = "本次未取得有效结果，仍显示上次核查记录"
            job["error"] = "核对处理异常，未写入更改"
            job["message"] = "本次核对未完成且未保存修改，仍显示上次核查记录。"
            job["diagnostic"] = _build_recheck_diagnostic(
                job_id, current_step, job["error_code"], exc,
                hint="原记录未被改写，可查看诊断编号或稍后重试核对。",
            )
        job["timings_ms"]["total_ms"] = round((time.monotonic() - t0_wall) * 1000, 1)
        job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    finally:
        if dedup_key is not None and _SEASON_RECHECK_ACTIVE_KEYS.get(dedup_key) == job_id:
            _SEASON_RECHECK_ACTIVE_KEYS.pop(dedup_key, None)
        _prune_old_season_recheck_jobs()


@router.post("/{task_id}/season-rechecks", status_code=202)
async def create_season_recheck_job(
    task_id: str,
    body: SeasonRecheckCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """受理单季快速异步核对（202 Accepted）：同任务/同范围/同模式/同版本在途自动去重合并。"""
    import asyncio
    from app.services.task_service import TASK_RUNNING_WORKERS

    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status in ("running", "paused", "stopping") or task_id in TASK_RUNNING_WORKERS:
        raise HTTPException(status_code=409, detail="当前初检任务尚未结束，请结束后再核对本季")

    req_ids = list(dict.fromkeys(str(x).strip() for x in (body.record_ids or []) if str(x).strip()))
    if not req_ids:
        raise HTTPException(status_code=400, detail="请指定至少一条剧季记录")

    rows = list((await db.scalars(
        select(SeasonRecord).where(
            SeasonRecord.task_id == task_id,
            SeasonRecord.id.in_(req_ids),
        )
    )).all())
    if not rows:
        raise HTTPException(status_code=404, detail="未找到对应的剧季记录")

    input_version = _compute_recheck_input_version(rows)
    dedup_key = (task_id, tuple(sorted(r.id for r in rows)), body.mode, input_version)
    existing_jid = _SEASON_RECHECK_ACTIVE_KEYS.get(dedup_key)
    if existing_jid and existing_jid in _SEASON_RECHECK_JOBS:
        existing_job = _SEASON_RECHECK_JOBS[existing_jid]
        if existing_job.get("status") in ("queued", "checking", "partial"):
            return _public_recheck_job(existing_job, deduplicated=True)

    job_id = f"sr-{uuid.uuid4().hex[:12]}"
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    job: dict[str, Any] = {
        "job_id": job_id,
        "task_id": task_id,
        "primary_record_id": req_ids[0],
        "record_ids": [r.id for r in rows],
        "scope_count": len(rows),
        "mode": body.mode,
        "input_version": input_version,
        "status": "queued",
        "stage": "queued",
        "stage_label": "已受理，正在排队",
        "commit_state": "not_committed",
        "view_state": "pending",
        "record_disposition": "pending",
        "failed_step": "",
        "error_code": "",
        "diagnostic": None,
        "result_version": "",
        "created_at": now_iso,
        "finished_at": None,
        "before_module": "",
        "after_module": "",
        "after_module_label": "",
        "diff_summary": "",
        "partial_result": None,
        "updated_record": None,
        "summary": None,
        "stage_results": {},
        "timings_ms": {},
        "message": "已开始核对本季",
        "error": "",
        "_started_monotonic": time.monotonic(),
        "_dedup_key": dedup_key,
    }
    _SEASON_RECHECK_JOBS[job_id] = job
    _SEASON_RECHECK_ACTIVE_KEYS[dedup_key] = job_id
    bg_task = asyncio.create_task(_run_season_recheck_job(job_id))
    _SEASON_RECHECK_TASKS[job_id] = bg_task
    return _public_recheck_job(job, deduplicated=False)


@router.get("/{task_id}/season-rechecks/{job_id}")
async def get_season_recheck_job(task_id: str, job_id: str) -> dict[str, Any]:
    """查询单季异步核对实时进度、阶段结果、耗时与最终卡片数据（支持断线重连恢复）。"""
    job = _SEASON_RECHECK_JOBS.get(job_id)
    if not job or job.get("task_id") != task_id:
        raise HTTPException(status_code=404, detail="核对任务不存在或已过期")
    return _public_recheck_job(job, deduplicated=False)
