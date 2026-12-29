"""任务服务 — 编排初检任务的生命周期。

职责：
- 创建/查询/删除任务
- 驱动初检引擎（支持全量扫描与按失败目录范围局部重试）
- 按已核实目录范围安全更新 SeasonRecord，保护读取失败或未扫描范围的历史记录
- 更新任务状态、核实完整性摘要和汇总统计
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.directory_governance import normalize_dir_path
from app.core.inspector import InspectionResult, SeasonDiagnosis, run_inspection
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import (
    build_identity_key,
    refresh_task_summary,
    supersede_changed_identity_records,
)

TASK_PROGRESS: dict[str, dict] = {}
TASK_EVENTS: dict[str, asyncio.Event] = {}
TASK_CANCELLED: set[str] = set()
TASK_STOP_EVENTS: dict[str, asyncio.Event] = {}
TASK_RUNNING_WORKERS: dict[str, asyncio.Task] = {}


def _is_path_under(path: str | None, prefix: str | None) -> bool:
    np = normalize_dir_path(path or "")
    pf = normalize_dir_path(prefix or "")
    if not np or not pf:
        return False
    return np == pf or np.startswith(pf + "/")


def get_task_control_event(task_id: str) -> asyncio.Event:
    if task_id not in TASK_EVENTS:
        evt = asyncio.Event()
        evt.set()
        TASK_EVENTS[task_id] = evt
    return TASK_EVENTS[task_id]


async def pause_task(task_id: str) -> bool:
    evt = get_task_control_event(task_id)
    evt.clear()
    if task_id in TASK_PROGRESS:
        TASK_PROGRESS[task_id]["status"] = "paused"
        TASK_PROGRESS[task_id]["message"] = "初检任务已暂停，点击继续恢复..."
    return True


async def resume_task(task_id: str) -> bool:
    evt = get_task_control_event(task_id)
    evt.set()
    if task_id in TASK_PROGRESS:
        TASK_PROGRESS[task_id]["status"] = "running"
        TASK_PROGRESS[task_id]["message"] = "初检任务已恢复，正在并行加速分析..."
    return True


async def stop_task(task_id: str) -> bool:
    TASK_CANCELLED.add(task_id)
    if task_id in TASK_STOP_EVENTS:
        TASK_STOP_EVENTS[task_id].set()
    evt = get_task_control_event(task_id)
    evt.set()
    if task_id in TASK_PROGRESS:
        TASK_PROGRESS[task_id]["status"] = "stopping"
        TASK_PROGRESS[task_id]["message"] = "已收到停止请求，正在结束扫描，随后保存已分析结果"
    return True


def get_task_progress(task_id: str) -> dict:
    """获取指定任务的实时初检进度。"""
    if task_id in TASK_PROGRESS:
        return TASK_PROGRESS[task_id]
    return {
        "task_id": task_id,
        "status": "idle",
        "current": 0,
        "total": 0,
        "current_show": "",
        "percent": 0,
        "message": "就绪",
        "error": None,
    }


async def start_background_inspection(task_id: str, *, inspect_only=False) -> None:
    """后台独立会话执行初检（F09: 具备代次互斥与工作协程生命周期追踪）。"""
    from app.database import async_session
    try:
        async with async_session() as db:
            await execute_inspection(task_id, db, inspect_only=inspect_only)
    except Exception as e:
        import logging
        logging.getLogger("mediaflow.task_service").error("后台初检异常: %s", e)
    finally:
        TASK_STOP_EVENTS.pop(task_id, None)
        TASK_RUNNING_WORKERS.pop(task_id, None)


async def retry_task_directory_inspection(
    task_id: str,
    directory_path: str,
    db: AsyncSession,
    *,
    cd2_client=None,
    mp_client=None,
    tmdb_client=None,
) -> InspectionResult:
    """仅重试指定失败目录范围的初检，成功则更新该目录并清除其失败标记，不影响任务其他目录记录。"""
    return await execute_inspection(
        task_id,
        db,
        retry_scope_path=directory_path,
        cd2_client=cd2_client,
        mp_client=mp_client,
        tmdb_client=tmdb_client,
    )


async def execute_inspection(
    task_id: str,
    db: AsyncSession,
    *,
    inspect_only: bool = False,
    retry_scope_path: str | None = None,
    cd2_client=None,
    mp_client=None,
    tmdb_client=None,
) -> InspectionResult:
    """执行指定任务的初检流程（支持全量扫描与局部目录重试，严格按已核实范围落库）。"""
    # 1. 获取任务并校验扫描范围
    task = await db.get(Task, task_id)
    if not task:
        raise ValueError(f"任务 {task_id} 不存在")

    norm_task_root = normalize_dir_path(task.source_path)
    scan_entry_path = normalize_dir_path(retry_scope_path) if retry_scope_path else norm_task_root
    if not scan_entry_path:
        raise ValueError("初检目录路径不能为空")
    if retry_scope_path and not _is_path_under(scan_entry_path, norm_task_root):
        raise ValueError(f"重试目录 ({scan_entry_path}) 必须位于当前任务初检根路径 ({norm_task_root}) 范围内")

    is_scoped_retry = bool(retry_scope_path and scan_entry_path != norm_task_root)

    # 预先读取历史摘要快照，避免运行期状态更新丢失既有对账与失败目录账本
    try:
        prev_summary = json.loads(task.summary_json or "{}")
        if not isinstance(prev_summary, dict):
            prev_summary = {}
    except Exception:
        prev_summary = {}
    prev_integrity = (
        prev_summary.get("inspection_integrity")
        if isinstance(prev_summary.get("inspection_integrity"), dict)
        else {}
    )

    # 2. 标记为执行中
    task.status = "running"  # type: ignore[assignment]
    await db.commit()

    TASK_PROGRESS[task_id] = {
        "task_id": task_id,
        "status": "running",
        "current": 0,
        "total": 0,
        "current_show": "",
        "percent": 0,
        "message": f"正在重试扫描目录: {scan_entry_path}..." if is_scoped_retry else "正在初始化初检...",
        "error": None,
    }

    async def _on_progress(current: int, total: int, show_name: str, message: str) -> None:
        if task_id in TASK_CANCELLED:
            return
        pct = int((current / total) * 100) if total > 0 else 0
        if control_event and not control_event.is_set():
            cur_status = "paused"
        else:
            cur_status = "running"

        TASK_PROGRESS[task_id] = {
            "task_id": task_id,
            "status": cur_status,
            "current": current,
            "total": total,
            "current_show": show_name,
            "percent": pct,
            "message": message,
            "error": None,
        }

    try:
        # 3. 调用初检引擎 — 支持外部注入 Mock 客户端以便离线测试验收
        from app.clients.clouddrive2 import CloudDrive2Client
        from app.clients.moviepilot import MoviePilotClient
        from app.clients.tmdb import TMDBClient
        from app.config import get_settings

        settings = get_settings()
        own_cd2 = cd2_client is None
        own_mp = mp_client is None
        own_tmdb = tmdb_client is None
        cd2 = cd2_client if cd2_client is not None else CloudDrive2Client()
        mp = mp_client if mp_client is not None else MoviePilotClient()
        tmdb = tmdb_client if tmdb_client is not None else TMDBClient()
        stop_event = asyncio.Event()
        TASK_STOP_EVENTS[task_id] = stop_event
        if task_id in TASK_CANCELLED:
            stop_event.set()
        control_event = get_task_control_event(task_id)
        control_event.set()

        try:
            result = await run_inspection(
                task_id=task_id,
                source_path=scan_entry_path,
                cd2_client=cd2,
                mp_client=mp,
                tmdb_client=tmdb,
                archive_root=settings.archive_root,
                global_source_root=settings.source_root,
                progress_callback=_on_progress,
                control_event=control_event,
                cancelled_tasks=TASK_CANCELLED,
                stop_event=stop_event,
                concurrency=3,
                db=db,
            )
        finally:
            if own_cd2 and hasattr(cd2, "close"):
                await cd2.close()
            if own_mp and hasattr(mp, "close"):
                await mp.close()
            if own_tmdb and hasattr(tmdb, "close"):
                await tmdb.close()

        if task_id in TASK_CANCELLED:
            TASK_PROGRESS[task_id].update(
                status="stopping",
                current_show="",
                message=f"扫描已结束，正在保存 {len(result.seasons)} 季",
            )

        # 人工完成标记按任务和源季路径保留，重扫生成新记录 ID 后仍然有效。
        handled_logs = await db.scalars(
            select(OperationLog.detail_json).where(
                OperationLog.task_id == task_id,
                OperationLog.action == "manually_handled",
            )
        )
        handled_paths = {json.loads(detail)["season_path"] for detail in handled_logs if detail}
        for diag in result.seasons:
            if diag.season_path in handled_paths:
                diag.status = "manually_handled"
        result.compute_summary()

        # 4. 结果按已核实范围安全落库（区分“成功且为空”“读取失败”“尚未扫描”）
        is_stopped = task_id in TASK_CANCELLED

        if is_stopped and len(result.seasons) == 0 and not result.failed_directories:
            # 零产出手动中止保护：严禁删除旧记录，完整保留上次发布的季记录与汇总
            task.status = "stopped"  # type: ignore[assignment]
            await db.commit()

            TASK_PROGRESS[task_id] = {
                "task_id": task_id,
                "status": "stopped",
                "current": 0,
                "total": 0,
                "current_show": "",
                "percent": 0,
                "message": "初检已停止（本轮未产出新记录，完整保留上次已有结果）",
                "error": None,
            }
            TASK_EVENTS.pop(task_id, None)
            TASK_CANCELLED.discard(task_id)
            return result

        now_checked = datetime.now(timezone.utc)
        norm_scanned_show_paths = {normalize_dir_path(diag.show_path) for diag in result.seasons if diag.show_path}

        from app.core.season_classifier import build_work_key, consolidate_seasons_to_work_records
        prev_all_rows = list(
            (await db.scalars(select(SeasonRecord).where(SeasonRecord.task_id == task_id))).all()
        )
        prev_by_season_path = {normalize_dir_path(r.season_path): r for r in prev_all_rows if r.season_path}
        prev_work_recs, _ = consolidate_seasons_to_work_records(prev_all_rows)
        prev_airing_by_wkey = {
            build_work_key(w): w for w in prev_work_recs if w.get("main_category") == "airing"
        }

        # 合并构建当前任务的活跃失败目录账本与未扫描目录账本
        curr_failed_dirs: list[dict] = []
        seen_curr_fp: set[str] = set()
        for fd in (result.failed_directories or []):
            if not isinstance(fd, dict):
                continue
            fp = normalize_dir_path(fd.get("path") or "")
            if not fp or fp in seen_curr_fp:
                continue
            seen_curr_fp.add(fp)
            curr_failed_dirs.append({
                "path": fp,
                "name": str(fd.get("name") or fp.rsplit("/", 1)[-1] or fp),
                "error": str(fd.get("error") or "目录读取失败"),
                "error_kind": str(fd.get("error_kind") or "read_error"),
                "is_root": bool(fd.get("is_root") and not is_scoped_retry),
            })

        curr_unscanned_dirs = [
            normalize_dir_path(p)
            for p in (result.unscanned_directories or [])
            if normalize_dir_path(p) and normalize_dir_path(p) not in seen_curr_fp
        ]

        if is_scoped_retry:
            # 局部重试某目录：仅替换 scan_entry_path 范围内的失败/未扫描状态，保留其他兄弟目录原有的失败记录
            merged_failed_dirs: list[dict] = []
            for pfd in (prev_integrity.get("failed_directories") or []):
                if not isinstance(pfd, dict):
                    continue
                pfp = normalize_dir_path(pfd.get("path") or "")
                if pfp and not _is_path_under(pfp, scan_entry_path):
                    merged_failed_dirs.append(pfd)
            merged_failed_dirs.extend(curr_failed_dirs)

            merged_unscanned_dirs = [
                normalize_dir_path(p)
                for p in (prev_integrity.get("unscanned_directories") or [])
                if normalize_dir_path(p) and not _is_path_under(p, scan_entry_path)
            ]
            for up in curr_unscanned_dirs:
                if up not in merged_unscanned_dirs:
                    merged_unscanned_dirs.append(up)
        else:
            merged_failed_dirs = curr_failed_dirs
            merged_unscanned_dirs = curr_unscanned_dirs

        protected_unverified_prefixes = {
            normalize_dir_path(d.get("path") or "")
            for d in merged_failed_dirs
            if d.get("path")
        } | set(merged_unscanned_dirs)

        today_iso = datetime.now().strftime("%Y-%m-%d")
        from app.core.inspector import unverified_metadata_candidates
        from app.core.manual_confirmation import compute_asset_fingerprint

        diags_to_insert: list[SeasonDiagnosis] = []
        if not result.root_read_failed:
            for diag in result.seasons:
                norm_diag_sp = normalize_dir_path(diag.season_path)
                norm_diag_sh = normalize_dir_path(diag.show_path)
                if any(
                    _is_path_under(norm_diag_sp, pf) or _is_path_under(norm_diag_sh, pf)
                    for pf in protected_unverified_prefixes
                ):
                    continue
                ev_d = dict(diag.evidence or {})
                if norm_diag_sp in prev_by_season_path:
                    prev_r = prev_by_season_path[norm_diag_sp]
                    try:
                        prev_ev = json.loads(prev_r.evidence_json or "{}")
                    except Exception:
                        prev_ev = {}
                    if not isinstance(prev_ev, dict):
                        prev_ev = {}
                    prev_b_ev = dict((prev_ev.get("broadcast_evidence") or {}) if isinstance(prev_ev, dict) else {})
                    from app.core.season_classifier import is_airing_protected as _is_airing_protected_ts
                    if ev_d.get("meta_status") == "fetch_failed" and (
                        prev_r.status == "airing"
                        or prev_b_ev.get("status") in ("airing", "upcoming")
                        or _is_airing_protected_ts(prev_r)
                    ):
                        upc_sched = list(prev_b_ev.get("upcoming_schedule") or [])
                        all_expired = bool(upc_sched) and all(
                            str(x.get("air_date") or "9999-99-99")[:10] <= today_iso for x in upc_sched
                        )
                        if all_expired:
                            diag.status = "period_review"
                            diag.season_finished = False
                            diag.total_episodes = prev_r.total_episodes
                            diag.status_detail = "证据待决 · 安全保留：本次核查未完成且上次排期已失效，需重新初检核实最新播期。"
                            prev_b_ev["status"] = "evidence_pending"
                            prev_b_ev["last_check_incomplete"] = True
                            ev_d["meta_status"] = "ok"
                            ev_d["broadcast_evidence"] = prev_b_ev
                            diag.evidence = ev_d
                        elif prev_b_ev.get("status") == "evidence_pending" or prev_r.status == "period_review":
                            # 排期待更新观察记录在拉取失败时保留原 evidence_pending 与 last_aired_on，不升级为已验证播期也不降级成可归档
                            diag.status = "period_review"
                            diag.season_finished = False
                            diag.total_episodes = prev_r.total_episodes
                            prev_b_ev["last_check_incomplete"] = True
                            prev_b_ev["last_check_error"] = diag.status_detail
                            diag.status_detail = "本次核查未完成，沿用上次排期观察记录。"
                            ev_d["meta_status"] = "ok"
                            ev_d["broadcast_evidence"] = prev_b_ev
                            diag.evidence = ev_d
                        else:
                            diag.status = "airing"
                            diag.season_finished = False
                            diag.total_episodes = prev_r.total_episodes
                            prev_b_ev["last_check_incomplete"] = True
                            prev_b_ev["last_check_error"] = diag.status_detail
                            base_prev_detail = re.sub(
                                r"（本次核查未完成.*?）", "", str(prev_r.status_detail or "连载留源中")
                            )
                            diag.status_detail = f"{base_prev_detail}（本次核查未完成，保留上次有效结论）"
                            ev_d["meta_status"] = "ok"
                            ev_d["broadcast_evidence"] = prev_b_ev
                            diag.evidence = ev_d

                    # 跨轮资产指纹差分智能 (Delta Intelligence)
                    prev_fp = str(prev_ev.get("asset_fingerprint") or "")
                    if not prev_fp:
                        try:
                            p_rec_eps = json.loads(prev_r.recognized_episodes_json or "[]")
                        except Exception:
                            p_rec_eps = []
                        try:
                            p_dup_eps = json.loads(prev_r.duplicate_episodes_json or "[]")
                        except Exception:
                            p_dup_eps = []
                        p_arc_eps = (prev_ev.get("dual_archive_info") or {}).get("archived_episodes") or []
                        prev_fp = compute_asset_fingerprint(
                            recognized_episodes=p_rec_eps,
                            duplicate_episodes=p_dup_eps,
                            local_episode_count=prev_r.local_episode_count or 0,
                            archived_episodes=p_arc_eps,
                            total_episodes=prev_r.total_episodes,
                            season_finished=prev_r.season_finished,
                            meta_status=str(prev_ev.get("meta_status") or ""),
                            broadcast_status=str(prev_b_ev.get("status") or ""),
                        )
                    curr_fp = str(ev_d.get("asset_fingerprint") or "")
                    if not curr_fp:
                        c_arc_eps = (ev_d.get("dual_archive_info") or {}).get("archived_episodes") or []
                        curr_fp = compute_asset_fingerprint(
                            recognized_episodes=diag.recognized_episodes,
                            duplicate_episodes=diag.duplicate_episodes,
                            local_episode_count=diag.local_episode_count or 0,
                            archived_episodes=c_arc_eps,
                            total_episodes=diag.total_episodes,
                            season_finished=diag.season_finished,
                            meta_status=str(ev_d.get("meta_status") or ""),
                            broadcast_status=str((ev_d.get("broadcast_evidence") or {}).get("status") or ""),
                        )
                        ev_d["asset_fingerprint"] = curr_fp

                    had_legacy_candidate_pollution = bool(
                        unverified_metadata_candidates(prev_ev, prev_r.tmdb_id, prev_r.season_number)
                        and prev_r.total_episodes is not None
                    )
                    if (
                        prev_r.status in ("unknown", "period_review", "archive_check", "identity_review")
                        and not had_legacy_candidate_pollution
                    ):
                        if curr_fp == prev_fp and diag.status in ("unknown", "period_review", "archive_check"):
                            ev_d["delta_state"] = "unchanged_shelved"
                            ev_d["delta_note"] = "跨轮资产与元数据指纹未变，已自动静默折叠"
                        elif curr_fp != prev_fp:
                            ev_d["delta_state"] = "progressed"
                            ev_d["delta_note"] = "检测到物理文件或官方元数据较上轮发生实质变化"
                    diag.evidence = ev_d
                diags_to_insert.append(diag)
        result.compute_summary()

        # 仅当本次入口目录成功读取时，才替换 scan_entry_path 内已核实范围的旧记录；
        # 入口读取失败、落入失败子目录或未扫描子目录范围的旧记录 100% 保留上次核实结果与核实时间。
        if not result.root_read_failed:
            for old in prev_all_rows:
                old_sp = normalize_dir_path(old.season_path or "")
                old_sh = normalize_dir_path(old.show_path or "")
                in_scan_scope = _is_path_under(old_sp, scan_entry_path) or _is_path_under(old_sh, scan_entry_path)
                if not in_scan_scope:
                    continue
                if any(
                    _is_path_under(old_sp, pf) or _is_path_under(old_sh, pf)
                    for pf in protected_unverified_prefixes
                ):
                    continue
                if is_stopped and old_sh not in norm_scanned_show_paths:
                    continue
                await db.delete(old)
            await db.flush()

            for diag in diags_to_insert:
                ev_diag = diag.evidence or {}
                b_ev_diag = (ev_diag.get("broadcast_evidence") or {}) if isinstance(ev_diag, dict) else {}
                prev_r = prev_by_season_path.get(normalize_dir_path(diag.season_path))
                # “本轮跳过”只在显式新一轮全量初检时解除，局部重试不解除。
                if prev_r and is_scoped_retry:
                    previous_hold = json.loads(prev_r.evidence_json or "{}").get("hold_for_task")
                    if previous_hold:
                        ev_diag["hold_for_task"] = previous_hold
                rec_checked_at = (
                    prev_r.last_checked_at
                    if (b_ev_diag.get("last_check_incomplete") and prev_r and prev_r.last_checked_at)
                    else now_checked
                )
                record = SeasonRecord(
                    task_id=task_id,
                    show_name=diag.show_name,
                    show_path=diag.show_path,
                    tmdb_id=diag.tmdb_id,
                    season_number=diag.season_number,
                    season_path=diag.season_path,
                    total_episodes=diag.total_episodes,
                    local_episode_count=diag.local_episode_count,
                    recognized_episodes_json=json.dumps(diag.recognized_episodes),
                    missing_episodes_json=json.dumps(diag.missing_episodes),
                    duplicate_episodes_json=json.dumps(diag.duplicate_episodes),
                    status=diag.status,
                    status_detail=diag.status_detail,
                    archive_target_path=diag.archive_target_path,
                    season_finished=diag.season_finished,
                    evidence_json=json.dumps(ev_diag, ensure_ascii=False),
                    conflict_json=json.dumps(diag.conflict or {}, ensure_ascii=False),
                    mapping_json=json.dumps(diag.mapping or {}, ensure_ascii=False),
                    last_checked_at=rec_checked_at,
                )
                db.add(record)
                await db.flush()
                active_id_key = build_identity_key(
                    diag.show_name,
                    diag.tmdb_id,
                    diag.season_number,
                    diag.mapping or None,
                )
                await supersede_changed_identity_records(
                    db=db,
                    task_id=task_id,
                    season_path=diag.season_path,
                    active_identity_key=active_id_key,
                    new_season_record_id=record.id,
                )

        # 5. 更新任务状态、核实完整性摘要与五模块统计
        is_full_root_fail = bool(result.root_read_failed and not is_scoped_retry)
        has_any_failure = len(merged_failed_dirs) > 0
        has_unscanned = len(merged_unscanned_dirs) > 0

        if is_stopped:
            final_status = "stopped"
        elif is_full_root_fail:
            final_status = "failed"
        elif has_any_failure or has_unscanned:
            final_status = "partial"
        else:
            final_status = "completed"

        task.status = final_status  # type: ignore[assignment]
        seed_summary = dict(prev_summary)
        if not is_stopped and not is_scoped_retry and not result.root_read_failed:
            if not has_any_failure and not has_unscanned:
                seed_summary["discovered_show_dirs"] = int(getattr(result, "discovered_show_dirs", 0) or 0)
                seed_summary["skipped_empty_dirs"] = int(getattr(result, "skipped_empty_dirs", 0) or 0)
            else:
                seed_summary["discovered_show_dirs"] = max(
                    int(prev_summary.get("discovered_show_dirs") or 0),
                    int(getattr(result, "discovered_show_dirs", 0) or 0),
                )
                seed_summary["skipped_empty_dirs"] = int(getattr(result, "skipped_empty_dirs", 0) or 0)

        seed_summary["inspection_integrity"] = {
            "complete": final_status == "completed",
            "root_read_failed": is_full_root_fail,
            "failed_directories": merged_failed_dirs,
            "unscanned_directories": merged_unscanned_dirs,
            "checked_at": now_checked.isoformat(),
        }
        # R5 / P1.1 / A10: 同步顶层实盘目录账本并记录独立物理指标（不与季数混加）
        try:
            from app.services.directory_ledger_service import (
                query_directory_ledger_and_audits,
                sync_source_directory_ledger,
            )

            ledger_items = list(getattr(result, "top_level_ledger", None) or [])
            if ledger_items or is_full_root_fail:
                ledger_diffs = await sync_source_directory_ledger(
                    db,
                    scope_root= scan_entry_path if is_scoped_retry else norm_task_root,
                    ledger_payload={
                        "root_read_failed": is_full_root_fail,
                        "items": ledger_items,
                    },
                    origin_task_id=task_id,
                    is_partial_scan=bool(is_scoped_retry or is_stopped or has_any_failure or has_unscanned),
                )
                await db.flush()
                live_ledger_view = await query_directory_ledger_and_audits(db, scope_root=norm_task_root)
                lc = live_ledger_view.get("counts") or {}
                seed_summary["top_level_dir_count"] = int(lc.get("top_level_dir_count") or 0)
                seed_summary["physical_season_dir_count"] = int(lc.get("physical_season_dir_count") or 0)
                seed_summary["total_file_count"] = int(lc.get("total_file_count") or 0)
                seed_summary["video_file_count"] = int(lc.get("video_file_count") or 0)
                seed_summary["managed_with_video_count"] = int(lc.get("managed_with_video_count") or 0)
                seed_summary["attachment_shell_count"] = int(lc.get("attachment_shell_count") or 0)
                seed_summary["archive_matched_shell_count"] = int(lc.get("archive_matched_shell_count") or 0)
                seed_summary["unmatched_shell_count"] = int(lc.get("unmatched_shell_count") or 0)
                seed_summary["nested_same_id_count"] = int(lc.get("nested_same_id_count") or 0)
                seed_summary["season_attachment_only_count"] = int(lc.get("season_attachment_only_count") or 0)
                seed_summary["read_failed_dir_count"] = int(lc.get("read_failed_count") or 0)
                seed_summary["unscanned_dir_count"] = int(lc.get("unscanned_count") or 0)
                seed_summary["ledger_checked_at"] = now_checked.isoformat()
                seed_summary["ledger_diffs"] = ledger_diffs
        except Exception as sync_led_err:
            import logging
            logging.getLogger("mediaflow.task_service").warning("同步实盘目录账本失败: %s", sync_led_err)
        task.summary_json = json.dumps(seed_summary, ensure_ascii=False)  # type: ignore[assignment]
        summary_dict = await refresh_task_summary(task_id, db)

        airing_transitions: list[dict] = []
        if prev_airing_by_wkey and not is_full_root_fail:
            curr_rows = await get_task_seasons(task_id, None, db)
            curr_work_recs, _ = consolidate_seasons_to_work_records(curr_rows)
            curr_by_wkey = {build_work_key(w): w for w in curr_work_recs}
            cat_labels = {
                "archive": "齐全可归档",
                "download": "真缺集待补",
                "review": "待复核清理",
                "anomaly": "异常剧集",
            }
            for wkey, prev_w in prev_airing_by_wkey.items():
                curr_w = curr_by_wkey.get(wkey)
                if curr_w and curr_w.get("main_category") != "airing":
                    to_cat = str(curr_w.get("main_category") or "")
                    to_label = cat_labels.get(to_cat, to_cat)
                    airing_transitions.append({
                        "work_key": wkey,
                        "record_id": curr_w.get("id"),
                        "show_name": curr_w.get("show_name"),
                        "season_number": curr_w.get("season_number"),
                        "from_category": "airing",
                        "to_category": to_cat,
                        "to_category_label": to_label,
                        "reason": curr_w.get("status_detail") or f"本季已播毕，转入「{to_label}」",
                    })
            if airing_transitions and isinstance(summary_dict, dict):
                summary_dict["last_airing_transitions"] = airing_transitions
                summary_dict["still_airing_count"] = summary_dict.get("airing", 0)
                task.summary_json = json.dumps(summary_dict, ensure_ascii=False)

        if not inspect_only and final_status in ("completed", "partial"):
            from app.services.automation_queue import enqueue
            for show in sorted({d.show_path for d in diags_to_insert if d.status != "manually_handled"}):
                await enqueue(db, task_id, show, wake=True)
        await db.commit()

        total_db_seasons = len(await get_task_seasons(task_id, None, db))
        integrity_out = (summary_dict.get("inspection_integrity") or {}) if isinstance(summary_dict, dict) else {}
        banner_msg = str(integrity_out.get("banner_message") or "")

        if is_stopped:
            prog_msg = f"初检已停止：已保存已分析的 {len(diags_to_insert)} 季（当前任务共保留 {total_db_seasons} 季）"
            prog_err = None
        elif banner_msg:
            prog_msg = banner_msg
            prog_err = "; ".join(result.errors) if result.errors else banner_msg
        else:
            prog_msg = (
                f"目录重试完成：已更新 {len(diags_to_insert)} 季（全任务共 {total_db_seasons} 季）"
                if is_scoped_retry
                else f"初检完成：已分析 {len(diags_to_insert)} 季"
            )
            prog_err = None

        TASK_PROGRESS[task_id] = {
            "task_id": task_id,
            "status": final_status,
            "current": total_db_seasons,
            "total": total_db_seasons,
            "current_show": "",
            "percent": 100 if not is_stopped else TASK_PROGRESS.get(task_id, {}).get("percent", 50),
            "message": prog_msg,
            "error": prog_err,
        }

        TASK_EVENTS.pop(task_id, None)
        TASK_CANCELLED.discard(task_id)

        return result

    except Exception as exc:
        await db.rollback()
        try:
            task = await db.get(Task, task_id)
            if task:
                task.status = "failed"  # type: ignore[assignment]
                await db.commit()
        except Exception:
            pass
        TASK_PROGRESS[task_id] = {
            "task_id": task_id,
            "status": "failed",
            "current": 0,
            "total": 0,
            "current_show": "",
            "percent": 0,
            "message": f"初检失败: {str(exc)}",
            "error": str(exc),
        }
        raise


async def get_task_seasons(
    task_id: str, status: str | None, db: AsyncSession
) -> list[SeasonRecord]:
    """获取任务关联的剧季记录，可按状态过滤。"""
    stmt = select(SeasonRecord).where(
        SeasonRecord.task_id == task_id,
        SeasonRecord.status.not_in(("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")),
    )
    if status:
        stmt = stmt.where(SeasonRecord.status == status)
    stmt = stmt.order_by(SeasonRecord.show_name, SeasonRecord.season_number)
    result = await db.execute(stmt)
    return list(result.scalars().all())
