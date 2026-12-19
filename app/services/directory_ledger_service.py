"""源端实盘物理目录账本、跨任务清理审计查询与存量孤儿目录组只读核查服务 (v2.6.12).

对应核查报告 R5、R6、P1.1、P2.1–P2.3 及验收用例 A10、A11：
1. 独立统计顶层物理目录、发现剧根、物理季目录、作品季、目录组、文件数与视频文件数（目录数与季数严格分离，绝不混加）；
2. 对每个顶层目录按路径与 CD2 ID 对账，区分：已纳管(有视频)、纯附件外壳(含是否匹配归档)、同 ID 嵌套、季仅附件、子分类、空目录、读取失败、待识别；读取失败或未扫目录绝不标空；
3. 提供只读孤儿 DirectoryGroup 存量核查与可回滚整理方案，默认绝不自动改写生产数据库。
"""

from __future__ import annotations

import json
import posixpath
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.config import get_settings
from app.core import media_plans
from app.core.auxiliary_inventory import (
    is_disposable_legacy_aux_file,
    is_ignorable_junk_or_scrape_temp,
    is_standard_scrape_asset,
)
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.episode_parser import is_subtitle_file, is_video_file
from app.core.source_cleanup_assets import checked_listing
from app.models.directory_audit import (
    DirectoryCleanupAudit,
    SourceDirectoryLedger,
    record_directory_cleanup_audit,
)
from app.models.directory_group import DirectoryGroup
from app.models.operation import OperationLog
from app.models.task import Task

_ACTIVE_DL_TEMP_SUFFIXES = (
    ".!qb",
    ".aria2",
    ".part",
    ".downloading",
    ".crdownload",
    ".td",
    ".bc!",
)
_ACTIONABLE_LEDGER_STATUSES = {
    "attachment_shell",
    "nested_same_id",
    "season_attachment_only",
    "empty_dir",
    "read_failed",
    "unscanned",
}
_INCOMPLETE_LEDGER_STATUSES = {"read_failed", "unscanned"}
_CLEARABLE_AUDIT_STATES_DEFAULT = ("root_cleaned",)
_CLEARABLE_AUDIT_STATES_WITH_RETAINED = ("root_cleaned", "root_retained_expected")
_PROTECTED_AUDIT_STATES = {
    "root_cleanup_pending",
    "cleanup_failed",
    "unknown",
    "partial",
    "executing",
}


def _utc_iso(dt: datetime | None) -> str | None:
    """将数据库中的 UTC datetime 转为显式带 +00:00 的 ISO 字符串，避免前端时区偏差。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _is_active_download_temp_file(name: str | None) -> bool:
    s = str(name or "").strip().lower()
    return bool(s) and any(s.endswith(suf) for suf in _ACTIVE_DL_TEMP_SUFFIXES)


def _is_deletable_shell_file(name: str | None) -> bool:
    s = str(name or "").strip()
    if not s or is_video_file(s) or is_subtitle_file(s) or _is_active_download_temp_file(s):
        return False
    return bool(
        is_standard_scrape_asset(s)
        or is_disposable_legacy_aux_file(s)
        or is_ignorable_junk_or_scrape_temp(s)
    )


def build_top_level_ledger_from_inspection(
    *,
    source_path: str,
    scan_stats: dict[str, Any],
    directory_states: dict[str, dict[str, Any]],
    seasons: list[Any],
    failed_directories: list[dict[str, Any]] | None = None,
    checked_at: str = "",
) -> dict[str, Any]:
    """根据本次初检扫描的目录树状态构建顶层物理目录账本与分类统计（不混加目录数与季数）."""
    norm_root = normalize_dir_path(source_path)
    ts_iso = checked_at or datetime.now(timezone.utc).isoformat()
    top_entries = list(scan_stats.get("top_level_entries") or [])

    # 若未经过 _discover_shows(is_root=True)（如单季模式或旧调用），从 directory_states 直接子路径恢复
    if not top_entries and norm_root:
        seen_top: set[str] = set()
        for dp, st in sorted(directory_states.items()):
            ndp = normalize_dir_path(dp)
            if not ndp or ndp == norm_root or not ndp.startswith(norm_root + "/"):
                continue
            rel = ndp[len(norm_root) :].lstrip("/")
            first_seg = rel.split("/", 1)[0]
            top_p = f"{norm_root}/{first_seg}"
            if top_p not in seen_top:
                seen_top.add(top_p)
                top_st = directory_states.get(top_p) or {}
                top_entries.append(
                    {
                        "path": top_p,
                        "name": str(top_st.get("name") or first_seg),
                        "cd2_id": "",
                    }
                )

    failed_paths = {
        normalize_dir_path(fd.get("path") or "")
        for fd in (failed_directories or [])
        if isinstance(fd, dict) and fd.get("path")
    }

    # 按顶层目录聚合已诊断季度与归档匹配信息
    seasons_by_top: dict[str, list[Any]] = {}
    for s in seasons or []:
        sp = normalize_dir_path(
            getattr(s, "show_path", None)
            if not isinstance(s, dict)
            else s.get("show_path")
        )
        if not sp:
            continue
        if norm_root and sp.startswith(norm_root + "/"):
            rel = sp[len(norm_root) :].lstrip("/")
            top_p = f"{norm_root}/{rel.split('/', 1)[0]}"
            seasons_by_top.setdefault(top_p, []).append(s)
        else:
            seasons_by_top.setdefault(sp, []).append(s)

    items: list[dict[str, Any]] = []
    total_files_all = 0
    total_videos_all = 0
    total_phys_seasons_all = 0

    counts = {
        "top_level_dir_count": len(top_entries),
        "managed_with_video_count": 0,
        "attachment_shell_count": 0,
        "archive_matched_shell_count": 0,
        "unmatched_shell_count": 0,
        "nested_same_id_count": 0,
        "season_attachment_only_count": 0,
        "category_container_count": 0,
        "empty_dir_count": 0,
        "read_failed_count": 0,
        "unscanned_count": 0,
    }

    by_top: dict[str, list[dict[str, Any]]] = {}
    prefix = norm_root.rstrip("/") + "/"
    for dp, state in directory_states.items():
        if dp.startswith(prefix):
            top = prefix + dp[len(prefix):].split("/", 1)[0]
            by_top.setdefault(top, []).append(state)

    for ent in top_entries:
        tp = normalize_dir_path(ent.get("path") or "")
        tname = str(ent.get("name") or posixpath.basename(tp))
        cd2_id = str(ent.get("cd2_id") or "")
        tid = extract_dir_tmdb_id(tname)

        desc_states = by_top.get(tp, [])
        top_st = directory_states.get(tp) or {}

        has_read_failed = (tp in failed_paths) or any(
            st.get("state") == "read_failed" or normalize_dir_path(st.get("path")) in failed_paths
            for st in desc_states
        )
        has_unscanned = (not desc_states) or any(
            st.get("state") == "unscanned" for st in desc_states
        )

        # 精确汇总本顶层目录树内已读取层的物理文件数、视频数与物理季目录数（去重）
        f_cnt = sum(int(st.get("file_count") or 0) for st in desc_states)
        v_cnt = sum(int(st.get("video_count") or 0) for st in desc_states)
        s_cnt = sum(
            1
            for st in desc_states
            if st.get("ledger_kind") == "season_dir"
        )
        if s_cnt == 0:
            s_cnt = sum(int(st.get("season_dir_count") or 0) for st in desc_states)

        total_files_all += f_cnt
        total_videos_all += v_cnt
        total_phys_seasons_all += s_cnt

        s_list = seasons_by_top.get(tp, [])
        archive_matched = False
        archive_show_path = ""
        for s_obj in s_list:
            ev = (
                (getattr(s_obj, "evidence", None) if not isinstance(s_obj, dict) else s_obj.get("evidence"))
                or {}
            )
            dual = ev.get("dual_archive_info") if isinstance(ev, dict) else {}
            prim_arc = str((dual or {}).get("primary_path") or "")
            if prim_arc:
                archive_matched = True
                archive_show_path = posixpath.dirname(prim_arc)
                break
            st_val = str(
                getattr(s_obj, "status", None) if not isinstance(s_obj, dict) else s_obj.get("status")
            )
            arc_t = str(
                (getattr(s_obj, "archive_target_path", None) if not isinstance(s_obj, dict) else s_obj.get("archive_target_path"))
                or ""
            )
            if st_val == "already_archived" and arc_t:
                archive_matched = True
                archive_show_path = posixpath.dirname(arc_t)
                break

        is_nested_same_id = (
            top_st.get("ledger_kind") == "nested_same_id"
            or any(st.get("ledger_kind") == "nested_same_id" for st in desc_states)
        )

        err_msg = ""
        if has_read_failed:
            status_code = "read_failed"
            counts["read_failed_count"] += 1
            fail_st = next(
                (st for st in desc_states if st.get("state") == "read_failed"), {}
            )
            err_msg = str(fail_st.get("error") or "目录读取失败")
        elif has_unscanned:
            status_code = "unscanned"
            counts["unscanned_count"] += 1
        elif is_nested_same_id:
            status_code = "nested_same_id"
            counts["nested_same_id_count"] += 1
        elif v_cnt > 0:
            status_code = "managed"
            counts["managed_with_video_count"] += 1
        elif s_cnt > 0 and v_cnt == 0:
            status_code = "season_attachment_only"
            counts["season_attachment_only_count"] += 1
        elif s_cnt == 0 and v_cnt == 0 and f_cnt > 0:
            status_code = "attachment_shell"
            counts["attachment_shell_count"] += 1
            if archive_matched:
                counts["archive_matched_shell_count"] += 1
            else:
                counts["unmatched_shell_count"] += 1
        elif top_st.get("ledger_kind") == "category_container":
            status_code = "category_container"
            counts["category_container_count"] += 1
        else:
            status_code = "empty_dir"
            counts["empty_dir_count"] += 1

        items.append(
            {
                "path": tp,
                "name": tname,
                "cd2_id": cd2_id,
                "tmdb_id": tid or (str(getattr(s_list[0], "tmdb_id", "") or "") if s_list else ""),
                "ledger_status": status_code,
                "archive_matched": archive_matched,
                "archive_show_path": archive_show_path,
                "physical_season_count": s_cnt,
                "video_file_count": v_cnt,
                "total_file_count": f_cnt,
                "nested_children": list(top_st.get("nested_children") or []),
                "error": err_msg,
                "checked_at": ts_iso,
            }
        )

    return {
        "scope_root": norm_root,
        "checked_at": ts_iso,
        "root_read_failed": norm_root in failed_paths,
        "counts": {
            **counts,
            "physical_season_dir_count": total_phys_seasons_all,
            "total_file_count": total_files_all,
            "video_file_count": total_videos_all,
        },
        "items": items,
    }


async def sync_source_directory_ledger(
    db: Any,
    *,
    scope_root: str,
    ledger_payload: dict[str, Any],
    origin_task_id: str | None = None,
    is_partial_scan: bool = False,
) -> dict[str, Any]:
    """将本次盘点的顶层目录账本幂等同步至独立数据表，并按路径与 CD2 ID 计算跨轮差异 (P1.1 / A10)."""
    if not isinstance(db, AsyncSession):
        return {"added_dirs": [], "removed_dirs": [], "renamed_dirs": []}

    norm_scope = normalize_dir_path(scope_root)
    if not norm_scope:
        return {"added_dirs": [], "removed_dirs": [], "renamed_dirs": []}

    prev_rows = list(
        (
            await db.scalars(
                select(SourceDirectoryLedger).where(
                    SourceDirectoryLedger.scope_root == norm_scope
                )
            )
        ).all()
    )
    prev_active_by_path = {
        r.dir_path: r for r in prev_rows if r.ledger_status != "deleted_verified"
    }
    prev_by_all_path = {r.dir_path: r for r in prev_rows}
    prev_by_cd2_id = {
        r.cd2_id: r
        for r in prev_rows
        if r.cd2_id and r.ledger_status != "deleted_verified"
    }

    now_utc = datetime.now(timezone.utc)
    now_naive = now_utc.replace(tzinfo=None)
    now_iso = now_utc.isoformat(timespec="seconds")
    curr_items = list(ledger_payload.get("items") or [])
    curr_paths = {it["path"] for it in curr_items if it.get("path")}

    added_dirs: list[str] = []
    removed_dirs: list[str] = []
    renamed_dirs: list[dict[str, str]] = []
    renamed_old_to_new: dict[str, str] = {}

    for it in curr_items:
        dp = it["path"]
        cid = str(it.get("cd2_id") or "")
        diff_tag = "unchanged"
        renamed_from = ""
        if dp not in prev_active_by_path:
            if cid and cid in prev_by_cd2_id and prev_by_cd2_id[cid].dir_path != dp:
                old_p = prev_by_cd2_id[cid].dir_path
                diff_tag = "renamed"
                renamed_from = old_p
                renamed_old_to_new[old_p] = dp
                renamed_dirs.append({"old_path": old_p, "new_path": dp, "cd2_id": cid})
            else:
                diff_tag = "added"
                added_dirs.append(dp)
        else:
            prev_r = prev_active_by_path[dp]
            if (
                prev_r.ledger_status != it["ledger_status"]
                or int(prev_r.video_file_count or 0) != int(it.get("video_file_count") or 0)
                or int(prev_r.total_file_count or 0) != int(it.get("total_file_count") or 0)
                or int(prev_r.physical_season_count or 0) != int(it.get("physical_season_count") or 0)
            ):
                diff_tag = "changed"

        detail_obj: dict[str, Any] = {
            "nested_children": it.get("nested_children") or [],
            "error": it.get("error") or "",
            "diff_status": diff_tag,
            "changed_at": now_iso,
        }
        if renamed_from:
            detail_obj["renamed_from"] = renamed_from
        if dp in prev_active_by_path:
            prev_r = prev_active_by_path[dp]
            detail_obj["prev_status"] = prev_r.ledger_status
            detail_obj["prev_counts"] = {
                "physical_season_count": int(prev_r.physical_season_count or 0),
                "video_file_count": int(prev_r.video_file_count or 0),
                "total_file_count": int(prev_r.total_file_count or 0),
            }
        row = prev_by_all_path.get(dp)
        if row is None:
            row = SourceDirectoryLedger(
                id=uuid4().hex,
                scope_root=norm_scope,
                dir_path=dp,
                dir_name=it.get("name") or posixpath.basename(dp),
                cd2_id=cid,
                tmdb_id=it.get("tmdb_id") or None,
                ledger_status=it["ledger_status"],
                archive_matched=bool(it.get("archive_matched")),
                archive_show_path=str(it.get("archive_show_path") or ""),
                physical_season_count=int(it.get("physical_season_count") or 0),
                video_file_count=int(it.get("video_file_count") or 0),
                total_file_count=int(it.get("total_file_count") or 0),
                detail_json=json.dumps(detail_obj, ensure_ascii=False),
                origin_task_id=origin_task_id,
                checked_at=now_naive,
            )
            db.add(row)
        else:
            row.dir_name = it.get("name") or posixpath.basename(dp)
            if cid:
                row.cd2_id = cid
            if it.get("tmdb_id"):
                row.tmdb_id = str(it["tmdb_id"])
            row.ledger_status = it["ledger_status"]
            row.archive_matched = bool(it.get("archive_matched"))
            row.archive_show_path = str(it.get("archive_show_path") or "")
            row.physical_season_count = int(it.get("physical_season_count") or 0)
            row.video_file_count = int(it.get("video_file_count") or 0)
            row.total_file_count = int(it.get("total_file_count") or 0)
            row.detail_json = json.dumps(detail_obj, ensure_ascii=False)
            if origin_task_id:
                row.origin_task_id = origin_task_id
            row.checked_at = now_naive
            row.updated_at = now_naive

    # 仅在根读取成功且非局部重试时，将上次存在但本次已不在顶层列表中的目录标为 deleted_verified
    # 若已被 cd2_id 识别为改名，则单列为 renamed，不重复计入 removed_dirs
    if not is_partial_scan and not ledger_payload.get("root_read_failed"):
        for old_p, old_row in prev_active_by_path.items():
            if old_p not in curr_paths:
                old_det = {}
                try:
                    old_det = json.loads(old_row.detail_json or "{}")
                except Exception:
                    old_det = {}
                if not isinstance(old_det, dict):
                    old_det = {}
                old_det["prev_status"] = old_row.ledger_status
                old_det["prev_counts"] = {
                    "physical_season_count": int(old_row.physical_season_count or 0),
                    "video_file_count": int(old_row.video_file_count or 0),
                    "total_file_count": int(old_row.total_file_count or 0),
                }
                old_det["changed_at"] = now_iso
                if old_p in renamed_old_to_new:
                    old_det["diff_status"] = "renamed_from"
                    old_det["renamed_to"] = renamed_old_to_new[old_p]
                else:
                    old_det["diff_status"] = "removed"
                    removed_dirs.append(old_p)
                old_row.detail_json = json.dumps(old_det, ensure_ascii=False)
                old_row.ledger_status = "deleted_verified"
                old_row.checked_at = now_naive
                old_row.updated_at = now_naive

        # 记录分类级盘点结果（含“成功盘点为 0 个目录”状态，与“从未盘点/读取失败”严格区分，L09）
        scan_marker_id = f"ledger_scan:{norm_scope}"
        marker_payload = {
            "scope_root": norm_scope,
            "checked_at": now_iso,
            "verified_empty": len(curr_items) == 0,
            "top_level_dir_count": len(curr_items),
            "origin_task_id": origin_task_id or "",
        }
        existing_marker = await db.get(OperationLog, scan_marker_id)
        if existing_marker is not None:
            existing_marker.status = "completed"
            existing_marker.detail_json = json.dumps(marker_payload, ensure_ascii=False)
            existing_marker.created_at = now_naive
        else:
            db.add(
                OperationLog(
                    id=scan_marker_id,
                    task_id=origin_task_id,
                    action="ledger_scope_scan",
                    status="completed",
                    detail_json=json.dumps(marker_payload, ensure_ascii=False),
                    created_at=now_naive,
                )
            )

    return {
        "added_dirs": sorted(added_dirs),
        "removed_dirs": sorted(removed_dirs),
        "renamed_dirs": renamed_dirs,
    }


def _under(column, root: str):
    prefix = root.rstrip("/") + "/"
    return (column == root) | (func.substr(column, 1, len(prefix)) == prefix)


def _audit_scope(root: str):
    return _under(DirectoryCleanupAudit.source_scope_root, root) | _under(DirectoryCleanupAudit.source_show_path, root)


async def query_directory_ledger_and_audits(
    db: AsyncSession,
    *,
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
    task_id: str | None = None,
) -> dict[str, Any]:
    """读取独立实盘目录账本与跨任务清理审计记录（支持分页、搜索、去重待办、UTC 对齐与任务差异对照）."""
    import hashlib

    settings = get_settings()
    norm_configured_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    norm_scope = normalize_dir_path(scope_root) if scope_root else ""

    ledger = SourceDirectoryLedger
    active = ledger.ledger_status != "deleted_verified"
    actionable = ledger.ledger_status.in_(_ACTIONABLE_LEDGER_STATUSES)
    audit_stmt = select(DirectoryCleanupAudit)
    if norm_scope:
        audit_stmt = audit_stmt.where(_audit_scope(norm_scope))
    pending = DirectoryCleanupAudit.root_state == "root_cleanup_pending"
    pending_root_audit_count = await db.scalar(
        audit_stmt.with_only_columns(func.count(DirectoryCleanupAudit.id)).where(pending)
    ) or 0
    if summary_only:
        totals = select(func.count(ledger.id), func.sum(case((actionable, 1), else_=0))).where(active)
        if norm_scope:
            totals = totals.where(_under(ledger.scope_root, norm_scope))
        total, actions = (await db.execute(totals)).one()
        act_paths_q = select(ledger.dir_path).where(active, actionable)
        if norm_scope:
            act_paths_q = act_paths_q.where(_under(ledger.scope_root, norm_scope))
        act_paths = {normalize_dir_path(p) for p in (await db.scalars(act_paths_q)).all() if p}
        pend_paths = {
            normalize_dir_path(p)
            for p in (await db.scalars(audit_stmt.with_only_columns(DirectoryCleanupAudit.source_show_path).where(pending))).all()
            if p
        }
        dedup_cnt = len(act_paths | pend_paths)
        return {
            "counts": {"top_level_dir_count": int(total or 0)},
            "actionable_count": int(actions or 0),
            "pending_root_audit_count": int(pending_root_audit_count or 0),
            "dedup_actionable_count": dedup_cnt,
            "total_actionable_count": int(actions or 0) + int(pending_root_audit_count or 0),
        }

    all_scope_rows = (await db.execute(select(
        ledger.scope_root,
        func.count(ledger.id).label("total"),
        func.sum(case((actionable, 1), else_=0)).label("actions"),
        func.min(ledger.checked_at).label("oldest_checked_at"),
        func.max(ledger.checked_at).label("latest_checked_at"),
    ).where(active).group_by(ledger.scope_root))).all()

    # 检查是否存在已盘点为空的分类标记 (L09)
    scan_markers_rows = list((await db.scalars(
        select(OperationLog).where(OperationLog.action == "ledger_scope_scan")
    )).all())
    scope_scan_markers: dict[str, dict[str, Any]] = {}
    for sm in scan_markers_rows:
        try:
            det = json.loads(sm.detail_json or "{}")
            sk = normalize_dir_path(det.get("scope_root") or "")
            if sk:
                scope_scan_markers[sk] = det
        except Exception:
            continue

    scope_agg: dict[str, dict[str, Any]] = {}
    for sr in all_scope_rows:
        sk = normalize_dir_path(sr.scope_root)
        if not sk:
            continue
        entry = scope_agg.setdefault(
            sk,
            {
                "scope_root": sk,
                "label": (
                    sk[len(norm_configured_root) :].lstrip("/")
                    if norm_configured_root and sk.startswith(norm_configured_root + "/")
                    else sk
                ),
                "total_dirs": 0,
                "actionable_count": 0,
                "checked_at": None,
                "oldest_checked_at": None,
                "latest_checked_at": None,
                "verified_empty": False,
            },
        )
        entry["total_dirs"] += int(sr.total or 0)
        entry["actionable_count"] += int(sr.actions or 0)
        old_ts = _utc_iso(sr.oldest_checked_at)
        lat_ts = _utc_iso(sr.latest_checked_at)
        if old_ts and (entry["oldest_checked_at"] is None or old_ts < entry["oldest_checked_at"]):
            entry["oldest_checked_at"] = old_ts
        if lat_ts and (entry["latest_checked_at"] is None or lat_ts > entry["latest_checked_at"]):
            entry["latest_checked_at"] = lat_ts
            entry["checked_at"] = lat_ts

    # 纳入已核实盘点为空（0 目录）的分类标记
    for sk, mdet in scope_scan_markers.items():
        if sk not in scope_agg and mdet.get("verified_empty"):
            scope_agg[sk] = {
                "scope_root": sk,
                "label": (
                    sk[len(norm_configured_root) :].lstrip("/")
                    if norm_configured_root and sk.startswith(norm_configured_root + "/")
                    else sk
                ),
                "total_dirs": 0,
                "actionable_count": 0,
                "checked_at": mdet.get("checked_at"),
                "oldest_checked_at": mdet.get("checked_at"),
                "latest_checked_at": mdet.get("checked_at"),
                "verified_empty": True,
            }

    available_scopes = sorted(
        scope_agg.values(),
        key=lambda x: (-int(x["actionable_count"]), str(x["scope_root"])),
    )

    stmt = select(SourceDirectoryLedger)
    if norm_scope:
        stmt = stmt.where(_under(ledger.scope_root, norm_scope))
    if not include_deleted:
        stmt = stmt.where(SourceDirectoryLedger.ledger_status != "deleted_verified")
    stmt = stmt.order_by(SourceDirectoryLedger.dir_path, SourceDirectoryLedger.id)
    rows = list((await db.scalars(stmt)).all())

    # 另查询当前目录下最近标记为 deleted_verified 的记录，用于任务差异解释与审计路径对照
    all_scope_deleted_rows: list[SourceDirectoryLedger] = []
    if norm_scope and not include_deleted:
        all_scope_deleted_rows = list((await db.scalars(
            select(SourceDirectoryLedger).where(
                _under(ledger.scope_root, norm_scope),
                SourceDirectoryLedger.ledger_status == "deleted_verified",
            )
        )).all())
    elif include_deleted:
        all_scope_deleted_rows = [r for r in rows if r.ledger_status == "deleted_verified"]

    # 审计统计与查询（支持搜索与筛选）
    audit_counts = dict((await db.execute(audit_stmt.with_only_columns(
        DirectoryCleanupAudit.root_state, func.count(DirectoryCleanupAudit.id)
    ).group_by(DirectoryCleanupAudit.root_state))).all())
    filtered_audit_stmt = audit_stmt
    norm_audit_state = str(audit_state or "").strip()
    if norm_audit_state and norm_audit_state != "all":
        if norm_audit_state == "failed_or_partial":
            filtered_audit_stmt = filtered_audit_stmt.where(
                DirectoryCleanupAudit.root_state.in_(("cleanup_failed", "partial", "unknown"))
            )
        else:
            filtered_audit_stmt = filtered_audit_stmt.where(DirectoryCleanupAudit.root_state == norm_audit_state)
    norm_audit_search = str(audit_search or "").strip().lower()
    if norm_audit_search:
        like_pat = f"%{norm_audit_search}%"
        filtered_audit_stmt = filtered_audit_stmt.where(
            func.lower(DirectoryCleanupAudit.show_name).like(like_pat)
            | func.lower(DirectoryCleanupAudit.source_show_path).like(like_pat)
            | func.lower(func.coalesce(DirectoryCleanupAudit.tmdb_id, "")).like(like_pat)
        )
    audit_total = int(await db.scalar(filtered_audit_stmt.with_only_columns(func.count(DirectoryCleanupAudit.id))) or 0)
    eff_audit_limit = max(1, min(int(audit_limit or 200), 500))
    eff_audit_offset = max(0, int(audit_offset or 0))
    audits = list((await db.scalars(
        filtered_audit_stmt.order_by(
            pending.desc(), DirectoryCleanupAudit.updated_at.desc(), DirectoryCleanupAudit.id
        ).offset(eff_audit_offset).limit(eff_audit_limit)
    )).all())

    counts = {
        "top_level_dir_count": 0,
        "managed_with_video_count": 0,
        "attachment_shell_count": 0,
        "archive_matched_shell_count": 0,
        "unmatched_shell_count": 0,
        "nested_same_id_count": 0,
        "season_attachment_only_count": 0,
        "category_container_count": 0,
        "empty_dir_count": 0,
        "read_failed_count": 0,
        "unscanned_count": 0,
        "incomplete_count": 0,
        "deleted_verified_count": len(all_scope_deleted_rows),
        "physical_season_dir_count": 0,
        "total_file_count": 0,
        "video_file_count": 0,
    }
    all_ledger_items: list[dict[str, Any]] = []
    latest_checked: str | None = None
    oldest_checked: str | None = None
    actionable_dir_paths: set[str] = set()
    current_status_by_path: dict[str, dict[str, Any]] = {}

    for r in rows:
        det = json.loads(r.detail_json or "{}")
        ts_str = _utc_iso(r.checked_at)
        if ts_str and (latest_checked is None or ts_str > latest_checked):
            latest_checked = ts_str
        norm_dp = normalize_dir_path(r.dir_path)
        current_status_by_path[norm_dp] = {
            "ledger_status": r.ledger_status,
            "checked_at": ts_str,
            "video_file_count": int(r.video_file_count or 0),
        }
        if r.ledger_status != "deleted_verified":
            if ts_str and (not oldest_checked or ts_str < oldest_checked):
                oldest_checked = ts_str
            counts["top_level_dir_count"] += 1
            counts["physical_season_dir_count"] += int(r.physical_season_count or 0)
            counts["total_file_count"] += int(r.total_file_count or 0)
            counts["video_file_count"] += int(r.video_file_count or 0)
            st = r.ledger_status
            if st in _ACTIONABLE_LEDGER_STATUSES:
                actionable_dir_paths.add(norm_dp)
            if st == "managed":
                counts["managed_with_video_count"] += 1
            elif st == "attachment_shell":
                counts["attachment_shell_count"] += 1
                if r.archive_matched:
                    counts["archive_matched_shell_count"] += 1
                else:
                    counts["unmatched_shell_count"] += 1
            elif st == "nested_same_id":
                counts["nested_same_id_count"] += 1
            elif st == "season_attachment_only":
                counts["season_attachment_only_count"] += 1
            elif st == "category_container":
                counts["category_container_count"] += 1
            elif st == "empty_dir":
                counts["empty_dir_count"] += 1
            elif st == "read_failed":
                counts["read_failed_count"] += 1
            elif st == "unscanned":
                counts["unscanned_count"] += 1

        all_ledger_items.append(
            {
                "id": r.id,
                "path": r.dir_path,
                "name": r.dir_name,
                "scope_root": r.scope_root,
                "cd2_id": r.cd2_id,
                "tmdb_id": r.tmdb_id or "",
                "ledger_status": r.ledger_status,
                "archive_matched": bool(r.archive_matched),
                "archive_show_path": r.archive_show_path or "",
                "physical_season_count": int(r.physical_season_count or 0),
                "video_file_count": int(r.video_file_count or 0),
                "total_file_count": int(r.total_file_count or 0),
                "nested_children": det.get("nested_children") or [],
                "error": det.get("error") or "",
                "diff_status": det.get("diff_status") or "unchanged",
                "origin_task_id": r.origin_task_id,
                "checked_at": ts_str,
                "last_scanned_at": ts_str,
                "read_complete": r.ledger_status not in _INCOMPLETE_LEDGER_STATUSES,
            }
        )

    counts["incomplete_count"] = counts["read_failed_count"] + counts["unscanned_count"]
    for dr in all_scope_deleted_rows:
        norm_dp = normalize_dir_path(dr.dir_path)
        if norm_dp not in current_status_by_path:
            current_status_by_path[norm_dp] = {
                "ledger_status": "deleted_verified",
                "checked_at": _utc_iso(dr.checked_at),
                "video_file_count": 0,
            }

    # 若当前范围没有任何活动目录，但存在成功的“盘点为空”标记，标示 ledger_verified_empty=True (L09)
    scope_marker = scope_scan_markers.get(norm_scope) if norm_scope else None
    ledger_verified_empty = False
    if counts["top_level_dir_count"] == 0:
        if scope_marker and scope_marker.get("verified_empty"):
            ledger_verified_empty = True
            if not latest_checked and scope_marker.get("checked_at"):
                latest_checked = scope_marker["checked_at"]
                oldest_checked = scope_marker["checked_at"]
        elif all_scope_deleted_rows:
            ledger_verified_empty = True
            for dr in all_scope_deleted_rows:
                dts = _utc_iso(dr.checked_at)
                if dts and (not latest_checked or dts > latest_checked):
                    latest_checked = dts

    # 稳定排序：未读全（read_failed / unscanned）最前，其次待核查异常，其次其余，最后按 path + id 稳定分页 (L01)
    _status_rank = {
        "read_failed": 0,
        "unscanned": 1,
        "nested_same_id": 2,
        "attachment_shell": 3,
        "season_attachment_only": 4,
        "empty_dir": 5,
        "category_container": 6,
        "managed": 7,
        "deleted_verified": 8,
    }
    if sort_by == "name":
        all_ledger_items.sort(key=lambda x: (str(x["name"]).lower(), str(x["path"]), str(x["id"])))
    elif sort_by == "checked_at":
        all_ledger_items.sort(key=lambda x: (str(x["checked_at"] or ""), str(x["path"]), str(x["id"])), reverse=True)
    else:
        all_ledger_items.sort(key=lambda x: (_status_rank.get(x["ledger_status"], 9), str(x["path"]), str(x["id"])))

    # 目录筛选 + 搜索 + 分页
    fs = str(filter_status or "").strip()
    filtered_items = all_ledger_items
    if fs and fs != "all":
        if fs == "actionable":
            filtered_items = [x for x in filtered_items if x["ledger_status"] in _ACTIONABLE_LEDGER_STATUSES]
        elif fs == "incomplete":
            filtered_items = [x for x in filtered_items if x["ledger_status"] in _INCOMPLETE_LEDGER_STATUSES]
        else:
            filtered_items = [x for x in filtered_items if x["ledger_status"] == fs]
    am = str(archive_match or "").strip()
    if am == "matched":
        filtered_items = [x for x in filtered_items if x["archive_matched"]]
    elif am == "unmatched":
        filtered_items = [x for x in filtered_items if not x["archive_matched"]]
    kw = str(search or "").strip().lower()
    if kw:
        filtered_items = [
            x for x in filtered_items
            if kw in str(x["name"]).lower()
            or kw in str(x["path"]).lower()
            or kw in str(x["tmdb_id"]).lower()
            or kw in str(x["scope_root"]).lower()
        ]

    items_total = len(all_ledger_items)
    filtered_total = len(filtered_items)
    eff_offset = max(0, int(offset or 0))
    eff_limit = max(0, int(limit or 0))
    if eff_limit > 0:
        ledger_items = filtered_items[eff_offset : eff_offset + eff_limit]
        has_more = (eff_offset + len(ledger_items)) < filtered_total
    else:
        ledger_items = filtered_items[eff_offset:] if eff_offset else filtered_items
        has_more = False

    # 校验回执原任务是否存在，补充事件流水与当前账本状态 (P07)
    origin_tids = {a.origin_task_id for a in audits if a.origin_task_id}
    existing_task_ids: set[str] = set()
    if origin_tids:
        existing_task_ids = set(
            (await db.scalars(select(Task.id).where(Task.id.in_(list(origin_tids))))).all()
        )
    pending_audit_paths: set[str] = set()
    if pending_root_audit_count > 0:
        pending_audit_paths = {
            normalize_dir_path(p)
            for p in (await db.scalars(audit_stmt.with_only_columns(DirectoryCleanupAudit.source_show_path).where(pending))).all()
            if p
        }

    audit_items = []
    for a in audits:
        det_a = json.loads(a.detail_json or "{}")
        if not isinstance(det_a, dict):
            det_a = {}
        ev_list = [e for e in (det_a.get("events") or []) if isinstance(e, dict)] if isinstance(det_a.get("events"), list) else []
        norm_sp = normalize_dir_path(a.source_show_path)
        cur_led = current_status_by_path.get(norm_sp)
        audit_items.append(
            {
                "id": a.id,
                "source_show_path": a.source_show_path,
                "source_scope_root": a.source_scope_root,
                "show_name": a.show_name,
                "tmdb_id": a.tmdb_id or "",
                "action": a.action,
                "season_state": a.season_state,
                "root_state": a.root_state,
                "archive_target_path": a.archive_target_path,
                "associated_seasons": json.loads(a.associated_seasons_json or "[]"),
                "detail": det_a,
                "origin_task_id": a.origin_task_id,
                "origin_task_exists": bool(a.origin_task_id and a.origin_task_id in existing_task_ids),
                "history_mode": "timeline" if ev_list else "latest_only",
                "events": ev_list,
                "current_ledger_status": cur_led["ledger_status"] if cur_led else "",
                "current_path_checked_at": cur_led["checked_at"] if cur_led else None,
                "last_verified_at": _utc_iso(a.last_verified_at),
            }
        )

    actionable_count = (
        counts["attachment_shell_count"]
        + counts["nested_same_id_count"]
        + counts["season_attachment_only_count"]
        + counts["empty_dir_count"]
        + counts["read_failed_count"]
        + counts["unscanned_count"]
    )
    dedup_actionable_count = len(actionable_dir_paths | pending_audit_paths)
    ver_src = f"{norm_scope}|{items_total}|{latest_checked}|{audit_total}|{pending_root_audit_count}|{counts['deleted_verified_count']}"
    snapshot_version = hashlib.sha1(ver_src.encode("utf-8")).hexdigest()[:12]

    # 任务入口专属：对照任务保存摘要与当前独立账本差异 (L02)
    task_context: dict[str, Any] | None = None
    task_ledger_diff: dict[str, Any] | None = None
    if task_id:
        t_obj = await db.get(Task, task_id)
        if t_obj is not None:
            t_sum = {}
            try:
                t_sum = json.loads(t_obj.summary_json or "{}") if t_obj.summary_json else {}
            except Exception:
                t_sum = {}
            if not isinstance(t_sum, dict):
                t_sum = {}
            t_updated_iso = _utc_iso(t_obj.updated_at)
            snap_dirs = int(t_sum.get("top_level_dir_count") or t_sum.get("source_dir_count") or 0)
            snap_seasons = int(t_sum.get("physical_season_dir_count") or 0)
            snap_files = int(t_sum.get("total_file_count") or 0)
            snap_videos = int(t_sum.get("video_file_count") or 0)
            dir_delta = counts["top_level_dir_count"] - snap_dirs
            season_delta = counts["physical_season_dir_count"] - snap_seasons
            file_delta = counts["total_file_count"] - snap_files
            video_delta = counts["video_file_count"] - snap_videos

            diff_groups: dict[str, list[dict[str, Any]]] = {
                "added": [],
                "removed": [],
                "renamed": [],
                "changed": [],
                "read_failed": [],
            }
            t_cut = t_obj.updated_at
            for dr in all_scope_deleted_rows:
                dd = json.loads(dr.detail_json or "{}")
                if not isinstance(dd, dict):
                    dd = {}
                is_after = bool(t_cut and dr.updated_at and dr.updated_at >= t_cut) or dd.get("diff_status") in ("removed", "renamed_from")
                if not is_after:
                    continue
                prev_c = dd.get("prev_counts") or {
                    "physical_season_count": int(dr.physical_season_count or 0),
                    "video_file_count": int(dr.video_file_count or 0),
                    "total_file_count": int(dr.total_file_count or 0),
                }
                changed_ts = dd.get("changed_at") or _utc_iso(dr.updated_at or dr.checked_at)
                entry_info = {
                    "path": dr.dir_path,
                    "name": dr.dir_name,
                    "prev_status": dd.get("prev_status") or "",
                    "curr_status": "deleted_verified",
                    "current_status": "deleted_verified",
                    "changed_at": changed_ts,
                    "updated_at": changed_ts,
                    "prev_counts": prev_c,
                    "prev_season_count": int(prev_c.get("physical_season_count") or prev_c.get("season_count") or 0),
                    "prev_file_count": int(prev_c.get("total_file_count") or prev_c.get("file_count") or 0),
                    "prev_video_count": int(prev_c.get("video_file_count") or prev_c.get("video_count") or 0),
                    "renamed_to": dd.get("renamed_to") or "",
                }
                if dd.get("diff_status") == "renamed_from":
                    diff_groups["renamed"].append(entry_info)
                else:
                    diff_groups["removed"].append(entry_info)
            for item in all_ledger_items:
                if item["ledger_status"] == "read_failed":
                    diff_groups["read_failed"].append({
                        "path": item["path"],
                        "name": item["name"],
                        "error": item["error"],
                        "checked_at": item["checked_at"],
                    })
                elif item["diff_status"] == "added":
                    diff_groups["added"].append({"path": item["path"], "name": item["name"], "checked_at": item["checked_at"]})
                elif item["diff_status"] == "changed":
                    diff_groups["changed"].append({"path": item["path"], "name": item["name"], "curr_status": item["ledger_status"], "checked_at": item["checked_at"]})

            has_any_diff = any(v != 0 for v in (dir_delta, season_delta, file_delta, video_delta))
            has_detailed = any(len(v) > 0 for v in diff_groups.values())
            task_context = {
                "task_id": t_obj.id,
                "task_name": t_obj.name,
                "task_source_path": t_obj.source_path,
                "task_status": t_obj.status,
                "task_updated_at": t_updated_iso,
                "work_season_count": int(t_sum.get("total_seasons") or 0),
                "summary_snapshot": {
                    "top_level_dir_count": snap_dirs,
                    "physical_season_dir_count": snap_seasons,
                    "total_file_count": snap_files,
                    "video_file_count": snap_videos,
                    "source_dir_count": int(t_sum.get("source_dir_count") or 0),
                },
            }
            task_ledger_diff = {
                "has_diff": has_any_diff,
                "task_dir_count": snap_dirs,
                "ledger_dir_count": counts["top_level_dir_count"],
                "task_season_dir_count": snap_seasons,
                "ledger_season_dir_count": counts["physical_season_dir_count"],
                "task_file_count": snap_files,
                "ledger_file_count": counts["total_file_count"],
                "task_video_count": snap_videos,
                "ledger_video_count": counts["video_file_count"],
                "dir_delta": dir_delta,
                "season_dir_delta": season_delta,
                "file_delta": file_delta,
                "video_delta": video_delta,
                "has_detailed_history": has_detailed,
                "no_detail_note": "" if (has_detailed or not has_any_diff) else "旧明细未保存，仅展示汇总差额，不可据此倒推逐项变化。",
                "groups": diff_groups,
                "summary_text": (
                    f"账本现存 {counts['top_level_dir_count']} 个目录，比任务摘要"
                    + (f"少 {abs(dir_delta)} 个" if dir_delta < 0 else (f"多 {dir_delta} 个" if dir_delta > 0 else "一致"))
                    + ("，视频数未变" if video_delta == 0 else f"，视频 {video_delta:+d}")
                ),
            }

    return {
        "scope_root": norm_scope,
        "source_root": norm_configured_root,
        "snapshot_version": snapshot_version,
        "checked_at": latest_checked,
        "latest_checked_at": latest_checked,
        "oldest_checked_at": oldest_checked,
        "ledger_verified_empty": ledger_verified_empty,
        "items_total": items_total,
        "filtered_total": filtered_total,
        "offset": eff_offset,
        "limit": eff_limit,
        "has_more": has_more,
        "audit_total": audit_total,
        "audit_counts": audit_counts,
        "audit_offset": eff_audit_offset,
        "audit_limit": eff_audit_limit,
        "counts": counts,
        "actionable_count": actionable_count,
        "incomplete_count": counts["incomplete_count"],
        "pending_root_audit_count": int(pending_root_audit_count or 0),
        "dedup_actionable_count": dedup_actionable_count,
        "total_actionable_count": actionable_count + int(pending_root_audit_count or 0),
        "available_scopes": available_scopes,
        "task_context": task_context,
        "task_ledger_diff": task_ledger_diff,
        "items": ledger_items,
        "audits": audit_items,
    }


async def refresh_live_directory_ledger(
    db: AsyncSession,
    *,
    scope_root: str,
    task_id: str | None = None,
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """直接强读 CD2 实时盘点指定分类根下的顶层物理目录（不依赖旧缓存或五模块季记录，R5 / A10 / A11）."""
    from app.core.inspector import _discover_shows, _parse_season_number

    norm_scope = normalize_dir_path(scope_root)
    settings = get_settings()
    norm_source_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    norm_archive_root = (
        normalize_dir_path(settings.archive_root) if settings.archive_root else ""
    )
    if not norm_scope or (
        norm_source_root
        and norm_scope != norm_source_root
        and not norm_scope.startswith(norm_source_root + "/")
    ):
        raise ValueError("盘点路径必须位于受控源目录范围内")

    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    show_list: list[dict[str, Any]] = []
    scan_stats: dict[str, Any] = {"skipped_empty_dirs": 0}
    dir_states: dict[str, dict[str, Any]] = {}
    failed_dirs: list[dict[str, Any]] = []

    try:
        await _discover_shows(
            cd2,
            norm_scope,
            show_list,
            max_depth=4,
            is_root=True,
            scan_stats=scan_stats,
            dir_states=dir_states,
            failed_dirs_out=failed_dirs,
            force_refresh=True,
        )
        # 对每个发现的剧根补充读取物理季目录内的文件数与视频数，确保统计与实盘完全一致
        arc_cat_cache: dict[str, list[dict[str, Any]]] = {}
        pseudo_seasons: list[dict[str, Any]] = []
        for s_item in show_list:
            s_path = normalize_dir_path(s_item["path"])
            entries = s_item.get("entries") or []
            for ent in entries:
                if ent.get("isDirectory") and _parse_season_number(str(ent.get("name") or "")) is not None:
                    sp_dir = normalize_dir_path(ent["path"])
                    try:
                        s_files = await cd2.list_files(sp_dir, force_refresh=True)
                        dir_states[sp_dir] = {
                            "path": sp_dir,
                            "name": ent.get("name") or posixpath.basename(sp_dir),
                            "state": "verified_non_empty" if s_files else "verified_empty",
                            "ledger_kind": "season_dir",
                            "file_count": sum(1 for x in s_files if not x.get("isDirectory")),
                            "video_count": sum(
                                1
                                for x in s_files
                                if not x.get("isDirectory") and is_video_file(x.get("name", ""))
                            ),
                        }
                    except Exception as s_err:
                        dir_states[sp_dir] = {
                            "path": sp_dir,
                            "name": ent.get("name") or posixpath.basename(sp_dir),
                            "state": "read_failed",
                            "error": str(s_err),
                        }
                        failed_dirs.append({"path": sp_dir, "name": ent.get("name") or "", "error": str(s_err)})

            # 若属于无季外壳或嵌套无视频目录，轻量核查同分类归档剧根是否存在视频
            nested_h = s_item.get("nested_hierarchy") or {}
            top_sp = normalize_dir_path(nested_h.get("outer_show_path") or s_path)
            if (s_item.get("is_shell_show_dir") or nested_h) and norm_archive_root and norm_source_root:
                if top_sp.startswith(norm_source_root + "/"):
                    exp_arc_show = norm_archive_root + top_sp[len(norm_source_root) :]
                    arc_cat = posixpath.dirname(exp_arc_show)
                    if arc_cat not in arc_cat_cache:
                        try:
                            arc_cat_cache[arc_cat] = await cd2.list_files(arc_cat, force_refresh=True)
                        except Exception:
                            arc_cat_cache[arc_cat] = []
                    tid_top = extract_dir_tmdb_id(posixpath.basename(top_sp))
                    matched_arc = next(
                        (
                            normalize_dir_path(ad["path"])
                            for ad in arc_cat_cache[arc_cat]
                            if ad.get("isDirectory")
                            and (
                                normalize_dir_path(ad["path"]) == exp_arc_show
                                or (tid_top and extract_dir_tmdb_id(str(ad.get("name") or "")) == tid_top)
                            )
                        ),
                        "",
                    )
                    if matched_arc:
                        try:
                            arc_children = await cd2.list_files(matched_arc, force_refresh=True)
                            has_arc_vid = False
                            for ac in arc_children:
                                if ac.get("isDirectory") and _parse_season_number(str(ac.get("name") or "")) is not None:
                                    ac_files = await cd2.list_files(ac["path"], force_refresh=True)
                                    if any(
                                        not xf.get("isDirectory")
                                        and is_video_file(xf.get("name", ""))
                                        and int(xf.get("size") or 0) > 0
                                        for xf in ac_files
                                    ):
                                        has_arc_vid = True
                                        break
                            if has_arc_vid:
                                pseudo_seasons.append(
                                    {
                                        "show_path": top_sp,
                                        "tmdb_id": tid_top,
                                        "status": "already_archived",
                                        "archive_target_path": f"{matched_arc}/Season 1",
                                    }
                                )
                        except Exception:
                            pass
    finally:
        if owns_cd2:
            await cd2.close()

    checked_iso = datetime.now(timezone.utc).isoformat()
    ledger = build_top_level_ledger_from_inspection(
        source_path=norm_scope,
        scan_stats=scan_stats,
        directory_states=dir_states,
        seasons=pseudo_seasons,
        failed_directories=failed_dirs,
        checked_at=checked_iso,
    )
    diffs = await sync_source_directory_ledger(
        db,
        scope_root=norm_scope,
        ledger_payload=ledger,
        origin_task_id=task_id,
        is_partial_scan=False,
    )
    await db.commit()
    full_view = await query_directory_ledger_and_audits(db, scope_root=norm_scope)
    full_view["root_read_failed"] = ledger["root_read_failed"]
    full_view["ok"] = not failed_dirs
    full_view["failed_directory_count"] = len(failed_dirs)
    full_view["last_attempt_at"] = checked_iso
    full_view["diffs"] = diffs
    full_view["discovered_show_root_count"] = len(show_list)
    return full_view


async def inspect_orphan_directory_groups(db: AsyncSession) -> dict[str, Any]:
    """只读核查归属已不存在任务的存量孤儿 DirectoryGroup 记录，输出引用关系与可回滚整理方案 (P2.2)."""
    task_ids = set((await db.scalars(select(Task.id))).all())
    all_groups = list((await db.scalars(select(DirectoryGroup))).all())
    orphans = [g for g in all_groups if g.task_id not in task_ids]

    by_origin_task: dict[str, int] = {}
    sample_items: list[dict[str, Any]] = []
    for g in orphans:
        tid_key = str(g.task_id or "_null_")
        by_origin_task[tid_key] = by_origin_task.get(tid_key, 0) + 1
        if len(sample_items) < 25:
            sample_items.append(
                {
                    "id": g.id,
                    "orphan_task_id": g.task_id,
                    "category_key": g.category_key,
                    "tmdb_id": g.tmdb_id,
                    "status": g.status,
                    "confirmed_target_path": g.confirmed_target_path or "",
                }
            )

    return {
        "active_task_count": len(task_ids),
        "total_directory_groups": len(all_groups),
        "orphan_directory_group_count": len(orphans),
        "by_deleted_task_id": by_origin_task,
        "samples": sample_items,
        "read_only_verified": True,
        "rollback_safe_plan": {
            "policy": "只读诊断不自动删除；清理前须先备份 mediaflow.db 或将孤儿记录导出至 JSON 归档快照",
            "confirmed_preservation_note": "若孤儿组含 status='confirmed' 的人工目标确认，可先迁移至全局偏好后再清理孤儿行",
        },
    }


async def refresh_all_known_directory_ledgers(
    db: AsyncSession,
    *,
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """逐个强读刷新所有已登记的子分类实盘账本，避免直接全盘扫描总根导致超时或仅出现分类容器。"""
    settings = get_settings()
    norm_source_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    rows = list((await db.scalars(select(SourceDirectoryLedger.scope_root).distinct())).all())
    scopes = sorted(
        {
            normalize_dir_path(s)
            for s in rows
            if s and normalize_dir_path(s) != norm_source_root
        }
    )
    if not scopes:
        raise ValueError("尚未登记具体分类盘点范围，请先输入具体分类目录（如 /115/Library_incs/nas/电视剧/综艺）进行盘点")

    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    refreshed: list[dict[str, Any]] = []
    try:
        for sc in scopes:
            try:
                res = await refresh_live_directory_ledger(db, scope_root=sc, cd2_client=cd2)
                refreshed.append(
                    {
                        "scope_root": sc,
                        "ok": res.get("ok", True),
                        "root_read_failed": res.get("root_read_failed", False),
                        "failed_directory_count": res.get("failed_directory_count", 0),
                        "top_level_dir_count": int((res.get("counts") or {}).get("top_level_dir_count") or 0),
                        "actionable_count": int(res.get("actionable_count") or 0),
                    }
                )
            except Exception as exc:
                refreshed.append({"scope_root": sc, "ok": False, "error": str(exc)})
    finally:
        if owns_cd2:
            await cd2.close()

    full_view = await query_directory_ledger_and_audits(db, scope_root="")
    full_view["ok"] = all(r["ok"] for r in refreshed)
    full_view["refreshed_scopes"] = refreshed
    return full_view


def _validate_managed_show_dir_path(dir_path: str) -> str:
    """校验目录必须位于受控源根之下且至少下钻 2 级（禁止操作总根与一级大分类目录）。"""
    norm_path = normalize_dir_path(dir_path)
    settings = get_settings()
    norm_source_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    if not norm_source_root or not norm_path:
        raise ValueError("请配置受控源目录并指定具体目录")
    if norm_source_root:
        if norm_path == norm_source_root or not norm_path.startswith(norm_source_root + "/"):
            raise ValueError(f"目录不在受控源目录范围内：{norm_path}")
        rel_parts = [p for p in norm_path[len(norm_source_root) :].strip("/").split("/") if p]
        if len(rel_parts) < 2:
            raise ValueError(f"安全保护：禁止直接操作总根或一级分类目录（{norm_path}）")
    return norm_path


async def _find_archive_peer_summary(
    cd2: CloudDrive2Client,
    show_path: str,
) -> dict[str, Any]:
    """轻量只读核查同分类归档库是否存在该剧集目录及视频数（不写盘）。"""
    from app.core.inspector import _parse_season_number

    settings = get_settings()
    norm_src = normalize_dir_path(settings.source_root) if settings.source_root else ""
    norm_arc = normalize_dir_path(settings.archive_root) if settings.archive_root else ""
    if not norm_src or not norm_arc or not show_path.startswith(norm_src + "/"):
        return {"matched": False, "archive_show_path": "", "video_count": 0}

    exp_arc = norm_arc + show_path[len(norm_src) :]
    arc_parent = posixpath.dirname(exp_arc)
    tid = extract_dir_tmdb_id(posixpath.basename(show_path))
    try:
        peers = await cd2.list_files(arc_parent, force_refresh=False)
    except Exception:
        return {"matched": False, "archive_show_path": "", "video_count": 0}

    matched_arc = next(
        (
            normalize_dir_path(ad["path"])
            for ad in peers
            if ad.get("isDirectory")
            and (
                normalize_dir_path(ad["path"]) == exp_arc
                or (tid and extract_dir_tmdb_id(str(ad.get("name") or "")) == tid)
            )
        ),
        "",
    )
    if not matched_arc:
        return {"matched": False, "archive_show_path": "", "video_count": 0}

    vid_cnt = 0
    try:
        arc_children = await cd2.list_files(matched_arc, force_refresh=False)
        for ac in arc_children:
            if not ac.get("isDirectory") and is_video_file(str(ac.get("name") or "")):
                vid_cnt += 1
            elif ac.get("isDirectory") and _parse_season_number(str(ac.get("name") or "")) is not None:
                ac_files = await cd2.list_files(ac["path"], force_refresh=False)
                vid_cnt += sum(
                    1
                    for xf in ac_files
                    if not xf.get("isDirectory")
                    and is_video_file(str(xf.get("name") or ""))
                    and int(xf.get("size") or 0) > 0
                )
    except Exception:
        pass
    return {"matched": True, "archive_show_path": matched_arc, "path": matched_arc, "video_count": vid_cnt}


async def inspect_directory_contents(
    *,
    dir_path: str,
    child_offset: int = 0,
    child_limit: int = 80,
    subdir_path: str = "",
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """实时只读透视单个实盘目录及其直接子目录内的完整文件构成：先全量计数再分页，绝不截断漏算视频 (L04/L05)."""
    norm_path = _validate_managed_show_dir_path(dir_path)
    norm_sub = normalize_dir_path(subdir_path) if subdir_path else ""
    eff_offset = max(0, int(child_offset or 0))
    eff_limit = max(1, min(int(child_limit or 80), 500))
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    inspected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        root_entries = checked_listing(
            await cd2.list_files(norm_path, force_refresh=True), norm_path
        )
        entries_out: list[dict[str, Any]] = []
        video_count = 0
        subtitle_count = 0
        scrape_count = 0
        temp_dl_count = 0
        other_file_count = 0
        subdir_count = 0
        failed_subdirs: list[dict[str, str]] = []
        deeper_uninspected_dirs: list[str] = []

        def _classify_kind(fname: str) -> str:
            if _is_active_download_temp_file(fname):
                return "active_download"
            if is_video_file(fname):
                return "video"
            if is_subtitle_file(fname):
                return "subtitle"
            if _is_deletable_shell_file(fname):
                return "scrape_asset"
            return "other"

        def _tally_global(kind: str) -> None:
            nonlocal video_count, subtitle_count, scrape_count, temp_dl_count, other_file_count
            if kind == "active_download":
                temp_dl_count += 1
            elif kind == "video":
                video_count += 1
            elif kind == "subtitle":
                subtitle_count += 1
            elif kind == "scrape_asset":
                scrape_count += 1
            else:
                other_file_count += 1

        for ent in root_entries:
            name = str(ent.get("name") or "")
            epath = normalize_dir_path(ent.get("path") or f"{norm_path}/{name}")
            if ent.get("isDirectory"):
                subdir_count += 1
                sub_all_out: list[dict[str, Any]] = []
                sub_counts = {
                    "video": 0,
                    "subtitle": 0,
                    "scrape_asset": 0,
                    "active_download": 0,
                    "other": 0,
                    "dir": 0,
                }
                sub_error = ""
                try:
                    sub_raw = checked_listing(
                        await cd2.list_files(epath, force_refresh=True), epath
                    )
                    # 必须完整遍历分类所有条目后再做分页，绝不可切片 [:80] 导致漏算第 81+ 项的视频 (L04)
                    for se in sub_raw:
                        sname = str(se.get("name") or "")
                        sepath = normalize_dir_path(se.get("path") or f"{epath}/{sname}")
                        if se.get("isDirectory"):
                            sub_counts["dir"] += 1
                            deeper_uninspected_dirs.append(sepath)
                            sub_all_out.append(
                                {
                                    "name": sname,
                                    "rel_path": f"{name}/{sname}",
                                    "path": sepath,
                                    "is_dir": True,
                                    "kind": "dir",
                                    "size": 0,
                                }
                            )
                        else:
                            k = _classify_kind(sname)
                            _tally_global(k)
                            sub_counts[k] += 1
                            sub_all_out.append(
                                {
                                    "name": sname,
                                    "rel_path": f"{name}/{sname}",
                                    "path": sepath,
                                    "is_dir": False,
                                    "kind": k,
                                    "size": int(se.get("size") or 0),
                                }
                            )
                except Exception as exc:
                    sub_error = str(exc) or type(exc).__name__
                    failed_subdirs.append({"path": epath, "name": name, "error": sub_error})

                total_kids = len(sub_all_out)
                # 若调用方请求特定子目录翻页，则对该子目录使用传入偏移；否则从 0 取前 eff_limit 项（绝不把省略文案塞进 children）
                use_offset = eff_offset if (norm_sub and norm_sub == epath) else 0
                page_kids = sub_all_out[use_offset : use_offset + eff_limit]
                sub_file_total = (
                    sub_counts["video"]
                    + sub_counts["subtitle"]
                    + sub_counts["scrape_asset"]
                    + sub_counts["active_download"]
                    + sub_counts["other"]
                )
                sub_completeness = (
                    "partial_error"
                    if sub_error
                    else ("deeper_uninspected" if sub_counts["dir"] > 0 else "complete")
                )
                entries_out.append(
                    {
                        "name": name,
                        "rel_path": name,
                        "path": epath,
                        "is_dir": True,
                        "kind": "dir",
                        "child_count": total_kids,
                        "total_child_count": total_kids,
                        "total_children": total_kids,
                        "has_deeper_subdirs": sub_counts["dir"] > 0,
                        "file_count": sub_file_total,
                        "subdir_count": sub_counts["dir"],
                        "video_count": sub_counts["video"],
                        "subtitle_count": sub_counts["subtitle"],
                        "scrape_asset_count": sub_counts["scrape_asset"],
                        "active_download_count": sub_counts["active_download"],
                        "other_file_count": sub_counts["other"],
                        "returned_count": len(page_kids),
                        "child_offset": use_offset,
                        "child_limit": eff_limit,
                        "has_more": (use_offset + len(page_kids)) < total_kids,
                        "has_nested_subdirs": sub_counts["dir"] > 0,
                        "is_empty_dir": (not sub_error) and total_kids == 0,
                        "completeness": sub_completeness,
                        "children": page_kids,
                        "error": sub_error,
                    }
                )
            else:
                k = _classify_kind(name)
                _tally_global(k)
                entries_out.append(
                    {
                        "name": name,
                        "rel_path": name,
                        "path": epath,
                        "is_dir": False,
                        "kind": k,
                        "size": int(ent.get("size") or 0),
                    }
                )

        archive_peer = await _find_archive_peer_summary(cd2, norm_path)
    finally:
        if owns_cd2:
            await cd2.close()

    has_read_errors = len(failed_subdirs) > 0
    deeper_uninspected = len(deeper_uninspected_dirs) > 0
    completeness = (
        "partial_error"
        if has_read_errors
        else ("deeper_uninspected" if deeper_uninspected else "complete")
    )
    total_files = video_count + subtitle_count + scrape_count + temp_dl_count + other_file_count
    return {
        "ok": not has_read_errors,
        "read_complete": not has_read_errors and not deeper_uninspected,
        "completeness": completeness,
        "has_read_errors": has_read_errors,
        "failed_subdir_count": len(failed_subdirs),
        "failed_subdirs": failed_subdirs,
        "deeper_uninspected": deeper_uninspected,
        "deeper_uninspected_dirs": deeper_uninspected_dirs[:20],
        "scope_note": "本次查看作品目录及其直接子目录（更深层级需单独展开，清理预览将重新全树复核）",
        "inspected_at": inspected_at,
        "path": norm_path,
        "summary": {
            "subdir_count": subdir_count,
            "video_count": video_count,
            "subtitle_count": subtitle_count,
            "scrape_asset_count": scrape_count,
            "active_download_count": temp_dl_count,
            "other_file_count": other_file_count,
            "total_file_count": total_files,
            "total_files": total_files,
            "failed_subdir_count": len(failed_subdirs),
        },
        "archive_peer": archive_peer,
        "entries": entries_out,
    }


async def build_empty_shell_cleanup_preview(
    db: AsyncSession,
    *,
    paths: list[str],
    scope_root: str = "",
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """为纯空目录 / 无视频残壳（含 season_attachment_only、empty_dir、未匹配归档外壳）生成零视频硬保护两阶段清理预览。"""
    unique_paths: list[str] = []
    seen_p: set[str] = set()
    for raw_p in paths or []:
        np = normalize_dir_path(raw_p)
        if np and np not in seen_p:
            seen_p.add(np)
            unique_paths.append(np)
    if not unique_paths:
        raise ValueError("请先选择至少一个需要预览清理的空目录或残壳路径")

    norm_scope = normalize_dir_path(scope_root) if scope_root else ""
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    preview_items: list[dict[str, Any]] = []
    executable_paths: list[str] = []
    blocked_paths: list[str] = []
    read_failed_paths: list[str] = []
    estimated_bytes = 0
    total_file_count = 0

    try:
        for top_path in unique_paths:
            item_plan: dict[str, Any] = {
                "path": top_path,
                "name": posixpath.basename(top_path),
                "tmdb_id": extract_dir_tmdb_id(posixpath.basename(top_path)) or "",
                "executable": False,
                "status_kind": "blocked",
                "read_failed": False,
                "block_reason": "",
                "all_block_reasons": [],
                "shell_kind": "pure_empty",
                "files_to_delete": [],
                "total_bytes": 0,
                "estimated_bytes": 0,
                "dirs_inner_to_outer": [],
                "archive_peer": {"matched": False, "archive_show_path": "", "path": "", "video_count": 0},
            }
            if norm_scope and top_path != norm_scope and not top_path.startswith(norm_scope + "/"):
                msg_sc = f"目录超出当前已应用范围 ({norm_scope})，已拒绝纳入清理"
                item_plan["block_reason"] = msg_sc
                item_plan["all_block_reasons"] = [msg_sc]
                blocked_paths.append(top_path)
                preview_items.append(item_plan)
                continue
            try:
                _validate_managed_show_dir_path(top_path)
            except ValueError as val_err:
                item_plan["block_reason"] = str(val_err)
                item_plan["all_block_reasons"] = [str(val_err)]
                blocked_paths.append(top_path)
                preview_items.append(item_plan)
                continue

            # 深度受限遍历（最多 3 层），确保全树零视频、零字幕、零活跃下载临时文件、零未知文件
            dirs_inner_to_outer: list[str] = []
            files_to_delete: list[dict[str, Any]] = []
            blocking_reasons: list[str] = []
            saw_read_error = False

            async def _walk(cur_dir: str, depth: int) -> None:
                nonlocal saw_read_error
                if depth > 3:
                    blocking_reasons.append(f"目录层级过深（>3层），受保护不自动清理：{cur_dir}")
                    return
                try:
                    entries = checked_listing(
                        await cd2.list_files(cur_dir, force_refresh=True), cur_dir
                    )
                except Exception as exc:
                    saw_read_error = True
                    blocking_reasons.append(f"读取目录失败 ({cur_dir}): {exc}")
                    return
                for ent in entries:
                    ename = str(ent.get("name") or "")
                    epath = normalize_dir_path(ent.get("path") or f"{cur_dir}/{ename}")
                    if ent.get("isDirectory"):
                        await _walk(epath, depth + 1)
                    else:
                        if _is_active_download_temp_file(ename):
                            blocking_reasons.append(f"存在活跃下载临时文件：{epath}")
                        elif is_video_file(ename):
                            blocking_reasons.append(f"存在视频文件，严禁按残壳清理：{epath}")
                        elif is_subtitle_file(ename):
                            blocking_reasons.append(f"存在外挂字幕文件，受保护不清理：{epath}")
                        elif not _is_deletable_shell_file(ename):
                            blocking_reasons.append(f"存在未知非刮削文件，受保护不清理：{ename}")
                        else:
                            files_to_delete.append(
                                {
                                    "path": epath,
                                    "name": ename,
                                    "id": str(ent.get("id") or ""),
                                    "modified": str(ent.get("modified") or ""),
                                    "rel_path": epath[len(top_path) :].lstrip("/") or ename,
                                    "size": int(ent.get("size") or 0),
                                }
                            )
                dirs_inner_to_outer.append(cur_dir)

            await _walk(top_path, 0)
            item_plan["archive_peer"] = await _find_archive_peer_summary(cd2, top_path)
            item_plan["files_to_delete"] = files_to_delete
            item_plan["total_bytes"] = sum(int(f.get("size") or 0) for f in files_to_delete)
            item_plan["estimated_bytes"] = item_plan["total_bytes"]
            item_plan["dirs_inner_to_outer"] = dirs_inner_to_outer
            item_plan["shell_kind"] = "pure_empty" if not files_to_delete else "scrape_only_shell"

            if blocking_reasons:
                dedup_reasons = list(dict.fromkeys(blocking_reasons))
                item_plan["block_reason"] = dedup_reasons[0]
                item_plan["all_block_reasons"] = dedup_reasons
                item_plan["read_failed"] = saw_read_error
                item_plan["status_kind"] = "read_failed" if saw_read_error else "blocked"
                blocked_paths.append(top_path)
                if saw_read_error:
                    read_failed_paths.append(top_path)
            else:
                item_plan["executable"] = True
                item_plan["status_kind"] = "executable"
                executable_paths.append(top_path)
                estimated_bytes += item_plan["total_bytes"]
                total_file_count += len(files_to_delete)
            preview_items.append(item_plan)
    finally:
        if owns_cd2:
            await cd2.close()

    plan_id = ""
    if executable_paths:
        plan_id = media_plans.new_plan_id()
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "scope_root": norm_scope,
            "items_by_path": {
                it["path"]: it for it in preview_items if it["executable"]
            },
        }
        await media_plans.save_plans(db, "empty_shell_cleanup", [(plan_id, None, payload)])
        await db.commit()

    protected_cnt = len(blocked_paths) - len(read_failed_paths)
    return {
        "ok": len(executable_paths) > 0,
        "plan_type": "empty_shell_cleanup",
        "scope_root": norm_scope,
        "message": (
            f"已选 {len(unique_paths)} 个目录：可执行 {len(executable_paths)} 个，受保护 {protected_cnt} 个"
            + (f"，读取失败 {len(read_failed_paths)} 个" if read_failed_paths else "")
        ),
        "plan_id": plan_id,
        "selected_count": len(unique_paths),
        "executable_count": len(executable_paths),
        "blocked_count": len(blocked_paths),
        "protected_count": protected_cnt,
        "read_failed_count": len(read_failed_paths),
        "total_file_count": total_file_count,
        "estimated_bytes": estimated_bytes,
        "items": preview_items,
    }


async def execute_empty_shell_cleanup_plan(
    db: AsyncSession,
    *,
    plan_id: str,
    selected_paths: list[str] | None = None,
    scope_root: str = "",
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """按预览令牌执行零视频空壳/纯空目录的由内到外安全清理，并更新实盘账本与审计回执。"""
    saved = await media_plans.load_plan(db, plan_id, "empty_shell_cleanup")
    if not saved or not isinstance(saved.get("items_by_path"), dict):
        return {
            "ok": False,
            "message": "空壳清理预览计划无效或已过期，请重新生成预览",
            "results": [],
        }

    items_by_path: dict[str, dict[str, Any]] = saved["items_by_path"]
    if selected_paths is not None:
        target_paths = [normalize_dir_path(p) for p in selected_paths if p]
        if not target_paths:
            return {
                "ok": False,
                "message": "未选择任何可执行清理目录，未执行清理",
                "results": [],
            }
    else:
        target_paths = list(items_by_path.keys())
    if not target_paths or not (set(target_paths) <= set(items_by_path.keys())):
        return {
            "ok": False,
            "message": "所选路径超出预览计划范围，请重新预览",
            "results": [],
        }
    req_scope = normalize_dir_path(scope_root) if scope_root else ""
    saved_scope = normalize_dir_path(saved.get("scope_root") or "")
    eff_scope = req_scope or saved_scope
    if eff_scope:
        for tp in target_paths:
            if tp != eff_scope and not tp.startswith(eff_scope + "/"):
                return {
                    "ok": False,
                    "message": "所选路径超出已锁定范围，已拒绝执行，请重新预览",
                    "results": [],
                }

    settings = get_settings()
    norm_source_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    results: list[dict[str, Any]] = []
    cleaned_count = 0
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    try:
        target_paths = list(dict.fromkeys(target_paths))
        try:
            for path in target_paths:
                _validate_managed_show_dir_path(path)
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "results": []}
        if not await media_plans.claim_cleanup(db, plan_id, "empty_shell_cleanup"):
            return {"ok": False, "message": "计划已认领或过期，请核对最新回执", "results": []}
        for top_path in target_paths:
            plan_item = items_by_path[top_path]
            dirs_inner_to_outer: list[str] = list(plan_item.get("dirs_inner_to_outer") or [top_path])
            expected_dirs = set(dirs_inner_to_outer)
            expected_files = {f["path"]: f for f in plan_item.get("files_to_delete", [])}

            # 1. 执行前强读所有层复查，防止并发新写入视频/字幕/下载临时文件/新子目录
            drift_reason = ""
            live_files_by_dir: dict[str, list[dict[str, Any]]] = {}
            for d_path in dirs_inner_to_outer:
                try:
                    live_entries = checked_listing(
                        await cd2.list_files(d_path, force_refresh=True), d_path
                    )
                except Exception as exc:
                    drift_reason = f"复查目录失败 ({d_path}): {exc}"
                    break
                cur_files: list[dict[str, Any]] = []
                for ent in live_entries:
                    ename = str(ent.get("name") or "")
                    epath = normalize_dir_path(ent.get("path") or f"{d_path}/{ename}")
                    if ent.get("isDirectory"):
                        if epath not in expected_dirs:
                            drift_reason = f"预览后新增未预期子目录 ({ename})，已阻断清理"
                            break
                    else:
                        if not _is_deletable_shell_file(ename):
                            drift_reason = f"预览后目录内出现受保护文件 ({ename})，已阻断清理"
                            break
                        before = expected_files.get(epath)
                        if (not before or before.get("id") != str(ent.get("id") or "")
                                or before.get("size") != int(ent.get("size") or 0)
                                or before.get("modified") != str(ent.get("modified") or "")):
                            drift_reason = f"文件新增或已替换 ({ename})，请重新预览"
                            break
                        cur_files.append({"path": epath, "name": ename})
                if drift_reason:
                    break
                live_files_by_dir[d_path] = cur_files

            if drift_reason:
                results.append(
                    {
                        "path": top_path,
                        "name": plan_item.get("name") or posixpath.basename(top_path),
                        "cleaned": False,
                        "reason": drift_reason,
                    }
                )
                continue

            # 2. 严格由内到外逐文件、逐空目录删除，最后强刷父目录验证
            exec_err = ""
            deleted_files = 0
            deleted_dirs = 0
            try:
                for d_path in dirs_inner_to_outer:
                    for f_obj in live_files_by_dir.get(d_path) or []:
                        del_f = await cd2.delete_file(f_obj["path"])
                        if not isinstance(del_f, dict) or del_f.get("success") is not True:
                            raise ValueError(f"删除文件失败: {f_obj['name']}")
                        deleted_files += 1
                    rem = checked_listing(
                        await cd2.list_files(d_path, force_refresh=True), d_path
                    )
                    if rem:
                        raise ValueError(f"目录未清空，停止删除: {d_path}")
                    del_d = await cd2.delete_file(d_path)
                    if not isinstance(del_d, dict) or del_d.get("success") is not True:
                        raise ValueError(f"删除空目录失败: {d_path}")
                    deleted_dirs += 1

                parent_dir = posixpath.dirname(top_path)
                sibs = checked_listing(
                    await cd2.list_files(parent_dir, force_refresh=True), parent_dir
                )
                if any(normalize_dir_path(x.get("path") or "") == top_path for x in sibs):
                    raise ValueError("删除后强刷父目录仍可见该目录")
            except Exception as exc:
                exec_err = str(exc) or type(exc).__name__

            if exec_err:
                await record_directory_cleanup_audit(
                    db, source_show_path=top_path, source_scope_root=posixpath.dirname(top_path),
                    action="empty_shell_cleanup", season_state="no_video_verified",
                    root_state="root_cleanup_pending",
                    detail={"plan_id": plan_id, "deleted_files": deleted_files,
                            "deleted_dirs": deleted_dirs, "error": exec_err},
                )
                await db.commit()
                results.append(
                    {
                        "path": top_path,
                        "name": plan_item.get("name") or posixpath.basename(top_path),
                        "cleaned": False,
                        "reason": exec_err,
                        "deleted_files": deleted_files,
                        "deleted_dirs": deleted_dirs,
                    }
                )
                continue

            cleaned_count += 1
            # 3. 更新实盘账本与独立清理审计回执
            ledger_rows = list(
                (
                    await db.scalars(
                        select(SourceDirectoryLedger).where(
                            SourceDirectoryLedger.dir_path == top_path
                        )
                    )
                ).all()
            )
            for lr in ledger_rows:
                lr.ledger_status = "deleted_verified"
                lr.checked_at = now_naive
                lr.updated_at = now_naive

            arc_peer = plan_item.get("archive_peer") or {}
            await record_directory_cleanup_audit(
                db,
                source_show_path=top_path,
                source_scope_root=norm_source_root or posixpath.dirname(top_path),
                show_name=plan_item.get("name") or posixpath.basename(top_path),
                tmdb_id=plan_item.get("tmdb_id") or None,
                action="empty_shell_cleanup",
                season_state="no_video_verified",
                root_state="root_cleaned",
                archive_target_path=str(arc_peer.get("archive_show_path") or ""),
                detail={
                    "shell_kind": plan_item.get("shell_kind") or "pure_empty",
                    "deleted_files": deleted_files,
                    "deleted_dirs": len(dirs_inner_to_outer),
                    "plan_id": plan_id,
                },
            )
            await db.commit()
            results.append(
                {
                    "path": top_path,
                    "name": plan_item.get("name") or posixpath.basename(top_path),
                    "cleaned": True,
                    "deleted_files": deleted_files,
                    "reason": "已由内到外安全清理并核验父目录消失",
                }
            )
    finally:
        if owns_cd2:
            await cd2.close()

    plan_row = await db.get(OperationLog, plan_id)
    if plan_row is not None:
        plan_row.status = "completed" if cleaned_count == len(target_paths) else "partial" if cleaned_count else "failed"
    await db.commit()
    if cleaned_count > 0:
        from app.services.open_issue_service import resolve_linked_external_issues
        cleaned_dirs = [str(r.get("path") or "") for r in results if r.get("cleaned")]
        await resolve_linked_external_issues(
            db, show_paths=cleaned_dirs, summary_note="已在实盘目录审计工作台完成零视频空壳安全清理"
        )
    return {
        "ok": cleaned_count == len(target_paths),
        "partial_success": 0 < cleaned_count < len(target_paths),
        "cleaned_count": cleaned_count,
        "total_count": len(target_paths),
        "message": f"空壳清理执行完成：成功清理 {cleaned_count} / {len(target_paths)} 个目录",
        "results": results,
    }


async def clear_completed_cleanup_audits(
    db: AsyncSession,
    *,
    scope_root: str = "",
    keep_pending: bool = True,
    include_retained: bool = False,
    dry_run: bool = False,
    expected_audit_version: str = "",
) -> dict[str, Any]:
    """安全清除本地已完结的历史目录清理审计回执（服务端白名单强保护待收尾/失败/未知，绝不触碰网盘文件，P06）。"""
    import hashlib

    norm_scope = normalize_dir_path(scope_root) if scope_root else ""
    base_sel = select(DirectoryCleanupAudit)
    if norm_scope:
        base_sel = base_sel.where(_audit_scope(norm_scope))
    scope_rows = list((await db.scalars(base_sel.order_by(DirectoryCleanupAudit.id))).all())

    # 服务端硬白名单：无论客户端传什么 keep_pending，待收尾、失败、未知、部分完成与执行中记录均强制排除；
    # 预期保留记录默认保留，仅在用户显式勾选 include_retained=True 时一并清除。
    allowed_states = set(
        _CLEARABLE_AUDIT_STATES_WITH_RETAINED if include_retained else _CLEARABLE_AUDIT_STATES_DEFAULT
    )
    clearable_rows = [
        r for r in scope_rows
        if r.root_state in allowed_states and r.root_state not in _PROTECTED_AUDIT_STATES
    ]
    protected_rows = [r for r in scope_rows if r.root_state in _PROTECTED_AUDIT_STATES]
    kept_rows = [r for r in scope_rows if r not in clearable_rows]

    ver_payload = "|".join(f"{r.id}:{r.root_state}:{_utc_iso(r.updated_at)}" for r in scope_rows)
    audit_version = hashlib.sha1(f"{norm_scope}|{ver_payload}".encode("utf-8")).hexdigest()[:12]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "scope_root": norm_scope,
            "audit_version": audit_version,
            "clearable_states": sorted(allowed_states),
            "would_delete_count": len(clearable_rows),
            "removable_count": len(clearable_rows),
            "would_keep_count": len(kept_rows),
            "protected_count": len(protected_rows),
            "scope_total_count": len(scope_rows),
            "message": (
                f"预览完成：预计清除 {len(clearable_rows)} 条已完结回执，保留 {len(kept_rows)} 条"
                + (f"（含 {len(protected_rows)} 条受保护待收尾/异常回执）" if protected_rows else "")
                + "；仅移除本地回执，不操作网盘，删除后无法从当前账本还原。"
            ),
        }

    if expected_audit_version and expected_audit_version != audit_version:
        return {
            "ok": False,
            "version_mismatch": True,
            "scope_root": norm_scope,
            "audit_version": audit_version,
            "deleted_count": 0,
            "remaining_count": len(scope_rows),
            "scope_remaining_count": len(scope_rows),
            "message": "预览后当前范围的审计回执已发生变化（如新增待收尾或失败记录），请重新预览后再确认清除。",
        }

    clear_ids = [r.id for r in clearable_rows]
    deleted_count = 0
    if clear_ids:
        res = await db.execute(delete(DirectoryCleanupAudit).where(DirectoryCleanupAudit.id.in_(clear_ids)))
        deleted_count = int(res.rowcount or 0)
        await db.commit()

    scope_remaining = int(await db.scalar(base_sel.with_only_columns(func.count(DirectoryCleanupAudit.id))) or 0)
    global_remaining = int(await db.scalar(select(func.count(DirectoryCleanupAudit.id))) or 0)
    return {
        "ok": True,
        "dry_run": False,
        "scope_root": norm_scope,
        "deleted_count": deleted_count,
        "remaining_count": scope_remaining,
        "scope_remaining_count": scope_remaining,
        "global_remaining_count": global_remaining,
        "protected_count": len(protected_rows),
        "message": f"已清除 {deleted_count} 条本地已完结历史回执，当前范围剩余 {scope_remaining} 条（绝不触碰网盘文件）",
    }
