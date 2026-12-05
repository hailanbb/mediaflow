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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.config import get_settings
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.episode_parser import is_video_file
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger
from app.models.directory_group import DirectoryGroup
from app.models.task import Task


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

    for ent in top_entries:
        tp = normalize_dir_path(ent.get("path") or "")
        tname = str(ent.get("name") or posixpath.basename(tp))
        cd2_id = str(ent.get("cd2_id") or "")
        tid = extract_dir_tmdb_id(tname)

        desc_states = [
            st
            for dp, st in directory_states.items()
            if dp == tp or dp.startswith(tp + "/")
        ]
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


async def query_directory_ledger_and_audits(
    db: AsyncSession,
    *,
    scope_root: str = "",
    include_deleted: bool = False,
) -> dict[str, Any]:
    """读取独立实盘目录账本与跨任务清理审计记录（即使扫描任务已删除仍可完整查阅）."""
    norm_scope = normalize_dir_path(scope_root) if scope_root else ""
    stmt = select(SourceDirectoryLedger)
    if norm_scope:
        stmt = stmt.where(SourceDirectoryLedger.scope_root == norm_scope)
    if not include_deleted:
        stmt = stmt.where(SourceDirectoryLedger.ledger_status != "deleted_verified")
    stmt = stmt.order_by(SourceDirectoryLedger.dir_name)
    rows = list((await db.scalars(stmt)).all())

    audit_stmt = select(DirectoryCleanupAudit)
    if norm_scope:
        audit_stmt = audit_stmt.where(
            (DirectoryCleanupAudit.source_scope_root == norm_scope)
            | (DirectoryCleanupAudit.source_show_path.like(f"{norm_scope}/%"))
        )
    audit_stmt = audit_stmt.order_by(DirectoryCleanupAudit.updated_at.desc()).limit(200)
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

    for r in rows:
        det = json.loads(r.detail_json or "{}")
        ts_str = r.checked_at.isoformat() if r.checked_at else None
        if ts_str and (latest_checked is None or ts_str > latest_checked):
            latest_checked = ts_str
        if r.ledger_status != "deleted_verified":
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
    pending_root_audit_count = 0
    for a in audits:
        if a.root_state == "root_cleanup_pending":
            pending_root_audit_count += 1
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

    return {
        "scope_root": norm_scope,
        "checked_at": latest_checked,
        "counts": counts,
        "pending_root_audit_count": pending_root_audit_count,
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
