"""开放 API 剧集目录黑盒异常工单服务 (Black-Box Directory Anomaly Issue Workflow).

交互边界：
- 外部系统仅负责提交异常工单 (POST /issues, /issues/batch) 与获取处理结果 (GET /issues, /issues/{id})；
- 外部系统不指定修复策略、不预览删除清单、不参与任何中间审批；开放 API 零物理删盘入口；
- MediaFlow 内部全权闭环：
  1) 实盘合规 / 漏扫与缓存过期刷新 / 缺刮削自动补刮 -> 全自动自愈结案 (resolved: NO_ISSUE_FOUND / AUTO_REFRESHED / AUTO_SCRAPED)
  2) 涉及删副本、迁特别季、花絮归位、清冗余/空壳、多目录冲突、身份争议或归档库视频异常 ->
     自动挂入 MediaFlow 内部对应工作台并置为 pending_internal；待内部工作台处理完成后由结案联动钩子
     resolve_linked_external_issues 自动回填结果推进至终态 resolved (INTERNAL_HANDLED)。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import posixpath
import re
from typing import Any

from sqlalchemy import delete, func, literal_column, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.moviepilot import MoviePilotClient
from app.clients.tmdb import TMDBClient
from app.config import get_settings
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.episode_parser import is_video_file, parse_episode
from app.core.inspector import diagnose_season, run_inspection
from app.core.season_classifier import TERMINAL_STATUSES
from app.core.segments import analyze_regular_segment_integrity
from app.core.source_cleanup_assets import checked_listing
from app.core.open_api_auth import (
    OpenApiError,
    OpenApiKeyPrincipal,
    OpenIssuePolicy,
    get_Key_by_id,
    parse_open_issue_policy,
    scrub_sensitive_text,
)
from app.database import async_session
from app.models.directory_group import DirectoryGroup
from app.models.external_issue import (
    ExternalDirectoryIssue,
    ExternalIssueAction,
    ExternalIssueAlias,
    ExternalIssueFinding,
    ExternalIssueJob,
    new_issue_alias_id,
    new_issue_finding_id,
    new_issue_id,
    new_issue_job_id,
)
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.show_tree_inspector import (
    CLOSED_FINDING_STATUSES,
    DEFAULT_MP_VERIFY_DELAYS,
    OPEN_FINDING_STATUSES,
    SHOW_TREE_PROBLEM_LABELS,
    _check_policy_path_allowed,
    _video_and_sidecar_snapshot,
    build_external_show_tree_summary,
    build_show_tree_summary_payload,
    execute_controlled_show_tree_actions,
    inspect_show_tree,
)
from app.schemas.open_v1 import (
    IssueBatchAcceptedOut,
    IssueBatchCreateRequest,
    IssueCreateRequest,
    IssueRecordOut,
    IssueResultOut,
    IssueTargetInput,
    IssueTargetOut,
    OpenApiPaginationMeta,
    build_open_meta,
)
from app.services.gap_fill_tracker import refresh_task_summary
from app.services.open_pt_search_service import deliver_static_webhook

log = logging.getLogger("mediaflow.open_issue")

TERMINAL_ISSUE_STATUSES = frozenset({"resolved", "rejected", "failed"})
ACTIVE_ISSUE_STATUSES = frozenset({"queued", "processing", "pending_internal"})
MANAGED_OPEN_TASK_NAME = "[OpenAPI托管初检]"

_ISSUE_BG_TASKS: dict[str, asyncio.Task[None]] = {}
_SEASON_DIR_NAME_RE = re.compile(r"(?i)^(?:season\s*(\d{1,3})|s(\d{1,3})|specials)$")


def _fmt_utc(dt: datetime | None) -> str:
    if dt is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_season_from_dirname(dirname: str) -> int | None:
    base = dirname.strip()
    m = _SEASON_DIR_NAME_RE.match(base)
    if not m:
        return None
    if base.lower() == "specials":
        return 0
    num_s = m.group(1) or m.group(2)
    return int(num_s) if num_s is not None else None


def validate_and_classify_sandbox_path(raw_path: str) -> tuple[str, str]:
    """严格校验受管路径沙箱：拦截相对路径、空字节、.. 穿越及根路径自身，返回 (norm_path, storage_zone)。"""
    val = str(raw_path or "").strip()
    if not val or "\\" in val or any(ord(c) < 32 for c in val) or not val.startswith("/"):
        raise OpenApiError(403, "PATH_OUT_OF_SANDBOX", "目录路径必须是以 '/' 开头的受管绝对路径")
    segments = [seg for seg in re.split(r"[\\/]+", val) if seg]
    if any(seg in (".", "..") for seg in segments):
        raise OpenApiError(403, "PATH_OUT_OF_SANDBOX", "目录路径禁止包含 '..' 或 '.' 穿越片段")

    norm = normalize_dir_path(val)
    settings = get_settings()
    src_root = normalize_dir_path(settings.source_root)
    arc_root = normalize_dir_path(settings.archive_root)

    # 成品库嵌套在源根或相反时，不能把成品库解释为可写的源端。两个根本身均禁止访问。
    if norm not in (src_root, arc_root):
        roots = sorted(((arc_root, "archive_root"), (src_root, "source_root")), key=lambda x: -len(x[0]))
        for root, zone in roots:
            if root and root != "/" and norm.startswith(root + "/"):
                return norm, zone

    raise OpenApiError(
        403,
        "PATH_OUT_OF_SANDBOX",
        f"目录路径 ({norm}) 不在 MediaFlow 受管的 source_root 或 archive_root 子目录范围内",
    )


async def _find_latest_season_record_by_path(
    db: AsyncSession,
    *,
    season_path: str = "",
    show_path: str = "",
    season_number: int | None = None,
) -> SeasonRecord | None:
    stmt = select(SeasonRecord).join(Task, SeasonRecord.task_id == Task.id)
    if season_path:
        stmt = stmt.where(SeasonRecord.season_path == season_path)
    elif show_path:
        stmt = stmt.where(SeasonRecord.show_path == show_path)
        if season_number is not None:
            stmt = stmt.where(SeasonRecord.season_number == season_number)
    else:
        return None
    stmt = stmt.order_by(
        Task.updated_at.desc(),
        literal_column("tasks.rowid").desc(),
        SeasonRecord.updated_at.desc(),
        literal_column("season_records.rowid").desc(),
    )
    # 最新任务的终态同样有效，不能回退到旧任务并重写历史记录。
    return await db.scalar(stmt.limit(1))


@dataclass(frozen=True)
class _ItemValidationError:
    status_code: int
    code: str
    rel_field: str
    reason: str
    index: int
    external_issue_id: str | None = None


@dataclass(frozen=True)
class _ResolvedIssuePlan:
    index: int
    req: IssueCreateRequest
    req_hash: str
    ext_id: str | None
    legacy_key: str | None
    reuse_issue_id: str | None = None
    requested_scope: str = "legacy"
    storage_zone: str = ""
    show_path: str = ""
    season_path: str = ""
    tmdb_id: int | None = None
    season_number: int | None = None


def _format_item_error_detail(err: _ItemValidationError, *, batch: bool) -> dict[str, Any]:
    if batch:
        field = f"items.{err.index}.{err.rel_field}" if err.rel_field else f"items.{err.index}"
    else:
        field = err.rel_field or "request"
    detail: dict[str, Any] = {
        "field": field,
        "reason": scrub_sensitive_text(err.reason),
        "code": err.code,
    }
    if batch:
        detail["index"] = err.index
    if err.external_issue_id:
        detail["external_issue_id"] = scrub_sensitive_text(err.external_issue_id)
    return detail


def _raise_aggregated_issue_errors(errors: list[_ItemValidationError], *, batch: bool) -> None:
    first = errors[0]
    bad_indices = {e.index for e in errors}
    details = [_format_item_error_detail(e, batch=batch) for e in errors]
    if batch and (len(bad_indices) > 1 or len(errors) > 1):
        message = f"批次校验失败，{len(bad_indices)} 个条目不符合受理条件"
    else:
        message = first.reason
    raise OpenApiError(first.status_code, first.code, message, details=details)


async def _resolve_target_from_input_collect(
    db: AsyncSession,
    target: IssueTargetInput,
    index: int,
    ext_id: str | None,
) -> tuple[tuple[str, str, str, int | None, int | None] | None, list[_ItemValidationError]]:
    """解析并校验传统单季自然键，收集字段级业务错误并返回 (resolved, errors)。"""
    errs: list[_ItemValidationError] = []

    def _add(status_code: int, code: str, rel_field: str, reason: str) -> None:
        errs.append(_ItemValidationError(
            status_code=status_code,
            code=code,
            rel_field=rel_field,
            reason=reason,
            index=index,
            external_issue_id=ext_id,
        ))

    raw_season = (target.season_path or "").strip()
    raw_show = (target.show_path or "").strip()
    default_path_field = "target.season_path" if raw_season else ("target.show_path" if raw_show else "target.tmdb_id")
    show_field = "target.show_path" if raw_show else default_path_field
    season_field = "target.season_path" if raw_season else default_path_field

    located: tuple[str, str, str, int | None, int | None] | None = None

    if raw_season:
        norm_season = ""
        zone = ""
        try:
            norm_season, zone = validate_and_classify_sandbox_path(raw_season)
        except OpenApiError as exc:
            _add(exc.status_code, exc.code, "target.season_path", exc.message)

        norm_show = ""
        show_zone = ""
        if raw_show:
            try:
                norm_show, show_zone = validate_and_classify_sandbox_path(raw_show)
            except OpenApiError as exc:
                _add(exc.status_code, exc.code, "target.show_path", exc.message)

        if errs:
            return None, errs

        if raw_show:
            if show_zone != zone or not (norm_season == norm_show or norm_season.startswith(norm_show + "/")):
                _add(400, "INVALID_ARGUMENT", "target.season_path", "season_path 必须位于 show_path 同一存储域及目录层级下")
                return None, errs
        else:
            rec = await _find_latest_season_record_by_path(db, season_path=norm_season)
            if rec and rec.show_path:
                norm_show = normalize_dir_path(rec.show_path)
            else:
                dir_sn = _parse_season_from_dirname(posixpath.basename(norm_season))
                parent = posixpath.dirname(norm_season)
                settings = get_settings()
                zone_root = normalize_dir_path(
                    settings.source_root if zone == "source_root" else settings.archive_root
                )
                if dir_sn is not None and parent and parent != zone_root and parent.startswith(zone_root + "/"):
                    norm_show = parent
                else:
                    norm_show = norm_season

        rec = await _find_latest_season_record_by_path(db, season_path=norm_season)
        sn = target.season_number
        if sn is None:
            sn = _parse_season_from_dirname(posixpath.basename(norm_season))
        if sn is None and rec is not None:
            sn = rec.season_number
        if sn is None:
            sn = 1

        tid = target.tmdb_id
        if tid is None:
            extracted = extract_dir_tmdb_id(posixpath.basename(norm_show)) or extract_dir_tmdb_id(posixpath.basename(norm_season))
            if extracted.isdigit():
                tid = int(extracted)
            elif rec and rec.tmdb_id and str(rec.tmdb_id).isdigit():
                tid = int(rec.tmdb_id)

        located = (zone, norm_show, norm_season, tid, sn)

    elif raw_show:
        try:
            norm_show, zone = validate_and_classify_sandbox_path(raw_show)
        except OpenApiError as exc:
            _add(exc.status_code, exc.code, "target.show_path", exc.message)
            return None, errs

        sn = target.season_number
        norm_season = ""
        if sn is not None:
            rec = await _find_latest_season_record_by_path(db, show_path=norm_show, season_number=sn)
            if rec and rec.season_path:
                norm_season = normalize_dir_path(rec.season_path)
            else:
                norm_season = f"{norm_show}/Season {sn}"
        else:
            stmt = (
                select(SeasonRecord)
                .join(Task, SeasonRecord.task_id == Task.id)
                .where(SeasonRecord.show_path == norm_show)
                .order_by(Task.updated_at.desc(), SeasonRecord.updated_at.desc())
            )
            recs = [
                r for r in (await db.scalars(stmt)).all()
                if r.status not in ("source_absent", "cleaned_redundant", "archived")
            ]
            distinct_seasons = {normalize_dir_path(r.season_path): r for r in recs if r.season_path}
            if len(distinct_seasons) == 1:
                only_rec = next(iter(distinct_seasons.values()))
                norm_season = normalize_dir_path(only_rec.season_path)
                sn = only_rec.season_number

        tid = target.tmdb_id
        if tid is None:
            extracted = extract_dir_tmdb_id(posixpath.basename(norm_show))
            if extracted.isdigit():
                tid = int(extracted)
        located = (zone, norm_show, norm_season, tid, sn)

    else:
        assert target.tmdb_id is not None
        stmt = (
            select(SeasonRecord)
            .join(Task, SeasonRecord.task_id == Task.id)
            .where(SeasonRecord.tmdb_id == str(target.tmdb_id))
        )
        if target.season_number is not None:
            stmt = stmt.where(SeasonRecord.season_number == target.season_number)
        stmt = stmt.order_by(
            Task.updated_at.desc(),
            literal_column("tasks.rowid").desc(),
            SeasonRecord.updated_at.desc(),
            literal_column("season_records.rowid").desc(),
        )
        all_rows = list((await db.scalars(stmt)).all())
        if not all_rows:
            _add(
                404,
                "TARGET_NOT_FOUND",
                "target.tmdb_id",
                f"未在已建档记录中找到 TMDB ID={target.tmdb_id} 的目录，请在 target 中直接提供 season_path",
            )
            return None, errs
        active_rows = [r for r in all_rows if r.status not in ("source_absent", "cleaned_redundant", "archived")]
        pool = active_rows or all_rows

        if target.season_number is not None:
            by_path: dict[str, SeasonRecord] = {}
            for r in pool:
                np = normalize_dir_path(r.season_path)
                if np and np not in by_path:
                    by_path[np] = r
            if len(by_path) > 1:
                _add(
                    409,
                    "TARGET_AMBIGUOUS",
                    "target.tmdb_id",
                    f"TMDB ID={target.tmdb_id} S{target.season_number:02d} 命中 {len(by_path)} 个不同目录，请补充精确 season_path",
                )
                return None, errs
            if not by_path:
                _add(404, "TARGET_NOT_FOUND", "target.tmdb_id", "该剧季没有可用的物理路径")
                return None, errs
            chosen = next(iter(by_path.values()))
            try:
                norm_season, zone = validate_and_classify_sandbox_path(chosen.season_path)
            except OpenApiError as exc:
                _add(exc.status_code, exc.code, "target.tmdb_id", exc.message)
                return None, errs
            norm_show = normalize_dir_path(chosen.show_path) or norm_season
            located = (zone, norm_show, norm_season, target.tmdb_id, chosen.season_number)
        else:
            by_show: dict[str, SeasonRecord] = {}
            for r in pool:
                ns = normalize_dir_path(r.show_path)
                if ns and ns not in by_show:
                    by_show[ns] = r
            if len(by_show) > 1:
                _add(
                    409,
                    "TARGET_AMBIGUOUS",
                    "target.tmdb_id",
                    f"TMDB ID={target.tmdb_id} 命中 {len(by_show)} 个不同剧集根目录，请补充精确 season_path 或 show_path",
                )
                return None, errs
            if not by_show:
                _add(404, "TARGET_NOT_FOUND", "target.tmdb_id", "该作品没有可用的物理路径")
                return None, errs
            chosen = next(iter(by_show.values()))
            try:
                norm_show, zone = validate_and_classify_sandbox_path(chosen.show_path)
            except OpenApiError as exc:
                _add(exc.status_code, exc.code, "target.tmdb_id", exc.message)
                return None, errs
            distinct_sp = {normalize_dir_path(r.season_path): r for r in pool if normalize_dir_path(r.show_path) == norm_show}
            if len(distinct_sp) == 1:
                only_r = next(iter(distinct_sp.values()))
                located = (zone, norm_show, normalize_dir_path(only_r.season_path), target.tmdb_id, only_r.season_number)
            else:
                located = (zone, norm_show, "", target.tmdb_id, None)

    assert located is not None
    zone, show, season, tid, sn = located
    try:
        show, show_zone = validate_and_classify_sandbox_path(show)
    except OpenApiError as exc:
        _add(exc.status_code, exc.code, show_field, exc.message)
        return None, errs

    if season:
        try:
            season, season_zone = validate_and_classify_sandbox_path(season)
        except OpenApiError as exc:
            _add(exc.status_code, exc.code, season_field, exc.message)
            return None, errs
        if season_zone != zone or not (season == show or season.startswith(show + "/")):
            _add(400, "INVALID_ARGUMENT", season_field, "定位出的剧季与剧目录不匹配")
        inferred = _parse_season_from_dirname(posixpath.basename(season))
        if inferred is not None and sn is not None and inferred != sn:
            _add(
                400,
                "INVALID_ARGUMENT",
                "target.season_number" if target.season_number is not None else season_field,
                "season_number 与目录标注的季号冲突",
            )
        if inferred is not None and show != posixpath.dirname(season):
            _add(400, "INVALID_ARGUMENT", show_field, "季目录的 show_path 应为其直接上级剧目录")
    if show_zone != zone:
        _add(403, "PATH_OUT_OF_SANDBOX", show_field, "剧目录和季目录跨越了不同存储域")
    if errs:
        return None, errs
    return (zone, show, season, tid, sn), []


def serialize_external_issue(row: ExternalDirectoryIssue, *, deduplicated: bool = False) -> IssueRecordOut:
    result_out: IssueResultOut | None = None
    if row.result_json:
        try:
            parsed_res = json.loads(row.result_json)
            if isinstance(parsed_res, dict):
                result_out = IssueResultOut.model_validate(parsed_res)
        except Exception:
            result_out = None

    return IssueRecordOut(
        issue_id=row.id,
        external_issue_id=row.external_issue_id,
        status=row.status,  # type: ignore[arg-type]
        is_terminal=row.status in TERMINAL_ISSUE_STATUSES,
        deduplicated=deduplicated,
        storage_zone=row.storage_zone,  # type: ignore[arg-type]
        target=IssueTargetOut(
            show_path=row.show_path or "",
            season_path=row.season_path or "",
            tmdb_id=row.tmdb_id,
            season_number=row.season_number,
        ),
        result=result_out,
        created_at=_fmt_utc(row.created_at),
        updated_at=_fmt_utc(row.updated_at),
    )


async def _ensure_managed_season_record(
    db: AsyncSession,
    *,
    show_path: str,
    season_path: str,
    tmdb_id: int | None,
    season_number: int,
    status: str,
    status_detail: str,
    total_episodes: int | None,
    local_episode_count: int,
    recognized_episodes: list[int],
    missing_episodes: list[int],
    duplicate_episodes: list[int],
    season_finished: bool,
    archive_target_path: str | None = None,
    evidence: dict[str, Any] | None = None,
    conflict: dict[str, Any] | None = None,
    mapping: dict[str, Any] | None = None,
) -> tuple[SeasonRecord, str]:
    """更新既有最新 SeasonRecord，或将未建档 source_root 目录挂入 [OpenAPI托管初检] 任务以便在内部工作台闭环。"""
    rec = await _find_latest_season_record_by_path(db, season_path=season_path)
    now_dt = datetime.now(timezone.utc)
    if rec is None:
        category_dir = posixpath.dirname(show_path) or get_settings().source_root
        managed_task = await db.scalar(
            select(Task).where(
                Task.name == MANAGED_OPEN_TASK_NAME,
                Task.source_path == category_dir,
            )
        )
        if managed_task is None:
            managed_task = Task(
                name=MANAGED_OPEN_TASK_NAME,
                source_path=category_dir,
                media_type="auto",
                status="completed",
            )
            db.add(managed_task)
            await db.flush()

        raw_show_name = posixpath.basename(show_path)
        clean_show_name = re.sub(r"\s*\[tmdbid[=:]\d+\]\s*", "", raw_show_name, flags=re.I).strip() or raw_show_name
        settings = get_settings()
        arc_target = archive_target_path
        if not arc_target and settings.source_root and settings.archive_root:
            src_r = normalize_dir_path(settings.source_root)
            arc_r = normalize_dir_path(settings.archive_root)
            if season_path.startswith(src_r + "/"):
                arc_target = arc_r + season_path[len(src_r):]

        rec = SeasonRecord(
            task_id=managed_task.id,
            show_name=clean_show_name,
            show_path=show_path,
            tmdb_id=str(tmdb_id) if tmdb_id else None,
            season_number=season_number,
            season_path=season_path,
            total_episodes=total_episodes,
            local_episode_count=local_episode_count,
            recognized_episodes_json=json.dumps(recognized_episodes),
            missing_episodes_json=json.dumps(missing_episodes),
            duplicate_episodes_json=json.dumps(duplicate_episodes),
            status=status,
            status_detail=status_detail,
            archive_target_path=arc_target,
            season_finished=season_finished,
            evidence_json=json.dumps(evidence or {}, ensure_ascii=False),
            conflict_json=json.dumps(conflict or {}, ensure_ascii=False),
            mapping_json=json.dumps(mapping or {}, ensure_ascii=False),
            last_checked_at=now_dt,
        )
        db.add(rec)
        await db.flush()
        return rec, managed_task.id

    if tmdb_id and not rec.tmdb_id:
        rec.tmdb_id = str(tmdb_id)
    if total_episodes is not None:
        rec.total_episodes = total_episodes
    rec.local_episode_count = local_episode_count
    rec.recognized_episodes_json = json.dumps(recognized_episodes)
    rec.missing_episodes_json = json.dumps(missing_episodes)
    rec.duplicate_episodes_json = json.dumps(duplicate_episodes)
    rec.status = status
    rec.status_detail = status_detail
    if archive_target_path:
        rec.archive_target_path = archive_target_path
    rec.season_finished = season_finished
    if evidence is not None:
        rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
    if conflict is not None:
        rec.conflict_json = json.dumps(conflict, ensure_ascii=False)
    if mapping is not None:
        rec.mapping_json = json.dumps(mapping, ensure_ascii=False)
    rec.last_checked_at = now_dt
    return rec, rec.task_id


def _is_not_found_error(exc: BaseException) -> bool:
    # 代理 404 或 RPC 地址错误并不等于物理目录不存在。
    return isinstance(exc, FileNotFoundError) or getattr(exc, "status", None) == 5


async def _maybe_fire_issue_webhook(issue_id: str) -> None:
    """只认领一次，在释放数据库连接后发送。任何投递失败均不改写业务结论。"""
    from app.core.open_api_auth import scrub_nested_mapping

    try:
        async with async_session() as db:
            claimed = await db.execute(
                update(ExternalDirectoryIssue)
                .where(
                    ExternalDirectoryIssue.id == issue_id,
                    ExternalDirectoryIssue.status.in_(TERMINAL_ISSUE_STATUSES),
                    ExternalDirectoryIssue.notify_webhook.is_(True),
                    ExternalDirectoryIssue.webhook_status == "pending",
                )
                .values(webhook_status="sending")
            )
            if not claimed.rowcount:
                return
            row = await db.get(ExternalDirectoryIssue, issue_id)
            await db.commit()

        wh_status = "skipped"
        try:
            if row.webhook_target_url:
                payload = {
                    "data": scrub_nested_mapping(serialize_external_issue(row).model_dump(mode="json")),
                    "meta": build_open_meta().model_dump(mode="json", exclude_none=True),
                }
                wh_status = await deliver_static_webhook(
                    row.api_key_id, "issue.terminal", payload,
                    expected_webhook_url=row.webhook_target_url,
                )
        except Exception:
            wh_status = "failed"
        async with async_session() as db:
            await db.execute(
                update(ExternalDirectoryIssue)
                .where(ExternalDirectoryIssue.id == issue_id, ExternalDirectoryIssue.webhook_status == "sending")
                .values(webhook_status=wh_status)
            )
            await db.commit()
    except Exception as exc:
        log.warning("工单 %s 终态回调记录失败 (%s)", issue_id, type(exc).__name__)


class _InspectionLookup:
    """每次读取即缓存结果并关闭会话，网络探测期间不持有数据库连接。"""

    async def execute(self, stmt):
        async with async_session() as db:
            return await db.execute(stmt)

    async def scalars(self, stmt):
        return (await self.execute(stmt)).scalars()


def _record_snapshot(rec):
    if not rec:
        return None
    return (rec.id, rec.status, rec.updated_at, rec.last_checked_at, rec.tmdb_id, rec.total_episodes,
            rec.mapping_json, rec.conflict_json, rec.evidence_json)


def _video_signature(files):
    return sorted(
        (f["path"], str(f.get("id") or ""), int(f.get("size") or 0), str(f.get("modified") or ""))
        for f in files if not f["isDirectory"] and is_video_file(f["name"])
    )


async def _missing_metadata(cd2, files, show_path, check_path, season_num):
    """检查季 NFO 和海报，兼容海报放在剧根的 Emby 布局。"""
    def valid_names(entries):
        return [f["name"].lower() for f in entries if not f["isDirectory"] and int(f.get("size") or 0) > 0]

    names = valid_names(files)
    expected = {posixpath.splitext(f["name"])[0].lower() + ".nfo"
                for f in files if not f["isDirectory"] and is_video_file(f["name"])}
    has_nfo = bool(expected) and expected.issubset(set(names))
    poster = re.compile(rf"(?:poster|folder|season0*{season_num}-poster|season-specials-poster)\.(?:jpg|jpeg|png|webp)$")
    has_poster = any(poster.fullmatch(name) for name in names)
    if not has_poster and show_path != check_path:
        try:
            parents = checked_listing(await cd2.list_files(show_path, force_refresh=True), show_path)
        except Exception as exc:
            if not _is_not_found_error(exc):
                raise
        else:
            has_poster = any(poster.fullmatch(name) for name in valid_names(parents))
    return not has_nfo or not has_poster


async def _process_single_issue(
    issue_id: str,
    *,
    job_id: str | None = None,
    read_only_recheck: bool = False,
    verify_delays: tuple[float, ...] | None = None,
) -> None:
    """后台处理单个黑盒异常工单（按 requested_scope 分流至整剧核查链路或传统单季链路）。"""
    async with async_session() as db_peek:
        peek = await db_peek.get(ExternalDirectoryIssue, issue_id)
        if peek is None:
            return
        if peek.requested_scope == "show_tree":
            await _process_show_tree_issue(
                issue_id,
                job_id=job_id,
                read_only_recheck=read_only_recheck,
                verify_delays=verify_delays,
            )
            return
        if read_only_recheck:
            return
    await _process_legacy_single_issue(issue_id)


def _merge_restrictive_policy(live_pol: OpenIssuePolicy | None, snap_pol: OpenIssuePolicy) -> OpenIssuePolicy:
    """若管理端在工单排队期间收紧了自动动作开关或切为只读，执行期立即采用更严格策略（§12.4）。"""
    if live_pol is None:
        return OpenIssuePolicy(
            mode=snap_pol.mode,
            allowed_prefixes=snap_pol.allowed_prefixes,
            allowed_zones=snap_pol.allowed_zones,
            rules_version=snap_pol.rules_version,
            allow_source_refresh=False,
            allow_source_scrape=False,
            allow_archive_scrape=False,
            allow_root_nfo_scrape=False,
            allow_root_poster_scrape=False,
            allow_episode_nfo_scrape=False,
            mp_path_mapping_verified=False,
            mp_non_overwrite_verified=False,
            mp_storage=snap_pol.mp_storage,
            mp_path_prefix_map=snap_pol.mp_path_prefix_map,
        )
    prefixes = {a for a in snap_pol.allowed_prefixes for b in live_pol.allowed_prefixes
                if a == b or a.startswith(b + "/")}
    prefixes.update(b for a in snap_pol.allowed_prefixes for b in live_pol.allowed_prefixes
                    if b.startswith(a + "/"))
    zones = tuple(z for z in snap_pol.allowed_zones if z in live_pol.allowed_zones)
    if not live_pol.is_show_tree_enabled or not prefixes or not zones:
        return OpenIssuePolicy(mode=snap_pol.mode, allowed_prefixes=(), allowed_zones=())
    same_mapping = (snap_pol.mp_storage == live_pol.mp_storage and
                    snap_pol.mp_path_prefix_map == live_pol.mp_path_prefix_map)
    return OpenIssuePolicy(
        mode=snap_pol.mode,
        allowed_prefixes=tuple(sorted(prefixes)),
        allowed_zones=zones,
        auto_preserve_video=live_pol.auto_preserve_video and snap_pol.auto_preserve_video,
        rules_version=live_pol.rules_version or snap_pol.rules_version,
        allow_source_refresh=bool(snap_pol.allow_source_refresh and live_pol.allow_source_refresh),
        allow_source_scrape=bool(snap_pol.allow_source_scrape and live_pol.allow_source_scrape),
        allow_archive_scrape=bool(snap_pol.allow_archive_scrape and live_pol.allow_archive_scrape),
        allow_root_nfo_scrape=bool(snap_pol.allow_root_nfo_scrape and live_pol.allow_root_nfo_scrape),
        allow_root_poster_scrape=bool(snap_pol.allow_root_poster_scrape and live_pol.allow_root_poster_scrape),
        allow_episode_nfo_scrape=bool(snap_pol.allow_episode_nfo_scrape and live_pol.allow_episode_nfo_scrape),
        mp_path_mapping_verified=bool(same_mapping and snap_pol.mp_path_mapping_verified and live_pol.mp_path_mapping_verified),
        mp_non_overwrite_verified=bool(snap_pol.mp_non_overwrite_verified and live_pol.mp_non_overwrite_verified),
        mp_storage=live_pol.mp_storage or snap_pol.mp_storage,
        mp_path_prefix_map=live_pol.mp_path_prefix_map or snap_pol.mp_path_prefix_map,
    )


async def _verify_inflight_actions_readonly(issue_id: str, cd2: Any) -> bool:
    """对重启中断前已发出但未确认回执的写动作执行纯只读实盘后验，绝不重复调用 MP（T24/T31）。"""
    async with async_session() as db_a:
        actions = list((await db_a.scalars(
            select(ExternalIssueAction).where(
                ExternalIssueAction.issue_id == issue_id,
                ExternalIssueAction.status.in_(("dispatching", "pending_verify")),
            )
        )).all())
    if not actions:
        return False

    still_uncertain = False
    for act in actions:
        expected_files = _json_or(act.expected_files_json, [])
        pre_snap = _json_or(act.pre_snapshot_json, {})
        dir_path = act.target_path if act.action_type in ("mp_scrape_root_nfo", "mp_scrape_root_poster") else posixpath.dirname(act.target_path)
        if not dir_path or not isinstance(pre_snap, dict) or not isinstance(pre_snap.get("files"), list):
            async with async_session() as db_u:
                row = await db_u.get(ExternalIssueAction, act.id)
                if row and row.status in ("dispatching", "pending_verify"):
                    row.status = "uncertain"
                    row.error_message = "重启后缺少动作前置快照，转人工核实实盘状态"
                    await db_u.commit()
            still_uncertain = True
            continue
        try:
            post_entries = checked_listing(await cd2.list_files(dir_path, force_refresh=True), dir_path)
            post_snap = _video_and_sidecar_snapshot(post_entries)
            from app.services.show_tree_inspector import compare_assets
            mutated, _, matched = compare_assets(pre_snap, post_snap, expected_files)
            all_expected = bool(expected_files) and len(matched) == len(expected_files)
            async with async_session() as db_u:
                row = await db_u.get(ExternalIssueAction, act.id)
                if row and row.status in ("dispatching", "pending_verify"):
                    row.post_snapshot_json = json.dumps(post_snap, ensure_ascii=False)
                    if mutated:
                        row.status = "uncertain"
                        row.error_message = "重启复验发现既有文件发生变化，已停写并转人工核查"
                        still_uncertain = True
                    elif all_expected:
                        row.status = "verified"
                        row.verified_at = datetime.now(timezone.utc)
                        row.error_message = ""
                    else:
                        row.status = "pending_verify"
                        still_uncertain = True
                        row.error_message = "重启后只读复验未发现预期配套文件，未重复调用 MP"
                    await db_u.commit()
        except Exception:
            still_uncertain = True
    return still_uncertain


async def _process_show_tree_issue(
    issue_id: str,
    *,
    job_id: str | None = None,
    read_only_recheck: bool = False,
    verify_delays: tuple[float, ...] | None = None,
) -> None:
    """后台执行整剧目录树核查、受控动作与复验结案（短事务 -> 锁内无事务 I/O -> 代次校验短事务落盘）。"""
    from app.api.archive import _acquire_show_locks, _release_show_locks

    locks = []
    my_gen = 0
    claimed_job_id = job_id
    job_type = "reverify" if read_only_recheck else "initial_inspect"
    lease_owner = f"pid:{os.getpid()}"

    try:
        # ── 阶段 1：短事务领取工单与持久任务租约 ────────────────
        now_utc = datetime.now(timezone.utc)
        lease_until = now_utc + timedelta(minutes=5)
        async with async_session() as db_c:
            issue = await db_c.get(ExternalDirectoryIssue, issue_id)
            if issue is None or issue.status in TERMINAL_ISSUE_STATUSES:
                return
            is_reverify_run = bool(read_only_recheck or issue.status == "pending_internal")
            if not is_reverify_run and issue.status not in ("queued", "processing"):
                return
            my_gen = int(issue.worker_generation or 0) + 1
            next_status = "pending_internal" if issue.status == "pending_internal" else "processing"
            issue.status = next_status
            issue.worker_lease_owner = lease_owner
            issue.worker_lease_until = lease_until
            issue.worker_generation = my_gen
            issue.updated_at = now_utc

            job_row = await db_c.get(ExternalIssueJob, claimed_job_id) if claimed_job_id else None
            if job_row is None:
                job_row = await db_c.scalar(
                    select(ExternalIssueJob)
                    .where(
                        ExternalIssueJob.issue_id == issue_id,
                        ExternalIssueJob.status.in_(("queued", "running")),
                    )
                    .order_by(ExternalIssueJob.created_at.desc())
                    .limit(1)
                )
            if job_row is None:
                job_row = ExternalIssueJob(
                    id=new_issue_job_id(),
                    issue_id=issue_id,
                    job_type="reverify" if is_reverify_run else "initial_inspect",
                    status="running",
                    attempts=1,
                    lease_owner=lease_owner,
                    lease_until=lease_until,
                    generation=my_gen,
                    created_at=now_utc,
                    updated_at=now_utc,
                )
                db_c.add(job_row)
            else:
                job_type = job_row.job_type or job_type
                job_row.status = "running"
                job_row.attempts = int(job_row.attempts or 0) + 1
                job_row.lease_owner = lease_owner
                job_row.lease_until = lease_until
                job_row.generation = my_gen
                job_row.updated_at = now_utc
            claimed_job_id = job_row.id

            storage_zone = issue.storage_zone
            show_path = issue.requested_show_path or issue.show_path
            caller_tmdb_id = issue.tmdb_id
            expected_dir_id = issue.expected_directory_id or issue.observed_directory_id
            api_key_id = issue.api_key_id
            snap_policy = parse_open_issue_policy(_json_or(issue.policy_snapshot_json, {}))
            prior_was_pending = is_reverify_run
            from app.services.automation_queue import Work, allowed, enqueue, now
            await enqueue(db_c, "cd2spect", show_path, issue_id=issue_id)
            work = await db_c.get(Work, issue_id)
            if work.status != "alert":
                work.status = "running"
                work.revision += 1
                work.due = now()+900
            await db_c.commit()

        # ── 阶段 2：获取同剧互斥锁并读取只读基线快照 ─────────────
        locks = await _acquire_show_locks([show_path])
        norm_show, cur_zone = validate_and_classify_sandbox_path(show_path)
        if cur_zone != storage_zone:
            raise ValueError("工单等待期间受管根范围已变更")

        live_key = get_Key_by_id(api_key_id, check_expiry=True) if api_key_id else None
        live_policy = live_key.issue_policy if live_key and "issue:submit" in live_key.scopes else None
        eff_policy = _merge_restrictive_policy(live_policy, snap_policy)
        if live_policy is None or not _check_policy_path_allowed(norm_show, storage_zone, eff_policy)[0]:
            raise ValueError("受管范围已撤销")
        if read_only_recheck:
            eff_policy = OpenIssuePolicy(
                mode=eff_policy.mode,
                allowed_prefixes=eff_policy.allowed_prefixes,
                allowed_zones=eff_policy.allowed_zones,
                rules_version=eff_policy.rules_version,
                allow_source_refresh=False,
                allow_source_scrape=False,
                allow_archive_scrape=False,
                allow_root_nfo_scrape=False,
                allow_root_poster_scrape=False,
                allow_episode_nfo_scrape=False,
                mp_path_mapping_verified=False,
                mp_non_overwrite_verified=False,
                mp_storage=eff_policy.mp_storage,
                mp_path_prefix_map=eff_policy.mp_path_prefix_map,
            )

        existing_source_records: dict[str, SeasonRecord] = {}
        initial_source_snapshots: dict[str, Any] = {}
        archive_linked_source_records: dict[str, SeasonRecord] = {}
        pending_dir_groups: list[DirectoryGroup] = []

        async with async_session() as db_r:
            cur_issue = await db_r.get(ExternalDirectoryIssue, issue_id)
            if cur_issue is None or cur_issue.status in TERMINAL_ISSUE_STATUSES or cur_issue.worker_generation != my_gen:
                return
            if storage_zone == "source_root":
                src_stmt = (
                    select(SeasonRecord)
                    .join(Task, SeasonRecord.task_id == Task.id)
                    .where(SeasonRecord.show_path == norm_show)
                    .order_by(
                        Task.updated_at.desc(),
                        literal_column("tasks.rowid").desc(),
                        SeasonRecord.updated_at.desc(),
                        literal_column("season_records.rowid").desc(),
                    )
                )
                for rec in (await db_r.scalars(src_stmt)).all():
                    nsp = normalize_dir_path(rec.season_path)
                    if nsp and nsp not in existing_source_records:
                        existing_source_records[nsp] = rec
                        initial_source_snapshots[nsp] = _record_snapshot(rec)
                pending_dir_groups = list((await db_r.scalars(
                    select(DirectoryGroup).where(DirectoryGroup.status == "pending_confirm")
                )).all())
            else:
                arc_stmt = (
                    select(SeasonRecord)
                    .where(
                        or_(
                            SeasonRecord.archive_target_path == norm_show,
                            SeasonRecord.archive_target_path.like(f"{norm_show}/%"),
                        )
                    )
                    .order_by(SeasonRecord.updated_at.desc(), literal_column("season_records.rowid").desc())
                )
                for rec in (await db_r.scalars(arc_stmt)).all():
                    nap = normalize_dir_path(rec.archive_target_path)
                    if nap and nap not in archive_linked_source_records:
                        archive_linked_source_records[nap] = rec

        # ── 阶段 3：无数据库写事务执行全剧强读、核查与受控动作 ───
        settings = get_settings()
        cd2 = CloudDrive2Client()
        mp = MoviePilotClient() if (settings.mp_url and settings.mp_token) else None
        tmdb = TMDBClient() if settings.tmdb_api_key else None
        action_summary: dict[str, Any] = {
            "refreshed_seasons": 0,
            "scraped_files": [],
            "actions_executed": [],
            "blocked_reasons": [],
            "has_unverified_write": False,
            "unexpected_mutation": False,
        }
        try:
            from app.services.automation_flow import run_flow

            async def current_policy(db):
                current = await db.get(ExternalDirectoryIssue, issue_id)
                key = get_Key_by_id(api_key_id, check_expiry=True)
                return (current is not None and current.worker_generation == my_gen
                        and current.status not in TERMINAL_ISSUE_STATUSES and key is not None
                        and "issue:submit" in key.scopes
                        and _merge_restrictive_policy(key.issue_policy, snap_policy) == eff_policy
                        and _check_policy_path_allowed(norm_show, storage_zone, eff_policy)[0])

            async def can_write():
                return not read_only_recheck and await allowed(work, current_policy)

            report, action_summary = await run_flow(
                work, can_write, verify_delays if verify_delays is not None else DEFAULT_MP_VERIFY_DELAYS,
                show_path=norm_show, storage_zone=storage_zone, caller_tmdb_id=caller_tmdb_id,
                expected_directory_id=expected_dir_id, policy=eff_policy, cd2=cd2, mp=mp, tmdb=tmdb,
                settings=settings, existing_source_records=existing_source_records,
                archive_linked_source_records=archive_linked_source_records, pending_dir_groups=pending_dir_groups)
        finally:
            await cd2.close()
            if mp is not None:
                await mp.close()
            if tmdb is not None:
                await tmdb.close()

        # ── 阶段 4：按 §9.1 严格优先级评估结案并短事务原子落盘 ───
        now_done = datetime.now(timezone.utc)
        now_iso = _fmt_utc(now_done)

        async with async_session() as db_w:
            issue_w = await db_w.get(ExternalDirectoryIssue, issue_id)
            if (
                issue_w is None
                or issue_w.status in TERMINAL_ISSUE_STATUSES
                or issue_w.worker_generation != my_gen
            ):
                return

            # 复查是否仍存在未确认写动作（含重启/并发写入）
            uncertain_actions = list((await db_w.scalars(
                select(ExternalIssueAction).where(
                    ExternalIssueAction.issue_id == issue_id,
                    ExternalIssueAction.status.in_(("dispatching", "pending_verify", "uncertain")),
                )
            )).all())
            has_unverified_write = bool(uncertain_actions or action_summary.get("has_unverified_write"))
            action_summary["has_unverified_write"] = has_unverified_write

            # 同步内部核查明细表（保留此前人工 waived_no_action 的明细记录，更新实盘最新发现）
            prev_findings = list((await db_w.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == issue_id)
            )).all())
            waived_keys = {
                (pf.relative_path, pf.rule_code, pf.object_key): pf.waive_reason
                for pf in prev_findings
                if pf.finding_status == "waived_no_action"
            }
            await db_w.execute(
                delete(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == issue_id)
            )
            for fd in report.findings:
                wkey = (fd.relative_path, fd.rule_code, fd.object_key)
                if wkey in waived_keys and fd.finding_status in OPEN_FINDING_STATUSES:
                    fd.finding_status = "waived_no_action"
                db_w.add(ExternalIssueFinding(
                    id=new_issue_finding_id(),
                    issue_id=issue_id,
                    scope_type=fd.scope_type,
                    season_number=fd.season_number,
                    relative_path=fd.relative_path,
                    target_path=fd.target_path,
                    rule_code=fd.rule_code,
                    cd2spect_code=fd.cd2spect_code,
                    problem_code=fd.problem_code,
                    object_key=fd.object_key,
                    finding_status=fd.finding_status,
                    evidence_json=json.dumps(fd.evidence, ensure_ascii=False),
                    waive_reason=waived_keys.get(wkey, ""),
                    created_at=now_done,
                    updated_at=now_done,
                ))

            summary_payload = build_show_tree_summary_payload(
                report=report,
                policy=eff_policy,
                action_summary=action_summary,
            )
            uncovered = (report.coverage or {}).get("uncovered_branches") or []
            open_findings = [f for f in report.findings if f.finding_status in OPEN_FINDING_STATUSES]
            all_problem_codes = sorted({f.problem_code for f in report.findings if f.problem_code})
            open_problem_codes = sorted({f.problem_code for f in open_findings if f.problem_code})

            # 严格冻结剧根身份，永不回填 season_path / season_number
            issue_w.show_path = norm_show
            issue_w.requested_show_path = norm_show
            issue_w.season_path = ""
            issue_w.season_number = None
            if report.observed_directory_id:
                issue_w.observed_directory_id = report.observed_directory_id
            if report.observed_tmdb_id and not issue_w.tmdb_id:
                issue_w.tmdb_id = report.observed_tmdb_id
            issue_w.inspection_summary_json = json.dumps(summary_payload, ensure_ascii=False)
            issue_w.worker_lease_owner = None
            issue_w.worker_lease_until = None
            issue_w.state_version = int(issue_w.state_version or 1) + 1
            issue_w.updated_at = now_done

            # §9.1 严格优先级决策：
            # 1) 存在未确认写动作 -> pending_internal（绝不草率结案或驳回）
            if has_unverified_write:
                issue_w.status = "pending_internal"
                issue_w.resolution_code = None
                issue_w.detected_problems_json = json.dumps(
                    sorted(set(open_problem_codes) | ({"unexpected_asset_mutation"} if action_summary.get("unexpected_mutation") else {"pending_verification"})), ensure_ascii=False
                )
                issue_w.result_json = None
            # 2) 剧根不存在或明确非法目标 -> rejected / INVALID_TARGET
            elif report.target_not_found or report.invalid_target_reason:
                res_obj = IssueResultOut(
                    resolution_code="INVALID_TARGET",
                    detected_problems=["directory_not_found" if report.target_not_found else "invalid_show_target"],
                    summary=build_external_show_tree_summary(
                        report=report, resolution_code="INVALID_TARGET", action_summary=action_summary
                    ),
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
                issue_w.status = "rejected"
                issue_w.resolution_code = "INVALID_TARGET"
                issue_w.detected_problems_json = json.dumps(res_obj.detected_problems)
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_done
            # 3) 严重读取故障无法完成可信核查 -> failed / EXECUTION_ERROR（若此前已在待人工则保留待人工并留痕）
            elif report.fatal_read_error:
                if prior_was_pending or eff_policy.auto_preserve_video:
                    issue_w.status = "pending_internal"
                    issue_w.resolution_code = None
                    issue_w.detected_problems_json = json.dumps(["metadata_unreadable"])
                    issue_w.result_json = None
                else:
                    res_obj = IssueResultOut(
                        resolution_code="EXECUTION_ERROR",
                        detected_problems=["metadata_unreadable"],
                        summary=build_external_show_tree_summary(
                            report=report, resolution_code="EXECUTION_ERROR", action_summary=action_summary
                        ),
                        before_season_status=None,
                        after_season_status=None,
                        local_episode_count=None,
                        total_episodes=None,
                        missing_episodes=[],
                        duplicate_episodes=[],
                        finished_at=now_iso,
                    )
                    issue_w.status = "failed"
                    issue_w.resolution_code = "EXECUTION_ERROR"
                    issue_w.detected_problems_json = json.dumps(["metadata_unreadable"])
                    issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                    issue_w.finished_at = now_done
            # 4) 存在未覆盖分支或任意未解决问题明细 -> pending_internal
            elif uncovered or open_findings or action_summary.get("retry"):
                probs = sorted(set(open_problem_codes) | ({"scan_incomplete"} if uncovered else set()))
                issue_w.status = "pending_internal"
                issue_w.resolution_code = None
                issue_w.detected_problems_json = json.dumps(probs, ensure_ascii=False)
                issue_w.result_json = None
            # 5) 复验或人工处理后全部解决 -> resolved / INTERNAL_HANDLED
            elif prior_was_pending or action_summary.get("restored") or any(f.finding_status in ("verified_resolved", "waived_no_action") for f in report.findings):
                res_obj = IssueResultOut(
                    resolution_code="INTERNAL_HANDLED",
                    detected_problems=all_problem_codes,
                    summary=build_external_show_tree_summary(
                        report=report,
                        resolution_code="INTERNAL_HANDLED",
                        action_summary=action_summary,
                        admin_note="实盘复验全部核查项已通过",
                    ),
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
                issue_w.status = "resolved"
                issue_w.resolution_code = "INTERNAL_HANDLED"
                issue_w.detected_problems_json = json.dumps(all_problem_codes, ensure_ascii=False)
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_done
            # 6) 全部通过受控自动动作并复验完成 -> AUTO_SCRAPED / AUTO_REFRESHED
            elif action_summary.get("scraped_files"):
                res_obj = IssueResultOut(
                    resolution_code="AUTO_SCRAPED",
                    detected_problems=all_problem_codes,
                    summary=build_external_show_tree_summary(
                        report=report, resolution_code="AUTO_SCRAPED", action_summary=action_summary
                    ),
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
                issue_w.status = "resolved"
                issue_w.resolution_code = "AUTO_SCRAPED"
                issue_w.detected_problems_json = json.dumps(all_problem_codes, ensure_ascii=False)
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_done
            elif int(action_summary.get("refreshed_seasons") or 0) > 0:
                res_obj = IssueResultOut(
                    resolution_code="AUTO_REFRESHED",
                    detected_problems=[],
                    summary=build_external_show_tree_summary(
                        report=report, resolution_code="AUTO_REFRESHED", action_summary=action_summary
                    ),
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
                issue_w.status = "resolved"
                issue_w.resolution_code = "AUTO_REFRESHED"
                issue_w.detected_problems_json = "[]"
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_done
            # 7) 全剧覆盖完整、0 问题、0 修改 -> NO_ISSUE_FOUND
            else:
                res_obj = IssueResultOut(
                    resolution_code="NO_ISSUE_FOUND",
                    detected_problems=[],
                    summary=build_external_show_tree_summary(
                        report=report, resolution_code="NO_ISSUE_FOUND", action_summary=action_summary
                    ),
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
                issue_w.status = "resolved"
                issue_w.resolution_code = "NO_ISSUE_FOUND"
                issue_w.detected_problems_json = "[]"
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_done

            current_work = await db_w.get(Work, issue_id)
            if issue_w.status == "pending_internal":
                if current_work and current_work.status in ("done", "running"):
                    current_work.status = "waiting"
                    current_work.due = now() + 1800
            elif current_work and current_work.status != "alert":
                current_work.status = "done" if issue_w.status == "resolved" else "stopped"
                current_work.due = 0
            if claimed_job_id:
                job_w = await db_w.get(ExternalIssueJob, claimed_job_id)
                if job_w is not None:
                    job_w.status = "completed"
                    job_w.lease_owner = None
                    job_w.lease_until = None
                    job_w.finished_at = now_done
                    job_w.updated_at = now_done
            await db_w.commit()

    except Exception as exc:
        log.warning("整剧异常工单处理失败 [%s]: %s", issue_id, type(exc).__name__)
        now_err = datetime.now(timezone.utc)
        async with async_session() as db_err:
            issue_e = await db_err.get(ExternalDirectoryIssue, issue_id)
            if claimed_job_id:
                job_e = await db_err.get(ExternalIssueJob, claimed_job_id)
                if job_e is not None:
                    job_e.status = "failed"
                    job_e.last_error = scrub_sensitive_text(type(exc).__name__)
                    job_e.lease_owner = None
                    job_e.lease_until = None
                    job_e.finished_at = now_err
                    job_e.updated_at = now_err
            if issue_e and issue_e.status not in TERMINAL_ISSUE_STATUSES and issue_e.worker_generation == my_gen:
                issue_e.worker_lease_owner = None
                issue_e.worker_lease_until = None
                issue_e.updated_at = now_err
                from app.services.automation_queue import Work, now
                interrupted = await db_err.get(Work, issue_id)
                if interrupted and interrupted.status not in ("alert", "stopped"):
                    interrupted.reason = "授权或服务异常，请核对来源和连接 (" + type(exc).__name__ + ")"
                    interrupted.status = "waiting" if issue_e.status == "pending_internal" else "stopped"
                    interrupted.due = now() + 1800
                    interrupted.updated = now()
                if issue_e.status != "pending_internal":
                    res_obj = IssueResultOut(
                        resolution_code="EXECUTION_ERROR",
                        detected_problems=[],
                        summary="整剧目录或元数据服务核验失败，请管理员核对服务状态后重试",
                        before_season_status=None,
                        after_season_status=None,
                        local_episode_count=None,
                        total_episodes=None,
                        missing_episodes=[],
                        duplicate_episodes=[],
                        finished_at=_fmt_utc(now_err),
                    )
                    issue_e.status = "failed"
                    issue_e.resolution_code = "EXECUTION_ERROR"
                    issue_e.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                    issue_e.finished_at = now_err
                    issue_e.state_version = int(issue_e.state_version or 1) + 1
            await db_err.commit()
    finally:
        _release_show_locks(locks)
        if _ISSUE_BG_TASKS.get(issue_id) is asyncio.current_task():
            _ISSUE_BG_TASKS.pop(issue_id, None)
    try:
        await _maybe_fire_issue_webhook(issue_id)
    except Exception as exc:
        log.warning("整剧工单已写入，终态通知失败 [%s]: %s", issue_id, type(exc).__name__)


async def _process_legacy_single_issue(issue_id: str) -> None:
    """后台处理单个传统单季黑盒异常工单（严格遵循“短事务读 -> 无锁远程 I/O -> 短事务落盘”三段式）。"""
    from app.api.archive import _acquire_show_locks, _release_show_locks

    locks = []
    try:
        # ── 阶段 1：短事务接单并读取快照 ───────────────────────
        async with async_session() as db_r:
            claim = await db_r.execute(
                update(ExternalDirectoryIssue)
                .where(ExternalDirectoryIssue.id == issue_id, ExternalDirectoryIssue.status == "queued")
                .values(status="processing", updated_at=datetime.now(timezone.utc))
            )
            if not claim.rowcount:
                return
            issue = await db_r.get(ExternalDirectoryIssue, issue_id)
            storage_zone = issue.storage_zone
            show_path = issue.show_path
            season_path = issue.season_path
            check_path = season_path or show_path
            season_num = issue.season_number if issue.season_number is not None else 1
            tmdb_id = issue.tmdb_id
            await db_r.commit()

        # 等待同剧互斥锁时不持有 SQL 会话，入锁后再读状态，避免覆盖并发工作台结果。
        locks = await _acquire_show_locks([show_path, check_path])
        if any(validate_and_classify_sandbox_path(p)[1] != storage_zone for p in (show_path, check_path)):
            raise ValueError("工单等待期间受管路径已变更")
        async with async_session() as db_r:
            issue = await db_r.get(ExternalDirectoryIssue, issue_id)
            if issue is None or issue.status != "processing":
                return
            existing_rec = None
            if season_path:
                if storage_zone == "source_root":
                    existing_rec = await _find_latest_season_record_by_path(db_r, season_path=season_path)
                else:
                    existing_rec = await db_r.scalar(
                        select(SeasonRecord).where(SeasonRecord.archive_target_path == season_path)
                        .order_by(SeasonRecord.updated_at.desc(), literal_column("season_records.rowid").desc())
                    )
            before_status = existing_rec.status if existing_rec and storage_zone == "source_root" else None
            initial_snapshot = _record_snapshot(existing_rec)
            existing_total = existing_rec.total_episodes if existing_rec else None
            existing_finished = bool(existing_rec.season_finished) if existing_rec else True
            existing_task_id = existing_rec.task_id if existing_rec else ""
            expected_id = str(existing_rec.tmdb_id or "") if existing_rec else ""
            directory_id = extract_dir_tmdb_id(posixpath.basename(show_path))
            trusted_id = expected_id or directory_id
            identity_dispute = bool(
                (tmdb_id and trusted_id and trusted_id != str(tmdb_id))
                or (existing_rec and existing_rec.season_number != season_num)
            )
            has_multi_dir_conflict = False
            if trusted_id and storage_zone == "source_root":
                groups = await db_r.scalars(
                    select(DirectoryGroup).where(
                        DirectoryGroup.tmdb_id == trusted_id, DirectoryGroup.status == "pending_confirm",
                    )
                )
                has_multi_dir_conflict = any(
                    (existing_task_id and group.task_id == existing_task_id)
                    or any(isinstance(ent, dict) and ent.get("norm_path") == show_path
                           for ent in json.loads(group.paths_json or "[]"))
                    for group in groups
                )
            issue.before_season_status = before_status
            await db_r.commit()

        # ── 阶段 2：无数据库写锁执行 CD2 实盘扫描与非破坏核验 ──
        settings = get_settings()
        cd2 = CloudDrive2Client()
        mp = MoviePilotClient() if (settings.mp_url and settings.mp_token) else None
        tmdb = TMDBClient() if settings.tmdb_api_key else None

        files: list[dict[str, Any]] = []
        not_found = False
        diag_from_engine = None
        auto_scraped = False

        try:
            try:
                files = checked_listing(await cd2.list_files(check_path, force_refresh=True), check_path)
                # 仅提供剧目录时，按实盘识别唯一的季。多季不猜选第一季、不递归补刮。
                if not season_path:
                    seasons = [
                        (f["path"], _parse_season_from_dirname(f["name"]))
                        for f in files if f["isDirectory"] and _parse_season_from_dirname(f["name"]) is not None
                    ]
                    if len(seasons) == 1 and not _video_signature(files):
                        season_path, season_num = seasons[0]
                        check_path = season_path
                        files = checked_listing(await cd2.list_files(check_path, force_refresh=True), check_path)
                    elif not seasons and _video_signature(files):
                        season_path = show_path
            except Exception as list_exc:
                if _is_not_found_error(list_exc):
                    not_found = True
                else:
                    raise

            # 单季体检不递归扫描无关剧目；只接受目标季的精确命中。
            if (not not_found and storage_zone == "source_root" and season_path
                    and _video_signature(files) and not identity_dispute):
                insp_res = await run_inspection(
                    task_id=existing_task_id or "open_api_probe",
                    source_path=season_path,
                    cd2_client=cd2,
                    mp_client=mp,
                    tmdb_client=tmdb,
                    archive_root=settings.archive_root,
                    global_source_root=settings.source_root,
                    only_season_path=season_path,
                    db=_InspectionLookup(),
                    persist_metadata=False,
                    sync_directory_groups=False,
                )
                diag_from_engine = next(
                    (s for s in insp_res.seasons if normalize_dir_path(s.season_path) == season_path
                     and s.season_number == season_num), None,
                )
                if diag_from_engine and diag_from_engine.tmdb_id and tmdb_id:
                    identity_dispute = str(diag_from_engine.tmdb_id) != str(tmdb_id)

            if not not_found:
                file_entries = [f for f in files if isinstance(f, dict) and not f.get("isDirectory")]
                video_entries = [f for f in file_entries if is_video_file(str(f.get("name") or ""))]
                has_zero_byte = any(int(f.get("size") or 0) <= 0 for f in video_entries)

                parsed_eps = [
                    parse_episode(str(f.get("name") or ""), str(f.get("path") or ""), int(f.get("size") or 0))
                    for f in video_entries
                ]
                has_unnormalized_extras = any(ep.is_extra or ep.is_special for ep in parsed_eps) if season_num > 0 else False
                unknown_video = any(not ep.episode_numbers and not (ep.is_extra or ep.is_special) for ep in parsed_eps)
                wrong_season = any(ep.season_number not in (None, season_num) for ep in parsed_eps)
                regular_eps_flat: list[int] = []
                for ep in parsed_eps:
                    if season_num > 0 and (ep.is_extra or ep.is_special):
                        continue
                    if ep.season_number not in (None, season_num):
                        continue
                    regular_eps_flat.extend(ep.episode_numbers)

                ep_counts = Counter(
                    (n, ep.segment_part) for ep in parsed_eps
                    if ep.season_number in (None, season_num) and not (season_num > 0 and (ep.is_extra or ep.is_special))
                    for n in ep.episode_numbers
                )
                segments = analyze_regular_segment_integrity(files, season_num, existing_total, require_positive_size=True)
                incomplete = set(segments["incomplete_episodes"])
                file_recognized = sorted(set(regular_eps_flat) - incomplete)
                file_duplicates = sorted({n for (n, _), c in ep_counts.items() if c > 1})

                if diag_from_engine is not None:
                    eff_total = diag_from_engine.total_episodes
                    eff_local_cnt = diag_from_engine.local_episode_count
                    eff_recognized = list(diag_from_engine.recognized_episodes or [])
                    eff_missing = list(diag_from_engine.missing_episodes or [])
                    eff_duplicates = list(diag_from_engine.duplicate_episodes or [])
                    eff_status = diag_from_engine.status
                    eff_detail = diag_from_engine.status_detail or ""
                    eff_finished = bool(diag_from_engine.season_finished)
                    eff_evidence = diag_from_engine.evidence or {}
                    eff_conflict = diag_from_engine.conflict or {}
                    eff_mapping = diag_from_engine.mapping or {}
                    eff_arc_target = diag_from_engine.archive_target_path
                    engine_tid = str(diag_from_engine.tmdb_id or trusted_id)
                    eff_tid = int(engine_tid) if engine_tid.isdigit() else None
                    has_multi_dir_conflict |= bool((eff_evidence.get("directory_group") or {}).get("requires_confirm"))
                else:
                    eff_total = existing_total
                    eff_local_cnt = len(video_entries)
                    eff_recognized = file_recognized
                    eff_duplicates = file_duplicates
                    eff_finished = existing_finished
                    # 未知总集数时只查已观察范围内的断档，不把视频文件数充作官方集数。
                    end = eff_total or min(10000, max(eff_recognized, default=0))
                    eff_missing = sorted(set(range(1, end + 1)) - set(eff_recognized)) if eff_finished else []
                    if eff_local_cnt == 0:
                        eff_status = "unknown"
                        eff_detail = "目录内未检测到有效正片视频文件"
                    else:
                        eff_status, eff_detail = diagnose_season(
                            recognized=eff_recognized,
                            total_episodes=eff_total,
                            season_finished=eff_finished,
                            has_duplicates=bool(eff_duplicates),
                            duplicate_episodes=eff_duplicates,
                            allow_bonus_specials=False,
                        )
                        if storage_zone == "source_root":
                            eff_status = "review_needed" if eff_duplicates else "unknown"
                            eff_detail = "未取得完整跨源诊断，需在工作台核对本季"
                    eff_evidence = {}
                    eff_conflict = {}
                    eff_mapping = {}
                    eff_arc_target = None
                    eff_tid = int(trusted_id) if trusted_id.isdigit() else None

                # 归纳内部细分问题码（严禁触发任何物理删除/移动）
                problems: list[str] = []
                if before_status in TERMINAL_STATUSES:
                    problems.append("record_locked")
                if not season_path and any(f["isDirectory"] for f in files):
                    problems.append("show_scope_review")
                elif not video_entries:
                    problems.append("empty_shell_directory")
                if has_zero_byte:
                    problems.append("zero_byte_corrupted_video")
                if unknown_video:
                    problems.append("unrecognized_video")
                if incomplete:
                    problems.append("incomplete_segments")
                if identity_dispute or wrong_season or eff_status == "identity_review" or eff_conflict.get("blocking"):
                    problems.append("identity_or_season_mismatch")
                if has_multi_dir_conflict:
                    problems.append("multi_directory_conflict")
                if eff_duplicates:
                    problems.append("duplicate_episode_versions")
                if eff_total and eff_recognized and max(eff_recognized) > eff_total:
                    problems.append("tail_special_overflow")
                if has_unnormalized_extras:
                    problems.append("unnormalized_extras")
                if eff_missing or eff_status in ("download_needed", "period_missing"):
                    problems.append("missing_aired_episodes")
                if storage_zone == "source_root":
                    if eff_status in ("already_archived", "archive_check"):
                        problems.append("redundant_source_covered_by_archive")
                    elif eff_status not in ("archive_ready", "airing") and not problems:
                        problems.append("total_or_broadcast_dispute")
                if diag_from_engine is not None:
                    fresh = checked_listing(await cd2.list_files(check_path, force_refresh=True), check_path)
                    if _video_signature(fresh) != _video_signature(files):
                        problems.append("files_changed")
                    files = fresh

                if not problems and await _missing_metadata(cd2, files, show_path, check_path, season_num):
                    problems.append("missing_scrape_metadata")
                    # 旧单季请求没有整剧范围及非覆盖证明，禁止隐式递归补刮。
        finally:
            await cd2.close()
            if mp is not None:
                await mp.close()
            if tmdb is not None:
                await tmdb.close()

        # ── 阶段 3：短事务落盘结案或转入 pending_internal ──────
        now_utc = datetime.now(timezone.utc)
        now_iso = _fmt_utc(now_utc)

        async with async_session() as db_w:
            issue_w = await db_w.get(ExternalDirectoryIssue, issue_id)
            if not issue_w or issue_w.status != "processing":
                return

            if not_found:
                res_obj = IssueResultOut(
                    resolution_code="INVALID_TARGET",
                    detected_problems=["directory_not_found"],
                    summary="目标目录在网盘中不存在",
                    before_season_status=before_status,
                    after_season_status=before_status,
                    finished_at=now_iso,
                )
                issue_w.status = "rejected"
                issue_w.resolution_code = "INVALID_TARGET"
                issue_w.detected_problems_json = json.dumps(["directory_not_found"])
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_utc
                issue_w.updated_at = now_utc
                issue_w.state_version = int(issue_w.state_version or 1) + 1
                await db_w.commit()
            else:
                updated_task_id = ""
                if season_path:
                    issue_w.season_path = season_path
                    issue_w.season_number = season_num
                if storage_zone == "source_root" and season_path:
                    latest = await _find_latest_season_record_by_path(db_w, season_path=season_path)
                    if _record_snapshot(latest) != initial_snapshot:
                        problems.append("record_locked")
                        auto_scraped = False
                if (storage_zone == "source_root" and season_path
                        and not {"record_locked", "files_changed"}.intersection(problems)
                        and not identity_dispute and (diag_from_engine is not None or existing_rec is None)):
                    _, updated_task_id = await _ensure_managed_season_record(
                        db_w,
                        show_path=show_path,
                        season_path=season_path,
                        tmdb_id=eff_tid,
                        season_number=season_num,
                        status=eff_status,
                        status_detail=eff_detail,
                        total_episodes=eff_total,
                        local_episode_count=eff_local_cnt,
                        recognized_episodes=eff_recognized,
                        missing_episodes=eff_missing,
                        duplicate_episodes=eff_duplicates,
                        season_finished=eff_finished,
                        archive_target_path=eff_arc_target,
                        evidence=eff_evidence if diag_from_engine is not None else None,
                        conflict=eff_conflict if diag_from_engine is not None else None,
                        mapping=eff_mapping if diag_from_engine is not None else None,
                    )
                    if updated_task_id:
                        await refresh_task_summary(updated_task_id, db_w)

                if auto_scraped:
                    res_obj = IssueResultOut(
                        resolution_code="AUTO_SCRAPED",
                        detected_problems=["missing_scrape_metadata"],
                        summary="已调用 MoviePilot 补刮，经实盘复核 NFO 和海报均已到位，视频清单保持一致",
                        before_season_status=before_status,
                        after_season_status=eff_status if storage_zone == "source_root" else "healthy",
                        local_episode_count=eff_local_cnt,
                        total_episodes=eff_total,
                        missing_episodes=eff_missing,
                        duplicate_episodes=eff_duplicates,
                        finished_at=now_iso,
                    )
                    issue_w.status = "resolved"
                    issue_w.resolution_code = "AUTO_SCRAPED"
                    issue_w.detected_problems_json = json.dumps(["missing_scrape_metadata"])
                    issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                    issue_w.finished_at = now_utc
                elif problems:
                    # 存在需物理删改或内部工作台人工裁决的问题 -> 置为 pending_internal，零自动删盘
                    issue_w.status = "pending_internal"
                    issue_w.resolution_code = None
                    issue_w.detected_problems_json = json.dumps(problems)
                    issue_w.result_json = None
                else:
                    # 目录健康合规：区分“刷新纠偏了旧异常缓存”与“原本即无异常”
                    was_stale = before_status not in (None, "archive_ready", "airing")
                    res_code = "AUTO_REFRESHED" if (storage_zone == "source_root" and (was_stale or before_status is None)) else "NO_ISSUE_FOUND"
                    summary_txt = (
                        f"已完成实盘目录强刷与跨源核验，剧季状态已刷新为 {eff_status}"
                        if res_code == "AUTO_REFRESHED"
                        else "实盘核验未发现重复、断档或元数据缺失" + ("，尚无官方总集数可核对季末" if not eff_total else "")
                    )
                    res_obj = IssueResultOut(
                        resolution_code=res_code,  # type: ignore[arg-type]
                        detected_problems=[],
                        summary=summary_txt,
                        before_season_status=before_status,
                        after_season_status=eff_status if storage_zone == "source_root" else "healthy",
                        local_episode_count=eff_local_cnt,
                        total_episodes=eff_total,
                        missing_episodes=eff_missing,
                        duplicate_episodes=eff_duplicates,
                        finished_at=now_iso,
                    )
                    issue_w.status = "resolved"
                    issue_w.resolution_code = res_code
                    issue_w.detected_problems_json = "[]"
                    issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                    issue_w.finished_at = now_utc

                if eff_tid and not issue_w.tmdb_id:
                    issue_w.tmdb_id = eff_tid
                issue_w.updated_at = now_utc
                issue_w.state_version = int(issue_w.state_version or 1) + 1
                await db_w.commit()

    except Exception as exc:
        log.warning("黑盒异常工单处理失败 [%s]: %s", issue_id, type(exc).__name__)
        now_utc = datetime.now(timezone.utc)
        async with async_session() as db_err:
            issue_e = await db_err.get(ExternalDirectoryIssue, issue_id)
            if issue_e and issue_e.status not in TERMINAL_ISSUE_STATUSES:
                res_obj = IssueResultOut(
                    resolution_code="EXECUTION_ERROR",
                    detected_problems=[],
                    summary="目录或元数据服务核验失败，请管理员核对服务状态后重新提单",
                    before_season_status=issue_e.before_season_status,
                    finished_at=_fmt_utc(now_utc),
                )
                issue_e.status = "failed"
                issue_e.resolution_code = "EXECUTION_ERROR"
                issue_e.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_e.finished_at = now_utc
                issue_e.updated_at = now_utc
                await db_err.commit()
    finally:
        _release_show_locks(locks)
        if _ISSUE_BG_TASKS.get(issue_id) is asyncio.current_task():
            _ISSUE_BG_TASKS.pop(issue_id, None)
    try:
        await _maybe_fire_issue_webhook(issue_id)
    except Exception as exc:
        log.warning("工单已写入，终态通知失败 [%s]: %s", issue_id, type(exc).__name__)


def _canonical_issue_request_dict(req: IssueCreateRequest) -> dict[str, Any]:
    """生成向后兼容 v2.6.46 的规范化请求投影：新增可选字段缺省时完全排除，保障升级前后 24h 幂等哈希一致。"""
    dumped = req.model_dump(mode="json")
    target = dumped.get("target")
    if isinstance(target, dict) and req.target.scope is None and req.target.expected_directory_id is None:
        target.pop("scope", None)
        target.pop("expected_directory_id", None)
    return dumped


def _compute_issue_request_hash(req: IssueCreateRequest) -> str:
    dumped = _canonical_issue_request_dict(req)
    canonical = {
        "external_issue_id": req.external_issue_id or "",
        "target": dumped["target"],
        "symptom": dumped["symptom"],
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _resolve_issue_execution_mode_collect(
    db: AsyncSession,
    target: IssueTargetInput,
    principal: OpenApiKeyPrincipal,
    index: int,
    ext_id: str | None,
) -> tuple[tuple[str, str, str, str, int | None, int | None] | None, list[_ItemValidationError]]:
    """根据显式 target.scope 与当前 Key 绑定的 issue_policy 判定受理模式并收集该条目全部独立业务错误。

    返回: ((requested_scope, storage_zone, show_path, season_path, tmdb_id, season_number) | None, errors)
    """
    policy = principal.issue_policy
    raw_show = (target.show_path or "").strip()
    raw_season = (target.season_path or "").strip()
    raw_exp_dir = (target.expected_directory_id or "").strip()
    item_errors: list[_ItemValidationError] = []

    def _add(status_code: int, code: str, rel_field: str, reason: str) -> None:
        item_errors.append(_ItemValidationError(
            status_code=status_code,
            code=code,
            rel_field=rel_field,
            reason=reason,
            index=index,
            external_issue_id=ext_id,
        ))

    if target.scope == "show_tree":
        if not raw_show:
            _add(400, "INVALID_ARGUMENT", "target.show_path", "scope=show_tree 必须提供非空 show_path")
        if raw_season:
            _add(400, "INVALID_ARGUMENT", "target.season_path", "scope=show_tree 禁止同时传入 season_path")
        if target.season_number is not None:
            _add(400, "INVALID_ARGUMENT", "target.season_number", "scope=show_tree 禁止同时传入 season_number")
        if not policy.is_show_tree_enabled:
            _add(
                403,
                "FORBIDDEN_SCOPE",
                "target.scope",
                "当前开放 API Key 未启用整剧核查策略或尚未绑定允许的 TV 路径前缀与存储域",
            )
            return None, item_errors
        norm_show = ""
        zone = ""
        if raw_show:
            try:
                norm_show, zone = validate_and_classify_sandbox_path(raw_show)
            except OpenApiError as exc:
                _add(exc.status_code, exc.code, "target.show_path", exc.message)
            else:
                ok_path, reason = _check_policy_path_allowed(norm_show, zone, policy)
                if not ok_path:
                    _add(403, "PATH_OUT_OF_SANDBOX", "target.show_path", reason)
        if item_errors:
            return None, item_errors
        tid = target.tmdb_id
        if tid is None:
            extracted = extract_dir_tmdb_id(posixpath.basename(norm_show))
            if extracted.isdigit():
                tid = int(extracted)
        return ("show_tree", zone, norm_show, "", tid, None), []

    # 未传 scope：若当前 Key 锁定为正式整剧模式，禁止退回旧无范围写入路径（§4.5）
    if policy.mode == "show_tree_strict":
        _add(
            400,
            "INVALID_ARGUMENT",
            "target.scope",
            "当前开放 API Key 已配置为正式整剧模式 (show_tree_strict)，请在 target 中显式传入 scope='show_tree'",
        )
        return None, item_errors

    # 兼容现版 cd2spect：show_tree_compat 策略下，无季参数的 show_path 请求走整剧只读核查（§4.4）
    if policy.mode == "show_tree_compat" and raw_show and not raw_season and target.season_number is None:
        if not policy.is_show_tree_enabled:
            _add(
                403,
                "FORBIDDEN_SCOPE",
                "target.show_path",
                "当前开放 API Key 的整剧兼容策略尚未绑定有效路径前缀与存储域，已拦截受理",
            )
            return None, item_errors
        try:
            norm_show, zone = validate_and_classify_sandbox_path(raw_show)
        except OpenApiError as exc:
            _add(exc.status_code, exc.code, "target.show_path", exc.message)
            return None, item_errors
        ok_path, reason = _check_policy_path_allowed(norm_show, zone, policy)
        if not ok_path:
            _add(403, "PATH_OUT_OF_SANDBOX", "target.show_path", reason)
            return None, item_errors
        tid = target.tmdb_id
        if tid is None:
            extracted = extract_dir_tmdb_id(posixpath.basename(norm_show))
            if extracted.isdigit():
                tid = int(extracted)
        return ("show_tree", zone, norm_show, "", tid, None), []

    # 其余身份或显式季请求沿用传统单季契约
    if raw_exp_dir:
        _add(400, "INVALID_ARGUMENT", "target.expected_directory_id", "expected_directory_id 仅在整剧核查模式下支持")
    if not (raw_show or raw_season or target.tmdb_id):
        _add(400, "INVALID_ARGUMENT", "target", "请提供 season_path、show_path 或 tmdb_id")
        return None, item_errors
    resolved_legacy, legacy_errors = await _resolve_target_from_input_collect(db, target, index, ext_id)
    item_errors.extend(legacy_errors)
    if item_errors or resolved_legacy is None:
        return None, item_errors
    zone, show, season, tid, sn = resolved_legacy
    return ("legacy", zone, show, season, tid, sn), []


async def _prevalidate_issue_batch(
    db: AsyncSession,
    requests: list[IssueCreateRequest],
    principal: OpenApiKeyPrincipal,
    key: str,
    batch: bool,
    cutoff: datetime,
) -> tuple[list[_ResolvedIssuePlan], list[_ItemValidationError]]:
    """只读预校验：无写盘、不遇错即停，一次收集全部可独立判断的业务坏项及批内外部单号冲突。"""
    plans: list[_ResolvedIssuePlan] = []
    errors: list[_ItemValidationError] = []
    seen_show_tree_ext_ids: dict[str, tuple[str, int]] = {}

    for index, req in enumerate(requests):
        req_hash = _compute_issue_request_hash(req)
        ext_id = (req.external_issue_id or "").strip() or None
        legacy_key = f"{key}#{index}" if key and batch else (key or None)

        if legacy_key:
            legacy = await db.scalar(select(ExternalDirectoryIssue).where(
                ExternalDirectoryIssue.idempotency_key == legacy_key,
                ExternalDirectoryIssue.api_key_id == principal.key_id,
                ExternalDirectoryIssue.created_at >= cutoff,
            ))
            if legacy is not None:
                if legacy.request_hash != req_hash or legacy.notify_webhook != req.notify_webhook:
                    errors.append(_ItemValidationError(
                        status_code=409,
                        code="IDEMPOTENCY_CONFLICT",
                        rel_field="" if batch else "Idempotency-Key",
                        reason="原工单与本次提交内容不一致",
                        index=index,
                        external_issue_id=ext_id,
                    ))
                    continue
                plans.append(_ResolvedIssuePlan(
                    index=index,
                    req=req,
                    req_hash=req_hash,
                    ext_id=ext_id,
                    legacy_key=legacy_key,
                    reuse_issue_id=legacy.id,
                ))
                continue

        resolved, item_errors = await _resolve_issue_execution_mode_collect(
            db, req.target, principal, index, ext_id
        )
        if item_errors or resolved is None:
            errors.extend(item_errors)
            continue

        requested_scope, zone, show, season, tid, sn = resolved
        reuse_issue_id: str | None = None

        if requested_scope == "show_tree" and ext_id:
            alias = await db.scalar(select(ExternalIssueAlias).where(
                ExternalIssueAlias.api_key_id == principal.key_id,
                ExternalIssueAlias.external_issue_id == ext_id,
            ))
            if alias is not None:
                if alias.request_hash != req_hash:
                    errors.append(_ItemValidationError(
                        status_code=409,
                        code="IDEMPOTENCY_CONFLICT",
                        rel_field="external_issue_id",
                        reason="同一 external_issue_id 的请求内容与原受理记录不一致，不能修改既有工单",
                        index=index,
                        external_issue_id=ext_id,
                    ))
                    continue
                existing_by_alias = await db.get(ExternalDirectoryIssue, alias.issue_id)
                if existing_by_alias is not None:
                    reuse_issue_id = existing_by_alias.id
            else:
                prev_seen = seen_show_tree_ext_ids.get(ext_id)
                if prev_seen is not None:
                    prev_hash, _prev_idx = prev_seen
                    if prev_hash != req_hash:
                        errors.append(_ItemValidationError(
                            status_code=409,
                            code="IDEMPOTENCY_CONFLICT",
                            rel_field="external_issue_id",
                            reason="同批次内重复的 external_issue_id 请求内容不一致，不能映射不同工单",
                            index=index,
                            external_issue_id=ext_id,
                        ))
                        continue
                else:
                    seen_show_tree_ext_ids[ext_id] = (req_hash, index)

        plans.append(_ResolvedIssuePlan(
            index=index,
            req=req,
            req_hash=req_hash,
            ext_id=ext_id,
            legacy_key=legacy_key,
            reuse_issue_id=reuse_issue_id,
            requested_scope=requested_scope,
            storage_zone=zone,
            show_path=show,
            season_path=season,
            tmdb_id=tid,
            season_number=sn,
        ))

    return plans, errors


async def _register_resolved_issue_plan(
    db: AsyncSession,
    plan: _ResolvedIssuePlan,
    principal: OpenApiKeyPrincipal,
    now_utc: datetime,
) -> tuple[ExternalDirectoryIssue, bool]:
    """仅在调用者的 BEGIN IMMEDIATE 短事务内工作，不提交、不发起网络请求。"""
    req = plan.req
    req_hash = plan.req_hash
    ext_id = plan.ext_id

    if plan.reuse_issue_id:
        existing = await db.get(ExternalDirectoryIssue, plan.reuse_issue_id)
        if existing is not None:
            return existing, False

    requested_scope = plan.requested_scope
    zone = plan.storage_zone
    show = plan.show_path
    season = plan.season_path
    tid = plan.tmdb_id
    sn = plan.season_number

    if requested_scope == "show_tree":
        # 1. 整剧模式持久化 external_issue_id 受理映射（同号同正文复用，同号改正文拒绝 §5.3）
        if ext_id:
            alias = await db.scalar(select(ExternalIssueAlias).where(
                ExternalIssueAlias.api_key_id == principal.key_id,
                ExternalIssueAlias.external_issue_id == ext_id,
            ))
            if alias is not None:
                if alias.request_hash != req_hash:
                    raise OpenApiError(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        "同一 external_issue_id 的请求内容与原受理记录不一致，不能修改既有工单",
                    )
                existing_by_alias = await db.get(ExternalDirectoryIssue, alias.issue_id)
                if existing_by_alias is not None:
                    return existing_by_alias, False

        # 2. 按 (api_key_id, storage_zone, requested_show_path, requested_scope='show_tree') 归并活动单
        active = await db.scalar(select(ExternalDirectoryIssue).where(
            ExternalDirectoryIssue.api_key_id == principal.key_id,
            ExternalDirectoryIssue.storage_zone == zone,
            ExternalDirectoryIssue.requested_show_path == show,
            ExternalDirectoryIssue.requested_scope == "show_tree",
            ExternalDirectoryIssue.status.in_(ACTIVE_ISSUE_STATUSES),
        ).order_by(ExternalDirectoryIssue.created_at.desc(), ExternalDirectoryIssue.id.desc()))
        if active is not None:
            if ext_id:
                db.add(ExternalIssueAlias(
                    id=new_issue_alias_id(),
                    api_key_id=principal.key_id,
                    external_issue_id=ext_id,
                    issue_id=active.id,
                    request_hash=req_hash,
                    is_primary=False,
                    created_at=now_utc,
                ))
                await db.flush()
            return active, False

        has_wh = bool(principal.webhook_url and principal.webhook_secret and req.notify_webhook)
        row = ExternalDirectoryIssue(
            id=new_issue_id(),
            external_issue_id=ext_id,
            request_hash=req_hash,
            api_key_id=principal.key_id,
            storage_zone=zone,
            requested_scope="show_tree",
            requested_show_path=show,
            show_path=show,
            season_path="",
            tmdb_id=tid,
            season_number=None,
            expected_directory_id=(req.target.expected_directory_id or "").strip() or None,
            symptom_json=json.dumps(req.symptom.model_dump(mode="json"), ensure_ascii=False),
            policy_snapshot_json=json.dumps(principal.issue_policy.to_dict(), ensure_ascii=False),
            status="queued",
            notify_webhook=req.notify_webhook,
            webhook_status="pending" if has_wh else "not_configured",
            webhook_target_url=principal.webhook_url if has_wh else "",
            created_at=now_utc,
            updated_at=now_utc,
            state_version=1,
        )
        db.add(row)
        from app.services.automation_queue import enqueue
        await enqueue(db, "cd2spect", show, issue_id=row.id)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise
        if ext_id:
            db.add(ExternalIssueAlias(
                id=new_issue_alias_id(),
                api_key_id=principal.key_id,
                external_issue_id=ext_id,
                issue_id=row.id,
                request_hash=req_hash,
                is_primary=True,
                created_at=now_utc,
            ))
        # 与工单同一事务原子入队持久化任务（§7.4 杜绝返回 202 却无任务）
        db.add(ExternalIssueJob(
            id=new_issue_job_id(),
            issue_id=row.id,
            job_type="initial_inspect",
            status="queued",
            trigger_reason="api_submit",
            created_at=now_utc,
            updated_at=now_utc,
        ))
        await db.flush()
        return row, True

    # 传统单季模式（100% 保留 v2.6.46 兼容语义）
    active = await db.scalar(select(ExternalDirectoryIssue).where(
        ExternalDirectoryIssue.api_key_id == principal.key_id,
        ExternalDirectoryIssue.storage_zone == zone,
        ExternalDirectoryIssue.requested_scope == "legacy",
        ExternalDirectoryIssue.season_path == season,
        *([] if season else [ExternalDirectoryIssue.show_path == show]),
        ExternalDirectoryIssue.status.in_(ACTIVE_ISSUE_STATUSES),
    ).order_by(ExternalDirectoryIssue.created_at.desc(), ExternalDirectoryIssue.id.desc()))
    if active:
        return active, False

    has_wh = bool(principal.webhook_url and principal.webhook_secret and req.notify_webhook)
    row = ExternalDirectoryIssue(
        id=new_issue_id(),
        external_issue_id=ext_id,
        request_hash=req_hash,
        api_key_id=principal.key_id,
        storage_zone=zone,
        requested_scope="legacy",
        requested_show_path=show,
        show_path=show,
        season_path=season,
        tmdb_id=tid,
        season_number=sn,
        symptom_json=json.dumps(req.symptom.model_dump(mode="json"), ensure_ascii=False),
        status="queued",
        notify_webhook=req.notify_webhook,
        webhook_status="pending" if has_wh else "not_configured",
        webhook_target_url=principal.webhook_url if has_wh else "",
        created_at=now_utc,
        updated_at=now_utc,
        state_version=1,
    )
    db.add(row)
    await db.flush()
    return row, True


async def _check_existing_submission(
    db: AsyncSession,
    digest: str,
    body_hash: str,
    principal: OpenApiKeyPrincipal,
    *,
    cutoff: datetime | None = None,
) -> list[IssueRecordOut] | None:
    """检查 24 小时批次/单条幂等回执；同键同参返回原回执，同键异参抛出全局 409（不伪造条目下标）。"""
    from app.models.external_issue import IssueSubmission

    stmt = select(IssueSubmission).where(IssueSubmission.key_digest == digest)
    if cutoff is not None:
        stmt = stmt.where(IssueSubmission.created_at >= cutoff)
    previous = await db.scalar(stmt)
    if previous is None:
        return None
    if previous.request_hash != body_hash:
        raise OpenApiError(409, "IDEMPOTENCY_CONFLICT", "同一 Idempotency-Key 的请求内容或批次顺序已变化")
    ids = json.loads(previous.issue_ids_json)
    rows = (await db.scalars(select(ExternalDirectoryIssue).where(
        ExternalDirectoryIssue.id.in_(ids),
        ExternalDirectoryIssue.api_key_id == principal.key_id,
    ))).all()
    records = {r.id: r for r in rows}
    if any(i not in records for i in ids):
        raise OpenApiError(409, "IDEMPOTENCY_CONFLICT", "原受理回执不完整，请核对工单记录")
    return [serialize_external_issue(records[i], deduplicated=True) for i in ids]


async def _accept_issues(
    body: IssueCreateRequest | IssueBatchCreateRequest,
    principal: OpenApiKeyPrincipal,
    idempotency_key: str | None,
) -> tuple[list[IssueRecordOut], list[str]]:
    """三段式原子受理：只读预校验 → 统一错误汇总 → BEGIN IMMEDIATE 并发复验与事务登记。"""
    from app.models.external_issue import IssueSubmission

    batch = isinstance(body, IssueBatchCreateRequest)
    requests = body.items if batch else [body]
    key = (idempotency_key or "").strip()
    if idempotency_key is not None and not key:
        raise OpenApiError(400, "INVALID_ARGUMENT", "Idempotency-Key 不能为空")
    digest = hashlib.sha256(json.dumps([principal.key_id, batch, key]).encode()).hexdigest()
    params = [_canonical_issue_request_dict(r) for r in requests]
    body_hash = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()

    # 1. 只读预校验（不占写锁，一次性汇总全部可独立判断的业务坏项）
    async with async_session() as db_ro:
        now_ro = datetime.now(timezone.utc)
        cutoff_ro = now_ro - timedelta(hours=24)
        if key:
            replayed = await _check_existing_submission(db_ro, digest, body_hash, principal, cutoff=cutoff_ro)
            if replayed is not None:
                return replayed, []
        _ro_plans, ro_errors = await _prevalidate_issue_batch(db_ro, requests, principal, key, batch, cutoff_ro)
        if ro_errors:
            _raise_aggregated_issue_errors(ro_errors, batch=batch)

    # 2. BEGIN IMMEDIATE 短写事务内重新确认并发状态并原子登记整批
    async with async_session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        if key:
            replayed = await _check_existing_submission(db, digest, body_hash, principal, cutoff=cutoff)
            if replayed is not None:
                return replayed, []

        plans, errors = await _prevalidate_issue_batch(db, requests, principal, key, batch, cutoff)
        if errors:
            _raise_aggregated_issue_errors(errors, batch=batch)

        created: list[str] = []
        out: list[IssueRecordOut] = []
        for plan in plans:
            row, fresh = await _register_resolved_issue_plan(db, plan, principal, now)
            if fresh:
                created.append(row.id)
            out.append(serialize_external_issue(row, deduplicated=not fresh))
        if key:
            await db.execute(delete(IssueSubmission).where(IssueSubmission.created_at < cutoff))
            db.add(IssueSubmission(
                key_digest=digest,
                request_hash=body_hash,
                issue_ids_json=json.dumps([item.issue_id for item in out]),
                created_at=now,
            ))
        await db.commit()
    return out, created


_BATCH_RUNNERS: set[asyncio.Task] = set()


def _start_issue(issue_id: str, *, job_id: str | None = None, read_only_recheck: bool = False) -> asyncio.Task:
    task = asyncio.create_task(
        _process_single_issue(issue_id, job_id=job_id, read_only_recheck=read_only_recheck)
    )
    _ISSUE_BG_TASKS[issue_id] = task
    return task


async def create_external_issue(
    req: IssueCreateRequest,
    principal: OpenApiKeyPrincipal,
    *,
    idempotency_key: str | None = None,
) -> tuple[int, IssueRecordOut, dict[str, str]]:
    """只有首次受理者可调度。wait_seconds=0 时直接返回受理快照。"""
    items, created = await _accept_issues(req, principal, idempotency_key)
    out = items[0]
    task = _start_issue(out.issue_id) if created else _ISSUE_BG_TASKS.get(out.issue_id)
    if req.wait_seconds > 0 and task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=req.wait_seconds)
        except asyncio.TimeoutError:
            pass
        async with async_session() as db:
            fresh = await db.get(ExternalDirectoryIssue, out.issue_id)
            if fresh:
                out = serialize_external_issue(fresh, deduplicated=out.deduplicated)
    if out.is_terminal:
        return 200, out, {}
    return 202, out, {"Location": f"/api/open/v1/issues/{out.issue_id}"}


async def create_external_issues_batch(
    req: IssueBatchCreateRequest,
    principal: OpenApiKeyPrincipal,
    *,
    idempotency_key: str | None = None,
) -> IssueBatchAcceptedOut:
    items, created = await _accept_issues(req, principal, idempotency_key)

    async def run_serially() -> None:
        for iid in created:
            try:
                await _start_issue(iid)
            except Exception as exc:
                log.error("批次工单 %s 处理异常 (%s)", iid, type(exc).__name__)

    if created:
        runner = asyncio.create_task(run_serially())
        _BATCH_RUNNERS.add(runner)
        runner.add_done_callback(_BATCH_RUNNERS.discard)
    return IssueBatchAcceptedOut(
        accepted_count=len(created), deduplicated_count=len(items) - len(created), items=items
    )


async def get_external_issue(
    db: AsyncSession, issue_id: str, principal: OpenApiKeyPrincipal
) -> IssueRecordOut:
    row = await db.get(ExternalDirectoryIssue, issue_id)
    if not row or ("read:all" not in principal.scopes and row.api_key_id != principal.key_id):
        raise OpenApiError(404, "TARGET_NOT_FOUND", "异常工单不存在")
    return serialize_external_issue(row)


async def list_external_issues(
    db: AsyncSession,
    *,
    principal: OpenApiKeyPrincipal,
    status: str | None = None,
    is_terminal: bool | None = None,
    external_issue_id: str | None = None,
    tmdb_id: int | None = None,
    season_path: str | None = None,
    updated_after: datetime | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[IssueRecordOut], OpenApiPaginationMeta]:
    filters = []
    if "read:all" not in principal.scopes:
        filters.append(ExternalDirectoryIssue.api_key_id == principal.key_id)
    if status:
        filters.append(ExternalDirectoryIssue.status == status.strip())
    if is_terminal is True:
        filters.append(ExternalDirectoryIssue.status.in_(list(TERMINAL_ISSUE_STATUSES)))
    elif is_terminal is False:
        filters.append(ExternalDirectoryIssue.status.in_(list(ACTIVE_ISSUE_STATUSES)))
    if external_issue_id:
        ext_q = external_issue_id.strip()
        alias_subq = select(ExternalIssueAlias.issue_id).where(
            ExternalIssueAlias.external_issue_id == ext_q
        )
        if "read:all" not in principal.scopes:
            alias_subq = alias_subq.where(ExternalIssueAlias.api_key_id == principal.key_id)
        filters.append(
            or_(
                ExternalDirectoryIssue.external_issue_id == ext_q,
                ExternalDirectoryIssue.id.in_(alias_subq),
            )
        )
    if tmdb_id is not None:
        filters.append(ExternalDirectoryIssue.tmdb_id == tmdb_id)
    if season_path:
        norm_sp, _ = validate_and_classify_sandbox_path(season_path)
        filters.append(
            or_(
                ExternalDirectoryIssue.season_path == norm_sp,
                ExternalDirectoryIssue.show_path == norm_sp,
                ExternalDirectoryIssue.requested_show_path == norm_sp,
            )
        )
    if updated_after is not None:
        # 统一 SQLite 19 位秒级历史文本与 26 位微秒文本，避免同秒边界漏单（§2.2 / §6.2）
        bound_utc = (
            updated_after.replace(tzinfo=timezone.utc)
            if updated_after.tzinfo is None
            else updated_after.astimezone(timezone.utc)
        )
        bound_str = bound_utc.strftime("%Y-%m-%d %H:%M:%S.%f")
        filters.append(
            text(
                "CASE "
                "WHEN instr(replace(external_directory_issues.updated_at, '+00:00', ''), '.') = 0 "
                "THEN replace(external_directory_issues.updated_at, '+00:00', '') || '.000000' "
                "ELSE replace(external_directory_issues.updated_at, '+00:00', '') "
                "END >= :updated_after_bound"
            ).bindparams(updated_after_bound=bound_str)
        )

    count_stmt = select(func.count()).select_from(ExternalDirectoryIssue)
    if filters:
        count_stmt = count_stmt.where(*filters)
    total = int((await db.scalar(count_stmt)) or 0)

    total_pages = math.ceil(total / page_size) if total > 0 else 0
    stmt = select(ExternalDirectoryIssue)
    if filters:
        stmt = stmt.where(*filters)
    stmt = (
        stmt.order_by(ExternalDirectoryIssue.updated_at.desc(), ExternalDirectoryIssue.id.desc())
        .offset(min((page - 1) * page_size, total))
        .limit(page_size)
    )
    rows = list((await db.scalars(stmt)).all())
    items = [serialize_external_issue(r) for r in rows]
    page_meta = OpenApiPaginationMeta(
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
        has_next=page < total_pages,
    )
    return items, page_meta


# ── MediaFlow 内部工作台结案联动钩子 ──────────────────────────

_PROBLEM_LABELS = {
    **SHOW_TREE_PROBLEM_LABELS,
    "show_scope_review": "剧目录含子目录或多个季，请按季核对",
    "empty_shell_directory": "目录中没有有效视频",
    "zero_byte_corrupted_video": "视频或文件大小为零",
    "unrecognized_video": "存在无法识别集号的视频",
    "incomplete_segments": "正片分段不完整",
    "identity_or_season_mismatch": "作品或季号存在冲突",
    "multi_directory_conflict": "同一作品有多个目录待确认",
    "duplicate_episode_versions": "同集存在多个版本",
    "tail_special_overflow": "集号超出资料总数或存在断崖异常集号",
    "unnormalized_extras": "花絮或特别篇需核对归属",
    "missing_aired_episodes": "本地存在集号断档或已播缺集",
    "redundant_source_covered_by_archive": "源端和归档库覆盖关系待核对",
    "total_or_broadcast_dispute": "集数、播期或识别结果待核实",
    "record_locked": "原记录已结案或在核验期间发生了变化，已保留工作台结果",
    "files_changed": "核验期间视频清单发生变化",
    "missing_scrape_metadata": "未核实 NFO 和海报均已到位",
}


def _json_or(raw, default):
    try:
        obj = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return obj if isinstance(obj, type(default)) else default


async def internal_pending_issues(
    db: AsyncSession,
    page: int,
    page_size: int,
    *,
    scope: str | None = None,
    storage_zone: str | None = None,
) -> dict[str, Any]:
    """只供内部工作台读取待办；不透出 Key、回调地址或数据库内部上下文。"""
    model = ExternalDirectoryIssue
    conds = [model.status == "pending_internal"]
    if scope in ("show_tree", "legacy"):
        conds.append(model.requested_scope == scope)
    if storage_zone in ("source_root", "archive_root"):
        conds.append(model.storage_zone == storage_zone)

    total = await db.scalar(select(func.count()).select_from(model).where(*conds))
    rows = (await db.scalars(
        select(model).where(*conds).order_by(model.updated_at.desc(), model.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    items = []
    for row in rows:
        problems = _json_or(row.detected_problems_json, [])
        symptom = _json_or(row.symptom_json, {})
        show_tree_summary = _json_or(row.inspection_summary_json, {}) if row.requested_scope == "show_tree" else None
        items.append({
            "issue_id": row.id,
            "external_issue_id": row.external_issue_id,
            "requested_scope": row.requested_scope or "legacy",
            "state_version": int(row.state_version or 1),
            "storage_zone": row.storage_zone,
            "show_path": row.show_path,
            "season_path": row.season_path,
            "tmdb_id": row.tmdb_id,
            "season_number": row.season_number,
            "updated_at": _fmt_utc(row.updated_at),
            "symptom": {
                "category": symptom.get("category", "unknown"),
                "summary": scrub_sensitive_text(str(symptom.get("summary") or "")),
                "episodes": symptom.get("episodes", []),
            },
            "detected_problems": problems,
            "diagnosis": [_PROBLEM_LABELS.get(str(code), "待核对") for code in problems],
            "show_tree_summary": show_tree_summary,
        })
    return {"total": int(total or 0), "page": page, "page_size": page_size, "items": items}


async def internal_get_issue_detail(db: AsyncSession, issue_id: str) -> dict[str, Any] | None:
    """内部工作台查看单张工单完整核查明细、动作回执与任务历史（含已结案记录，脱敏无密钥）。"""
    row = await db.get(ExternalDirectoryIssue, issue_id)
    if row is None:
        return None
    problems = _json_or(row.detected_problems_json, [])
    symptom = _json_or(row.symptom_json, {})
    result_obj = _json_or(row.result_json, {}) if row.result_json else None
    show_tree_summary = _json_or(row.inspection_summary_json, {}) if row.requested_scope == "show_tree" else None

    findings_rows = list((await db.scalars(
        select(ExternalIssueFinding)
        .where(ExternalIssueFinding.issue_id == issue_id)
        .order_by(ExternalIssueFinding.relative_path.asc(), ExternalIssueFinding.rule_code.asc(), ExternalIssueFinding.id.asc())
    )).all())
    actions_rows = list((await db.scalars(
        select(ExternalIssueAction)
        .where(ExternalIssueAction.issue_id == issue_id)
        .order_by(ExternalIssueAction.created_at.desc())
    )).all())
    jobs_rows = list((await db.scalars(
        select(ExternalIssueJob)
        .where(ExternalIssueJob.issue_id == issue_id)
        .order_by(ExternalIssueJob.created_at.desc())
        .limit(10)
    )).all())

    return {
        "issue_id": row.id,
        "external_issue_id": row.external_issue_id,
        "requested_scope": row.requested_scope or "legacy",
        "state_version": int(row.state_version or 1),
        "status": row.status,
        "is_terminal": row.status in TERMINAL_ISSUE_STATUSES,
        "resolution_code": row.resolution_code,
        "storage_zone": row.storage_zone,
        "show_path": row.show_path,
        "season_path": row.season_path,
        "tmdb_id": row.tmdb_id,
        "season_number": row.season_number,
        "created_at": _fmt_utc(row.created_at),
        "updated_at": _fmt_utc(row.updated_at),
        "finished_at": _fmt_utc(row.finished_at) if row.finished_at else None,
        "symptom": {
            "category": symptom.get("category", "unknown"),
            "summary": scrub_sensitive_text(str(symptom.get("summary") or "")),
            "episodes": symptom.get("episodes", []),
        },
        "detected_problems": problems,
        "diagnosis": [_PROBLEM_LABELS.get(str(code), "待核对") for code in problems],
        "result": result_obj,
        "show_tree_summary": show_tree_summary,
        "findings": [
            {
                "id": f.id,
                "scope_type": f.scope_type,
                "season_number": f.season_number,
                "relative_path": f.relative_path,
                "target_path": f.target_path,
                "rule_code": f.rule_code,
                "cd2spect_code": f.cd2spect_code,
                "problem_code": f.problem_code,
                "label": _PROBLEM_LABELS.get(f.problem_code, f.problem_code),
                "object_key": f.object_key,
                "finding_status": f.finding_status,
                "evidence": _json_or(f.evidence_json, {}),
                "waive_reason": scrub_sensitive_text(f.waive_reason or ""),
                "updated_at": _fmt_utc(f.updated_at),
            }
            for f in findings_rows
        ],
        "actions": [
            {
                "id": a.id,
                "action_type": a.action_type,
                "target_path": a.target_path,
                "status": a.status,
                "expected_files": _json_or(a.expected_files_json, []),
                "error_message": scrub_sensitive_text(a.error_message or ""),
                "created_at": _fmt_utc(a.created_at),
                "verified_at": _fmt_utc(a.verified_at) if a.verified_at else None,
            }
            for a in actions_rows
        ],
        "jobs": [
            {
                "id": j.id,
                "job_type": j.job_type,
                "status": j.status,
                "trigger_reason": scrub_sensitive_text(j.trigger_reason or ""),
                "attempts": j.attempts,
                "last_error": scrub_sensitive_text(j.last_error or ""),
                "created_at": _fmt_utc(j.created_at),
                "finished_at": _fmt_utc(j.finished_at) if j.finished_at else None,
            }
            for j in jobs_rows
        ],
    }


async def internal_recheck_issue(issue_id: str) -> dict[str, Any]:
    """工作台手动点击「重新核查」：只读重读整剧目录并复算结案，不新建外部工单、不写盘（§9.2 / §10.2）。"""
    async with async_session() as db:
        row = await db.get(ExternalDirectoryIssue, issue_id)
        if row is None:
            raise LookupError("工单不存在")
        if row.status != "pending_internal":
            raise ValueError("仅待内部核处的工单支持重新核查，请先刷新列表")
        if row.requested_scope != "show_tree":
            raise ValueError("该历史单季工单不支持整剧重查，请在对应剧季工作台核对后登记结论")
        now_utc = datetime.now(timezone.utc)
        job = ExternalIssueJob(
            id=new_issue_job_id(),
            issue_id=issue_id,
            job_type="reverify",
            status="queued",
            trigger_reason="manual_recheck",
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(job)
        await db.commit()
        jid = job.id

    await _process_show_tree_issue(issue_id, job_id=jid, read_only_recheck=True)
    async with async_session() as db_after:
        detail = await internal_get_issue_detail(db_after, issue_id)
        assert detail is not None
        return detail


async def recover_show_tree_issues_on_startup() -> list[tuple[str, str]]:
    """服务启动时按 §7.4 恢复在途整剧工单与未确认写动作（不重复调用 MP，保留 pending_internal）。

    返回待调度后台执行的 (issue_id, job_id) 列表。
    """
    to_schedule: list[tuple[str, str]] = []
    now_utc = datetime.now(timezone.utc)
    now_iso = _fmt_utc(now_utc)
    async with async_session() as db:
        rows = list((await db.scalars(
            select(ExternalDirectoryIssue).where(
                ExternalDirectoryIssue.requested_scope == "show_tree",
                ExternalDirectoryIssue.status.in_(("queued", "processing", "pending_internal")),
            )
        )).all())
        for issue in rows:
            # 检查是否存在重启前已发出但未确认回执的写动作
            inflight_acts = list((await db.scalars(
                select(ExternalIssueAction).where(
                    ExternalIssueAction.issue_id == issue.id,
                    ExternalIssueAction.status.in_(("dispatching", "pending_verify")),
                )
            )).all())
            if inflight_acts:
                issue.status = "pending_internal"
                issue.worker_lease_owner = None
                issue.worker_lease_until = None
                issue.updated_at = now_utc
                vjob = ExternalIssueJob(
                    id=new_issue_job_id(),
                    issue_id=issue.id,
                    job_type="verify_action",
                    status="queued",
                    trigger_reason="startup_verify_action",
                    created_at=now_utc,
                    updated_at=now_utc,
                )
                db.add(vjob)
                await db.flush()
                to_schedule.append((issue.id, vjob.id))
                continue

            active_job = await db.scalar(
                select(ExternalIssueJob)
                .where(
                    ExternalIssueJob.issue_id == issue.id,
                    ExternalIssueJob.status.in_(("queued", "running")),
                )
                .order_by(ExternalIssueJob.created_at.desc())
                .limit(1)
            )
            if issue.status in ("queued", "processing"):
                if active_job is not None and int(active_job.attempts or 0) >= int(active_job.max_attempts or 3):
                    res_obj = IssueResultOut(
                        resolution_code="EXECUTION_ERROR",
                        detected_problems=[],
                        summary="整剧核查因服务重启超过最大续跑次数，请核对服务状态后按需重提",
                        before_season_status=None,
                        after_season_status=None,
                        local_episode_count=None,
                        total_episodes=None,
                        missing_episodes=[],
                        duplicate_episodes=[],
                        finished_at=now_iso,
                    )
                    issue.status = "failed"
                    issue.resolution_code = "EXECUTION_ERROR"
                    issue.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                    issue.finished_at = now_utc
                    issue.updated_at = now_utc
                    issue.worker_lease_owner = None
                    issue.worker_lease_until = None
                    active_job.status = "failed"
                    active_job.last_error = "MAX_ATTEMPTS_EXCEEDED"
                    active_job.finished_at = now_utc
                else:
                    if active_job is None:
                        active_job = ExternalIssueJob(
                            id=new_issue_job_id(),
                            issue_id=issue.id,
                            job_type="initial_inspect",
                            status="queued",
                            trigger_reason="startup_resume",
                            created_at=now_utc,
                            updated_at=now_utc,
                        )
                        db.add(active_job)
                        await db.flush()
                    else:
                        active_job.status = "queued"
                        active_job.lease_owner = None
                        active_job.lease_until = None
                        active_job.updated_at = now_utc
                    issue.status = "queued"
                    issue.worker_lease_owner = None
                    issue.worker_lease_until = None
                    issue.updated_at = now_utc
                    to_schedule.append((issue.id, active_job.id))
            elif issue.status == "pending_internal" and active_job is not None:
                active_job.status = "queued"
                active_job.lease_owner = None
                active_job.lease_until = None
                active_job.updated_at = now_utc
                to_schedule.append((issue.id, active_job.id))
        await db.commit()
    return to_schedule


async def resolve_linked_external_issues(
    db: AsyncSession,
    *,
    season_paths: Iterable[str] = (),
    show_paths: Iterable[str] = (),
    summary_note: str = "已在 MediaFlow 内部工作台完成处理",
    rejected: bool = False,
    issue_id: str | None = None,
    handled_problems: Iterable[str] | None = None,
    expected_version: int | None = None,
) -> int:
    """当 MediaFlow 内部完成副本清理、迁特别季、花絮归位、清冗余/空壳、目录组合并或人工确认后：
    - 传统单季工单 (requested_scope='legacy') 保持原精准联动结案；
    - 整剧工单 (requested_scope='show_tree') 绝不因单季或局部动作直接结案，而是登记复验任务在后台重读复算（§9.2）；
    - 按 issue_id 显式内部登记结论时同时支持 legacy 与 show_tree，附带乐观版本检查与未确认写动作保护。
    """
    try:
        norm_seasons = {normalize_dir_path(p) for p in season_paths if p and str(p).strip()}
        norm_shows = {normalize_dir_path(p) for p in show_paths if p and str(p).strip()}
        norm_seasons.discard("")
        norm_shows.discard("")
        if not issue_id and not norm_seasons and not norm_shows:
            return 0

        now_utc = datetime.now(timezone.utc)
        now_iso = _fmt_utc(now_utc)
        resolved_ids: list[str] = []
        reverify_jobs_to_run: list[tuple[str, str]] = []

        if issue_id:
            issue = await db.get(ExternalDirectoryIssue, issue_id)
            if issue is None or issue.status != "pending_internal":
                return 0
            if expected_version is not None and int(issue.state_version or 1) != int(expected_version):
                return 0

            problems = _json_or(issue.detected_problems_json, [])
            res_code = "REJECTED_INTERNAL" if rejected else "INTERNAL_HANDLED"
            if issue.requested_scope == "show_tree":
                if not rejected:
                    unverified = (await db.scalars(
                        select(ExternalIssueAction).where(
                            ExternalIssueAction.issue_id == issue.id,
                            ExternalIssueAction.status.in_(("dispatching", "pending_verify", "uncertain")),
                        )
                    )).all()
                    if unverified:
                        raise ValueError("存在尚未确认实盘状态的自动写动作，请先执行「重新核查」再结案")

                findings_rows = list((await db.scalars(
                    select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == issue.id)
                )).all())
                verified_cnt = sum(1 for f in findings_rows if f.finding_status == "verified_resolved")
                waived_cnt = 0
                if not rejected:
                    for f in findings_rows:
                        if f.finding_status in OPEN_FINDING_STATUSES:
                            f.finding_status = "waived_no_action"
                            f.waive_reason = scrub_sensitive_text(summary_note)
                            f.updated_at = now_utc
                            waived_cnt += 1
                basis_note = ""
                if not rejected and (verified_cnt or waived_cnt):
                    basis_note = f"（实盘复验通过 {verified_cnt} 项，人工核实确认 {waived_cnt} 项）"
                res_obj = IssueResultOut(
                    resolution_code=res_code,  # type: ignore[arg-type]
                    detected_problems=problems if isinstance(problems, list) else [],
                    summary=scrub_sensitive_text(summary_note) + basis_note,
                    before_season_status=None,
                    after_season_status=None,
                    local_episode_count=None,
                    total_episodes=None,
                    missing_episodes=[],
                    duplicate_episodes=[],
                    finished_at=now_iso,
                )
            else:
                rec = None
                if issue.storage_zone == "source_root" and issue.season_path:
                    rec = await _find_latest_season_record_by_path(db, season_path=issue.season_path)
                miss_eps = _json_or(rec.missing_episodes_json, []) if rec else []
                dup_eps = _json_or(rec.duplicate_episodes_json, []) if rec else []
                res_obj = IssueResultOut(
                    resolution_code=res_code,  # type: ignore[arg-type]
                    detected_problems=problems if isinstance(problems, list) else [],
                    summary=scrub_sensitive_text(summary_note),
                    before_season_status=issue.before_season_status,
                    after_season_status=rec.status if rec is not None else ("rejected" if rejected else "handled"),
                    local_episode_count=rec.local_episode_count if rec is not None else None,
                    total_episodes=rec.total_episodes if rec is not None else None,
                    missing_episodes=miss_eps if isinstance(miss_eps, list) else [],
                    duplicate_episodes=dup_eps if isinstance(dup_eps, list) else [],
                    finished_at=now_iso,
                )

            upd_conds = [
                ExternalDirectoryIssue.id == issue.id,
                ExternalDirectoryIssue.status == "pending_internal",
            ]
            if expected_version is not None:
                upd_conds.append(ExternalDirectoryIssue.state_version == int(expected_version))
            changed = await db.execute(
                update(ExternalDirectoryIssue)
                .where(*upd_conds)
                .values(
                    status="rejected" if rejected else "resolved",
                    resolution_code=res_code,
                    result_json=json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False),
                    finished_at=now_utc,
                    updated_at=now_utc,
                    state_version=int(issue.state_version or 1) + 1,
                )
            )
            if changed.rowcount:
                resolved_ids.append(issue.id)
        else:
            # 1) 传统单季工单精准联动（严格排除 show_tree！）
            conds = []
            if norm_seasons:
                conds.append(ExternalDirectoryIssue.season_path.in_(list(norm_seasons)))
            if norm_shows:
                conds.append(ExternalDirectoryIssue.show_path.in_(list(norm_shows)))
                conds.append(ExternalDirectoryIssue.season_path.in_(list(norm_shows)))

            legacy_stmt = select(ExternalDirectoryIssue).where(
                ExternalDirectoryIssue.status == "pending_internal",
                ExternalDirectoryIssue.storage_zone == "source_root",
                ExternalDirectoryIssue.requested_scope == "legacy",
                or_(*conds),
            )
            pending_legacy = list((await db.scalars(legacy_stmt)).all())
            for issue in pending_legacy:
                problems = _json_or(issue.detected_problems_json, [])
                if handled_problems is not None and (not problems or not set(problems) <= set(handled_problems)):
                    continue
                rec = None
                if issue.season_path:
                    rec = await _find_latest_season_record_by_path(db, season_path=issue.season_path)
                miss_eps = _json_or(rec.missing_episodes_json, []) if rec else []
                dup_eps = _json_or(rec.duplicate_episodes_json, []) if rec else []
                res_code = "REJECTED_INTERNAL" if rejected else "INTERNAL_HANDLED"
                res_obj = IssueResultOut(
                    resolution_code=res_code,  # type: ignore[arg-type]
                    detected_problems=problems if isinstance(problems, list) else [],
                    summary=scrub_sensitive_text(summary_note),
                    before_season_status=issue.before_season_status,
                    after_season_status=rec.status if rec is not None else ("rejected" if rejected else "handled"),
                    local_episode_count=rec.local_episode_count if rec is not None else None,
                    total_episodes=rec.total_episodes if rec is not None else None,
                    missing_episodes=miss_eps if isinstance(miss_eps, list) else [],
                    duplicate_episodes=dup_eps if isinstance(dup_eps, list) else [],
                    finished_at=now_iso,
                )
                changed = await db.execute(
                    update(ExternalDirectoryIssue)
                    .where(ExternalDirectoryIssue.id == issue.id, ExternalDirectoryIssue.status == "pending_internal")
                    .values(
                        status="rejected" if rejected else "resolved",
                        resolution_code=res_code,
                        result_json=json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False),
                        finished_at=now_utc,
                        updated_at=now_utc,
                        state_version=int(issue.state_version or 1) + 1,
                    )
                )
                if changed.rowcount:
                    resolved_ids.append(issue.id)

            # 2) 整剧工单（仅匹配同存储域 source_root 的待处理整剧单）：登记复验事件，绝不直接结案（§9.2 / T21）
            st_stmt = select(ExternalDirectoryIssue).where(
                ExternalDirectoryIssue.status == "pending_internal",
                ExternalDirectoryIssue.storage_zone == "source_root",
                ExternalDirectoryIssue.requested_scope == "show_tree",
            )
            pending_show_trees = list((await db.scalars(st_stmt)).all())
            affected_all = sorted(norm_seasons | norm_shows)
            handled_set = set(handled_problems) if handled_problems is not None else None
            for st_issue in pending_show_trees:
                st_root = normalize_dir_path(st_issue.requested_show_path or st_issue.show_path)
                if not st_root:
                    continue
                matched_paths = [
                    p for p in affected_all
                    if p == st_root or p.startswith(st_root + "/")
                ]
                if not matched_paths:
                    continue
                # 仅将命中本轮受影响路径与问题码的明细置为 pending_reverify，绝不关闭其他季明细
                st_findings = list((await db.scalars(
                    select(ExternalIssueFinding).where(
                        ExternalIssueFinding.issue_id == st_issue.id,
                        ExternalIssueFinding.finding_status.in_(list(OPEN_FINDING_STATUSES)),
                    )
                )).all())
                for fnd in st_findings:
                    f_target = normalize_dir_path(fnd.target_path)
                    path_hit = any(
                        f_target == mp or f_target.startswith(mp + "/") or mp.startswith(f_target + "/")
                        for mp in matched_paths
                    )
                    prob_hit = handled_set is None or fnd.problem_code in handled_set
                    if path_hit and prob_hit:
                        fnd.finding_status = "pending_reverify"
                        fnd.updated_at = now_utc

                reverify_job = ExternalIssueJob(
                    id=new_issue_job_id(),
                    issue_id=st_issue.id,
                    job_type="reverify",
                    status="queued",
                    trigger_reason=scrub_sensitive_text(summary_note)[:200],
                    affected_paths_json=json.dumps(matched_paths, ensure_ascii=False),
                    created_at=now_utc,
                    updated_at=now_utc,
                )
                db.add(reverify_job)
                await db.flush()
                reverify_jobs_to_run.append((st_issue.id, reverify_job.id))

        await db.commit()
        for iid in resolved_ids:
            callback = asyncio.create_task(_maybe_fire_issue_webhook(iid))
            _BATCH_RUNNERS.add(callback)
            callback.add_done_callback(_BATCH_RUNNERS.discard)
        for st_iid, jid in reverify_jobs_to_run:
            runner = _start_issue(st_iid, job_id=jid, read_only_recheck=True)
            _BATCH_RUNNERS.add(runner)
            runner.add_done_callback(_BATCH_RUNNERS.discard)
        return len(resolved_ids)
    except Exception as exc:
        await db.rollback()
        if issue_id:
            raise
        log.warning("联动更新外部工单终态时发生非阻塞异常: %s", type(exc).__name__)
        return 0
