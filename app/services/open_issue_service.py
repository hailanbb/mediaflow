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
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import posixpath
import re
from typing import Any

from sqlalchemy import func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.moviepilot import MoviePilotClient
from app.clients.tmdb import TMDBClient
from app.config import get_settings
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.episode_parser import is_video_file, parse_episode
from app.core.inspector import diagnose_season, run_inspection
from app.core.open_api_auth import (
    OpenApiError,
    OpenApiKeyPrincipal,
    get_Key_by_id,
    scrub_sensitive_text,
)
from app.database import async_session
from app.models.directory_group import DirectoryGroup
from app.models.external_issue import ExternalDirectoryIssue, new_issue_id
from app.models.season import SeasonRecord
from app.models.task import Task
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
    if not val or "\x00" in val or not val.startswith("/"):
        raise OpenApiError(403, "PATH_OUT_OF_SANDBOX", "目录路径必须是以 '/' 开头的受管绝对路径")
    segments = [seg for seg in re.split(r"[\\/]+", val) if seg]
    if any(seg in (".", "..") for seg in segments):
        raise OpenApiError(403, "PATH_OUT_OF_SANDBOX", "目录路径禁止包含 '..' 或 '.' 穿越片段")

    norm = normalize_dir_path(val)
    settings = get_settings()
    src_root = normalize_dir_path(settings.source_root)
    arc_root = normalize_dir_path(settings.archive_root)

    if src_root and src_root != "/" and norm.startswith(src_root + "/"):
        return norm, "source_root"
    if arc_root and arc_root != "/" and norm.startswith(arc_root + "/"):
        return norm, "archive_root"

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
    rows = list((await db.scalars(stmt)).all())
    if not rows:
        return None
    for r in rows:
        if r.status not in ("source_absent", "cleaned_redundant", "archived"):
            return r
    return rows[0]


async def _resolve_target_from_input(
    db: AsyncSession,
    target: IssueTargetInput,
) -> tuple[str, str, str, int | None, int | None]:
    """解析并校验自然键，返回 (storage_zone, show_path, season_path, tmdb_id, season_number)。"""
    raw_season = (target.season_path or "").strip()
    raw_show = (target.show_path or "").strip()

    if raw_season:
        norm_season, zone = validate_and_classify_sandbox_path(raw_season)
        if raw_show:
            norm_show, show_zone = validate_and_classify_sandbox_path(raw_show)
            if show_zone != zone or not (norm_season == norm_show or norm_season.startswith(norm_show + "/")):
                raise OpenApiError(400, "INVALID_ARGUMENT", "season_path 必须位于 show_path 同一存储域及目录层级下")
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

        return zone, norm_show, norm_season, tid, sn

    if raw_show:
        norm_show, zone = validate_and_classify_sandbox_path(raw_show)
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
        return zone, norm_show, norm_season, tid, sn

    # 仅提供 tmdb_id (+ 可选 season_number) 的自然键反查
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
        raise OpenApiError(
            404,
            "TARGET_NOT_FOUND",
            f"未在已建档记录中找到 TMDB ID={target.tmdb_id} 的目录，请在 target 中直接提供 season_path",
        )
    active_rows = [r for r in all_rows if r.status not in ("source_absent", "cleaned_redundant", "archived")]
    pool = active_rows or all_rows

    if target.season_number is not None:
        by_path: dict[str, SeasonRecord] = {}
        for r in pool:
            np = normalize_dir_path(r.season_path)
            if np and np not in by_path:
                by_path[np] = r
        if len(by_path) > 1:
            raise OpenApiError(
                409,
                "TARGET_AMBIGUOUS",
                f"TMDB ID={target.tmdb_id} S{target.season_number:02d} 命中 {len(by_path)} 个不同目录，请补充精确 season_path",
            )
        chosen = next(iter(by_path.values()))
        norm_season, zone = validate_and_classify_sandbox_path(chosen.season_path)
        norm_show = normalize_dir_path(chosen.show_path) or norm_season
        return zone, norm_show, norm_season, target.tmdb_id, chosen.season_number

    by_show: dict[str, SeasonRecord] = {}
    for r in pool:
        ns = normalize_dir_path(r.show_path)
        if ns and ns not in by_show:
            by_show[ns] = r
    if len(by_show) > 1:
        raise OpenApiError(
            409,
            "TARGET_AMBIGUOUS",
            f"TMDB ID={target.tmdb_id} 命中 {len(by_show)} 个不同剧集根目录，请补充精确 season_path 或 show_path",
        )
    chosen = next(iter(by_show.values()))
    norm_show, zone = validate_and_classify_sandbox_path(chosen.show_path)
    distinct_sp = {normalize_dir_path(r.season_path): r for r in pool if normalize_dir_path(r.show_path) == norm_show}
    if len(distinct_sp) == 1:
        only_r = next(iter(distinct_sp.values()))
        return zone, norm_show, normalize_dir_path(only_r.season_path), target.tmdb_id, only_r.season_number
    return zone, norm_show, "", target.tmdb_id, None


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
    if isinstance(exc, FileNotFoundError):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("not_found", "not found", "不存在", "no such file", "404"))


async def _maybe_fire_issue_webhook(issue_id: str) -> None:
    """当工单到达终态且 API Key 配置了静态 webhook_url 时，异步推送一次标准 data-meta 结果通知。"""
    async with async_session() as db:
        row = await db.get(ExternalDirectoryIssue, issue_id)
        if not row or row.status not in TERMINAL_ISSUE_STATUSES or not row.notify_webhook:
            return
        pinned_wh_url = str(getattr(row, "webhook_target_url", "") or "").strip() or None
        principal = get_Key_by_id(row.api_key_id, check_expiry=True)
        if principal is None or not principal.webhook_url:
            row.webhook_status = "not_configured"
            await db.commit()
            return
        out = serialize_external_issue(row)
        key_id = row.api_key_id

    payload = {
        "data": out.model_dump(mode="json"),
        "meta": build_open_meta().model_dump(mode="json", exclude_none=True),
    }
    wh_status = await deliver_static_webhook(
        key_id,
        "issue.terminal",
        payload,
        expected_webhook_url=pinned_wh_url,
    )
    async with async_session() as db_w:
        row_w = await db_w.get(ExternalDirectoryIssue, issue_id)
        if row_w:
            row_w.webhook_status = wh_status
            await db_w.commit()


async def _process_single_issue(issue_id: str) -> None:
    """后台处理单个黑盒异常工单（严格遵循“短事务读 -> 无锁远程 I/O -> 短事务落盘”三段式）。"""
    try:
        # ── 阶段 1：短事务接单并读取快照 ───────────────────────
        async with async_session() as db_r:
            issue = await db_r.get(ExternalDirectoryIssue, issue_id)
            if not issue or issue.status in TERMINAL_ISSUE_STATUSES:
                return
            storage_zone = issue.storage_zone
            show_path = issue.show_path
            season_path = issue.season_path
            check_path = season_path or show_path
            season_num = issue.season_number if issue.season_number is not None else 1
            tmdb_id = issue.tmdb_id
            try:
                symptom = json.loads(issue.symptom_json or "{}")
            except Exception:
                symptom = {}

            existing_rec = await _find_latest_season_record_by_path(
                db_r,
                season_path=season_path,
                show_path=show_path if not season_path else "",
                season_number=issue.season_number,
            )
            before_status = existing_rec.status if existing_rec else None
            existing_total = existing_rec.total_episodes if existing_rec else None
            existing_finished = bool(existing_rec.season_finished) if existing_rec else True
            existing_task_id = existing_rec.task_id if existing_rec else ""

            has_multi_dir_conflict = False
            if tmdb_id:
                pending_grp = await db_r.scalar(
                    select(DirectoryGroup).where(
                        DirectoryGroup.tmdb_id == str(tmdb_id),
                        DirectoryGroup.status == "pending_confirm",
                    )
                )
                has_multi_dir_conflict = pending_grp is not None

            issue.status = "processing"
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
                files = await cd2.list_files(check_path, force_refresh=True)
            except Exception as list_exc:
                if _is_not_found_error(list_exc):
                    not_found = True
                else:
                    raise

            if not not_found and storage_zone == "source_root" and season_path:
                # 尝试调用主初检引擎获取完整跨源诊断（若仅 mock 了子目录则平滑回退到直接文件分析）
                try:
                    async with async_session() as db_probe:
                        insp_res = await run_inspection(
                            task_id=existing_task_id or "open_api_probe",
                            source_path=show_path,
                            cd2_client=cd2,
                            mp_client=mp,
                            tmdb_client=tmdb,
                            archive_root=settings.archive_root,
                            global_source_root=settings.source_root,
                            only_season_path=season_path if season_path != show_path else None,
                            db=db_probe,
                            persist_metadata=False,
                        )
                    diag_from_engine = next(
                        (s for s in insp_res.seasons if normalize_dir_path(s.season_path) == season_path),
                        insp_res.seasons[0] if len(insp_res.seasons) == 1 else None,
                    )
                except Exception as insp_exc:
                    log.debug("单季完整引擎探测降级至直接文件核验 [%s]: %s", check_path, insp_exc)

            if not not_found:
                file_entries = [f for f in files if isinstance(f, dict) and not f.get("isDirectory")]
                video_entries = [f for f in file_entries if is_video_file(str(f.get("name") or ""))]
                has_nfo = any(str(f.get("name") or "").lower().endswith(".nfo") for f in file_entries)
                has_zero_byte = any(int(f.get("size") or 0) <= 0 for f in video_entries)

                parsed_eps = [
                    parse_episode(str(f.get("name") or ""), str(f.get("path") or ""), int(f.get("size") or 0))
                    for f in video_entries
                ]
                has_unnormalized_extras = any(ep.is_extra or ep.is_special for ep in parsed_eps) if season_num > 0 else False
                regular_eps_flat: list[int] = []
                for ep in parsed_eps:
                    if season_num > 0 and (ep.is_extra or ep.is_special):
                        continue
                    if ep.season_number not in (None, season_num):
                        continue
                    regular_eps_flat.extend(ep.episode_numbers)

                ep_counts = Counter(regular_eps_flat)
                file_recognized = sorted(set(regular_eps_flat))
                file_duplicates = sorted(n for n, c in ep_counts.items() if c > 1)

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
                    eff_tid = int(diag_from_engine.tmdb_id) if (diag_from_engine.tmdb_id and str(diag_from_engine.tmdb_id).isdigit()) else tmdb_id
                else:
                    eff_total = existing_total
                    eff_local_cnt = len(video_entries)
                    eff_recognized = file_recognized
                    eff_duplicates = file_duplicates
                    eff_finished = existing_finished
                    eff_missing = (
                        sorted(set(range(1, eff_total + 1)) - set(eff_recognized))
                        if eff_total and eff_total > 0
                        else []
                    )
                    if eff_local_cnt == 0:
                        eff_status = "unknown"
                        eff_detail = "目录内未检测到有效正片视频文件"
                    else:
                        eff_status, eff_detail = diagnose_season(
                            recognized=eff_recognized,
                            total_episodes=eff_total if eff_total else len(eff_recognized),
                            season_finished=eff_finished,
                            has_duplicates=bool(eff_duplicates),
                            duplicate_episodes=eff_duplicates,
                            allow_bonus_specials=False,
                        )
                        if eff_total is None and storage_zone == "source_root":
                            eff_status = "unknown"
                            eff_detail = "缺少已核实的官方总集数，待内部复核确认"
                    eff_evidence = {}
                    eff_conflict = {}
                    eff_mapping = {}
                    eff_arc_target = None
                    eff_tid = tmdb_id

                # 归纳内部细分问题码（严禁触发任何物理删除/移动）
                problems: list[str] = []
                if has_zero_byte:
                    problems.append("zero_byte_corrupted_video")
                if has_multi_dir_conflict and storage_zone == "source_root":
                    problems.append("multi_directory_conflict")
                if eff_duplicates or eff_status == "review_needed":
                    problems.append("duplicate_episode_versions")
                if eff_total and eff_recognized and max(eff_recognized) > eff_total:
                    problems.append("tail_special_overflow")
                if has_unnormalized_extras:
                    problems.append("unnormalized_extras")
                if eff_local_cnt == 0:
                    problems.append("empty_shell_directory")
                if storage_zone == "source_root":
                    if eff_status in ("already_archived", "archive_check"):
                        problems.append("redundant_source_covered_by_archive")
                    if eff_status in ("identity_review",) or eff_conflict.get("blocking"):
                        problems.append("identity_or_season_mismatch")
                    if eff_status in ("period_review", "unknown") and "empty_shell_directory" not in problems:
                        problems.append("total_or_broadcast_dispute")
                    if eff_missing or eff_status in ("download_needed", "period_missing"):
                        problems.append("missing_aired_episodes")
                else:
                    # archive_root 成品库：缺集同样视为需内部管理员核处项
                    if eff_missing:
                        problems.append("missing_aired_episodes")

                # 无任何物理/集数/归属冲突时，检查是否需要自动补刮削 .nfo
                symptom_cat = str(symptom.get("category") or "unknown")
                if not problems and (not has_nfo or symptom_cat == "missing_metadata") and not has_nfo:
                    if mp is not None:
                        scrape_res = await mp.scrape_media_path(check_path)
                        if isinstance(scrape_res, dict) and scrape_res.get("success") is not False:
                            auto_scraped = True
                            problems.append("missing_scrape_metadata")
                        else:
                            problems.append("missing_scrape_metadata")
                    else:
                        problems.append("missing_scrape_metadata")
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
            if not issue_w:
                return

            if not_found:
                res_obj = IssueResultOut(
                    resolution_code="INVALID_TARGET",
                    detected_problems=["directory_not_found"],
                    summary=f"目标目录在网盘中不存在：{check_path}",
                    before_season_status=before_status,
                    after_season_status=before_status,
                    finished_at=now_iso,
                )
                issue_w.status = "rejected"
                issue_w.resolution_code = "INVALID_TARGET"
                issue_w.detected_problems_json = json.dumps(["directory_not_found"])
                issue_w.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_w.finished_at = now_utc
                await db_w.commit()
            else:
                updated_task_id = ""
                if storage_zone == "source_root" and season_path:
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
                        summary="实盘视频校验正常，已自动调用 MoviePilot 完成缺失刮削元数据补齐",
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
                        else "经实盘文件与元数据核验，当前目录视频齐全且无重复或冲突异常"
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
                await db_w.commit()

        await _maybe_fire_issue_webhook(issue_id)
    except Exception as exc:
        log.exception("黑盒异常工单处理失败 [%s]: %s", issue_id, exc)
        now_utc = datetime.now(timezone.utc)
        err_msg = scrub_sensitive_text(str(exc))
        async with async_session() as db_err:
            issue_e = await db_err.get(ExternalDirectoryIssue, issue_id)
            if issue_e and issue_e.status not in TERMINAL_ISSUE_STATUSES:
                res_obj = IssueResultOut(
                    resolution_code="EXECUTION_ERROR",
                    detected_problems=[],
                    summary=f"工单处理期间发生上游或运行异常：{err_msg[:240]}",
                    before_season_status=issue_e.before_season_status,
                    finished_at=_fmt_utc(now_utc),
                )
                issue_e.status = "failed"
                issue_e.resolution_code = "EXECUTION_ERROR"
                issue_e.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
                issue_e.finished_at = now_utc
                await db_err.commit()
        await _maybe_fire_issue_webhook(issue_id)
    finally:
        _ISSUE_BG_TASKS.pop(issue_id, None)


def _compute_issue_request_hash(req: IssueCreateRequest) -> str:
    canonical = {
        "external_issue_id": req.external_issue_id or "",
        "target": req.target.model_dump(mode="json"),
        "symptom": req.symptom.model_dump(mode="json"),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _register_or_dedup_issue(
    db: AsyncSession,
    req: IssueCreateRequest,
    principal: OpenApiKeyPrincipal,
    *,
    idempotency_key: str | None = None,
) -> tuple[ExternalDirectoryIssue, bool, bool]:
    """登记单条工单或命中 24h 幂等 / 同路径未结案活跃工单归并。返回 (row, is_new, deduplicated)。"""
    idem = (idempotency_key or "").strip() or None
    req_hash = _compute_issue_request_hash(req)

    if idem:
        existing_idem = await db.scalar(
            select(ExternalDirectoryIssue).where(ExternalDirectoryIssue.idempotency_key == idem)
        )
        if existing_idem is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            created = existing_idem.created_at
            if created and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created and created >= cutoff:
                if existing_idem.request_hash != req_hash:
                    raise OpenApiError(409, "IDEMPOTENCY_CONFLICT", "同一 Idempotency-Key 传入的工单目标或现象参数不一致")
                return existing_idem, False, True
            existing_idem.idempotency_key = None
            await db.flush()

    zone, norm_show, norm_season, tid, sn = await _resolve_target_from_input(db, req.target)

    # 同路径未结案活跃工单自动归并（防外部定时巡检重复刷屏）
    active_stmt = select(ExternalDirectoryIssue).where(
        ExternalDirectoryIssue.storage_zone == zone,
        ExternalDirectoryIssue.season_path == norm_season,
        ExternalDirectoryIssue.show_path == norm_show,
        ExternalDirectoryIssue.status.in_(list(ACTIVE_ISSUE_STATUSES)),
    ).order_by(ExternalDirectoryIssue.created_at.desc())
    existing_active = await db.scalar(active_stmt)
    if existing_active is not None:
        return existing_active, False, True

    has_wh = bool(principal.webhook_url and req.notify_webhook)
    row = ExternalDirectoryIssue(
        id=new_issue_id(),
        external_issue_id=(req.external_issue_id or "").strip() or None,
        idempotency_key=idem,
        request_hash=req_hash,
        api_key_id=principal.key_id,
        storage_zone=zone,
        show_path=norm_show,
        season_path=norm_season,
        tmdb_id=tid,
        season_number=sn,
        symptom_json=json.dumps(req.symptom.model_dump(mode="json"), ensure_ascii=False),
        status="queued",
        notify_webhook=req.notify_webhook,
        webhook_status="pending" if has_wh else "not_configured",
        webhook_target_url=principal.webhook_url or "",
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row, True, False


async def create_external_issue(
    req: IssueCreateRequest,
    principal: OpenApiKeyPrincipal,
    *,
    idempotency_key: str | None = None,
) -> tuple[int, IssueRecordOut, dict[str, str]]:
    """提交单个异常工单：短等内终态结案返 200，转后台或 pending_internal 返 202 + Location。"""
    async with async_session() as db:
        row, is_new, deduplicated = await _register_or_dedup_issue(
            db, req, principal, idempotency_key=idempotency_key
        )
        issue_id = row.id

    bg_task = _ISSUE_BG_TASKS.get(issue_id)
    if is_new or (bg_task is None and row.status == "queued"):
        bg_task = asyncio.create_task(_process_single_issue(issue_id))
        _ISSUE_BG_TASKS[issue_id] = bg_task

    if req.wait_seconds > 0 and bg_task is not None and not bg_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(bg_task), timeout=float(req.wait_seconds))
        except asyncio.TimeoutError:
            pass

    async with async_session() as db_after:
        fresh = await db_after.get(ExternalDirectoryIssue, issue_id)
        out = serialize_external_issue(fresh or row, deduplicated=deduplicated)

    if out.is_terminal:
        return 200, out, {}
    return 202, out, {"Location": f"/api/open/v1/issues/{out.issue_id}"}


async def create_external_issues_batch(
    req: IssueBatchCreateRequest,
    principal: OpenApiKeyPrincipal,
    *,
    idempotency_key: str | None = None,
) -> IssueBatchAcceptedOut:
    """批量提交异常工单（单批上限 20 条，固定返回 202 Accepted，后台按顺序串行消费防锁库）。"""
    created_ids: list[str] = []
    out_items: list[IssueRecordOut] = []
    accepted_cnt = 0
    dedup_cnt = 0

    base_idem = (idempotency_key or "").strip()
    async with async_session() as db:
        for idx, item_req in enumerate(req.items):
            sub_idem = f"{base_idem}#{idx}" if base_idem else None
            row, is_new, deduplicated = await _register_or_dedup_issue(
                db, item_req, principal, idempotency_key=sub_idem
            )
            if deduplicated:
                dedup_cnt += 1
            else:
                accepted_cnt += 1
            if is_new:
                created_ids.append(row.id)
            out_items.append(serialize_external_issue(row, deduplicated=deduplicated))

    if created_ids:
        async def _run_serial_batch(ids: list[str]) -> None:
            for iid in ids:
                t = asyncio.create_task(_process_single_issue(iid))
                _ISSUE_BG_TASKS[iid] = t
                try:
                    await t
                except Exception:
                    pass

        asyncio.create_task(_run_serial_batch(created_ids))

    return IssueBatchAcceptedOut(
        accepted_count=accepted_cnt,
        deduplicated_count=dedup_cnt,
        items=out_items,
    )


async def get_external_issue(db: AsyncSession, issue_id: str) -> IssueRecordOut:
    row = await db.get(ExternalDirectoryIssue, issue_id)
    if not row:
        raise OpenApiError(404, "TARGET_NOT_FOUND", f"异常工单 ({issue_id}) 不存在")
    return serialize_external_issue(row)


async def list_external_issues(
    db: AsyncSession,
    *,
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
    if status:
        filters.append(ExternalDirectoryIssue.status == status.strip())
    if is_terminal is True:
        filters.append(ExternalDirectoryIssue.status.in_(list(TERMINAL_ISSUE_STATUSES)))
    elif is_terminal is False:
        filters.append(ExternalDirectoryIssue.status.in_(list(ACTIVE_ISSUE_STATUSES)))
    if external_issue_id:
        filters.append(ExternalDirectoryIssue.external_issue_id == external_issue_id.strip())
    if tmdb_id is not None:
        filters.append(ExternalDirectoryIssue.tmdb_id == tmdb_id)
    if season_path:
        norm_sp = normalize_dir_path(season_path)
        filters.append(
            or_(
                ExternalDirectoryIssue.season_path == norm_sp,
                ExternalDirectoryIssue.show_path == norm_sp,
            )
        )
    if updated_after is not None:
        filters.append(ExternalDirectoryIssue.updated_at >= updated_after)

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
        .offset((page - 1) * page_size)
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

async def resolve_linked_external_issues(
    db: AsyncSession,
    *,
    season_paths: Iterable[str] = (),
    show_paths: Iterable[str] = (),
    summary_note: str = "已在 MediaFlow 内部工作台完成处理",
    rejected: bool = False,
) -> int:
    """当 MediaFlow 内部完成副本清理、迁特别季、花絮归位、清冗余/空壳、目录组合并或人工确认后，
    自动将关联的 pending_internal 外部工单推进至终态 resolved / rejected 并异步触发终态 Webhook。
    """
    try:
        norm_seasons = {normalize_dir_path(p) for p in season_paths if p and str(p).strip()}
        norm_shows = {normalize_dir_path(p) for p in show_paths if p and str(p).strip()}
        norm_seasons.discard("")
        norm_shows.discard("")
        if not norm_seasons and not norm_shows:
            return 0

        conds = []
        if norm_seasons:
            conds.append(ExternalDirectoryIssue.season_path.in_(list(norm_seasons)))
        if norm_shows:
            conds.append(ExternalDirectoryIssue.show_path.in_(list(norm_shows)))
            conds.append(ExternalDirectoryIssue.season_path.in_(list(norm_shows)))

        stmt = select(ExternalDirectoryIssue).where(
            ExternalDirectoryIssue.status == "pending_internal",
            or_(*conds),
        )
        pending_issues = list((await db.scalars(stmt)).all())
        if not pending_issues:
            return 0

        now_utc = datetime.now(timezone.utc)
        now_iso = _fmt_utc(now_utc)
        resolved_ids: list[str] = []

        for issue in pending_issues:
            rec = await _find_latest_season_record_by_path(
                db,
                season_path=issue.season_path,
                show_path=issue.show_path if not issue.season_path else "",
                season_number=issue.season_number,
            )
            try:
                problems = json.loads(issue.detected_problems_json or "[]")
            except Exception:
                problems = []

            rec_eps: list[int] = []
            miss_eps: list[int] = []
            dup_eps: list[int] = []
            if rec is not None:
                try:
                    rec_eps = json.loads(rec.recognized_episodes_json or "[]")
                except Exception:
                    rec_eps = []
                try:
                    miss_eps = json.loads(rec.missing_episodes_json or "[]")
                except Exception:
                    miss_eps = []
                try:
                    dup_eps = json.loads(rec.duplicate_episodes_json or "[]")
                except Exception:
                    dup_eps = []

            res_code = "REJECTED_INTERNAL" if rejected else "INTERNAL_HANDLED"
            res_obj = IssueResultOut(
                resolution_code=res_code,  # type: ignore[arg-type]
                detected_problems=problems if isinstance(problems, list) else [],
                summary=summary_note,
                before_season_status=issue.before_season_status,
                after_season_status=rec.status if rec is not None else ("rejected" if rejected else "handled"),
                local_episode_count=rec.local_episode_count if rec is not None else len(rec_eps),
                total_episodes=rec.total_episodes if rec is not None else None,
                missing_episodes=miss_eps if isinstance(miss_eps, list) else [],
                duplicate_episodes=dup_eps if isinstance(dup_eps, list) else [],
                finished_at=now_iso,
            )
            issue.status = "rejected" if rejected else "resolved"
            issue.resolution_code = res_code
            issue.result_json = json.dumps(res_obj.model_dump(mode="json"), ensure_ascii=False)
            issue.finished_at = now_utc
            resolved_ids.append(issue.id)

        await db.commit()
        for iid in resolved_ids:
            asyncio.create_task(_maybe_fire_issue_webhook(iid))
        return len(resolved_ids)
    except Exception as exc:
        log.warning("联动更新外部工单终态时发生非阻塞异常: %s", exc)
        return 0
