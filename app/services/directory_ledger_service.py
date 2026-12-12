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

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    curr_items = list(ledger_payload.get("items") or [])
    curr_paths = {it["path"] for it in curr_items if it.get("path")}

    added_dirs: list[str] = []
    removed_dirs: list[str] = []
    renamed_dirs: list[dict[str, str]] = []

    for it in curr_items:
        dp = it["path"]
        cid = str(it.get("cd2_id") or "")
        diff_tag = "unchanged"
        if dp not in prev_active_by_path:
            if cid and cid in prev_by_cd2_id and prev_by_cd2_id[cid].dir_path != dp:
                old_p = prev_by_cd2_id[cid].dir_path
                diff_tag = "renamed"
                renamed_dirs.append({"old_path": old_p, "new_path": dp, "cd2_id": cid})
            else:
                diff_tag = "added"
                added_dirs.append(dp)

        detail_obj = {
            "nested_children": it.get("nested_children") or [],
            "error": it.get("error") or "",
            "diff_status": diff_tag,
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
    if not is_partial_scan and not ledger_payload.get("root_read_failed"):
        for old_p, old_row in prev_active_by_path.items():
            if old_p not in curr_paths:
                removed_dirs.append(old_p)
                old_row.ledger_status = "deleted_verified"
                old_row.checked_at = now_naive
                old_row.updated_at = now_naive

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
    audit_offset: int = 0,
    audit_state: str = "",
) -> dict[str, Any]:
    """读取独立实盘目录账本与跨任务清理审计记录（即使扫描任务已删除仍可完整查阅）."""
    settings = get_settings()
    norm_configured_root = (
        normalize_dir_path(settings.source_root) if settings.source_root else ""
    )
    norm_scope = normalize_dir_path(scope_root) if scope_root else ""

    # 聚合全部已登记分类范围（供前端提供快捷切换，避免误拿总根做精确等值查出 0 条）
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
        return {"counts": {"top_level_dir_count": total}, "actionable_count": actions or 0,
                "pending_root_audit_count": pending_root_audit_count,
                "total_actionable_count": (actions or 0) + pending_root_audit_count}
    all_scope_rows = (await db.execute(select(
        ledger.scope_root, func.count(ledger.id).label("total"),
        func.sum(case((actionable, 1), else_=0)).label("actions"),
        func.min(ledger.checked_at).label("checked_at"),
    ).where(active).group_by(ledger.scope_root))).all()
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
            },
        )
        entry["total_dirs"] += sr.total
        entry["actionable_count"] += sr.actions
        sr_ts = sr.checked_at.isoformat() if sr.checked_at else None
        if sr_ts and (entry["checked_at"] is None or sr_ts > entry["checked_at"]):
            entry["checked_at"] = sr_ts
    available_scopes = sorted(
        scope_agg.values(),
        key=lambda x: (-int(x["actionable_count"]), str(x["scope_root"])),
    )

    stmt = select(SourceDirectoryLedger)
    if norm_scope:
        # 兼容总根聚合查询（如 /115/Library_incs/nas 匹配其下所有子分类账本）与精确子分类查询
        stmt = stmt.where(_under(ledger.scope_root, norm_scope))
    if not include_deleted:
        stmt = stmt.where(SourceDirectoryLedger.ledger_status != "deleted_verified")
    stmt = stmt.order_by(SourceDirectoryLedger.dir_name)
    rows = list((await db.scalars(stmt)).all())

    audit_counts = dict((await db.execute(audit_stmt.with_only_columns(
        DirectoryCleanupAudit.root_state, func.count(DirectoryCleanupAudit.id)
    ).group_by(DirectoryCleanupAudit.root_state))).all())
    if audit_state:
        audit_stmt = audit_stmt.where(DirectoryCleanupAudit.root_state == audit_state)
    audit_total = await db.scalar(audit_stmt.with_only_columns(func.count(DirectoryCleanupAudit.id)))
    audit_stmt = audit_stmt.order_by(pending.desc(), DirectoryCleanupAudit.updated_at.desc(),
                                     DirectoryCleanupAudit.id).offset(max(0, audit_offset)).limit(200)
    audits = list((await db.scalars(audit_stmt)).all())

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
        "physical_season_dir_count": 0,
        "total_file_count": 0,
        "video_file_count": 0,
    }
    ledger_items: list[dict[str, Any]] = []
    latest_checked: str | None = None
    oldest_checked: str | None = None

    for r in rows:
        det = json.loads(r.detail_json or "{}")
        ts_str = r.checked_at.isoformat() if r.checked_at else None
        if ts_str and (latest_checked is None or ts_str > latest_checked):
            latest_checked = ts_str
        if r.ledger_status != "deleted_verified":
            if ts_str and (not oldest_checked or ts_str < oldest_checked):
                oldest_checked = ts_str
            counts["top_level_dir_count"] += 1
            counts["physical_season_dir_count"] += int(r.physical_season_count or 0)
            counts["total_file_count"] += int(r.total_file_count or 0)
            counts["video_file_count"] += int(r.video_file_count or 0)
            st = r.ledger_status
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

        ledger_items.append(
            {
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
            }
        )

    audit_items = []
    for a in audits:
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
                "detail": json.loads(a.detail_json or "{}"),
                "origin_task_id": a.origin_task_id,
                "last_verified_at": a.last_verified_at.isoformat() if a.last_verified_at else None,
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
    return {
        "scope_root": norm_scope,
        "source_root": norm_configured_root,
        "checked_at": latest_checked,
        "oldest_checked_at": oldest_checked,
        "audit_total": audit_total,
        "audit_counts": audit_counts,
        "audit_offset": max(0, audit_offset),
        "counts": counts,
        "actionable_count": actionable_count,
        "pending_root_audit_count": pending_root_audit_count,
        "total_actionable_count": actionable_count + pending_root_audit_count,
        "available_scopes": available_scopes,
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
    return {"matched": True, "archive_show_path": matched_arc, "video_count": vid_cnt}


async def inspect_directory_contents(
    *,
    dir_path: str,
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """实时只读透视单个实盘目录及其直接子目录内的文件构成（不写盘）。"""
    norm_path = _validate_managed_show_dir_path(dir_path)
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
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

        def _classify_file(fname: str) -> str:
            nonlocal video_count, subtitle_count, scrape_count, temp_dl_count, other_file_count
            if _is_active_download_temp_file(fname):
                temp_dl_count += 1
                return "active_download"
            if is_video_file(fname):
                video_count += 1
                return "video"
            if is_subtitle_file(fname):
                subtitle_count += 1
                return "subtitle"
            if _is_deletable_shell_file(fname):
                scrape_count += 1
                return "scrape_asset"
            other_file_count += 1
            return "other"

        for ent in root_entries:
            name = str(ent.get("name") or "")
            epath = normalize_dir_path(ent.get("path") or f"{norm_path}/{name}")
            if ent.get("isDirectory"):
                subdir_count += 1
                sub_children_out: list[dict[str, Any]] = []
                sub_error = ""
                try:
                    sub_raw = checked_listing(
                        await cd2.list_files(epath, force_refresh=True), epath
                    )
                    for se in sub_raw[:80]:
                        sname = str(se.get("name") or "")
                        if se.get("isDirectory"):
                            sub_children_out.append(
                                {"name": sname, "is_dir": True, "kind": "dir", "size": 0}
                            )
                        else:
                            sub_children_out.append(
                                {
                                    "name": sname,
                                    "is_dir": False,
                                    "kind": _classify_file(sname),
                                    "size": int(se.get("size") or 0),
                                }
                            )
                    if len(sub_raw) > 80:
                        sub_children_out.append(
                            {
                                "name": f"...其余 {len(sub_raw) - 80} 项已省略",
                                "is_dir": False,
                                "kind": "truncated",
                                "size": 0,
                            }
                        )
                except Exception as exc:
                    sub_error = str(exc)
                entries_out.append(
                    {
                        "name": name,
                        "path": epath,
                        "is_dir": True,
                        "kind": "dir",
                        "child_count": len(sub_children_out),
                        "children": sub_children_out,
                        "error": sub_error,
                    }
                )
            else:
                entries_out.append(
                    {
                        "name": name,
                        "path": epath,
                        "is_dir": False,
                        "kind": _classify_file(name),
                        "size": int(ent.get("size") or 0),
                    }
                )

        archive_peer = await _find_archive_peer_summary(cd2, norm_path)
    finally:
        if owns_cd2:
            await cd2.close()

    return {
        "ok": True,
        "path": norm_path,
        "summary": {
            "subdir_count": subdir_count,
            "video_count": video_count,
            "subtitle_count": subtitle_count,
            "scrape_asset_count": scrape_count,
            "active_download_count": temp_dl_count,
            "other_file_count": other_file_count,
            "total_file_count": video_count + subtitle_count + scrape_count + temp_dl_count + other_file_count,
        },
        "archive_peer": archive_peer,
        "entries": entries_out,
    }


async def build_empty_shell_cleanup_preview(
    db: AsyncSession,
    *,
    paths: list[str],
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

    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    preview_items: list[dict[str, Any]] = []
    executable_paths: list[str] = []
    blocked_paths: list[str] = []

    try:
        for top_path in unique_paths:
            item_plan: dict[str, Any] = {
                "path": top_path,
                "name": posixpath.basename(top_path),
                "tmdb_id": extract_dir_tmdb_id(posixpath.basename(top_path)) or "",
                "executable": False,
                "block_reason": "",
                "shell_kind": "pure_empty",
                "files_to_delete": [],
                "dirs_inner_to_outer": [],
                "archive_peer": {"matched": False, "archive_show_path": "", "video_count": 0},
            }
            try:
                _validate_managed_show_dir_path(top_path)
            except ValueError as val_err:
                item_plan["block_reason"] = str(val_err)
                blocked_paths.append(top_path)
                preview_items.append(item_plan)
                continue

            # 深度受限遍历（最多 3 层），确保全树零视频、零字幕、零活跃下载临时文件、零未知文件
            dirs_inner_to_outer: list[str] = []
            files_to_delete: list[dict[str, Any]] = []
            blocking_reasons: list[str] = []

            async def _walk(cur_dir: str, depth: int) -> None:
                if depth > 3:
                    blocking_reasons.append(f"目录层级过深（>3层），受保护不自动清理：{cur_dir}")
                    return
                try:
                    entries = checked_listing(
                        await cd2.list_files(cur_dir, force_refresh=True), cur_dir
                    )
                except Exception as exc:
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
            item_plan["dirs_inner_to_outer"] = dirs_inner_to_outer
            item_plan["shell_kind"] = "pure_empty" if not files_to_delete else "scrape_only_shell"

            if blocking_reasons:
                item_plan["block_reason"] = blocking_reasons[0]
                blocked_paths.append(top_path)
            else:
                item_plan["executable"] = True
                executable_paths.append(top_path)
            preview_items.append(item_plan)
    finally:
        if owns_cd2:
            await cd2.close()

    plan_id = ""
    if executable_paths:
        plan_id = media_plans.new_plan_id()
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "items_by_path": {
                it["path"]: it for it in preview_items if it["executable"]
            },
        }
        await media_plans.save_plans(db, "empty_shell_cleanup", [(plan_id, None, payload)])
        await db.commit()

    return {
        "ok": len(executable_paths) > 0,
        "plan_type": "empty_shell_cleanup",
        "message": f"空壳安全清理预览完成：{len(executable_paths)} 个可执行，{len(blocked_paths)} 个受阻保护",
        "plan_id": plan_id,
        "executable_count": len(executable_paths),
        "blocked_count": len(blocked_paths),
        "items": preview_items,
    }


async def execute_empty_shell_cleanup_plan(
    db: AsyncSession,
    *,
    plan_id: str,
    selected_paths: list[str] | None = None,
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
    target_paths = (
        [normalize_dir_path(p) for p in selected_paths if p]
        if selected_paths is not None
        else list(items_by_path.keys())
    )
    if not target_paths or not (set(target_paths) <= set(items_by_path.keys())):
        return {
            "ok": False,
            "message": "所选路径超出预览计划范围，请重新预览",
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
) -> dict[str, Any]:
    """清理本地已完结的历史目录清理审计回执（绝不触碰网盘文件，默认保留待收尾项）。"""
    norm_scope = normalize_dir_path(scope_root) if scope_root else ""
    stmt = delete(DirectoryCleanupAudit)
    if norm_scope:
        stmt = stmt.where(_audit_scope(norm_scope))
    if keep_pending:
        stmt = stmt.where(DirectoryCleanupAudit.root_state != "root_cleanup_pending")
    res = await db.execute(stmt)
    deleted_count = int(res.rowcount or 0)
    await db.commit()

    remaining = await db.scalar(select(func.count(DirectoryCleanupAudit.id)))
    return {
        "ok": True,
        "deleted_count": deleted_count,
        "remaining_count": remaining,
        "message": f"已清理 {deleted_count} 条已完成历史审计回执（不触碰网盘任何文件）",
    }
