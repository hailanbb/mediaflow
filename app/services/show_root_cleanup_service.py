"""剧根级批次收尾计划、存量纯外壳核验预览与同 ID 嵌套目录由内到外收尾服务 (v2.6.12).

对应核查报告 R1–R4、P0–P1 及验收用例 A01–A08、A11：
1. 保留版本归档 (period_ready) 与同剧多季同批归档统一纳入剧根级收尾计划；
2. 存量纯附件剧根外壳（如 15 个候选）强读源端与归档端实物，生成全新剧根预览计划（不复用已删任务旧令牌）；
3. 同 ID 祖孙嵌套目录（如《死亡游戏》外层中文剧根 + 内层原名同 ID 剧根）展示内外层差异，冲突零覆盖，严格由内到外逐层核验回收。
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.config import get_settings
from app.core import media_plans
from app.core.auxiliary_inventory import (
    KNOWN_PUBLIC_ASSET_EXTS,
    allowed_extensions_for_scrape_subdir,
    is_disposable_legacy_aux_file,
    is_ignorable_junk_or_scrape_temp,
    is_scrape_artwork_subdir,
    is_standard_scrape_asset,
)
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.directory_merge import _directory_inventory_snapshot
from app.core.episode_parser import is_subtitle_file, is_video_file
from app.core.inspector import _parse_season_number
from app.core.source_cleanup_assets import (
    checked_listing,
    read_auxiliary_tree,
    sync_missing_root_assets_and_clean_shell,
)
from app.models.directory_audit import (
    SourceDirectoryLedger,
    record_directory_cleanup_audit,
)
from app.models.operation import OperationLog
from app.models.season import SeasonRecord

log = logging.getLogger("mediaflow.show_root_cleanup")

_ACTIVE_DL_TEMP_SUFFIXES = (
    ".!qb",
    ".aria2",
    ".part",
    ".downloading",
    ".crdownload",
    ".td",
    ".bc!",
)


def is_active_download_temp_file(name: str | None) -> bool:
    """检查是否为下载器正在写入的未完成临时文件."""
    s = str(name or "").strip().lower()
    if not s:
        return False
    return any(s.endswith(suf) for suf in _ACTIVE_DL_TEMP_SUFFIXES)


async def sync_archive_receipts_for_show_root(
    db: AsyncSession,
    season_record_ids: list[str],
    *,
    root_state: str,
    reason: str = "",
    migrated_assets: list[str] | None = None,
    retained_items: list[str] | None = None,
) -> int:
    """同步更新关联季度的最近批次回执 (archive_receipt)，确保「齐全可归档」顶栏横幅实时反映收尾完成状态."""
    if not season_record_ids or not callable(getattr(db, "scalars", None)):
        return 0
    rows = list(
        (
            await db.scalars(
                select(OperationLog).where(
                    OperationLog.action == "archive_receipt",
                    OperationLog.season_record_id.in_(season_record_ids),
                )
            )
        ).all()
    )
    updated = 0
    for lg in rows:
        try:
            detail = json.loads(lg.detail_json or "{}")
        except Exception:
            continue
        if not isinstance(detail, dict):
            continue
        if detail.get("outcome") not in ("archived", "archived_pending_cleanup"):
            continue
        cr = dict(detail.get("cleanup_result") or {})
        cr["show_root_cleaned"] = root_state == "root_cleaned"
        cr["root_state"] = root_state
        cr["reason"] = reason
        if migrated_assets is not None:
            cr["migrated_assets"] = list(migrated_assets)
        if retained_items is not None:
            cr["retained_root_items"] = list(retained_items)
        detail["cleanup_result"] = cr
        detail["root_state"] = root_state
        if root_state in ("root_cleaned", "root_retained_expected"):
            detail["outcome"] = "archived"
            detail["next_step"] = "done"
            detail["retained_items"] = [
                it for it in (detail.get("retained_items") or [])
                if isinstance(it, dict) and it.get("scope") != "show_root"
            ]
            target_p = detail.get("target_path") or ""
            base_msg = f"已成功归档至 {target_p}" if target_p else "已完成归档"
            if root_state == "root_retained_expected" and reason:
                base_msg = f"{base_msg}（{reason}）"
            detail["message"] = base_msg
            lg.status = "archived"
        else:
            detail["outcome"] = "archived_pending_cleanup"
            detail["next_step"] = "check_retained"
            if reason:
                detail["message"] = f"季已归档，外层待收尾：{reason}"
            lg.status = "archived_pending"
        lg.detail_json = json.dumps(detail, ensure_ascii=False)
        updated += 1
    return updated


def consolidate_archive_preview_show_roots(
    items: list[dict[str, Any]],
    show_root_cache: dict[str, tuple[bool, list[dict[str, Any]]]],
    is_known_public_asset_fn: Any,
) -> dict[str, dict[str, Any]]:
    """按 show_path 合并重算同批多季归档预览的源剧根收尾计划 (修复 R2 / A02 / A03 / A04)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        sp = str(it.get("show_path") or "").strip()
        src_p = str(it.get("source_path") or "").strip()
        if not sp or not src_p or posixpath.normpath(sp) == posixpath.normpath(src_p):
            continue
        grouped.setdefault(posixpath.normpath(sp), []).append(it)

    show_root_plans: dict[str, dict[str, Any]] = {}
    for norm_src_show, grp_items in grouped.items():
        exec_items = [it for it in grp_items if it.get("executable")]
        blocked_items = [it for it in grp_items if not it.get("executable")]
        if not exec_items:
            continue

        root_verified, show_items = show_root_cache.get(norm_src_show, (False, []))
        vacated_subdirs_lower = {
            posixpath.basename(posixpath.normpath(it["source_path"])).lower()
            for it in exec_items
            if not any(
                r.get("scope") != "show_root"
                for r in (it.get("expected_retained") or [])
            )
        }
        remaining_subdirs = [
            str(d.get("name") or "")
            for d in show_items
            if d.get("isDirectory")
            and str(d.get("name") or "") != "合并保留"
            and not is_scrape_artwork_subdir(str(d.get("name") or ""))
            and str(d.get("name") or "").lower() not in vacated_subdirs_lower
        ]
        artwork_subdirs = [
            str(d.get("name") or "")
            for d in show_items
            if d.get("isDirectory") and is_scrape_artwork_subdir(str(d.get("name") or ""))
        ]
        root_files = [
            f for f in show_items if not f.get("isDirectory") and f.get("name")
        ]
        active_dl_files = [
            f for f in root_files if is_active_download_temp_file(f.get("name"))
        ]
        media_or_sub_files = [
            f
            for f in root_files
            if is_video_file(f.get("name", "")) or is_subtitle_file(f.get("name", ""))
        ]
        known_root = [
            str(rf.get("name") or "")
            for rf in root_files
            if is_known_public_asset_fn(str(rf.get("name") or ""))
        ] + artwork_subdirs
        unknown_root = [
            rf
            for rf in root_files
            if not (
                is_known_public_asset_fn(str(rf.get("name") or ""))
                or is_ignorable_junk_or_scrape_temp(str(rf.get("name") or ""))
            )
        ]

        batch_will_cleanup = False
        retained_root_entries: list[dict[str, Any]] = []
        if not root_verified:
            note = "源剧根读取未完成，本次保留剧集外层（归档后生成外层待收尾）"
        elif blocked_items or remaining_subdirs:
            rem_labels = list(remaining_subdirs[:3])
            for bi in blocked_items[:2]:
                rem_labels.append(f"S{int(bi.get('season_number') or 1):02d}(未就绪)")
            rem_txt = ", ".join(rem_labels)
            note = f"源剧根仍有未归档季度或子目录 ({rem_txt})，剧根及公共海报将留源"
            for rf in root_files:
                retained_root_entries.append(
                    {
                        "name": rf.get("name", ""),
                        "path": rf.get("path")
                        or f"{norm_src_show}/{rf.get('name', '')}",
                        "scope": "show_root",
                        "reason": f"源剧根仍有其他目录 ({rem_txt})，公共资料留源",
                    }
                )
        elif active_dl_files:
            dl_names = ", ".join(str(x.get("name") or "") for x in active_dl_files[:2])
            note = f"源剧根检测到活跃下载临时文件 ({dl_names})，安全阻断删根"
            for af in active_dl_files:
                retained_root_entries.append(
                    {
                        "name": af.get("name", ""),
                        "path": af.get("path")
                        or f"{norm_src_show}/{af.get('name', '')}",
                        "scope": "show_root",
                        "reason": "活跃下载保护留源",
                    }
                )
        elif media_or_sub_files or unknown_root:
            unk_list = media_or_sub_files or unknown_root
            unk_names = ", ".join(str(u.get("name") or "") for u in unk_list[:2])
            note = f"源剧根含待核实文件 ({unk_names})，将安全留源并转外层待收尾"
            for u in unk_list:
                retained_root_entries.append(
                    {
                        "name": u.get("name", ""),
                        "path": u.get("path")
                        or f"{norm_src_show}/{u.get('name', '')}",
                        "scope": "show_root",
                        "reason": "待核实剧根文件安全留源",
                    }
                )
        else:
            batch_will_cleanup = True
            if len(exec_items) > 1:
                season_tags = "、".join(
                    f"S{int(it.get('season_number') or 1):02d}" for it in exec_items
                )
                note = (
                    f"本批共归档 {len(exec_items)} 季（{season_tags}）后源剧根已无其余季度，"
                    f"将合并执行一次公共资产同步 ({', '.join(known_root[:3]) or '无'}) 并回收空剧根"
                )
            else:
                note = (
                    f"本季为源剧根最后一季，将同步公共资产 "
                    f"({', '.join(known_root[:3]) or '无'}) 并回收空剧根"
                )

        for it in exec_items:
            season_retained = [
                r
                for r in (it.get("expected_retained") or [])
                if r.get("scope") != "show_root"
            ]
            new_retained = season_retained + list(retained_root_entries)
            it["expected_retained"] = new_retained
            it["will_cleanup_show_root"] = batch_will_cleanup
            it["public_assets_to_migrate"] = known_root if batch_will_cleanup else []
            it["show_root_note"] = note

            # 同步更新确认窗摘要行，确保与批次合并结论一致
            filtered_lines = [
                ln
                for ln in (it.get("summary_lines") or [])
                if not ln.startswith("• 预期留源：") and not ln.startswith("• 源剧根处理：")
            ]
            if new_retained:
                ret_names = ", ".join(x["name"] for x in new_retained[:3])
                filtered_lines.append(
                    f"• 预期留源：{len(new_retained)} 项保留在源端 ({ret_names})"
                )
            if note:
                filtered_lines.append(f"• 源剧根处理：{note}")
            it["summary_lines"] = filtered_lines
            if isinstance(it.get("snapshot"), dict):
                it["snapshot"]["root_files"] = _directory_inventory_snapshot(root_files)

        show_root_plans[norm_src_show] = {
            "show_path": norm_src_show,
            "target_parent": str(exec_items[0].get("target_parent") or ""),
            "batch_season_record_ids": [it["season_record_id"] for it in exec_items],
            "planned_vacated_subdirs": sorted(vacated_subdirs_lower),
            "unselected_or_remaining_subdirs": remaining_subdirs,
            "will_cleanup_show_root": batch_will_cleanup,
            "public_assets_to_migrate": known_root if batch_will_cleanup else [],
            "expected_retained_root_files": [
                r["name"] for r in retained_root_entries
            ],
            "root_files_snapshot": _directory_inventory_snapshot(root_files),
            "root_verified": root_verified,
            "note": note,
        }
    return show_root_plans


async def _resolve_unique_archive_show_root(
    cd2: CloudDrive2Client,
    outer_source_show: str,
    tmdb_id: str,
    norm_source_root: str,
    norm_archive_root: str,
    hint_archive_target: str = "",
) -> tuple[str, list[dict[str, Any]], dict[str, int], str]:
    """在同分类归档库定位唯一对应剧根并统计各归档季真实视频文件数."""
    expected_arc_show = ""
    if norm_source_root and outer_source_show.startswith(norm_source_root + "/"):
        expected_arc_show = posixpath.normpath(
            norm_archive_root + outer_source_show[len(norm_source_root) :]
        )
    candidates: list[str] = []
    if hint_archive_target:
        norm_hint = posixpath.normpath(hint_archive_target)
        if _parse_season_number(posixpath.basename(norm_hint)) is not None:
            norm_hint = posixpath.dirname(norm_hint)
        if norm_hint.startswith(norm_archive_root + "/") and norm_hint != norm_archive_root:
            candidates.append(norm_hint)
    if expected_arc_show and expected_arc_show not in candidates:
        candidates.append(expected_arc_show)

    resolved_arc_show = ""
    arc_root_entries: list[dict[str, Any]] = []
    for cand in candidates:
        try:
            listing = checked_listing(
                await cd2.list_files(cand, force_refresh=True), cand
            )
            resolved_arc_show = cand
            arc_root_entries = listing
            break
        except Exception:
            continue

    if not resolved_arc_show and tmdb_id and expected_arc_show:
        arc_cat_dir = posixpath.dirname(expected_arc_show)
        try:
            cat_items = await cd2.list_files(arc_cat_dir, force_refresh=True)
        except Exception:
            cat_items = []
        same_tid = [
            posixpath.normpath(it["path"])
            for it in (cat_items or [])
            if isinstance(it, dict)
            and it.get("isDirectory")
            and extract_dir_tmdb_id(str(it.get("name") or "")) == tmdb_id
        ]
        if len(same_tid) > 1:
            return "", [], {}, f"归档同分类存在 {len(same_tid)} 个同 ID 目录，需先归并确认"
        if len(same_tid) == 1:
            try:
                arc_root_entries = checked_listing(
                    await cd2.list_files(same_tid[0], force_refresh=True), same_tid[0]
                )
                resolved_arc_show = same_tid[0]
            except Exception as exc:
                return "", [], {}, f"读取归档剧根失败: {exc}"

    if not resolved_arc_show:
        return "", [], {}, "同分类归档库未匹配到对应剧根，需先核实缺集或跨分类位置"

    season_video_counts: dict[str, int] = {}
    for entry in arc_root_entries:
        if not entry.get("isDirectory"):
            continue
        sname = str(entry.get("name") or "")
        sn = _parse_season_number(sname)
        if sn is None:
            continue
        try:
            s_files = checked_listing(
                await cd2.list_files(entry["path"], force_refresh=True), entry["path"]
            )
        except Exception as s_err:
            return resolved_arc_show, arc_root_entries, {}, f"读取归档季 {sname} 失败: {s_err}"
        v_cnt = sum(
            1
            for sf in s_files
            if not sf.get("isDirectory")
            and is_video_file(sf.get("name", ""))
            and int(sf.get("size") or 0) > 0
        )
        if v_cnt > 0:
            season_video_counts[sname] = v_cnt

    return resolved_arc_show, arc_root_entries, season_video_counts, ""


async def build_show_root_cleanup_preview(
    db: AsyncSession,
    *,
    task_id: str | None = None,
    show_paths: list[str] | None = None,
    season_record_ids: list[str] | None = None,
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """为存量纯剧根外壳或同 ID 嵌套无视频剧根生成全新核验预览计划（P0存量恢复 / A06 / A07 / A08 / A11）."""
    from app.core.directory_governance import resolve_effective_top_show_path

    settings = get_settings()
    norm_source_root = (
        posixpath.normpath(settings.source_root.rstrip("/"))
        if settings.source_root
        else ""
    )
    norm_archive_root = (
        posixpath.normpath(settings.archive_root.rstrip("/"))
        if settings.archive_root
        else ""
    )
    if not norm_source_root or not norm_archive_root:
        return {
            "ok": False,
            "message": "未配置受控源目录或归档目录",
            "plan_id": "",
            "items": [],
        }

    target_top_paths: list[str] = []
    records_by_top_show: dict[str, list[SeasonRecord]] = {}
    hint_targets_by_top: dict[str, str] = {}

    if season_record_ids:
        rows = list(
            (
                await db.scalars(
                    select(SeasonRecord).where(SeasonRecord.id.in_(season_record_ids))
                )
            ).all()
        )
        for r in rows:
            top_sp = resolve_effective_top_show_path(r.show_path or "", norm_source_root)
            if top_sp:
                if top_sp not in target_top_paths:
                    target_top_paths.append(top_sp)
                records_by_top_show.setdefault(top_sp, []).append(r)
                if r.archive_target_path and top_sp not in hint_targets_by_top:
                    hint_targets_by_top[top_sp] = r.archive_target_path
                if not task_id and r.task_id:
                    task_id = r.task_id

    for raw_sp in show_paths or []:
        top_sp = resolve_effective_top_show_path(raw_sp, norm_source_root)
        if top_sp and top_sp not in target_top_paths:
            target_top_paths.append(top_sp)

    if not target_top_paths and task_id:
        rows = list(
            (
                await db.scalars(
                    select(SeasonRecord).where(
                        SeasonRecord.task_id == task_id,
                        SeasonRecord.status.in_(("already_archived", "archived")),
                    )
                )
            ).all()
        )
        for r in rows:
            ev = json.loads(r.evidence_json or "{}")
            is_pending_archived = (
                r.status == "archived"
                and (
                    ev.get("root_cleanup_state") == "root_cleanup_pending"
                    or (ev.get("source_root_cleanup") or {}).get("cleaned") is False
                )
                and (ev.get("source_root_cleanup") or {}).get("status") != "retained_expected"
            )
            if (
                r.status == "already_archived"
                and (
                    ev.get("source_root_followup")
                    or ev.get("is_pure_show_root_shell")
                    or (ev.get("source_season_cleanup") or {}).get("verified")
                )
            ) or is_pending_archived:
                top_sp = resolve_effective_top_show_path(
                    r.show_path or "", norm_source_root
                )
                if top_sp:
                    if top_sp not in target_top_paths:
                        target_top_paths.append(top_sp)
                    records_by_top_show.setdefault(top_sp, []).append(r)
                    if r.archive_target_path and top_sp not in hint_targets_by_top:
                        hint_targets_by_top[top_sp] = r.archive_target_path

    if not target_top_paths:
        return {
            "ok": False,
            "message": "未找到需要预览收尾的源剧集目录",
            "plan_id": "",
            "items": [],
        }

    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    preview_items: list[dict[str, Any]] = []
    executable_paths: list[str] = []
    blocked_paths: list[str] = []

    try:
        for top_show_path in target_top_paths:
            show_dir_name = posixpath.basename(top_show_path)
            tid = extract_dir_tmdb_id(show_dir_name)
            assoc_recs = records_by_top_show.get(top_show_path, [])
            if not tid and assoc_recs:
                tid = str(assoc_recs[0].tmdb_id or "").strip()

            item_plan: dict[str, Any] = {
                "source_show_path": top_show_path,
                "show_name": (assoc_recs[0].show_name if assoc_recs else show_dir_name),
                "tmdb_id": tid,
                "target_show_path": "",
                "is_nested_same_id": False,
                "nested_inner_paths": [],
                "cleanup_layers": [],
                "archived_season_videos": {},
                "assets_to_migrate": [],
                "duplicate_assets_to_clean": [],
                "attachment_diffs": [],
                "blocking_items": [],
                "associated_season_record_ids": [r.id for r in assoc_recs],
                "executable": False,
                "block_reason": "",
                "layer_snapshots": {},
            }

            if not (
                top_show_path.startswith(norm_source_root + "/")
                and top_show_path != norm_source_root
            ):
                item_plan["block_reason"] = "源剧根不在受控源库范围内"
                blocked_paths.append(top_show_path)
                preview_items.append(item_plan)
                continue

            try:
                outer_items = checked_listing(
                    await cd2.list_files(top_show_path, force_refresh=True),
                    top_show_path,
                )
            except Exception as read_err:
                item_plan["block_reason"] = f"读取源剧根失败: {read_err}"
                blocked_paths.append(top_show_path)
                preview_items.append(item_plan)
                continue

            (
                arc_show_path,
                arc_root_entries,
                arc_season_videos,
                arc_err,
            ) = await _resolve_unique_archive_show_root(
                cd2,
                top_show_path,
                tid,
                norm_source_root,
                norm_archive_root,
                hint_archive_target=hint_targets_by_top.get(top_show_path, ""),
            )
            item_plan["target_show_path"] = arc_show_path
            item_plan["archived_season_videos"] = arc_season_videos

            if arc_err or not arc_show_path:
                item_plan["block_reason"] = arc_err or "未定位到唯一归档剧根"
                blocked_paths.append(top_show_path)
                preview_items.append(item_plan)
                continue

            if not arc_season_videos:
                item_plan["block_reason"] = "归档剧根未核验到任何有效正片视频，禁止按已归档外壳清理"
                blocked_paths.append(top_show_path)
                preview_items.append(item_plan)
                continue

            arc_files_by_cf = {
                str(f["name"]).casefold(): f
                for f in arc_root_entries
                if not f.get("isDirectory") and f.get("name")
            }

            # 检查子目录：识别同 ID 嵌套剧根 vs 物理季目录 vs 未知子目录
            outer_subdirs = [
                d for d in outer_items if d.get("isDirectory") and d.get("name") != "合并保留"
            ]
            layers_inner_to_outer: list[dict[str, Any]] = []
            blocking_items: list[dict[str, Any]] = []
            seen_asset_sizes: dict[str, tuple[str, int]] = {}
            planned_migrate_cf: set[str] = set()

            for sub in outer_subdirs:
                sub_name = str(sub.get("name") or "")
                sub_path = posixpath.normpath(sub["path"])
                sub_tid = extract_dir_tmdb_id(sub_name)
                sub_sn = _parse_season_number(sub_name)

                if tid and sub_tid == tid:
                    item_plan["is_nested_same_id"] = True
                    item_plan["nested_inner_paths"].append(sub_path)
                    try:
                        inner_items = checked_listing(
                            await cd2.list_files(sub_path, force_refresh=True), sub_path
                        )
                    except Exception as in_err:
                        blocking_items.append(
                            {"path": sub_path, "reason": f"读取内层同 ID 目录失败: {in_err}"}
                        )
                        continue

                    for in_sub in inner_items:
                        if not in_sub.get("isDirectory"):
                            continue
                        in_sub_name = str(in_sub.get("name") or "")
                        in_sub_path = posixpath.normpath(in_sub["path"])
                        if in_sub_name == "合并保留":
                            continue
                        in_sn = _parse_season_number(in_sub_name)
                        if in_sn is None:
                            blocking_items.append(
                                {
                                    "path": in_sub_path,
                                    "reason": f"内层剧根含非季子目录 ({in_sub_name})",
                                }
                            )
                            continue
                        # A07 铁律：内层物理季目录必须对应归档同季已有视频，绝不能拿其他季充当证据
                        has_same_arc_season = any(
                            _parse_season_number(k) == in_sn
                            for k in arc_season_videos.keys()
                        )
                        if not has_same_arc_season:
                            blocking_items.append(
                                {
                                    "path": in_sub_path,
                                    "reason": f"归档库未见 S{in_sn:02d} 视频，禁止套用其他季清理本季目录",
                                }
                            )
                            continue
                        try:
                            in_s_files = checked_listing(
                                await cd2.list_files(in_sub_path, force_refresh=True),
                                in_sub_path,
                            )
                        except Exception as is_err:
                            blocking_items.append(
                                {"path": in_sub_path, "reason": f"读取内层季目录失败: {is_err}"}
                            )
                            continue
                        for sf in in_s_files:
                            sf_name = str(sf.get("name") or "")
                            if (
                                sf.get("isDirectory")
                                or is_video_file(sf_name)
                                or is_subtitle_file(sf_name)
                                or is_active_download_temp_file(sf_name)
                                or not (
                                    is_standard_scrape_asset(sf_name)
                                    or is_disposable_legacy_aux_file(sf_name)
                                )
                            ):
                                blocking_items.append(
                                    {
                                        "path": sf.get("path") or f"{in_sub_path}/{sf_name}",
                                        "reason": f"内层季目录含视频/字幕或非刮削文件 ({sf_name})",
                                    }
                                )
                        layers_inner_to_outer.append(
                            {
                                "layer_kind": "nested_season_shell",
                                "path": in_sub_path,
                                "files": [
                                    f for f in in_s_files if not f.get("isDirectory")
                                ],
                                "all_items": list(in_s_files),
                                "sync_to_archive_root": False,
                            }
                        )

                    layers_inner_to_outer.append(
                        {
                            "layer_kind": "nested_inner_show_root",
                            "path": sub_path,
                            "files": [
                                f for f in inner_items if not f.get("isDirectory")
                            ],
                            "all_items": list(inner_items),
                            "sync_to_archive_root": True,
                        }
                    )
                elif is_scrape_artwork_subdir(sub_name):
                    try:
                        await read_auxiliary_tree(
                            cd2, sub_path, extensions=allowed_extensions_for_scrape_subdir(sub_name)
                        )
                    except Exception as art_err:
                        blocking_items.append(
                            {"path": sub_path, "reason": f"刮削附属目录核验未通过 ({sub_name}): {art_err}"}
                        )
                elif sub_sn is not None:
                    # 源端仍有物理季目录（如《背包客》S01 仅附件，归档仅 S02）：严格核查同季归档！
                    blocking_items.append(
                        {
                            "path": sub_path,
                            "reason": (
                                f"源端仍含物理季目录 {sub_name}，请按对应季核验（归档已见季："
                                f"{', '.join(arc_season_videos.keys())}），不按纯剧根外壳直接清除"
                            ),
                        }
                    )
                else:
                    blocking_items.append(
                        {
                            "path": sub_path,
                            "reason": f"含不同作品或未识别子目录 ({sub_name})，受保护不清理",
                        }
                    )

            layers_inner_to_outer.append(
                {
                    "layer_kind": "outer_show_root",
                    "path": top_show_path,
                    "files": [f for f in outer_items if not f.get("isDirectory")],
                    "all_items": list(outer_items),
                    "sync_to_archive_root": True,
                }
            )

            # 对由外到内优先选取不冲突公共资产（外层规范中文剧根附件优先补齐至归档，同名差异显式列出）
            for layer in reversed(layers_inner_to_outer):
                l_path = layer["path"]
                for f_it in layer["files"]:
                    fname = str(f_it.get("name") or "")
                    fsize = int(f_it.get("size") or 0)
                    cf = fname.casefold()
                    if is_active_download_temp_file(fname):
                        blocking_items.append(
                            {"path": f_it.get("path") or f"{l_path}/{fname}", "reason": "活跃下载临时文件"}
                        )
                        continue
                    if is_video_file(fname) or is_subtitle_file(fname):
                        blocking_items.append(
                            {"path": f_it.get("path") or f"{l_path}/{fname}", "reason": "存在视频或外挂字幕"}
                        )
                        continue
                    if is_ignorable_junk_or_scrape_temp(fname):
                        item_plan["duplicate_assets_to_clean"].append(
                            {"name": fname, "path": f_it.get("path") or f"{l_path}/{fname}", "reason": "刮削临时/系统垃圾"}
                        )
                        continue
                    if not is_standard_scrape_asset(fname):
                        blocking_items.append(
                            {"path": f_it.get("path") or f"{l_path}/{fname}", "reason": f"未知附件 ({fname})"}
                        )
                        continue

                    if cf in seen_asset_sizes:
                        prev_layer_path, prev_sz = seen_asset_sizes[cf]
                        if prev_sz != fsize:
                            item_plan["attachment_diffs"].append(
                                {
                                    "name": fname,
                                    "primary_path": f"{prev_layer_path}/{fname}",
                                    "primary_size": prev_sz,
                                    "secondary_path": f"{l_path}/{fname}",
                                    "secondary_size": fsize,
                                    "resolution": "保留归档/外层版本，不覆盖已有文件",
                                }
                            )
                    else:
                        seen_asset_sizes[cf] = (l_path, fsize)

                    if cf in arc_files_by_cf:
                        arc_sz = int(arc_files_by_cf[cf].get("size") or 0)
                        if arc_sz != fsize:
                            item_plan["attachment_diffs"].append(
                                {
                                    "name": fname,
                                    "primary_path": f"{arc_show_path}/{fname}",
                                    "primary_size": arc_sz,
                                    "secondary_path": f"{l_path}/{fname}",
                                    "secondary_size": fsize,
                                    "resolution": "归档已存在同名资产，零覆盖保护保留归档原件",
                                }
                            )
                        item_plan["duplicate_assets_to_clean"].append(
                            {"name": fname, "path": f_it.get("path") or f"{l_path}/{fname}", "reason": "归档已存在同名资产"}
                        )
                    elif (
                        layer["sync_to_archive_root"]
                        and is_standard_scrape_asset(fname)
                        and fsize > 0
                        and cf not in planned_migrate_cf
                    ):
                        planned_migrate_cf.add(cf)
                        item_plan["assets_to_migrate"].append(
                            {
                                "name": fname,
                                "source_path": f_it.get("path") or f"{l_path}/{fname}",
                                "target_path": f"{arc_show_path}/{fname}",
                                "size": fsize,
                            }
                        )
                    else:
                        item_plan["duplicate_assets_to_clean"].append(
                            {"name": fname, "path": f_it.get("path") or f"{l_path}/{fname}", "reason": "冗余刮削元数据"}
                        )

            for layer in layers_inner_to_outer:
                item_plan["cleanup_layers"].append(
                    {"layer_kind": layer["layer_kind"], "path": layer["path"]}
                )
                layer_entries = layer.get("all_items") if isinstance(layer.get("all_items"), list) else layer["files"]
                item_plan["layer_snapshots"][layer["path"]] = _directory_inventory_snapshot(
                    layer_entries
                )

            item_plan["blocking_items"] = blocking_items
            if blocking_items:
                item_plan["block_reason"] = blocking_items[0]["reason"]
                blocked_paths.append(top_show_path)
            else:
                item_plan["executable"] = True
                executable_paths.append(top_show_path)
            preview_items.append(item_plan)
    finally:
        if owns_cd2:
            await cd2.close()

    plan_id = ""
    if executable_paths:
        plan_id = media_plans.new_plan_id()
        payload = {
            "task_id": task_id or "",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "items_by_path": {
                it["source_show_path"]: it for it in preview_items if it["executable"]
            },
        }
        await media_plans.save_plans(
            db, "show_root_cleanup", [(plan_id, task_id or None, payload)]
        )
        await db.commit()

    return {
        "ok": len(executable_paths) > 0,
        "message": f"剧根收尾预览完成：{len(executable_paths)} 个可执行，{len(blocked_paths)} 个受阻保护",
        "plan_id": plan_id,
        "task_id": task_id or "",
        "executable_count": len(executable_paths),
        "blocked_count": len(blocked_paths),
        "executable_paths": executable_paths,
        "blocked_paths": blocked_paths,
        "items": preview_items,
    }


async def execute_show_root_cleanup_plan(
    db: AsyncSession,
    *,
    plan_id: str,
    selected_show_paths: list[str] | None = None,
    scope_root: str = "",
    cd2_client: CloudDrive2Client | None = None,
) -> dict[str, Any]:
    """按用户确认的剧根收尾计划逐层快照核验执行（绝不复用过期/已删任务计划令牌，A04/A05/A06/A08/A11/P03）."""
    saved = await media_plans.load_plan(db, plan_id, "show_root_cleanup")
    if not saved or not isinstance(saved.get("items_by_path"), dict):
        return {
            "ok": False,
            "message": "剧根收尾计划无效或已过期（旧任务删除后须重新生成预览），请重新预览",
            "results": [],
        }

    items_by_path: dict[str, dict[str, Any]] = saved["items_by_path"]
    if selected_show_paths is not None:
        target_paths = [normalize_dir_path(p) for p in selected_show_paths if p]
        if not target_paths:
            return {
                "ok": False,
                "message": "未选择任何待收尾剧根目录，未执行清理",
                "results": [],
            }
    else:
        target_paths = list(items_by_path.keys())
    norm_keys = {normalize_dir_path(k): k for k in items_by_path.keys()}
    if not target_paths or not (set(target_paths) <= set(norm_keys.keys())):
        return {
            "ok": False,
            "message": "所选目录超出已确认预览计划范围，请重新生成预览",
            "results": [],
        }
    norm_req_scope = normalize_dir_path(scope_root) if scope_root else ""
    if norm_req_scope:
        for tp in target_paths:
            if tp != norm_req_scope and not tp.startswith(norm_req_scope + "/"):
                return {
                    "ok": False,
                    "message": "所选目录超出当前范围限制，已拒绝执行，请重新预览",
                    "results": [],
                }
    target_paths = [norm_keys[tp] for tp in target_paths]

    settings = get_settings()
    norm_source_root = (
        posixpath.normpath(settings.source_root.rstrip("/"))
        if settings.source_root
        else ""
    )
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    results: list[dict[str, Any]] = []
    affected_tasks: set[str] = set()
    cleaned_count = 0

    try:
        target_paths = list(dict.fromkeys(target_paths))
        if not await media_plans.claim_cleanup(db, plan_id, "show_root_cleanup"):
            return {"ok": False, "message": "计划已认领或过期，请核对最新回执", "results": []}
        for top_path in target_paths:
            plan_item = items_by_path[top_path]
            arc_show_path = plan_item["target_show_path"]
            layers = list(plan_item.get("cleanup_layers") or [])
            layer_snapshots = plan_item.get("layer_snapshots") or {}
            planned_arc_seasons = plan_item.get("archived_season_videos") or {}

            # 1. 执行前复查所有层文件快照（比对文件身份/大小/修改时间/子目录）与归档目标季视频存续 (A04 / P03)
            drift_reason = ""
            expected_layer_paths = {normalize_dir_path(l["path"]) for l in layers}
            for layer in layers:
                l_path = layer["path"]
                try:
                    live_items = checked_listing(
                        await cd2.list_files(l_path, force_refresh=True), l_path
                    )
                except Exception as l_err:
                    drift_reason = f"复查目录失败 ({l_path}): {l_err}"
                    break
                live_subdirs = [
                    d
                    for d in live_items
                    if d.get("isDirectory")
                    and d.get("name") != "合并保留"
                    and not is_scrape_artwork_subdir(str(d.get("name") or ""))
                    and normalize_dir_path(d["path"]) not in expected_layer_paths
                ]
                if live_subdirs:
                    drift_reason = f"预览后新增未预期子目录 ({live_subdirs[0].get('name')})，阻断删根"
                    break
                live_files = [f for f in live_items if not f.get("isDirectory")]
                if any(
                    is_video_file(f.get("name", ""))
                    or is_subtitle_file(f.get("name", ""))
                    or is_active_download_temp_file(f.get("name", ""))
                    or (
                        layer["layer_kind"] != "nested_season_shell"
                        and not (
                            is_standard_scrape_asset(f.get("name", ""))
                            or is_ignorable_junk_or_scrape_temp(f.get("name", ""))
                        )
                    )
                    for f in live_files
                ):
                    drift_reason = "预览后目录内出现视频、字幕、活跃下载或未知文件，阻断删根"
                    break

                # 与预览保存的 layer_snapshots 执行逐项对象身份校验（防止同名替换、悄悄新增文件或增删子目录）
                saved_snap = layer_snapshots.get(l_path)
                if isinstance(saved_snap, list):
                    exp_files_by_path = {
                        normalize_dir_path(x.get("path", "")): x
                        for x in saved_snap
                        if not x.get("isDirectory")
                    }
                    has_dir_snap = any(x.get("isDirectory") for x in saved_snap)
                    exp_dirs_set = {
                        normalize_dir_path(x.get("path", ""))
                        for x in saved_snap
                        if x.get("isDirectory")
                    }
                    live_dirs_set = {
                        normalize_dir_path(d.get("path") or f"{l_path}/{d.get('name', '')}")
                        for d in live_items
                        if d.get("isDirectory")
                    }
                    if has_dir_snap:
                        added_dirs = live_dirs_set - exp_dirs_set
                        if added_dirs:
                            drift_reason = f"预览后新增子目录 ({posixpath.basename(next(iter(added_dirs)))})，请重新预览"
                            break
                        removed_dirs = exp_dirs_set - live_dirs_set
                        if removed_dirs:
                            drift_reason = f"预览后子目录结构已变动 ({posixpath.basename(next(iter(removed_dirs)))})，请重新预览"
                            break
                    else:
                        # 兼容仅含文件快照的旧计划：放行已知层级子目录及合法刮削附图目录
                        unexpected_live_dirs = [
                            dp for dp in live_dirs_set
                            if dp not in expected_layer_paths
                            and posixpath.basename(dp) != "合并保留"
                            and not is_scrape_artwork_subdir(posixpath.basename(dp))
                        ]
                        if unexpected_live_dirs:
                            drift_reason = f"预览后新增子目录 ({posixpath.basename(unexpected_live_dirs[0])})，请重新预览"
                            break
                    for lf in live_files:
                        lfp = normalize_dir_path(lf.get("path") or f"{l_path}/{lf.get('name', '')}")
                        lfname = str(lf.get("name") or "")
                        before = exp_files_by_path.get(lfp)
                        if before is None:
                            drift_reason = f"预览后新增未确认文件 ({lfname})，请重新预览"
                            break
                        if (
                            str(before.get("id") or "") != str(lf.get("id") or "")
                            or int(before.get("size") or 0) != int(lf.get("size") or 0)
                            or str(before.get("modified") or "") != str(lf.get("modified") or "")
                        ):
                            drift_reason = f"预览后文件内容已变更或被同名替换 ({lfname})，请重新预览"
                            break
                    if drift_reason:
                        break

            # 复核归档目标目录及已确认的归档季视频依然完好存在 (P03)
            if not drift_reason and arc_show_path:
                try:
                    arc_root_items = checked_listing(
                        await cd2.list_files(arc_show_path, force_refresh=True), arc_show_path
                    )
                    if planned_arc_seasons:
                        arc_subdirs_by_name = {
                            str(d.get("name") or ""): normalize_dir_path(d.get("path") or f"{arc_show_path}/{d.get('name', '')}")
                            for d in arc_root_items
                            if d.get("isDirectory")
                        }
                        arc_subdirs_by_sn: dict[int, str] = {}
                        for d_name, d_path in arc_subdirs_by_name.items():
                            sn_val = _parse_season_number(d_name)
                            if sn_val is not None and sn_val not in arc_subdirs_by_sn:
                                arc_subdirs_by_sn[sn_val] = d_path
                        for season_lbl, min_vid_cnt in planned_arc_seasons.items():
                            if int(min_vid_cnt or 0) <= 0:
                                continue
                            s_arc_path = arc_subdirs_by_name.get(str(season_lbl))
                            if not s_arc_path:
                                req_sn = _parse_season_number(str(season_lbl))
                                if req_sn is not None:
                                    s_arc_path = arc_subdirs_by_sn.get(req_sn)
                            if not s_arc_path:
                                drift_reason = f"归档目标季目录已消失 ({season_lbl})，阻断清理源端，请重新预览"
                                break
                            s_arc_files = checked_listing(
                                await cd2.list_files(s_arc_path, force_refresh=True), s_arc_path
                            )
                            live_vids = sum(
                                1
                                for xf in s_arc_files
                                if not xf.get("isDirectory")
                                and is_video_file(str(xf.get("name") or ""))
                                and int(xf.get("size") or 0) > 0
                            )
                            if live_vids == 0:
                                drift_reason = f"归档目标季目录已无有效视频 ({season_lbl})，阻断清理源端，请重新预览"
                                break
                except Exception as arc_err:
                    drift_reason = f"归档目标核验失败 ({arc_show_path}): {arc_err}"

            if drift_reason:
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=top_path,
                    source_scope_root=norm_source_root,
                    show_name=plan_item.get("show_name") or "",
                    tmdb_id=plan_item.get("tmdb_id"),
                    action="show_root_cleanup",
                    season_state="season_archived",
                    root_state="root_cleanup_pending",
                    archive_target_path=arc_show_path,
                    detail={"reason": drift_reason, "plan_id": plan_id, "status": "blocked_drift"},
                    origin_task_id=saved.get("task_id") or None,
                )
                results.append(
                    {
                        "source_show_path": top_path,
                        "show_name": plan_item.get("show_name") or "",
                        "cleaned": False,
                        "status": "blocked_drift",
                        "root_state": "root_cleanup_pending",
                        "reason": drift_reason,
                        "migrated_assets": [],
                    }
                )
                continue

            # 2. 严格由外层优先保全缺失公共资产、再由内到外逐层清理空壳（绝不直接递归删外层 - A08）
            migrated_all: list[str] = []
            exec_err = ""
            try:
                # 若存在内外两层同 ID 剧根，先将外层独有的缺失公共资产补齐至归档（确保外层中文剧根资产优先于内层原名资产）
                if len(layers) > 1 and layers[-1]["layer_kind"] == "outer_show_root":
                    outer_live = checked_listing(
                        await cd2.list_files(top_path, force_refresh=True), top_path
                    )
                    arc_live = checked_listing(
                        await cd2.list_files(arc_show_path, force_refresh=True),
                        arc_show_path,
                    )
                    arc_names_cf = {
                        f["name"].casefold()
                        for f in arc_live
                        if not f.get("isDirectory") and f.get("name")
                    }
                    for of in outer_live:
                        if of.get("isDirectory"):
                            continue
                        oname = str(of.get("name") or "")
                        if (
                            is_standard_scrape_asset(oname)
                            and int(of.get("size") or 0) > 0
                            and oname.casefold() not in arc_names_cf
                        ):
                            mv_o = await cd2.move_file(
                                of["path"], arc_show_path, skip_existing=True
                            )
                            if not isinstance(mv_o, dict) or mv_o.get("success") is not True:
                                raise ValueError(f"迁入外层公共资产失败: {oname}")
                            arc_names_cf.add(oname.casefold())
                            migrated_all.append(oname)

                for layer in layers:
                    l_path = layer["path"]
                    l_kind = layer["layer_kind"]
                    if l_kind == "nested_season_shell":
                        s_live = checked_listing(
                            await cd2.list_files(l_path, force_refresh=True), l_path
                        )
                        saved_s_snap = layer_snapshots.get(l_path)
                        exp_s_map = (
                            {
                                normalize_dir_path(x.get("path", "")): x
                                for x in saved_s_snap
                                if not x.get("isDirectory")
                            }
                            if isinstance(saved_s_snap, list)
                            else None
                        )
                        for sf in s_live:
                            if sf.get("isDirectory"):
                                raise ValueError(f"内层季含子目录: {sf.get('name')}")
                            sf_name = str(sf.get("name") or "")
                            if is_video_file(sf_name) or is_subtitle_file(sf_name) or is_active_download_temp_file(sf_name):
                                raise ValueError(f"内层季出现受保护文件: {sf_name}")
                            if exp_s_map is not None:
                                sf_norm = normalize_dir_path(sf.get("path") or f"{l_path}/{sf_name}")
                                exp_sf = exp_s_map.get(sf_norm)
                                if (
                                    exp_sf is None
                                    or str(exp_sf.get("id") or "") != str(sf.get("id") or "")
                                    or int(exp_sf.get("size") or 0) != int(sf.get("size") or 0)
                                    or str(exp_sf.get("modified") or "") != str(sf.get("modified") or "")
                                ):
                                    raise ValueError(f"内层季文件相对预览已变化: {sf_name}")
                            del_r = await cd2.delete_file(sf["path"])
                            if not isinstance(del_r, dict) or del_r.get("success") is not True:
                                raise ValueError(f"删除内层季刮削失败: {sf.get('name')}")
                        rem_s = checked_listing(
                            await cd2.list_files(l_path, force_refresh=True), l_path
                        )
                        if rem_s:
                            raise ValueError("内层季目录未清空")
                        del_sd = await cd2.delete_file(l_path)
                        if not isinstance(del_sd, dict) or del_sd.get("success") is not True:
                            raise ValueError("删除内层空季目录失败")
                        s_parent = posixpath.dirname(l_path)
                        sibs = checked_listing(
                            await cd2.list_files(s_parent, force_refresh=True), s_parent
                        )
                        if any(f["path"] == l_path for f in sibs):
                            raise ValueError("内层季目录删除后仍可见")
                    else:
                        shell_res = await sync_missing_root_assets_and_clean_shell(
                            cd2,
                            l_path,
                            arc_show_path,
                            extensions=KNOWN_PUBLIC_ASSET_EXTS | {".txt"},
                        )
                        for ma in shell_res.get("migrated_assets") or []:
                            if ma not in migrated_all:
                                migrated_all.append(ma)
            except Exception as exc:
                exec_err = str(exc)

            if exec_err:
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=top_path,
                    source_scope_root=norm_source_root,
                    show_name=plan_item.get("show_name") or "",
                    tmdb_id=plan_item.get("tmdb_id"),
                    action="nested_shell_cleanup" if plan_item.get("is_nested_same_id") else "show_root_cleanup",
                    season_state="season_archived",
                    root_state="root_cleanup_pending",
                    archive_target_path=arc_show_path,
                    detail={
                        "reason": exec_err,
                        "migrated_assets": migrated_all,
                        "plan_id": plan_id,
                    },
                    origin_task_id=saved.get("task_id") or None,
                )
                results.append(
                    {
                        "source_show_path": top_path,
                        "show_name": plan_item.get("show_name") or "",
                        "cleaned": False,
                        "root_state": "root_cleanup_pending",
                        "reason": exec_err,
                        "migrated_assets": migrated_all,
                    }
                )
                continue

            cleaned_count += 1
            # 3. 更新关联季记录、实盘目录账本与独立清理审计回执
            assoc_ids = list(plan_item.get("associated_season_record_ids") or [])
            all_match_paths = {top_path, *(plan_item.get("nested_inner_paths") or [])}
            sib_stmt = select(SeasonRecord).where(
                SeasonRecord.show_path.in_(list(all_match_paths))
            )
            sib_rows = list((await db.scalars(sib_stmt)).all())
            seen_rids = set()
            assoc_seasons: list[int] = []
            for r_obj in sib_rows:
                seen_rids.add(r_obj.id)
                assoc_seasons.append(int(r_obj.season_number or 1))
                if r_obj.status in ("already_archived", "cleaned_redundant", "archived"):
                    ev_r = json.loads(r_obj.evidence_json or "{}")
                    ev_r.pop("source_root_followup", None)
                    ev_r["source_root_cleanup"] = {
                        "cleaned": True,
                        "status": "cleaned",
                        "reason": "已按剧根收尾计划核验保全公共资产并移除空壳目录",
                        "retained_items": [],
                        "migrated_assets": migrated_all,
                    }
                    ev_r["root_cleanup_state"] = "root_cleaned"
                    r_obj.evidence_json = json.dumps(ev_r, ensure_ascii=False)
                    if r_obj.status == "already_archived":
                        has_arc_log = (
                            await db.scalars(
                                select(OperationLog.id)
                                .where(
                                    OperationLog.season_record_id == r_obj.id,
                                    OperationLog.action.in_(("archive", "archive_incremental_merge", "archive_receipt")),
                                )
                                .limit(1)
                            )
                        ).first()
                        r_obj.status = "archived" if has_arc_log else "cleaned_redundant"
                    r_obj.status_detail = "季已归档，源剧集外层已核验移除；归档完整保留"
                    if r_obj.task_id:
                        affected_tasks.add(r_obj.task_id)

            all_assoc_ids = sorted(seen_rids | set(assoc_ids))
            if all_assoc_ids:
                await sync_archive_receipts_for_show_root(
                    db,
                    all_assoc_ids,
                    root_state="root_cleaned",
                    reason="缺失公共刮削已补齐至归档剧根，源剧集外层目录已移除",
                    migrated_assets=migrated_all,
                    retained_items=[],
                )

            ledger_rows = list(
                (
                    await db.scalars(
                        select(SourceDirectoryLedger).where(
                            SourceDirectoryLedger.dir_path == top_path
                        )
                    )
                ).all()
            )
            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            for l_row in ledger_rows:
                l_row.ledger_status = "deleted_verified"
                l_row.total_file_count = 0
                l_row.video_file_count = 0
                l_row.checked_at = now_naive

            await record_directory_cleanup_audit(
                db,
                source_show_path=top_path,
                source_scope_root=norm_source_root,
                show_name=plan_item.get("show_name") or "",
                tmdb_id=plan_item.get("tmdb_id"),
                action="nested_shell_cleanup" if plan_item.get("is_nested_same_id") else "show_root_cleanup",
                season_state="season_archived",
                root_state="root_cleaned",
                archive_target_path=arc_show_path,
                associated_seasons=assoc_seasons,
                detail={
                    "migrated_assets": migrated_all,
                    "plan_id": plan_id,
                    "cleaned_layers": [l["path"] for l in layers],
                },
                origin_task_id=saved.get("task_id") or None,
            )
            db.add(
                OperationLog(
                    task_id=None,
                    season_record_id=None,
                    action="show_root_cleanup_receipt",
                    status="completed",
                    detail_json=json.dumps(
                        {
                            "source_show_path": top_path,
                            "target_show_path": arc_show_path,
                            "migrated_assets": migrated_all,
                            "origin_task_id": saved.get("task_id") or "",
                            "plan_id": plan_id,
                            "associated_record_ids": sorted(seen_rids | set(assoc_ids)),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            results.append(
                {
                    "source_show_path": top_path,
                    "show_name": plan_item.get("show_name") or "",
                    "cleaned": True,
                    "root_state": "root_cleaned",
                    "reason": "已同步缺失公共资产并由内到外回收源剧根空壳（父目录强刷确认消失）",
                    "migrated_assets": migrated_all,
                }
            )

        # 消费成功后使本次计划令牌置为已执行，防重复误用
        plan_row = await db.get(OperationLog, plan_id)
        if plan_row is not None:
            plan_row.status = "completed" if cleaned_count == len(target_paths) else "partial" if cleaned_count else "failed"

        if affected_tasks:
            from app.services.gap_fill_tracker import refresh_task_summary

            for tid in affected_tasks:
                await refresh_task_summary(tid, db)
        await db.commit()
    finally:
        if owns_cd2:
            await cd2.close()

    return {
        "ok": cleaned_count > 0 and cleaned_count == len(target_paths),
        "partial_success": 0 < cleaned_count < len(target_paths),
        "cleaned_count": cleaned_count,
        "total_count": len(target_paths),
        "message": (
            f"剧根收尾完成：{cleaned_count}/{len(target_paths)} 个源剧根已安全回收"
            if cleaned_count == len(target_paths)
            else f"剧根收尾部分执行：{cleaned_count}/{len(target_paths)} 个已回收，其余保留待核实"
        ),
        "results": results,
    }
