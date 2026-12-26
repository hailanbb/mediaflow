"""归档与清理端点 — 生产级 CD2 文件操作与状态级联流转。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.moviepilot import MoviePilotClient
from app.config import get_settings
from app.core.directory_governance import find_blocking_group_for_record, normalize_dir_path
from app.core.episode_parser import companion_matches_video, classify_content_unit, is_subtitle_file, is_video_file, parse_episode
from app.core.inspector import _parse_season_number, _verified_video, diagnose_season
from app.core.segments import analyze_regular_segment_integrity, format_incomplete_segments_brief, segment_number
from app.core.source_cleanup_assets import (
    checked_listing,
    clean_legacy_auxiliary_folder,
    read_auxiliary_tree,
    sync_missing_root_assets_and_clean_shell,
    verify_preserved_folder,
)
from app.services.source_presence import source_entry, record_source_absent
from app.core import batch_journal, media_plans
from app.core.season_classifier import get_record_work_context
from app.core.directory_merge import _directory_inventory_snapshot
from app.core.review_engine import (
    CLEAN_PLAN_SCHEMA_VERSION,
    MEDIA_REGEX,
    REVIEW_RULES_VERSION,
    TMP_DOWNLOAD_REGEX,
    _strip_cd2_dup_suffix,
    build_confirmed_clean_snapshot,
    compare_plan_fingerprints,
    format_clean_diagnostic_messages,
    generate_review_clean_plan,
    verify_confirmed_clean_plan,
)
from app.database import get_db
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from app.schemas.common import StatusResponse

router = APIRouter()
log = logging.getLogger("mediaflow.archive")

# 全局受保护的文件主干名（不区分大小写，绝对不能作为伴生文件删除）
GLOBAL_PROTECTED_STEMS = {
    "poster", "season", "tvshow", "folder", "cover", "default", "show", "banner",
    "fanart", "clearart", "clearlogo", "logo", "disc", "discart",
    "landscape", "backdrop", "background", "show4kbackground", "show4kposter",
    "4kbackground", "4kposter", "characterart", "keyart", "thumb", "theme"
}

from app.core.auxiliary_inventory import KNOWN_PUBLIC_ASSET_EXTS


class _ArchiveRequest(BaseModel):
    season_record_ids: list[str]
    force_clean: bool = False
    force_archive: bool = False
    plan_id: str | None = None
    batch_id: str | None = None
    expected_fingerprints: dict[str, dict[str, Any]] | None = None
    strategy: Literal["consistency_first", "quality_first"] = "consistency_first"
    manual_keep_overrides: dict[str, dict[str, list[str]]] | None = None


class ArchivePreviewRequest(BaseModel):
    season_record_ids: list[str]
    task_id: str | None = None
    force_archive: bool = False


class ArchiveReconcileRequest(BaseModel):
    season_record_id: str | None = None
    season_record_ids: list[str] = []
    resume_remaining: bool = False


class ArchiveExecuteResponse(StatusResponse):
    batch_id: str = ""
    plan_id: str = ""
    results: list[dict] = []
    missing_ids: list[str] = []
    summary: dict[str, int] = {}


class CalibrateEpisodesRequest(BaseModel):
    season_record_id: str
    total_episodes: int


# 剧目级归档互斥锁字典与防护锁
_SHOW_ARCHIVE_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_SHOW_ARCHIVE_LOCKS_GUARD = asyncio.Lock()

def _is_known_show_public_asset(filename: str) -> bool:
    """判定剧集根目录下的文件是否为已知的公共刮削资产（统一委托 auxiliary_inventory 单一事实源）。"""
    from app.core.auxiliary_inventory import is_standard_scrape_asset

    return is_standard_scrape_asset(filename)


async def _acquire_show_locks(paths: list[str]) -> list[asyncio.Lock]:
    """按规范化排序顺序认领路径锁，防止并发死锁。"""
    sorted_paths = sorted(set(p for p in paths if p))
    locks: list[asyncio.Lock] = []
    async with _SHOW_ARCHIVE_LOCKS_GUARD:
        for p in sorted_paths:
            lock = _SHOW_ARCHIVE_LOCKS.get(p)
            if lock is None:
                lock = asyncio.Lock()
                _SHOW_ARCHIVE_LOCKS[p] = lock
            locks.append(lock)
    acquired = []
    try:
        for lock in locks:
            await lock.acquire()
            acquired.append(lock)
    except BaseException:
        _release_show_locks(acquired)
        raise
    return acquired


def _release_show_locks(locks: list[asyncio.Lock]) -> None:
    for lock in reversed(locks):
        if lock.locked():
            lock.release()


async def _inspect_and_cleanup_source_show_dir(
    cd2: CloudDrive2Client,
    show_path: str,
    target_parent: str | None = None,
    *,
    before_move=None,
    previous_receipt: dict | None = None,
    defer_parent_refresh: bool = False,
    allow_root_cleanup: bool = True,
    expected_root_files: list | None = None,
) -> dict:
    """检查并尝试回收源剧根目录，区分已知公共资产与未知附件，返回结构化收尾结论。"""
    if not show_path or len(show_path.strip("/").split("/")) < 2:
        return {
            "cleaned": False,
            "status": "retained_expected",
            "reason": "路径层级过浅，安全保留",
            "retained_items": [],
            "migrated_assets": [],
        }

    norm_show = posixpath.normpath(show_path)
    settings = get_settings()
    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    if not norm_source_root or norm_show != show_path or norm_show == norm_source_root or not norm_show.startswith(norm_source_root + "/"):
        log.warning("剧集目录超出或等于源库根目录，严禁删除: %s", show_path)
        return {
            "cleaned": False,
            "status": "retained_expected",
            "reason": "剧集目录超出或等于源库根目录，安全保留",
            "retained_items": [],
            "migrated_assets": [],
        }

    parent = posixpath.dirname(norm_show)
    try:
        try:
            source_items = checked_listing(await cd2.list_files(show_path, force_refresh=True), show_path)
        except Exception as show_read_err:
            is_not_found = (
                isinstance(show_read_err, FileNotFoundError)
                or getattr(show_read_err, "status", None) == 5
                or "not found" in str(show_read_err).lower()
            )
            if not is_not_found:
                raise
            siblings = checked_listing(await cd2.list_files(parent, force_refresh=True), parent)
            if any(f["path"] == norm_show for f in siblings):
                raise show_read_err
            if previous_receipt and not previous_receipt.get("cleaned_in_place"):
                expected_shelf = str(target_parent or "") + "/合并保留/"
                receipt_target = previous_receipt.get("target_path", "")
                if (previous_receipt.get("source_path") != norm_show
                        or not receipt_target.startswith(expected_shelf)
                        or posixpath.normpath(receipt_target) != receipt_target):
                    raise ValueError("剧根保全回执与当前路径不一致")
                await verify_preserved_folder(cd2, previous_receipt)
            return dict(cleaned=True, status="cleaned", reason="已核实源剧集外层目录不存在",
                        retained_items=[], migrated_assets=[])
    except Exception as e:
        log.warning("检查源剧集目录失败: %s - %s", show_path, e)
        return {
            "cleaned": False,
            "status": "cleanup_failed",
            "reason": f"读取源剧集目录失败: {e}",
            "retained_items": [],
            "migrated_assets": [],
        }

    from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp, is_scrape_artwork_subdir
    from app.services.show_root_cleanup_service import is_active_download_temp_file

    subdirs = [f for f in source_items if f.get("isDirectory")]
    blocking_subdirs = [
        f for f in subdirs
        if f.get("name") != "合并保留" and not is_scrape_artwork_subdir(f.get("name", ""))
    ]
    if blocking_subdirs:
        subdir_names = ", ".join(f.get("name", "") for f in blocking_subdirs[:3])
        all_retained = [f.get("name", "") for f in source_items if f.get("name")]
        log.info("源剧集目录仍有子目录 (%s 等)，安全保留源剧集主目录: %s", subdir_names, show_path)
        return {
            "cleaned": False,
            "status": "retained_expected",
            "reason": f"源剧集目录仍有子目录 ({subdir_names})，剧根及公共资产留源",
            "retained_items": all_retained,
            "migrated_assets": [],
        }

    videos = [f for f in source_items if not f.get("isDirectory") and is_video_file(f.get("name", ""))]
    if videos:
        all_retained = [f.get("name", "") for f in source_items if f.get("name")]
        log.info("源剧集目录仍有视频文件，安全保留源剧集主目录: %s", show_path)
        return {
            "cleaned": False,
            "status": "retained_expected",
            "reason": "源剧集目录仍有视频文件，安全保留源剧根",
            "retained_items": all_retained,
            "migrated_assets": [],
        }

    non_dir_files = [f for f in source_items if not f.get("isDirectory")]
    active_dl_files = [f for f in non_dir_files if is_active_download_temp_file(f.get("name", ""))]
    if active_dl_files:
        dl_names = ", ".join(f.get("name", "") for f in active_dl_files[:2])
        return {
            "cleaned": False,
            "status": "blocked_active_download",
            "reason": f"源剧集目录存在活跃下载临时文件 ({dl_names})，安全阻断删根",
            "retained_items": [f.get("name", "") for f in non_dir_files if f.get("name")],
            "migrated_assets": [],
        }
    sub_files = [f for f in non_dir_files if is_subtitle_file(f.get("name", ""))]
    if sub_files:
        sub_names = ", ".join(f.get("name", "") for f in sub_files[:2])
        return {
            "cleaned": False,
            "status": "retained_unknown_attachments",
            "reason": f"源剧集目录存在外挂字幕 ({sub_names})，已安全留源",
            "retained_items": [f.get("name", "") for f in non_dir_files if f.get("name")],
            "migrated_assets": [],
        }
    disposable_or_known = [
        f for f in non_dir_files
        if _is_known_show_public_asset(f.get("name", "")) or is_ignorable_junk_or_scrape_temp(f.get("name", ""))
    ]
    unknown_attachments = [
        f for f in non_dir_files
        if not (_is_known_show_public_asset(f.get("name", "")) or is_ignorable_junk_or_scrape_temp(f.get("name", "")))
    ]

    if not allow_root_cleanup and not unknown_attachments:
        return dict(cleaned=False, status="cleanup_failed", reason="剧集外层不在本次确认范围，请重新预览收尾",
                    retained_items=[f["name"] for f in source_items], migrated_assets=[])

    migrated_assets: list[str] = []
    if (subdirs or disposable_or_known) and target_parent and not unknown_attachments:
        try:
            norm_archive = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""
            if (not norm_source_root or not norm_archive
                    or norm_show != show_path or posixpath.normpath(target_parent) != target_parent
                    or not target_parent.startswith(norm_archive + "/")
                    or norm_show == target_parent or norm_show.startswith(target_parent + "/")
                    or target_parent.startswith(norm_show + "/")):
                raise ValueError("剧根保全路径不在隔离的受控源库与归档库内")
            receipt = await sync_missing_root_assets_and_clean_shell(
                cd2, show_path, target_parent,
                extensions=KNOWN_PUBLIC_ASSET_EXTS | {".txt"}, before_move=before_move,
                defer_parent_refresh=defer_parent_refresh)
            out_dict: dict[str, Any] = dict(
                cleaned=True, status="cleaned", reason="缺失公共刮削已补齐至归档剧根，源剧集外层及冗余目录已移除",
                retained_items=[], migrated_assets=list(receipt.get("migrated_assets") or []),
                preserved_root=receipt,
            )
            if receipt.get("deferred_parent_verify"):
                out_dict["deferred_parent_verify"] = receipt["deferred_parent_verify"]
            return out_dict
        except Exception as e:
            return dict(cleaned=False, status="cleanup_failed", reason=f"剧根附件保全未完成：{e}",
                        retained_items=[f["name"] for f in source_items], migrated_assets=[])
    if unknown_attachments:
        unk_names = [u.get("name", "") for u in unknown_attachments if u.get("name")]
        log.info("源剧集目录存在未知附件 (%s)，保留源剧集目录: %s", ", ".join(unk_names[:3]), show_path)
        return {
            "cleaned": False,
            "status": "retained_unknown_attachments",
            "reason": f"源剧集目录存在未知附件 ({', '.join(unk_names[:3])})，已安全留源",
            "retained_items": [f.get("name", "") for f in non_dir_files if f.get("name")],
            "migrated_assets": migrated_assets,
        }

    try:
        final_check = checked_listing(await cd2.list_files(show_path, force_refresh=True), show_path)
        if final_check:
            rem_names = [f.get("name", "") for f in final_check if f.get("name")]
            log.info("源剧集目录尚有残留项目 (%d 个)，保留主目录: %s", len(final_check), show_path)
            return {
                "cleaned": False,
                "status": "retained_expected",
                "reason": f"源剧集目录仍有同名或留存资产 ({', '.join(rem_names[:3])})，安全留源",
                "retained_items": rem_names,
                "migrated_assets": migrated_assets,
            }

        result = await cd2.delete_file(show_path)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise ValueError("剧根删除回执未确认成功")
        out_empty: dict[str, Any] = {
            "cleaned": True,
            "status": "cleaned",
            "reason": "源端全剧已无其余季度，已同步公共资产并清理空壳剧根",
            "retained_items": [],
            "migrated_assets": migrated_assets,
        }
        if defer_parent_refresh:
            out_empty["deferred_parent_verify"] = {
                "parent": parent,
                "deleted_path": norm_show,
            }
        else:
            siblings = checked_listing(await cd2.list_files(parent, force_refresh=True), parent)
            if any(f["path"] == norm_show for f in siblings):
                raise ValueError("剧根删除后仍可见")
        log.info("源端全剧已无其余季度与任何子目录/文件，已彻底安全清理源端空壳目录: %s", show_path)
        return out_empty
    except Exception as del_err:
        log.warning("清理源剧集空壳目录失败: %s - %s", show_path, del_err)
        return {
            "cleaned": False,
            "status": "cleanup_failed",
            "reason": f"源剧集空壳目录回收失败 ({del_err})",
            "retained_items": [],
            "migrated_assets": migrated_assets,
        }


async def _safe_cleanup_source_show_dir(
    cd2: CloudDrive2Client,
    show_path: str,
    target_parent: str | None = None,
) -> bool:
    """源端剧集目录空壳安全清理门禁（兼容布尔返回签名）。"""
    res = await _inspect_and_cleanup_source_show_dir(cd2, show_path, target_parent)
    return bool(res.get("cleaned"))


def _identify_specials_in_season(
    contents: list[dict],
    target_parent: str,
    target_parent_files: list[dict],
) -> dict:
    """只读识别季内先导特辑 (E00/SP01) 及伴生文件，不执行任何写入。"""
    special_videos = []
    for f in contents:
        if f.get("isDirectory"):
            continue
        fname = f.get("name", "")
        if not is_video_file(fname):
            continue
        parsed = parse_episode(fname)
        is_e00 = (parsed.episode_numbers == [0]) or bool(
            re.search(r"(?:^|[^a-z0-9])[Ss]0*\d+[Ee]00(?!\d)|(?:^|[^a-z0-9])[Ee]00(?!\d)|SP0*1", fname, re.I)
        )
        if is_e00:
            special_videos.append(f)

    if not special_videos:
        return {
            "special_videos": [],
            "special_files_to_move": [],
            "regular_contents": list(contents),
            "s0_dir_name": "Season 0",
            "target_s0_path": posixpath.join(target_parent, "Season 0") if target_parent else "",
            "candidate_s0_dirs": [],
        }

    special_stems = {re.sub(r"\.[^.]+$", "", v.get("name", "")).lower() for v in special_videos}
    special_files_to_move = []
    regular_contents = []

    for f in contents:
        fname = f.get("name", "")
        stem = re.sub(r"\.[^.]+$", "", fname).lower()
        clean_stem = re.sub(r"-thumb$", "", stem)
        if stem in special_stems or clean_stem in special_stems or f in special_videos:
            special_files_to_move.append(f)
        else:
            regular_contents.append(f)

    candidate_s0_dirs = [
        tf for tf in (target_parent_files or [])
        if tf.get("isDirectory") and tf.get("name", "").lower() in ("season 0", "season 00", "specials", "特别篇")
    ]
    s0_dir_name = candidate_s0_dirs[0].get("name") if candidate_s0_dirs else "Season 0"
    target_s0_path = posixpath.join(target_parent, s0_dir_name) if target_parent else ""

    return {
        "special_videos": special_videos,
        "special_files_to_move": special_files_to_move,
        "regular_contents": regular_contents,
        "s0_dir_name": s0_dir_name,
        "target_s0_path": target_s0_path,
        "candidate_s0_dirs": candidate_s0_dirs,
    }


async def _migrate_specials_to_season_0(
    cd2: CloudDrive2Client,
    contents: list[dict],
    target_parent: str,
    target_parent_files: list[dict],
    season_number: int,
) -> tuple[list[dict], list[str]]:
    """检测并迁移季内先导特辑 (E00/SP01) 至目标剧集的 Season 0 (特别篇) 目录。"""
    spec_info = _identify_specials_in_season(contents, target_parent, target_parent_files)
    special_files_to_move = spec_info["special_files_to_move"]
    remaining_contents = list(spec_info["regular_contents"])
    if not special_files_to_move:
        return contents, []

    target_s0_path = spec_info["target_s0_path"]
    try:
        await cd2.mkdir(target_s0_path)
    except Exception as e:
        log.warning("创建目标特别篇目录 %s 失败或已存在: %s", target_s0_path, e)

    moved_names = []
    for sf in special_files_to_move:
        src_path = sf.get("path")
        if not src_path:
            continue
        try:
            mv_res = await cd2.move_file(src_path, target_s0_path, skip_existing=True)
            if mv_res.get("success", True):
                moved_names.append(sf.get("name", ""))
                log.info("已智能将先导特辑移入特别篇目录: %s -> %s", sf.get("name"), target_s0_path)
            else:
                log.warning("迁移先导特辑 %s 失败: %s", sf.get("name"), mv_res.get("errorMessage"))
                remaining_contents.append(sf)
        except Exception as mv_err:
            log.warning("迁移先导特辑 %s 异常: %s", sf.get("name"), mv_err)
            remaining_contents.append(sf)

    return remaining_contents, moved_names


def _identify_emby_extras_in_season(
    contents: list[dict],
    show_name: str,
    season_number: int,
    total_episodes: int | None,
) -> dict[str, Any]:
    """只读识别季内越界/无集号彩蛋花絮（如 S01E25 彩蛋，不含已由 Season 0 处理的 E00），生成 Emby extras 规范命名计划。"""
    from app.core.episode_parser import build_emby_extra_companion_name, build_emby_extra_filename

    tot = int(total_episodes or 0)
    extra_videos: list[dict[str, Any]] = []
    for f in contents:
        if f.get("isDirectory"):
            continue
        fname = str(f.get("name") or "")
        if not fname or not is_video_file(fname):
            continue
        parsed = parse_episode(fname, f.get("path", ""), int(f.get("size") or 0))
        if parsed.season_number not in (None, season_number):
            continue
        if not (parsed.is_extra or parsed.is_special) or (0 in (parsed.episode_numbers or [])):
            continue
        is_overflow_extra = bool(tot > 0 and parsed.episode_numbers and any(n > tot for n in parsed.episode_numbers))
        is_unnumbered_extra = not parsed.episode_numbers
        if is_overflow_extra or is_unnumbered_extra:
            new_vname = build_emby_extra_filename(fname, show_name, parsed)
            extra_videos.append({
                "entry": f,
                "old_name": fname,
                "new_name": new_vname,
                "parsed": parsed,
            })

    if not extra_videos:
        return {
            "extra_plans": [],
            "stale_nfos": [],
            "remaining_contents": list(contents),
        }

    handled_paths_or_names: set[str] = set()
    extra_plans: list[dict[str, Any]] = []
    stale_nfos: list[dict[str, Any]] = []

    for ev_info in extra_videos:
        v_entry = ev_info["entry"]
        old_vname = ev_info["old_name"]
        new_vname = ev_info["new_name"]
        handled_paths_or_names.add(v_entry.get("path") or old_vname)
        companions: list[dict[str, Any]] = []
        for cf in contents:
            if cf.get("isDirectory") or cf is v_entry:
                continue
            cf_name = str(cf.get("name") or "")
            if not cf_name or is_video_file(cf_name):
                continue
            if companion_matches_video(cf_name, old_vname):
                handled_paths_or_names.add(cf.get("path") or cf_name)
                if cf_name.lower().endswith(".nfo"):
                    stale_nfos.append(cf)
                else:
                    companions.append({
                        "entry": cf,
                        "old_name": cf_name,
                        "new_name": build_emby_extra_companion_name(cf_name, old_vname, new_vname),
                    })
        extra_plans.append({
            "video_entry": v_entry,
            "old_name": old_vname,
            "new_name": new_vname,
            "companions": companions,
        })

    remaining_contents = [
        f for f in contents
        if (f.get("path") or f.get("name", "")) not in handled_paths_or_names
    ]
    return {
        "extra_plans": extra_plans,
        "stale_nfos": stale_nfos,
        "remaining_contents": remaining_contents,
    }


async def _migrate_or_normalize_emby_extras(
    cd2: CloudDrive2Client,
    contents: list[dict],
    source_season_path: str,
    target_season_path: str,
    show_name: str,
    season_number: int,
    total_episodes: int | None,
) -> dict[str, Any]:
    """将季内越界/无集号彩蛋花絮移入 {target_season_path}/extras 并按 Emby 官方规范重命名。"""
    from app.core.auxiliary_inventory import is_emby_extra_subdir

    plan_info = _identify_emby_extras_in_season(contents, show_name, season_number, total_episodes)
    extra_plans = plan_info["extra_plans"]
    stale_nfos = plan_info["stale_nfos"]
    existing_src_extras_dirs = [
        d for d in contents
        if d.get("isDirectory")
        and is_emby_extra_subdir(str(d.get("name") or ""))
        and normalize_dir_path(source_season_path) != normalize_dir_path(target_season_path)
    ]

    if not extra_plans and not existing_src_extras_dirs:
        return {"moved_extras": [], "remaining_contents": list(contents)}

    extras_dir = f"{target_season_path.rstrip('/')}/extras"
    existing = await _read_optional_archive_dir(cd2, extras_dir)
    taken = {row["name"].casefold() for row in existing}
    moves = []
    moved_extras = []
    src_dirs = []

    def plan_move(entry, parent, desired):
        old_name = entry["name"]
        if old_name.casefold() in taken:
            raise ValueError(f"花絮目标已有同名文件 {old_name}，请核对两端")
        final = desired
        stem, ext = posixpath.splitext(desired)
        counter = 2
        while final.casefold() in taken:
            final = f"{stem} ({counter}){ext}"
            counter += 1
        taken.add(final.casefold())
        taken.add(old_name.casefold())
        moves.append((entry, parent, final))
        return final

    for ep in extra_plans:
        final = plan_move(ep["video_entry"], source_season_path, ep["new_name"])
        moved_extras.append({"old_name": ep["old_name"], "new_name": final, "target_dir": extras_dir})
        base = posixpath.splitext(ep["new_name"])[0]
        for comp in ep["companions"]:
            companion_name = comp["new_name"]
            if companion_name.startswith(base):
                companion_name = posixpath.splitext(final)[0] + companion_name[len(base):]
            plan_move(comp["entry"], source_season_path, companion_name)

    for directory in existing_src_extras_dirs:
        parent = posixpath.join(source_season_path, directory["name"])
        for row in checked_listing(await cd2.list_files(parent, force_refresh=True), parent):
            if row["isDirectory"]:
                raise ValueError(f"花絮目录含未纳入的子目录：{row['name']}")
            plan_move(row, parent, row["name"])
        src_dirs.append(parent)

    # 每个目录按阶段读取一次，验证中间文件身份后才改名，附件与视频全部到位后才清旧 NFO。
    await cd2.mkdir(extras_dir)
    for entry, parent, final in moves:
        result = await cd2.move_file(posixpath.join(parent, entry["name"]), extras_dir, skip_existing=True)
        if result.get("success") is False:
            raise RuntimeError(f"花絮文件移动未确认：{entry['name']}")

    async def verify_files(renamed):
        targets = {row["name"]: row for row in await cd2.list_files(extras_dir, force_refresh=True)}
        for entry, parent, final in moves:
            name = final if renamed else entry["name"]
            row = targets.get(name)
            if (not row or row.get("isDirectory") or int(row.get("size") or 0) != int(entry.get("size") or 0)
                    or (entry.get("id") and str(entry["id"]) != str(row.get("id") or ""))):
                raise RuntimeError(f"花絮目标文件未通过核验：{name}")

    await verify_files(False)
    for parent in {p for _, p, _ in moves}:
        remaining = {f["name"] for f in await cd2.list_files(parent, force_refresh=True)}
        if any(e["name"] in remaining for e, p, _ in moves if p == parent):
            raise RuntimeError(f"花絮源文件仍在目录中，请核对：{parent}")
    for entry, _, final in moves:
        if final != entry["name"]:
            renamed = await cd2.rename_file(posixpath.join(extras_dir, entry["name"]), final)
            if renamed.get("success") is False:
                raise RuntimeError(f"花絮文件改名未确认：{entry['name']}")
    if any(entry["name"] != final for entry, _, final in moves):
        await verify_files(True)
    for parent in src_dirs:
        if await cd2.list_files(parent, force_refresh=True):
            raise RuntimeError(f"花絮源目录仍有文件，请核对：{parent}")
        await cd2.delete_file(parent)
    if stale_nfos:
        remaining_nfos = {f["name"]: f for f in await cd2.list_files(source_season_path, force_refresh=True)}
        for entry in stale_nfos:
            current = remaining_nfos.get(entry["name"])
            if current is None:
                continue
            if any(current.get(k) != entry.get(k) for k in ("size", "id", "modified")):
                raise RuntimeError(f"花絮附属 NFO 已变化，请核对：{entry['name']}")
            result = await cd2.delete_file(posixpath.join(source_season_path, entry["name"]))
            if result.get("success") is False:
                raise RuntimeError(f"旧 NFO 清理未确认：{entry['name']}")
        names_after = {f["name"] for f in await cd2.list_files(source_season_path, force_refresh=True)}
        if any(nfo["name"] in names_after for nfo in stale_nfos):
            raise RuntimeError("花絮已迁入，旧 NFO 清理仍待核验")

    rem_after = [
        d for d in plan_info["remaining_contents"]
        if d not in existing_src_extras_dirs
    ]
    return {"moved_extras": moved_extras, "remaining_contents": rem_after}


def _find_cross_season_or_unisolated_items(
    regular_contents: list[dict],
    season_number: int,
    is_flat_show: bool,
) -> list[str]:
    """检查源目录是否存在跨季文件或平铺剧根未隔离的子目录 (A07)。"""
    from app.core.auxiliary_inventory import is_emby_extra_subdir

    offending: list[str] = []
    for f in regular_contents:
        fname = f.get("name", "")
        if f.get("isDirectory"):
            if is_flat_show and not is_emby_extra_subdir(fname):
                offending.append(f"子目录:{fname}")
            continue
        if is_video_file(fname):
            parsed = parse_episode(fname)
            if (
                parsed.season_number is not None
                and parsed.season_number > 0
                and parsed.season_number != season_number
            ):
                offending.append(fname)
    return offending


def _find_same_episode_conflicts(
    src_season_files: list[dict],
    dest_season_files: list[dict],
    season_number: int,
) -> tuple[list[str], list[dict]]:
    """检查增量合并时目标季是否存在同名视频或同集异名冲突视频 (A05, A07)。"""
    dest_video_names_lower = {
        f.get("name", "").lower(): f.get("name", "")
        for f in dest_season_files
        if not f.get("isDirectory") and is_video_file(f.get("name", ""))
    }
    duplicate_videos = [
        f.get("name", "")
        for f in src_season_files
        if not f.get("isDirectory")
        and is_video_file(f.get("name", ""))
        and f.get("name", "").lower() in dest_video_names_lower
    ]

    dest_ep_map: dict[int, str] = {}
    for df in dest_season_files:
        if df.get("isDirectory"):
            continue
        dname = df.get("name", "")
        if not is_video_file(dname):
            continue
        parsed_d = parse_episode(dname)
        for ep in (parsed_d.episode_numbers or []):
            if isinstance(ep, int) and ep > 0:
                dest_ep_map.setdefault(ep, dname)

    same_ep_diff_name_conflicts: list[dict] = []
    for sf in src_season_files:
        if sf.get("isDirectory"):
            continue
        sname = sf.get("name", "")
        if not is_video_file(sname) or sname.lower() in dest_video_names_lower:
            continue
        parsed_s = parse_episode(sname)
        conflict_eps = [
            ep for ep in (parsed_s.episode_numbers or [])
            if isinstance(ep, int) and ep > 0 and ep in dest_ep_map
        ]
        if conflict_eps:
            same_ep_diff_name_conflicts.append({
                "episodes": conflict_eps,
                "source_file": sname,
                "target_file": dest_ep_map[conflict_eps[0]],
            })

    return duplicate_videos, same_ep_diff_name_conflicts


_EPISODE_SCRAPE_EXTS = frozenset({
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".xml",
})


def _plan_cross_library_incremental_merge(
    src_season_files: list[dict],
    dest_season_files: list[dict],
    season_number: int,
    *,
    source_season_path: str = "",
    target_season_path: str = "",
    is_force: bool = False,
) -> dict[str, Any]:
    """规划跨库同季增量合并与整季包重叠集自动去重（v2.5.90）。

    核心第一性原理与零丢数防线：
    1. 归档库（dest_season_files）既有正片 100% 原样保留，绝不覆盖或删除归档库已有文件；
    2. 当源端包含目标库尚未收录的新增增量集（src_new_eps 非空，常见于「缺集待补」整季包补齐局部已归档季）时：
       - 若源端某视频覆盖的集号已全部存在于归档库（set(s_eps) <= dest_eps）：
         * 同名视频：要求源与目标文件大小均 > 0 且完全一致（确认系同一物理文件），归入源端待去重清理；若同名但大小不同则硬拦截；
         * 异名同集视频：要求与目标对应集具备相同 4D 内容等价键（content_kind / edit_version / segment_part 一致，即普通技术副本而非导演剪辑版/上下段），归入源端待去重清理；
       - 若源端无任何新增增量集（src_new_eps 为空），保持原有同名硬拦截与同集异名门禁（仅在人工强制归档且异名时允许双版本并存）；
    3. 伴生文件精细分流：
       - 待去重重叠视频对应的刮削元数据（.nfo/.jpg/-thumb.jpg）、已归档集孤儿刮削文件、目标季已存在的同名标准公共刮削（poster.jpg/season.nfo）及刮削临时垃圾归入源端待清理（仅在目标正片核验齐全后才删除）；
       - 源端独有外挂字幕（.srt/.ass 等）若目标无同名文件则迁入目标季保全，若目标已有同名非标准刮削伴生文件（如 sub.srt）则在非重叠清理模式下保持双端保留。
    """
    from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp, is_standard_scrape_asset

    dest_files_by_lower: dict[str, dict] = {
        f.get("name", "").lower(): f
        for f in dest_season_files
        if not f.get("isDirectory") and f.get("name")
    }
    dest_video_by_lower: dict[str, dict] = {
        k: v for k, v in dest_files_by_lower.items() if is_video_file(v.get("name", ""))
    }

    dest_eps: set[int] = set()
    dest_units_by_ep: dict[int, list[dict]] = {}
    dest_ep_first_name: dict[int, str] = {}
    for df in dest_video_by_lower.values():
        dname = df.get("name", "")
        cu_d = classify_content_unit(dname, season_number, df.get("path", ""), int(df.get("size") or 0))
        for ep in (cu_d.get("episode_numbers") or []):
            if isinstance(ep, int) and ep > 0:
                dest_eps.add(ep)
                dest_units_by_ep.setdefault(ep, []).append(cu_d)
                dest_ep_first_name.setdefault(ep, dname)

    src_video_entries: list[tuple[dict, dict, list[int]]] = []
    src_all_eps: set[int] = set()
    for sf in src_season_files:
        if sf.get("isDirectory"):
            continue
        sname = sf.get("name", "")
        if not sname or not is_video_file(sname):
            continue
        cu_s = classify_content_unit(sname, season_number, sf.get("path", ""), int(sf.get("size") or 0))
        s_eps = [ep for ep in (cu_s.get("episode_numbers") or []) if isinstance(ep, int) and ep > 0]
        src_all_eps.update(s_eps)
        src_video_entries.append((sf, cu_s, s_eps))

    src_new_eps = src_all_eps - dest_eps
    allow_pack_overlap_dedup = bool(src_new_eps)

    hard_dup_videos: list[str] = []
    hard_dup_size_mismatch: list[str] = []
    ep_conflicts: list[dict] = []
    redundant_overlap_videos: list[dict] = []
    videos_to_move: list[dict] = []
    overlap_eps: set[int] = set()

    for sf, cu_s, s_eps in src_video_entries:
        sname = sf.get("name", "")
        sname_low = sname.lower()
        ssize = int(sf.get("size") or 0)

        if sname_low in dest_video_by_lower:
            df = dest_video_by_lower[sname_low]
            dsize = int(df.get("size") or 0)
            if (
                allow_pack_overlap_dedup
                and ssize > 0
                and dsize > 0
                and ssize == dsize
                and bool(s_eps)
                and set(s_eps) <= dest_eps
            ):
                redundant_overlap_videos.append(sf)
                overlap_eps.update(s_eps)
            else:
                hard_dup_videos.append(sname)
                if ssize != dsize and ssize > 0 and dsize > 0:
                    hard_dup_size_mismatch.append(sname)
            continue

        overlapping_eps = [ep for ep in s_eps if ep in dest_eps]
        if overlapping_eps:
            full_covered = bool(s_eps) and (set(s_eps) <= dest_eps)
            equiv_unit = (
                full_covered
                and ssize > 0
                and all(
                    any(
                        cu_d.get("content_kind") == cu_s.get("content_kind")
                        and cu_d.get("edit_version") == cu_s.get("edit_version")
                        and cu_d.get("segment_part") == cu_s.get("segment_part")
                        for cu_d in dest_units_by_ep.get(ep, [])
                    )
                    for ep in s_eps
                )
            )
            complementary_segment = (
                cu_s.get("segment_part") is not None
                and not cu_s.get("is_extra")
                and all(
                    bool(dest_units_by_ep.get(ep))
                    and all(
                        cu_d.get("segment_part") is not None
                        and cu_d.get("segment_part") != cu_s.get("segment_part")
                        for cu_d in dest_units_by_ep.get(ep, [])
                    )
                    for ep in overlapping_eps
                )
            )
            if complementary_segment:
                videos_to_move.append(sf)
            elif allow_pack_overlap_dedup and equiv_unit:
                redundant_overlap_videos.append(sf)
                overlap_eps.update(s_eps)
            else:
                ep_conflicts.append({
                    "episodes": overlapping_eps,
                    "source_file": sname,
                    "target_file": dest_ep_first_name.get(overlapping_eps[0], ""),
                })
                if is_force:
                    videos_to_move.append(sf)
            continue

        videos_to_move.append(sf)

    redundant_files_to_clean: list[dict] = []
    for rv in redundant_overlap_videos:
        rv_name = rv.get("name", "")
        redundant_files_to_clean.append({
            "name": rv_name,
            "path": rv.get("path") or f"{source_season_path}/{rv_name}",
            "size": int(rv.get("size") or 0),
            "is_video": True,
            "reason": "归档库已存在同集正片，入库核验齐全后清理源端重复视频",
        })

    has_overlap_dedup = bool(redundant_overlap_videos)
    regular_files_to_move: list[dict] = []
    expected_retained: list[dict] = []

    for mv in videos_to_move:
        mv_name = mv.get("name", "")
        regular_files_to_move.append({
            "name": mv_name,
            "path": mv.get("path") or f"{source_season_path}/{mv_name}",
            "target_path": f"{target_season_path}/{mv_name}",
            "size": int(mv.get("size") or 0),
            "is_video": True,
        })

    for sf in src_season_files:
        if sf.get("isDirectory"):
            continue
        sf_name = sf.get("name", "")
        if not sf_name or is_video_file(sf_name):
            continue
        sf_low = sf_name.lower()
        sf_path = sf.get("path") or f"{source_season_path}/{sf_name}"
        sf_size = int(sf.get("size") or 0)
        sf_ext = posixpath.splitext(sf_name)[1].lower()

        # 1) 隐藏系统垃圾或刮削原子写临时残留 -> 原地清理，绝不迁入归档库
        if is_ignorable_junk_or_scrape_temp(sf_name):
            redundant_files_to_clean.append({
                "name": sf_name,
                "path": sf_path,
                "size": sf_size,
                "is_video": False,
                "reason": "刮削临时残留或系统隐藏垃圾，随源端清理",
            })
            continue

        # 2) 归属待去重重叠视频的伴生文件
        matches_redundant_vid = any(
            companion_matches_video(sf_name, rv.get("name", "")) for rv in redundant_overlap_videos
        )
        matches_move_vid = any(
            companion_matches_video(sf_name, mv.get("name", "")) for mv in videos_to_move
        )
        if matches_redundant_vid and not matches_move_vid:
            if is_subtitle_file(sf_name):
                if sf_low not in dest_files_by_lower:
                    regular_files_to_move.append({
                        "name": sf_name,
                        "path": sf_path,
                        "target_path": f"{target_season_path}/{sf_name}",
                        "size": sf_size,
                        "is_video": False,
                    })
                else:
                    redundant_files_to_clean.append({
                        "name": sf_name,
                        "path": sf_path,
                        "size": sf_size,
                        "is_video": False,
                        "reason": "目标季已有同名字幕，随已去重源视频一并清理",
                    })
            else:
                redundant_files_to_clean.append({
                    "name": sf_name,
                    "path": sf_path,
                    "size": sf_size,
                    "is_video": False,
                    "reason": "已入库重叠集伴生刮削文件，随源端一并清理",
                })
            continue

        # 3) 跨库去重模式下，归属已归档集（如历史残留异名刮削 .jpg/.nfo）的孤儿分集刮削文件
        if (
            has_overlap_dedup
            and not matches_move_vid
            and not is_subtitle_file(sf_name)
            and not is_standard_scrape_asset(sf_name)
            and sf_ext in _EPISODE_SCRAPE_EXTS
        ):
            pe_aux = parse_episode(sf_name)
            aux_eps = [ep for ep in (pe_aux.episode_numbers or []) if isinstance(ep, int) and ep > 0]
            if aux_eps and set(aux_eps) <= dest_eps and not (set(aux_eps) & src_new_eps):
                redundant_files_to_clean.append({
                    "name": sf_name,
                    "path": sf_path,
                    "size": sf_size,
                    "is_video": False,
                    "reason": "归档库已有集数的历史残留分集刮削文件，随源端清理",
                })
                continue

        # 4) 目标季已存在的同名文件：标准公共刮削（poster.jpg/season.nfo 等）随源端清理避免空壳残留；其他伴生（如 sub.srt）双端保留
        if sf_low in dest_files_by_lower:
            if is_standard_scrape_asset(sf_name):
                redundant_files_to_clean.append({
                    "name": sf_name,
                    "path": sf_path,
                    "size": sf_size,
                    "is_video": False,
                    "reason": "目标季已有同名标准刮削资产，保护目标并清理源端副本",
                })
            else:
                expected_retained.append({
                    "name": sf_name,
                    "path": sf_path,
                    "scope": "season",
                    "reason": "目标季已有同名非视频伴生文件，默认双端保留",
                })
            continue

        # 5) 其余增量伴生文件或缺失刮削资产 -> 迁入已有目标季
        regular_files_to_move.append({
            "name": sf_name,
            "path": sf_path,
            "target_path": f"{target_season_path}/{sf_name}",
            "size": sf_size,
            "is_video": False,
        })

    hard_dup_reason = ""
    if hard_dup_videos:
        if hard_dup_size_mismatch:
            hard_dup_reason = f"同季冲突：归档库已存在同名但大小不一致的视频文件 ({hard_dup_size_mismatch[0]})，已安全拦截"
        else:
            hard_dup_reason = f"同季冲突：归档库已存在同名视频文件 ({hard_dup_videos[0]})，已安全拦截"

    return {
        "hard_dup_videos": hard_dup_videos,
        "hard_dup_reason": hard_dup_reason,
        "ep_conflicts": ep_conflicts,
        "overlap_episodes": sorted(overlap_eps),
        "src_new_episodes": sorted(src_new_eps),
        "dest_episodes": sorted(dest_eps),
        "redundant_overlap_videos": redundant_overlap_videos,
        "redundant_files_to_clean": redundant_files_to_clean,
        "regular_files_to_move": regular_files_to_move,
        "expected_retained": expected_retained,
        "target_existing_files": [
            f.get("name", "") for f in dest_season_files if not f.get("isDirectory") and f.get("name")
        ],
    }


async def _expand_complementary_records(
    db: AsyncSession,
    records: list[SeasonRecord],
) -> tuple[list[SeasonRecord], dict[str, list[SeasonRecord]]]:
    """针对同一作品季、已绑定同一归档目标的互补源目录，自动扩展纳入同一执行/预检计划 (A06)。"""
    from app.core.season_classifier import TERMINAL_STATUSES, build_work_key

    task_ids = {r.task_id for r in records if r.task_id}
    if not task_ids:
        return records, {}

    stmt = select(SeasonRecord).where(
        SeasonRecord.task_id.in_(task_ids),
        SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES)),
    )
    all_task_recs = list((await db.execute(stmt)).scalars().all())

    by_work_key: dict[tuple[str, str], list[SeasonRecord]] = {}
    for tr in all_task_recs:
        wk = build_work_key(tr)
        by_work_key.setdefault((tr.task_id, wk), []).append(tr)

    expanded: list[SeasonRecord] = []
    seen_ids: set[str] = set()
    complementary_map: dict[str, list[SeasonRecord]] = {}

    for rec in records:
        if rec.id not in seen_ids:
            expanded.append(rec)
            seen_ids.add(rec.id)
        wk = build_work_key(rec)
        if not wk.startswith("tmdb:"):
            continue
        siblings = by_work_key.get((rec.task_id, wk), [])
        if len(siblings) <= 1:
            continue

        # 检查是否所有 sibling 均指向同一归档目标且集数互补无重叠
        tot = rec.total_episodes or 0
        if tot <= 0:
            continue
        target_set = {
            posixpath.normpath(s.archive_target_path.rstrip("/"))
            for s in siblings
            if s.archive_target_path
        }
        if len(target_set) != 1:
            continue
        union_eps: set[int] = set()
        overlap = False
        for s in siblings:
            try:
                s_eps = {int(e) for e in json.loads(s.recognized_episodes_json or "[]") if str(e).isdigit() and int(e) > 0}
            except Exception:
                s_eps = set()
            if union_eps & s_eps:
                overlap = True
                break
            union_eps |= s_eps
        if not overlap and set(range(1, tot + 1)) <= union_eps:
            complementary_map[rec.id] = [s for s in siblings if s.id != rec.id]
            for s in siblings:
                if s.id not in seen_ids:
                    expanded.append(s)
                    seen_ids.add(s.id)

    return expanded, complementary_map


async def _refresh_task_summary(task_id: str, db: AsyncSession) -> dict[str, Any]:
    """级联刷新关联 Task 的汇总统计 summary_json（含真缺集待补与已推送待入库）。"""
    from app.services.gap_fill_tracker import refresh_task_summary

    return await refresh_task_summary(task_id, db)


def _resolve_blocked_next_step(work_cat: str, *, is_dir_group: bool = False) -> str:
    """根据作品季当前真实所在的五模块分类返回准确的下一步指引，杜绝错误导向不存在该剧的模块。"""
    if is_dir_group or work_cat == "review":
        return "goto_review"
    if work_cat == "anomaly":
        return "goto_anomaly"
    if work_cat == "download":
        return "goto_download"
    if work_cat == "airing":
        return "stay_in_airing"
    return "stay_in_archive"


def _extract_adjacent_bonus_episodes(rec: SeasonRecord) -> list[int]:
    """提取超出官方收录集数但随本季保留的扩展/附随集号（如 TMDB 26 集但本地含 E27）。"""
    tot = int(rec.total_episodes or 0)
    if tot <= 0:
        return []
    try:
        eps = [
            int(e)
            for e in json.loads(rec.recognized_episodes_json or "[]")
            if str(e).isdigit() and int(e) > tot
        ]
    except Exception:
        return []
    return sorted(set(eps))


async def _batch_work_contexts(db, records):
    """每个预览批次统一加载作品季和目录组。执行写入前仍在锁内实时核验。"""
    from collections import defaultdict
    from app.core.season_classifier import TERMINAL_STATUSES, consolidate_seasons_to_work_records
    from app.models.directory_group import DirectoryGroup

    task_ids = {rec.task_id for rec in records}
    rows = (await db.scalars(select(SeasonRecord).where(
        SeasonRecord.task_id.in_(task_ids), SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES))
    ))).all()
    groups = (await db.execute(select(DirectoryGroup.task_id, DirectoryGroup.id).where(
        DirectoryGroup.task_id.in_(task_ids), DirectoryGroup.status == "pending_confirm"
    ))).all()
    pending = defaultdict(set)
    for task_id, group_id in groups:
        pending[task_id].add(group_id)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.task_id].append(row)
    result = {}
    for task_id, task_rows in grouped.items():
        works, _ = consolidate_seasons_to_work_records(task_rows, pending[task_id])
        for work in works:
            for rid in work.get("participating_record_ids") or [work["id"]]:
                result[rid] = work
    return result


async def _source_tree_snapshot(cd2, path, top_level):
    """完整记录将随季移动的子目录；普通无子目录剧季不新增远程请求。"""
    snapshot = []
    pending = [(path, top_level)]
    while pending:
        parent, items = pending.pop()
        checked = checked_listing(items, parent)
        snapshot.extend(_directory_inventory_snapshot(checked))
        for item in checked:
            if item["isDirectory"]:
                child = item["path"]
                pending.append((child, await cd2.list_files(child, force_refresh=True)))
    return sorted(snapshot, key=lambda entry: entry["path"])


async def _read_optional_archive_dir(cd2, path):
    """目标尚未创建时允许空清单，读取失败必须中止。"""
    try:
        items = await cd2.list_files(path, force_refresh=True)
    except Exception as exc:
        if isinstance(exc, FileNotFoundError) or getattr(exc, "status", None) == 5:
            return []
        raise
    if not isinstance(items, list):
        raise ValueError("归档目录清单不完整")
    return items


async def _inspect_archive_alias_dir_alignment(
    db: AsyncSession,
    cd2: CloudDrive2Client,
    rec: SeasonRecord,
    norm_target_parent: str,
    *,
    is_force: bool = False,
    cat_cache: dict[str, list[dict] | None] | None = None,
) -> dict[str, Any]:
    """检查目标归档剧集父目录同分类下是否存在同 [tmdbid=ID] 异名物理目录，防止归档新建第二个目录撕裂媒体库。

    返回字典:
      - status: "none" | "rename_align" | "coexist_allowed" | "blocked_multi" | "blocked_unconfirmed"
      - alias_path / alias_name / target_name
      - block_reason: str
    """
    from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
    from app.models.directory_group import DirectoryGroup

    norm_tp = normalize_dir_path(norm_target_parent)
    if not norm_tp or norm_tp == "/":
        return {"status": "none"}
    tp_base = posixpath.basename(norm_tp)
    tid_str = str(extract_dir_tmdb_id(tp_base) or rec.tmdb_id or "").strip()
    if not tid_str.isdigit() or not extract_dir_tmdb_id(tp_base):
        return {"status": "none"}

    arc_cat_dir = normalize_dir_path(posixpath.dirname(norm_tp))
    if not arc_cat_dir or arc_cat_dir == "/":
        return {"status": "none"}

    if cat_cache is not None and arc_cat_dir in cat_cache:
        cat_items = cat_cache[arc_cat_dir]
    else:
        try:
            listed = await _read_optional_archive_dir(cd2, arc_cat_dir)
            cat_items = listed if isinstance(listed, list) else None
        except Exception:
            cat_items = None
        if cat_cache is not None:
            cat_cache[arc_cat_dir] = cat_items

    if cat_items is None:
        return {"status": "blocked_read", "block_reason": "归档分类目录读取失败，请重新预检"}
    if not cat_items:
        return {"status": "none"}

    same_tid_dirs: list[tuple[str, str]] = []
    exact_target_exists = False
    for it in cat_items:
        if not isinstance(it, dict) or not it.get("isDirectory"):
            continue
        dname = str(it.get("name") or "")
        dpath = normalize_dir_path(it.get("path") or f"{arc_cat_dir}/{dname}")
        if dpath == norm_tp:
            exact_target_exists = True
        if extract_dir_tmdb_id(dname) == tid_str:
            same_tid_dirs.append((dpath, dname or posixpath.basename(dpath)))

    if not same_tid_dirs:
        return {"status": "none"}
    if len(same_tid_dirs) == 1 and same_tid_dirs[0][0] == norm_tp:
        return {"status": "none"}
    if len(same_tid_dirs) > 1 or (exact_target_exists and any(p != norm_tp for p, _ in same_tid_dirs)):
        names_str = "、".join(f"「{n}」" for _, n in same_tid_dirs[:3])
        return {
            "status": "blocked_multi",
            "block_reason": f"归档库同分类下已存在多个同 TMDB ID ({tid_str}) 目录（{names_str}），为防止目录分裂加剧，请先核查合并归档库重复目录",
        }

    # 此时 len(same_tid_dirs) == 1 且路径 != norm_tp，且 norm_tp 在归档库尚不存在
    alias_path, alias_name = same_tid_dirs[0]

    # 检查用户确认状态（优先查 DirectoryGroup 表，兜底查 rec.evidence_json.directory_group）
    conf_mode = ""
    conf_status = ""
    conf_target = ""
    if callable(getattr(db, "scalars", None)):
        import inspect as _inspect
        q_dg = db.scalars(
            select(DirectoryGroup).where(
                DirectoryGroup.task_id == rec.task_id,
                DirectoryGroup.tmdb_id == tid_str,
            )
        )
        if _inspect.isawaitable(q_dg):
            for g_row in (await q_dg).all():
                if g_row.status in ("confirmed", "coexist"):
                    conf_status = g_row.status
                    conf_mode = g_row.confirmation_mode or ""
                    conf_target = normalize_dir_path(g_row.confirmed_target_path or "")
                    break

    if not conf_status and getattr(rec, "evidence_json", None):
        try:
            ev_dg = (json.loads(rec.evidence_json or "{}") or {}).get("directory_group") or {}
        except Exception:
            ev_dg = {}
        if isinstance(ev_dg, dict):
            conf_status = str(ev_dg.get("status") or "")
            conf_mode = str(ev_dg.get("confirmation_mode") or "")
            conf_target = normalize_dir_path(ev_dg.get("confirmed_target_path") or "")

    if conf_status == "coexist" or conf_mode == "intentional_coexist":
        return {"status": "coexist_allowed"}

    if (conf_status == "confirmed" and conf_target == norm_tp) or is_force:
        return {
            "status": "rename_align",
            "alias_path": alias_path,
            "alias_name": alias_name,
            "target_path": norm_tp,
            "target_name": tp_base,
            "tmdb_id": tid_str,
        }

    return {
        "status": "blocked_unconfirmed",
        "block_reason": (
            f"归档库已存在同 TMDB ID ({tid_str}) 异名目录「{alias_name}」，"
            f"为避免在归档库拆出第二个目录「{tp_base}」，请先在「待复核清理」确认统一归档目标"
        ),
    }


async def _sync_db_after_archive_alias_rename(
    db: AsyncSession,
    task_id: str,
    tmdb_id: str,
    old_arc_show: str,
    new_arc_show: str,
    new_stable_id: str = "",
) -> None:
    """归档执行中完成异名归档剧根原地改名后，同步更新 DirectoryGroup 与关联 SeasonRecord 路径快照。"""
    from app.core.directory_governance import compute_group_paths_signature, normalize_dir_path
    from app.models.directory_group import DirectoryGroup

    if not callable(getattr(db, "scalars", None)):
        return
    import inspect as _inspect

    old_norm = normalize_dir_path(old_arc_show)
    new_norm = normalize_dir_path(new_arc_show)
    new_base = posixpath.basename(new_norm)

    q_dg = db.scalars(
        select(DirectoryGroup).where(
            DirectoryGroup.task_id == task_id,
            DirectoryGroup.tmdb_id == str(tmdb_id),
        )
    )
    if _inspect.isawaitable(q_dg):
        for grp in (await q_dg).all():
            try:
                ents = json.loads(grp.paths_json or "[]")
            except Exception:
                ents = []
            changed = False
            for ent in ents:
                if isinstance(ent, dict) and ent.get("side") == "archive" and normalize_dir_path(ent.get("norm_path") or "") == old_norm:
                    ent["norm_path"] = new_norm
                    ent["raw_name"] = new_base
                    if new_stable_id:
                        ent["stable_id"] = new_stable_id
                    changed = True
            if changed:
                grp.paths_json = json.dumps(ents, ensure_ascii=False)
                grp.paths_signature = compute_group_paths_signature(ents)
                grp.confirmed_target_path = new_norm

    q_recs = db.scalars(
        select(SeasonRecord).where(
            SeasonRecord.task_id == task_id,
            SeasonRecord.tmdb_id == str(tmdb_id),
        )
    )
    if _inspect.isawaitable(q_recs):
        for r_item in (await q_recs).all():
            if r_item.archive_target_path:
                nat = normalize_dir_path(r_item.archive_target_path)
                if nat == old_norm:
                    r_item.archive_target_path = new_norm
                elif nat.startswith(old_norm + "/"):
                    r_item.archive_target_path = new_norm + nat[len(old_norm):]
            if r_item.evidence_json:
                try:
                    ev = json.loads(r_item.evidence_json or "{}")
                except Exception:
                    ev = {}
                if isinstance(ev, dict) and isinstance(ev.get("dual_archive_info"), dict):
                    dp = normalize_dir_path(ev["dual_archive_info"].get("primary_path") or "")
                    if dp == old_norm:
                        ev["dual_archive_info"]["primary_path"] = new_norm
                        r_item.evidence_json = json.dumps(ev, ensure_ascii=False)
                    elif dp.startswith(old_norm + "/"):
                        ev["dual_archive_info"]["primary_path"] = new_norm + dp[len(old_norm):]
                        r_item.evidence_json = json.dumps(ev, ensure_ascii=False)


@router.post("/preview")
async def preview_archive(
    body: ArchivePreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """只读归档预检 — 生成搬移计划快照，明示整移/增量合并/保留版本模式、特别篇去向、预期留源与阻断原因。"""
    from app.core.season_classifier import build_work_key

    if not body.season_record_ids:
        return {
            "ok": False,
            "message": "未选择任何项目",
            "plan_id": "",
            "total_selected": 0,
            "executable_count": 0,
            "blocked_count": 0,
            "executable_ids": [],
            "blocked_ids": [],
            "missing_ids": [],
            "items": [],
        }

    settings = get_settings()
    if not settings.archive_root:
        return {
            "ok": False,
            "message": "未配置归档目录 (MF_ARCHIVE_ROOT)",
            "plan_id": "",
            "total_selected": len(body.season_record_ids),
            "executable_count": 0,
            "blocked_count": len(body.season_record_ids),
            "executable_ids": [],
            "blocked_ids": list(body.season_record_ids),
            "missing_ids": [],
            "items": [],
        }

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    fetched = list((await db.execute(stmt)).scalars().all())
    by_id = {r.id: r for r in fetched}
    missing_ids = [rid for rid in body.season_record_ids if rid not in by_id]
    ordered_records = [by_id[rid] for rid in body.season_record_ids if rid in by_id]

    task_id = body.task_id or (ordered_records[0].task_id if ordered_records else "")
    expanded_records, complementary_map = await _expand_complementary_records(db, ordered_records)

    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    norm_archive_root = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""

    is_force = bool(body.force_archive)
    cd2 = CloudDrive2Client()
    items: list[dict] = []
    executable_ids: list[str] = []
    blocked_ids: list[str] = []

    contexts = await _batch_work_contexts(db, expanded_records)
    arc_cat_cache: dict[str, list[dict] | None] = {}
    show_root_cache: dict[str, tuple[bool, list[dict]]] = {}
    auto_healed_task_ids: set[str] = set()
    try:
        from app.core.season_classifier import TERMINAL_STATUSES

        for rec in expanded_records:
            work_key = build_work_key(rec)
            context = contexts.get(rec.id, {})
            work_cat = context.get("main_category", "")
            source_season_path = rec.season_path or ""
            norm_src_season = posixpath.normpath(source_season_path) if source_season_path else ""
            norm_src_show = posixpath.normpath(rec.show_path or posixpath.dirname(norm_src_season)) if norm_src_season else ""
            is_flat_show = bool(norm_src_show and norm_src_season and norm_src_show == norm_src_season)

            archive_target = rec.archive_target_path
            if not archive_target and norm_source_root and norm_src_season.startswith(norm_source_root + "/"):
                relative = norm_src_season[len(norm_source_root):]
                archive_target = norm_archive_root + relative
            norm_archive_target = posixpath.normpath(archive_target) if archive_target else ""
            norm_target_parent = posixpath.dirname(norm_archive_target) if norm_archive_target else ""
            season_dir_name = posixpath.basename(norm_src_season) if norm_src_season else f"Season {rec.season_number}"

            comp_siblings = complementary_map.get(rec.id, [])
            assoc_dirs = [
                {
                    "id": s.id,
                    "season_path": s.season_path,
                    "show_path": s.show_path,
                    "recognized_episodes": json.loads(s.recognized_episodes_json or "[]"),
                }
                for s in comp_siblings
            ]

            force_bypass_notes: list[str] = []
            item_plan: dict = {
                "season_record_id": rec.id,
                "task_id": rec.task_id,
                "work_key": work_key,
                "show_name": rec.show_name,
                "season_number": rec.season_number,
                "current_category": work_cat or "",
                "can_force_archive": False,
                "force_archive": is_force,
                "force_bypass_notes": force_bypass_notes,
                "executable": False,
                "state": "blocked",
                "mode": "blocked",
                "mode_label": "受阻暂停",
                "source_path": source_season_path,
                "show_path": norm_src_show,
                "target_path": norm_archive_target,
                "target_parent": norm_target_parent,
                "regular_files_to_move": [],
                "redundant_files_to_clean": [],
                "overlap_episodes": [],
                "special_files_to_move": [],
                "specials_target_path": "",
                "target_existing_files": [],
                "expected_retained": [],
                "public_assets_to_migrate": [],
                "will_cleanup_show_root": False,
                "show_root_note": "",
                "associated_directories": assoc_dirs,
                "block_reason": "",
                "candidate_paths": [],
                "conflict_files": [],
                "next_step": _resolve_blocked_next_step(work_cat),
                "summary_lines": [],
                "snapshot": {},
            }

            # 0. 终态门禁（不可强制）
            from app.core.season_classifier import is_airing_protected as _is_airing_protected_arch
            if context.get("airing_protected") or work_cat == "airing" or rec.status == "airing" or _is_airing_protected_arch(rec):
                item_plan["block_reason"] = "本季处于连载留源或排期待更新保护，保留源文件"
                item_plan["next_step"] = "stay_in_airing"
                item_plan["summary_lines"] = [item_plan["block_reason"]]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            if rec.status in TERMINAL_STATUSES:
                item_plan["block_reason"] = f"当前状态为 {rec.status}，无需再次归档"
                item_plan["next_step"] = "done"
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            # 1. 目标路径与物理边界硬红线（任何模式下均不可绕过）
            if rec.task_id != task_id:
                item_plan["block_reason"] = "该季不属于所选任务"
            elif not norm_source_root:
                item_plan["block_reason"] = "未配置受控源目录"
            elif not archive_target:
                item_plan["block_reason"] = "无法自动计算归档目标路径"
            elif norm_source_root and not norm_src_season.startswith(norm_source_root + "/"):
                item_plan["block_reason"] = "源路径不在受控源根目录下"
            elif norm_archive_root and not norm_archive_target.startswith(norm_archive_root + "/"):
                item_plan["block_reason"] = "归档目标不在受控归档根目录下"
            elif norm_src_season == norm_archive_target:
                item_plan["block_reason"] = "源目录与目标目录相同，安全拦截"
            elif norm_archive_target.startswith(norm_src_season + "/") or norm_src_season.startswith(norm_archive_target + "/"):
                item_plan["block_reason"] = "源目录与目标目录互相包含，安全拦截"
            elif norm_src_show == norm_target_parent:
                item_plan["block_reason"] = "源剧集与目标剧集目录相同，安全拦截"

            if item_plan["block_reason"]:
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            # 2. 软性冲突与分类状态门禁（常规归档对齐 work_cat == 'archive'；人工复核强制归档可放行）
            conflict_info = json.loads(rec.conflict_json or "{}") if getattr(rec, "conflict_json", None) else {}
            if isinstance(conflict_info, dict) and conflict_info.get("blocking"):
                if not is_force:
                    item_plan["block_reason"] = (
                        f"存在身份/归属冲突 ({conflict_info.get('reason') or conflict_info.get('type')})，安全拦截归档"
                    )
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append("身份/归属冲突告警")

            is_normal_archive_eligible = (
                rec.status in ("archive_ready", "period_ready")
                or work_cat == "archive"
            )
            if not is_normal_archive_eligible:
                if not is_force:
                    item_plan["block_reason"] = f"当前状态为 {rec.status}，不满足常规自动归档条件（如经人工复核无误，可启用强制归档）"
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append(f"状态限制({rec.status})")

            # 3. 多目录组门禁（目录组位于「待复核清理」review 模块；强制归档可按当前目标路径放行）
            blocked_group = await find_blocking_group_for_record(
                db, rec, cd2_client=cd2, operation="archive_preview"
            )
            if blocked_group is not None:
                if not is_force:
                    msg_reason = blocked_group.invalidated_reason or "请先查看目录内容并确认目标归档目录或标记有意共存"
                    item_plan["block_reason"] = (
                        f"存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}）— {msg_reason}"
                    )
                    item_plan["next_step"] = _resolve_blocked_next_step(work_cat, is_dir_group=True)
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append("未确认同 ID 多目录组")

            # 4. 读取源季目录（硬红线）
            try:
                contents = await cd2.list_files(source_season_path, force_refresh=True)
                source_snapshot = await _source_tree_snapshot(cd2, source_season_path, contents)
            except Exception as list_src_err:
                item_plan["block_reason"] = f"读取源季目录失败 ({list_src_err})"
                item_plan["state"] = "needs_recheck"
                item_plan["next_step"] = "retry_preview"
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            src_non_dir_files = [f for f in contents if not f.get("isDirectory") and f.get("name")]
            src_video_files = [f for f in src_non_dir_files if is_video_file(f.get("name", ""))]
            if not src_video_files:
                item_plan["block_reason"] = "源季目录未检测到可迁入的视频文件，安全停止"
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            preserve_versions = rec.status == "period_ready"

            # 5. 检查归档库同分类是否存在同 [tmdbid] 异名物理目录，并只读读取目标剧集目录（不创建目录）
            alias_align_info = (
                await _inspect_archive_alias_dir_alignment(
                    db, cd2, rec, norm_target_parent, is_force=is_force, cat_cache=arc_cat_cache
                )
                if not is_flat_show
                else {"status": "none"}
            )
            if alias_align_info["status"].startswith("blocked_"):
                item_plan["block_reason"] = alias_align_info["block_reason"]
                item_plan["next_step"] = _resolve_blocked_next_step(work_cat, is_dir_group=True)
                item_plan["can_force_archive"] = (alias_align_info["status"] == "blocked_unconfirmed")
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            archive_alias_rename = None
            if alias_align_info["status"] == "rename_align":
                archive_alias_rename = {
                    "old_path": alias_align_info["alias_path"],
                    "old_name": alias_align_info["alias_name"],
                    "new_path": alias_align_info["target_path"],
                    "new_name": alias_align_info["target_name"],
                }
                item_plan["archive_alias_rename"] = archive_alias_rename
            physical_parent = (archive_alias_rename or {}).get("old_path", norm_target_parent)
            try:
                target_parent_files = await _read_optional_archive_dir(cd2, physical_parent)
            except Exception as exc:
                item_plan.update(block_reason=f"归档目录读取失败，请重试：{exc}", next_step="retry_preview")
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue
            if archive_alias_rename:
                target_parent_files = [
                    {**f, "path": posixpath.join(norm_target_parent, f["name"]),
                     "_physical_dir_before_rename": physical_parent}
                    for f in target_parent_files
                ]

            spec_info = _identify_specials_in_season(contents, norm_target_parent, target_parent_files)
            emby_extras_preview = _identify_emby_extras_in_season(
                spec_info["regular_contents"], rec.show_name, rec.season_number, rec.total_episodes
            )
            regular_contents = emby_extras_preview["remaining_contents"]
            emby_extra_plans = emby_extras_preview["extra_plans"]
            special_files_to_move = spec_info["special_files_to_move"]
            target_s0_path = spec_info["target_s0_path"]
            candidate_s0_dirs = spec_info["candidate_s0_dirs"]

            # 跨季与平铺未隔离检查 (A07)：平铺子目录属硬红线，独立季内跨季命名告警允许人工复核强制放行
            cross_items = _find_cross_season_or_unisolated_items(regular_contents, rec.season_number, is_flat_show)
            if cross_items:
                unisolated_subdirs = [x for x in cross_items if x.startswith("子目录:")]
                if unisolated_subdirs:
                    item_plan["block_reason"] = f"平铺源目录包含未隔离子目录 ({', '.join(unisolated_subdirs[:3])})，安全拦截"
                    item_plan["conflict_files"] = cross_items
                    item_plan["next_step"] = _resolve_blocked_next_step(work_cat)
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                if not is_force:
                    item_plan["block_reason"] = f"源目录包含跨季或未隔离内容 ({', '.join(cross_items[:3])})，安全暂停"
                    item_plan["conflict_files"] = cross_items
                    item_plan["next_step"] = _resolve_blocked_next_step(work_cat)
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append(f"跨季命名标记({', '.join(cross_items[:2])})")

            s0_existing = []
            # 特别篇目标候选与同名冲突检查 (A05，物理硬红线不可强制覆盖)
            if special_files_to_move:
                if len(candidate_s0_dirs) > 1:
                    s0_paths = [d.get("path") or f"{norm_target_parent}/{d.get('name')}" for d in candidate_s0_dirs]
                    item_plan["block_reason"] = f"目标存在多个特别篇候选目录 ({', '.join(s0_paths)})，安全停止"
                    item_plan["candidate_paths"] = s0_paths
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                if len(candidate_s0_dirs) == 1:
                    try:
                        physical_s0 = posixpath.join(physical_parent, posixpath.basename(target_s0_path))
                        s0_existing = await cd2.list_files(physical_s0, force_refresh=True)
                    except Exception as exc:
                        item_plan.update(block_reason=f"目标特别篇目录读取失败：{exc}", next_step="retry_preview")
                        blocked_ids.append(rec.id)
                        items.append(item_plan)
                        continue
                    s0_video_names = {
                        f.get("name", "").lower()
                        for f in s0_existing
                        if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                    }
                    dup_s0 = [
                        sv.get("name", "")
                        for sv in spec_info["special_videos"]
                        if sv.get("name", "").lower() in s0_video_names
                    ]
                    if dup_s0:
                        item_plan["block_reason"] = f"目标特别篇目录已存在同名视频 ({dup_s0[0]})，安全拦截"
                        item_plan["conflict_files"] = dup_s0
                        item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                        blocked_ids.append(rec.id)
                        items.append(item_plan)
                        continue

            # 目标同季候选目录检查 (A05，多候选歧义属物理硬红线)
            candidate_seasons = [
                f for f in target_parent_files if f.get("isDirectory") and (
                    _parse_season_number(f.get("name", "")) == rec.season_number or
                    f.get("name", "").lower() == season_dir_name.lower()
                )
            ]
            if len(candidate_seasons) > 1:
                candidate_paths = [f.get("path") or f"{norm_target_parent}/{f.get('name')}" for f in candidate_seasons]
                item_plan["block_reason"] = f"发现 {len(candidate_seasons)} 个可能的 S{rec.season_number:02d} 目标目录 ({', '.join(candidate_paths)})"
                item_plan["candidate_paths"] = candidate_paths
                item_plan["next_step"] = _resolve_blocked_next_step(work_cat)
                item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                blocked_ids.append(rec.id)
                items.append(item_plan)
                continue

            existing_season = candidate_seasons[0] if candidate_seasons else None
            if existing_season and preserve_versions:
                if not is_force:
                    item_plan["block_reason"] = "目标季已存在，保留版本归档已停止，请重新核对"
                    item_plan["state"] = "needs_recheck"
                    item_plan["next_step"] = "recheck"
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append("保留版本合并至已有目标季")

            dest_season_files: list[dict] = []
            if existing_season:
                existing_season_path = existing_season.get("path") or f"{norm_target_parent}/{existing_season.get('name')}"
                phys_read_season_path = (
                    f"{existing_season['_physical_dir_before_rename']}/{existing_season.get('name')}"
                    if existing_season.get("_physical_dir_before_rename")
                    else existing_season_path
                )
                item_plan["target_path"] = existing_season_path
                item_plan["mode"] = "incremental_merge"
                item_plan["mode_label"] = "增量合并至已有季"
                try:
                    dest_season_files = await cd2.list_files(phys_read_season_path, force_refresh=True)
                except Exception as dest_err:
                    item_plan["block_reason"] = f"读取已有目标季目录失败 ({dest_err})"
                    item_plan["state"] = "needs_recheck"
                    item_plan["next_step"] = "retry_preview"
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue

            # 智能分段完整性核验（v2.5.97）：衍生分段、整集+分段共存、成套配对分段、英文篇章副标题全自动放行；
            # 真残缺孤立单分段（如仅存 S03E01-part4）自动自愈归入「缺集待补」寻源补齐
            seg_check = analyze_regular_segment_integrity(
                regular_contents + dest_season_files,
                rec.season_number,
                rec.total_episodes,
            )
            if not preserve_versions and not seg_check["is_complete"]:
                if not is_force:
                    if seg_check["incomplete_episodes"]:
                        inc_eps_sorted = sorted(seg_check["incomplete_episodes"].keys())
                        brief_parts = format_incomplete_segments_brief(seg_check["incomplete_episodes"])
                        if rec.season_finished and rec.total_episodes and rec.status == "archive_ready":
                            try:
                                old_rec_eps = [
                                    int(x)
                                    for x in json.loads(rec.recognized_episodes_json or "[]")
                                    if str(x).isdigit() and int(x) > 0
                                ]
                            except Exception:
                                old_rec_eps = []
                            inc_set = set(inc_eps_sorted)
                            healed_rec_eps = sorted(e for e in old_rec_eps if e not in inc_set)
                            healed_missing = sorted(
                                (set(range(1, int(rec.total_episodes) + 1)) - set(healed_rec_eps)) | inc_set
                            )
                            rec.recognized_episodes_json = json.dumps(healed_rec_eps)
                            rec.missing_episodes_json = json.dumps(healed_missing)
                            rec.status = "download_needed"
                            rec.status_detail = (
                                f"已完结但缺 {len(healed_missing)} 集: {healed_missing}"
                                f"（源端 {brief_parts} 缺少完整正片或配对分段，已自动转入「缺集待补」寻源补齐）"
                            )
                            try:
                                ev_obj = json.loads(rec.evidence_json or "{}") if getattr(rec, "evidence_json", None) else {}
                            except Exception:
                                ev_obj = {}
                            if not isinstance(ev_obj, dict):
                                ev_obj = {}
                            ev_obj["segment_integrity"] = seg_check
                            rec.evidence_json = json.dumps(ev_obj, ensure_ascii=False)
                            if rec.task_id:
                                auto_healed_task_ids.add(rec.task_id)
                            item_plan["current_category"] = "download"
                            item_plan["next_step"] = "goto_download"
                            item_plan["auto_routed_to_download"] = True
                            item_plan["block_reason"] = (
                                f"第 {inc_eps_sorted} 集仅存残缺分段 ({brief_parts})，缺少完整正片，已自动转入「缺集待补」排队寻源"
                            )
                        else:
                            item_plan["block_reason"] = (
                                f"第 {inc_eps_sorted} 集仅存残缺分段 ({brief_parts})，缺少完整正片或配对分段"
                            )
                            item_plan["next_step"] = _resolve_blocked_next_step(
                                "download" if rec.status == "download_needed" else work_cat
                            )
                        item_plan["conflict_files"] = seg_check["incomplete_files"][:4]
                    else:
                        unnum_samples = ", ".join(seg_check["unnumbered_segment_files"][:2])
                        item_plan["block_reason"] = f"源季含无法识别集号的分段视频 ({unnum_samples})，安全暂停"
                        item_plan["conflict_files"] = seg_check["unnumbered_segment_files"][:4]
                        item_plan["next_step"] = _resolve_blocked_next_step(work_cat)
                    item_plan["can_force_archive"] = True
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                force_bypass_notes.append("残缺分段文件核对")

            if existing_season:
                merge_plan = _plan_cross_library_incremental_merge(
                    regular_contents,
                    dest_season_files,
                    rec.season_number,
                    source_season_path=source_season_path,
                    target_season_path=existing_season_path,
                    is_force=is_force,
                )
                dup_videos = merge_plan["hard_dup_videos"]
                ep_conflicts = merge_plan["ep_conflicts"]
                if dup_videos:
                    item_plan["block_reason"] = merge_plan["hard_dup_reason"]
                    item_plan["conflict_files"] = dup_videos
                    item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                    blocked_ids.append(rec.id)
                    items.append(item_plan)
                    continue
                if ep_conflicts:
                    if not is_force:
                        c0 = ep_conflicts[0]
                        item_plan["block_reason"] = (
                            f"同集异名冲突：第 {c0['episodes']} 集在目标季已有不同版本 ({c0['target_file']})，已安全拦截"
                        )
                        item_plan["conflict_files"] = [c0["source_file"], c0["target_file"]]
                        item_plan["can_force_archive"] = True
                        item_plan["summary_lines"] = [f"✗ {item_plan['block_reason']}"]
                        blocked_ids.append(rec.id)
                        items.append(item_plan)
                        continue
                    c0 = ep_conflicts[0]
                    force_bypass_notes.append(f"同集异名多版本共存(第 {c0['episodes']} 集)")

                if merge_plan["overlap_episodes"]:
                    item_plan["mode_label"] = "增量去重合并"
                item_plan["overlap_episodes"] = merge_plan["overlap_episodes"]
                item_plan["redundant_files_to_clean"] = merge_plan["redundant_files_to_clean"]
                item_plan["target_existing_files"] = merge_plan["target_existing_files"]
                item_plan["expected_retained"].extend(merge_plan["expected_retained"])
                item_plan["regular_files_to_move"].extend(merge_plan["regular_files_to_move"])
            else:
                actual_target_season = f"{norm_target_parent}/{season_dir_name}"
                item_plan["target_path"] = actual_target_season
                item_plan["mode"] = "preserve_versions" if preserve_versions else "full_season_move"
                item_plan["mode_label"] = "保留全部版本归档" if preserve_versions else "整季移入"
                for sf in regular_contents:
                    if sf.get("isDirectory"):
                        continue
                    sf_name = sf.get("name", "")
                    if not sf_name:
                        continue
                    item_plan["regular_files_to_move"].append({
                        "name": sf_name,
                        "path": sf.get("path") or f"{source_season_path}/{sf_name}",
                        "target_path": f"{actual_target_season}/{sf_name}",
                        "size": sf.get("size", 0),
                        "is_video": is_video_file(sf_name),
                    })

            if special_files_to_move:
                item_plan["specials_target_path"] = target_s0_path
                for sp in special_files_to_move:
                    sp_name = sp.get("name", "")
                    item_plan["special_files_to_move"].append({
                        "name": sp_name,
                        "path": sp.get("path") or f"{source_season_path}/{sp_name}",
                        "target_path": f"{target_s0_path}/{sp_name}",
                        "size": sp.get("size", 0),
                        "is_video": is_video_file(sp_name),
                    })

            root_files = []
            root_verified = False
            # 检查源剧根目录预期留源与公共资产 (A01, A02, A12 — 移除保留版本永久跳过剧根规则，批次后统一合并计算)
            if not is_flat_show and norm_src_show:
                if norm_src_show in show_root_cache:
                    root_verified, show_items = show_root_cache[norm_src_show]
                else:
                    try:
                        show_items = checked_listing(await cd2.list_files(norm_src_show, force_refresh=True), norm_src_show)
                        root_verified = True
                    except Exception:
                        show_items = []
                        root_verified = False
                    show_root_cache[norm_src_show] = (root_verified, show_items)
                from app.core.auxiliary_inventory import is_scrape_artwork_subdir

                other_subdirs = [
                    d.get("name", "")
                    for d in show_items
                    if d.get("isDirectory")
                    and d.get("name", "") != "合并保留"
                    and not is_scrape_artwork_subdir(d.get("name", ""))
                    and d.get("name", "").lower() != season_dir_name.lower()
                ]
                root_files = [f for f in show_items if not f.get("isDirectory") and f.get("name")]
                if not root_verified:
                    item_plan["show_root_note"] = "源剧根读取未完成，本次保留剧集外层（归档后生成外层待收尾）"
                elif other_subdirs:
                    item_plan["will_cleanup_show_root"] = False
                    item_plan["show_root_note"] = f"源剧根还有 {', '.join(other_subdirs[:3])}，剧根及公共海报将留源"
                    for rf in root_files:
                        item_plan["expected_retained"].append({
                            "name": rf.get("name", ""),
                            "path": rf.get("path") or f"{norm_src_show}/{rf.get('name', '')}",
                            "scope": "show_root",
                            "reason": f"源剧根仍有其他目录 ({', '.join(other_subdirs[:2])})，公共资料留源",
                        })
                else:
                    from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp
                    from app.services.show_root_cleanup_service import is_active_download_temp_file

                    known_root = [rf.get("name", "") for rf in root_files if _is_known_show_public_asset(rf.get("name", ""))]
                    unknown_root = [
                        rf for rf in root_files
                        if is_active_download_temp_file(rf.get("name", ""))
                        or is_video_file(rf.get("name", ""))
                        or is_subtitle_file(rf.get("name", ""))
                        or not (_is_known_show_public_asset(rf.get("name", "")) or is_ignorable_junk_or_scrape_temp(rf.get("name", "")))
                    ]
                    if unknown_root:
                        item_plan["will_cleanup_show_root"] = False
                        item_plan["show_root_note"] = f"源剧根含待核实或活跃下载文件 ({', '.join(u.get('name','') for u in unknown_root[:2])})，将安全留源"
                        for u in unknown_root:
                            item_plan["expected_retained"].append({
                                "name": u.get("name", ""),
                                "path": u.get("path") or f"{norm_src_show}/{u.get('name', '')}",
                                "scope": "show_root",
                                "reason": "未知或活跃剧根文件安全留源",
                            })
                    else:
                        item_plan["will_cleanup_show_root"] = True
                        item_plan["public_assets_to_migrate"] = known_root
                        item_plan["show_root_note"] = (
                            f"本季为源剧根最后一季，将同步公共资产 ({', '.join(known_root[:3]) or '无'}) 并回收空剧根"
                        )

            # 生成确认窗摘要说明
            if is_force:
                item_plan["mode_label"] = f"强制归档 · {item_plan['mode_label']}"
            reg_vid_count = sum(1 for x in item_plan["regular_files_to_move"] if x.get("is_video"))
            reg_total_count = len(item_plan["regular_files_to_move"])
            summary_lines = []
            if item_plan.get("archive_alias_rename"):
                ar_info = item_plan["archive_alias_rename"]
                item_plan["mode_label"] = f"异名目录对齐 · {item_plan['mode_label']}"
                summary_lines.append(
                    f"↻ 【异名归档目录自动对齐】将先把归档库现有目录「{ar_info['old_name']}」重命名为「{ar_info['new_name']}」（保留已有季度），再归档本季，防止同剧拆成两个目录"
                )
            if item_plan["mode"] == "incremental_merge":
                summary_lines.append(
                    f"✓ 【{item_plan['mode_label']}】{reg_vid_count} 个正片视频（共 {reg_total_count} 个文件）将移入已有 {posixpath.basename(item_plan['target_path'])}；目标原有 {len(item_plan['target_existing_files'])} 个文件 100% 保留"
                )
                if item_plan["redundant_files_to_clean"]:
                    red_vid_cnt = sum(1 for x in item_plan["redundant_files_to_clean"] if x.get("is_video"))
                    red_aux_cnt = len(item_plan["redundant_files_to_clean"]) - red_vid_cnt
                    if item_plan["overlap_episodes"]:
                        summary_lines.append(
                            f"• 跨库重叠自动去重：第 {item_plan['overlap_episodes']} 集归档库已存在，核验全季入库齐全后将清理源端重复视频 {red_vid_cnt} 个及冗余刮削 {red_aux_cnt} 项"
                        )
                    elif red_aux_cnt > 0:
                        summary_lines.append(
                            f"• 同名标准刮削清理：目标季已存在同名海报/NFO，入库后将清理源端冗余刮削 {red_aux_cnt} 项以回收空目录"
                        )
            else:
                summary_lines.append(
                    f"✓ 【{item_plan['mode_label']}】{reg_vid_count} 个正片视频（共 {reg_total_count} 个文件）将整季移至 {item_plan['target_path']}"
                )
            if is_force:
                bypass_desc = "、".join(force_bypass_notes) if force_bypass_notes else "人工复核确认"
                summary_lines.append(
                    f"⚡ 人工复核强制归档：已放行「{bypass_desc}」，严格保持同名零覆盖与双端核验"
                )
            if not preserve_versions and seg_check.get("has_any_segment_tag") and seg_check.get("summary_note"):
                summary_lines.append(f"• 智能分段核验：{seg_check['summary_note']}")
            bonus_eps = _extract_adjacent_bonus_episodes(rec)
            if bonus_eps:
                summary_lines.append(
                    f"• 附随扩展集一并归档：本地含集号 {bonus_eps[:5]}（资料收录 {rec.total_episodes} 集），将随本季完整移入目标库"
                )
            if item_plan["special_files_to_move"]:
                sp_vid_count = sum(1 for x in item_plan["special_files_to_move"] if x.get("is_video"))
                summary_lines.append(
                    f"• 先导特辑分流：{sp_vid_count} 部特辑（共 {len(item_plan['special_files_to_move'])} 个文件）将移入 {item_plan['specials_target_path']}"
                )
            if emby_extra_plans:
                sample_extra = emby_extra_plans[0]
                item_plan["emby_extras_to_normalize"] = [
                    {"old_name": ep_p["old_name"], "new_name": ep_p["new_name"], "target_subdir": "extras"}
                    for ep_p in emby_extra_plans
                ]
                summary_lines.append(
                    f"• 彩蛋花絮智能命名：{len(emby_extra_plans)} 部越界/无集号花絮将按 Emby 规范移入 extras 目录（如 {sample_extra['new_name']}）"
                )
            if item_plan["expected_retained"]:
                ret_names = ", ".join(x["name"] for x in item_plan["expected_retained"][:3])
                summary_lines.append(
                    f"• 预期留源：{len(item_plan['expected_retained'])} 项保留在源端 ({ret_names})"
                )
            if item_plan["show_root_note"]:
                summary_lines.append(f"• 源剧根处理：{item_plan['show_root_note']}")
            if assoc_dirs:
                summary_lines.append(f"• 关联互补源目录：共 {len(assoc_dirs) + 1} 个源目录共同参与本季归档")

            item_plan["executable"] = True
            item_plan["state"] = "executable"
            item_plan["next_step"] = "confirm_archive"
            item_plan["summary_lines"] = summary_lines
            item_plan["snapshot"] = {
                "root_files": _directory_inventory_snapshot(root_files),
                "specials_inventory": _directory_inventory_snapshot(s0_existing),
                "specials_dir": _directory_inventory_snapshot(candidate_s0_dirs),
                "alias_inventory": _directory_inventory_snapshot(target_parent_files) if archive_alias_rename else None,
                "source_inventory": source_snapshot,
                "target_inventory": _directory_inventory_snapshot(dest_season_files),
                "configured_target": norm_archive_target,
                "season_dir_id": str((existing_season or {}).get("id") or ""),
                "source_file_names": sorted(f.get("name", "") for f in contents if not f.get("isDirectory") and f.get("name")),
                "target_season_exists": bool(existing_season),
                "target_file_names": sorted(f.get("name", "") for f in dest_season_files if not f.get("isDirectory") and f.get("name")),
                "candidate_count": len(candidate_seasons),
            }
            executable_ids.append(rec.id)
            items.append(item_plan)

    finally:
        await cd2.close()

    from app.services.show_root_cleanup_service import consolidate_archive_preview_show_roots

    show_root_plans = consolidate_archive_preview_show_roots(
        items, show_root_cache, _is_known_show_public_asset
    )

    if auto_healed_task_ids:
        for healed_tid in auto_healed_task_ids:
            await _refresh_task_summary(healed_tid, db)
        await db.commit()

    plan_id = ""
    if executable_ids:
        payload = {
            "task_id": task_id, "force_archive": is_force,
            "items_by_id": {it["season_record_id"]: it for it in items if it["executable"]},
            "show_root_plans": show_root_plans,
        }
        plan_id = media_plans.new_plan_id()
        await media_plans.save_plans(db, "archive_preview", [(plan_id, task_id, payload)])
        await db.commit()

    return {
        "ok": len(executable_ids) > 0,
        "message": f"{'强制归档' if is_force else ''}预检完成：{len(executable_ids)} 季可执行，{len(blocked_ids)} 季受阻",
        "plan_id": plan_id,
        "task_id": body.task_id or (expanded_records[0].task_id if expanded_records else ""),
        "force_archive": is_force,
        "total_selected": len(items),
        "executable_count": len(executable_ids),
        "blocked_count": len(blocked_ids),
        "executable_ids": executable_ids,
        "blocked_ids": blocked_ids,
        "missing_ids": missing_ids,
        "items": items,
        "show_root_plans": list(show_root_plans.values()),
    }


@router.post("/execute", response_model=ArchiveExecuteResponse)
async def execute_archive(
    body: _ArchiveRequest,
    db: AsyncSession = Depends(get_db),
) -> ArchiveExecuteResponse:
    """执行归档 — 将选中的剧季按季移动到归档目录，具备前置零写入冲突拦截、同季增量合并、先导片分流与逐季结构化回执。"""
    from uuid import uuid4
    from app.core.season_classifier import build_work_key

    if not body.season_record_ids:
        return ArchiveExecuteResponse(ok=False, message="未选择任何项目")

    settings = get_settings()
    if not settings.archive_root:
        return ArchiveExecuteResponse(ok=False, message="未配置归档目录 (MF_ARCHIVE_ROOT)")

    batch_id = body.batch_id or f"batch_{uuid4().hex[:12]}"
    plan_id = body.plan_id or ""
    saved_plan = await media_plans.load_plan(db, plan_id, "archive_preview")
    if not saved_plan or not set(body.season_record_ids) <= saved_plan["items_by_id"].keys():
        return ArchiveExecuteResponse(ok=False, message="归档预检无效、已过期或未包含所选季，请更新预览")
    is_force = saved_plan["force_archive"]
    if "force_archive" in body.model_fields_set and body.force_archive != is_force:
        return ArchiveExecuteResponse(ok=False, message="归档模式已变化，请更新预览")

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    fetched = list(result.scalars().all())
    by_id = {r.id: r for r in fetched}
    missing_ids = [rid for rid in body.season_record_ids if rid not in by_id]
    ordered_records = [by_id[rid] for rid in body.season_record_ids if rid in by_id]

    if not ordered_records:
        return ArchiveExecuteResponse(
            ok=False,
            message="未找到匹配的季度记录",
            batch_id=batch_id,
            plan_id=plan_id,
            missing_ids=missing_ids,
        )

    records = ordered_records

    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    norm_archive_root = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""

    cd2 = CloudDrive2Client()
    success_count = 0
    errors: list[str] = []
    affected_tasks: set[str] = set()
    season_results: list[dict] = []

    def _make_receipt(
        rec: SeasonRecord,
        outcome: str,
        message: str,
        *,
        mode: str = "full_season_move",
        target_path: str = "",
        moved_files: list[str] | None = None,
        moved_specials: list[str] | None = None,
        specials_target_path: str = "",
        retained_items: list[dict] | None = None,
        unverified_items: list[str] | None = None,
        cleanup_result: dict | None = None,
        next_step: str = "done",
        already_done: bool = False,
    ) -> dict:
        return {
            "season_record_id": rec.id,
            "task_id": rec.task_id,
            "work_key": build_work_key(rec),
            "show_name": rec.show_name,
            "season_number": rec.season_number,
            "outcome": outcome,
            "mode": mode,
            "source_path": rec.season_path,
            "target_path": target_path or (rec.archive_target_path or ""),
            "moved_files": moved_files or [],
            "moved_specials": moved_specials or [],
            "specials_target_path": specials_target_path,
            "retained_items": retained_items or [],
            "unverified_items": unverified_items or [],
            "cleanup_result": cleanup_result or {},
            "message": message,
            "next_step": next_step,
            "already_done": already_done,
            "force_archive": is_force,
        }

    def save_receipt(receipt):
        db.add(OperationLog(task_id=receipt["task_id"], season_record_id=receipt["season_record_id"],
            action="archive_receipt", status=receipt["outcome"][:16],
            detail_json=json.dumps({**receipt, "batch_id": batch_id, "plan_id": plan_id}, ensure_ascii=False)))

    recorded_receipts = set()
    # 按 (norm_src_show, norm_target_parent) 分组，落实同剧串行、跨剧受控并发
    show_groups: dict[tuple[str, str], list[SeasonRecord]] = {}
    previous_logs = (await db.scalars(
        select(OperationLog).where(
            OperationLog.action == "archive_receipt",
            OperationLog.task_id == saved_plan["task_id"],
            func.json_extract(OperationLog.detail_json, "$.plan_id") == plan_id,
        ).order_by(OperationLog.created_at, literal_column("rowid"))
    )).all()
    completed = {}
    for row in previous_logs:
        detail = json.loads(row.detail_json)
        if detail.get("outcome") in ("archived", "archived_pending_cleanup"):
            completed[row.season_record_id] = detail

    target_receipts = {r["target_path"]: r for r in completed.values() if r.get("target_snapshot") is not None}
    from collections import Counter
    target_counts = Counter(i["target_path"] for i in saved_plan["items_by_id"].values())
    shared_targets = {path for path, count in target_counts.items() if count > 1}
    contexts = await _batch_work_contexts(db, records)
    for rec in records:
        # 幂等防重：若同一确认计划重复提交或该季已完成归档 (A11)
        if rec.id in completed:
            prev_receipt = dict(completed[rec.id])
            prev_receipt["already_done"] = True
            season_results.append(prev_receipt)
            success_count += 1
            continue
        if rec.status == "archived":
            receipt = _make_receipt(
                rec,
                "archived",
                f"{rec.show_name} S{rec.season_number:02d}: 已完成归档（重复提交幂等返回）",
                target_path=rec.archive_target_path or "",
                already_done=True,
            )
            season_results.append(receipt)
            success_count += 1
            continue

        from app.core.season_classifier import TERMINAL_STATUSES
        work_context = contexts.get(rec.id, {})
        work_cat = work_context.get("main_category", "")
        blocked_step = _resolve_blocked_next_step(work_cat)

        if rec.status in TERMINAL_STATUSES:
            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 当前状态为 {rec.status}，跳过"
            errors.append(err_msg)
            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="done"))
            continue

        source_season_path = rec.season_path or ""
        norm_src_season = posixpath.normpath(source_season_path) if source_season_path else ""
        norm_src_show = posixpath.normpath(rec.show_path or posixpath.dirname(norm_src_season)) if norm_src_season else ""

        archive_target = rec.archive_target_path
        if not archive_target:
            if norm_source_root and norm_src_season.startswith(norm_source_root + "/"):
                relative = norm_src_season[len(norm_source_root):]
                archive_target = norm_archive_root + relative
            else:
                archive_target = ""

        if not archive_target:
            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 无法自动计算归档路径"
            errors.append(err_msg)
            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step=blocked_step))
            continue

        norm_archive_target = posixpath.normpath(archive_target)
        norm_target_parent = posixpath.dirname(norm_archive_target)

        # 路径安全硬红线核验（任何模式下均不可绕过）
        path_err = ""
        if norm_source_root and not norm_src_season.startswith(norm_source_root + "/"):
            path_err = f"{rec.show_name} S{rec.season_number:02d}: 源路径不在受控源根目录下"
        elif norm_archive_root and not norm_archive_target.startswith(norm_archive_root + "/"):
            path_err = f"{rec.show_name} S{rec.season_number:02d}: 归档目标不在受控归档根目录下"
        elif norm_src_season == norm_archive_target:
            path_err = f"{rec.show_name} S{rec.season_number:02d}: 源目录与目标目录相同，安全拦截"
        elif norm_archive_target.startswith(norm_src_season + "/") or norm_src_season.startswith(norm_archive_target + "/"):
            path_err = f"{rec.show_name} S{rec.season_number:02d}: 源目录与目标目录互相包含，安全拦截"
        elif norm_src_show == norm_target_parent:
            path_err = f"{rec.show_name}: 源剧集与目标剧集目录相同，安全拦截"

        item = saved_plan["items_by_id"][rec.id]
        if not norm_source_root or (
            rec.task_id != saved_plan["task_id"] or rec.task_id != item["task_id"]
            or norm_src_season != item["source_path"] or norm_src_show != item["show_path"]
            or norm_archive_target != item["snapshot"]["configured_target"]
            or build_work_key(rec) != item["work_key"]
        ):
            path_err = "任务、作品季或目录已变化，请更新预览"
        if path_err:
            errors.append(path_err)
            season_results.append(_make_receipt(rec, "blocked", path_err, next_step=blocked_step))
            continue

        conflict_info = json.loads(rec.conflict_json or "{}") if getattr(rec, "conflict_json", None) else {}
        if isinstance(conflict_info, dict) and conflict_info.get("blocking") and not is_force:
            err_msg = (
                f"{rec.show_name} S{rec.season_number:02d}: 存在身份/归属冲突 ({conflict_info.get('reason') or conflict_info.get('type')})，安全拦截归档"
            )
            errors.append(err_msg)
            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step=blocked_step))
            continue

        from app.core.season_classifier import is_airing_protected as _is_airing_protected_exec
        if work_cat == "airing" or rec.status == "airing" or work_context.get("airing_protected") or _is_airing_protected_exec(rec):
            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 当前作品季处于「连载留源」或排期待更新保护状态，安全拦截归档"
            errors.append(err_msg)
            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="stay_in_airing"))
            continue

        is_normal_archive_eligible = (
            rec.status in ("archive_ready", "period_ready")
            or work_cat == "archive"
        )
        if not is_normal_archive_eligible and not is_force and item["target_path"] not in shared_targets:
            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 当前状态为 {rec.status}，跳过"
            errors.append(err_msg)
            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step=blocked_step))
            continue

        key = (norm_src_show, norm_target_parent)
        show_groups.setdefault(key, []).append(rec)

    try:
        for (norm_src_show, norm_target_parent), show_seasons in show_groups.items():
            # 多目录/异名目录组级安全门禁（含实时漂移/目标失效检测；人工复核强制归档可按当前目标路径放行）
            if not is_force:
                blocked_group = None
                for rec_probe in show_seasons:
                    blocked_group = await find_blocking_group_for_record(
                        db, rec_probe, cd2_client=cd2, operation="execute_archive"
                    )
                    if blocked_group is not None:
                        break
                if blocked_group is not None:
                    msg_reason = blocked_group.invalidated_reason or "请先查看目录内容并确认目标归档目录或标记有意共存"
                    err_msg = (
                        f"{show_seasons[0].show_name}: 存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），已暂停自动归档 — {msg_reason}"
                    )
                    errors.append(err_msg)
                    for r_blk in show_seasons:
                        season_results.append(
                            _make_receipt(r_blk, "blocked", err_msg, next_step="goto_review")
                        )
                    await db.commit()
                    continue

            # 认领规范化的源剧根路径和实际目标剧根路径锁
            locks = await _acquire_show_locks([norm_src_show, norm_target_parent])
            receipt_start = len(season_results)
            has_successful_regular_archive = False
            is_flat_show = False
            show_archived_receipts: list[dict] = []

            try:
                for rec in show_seasons:
                    # 锁内二次检查状态（防并发重复执行）
                    await db.refresh(rec)
                    current_context = await get_record_work_context(db, rec)
                    if rec.status == "airing" or current_context.get("airing_protected"):
                        msg = "本季正在连载或待播，保留源文件"
                        errors.append(msg)
                        season_results.append(_make_receipt(rec, "blocked", msg, next_step="stay_in_airing"))
                        continue
                    if rec.status == "archived":
                        receipt = _make_receipt(
                            rec,
                            "archived",
                            f"{rec.show_name} S{rec.season_number:02d}: 已完成归档（并发幂等返回）",
                            target_path=rec.archive_target_path or "",
                            already_done=True,
                        )
                        season_results.append(receipt)
                        success_count += 1
                        continue

                    item = saved_plan["items_by_id"][rec.id]
                    current_target = rec.archive_target_path or norm_archive_root + (rec.season_path or "")[len(norm_source_root):]
                    if (rec.task_id != item["task_id"] or rec.season_path != item["source_path"]
                            or posixpath.normpath(rec.show_path or posixpath.dirname(rec.season_path)) != norm_src_show
                            or posixpath.normpath(current_target) != item["snapshot"]["configured_target"]
                            or build_work_key(rec) != item["work_key"]
                            or rec.status in TERMINAL_STATUSES
                            or (not is_force and current_context.get("main_category") != "archive"
                                and rec.status not in ("archive_ready", "period_ready")
                                and item["target_path"] not in target_receipts)):
                        msg = "确认后作品季、路径或归档条件发生变化，请更新预览"
                        errors.append(msg)
                        season_results.append(_make_receipt(rec, "blocked", msg, next_step="retry_preview"))
                        continue
                    source_season_path = rec.season_path
                    norm_src_season = posixpath.normpath(source_season_path)
                    is_flat_show = (norm_src_show == norm_src_season)

                    archive_target = rec.archive_target_path
                    if not archive_target:
                        relative = norm_src_season[len(norm_source_root):]
                        archive_target = norm_archive_root + relative
                    norm_archive_target = posixpath.normpath(archive_target)
                    target_parent = norm_target_parent
                    season_dir_name = posixpath.basename(norm_src_season)

                    try:
                        contents = await cd2.list_files(source_season_path, force_refresh=True)
                    except Exception as list_src_err:
                        err_msg = f"{rec.show_name} S{rec.season_number:02d}: 列出源季目录失败 ({list_src_err})"
                        errors.append(err_msg)
                        season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="retry_preview"))
                        continue

                    src_non_dir_files = [f for f in contents if not f.get("isDirectory") and f.get("name")]
                    src_video_files = [f for f in src_non_dir_files if is_video_file(f.get("name", ""))]
                    if not src_video_files:
                        err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源季目录未检测到可迁入的视频文件，安全停止"
                        errors.append(err_msg)
                        season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="retry_preview"))
                        continue

                    preserve_versions = rec.status == "period_ready"
                    if preserve_versions and not is_force:
                        from app.clients.moviepilot import MoviePilotClient
                        from app.core.inspector import run_inspection
                        mp = MoviePilotClient()
                        try:
                            verified = await run_inspection(rec.task_id, rec.show_path, cd2, mp,
                                                            archive_root=settings.archive_root,
                                                            global_source_root=settings.source_root)
                            if not any(s.season_path == source_season_path and s.status == "period_ready"
                                       and s.archive_target_path == rec.archive_target_path for s in verified.seasons):
                                err_msg = f"{rec.show_name}：全季分段或归档位置已变化，请重新初检"
                                errors.append(err_msg)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, mode="preserve_versions", next_step="recheck"))
                                continue
                        finally:
                            await mp.close()

                    if not preserve_versions and not is_force:
                        exec_seg_check = analyze_regular_segment_integrity(
                            contents, rec.season_number, rec.total_episodes
                        )
                        if not exec_seg_check["is_complete"]:
                            # 只读检查已有目标季是否存在互补分段或完整正片（零写入，不调用 mkdir）
                            try:
                                ro_tgt_parent = await cd2.list_files(target_parent, force_refresh=True)
                            except Exception:
                                ro_tgt_parent = []
                            ro_cand_seasons = [
                                f for f in ro_tgt_parent if f.get("isDirectory") and (
                                    _parse_season_number(f.get("name", "")) == rec.season_number
                                    or f.get("name", "").lower() == season_dir_name.lower()
                                )
                            ]
                            if len(ro_cand_seasons) == 1:
                                ro_s_path = ro_cand_seasons[0].get("path") or f"{target_parent}/{ro_cand_seasons[0].get('name')}"
                                try:
                                    ro_dest_files = await cd2.list_files(ro_s_path, force_refresh=True)
                                except Exception:
                                    ro_dest_files = []
                                if ro_dest_files:
                                    exec_seg_check = analyze_regular_segment_integrity(
                                        contents + ro_dest_files, rec.season_number, rec.total_episodes
                                    )
                        if not exec_seg_check["is_complete"]:
                            if exec_seg_check["incomplete_episodes"]:
                                inc_eps_sorted = sorted(exec_seg_check["incomplete_episodes"].keys())
                                brief_parts = format_incomplete_segments_brief(exec_seg_check["incomplete_episodes"])
                                if rec.season_finished and rec.total_episodes and rec.status == "archive_ready":
                                    try:
                                        old_rec_eps = [
                                            int(x)
                                            for x in json.loads(rec.recognized_episodes_json or "[]")
                                            if str(x).isdigit() and int(x) > 0
                                        ]
                                    except Exception:
                                        old_rec_eps = []
                                    inc_set = set(inc_eps_sorted)
                                    healed_rec_eps = sorted(e for e in old_rec_eps if e not in inc_set)
                                    healed_missing = sorted(
                                        (set(range(1, int(rec.total_episodes) + 1)) - set(healed_rec_eps)) | inc_set
                                    )
                                    rec.recognized_episodes_json = json.dumps(healed_rec_eps)
                                    rec.missing_episodes_json = json.dumps(healed_missing)
                                    rec.status = "download_needed"
                                    rec.status_detail = (
                                        f"已完结但缺 {len(healed_missing)} 集: {healed_missing}"
                                        f"（源端 {brief_parts} 缺少完整正片，已自动转入「缺集待补」寻源补齐）"
                                    )
                                    affected_tasks.add(rec.task_id)
                                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 第 {inc_eps_sorted} 集仅存残缺分段 ({brief_parts})，已自动转入「缺集待补」"
                                    errors.append(err_msg)
                                    season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_download"))
                                    continue
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 第 {inc_eps_sorted} 集仅存残缺分段 ({brief_parts})，缺少完整正片"
                            else:
                                unnum_samples = ", ".join(exec_seg_check["unnumbered_segment_files"][:2])
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源季含无法识别集号的分段视频 ({unnum_samples})"
                            errors.append(err_msg)
                            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_anomaly"))
                            continue

                    try:
                        plan_snap = item["snapshot"]
                        if await _source_tree_snapshot(cd2, source_season_path, contents) != plan_snap["source_inventory"]:
                            raise ValueError("预检后源季目录文件已变化，请重新预检")
                        exec_alias_info = await _inspect_archive_alias_dir_alignment(
                            db, cd2, rec, target_parent, is_force=is_force
                        ) if not is_flat_show else {"status": "none"}
                        if exec_alias_info["status"].startswith("blocked_"):
                            raise ValueError(exec_alias_info["block_reason"])
                        physical_parent = exec_alias_info.get("alias_path", target_parent)
                        expected_alias = (item.get("archive_alias_rename") or {}).get("old_path")
                        if expected_alias != exec_alias_info.get("alias_path"):
                            raise ValueError("预检后归档目录名称或位置已变化，请重新预检")
                        physical_listing = await _read_optional_archive_dir(cd2, physical_parent)
                        target_parent_files_cache = [
                            {**f, "path": posixpath.join(target_parent, f["name"])}
                            for f in physical_listing
                        ]

                        if plan_snap["alias_inventory"] is not None and _directory_inventory_snapshot(target_parent_files_cache) != plan_snap["alias_inventory"]:
                            raise ValueError("待对齐的归档剧根内容已变化，请重新预检")
                        # 1. 只读识别先导特辑、越界彩蛋花絮与常规内容（严禁在冲突检查前写入！）
                        spec_info = _identify_specials_in_season(
                            contents, target_parent, target_parent_files_cache or []
                        )
                        exec_emby_extras = _identify_emby_extras_in_season(
                            spec_info["regular_contents"], rec.show_name, rec.season_number, rec.total_episodes
                        )
                        regular_contents = exec_emby_extras["remaining_contents"]
                        special_files_to_move = spec_info["special_files_to_move"]
                        target_s0_path = spec_info["target_s0_path"]
                        candidate_s0_dirs = spec_info["candidate_s0_dirs"]

                        # 2. 跨季与平铺未隔离检查 (A07)：平铺子目录属硬红线，独立季目录跨季命名标记在强制归档时可放行
                        cross_items = _find_cross_season_or_unisolated_items(
                            regular_contents, rec.season_number, is_flat_show
                        )
                        if cross_items:
                            unisolated_subdirs = [x for x in cross_items if x.startswith("子目录:")]
                            if unisolated_subdirs or not is_force:
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源目录存在跨季或未隔离内容 ({', '.join(cross_items[:3])})，安全拦截"
                                log.warning(err_msg)
                                errors.append(err_msg)
                                rec.status = "review_needed"
                                rec.status_detail = err_msg
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_anomaly"))
                                continue

                        # 3. 【P0: 目标季匹配多个候选时停止，展示候选路径，此时 E00 尚未移动 (A05)】
                        candidate_seasons = [
                            f for f in target_parent_files_cache if f.get("isDirectory") and (
                                _parse_season_number(f.get("name", "")) == rec.season_number or
                                f.get("name", "").lower() == season_dir_name.lower()
                            )
                        ]
                        if len(candidate_seasons) > 1:
                            candidate_paths = [f.get("path") or f"{target_parent}/{f.get('name')}" for f in candidate_seasons]
                            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 目标匹配到多个候选季目录 ({', '.join(candidate_paths)})，安全停止"
                            log.warning(err_msg)
                            errors.append(err_msg)
                            rec.status = "review_needed"
                            rec.status_detail = err_msg
                            affected_tasks.add(rec.task_id)
                            season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_anomaly"))
                            continue

                        existing_season = candidate_seasons[0] if candidate_seasons else None
                        if existing_season and preserve_versions and not is_force:
                            err_msg = f"{rec.show_name}：目标季已存在，保留版本归档已停止"
                            errors.append(err_msg)
                            season_results.append(_make_receipt(rec, "blocked", err_msg, mode="preserve_versions", next_step="recheck"))
                            continue

                        prior = target_receipts.get(item["target_path"]) if item["target_path"] in shared_targets else None
                        if not prior and (
                            bool(existing_season) != plan_snap["target_season_exists"]
                            or str((existing_season or {}).get("id") or "") != plan_snap["season_dir_id"]
                            or (existing_season and existing_season["path"] != item["target_path"])
                        ):
                            raise ValueError("预检后目标季目录已变化，请重新预检")

                        if prior and existing_season is None:
                            raise ValueError("同计划先前迁入的目标季已消失，请重新预检")

                        # 5. 若存在已有目标季，先读取目标季并完成跨库增量与冲突规划（在移动 E00 之前！A05, A07, v2.5.90）
                        dest_season_files: list[dict] = []
                        existing_season_path = ""
                        inc_merge_plan: dict[str, Any] | None = None
                        if existing_season:
                            existing_season_path = existing_season.get("path") or f"{target_parent}/{existing_season.get('name')}"
                            try:
                                physical_season = posixpath.join(physical_parent, existing_season["name"])
                                dest_season_files = await cd2.list_files(physical_season, force_refresh=True)
                            except Exception as dest_read_err:
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 读取目标同季目录失败 ({dest_read_err})"
                                errors.append(err_msg)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, mode="incremental_merge", next_step="retry_preview"))
                                continue

                            expected_inventory = prior["target_snapshot"] if prior else plan_snap["target_inventory"]
                            if existing_season_path != item["target_path"] or _directory_inventory_snapshot(dest_season_files) != expected_inventory:
                                raise ValueError("预检后目标季目录文件已变化，请重新预检")

                            inc_merge_plan = _plan_cross_library_incremental_merge(
                                regular_contents,
                                dest_season_files,
                                rec.season_number,
                                source_season_path=source_season_path,
                                target_season_path=existing_season_path,
                                is_force=is_force,
                            )
                            approved_deletions = {x["path"] for x in item["redundant_files_to_clean"]}
                            if any(x["path"] not in approved_deletions for x in inc_merge_plan["redundant_files_to_clean"]):
                                raise ValueError("同季增量合并将增加未确认的清理对象，请更新预览")
                            duplicate_videos = inc_merge_plan["hard_dup_videos"]
                            same_ep_conflicts = inc_merge_plan["ep_conflicts"]
                            if duplicate_videos:
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: {inc_merge_plan['hard_dup_reason']}"
                                log.warning(err_msg)
                                errors.append(err_msg)
                                rec.status = "conflict"
                                rec.status_detail = inc_merge_plan["hard_dup_reason"]
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, mode="incremental_merge", target_path=existing_season_path, next_step="goto_anomaly"))
                                continue

                            if same_ep_conflicts and not is_force:
                                c0 = same_ep_conflicts[0]
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 同集异名冲突，目标已存在第 {c0['episodes']} 集的不同文件 ({c0['target_file']})，已安全拦截"
                                log.warning(err_msg)
                                errors.append(err_msg)
                                rec.status = "conflict"
                                rec.status_detail = err_msg
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, mode="incremental_merge", target_path=existing_season_path, next_step="goto_anomaly"))
                                continue

                        if _directory_inventory_snapshot(candidate_s0_dirs) != plan_snap["specials_dir"]:
                            raise ValueError("预检后特别篇目录已变化，请重新预检")
                        # 6. 若含先导特辑，先完成特别篇目录歧义与同名冲突检查 (A05)
                        if special_files_to_move:
                            if len(candidate_s0_dirs) > 1:
                                s0_paths = [d.get("path") or f"{target_parent}/{d.get('name')}" for d in candidate_s0_dirs]
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 目标存在多个特别篇候选目录 ({', '.join(s0_paths)})，安全停止"
                                errors.append(err_msg)
                                rec.status = "review_needed"
                                rec.status_detail = err_msg
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_anomaly"))
                                continue
                            if len(candidate_s0_dirs) == 1:
                                try:
                                    physical_s0 = posixpath.join(physical_parent, posixpath.basename(target_s0_path))
                                    s0_existing = await cd2.list_files(physical_s0, force_refresh=True)
                                except Exception as exc:
                                    raise ValueError("目标特别篇目录未完成核验，请重新预检") from exc
                                if _directory_inventory_snapshot(s0_existing) != plan_snap["specials_inventory"]:
                                    raise ValueError("预检后特别篇目录内容已变化，请重新预检")
                                s0_vnames = {
                                    f.get("name", "").lower()
                                    for f in s0_existing
                                    if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                                }
                                dup_s0 = [
                                    sv.get("name", "")
                                    for sv in spec_info["special_videos"]
                                    if sv.get("name", "").lower() in s0_vnames
                                ]
                                if dup_s0:
                                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 目标特别篇目录已存在同名视频 ({dup_s0[0]})，安全停止"
                                    errors.append(err_msg)
                                    rec.status = "conflict"
                                    rec.status_detail = err_msg
                                    affected_tasks.add(rec.task_id)
                                    season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="goto_anomaly"))
                                    continue

                        legacy_hb_dirs = [d for d in contents if d.get("isDirectory") and d.get("name") == "合并保留"]
                        legacy_inventories = {d["path"]: await read_auxiliary_tree(cd2, d["path"]) for d in legacy_hb_dirs}
                        # 完成所有目录与冲突检查后才允许改变目标库。
                        if exec_alias_info["status"] == "rename_align":
                            from app.core.directory_merge import rename_dir_robust
                            _, new_arc_sid = await rename_dir_robust(cd2, physical_parent, exec_alias_info["target_name"])
                            await _sync_db_after_archive_alias_rename(
                                db, rec.task_id, exec_alias_info["tmdb_id"], physical_parent, target_parent, new_arc_sid
                            )
                            dest_season_files = [{**f, "path": posixpath.join(existing_season_path, f["name"])}
                                                 for f in dest_season_files]
                        else:
                            await cd2.mkdir(target_parent)

                        # 7.0 若源季内含旧版遗留的纯刮削「合并保留」目录，先原地安全核验清理，防止随整季迁入污染归档库
                        if legacy_hb_dirs:
                            hb_block_err = ""
                            for hb_d in legacy_hb_dirs:
                                hb_p = hb_d.get("path") or f"{source_season_path}/合并保留"
                                try:
                                    hb_inv = legacy_inventories[hb_p]
                                    await clean_legacy_auxiliary_folder(cd2, hb_p, hb_inv)
                                except Exception as hb_exc:
                                    hb_block_err = f"{rec.show_name} S{rec.season_number:02d}: 源季内遗留「合并保留」目录核验未通过 ({hb_exc})，安全暂停归档"
                                    break
                            if hb_block_err:
                                errors.append(hb_block_err)
                                rec.status = "review_needed"
                                rec.status_detail = hb_block_err
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "blocked", hb_block_err, next_step="goto_review"))
                                continue
                            contents = [
                                d for d in contents if not (d.get("isDirectory") and d.get("name") == "合并保留")
                            ]

                        # 7.1 智能分流先导特辑至 Season 0
                        moved_specials: list[str] = []
                        if special_files_to_move:
                            contents, moved_specials = await _migrate_specials_to_season_0(
                                cd2=cd2,
                                contents=contents,
                                target_parent=target_parent,
                                target_parent_files=target_parent_files_cache or [],
                                season_number=rec.season_number,
                            )
                            if moved_specials:
                                log.info("%s S%02d: 成功智能分流 %d 个先导特辑/伴生文件至 Season 0", rec.show_name, rec.season_number, len(moved_specials))

                        # 8A. 分支一：目标同季已存在 -> 季内文件级增量合并与跨库重叠去重通道 (F08, v2.5.90)
                        if existing_season:
                            log.info("发现目标归档库已存在同季目录: %s，启动季内文件级增量合并通道 (F08)", existing_season_path)
                            try:
                                ext_mig = await _migrate_or_normalize_emby_extras(
                                    cd2=cd2,
                                    contents=contents,
                                    source_season_path=source_season_path,
                                    target_season_path=existing_season_path,
                                    show_name=rec.show_name,
                                    season_number=rec.season_number,
                                    total_episodes=rec.total_episodes,
                                )
                                contents = ext_mig["remaining_contents"]
                                moved_emby_extras = ext_mig["moved_extras"]
                                # 重新基于剥离完合并保留、E00 特辑与 Emby 花絮后的最新 contents 计算精确执行清单
                                active_merge_plan = _plan_cross_library_incremental_merge(
                                    contents,
                                    dest_season_files,
                                    rec.season_number,
                                    source_season_path=source_season_path,
                                    target_season_path=existing_season_path,
                                    is_force=is_force,
                                )
                                src_season_files = contents
                                planned_to_move = active_merge_plan["regular_files_to_move"]
                                planned_merge_names = [x["name"] for x in planned_to_move]
                                planned_redundant_clean = active_merge_plan["redundant_files_to_clean"]
                                overlap_eps_list = active_merge_plan["overlap_episodes"]
                                expected_retained_season = active_merge_plan["expected_retained"]

                                # 首个写入前落盘计划日志 (A09)
                                op_log = OperationLog(
                                    task_id=rec.task_id,
                                    season_record_id=rec.id,
                                    action="archive_incremental_merge",
                                    status="in_progress",
                                    detail_json=json.dumps({
                                        "batch_id": batch_id,
                                        "plan_id": plan_id,
                                        "force_archive": is_force,
                                        "show": rec.show_name,
                                        "season": rec.season_number,
                                        "mode": "incremental_merge",
                                        "source": source_season_path,
                                        "target": existing_season_path,
                                        "planned_files": planned_merge_names,
                                        "planned_redundant_clean": [x["name"] for x in planned_redundant_clean],
                                        "overlap_episodes": overlap_eps_list,
                                        "moved_specials": moved_specials,
                                    }, ensure_ascii=False),
                                )
                                db.add(op_log)

                                merged_files: list[str] = []
                                for mv_item in planned_to_move:
                                    sf_name = mv_item["name"]
                                    mv_res = await cd2.move_file(mv_item["path"], existing_season_path, skip_existing=True)
                                    if mv_res.get("success", True):
                                        merged_files.append(sf_name)
                                    else:
                                        log.warning("增量迁移文件 %s 失败: %s", sf_name, mv_res.get("errorMessage"))

                                # P0 核心安全门禁：仅当强读目标季确认所有新增视频及重叠集正片 100% 到位后，才允许删除源端重叠冗余项！
                                cleaned_redundant_files: list[str] = []
                                target_verified_for_clean = True
                                planned_video_names = [x["name"] for x in planned_to_move if x.get("is_video")]
                                if planned_video_names or planned_redundant_clean:
                                    try:
                                        verified_tgt_files = await cd2.list_files(existing_season_path, force_refresh=True)
                                        tgt_lower_set = {
                                            f.get("name", "").lower()
                                            for f in verified_tgt_files
                                            if not f.get("isDirectory") and f.get("name")
                                        }
                                        tgt_verified_eps: set[int] = set()
                                        for tf in verified_tgt_files:
                                            if tf.get("isDirectory") or not is_video_file(tf.get("name", "")):
                                                continue
                                            pe_t = parse_episode(tf.get("name", ""))
                                            for ep in (pe_t.episode_numbers or []):
                                                if isinstance(ep, int) and ep > 0:
                                                    tgt_verified_eps.add(ep)
                                        missing_planned_vids = [
                                            vn for vn in planned_video_names if vn.lower() not in tgt_lower_set
                                        ]
                                        missing_overlap_eps = [
                                            ep for ep in overlap_eps_list if ep not in tgt_verified_eps
                                        ]
                                        if missing_planned_vids or missing_overlap_eps:
                                            target_verified_for_clean = False
                                            log.warning(
                                                "%s S%02d: 目标季后验发现缺失新增视频 %s 或缺失重叠集 %s，已停止清理源端冗余项以保护数据",
                                                rec.show_name,
                                                rec.season_number,
                                                missing_planned_vids,
                                                missing_overlap_eps,
                                            )
                                    except Exception as verify_tgt_err:
                                        target_verified_for_clean = False
                                        log.warning(
                                            "%s S%02d: 增量合并后读取目标季核验失败 (%s)，已保留源端冗余文件待核实",
                                            rec.show_name,
                                            rec.season_number,
                                            verify_tgt_err,
                                        )

                                if planned_redundant_clean and target_verified_for_clean:
                                    for rf_item in planned_redundant_clean:
                                        try:
                                            del_res = await cd2.delete_file(rf_item["path"])
                                            if isinstance(del_res, dict) and del_res.get("success", True):
                                                cleaned_redundant_files.append(rf_item["name"])
                                        except Exception as del_rf_err:
                                            log.warning("清理源端已入库重叠冗余文件 %s 失败: %s", rf_item["name"], del_rf_err)

                                # 检查源端剩余文件：P0 核心防线：显式区分“读取成功且为空”和“读取失败”
                                list_src_failed = False
                                rem_in_src = []
                                try:
                                    rem_in_src = await cd2.list_files(source_season_path, force_refresh=True)
                                except Exception as rem_err:
                                    list_src_failed = True
                                    log.warning("增量合并后读取源季目录失败: %s - %s", source_season_path, rem_err)

                                if list_src_failed:
                                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 增量合并已移动 {len(merged_files)} 个文件，但末次读取源季失败，已保留源季待核实"
                                    log.warning(err_msg)
                                    errors.append(err_msg)
                                    rec.status = "review_needed"
                                    rec.status_detail = err_msg
                                    op_log.status = "archive_unverified"
                                    op_log.detail_json = json.dumps({
                                        "batch_id": batch_id,
                                        "plan_id": plan_id,
                                        "show": rec.show_name,
                                        "season": rec.season_number,
                                        "mode": "incremental_merge",
                                        "source": source_season_path,
                                        "target": existing_season_path,
                                        "planned_files": planned_merge_names,
                                        "merged_files": merged_files,
                                        "outcome": "archive_unverified",
                                    }, ensure_ascii=False)
                                    affected_tasks.add(rec.task_id)
                                    season_results.append(
                                        _make_receipt(
                                            rec,
                                            "archive_unverified",
                                            err_msg,
                                            mode="incremental_merge",
                                            target_path=existing_season_path,
                                            moved_files=merged_files,
                                            moved_specials=moved_specials,
                                            specials_target_path=target_s0_path if moved_specials else "",
                                            unverified_items=planned_merge_names,
                                            next_step="verify_both_sides",
                                        )
                                    )
                                    continue

                                src_valid_files = [f for f in src_season_files if not f.get("isDirectory")]
                                if not merged_files and src_valid_files and not expected_retained_season:
                                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 增量合并失败，未能成功移动任何文件"
                                    log.error(err_msg)
                                    errors.append(err_msg)
                                    rec.status = "failed"
                                    rec.status_detail = err_msg
                                    op_log.status = "failed"
                                    affected_tasks.add(rec.task_id)
                                    season_results.append(
                                        _make_receipt(rec, "blocked", err_msg, mode="incremental_merge", target_path=existing_season_path, next_step="goto_anomaly")
                                    )
                                    continue

                                rem_videos = [
                                    f.get("name", "")
                                    for f in rem_in_src
                                    if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                                ]
                                if rem_videos:
                                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 增量合并部分成功，已移动 {len(merged_files)} 个文件，源端仍残留 {len(rem_videos)} 个视频未移出"
                                    log.warning(err_msg)
                                    errors.append(err_msg)
                                    rec.status = "review_needed"
                                    rec.status_detail = err_msg
                                    op_log.status = "partial_archived"
                                    op_log.detail_json = json.dumps({
                                        "batch_id": batch_id,
                                        "plan_id": plan_id,
                                        "show": rec.show_name,
                                        "season": rec.season_number,
                                        "mode": "incremental_merge",
                                        "source": source_season_path,
                                        "target": existing_season_path,
                                        "planned_files": planned_merge_names,
                                        "merged_files": merged_files,
                                        "remaining_videos": rem_videos,
                                        "outcome": "partial_archived",
                                    }, ensure_ascii=False)
                                    affected_tasks.add(rec.task_id)
                                    season_results.append(
                                        _make_receipt(
                                            rec,
                                            "partial_archived",
                                            err_msg,
                                            mode="incremental_merge",
                                            target_path=existing_season_path,
                                            moved_files=merged_files,
                                            moved_specials=moved_specials,
                                            specials_target_path=target_s0_path if moved_specials else "",
                                            unverified_items=rem_videos,
                                            next_step="recheck_remaining",
                                        )
                                    )
                                    continue

                                # 正片视频已全部移出源端：处理源季目录收尾 (A02, A12)
                                season_cleanup_ok = False
                                outcome_code = "archived"
                                retained_season_list = list(expected_retained_season)

                                if rem_in_src:
                                    rem_names = [f.get("name", "") for f in rem_in_src if f.get("name")]
                                    expected_names_lower = {x["name"].lower() for x in expected_retained_season}
                                    unexpected_rem = [n for n in rem_names if n.lower() not in expected_names_lower]
                                    if unexpected_rem:
                                        outcome_code = "archived_pending_cleanup"
                                        for un in unexpected_rem:
                                            retained_season_list.append({
                                                "name": un,
                                                "path": f"{source_season_path}/{un}",
                                                "scope": "season",
                                                "reason": "源季残留未知非视频附件，安全保留待查看",
                                            })
                                        detail_msg = (
                                            f"已增量合并 {len(merged_files)} 个文件至 {existing_season_path}；源端保留 {len(rem_names)} 个附件待查看 ({', '.join(rem_names[:3])})"
                                        )
                                    else:
                                        detail_msg = (
                                            f"已成功增量合并 {len(merged_files)} 个文件至 {existing_season_path}（同名伴生文件 {', '.join(rem_names[:2])} 双端保留）"
                                        )
                                else:
                                    try:
                                        await cd2.delete_file(source_season_path)
                                        season_cleanup_ok = True
                                        log.info("源端季目录已全部增量合并，已安全清理源季空壳: %s", source_season_path)
                                        dedup_suffix = (
                                            f"（已自动去重清理源端重叠第 {overlap_eps_list} 集等共 {len(cleaned_redundant_files)} 项）"
                                            if overlap_eps_list and cleaned_redundant_files
                                            else ""
                                        )
                                        detail_msg = f"已成功增量合并 {len(merged_files)} 个文件至 {existing_season_path}{dedup_suffix}"
                                    except Exception as del_season_err:
                                        log.warning("清理已合并源季目录失败: %s", del_season_err)
                                        outcome_code = "archived_pending_cleanup"
                                        detail_msg = f"媒体已增量合并至 {existing_season_path}，但源季空壳目录回收待处理 ({del_season_err})"

                                if is_force:
                                    detail_msg = f"{detail_msg}（人工复核强制归档）"
                                success_count += 1
                                if outcome_code == "archived_pending_cleanup":
                                    rec.status = "already_archived"
                                    ev_8a = json.loads(rec.evidence_json or "{}")
                                    ev_8a["source_root_followup"] = True
                                    ev_8a["root_cleanup_state"] = "root_cleanup_pending"
                                    rec.evidence_json = json.dumps(ev_8a, ensure_ascii=False)
                                    detail_msg = f"季已归档，外层待收尾：{detail_msg}"
                                else:
                                    rec.status = "archived"
                                rec.status_detail = detail_msg
                                rec.archive_target_path = existing_season_path
                                affected_tasks.add(rec.task_id)
                                if not rem_in_src:
                                    has_successful_regular_archive = True

                                op_log.status = "completed"
                                op_log.detail_json = json.dumps({
                                    "batch_id": batch_id,
                                    "plan_id": plan_id,
                                    "force_archive": is_force,
                                    "show": rec.show_name,
                                    "season": rec.season_number,
                                    "mode": "incremental_merge",
                                    "source": source_season_path,
                                    "target": existing_season_path,
                                    "planned_files": planned_merge_names,
                                    "merged_files": merged_files,
                                    "cleaned_redundant_files": cleaned_redundant_files,
                                    "overlap_episodes": overlap_eps_list,
                                    "moved_specials": moved_specials,
                                    "merged_files_count": len(merged_files),
                                    "retained_items": retained_season_list,
                                    "outcome": outcome_code,
                                }, ensure_ascii=False)

                                receipt = _make_receipt(
                                    rec,
                                    outcome_code,
                                    detail_msg,
                                    mode="incremental_merge",
                                    target_path=existing_season_path,
                                    moved_files=merged_files,
                                    moved_specials=moved_specials,
                                    specials_target_path=target_s0_path if moved_specials else "",
                                    retained_items=retained_season_list,
                                    cleanup_result={"season_dir_cleaned": season_cleanup_ok},
                                    next_step="check_retained" if outcome_code == "archived_pending_cleanup" else "done",
                                )
                                if existing_season_path in shared_targets:
                                    final_files = await cd2.list_files(existing_season_path, force_refresh=True)
                                    receipt["target_snapshot"] = _directory_inventory_snapshot(final_files)
                                    target_receipts[existing_season_path] = receipt
                                season_results.append(receipt)
                                show_archived_receipts.append(receipt)
                                continue

                            except Exception as merge_err:
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 增量合并失败 - {merge_err}"
                                log.error(err_msg)
                                errors.append(err_msg)
                                season_results.append(_make_receipt(rec, "blocked", err_msg, mode="incremental_merge", next_step="retry_preview"))
                                continue

                        # 8B. 分支二：普通整季移动 / 保留版本归档 (P0: 统一 skip_existing=True)
                        planned_regular_names = [
                            f.get("name", "") for f in contents if not f.get("isDirectory") and f.get("name")
                        ]
                        actual_target_season = f"{target_parent}/{season_dir_name}"
                        mode_str = "preserve_versions" if preserve_versions else "full_season_move"

                        op_log = OperationLog(
                            task_id=rec.task_id,
                            season_record_id=rec.id,
                            action="archive",
                            status="in_progress",
                            detail_json=json.dumps({
                                "batch_id": batch_id,
                                "plan_id": plan_id,
                                "force_archive": is_force,
                                "show": rec.show_name,
                                "season": rec.season_number,
                                "mode": mode_str,
                                "source": source_season_path,
                                "target": actual_target_season,
                                "planned_files": planned_regular_names,
                                "moved_specials": moved_specials,
                            }, ensure_ascii=False),
                        )
                        db.add(op_log)

                        log.info("执行归档迁移: %s -> %s", source_season_path, target_parent)
                        move_result = await cd2.move_file(source_season_path, target_parent, skip_existing=True)

                        if not move_result.get("success", True):
                            err_msg = move_result.get("errorMessage", "未知错误")
                            full_err = f"{rec.show_name} S{rec.season_number:02d}: {err_msg}"
                            errors.append(full_err)
                            op_log.status = "failed"
                            season_results.append(_make_receipt(rec, "blocked", full_err, mode=mode_str, next_step="retry_preview"))
                            continue

                        # P0/P1: 实物核验源端移出与目标到位，显式区分读取失败与成功 (A08)
                        verify_src_failed = False
                        src_season_still_there = False
                        try:
                            src_parent_files = await cd2.list_files(norm_src_show, force_refresh=True)
                            src_season_still_there = any(
                                f.get("path") == source_season_path or f.get("name", "").lower() == season_dir_name.lower()
                                for f in src_parent_files
                            )
                        except Exception as verify_err:
                            log.warning("核验源季移出状态失败: %s", verify_err)
                            verify_src_failed = True

                        if verify_src_failed:
                            err_msg = f"{rec.show_name} S{rec.season_number:02d}: 整季移动回执已返回，但末次读取源剧目录失败，结果待核实"
                            errors.append(err_msg)
                            rec.status = "review_needed"
                            rec.status_detail = err_msg
                            op_log.status = "archive_unverified"
                            affected_tasks.add(rec.task_id)
                            season_results.append(
                                _make_receipt(
                                    rec,
                                    "archive_unverified",
                                    err_msg,
                                    mode=mode_str,
                                    target_path=actual_target_season,
                                    unverified_items=planned_regular_names,
                                    next_step="verify_both_sides",
                                )
                            )
                            continue

                        if src_season_still_there:
                            err_msg = f"{rec.show_name}：源季仍存在，网盘尚未确认归档完成"
                            errors.append(err_msg)
                            rec.status = "review_needed"
                            rec.status_detail = "归档移动未完全生效，源季仍存，待核查两端"
                            op_log.status = "archive_unverified"
                            affected_tasks.add(rec.task_id)
                            season_results.append(
                                _make_receipt(
                                    rec,
                                    "archive_unverified",
                                    err_msg,
                                    mode=mode_str,
                                    target_path=actual_target_season,
                                    unverified_items=planned_regular_names,
                                    next_step="verify_both_sides",
                                )
                            )
                            continue

                        # 当源季有计划文件时，核对目标季文件是否完整到位 (A08)
                        if planned_regular_names:
                            target_verify_failed = False
                            target_season_files = []
                            try:
                                target_season_files = await cd2.list_files(actual_target_season, force_refresh=True)
                            except Exception as tgt_err:
                                log.warning("核验目标季目录内容失败: %s", tgt_err)
                                target_verify_failed = True

                            if target_verify_failed:
                                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 归档后读取目标季目录失败，结果待核实"
                                errors.append(err_msg)
                                rec.status = "review_needed"
                                rec.status_detail = err_msg
                                op_log.status = "archive_unverified"
                                affected_tasks.add(rec.task_id)
                                season_results.append(
                                    _make_receipt(
                                        rec,
                                        "archive_unverified",
                                        err_msg,
                                        mode=mode_str,
                                        target_path=actual_target_season,
                                        unverified_items=planned_regular_names,
                                        next_step="verify_both_sides",
                                    )
                                )
                                continue

                            tgt_names_lower = {
                                f.get("name", "").lower() for f in target_season_files if not f.get("isDirectory")
                            }
                            missing_in_tgt = [
                                fn for fn in planned_regular_names if fn.lower() not in tgt_names_lower
                            ]
                            if missing_in_tgt:
                                err_msg = (
                                    f"{rec.show_name} S{rec.season_number:02d}: 目标季缺少计划文件 ({', '.join(missing_in_tgt[:3])})，待核对两端"
                                )
                                errors.append(err_msg)
                                rec.status = "review_needed"
                                rec.status_detail = err_msg
                                op_log.status = "partial_archived"
                                affected_tasks.add(rec.task_id)
                                season_results.append(
                                    _make_receipt(
                                        rec,
                                        "partial_archived",
                                        err_msg,
                                        mode=mode_str,
                                        target_path=actual_target_season,
                                        moved_files=[fn for fn in planned_regular_names if fn.lower() in tgt_names_lower],
                                        moved_specials=moved_specials,
                                        specials_target_path=target_s0_path if moved_specials else "",
                                        unverified_items=missing_in_tgt,
                                        next_step="recheck_remaining",
                                    )
                                )
                                continue

                        moved_emby_extras_8b: list[dict[str, str]] = []
                        if exec_emby_extras.get("extra_plans"):
                            try:
                                ext_res_8b = await _migrate_or_normalize_emby_extras(
                                    cd2=cd2,
                                    contents=contents,
                                    source_season_path=actual_target_season,
                                    target_season_path=actual_target_season,
                                    show_name=rec.show_name,
                                    season_number=rec.season_number,
                                    total_episodes=rec.total_episodes,
                                )
                                moved_emby_extras_8b = ext_res_8b.get("moved_extras") or []
                            except Exception as ext_8b_err:
                                msg = f"视频已迁入，花絮或伴生文件仍待核验：{ext_8b_err}"
                                errors.append(msg)
                                rec.status, rec.status_detail = "review_needed", msg
                                op_log.status = "archive_unverified"
                                affected_tasks.add(rec.task_id)
                                season_results.append(_make_receipt(rec, "archive_unverified", msg, mode=mode_str,
                                    target_path=actual_target_season, next_step="verify_both_sides"))
                                continue

                        success_count += 1
                        rec.status = "archived"
                        extra_suffix = (
                            f"（含 {len(moved_emby_extras_8b)} 部彩蛋/花絮已按 Emby 规范智能命名至 extras 目录）"
                            if moved_emby_extras_8b
                            else ""
                        )
                        rec.status_detail = (
                            f"已成功归档至 {actual_target_season}{extra_suffix}（人工复核强制归档）"
                            if is_force
                            else f"已成功归档至 {actual_target_season}{extra_suffix}"
                        )
                        rec.archive_target_path = actual_target_season
                        affected_tasks.add(rec.task_id)
                        has_successful_regular_archive = True

                        op_log.status = "completed"
                        op_log.detail_json = json.dumps({
                            "batch_id": batch_id,
                            "plan_id": plan_id,
                            "force_archive": is_force,
                            "show": rec.show_name,
                            "season": rec.season_number,
                            "mode": mode_str,
                            "source": source_season_path,
                            "target": rec.archive_target_path,
                            "planned_files": planned_regular_names,
                            "moved_files": planned_regular_names,
                            "moved_specials": moved_specials,
                            "outcome": "archived",
                        }, ensure_ascii=False)

                        receipt = _make_receipt(
                            rec,
                            "archived",
                            rec.status_detail,
                            mode=mode_str,
                            target_path=actual_target_season,
                            moved_files=planned_regular_names,
                            moved_specials=moved_specials,
                            specials_target_path=target_s0_path if moved_specials else "",
                            next_step="done",
                        )
                        if actual_target_season in shared_targets:
                            final_files = await cd2.list_files(actual_target_season, force_refresh=True)
                            receipt["target_snapshot"] = _directory_inventory_snapshot(final_files)
                            target_receipts[actual_target_season] = receipt
                        season_results.append(receipt)
                        show_archived_receipts.append(receipt)

                    except Exception as e:
                        err_msg = f"{rec.show_name} S{rec.season_number:02d}: {str(e)[:200]}"
                        errors.append(err_msg)
                        log.error("归档 %s 失败: %s", source_season_path, e)
                        season_results.append(_make_receipt(rec, "blocked", err_msg, next_step="retry_preview"))

                # 同一部剧处理完毕后：合并执行一次源剧集根空壳清理并记录收尾结果 (R1, R2, A01-A05, A12)
                if has_successful_regular_archive and not is_flat_show and norm_src_show:
                    from app.models.directory_audit import record_directory_cleanup_audit

                    approved = [saved_plan["items_by_id"][r["season_record_id"]] for r in show_archived_receipts]
                    sr_plan = (saved_plan.get("show_root_plans") or {}).get(norm_src_show)
                    planned_batch_ids = (
                        set(sr_plan.get("batch_season_record_ids") or [])
                        if isinstance(sr_plan, dict) and sr_plan.get("batch_season_record_ids")
                        else {r["season_record_id"] for r in show_archived_receipts}
                    )
                    succeeded_show_ids = {
                        r["season_record_id"]
                        for r in show_archived_receipts
                        if r.get("outcome") == "archived"
                    } | {sid for sid in completed if sid in planned_batch_ids}
                    all_batch_succeeded = bool(planned_batch_ids) and (planned_batch_ids <= succeeded_show_ids)
                    allow_cleanup_flag = bool(
                        all_batch_succeeded and any(item.get("will_cleanup_show_root") for item in approved)
                    )
                    expected_root_snap = (
                        sr_plan.get("root_files_snapshot")
                        if isinstance(sr_plan, dict) and "root_files_snapshot" in sr_plan
                        else approved[-1]["snapshot"]["root_files"]
                    )
                    cleanup_info = await _inspect_and_cleanup_source_show_dir(
                        cd2, norm_src_show, norm_target_parent,
                        allow_root_cleanup=allow_cleanup_flag,
                        expected_root_files=expected_root_snap,
                    )
                    if not cleanup_info.get("cleaned"):
                        log.info("源剧集根目录安全保留: %s (%s)", norm_src_show, cleanup_info.get("reason"))

                    c_status = str(cleanup_info.get("status") or "")
                    c_reason = str(cleanup_info.get("reason") or "")
                    if cleanup_info.get("cleaned"):
                        root_state = "root_cleaned"
                        await _reconcile_sibling_virtual_shell_records(db, norm_src_show)
                        from app.models.directory_audit import SourceDirectoryLedger
                        for l_row in (await db.scalars(select(SourceDirectoryLedger).where(SourceDirectoryLedger.dir_path == norm_src_show))).all():
                            l_row.ledger_status = "deleted_verified"
                            l_row.total_file_count = 0
                            l_row.video_file_count = 0
                    elif c_status == "retained_expected" and (
                        "仍有子目录" in c_reason
                        or "仍有视频" in c_reason
                        or "层级过浅" in c_reason
                        or "超出或等于源库根目录" in c_reason
                    ):
                        root_state = "root_retained_expected"
                    else:
                        root_state = "root_cleanup_pending"

                    primary_pending_id = show_archived_receipts[-1]["season_record_id"] if show_archived_receipts else ""
                    assoc_seasons_for_show = sorted({int(r.get("season_number") or 1) for r in show_archived_receipts})

                    for r_item in show_archived_receipts:
                        r_item["season_state"] = "season_archived"
                        r_item["root_state"] = root_state
                        r_item["cleanup_result"] = {
                            **r_item.get("cleanup_result", {}),
                            "show_root_cleaned": bool(cleanup_info.get("cleaned")),
                            "show_root_status": c_status,
                            "season_state": "season_archived",
                            "root_state": root_state,
                            "reason": c_reason,
                            "retained_root_items": cleanup_info.get("retained_items", []),
                            "migrated_assets": cleanup_info.get("migrated_assets", []),
                        }
                        for ret_name in cleanup_info.get("retained_items", []):
                            r_item["retained_items"].append({
                                "name": ret_name,
                                "path": f"{norm_src_show}/{ret_name}",
                                "scope": "show_root",
                                "reason": c_reason,
                            })
                        if root_state == "root_retained_expected" and c_reason:
                            r_item["message"] = f"{r_item['message']}（{c_reason}）"
                        elif root_state == "root_cleanup_pending":
                            r_item["outcome"] = "archived_pending_cleanup"
                            r_item["next_step"] = "check_retained"
                            r_item["message"] = f"季已归档，外层待收尾：{c_reason}"
                            rec_obj = await db.get(SeasonRecord, r_item["season_record_id"])
                            if rec_obj is not None and rec_obj.status == "archived":
                                rec_ev = json.loads(rec_obj.evidence_json or "{}")
                                rec_ev["source_season_cleanup"] = {
                                    "verified": True,
                                    "source_path": posixpath.normpath(rec_obj.season_path),
                                    "archive_target": posixpath.normpath(rec_obj.archive_target_path or ""),
                                }
                                rec_ev["source_root_cleanup"] = cleanup_info
                                rec_ev["root_cleanup_state"] = "root_cleanup_pending"
                                rec_ev["associated_archived_seasons"] = assoc_seasons_for_show
                                if r_item["season_record_id"] == primary_pending_id:
                                    rec_ev["source_root_followup"] = True
                                    rec_obj.status = "already_archived"
                                    s_tags = "、".join(f"S{s:02d}" for s in assoc_seasons_for_show)
                                    rec_obj.status_detail = (
                                        f"季已归档，外层待收尾（{s_tags} → {norm_target_parent}）：{c_reason}"
                                        if len(assoc_seasons_for_show) > 1
                                        else f"季已归档，外层待收尾（{rec_obj.archive_target_path}）：{c_reason}"
                                    )
                                else:
                                    rec_ev["root_cleanup_delegated_to"] = primary_pending_id
                                rec_obj.evidence_json = json.dumps(rec_ev, ensure_ascii=False)

                    await record_directory_cleanup_audit(
                        db,
                        source_show_path=norm_src_show,
                        source_scope_root=norm_source_root,
                        show_name=show_archived_receipts[0].get("show_name") or "",
                        tmdb_id=show_seasons[0].tmdb_id if show_seasons else None,
                        action="archive_season",
                        season_state="season_archived",
                        root_state=root_state,
                        archive_target_path=norm_target_parent,
                        associated_seasons=assoc_seasons_for_show,
                        detail={
                            "batch_id": batch_id,
                            "plan_id": plan_id,
                            "reason": c_reason,
                            "migrated_assets": cleanup_info.get("migrated_assets", []),
                            "retained_items": cleanup_info.get("retained_items", []),
                        },
                        origin_task_id=saved_plan.get("task_id") or None,
                    )

                for receipt in season_results[receipt_start:]:
                    save_receipt(receipt)
                    recorded_receipts.add(receipt["season_record_id"])
                await db.commit()
            finally:
                _release_show_locks(locks)

        for receipt in season_results:
            if receipt["season_record_id"] not in recorded_receipts:
                save_receipt(receipt)

        # 刷新关联任务的 summary
        for tid in affected_tasks:
            await _refresh_task_summary(tid, db)

        await db.commit()
        await _close_verified_archive_issues(db, season_results, records)

    finally:
        await cd2.close()

    summary_counts = {
        "total": len(season_results),
        "archived": sum(1 for r in season_results if r["outcome"] == "archived"),
        "archived_pending_cleanup": sum(1 for r in season_results if r["outcome"] == "archived_pending_cleanup"),
        "partial_archived": sum(1 for r in season_results if r["outcome"] == "partial_archived"),
        "archive_unverified": sum(1 for r in season_results if r["outcome"] == "archive_unverified"),
        "blocked": sum(1 for r in season_results if r["outcome"] == "blocked"),
    }

    msg = f"归档完成：{success_count}/{len(records)} 季成功移动"
    if errors:
        msg += f"，遇到 {len(errors)} 项提醒: {'; '.join(errors[:2])}"

    return ArchiveExecuteResponse(
        ok=success_count > 0,
        message=msg,
        batch_id=batch_id,
        plan_id=plan_id,
        results=season_results,
        missing_ids=missing_ids,
        summary=summary_counts,
    )


@router.get("/last-batch/{task_id}")
async def get_last_archive_batch(
    task_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """获取指定任务最近一次归档批次的结构化结果（支持刷新或断线后恢复查看 A09, A10）。"""
    actions = ("archive_receipt", "archive", "archive_incremental_merge")
    stmt = select(OperationLog).where(OperationLog.task_id == task_id, OperationLog.action.in_(actions))
    latest = (await db.scalars(stmt.order_by(OperationLog.created_at.desc(), literal_column("rowid DESC")).limit(1))).first()
    if latest is None:
        return {"ok": True, "has_batch": False, "task_id": task_id, "results": []}
    try:
        target_batch_id = json.loads(latest.detail_json or "{}").get("batch_id") or ""
    except (ValueError, AttributeError):
        target_batch_id = ""
    if target_batch_id:
        valid_detail = case((func.json_valid(OperationLog.detail_json) == 1, OperationLog.detail_json), else_="{}")
        stmt = stmt.where(func.json_extract(valid_detail, "$.batch_id") == target_batch_id)
        logs = (await db.scalars(stmt.order_by(OperationLog.created_at, literal_column("rowid")))).all()
    else:
        logs = [latest]

    by_record = {}
    for lg in logs:
        try:
            detail = json.loads(lg.detail_json or "{}")
        except ValueError:
            continue
        if not isinstance(detail, dict):
            continue
        key = lg.season_record_id or lg.id
        if lg.action == "archive_receipt":
            by_record[key] = detail
            continue
        by_record[key] = {
            "season_record_id": lg.season_record_id, "task_id": lg.task_id,
            "show_name": detail.get("show", ""), "season_number": detail.get("season", 1),
            "outcome": detail.get("outcome") or ("archived" if lg.status == "completed" else lg.status),
            "mode": detail.get("mode", "full_season_move"), "source_path": detail.get("source", ""),
            "target_path": detail.get("target", ""), "moved_files": detail.get("merged_files") or detail.get("moved_files") or [],
            "planned_files": detail.get("planned_files") or [], "retained_items": detail.get("retained_items") or [],
        }
    results = list(by_record.values())

    # 额外捞取同任务更早批次中尚未收尾的历史回执（防止后续新归档批次遮蔽前序未收尾项）
    historical_pending: list[dict] = []
    pend_stmt = (
        select(OperationLog)
        .where(
            OperationLog.task_id == task_id,
            OperationLog.action == "archive_receipt",
            OperationLog.status != "archived",
        )
        .order_by(OperationLog.created_at.desc(), literal_column("rowid DESC"))
    )
    pend_logs = list((await db.scalars(pend_stmt)).all())
    cand_by_rid: dict[str, dict] = {}
    for plg in pend_logs:
        rid = plg.season_record_id or ""
        if not rid or rid in by_record or rid in cand_by_rid:
            continue
        try:
            p_detail = json.loads(plg.detail_json or "{}")
        except ValueError:
            continue
        if isinstance(p_detail, dict) and p_detail.get("outcome") in (
            "archived_pending_cleanup",
            "partial_archived",
            "archive_unverified",
        ):
            cand_by_rid[rid] = p_detail

    if cand_by_rid:
        from app.core.season_classifier import TERMINAL_STATUSES

        rec_rows = list(
            (await db.scalars(select(SeasonRecord).where(SeasonRecord.id.in_(list(cand_by_rid.keys()))))).all()
        )
        for r_obj in rec_rows:
            try:
                ev = json.loads(r_obj.evidence_json or "{}")
            except Exception:
                ev = {}
            src_clean = ev.get("source_root_cleanup") or {}
            still_pending = (
                r_obj.status not in TERMINAL_STATUSES
                or ev.get("root_cleanup_state") == "root_cleanup_pending"
                or (src_clean.get("cleaned") is False and src_clean.get("status") != "retained_expected")
            )
            if still_pending:
                historical_pending.append(cand_by_rid[r_obj.id])

    return {
        "ok": True,
        "has_batch": bool(results or historical_pending),
        "batch_id": target_batch_id,
        "task_id": task_id,
        "results": results,
        "historical_pending": historical_pending,
    }


async def _reconcile_single_archive_record(
    rec: SeasonRecord,
    *,
    resume_remaining: bool,
    cd2: CloudDrive2Client,
    db: AsyncSession,
    norm_source_root: str,
    norm_archive_root: str,
    defer_parent_refresh: bool = False,
) -> dict[str, Any]:
    """单季双端实物对账、断点续传与源剧根自动补齐收尾（无其他未归档季时直接迁入缺失公共刮削并移除空壳剧根）。"""
    stmt = (
        select(OperationLog)
        .where(
            OperationLog.season_record_id == rec.id,
            OperationLog.action.in_(("archive", "archive_incremental_merge")),
        )
        .order_by(OperationLog.created_at.desc(), literal_column("rowid DESC"))
        .limit(1)
    )
    last_log = (await db.execute(stmt)).scalars().first()
    log_detail: dict[str, Any] = {}
    if last_log and last_log.detail_json:
        try:
            parsed_d = json.loads(last_log.detail_json) if isinstance(last_log.detail_json, str) else last_log.detail_json
            if isinstance(parsed_d, dict):
                log_detail = parsed_d
        except Exception:
            log_detail = {}

    source_season_path = rec.season_path
    norm_src_season = posixpath.normpath(source_season_path)
    norm_src_show = posixpath.normpath(rec.show_path or posixpath.dirname(norm_src_season))
    target_season_path = log_detail.get("target") or rec.archive_target_path
    if not target_season_path and norm_source_root and norm_src_season.startswith(norm_source_root + "/"):
        target_season_path = norm_archive_root + norm_src_season[len(norm_source_root):]
    norm_target_season = posixpath.normpath(target_season_path) if target_season_path else ""
    norm_target_parent = posixpath.dirname(norm_target_season) if norm_target_season else ""

    planned_files: list[str] = list(log_detail.get("planned_files") or log_detail.get("moved_files") or [])

    def _is_not_found_err(exc: Exception) -> bool:
        return bool(
            isinstance(exc, FileNotFoundError)
            or getattr(exc, "status", None) == 5
            or "not found" in str(exc).lower()
        )

    locks = await _acquire_show_locks([norm_src_show, norm_target_parent])
    try:
        src_files: list[dict] = []
        src_exists = False
        try:
            src_files = await cd2.list_files(source_season_path, force_refresh=True)
            src_exists = True
        except Exception as src_err:
            if not _is_not_found_err(src_err):
                return {
                    "ok": False,
                    "season_record_id": rec.id,
                    "outcome": "archive_unverified",
                    "message": f"读取源季目录异常 ({src_err})，保持待核实",
                }
            if norm_src_show and norm_src_show != norm_src_season:
                try:
                    parent_entries = await cd2.list_files(norm_src_show, force_refresh=True)
                    if any(posixpath.normpath(e.get("path") or "") == norm_src_season for e in (parent_entries or [])):
                        return {
                            "ok": False,
                            "season_record_id": rec.id,
                            "outcome": "archive_unverified",
                            "message": "源季单读返回不存在但父目录仍见该季，保持待核实",
                        }
                except Exception as p_err:
                    if not _is_not_found_err(p_err):
                        return {
                            "ok": False,
                            "season_record_id": rec.id,
                            "outcome": "archive_unverified",
                            "message": f"核对源剧根父目录异常 ({p_err})，保持待核实",
                        }
            src_exists = False
            src_files = []

        try:
            tgt_files = await cd2.list_files(norm_target_season, force_refresh=True) if norm_target_season else []
        except Exception as tgt_err:
            return {
                "ok": False,
                "season_record_id": rec.id,
                "outcome": "archive_unverified",
                "message": f"读取目标季目录失败 ({tgt_err})，仍待核实",
            }

        src_names_map = {f.get("name", "").lower(): f for f in src_files if not f.get("isDirectory") and f.get("name")}
        tgt_names_set = {f.get("name", "").lower() for f in tgt_files if not f.get("isDirectory") and f.get("name")}

        had_explicit_plan = bool(planned_files)
        if not planned_files:
            planned_files = list(
                dict.fromkeys(
                    f.get("name", "")
                    for f in (tgt_files + src_files)
                    if not f.get("isDirectory") and f.get("name")
                )
            )

        arrived_files = [fn for fn in planned_files if fn.lower() in tgt_names_set]
        remaining_in_source = [
            f.get("name", "")
            for f in src_files
            if not f.get("isDirectory")
            and f.get("name")
            and f.get("name", "").lower() not in tgt_names_set
        ]

        newly_moved: list[str] = []
        if resume_remaining and remaining_in_source and norm_target_season:
            for rem_name in list(remaining_in_source):
                sf = src_names_map.get(rem_name.lower())
                if not sf:
                    continue
                mv_res = await cd2.move_file(
                    sf.get("path") or f"{source_season_path}/{rem_name}",
                    norm_target_season,
                    skip_existing=True,
                )
                if mv_res.get("success", True):
                    newly_moved.append(rem_name)

            try:
                src_files = await cd2.list_files(source_season_path, force_refresh=True)
                src_exists = True
            except Exception as post_src_err:
                if _is_not_found_err(post_src_err):
                    src_files = []
                    src_exists = False
                else:
                    return {
                        "ok": False,
                        "season_record_id": rec.id,
                        "outcome": "archive_unverified",
                        "message": f"续传后复查源季目录失败 ({post_src_err})，保持待核实",
                    }
            try:
                tgt_files = await cd2.list_files(norm_target_season, force_refresh=True)
            except Exception as post_tgt_err:
                return {
                    "ok": False,
                    "season_record_id": rec.id,
                    "outcome": "archive_unverified",
                    "message": f"续传后复查目标季目录失败 ({post_tgt_err})，保持待核实",
                }
            tgt_names_set = {f.get("name", "").lower() for f in tgt_files if not f.get("isDirectory") and f.get("name")}
            arrived_files = [fn for fn in planned_files if fn.lower() in tgt_names_set]
            remaining_in_source = [
                f.get("name", "")
                for f in src_files
                if not f.get("isDirectory")
                and f.get("name")
                and f.get("name", "").lower() not in tgt_names_set
            ]

        missing_planned = [fn for fn in planned_files if fn.lower() not in tgt_names_set]
        rem_videos = [fn for fn in remaining_in_source if is_video_file(fn)]
        tgt_videos = [f.get("name", "") for f in tgt_files if not f.get("isDirectory") and is_video_file(f.get("name", ""))]

        if not rem_videos and tgt_videos and not (had_explicit_plan and missing_planned):
            outcome = "archived"
            season_dir_failed = False
            if src_exists and not src_files:
                try:
                    del_s = await cd2.delete_file(source_season_path)
                    if isinstance(del_s, dict) and del_s.get("success") is False and not _is_not_found_err(Exception(str(del_s.get("errorMessage") or ""))):
                        season_dir_failed = True
                except Exception as del_s_err:
                    if not _is_not_found_err(del_s_err):
                        season_dir_failed = True

            root_state = "root_cleaned"
            cleanup_info: dict[str, Any] = {
                "cleaned": True,
                "status": "cleaned",
                "reason": "源端全剧已无其余季度，已同步公共资产并清理空壳剧根",
                "retained_items": [],
                "migrated_assets": [],
            }
            if season_dir_failed:
                outcome = "archived_pending_cleanup"
                root_state = "root_cleanup_pending"
                cleanup_info = {
                    "cleaned": False,
                    "status": "cleanup_failed",
                    "reason": "源季空目录回收未确认成功",
                    "retained_items": [],
                    "migrated_assets": [],
                }
            elif norm_src_show and norm_src_show != norm_src_season:
                cleanup_info = await _inspect_and_cleanup_source_show_dir(
                    cd2,
                    norm_src_show,
                    norm_target_parent,
                    defer_parent_refresh=defer_parent_refresh,
                )
                c_status = str(cleanup_info.get("status") or "")
                c_reason = str(cleanup_info.get("reason") or "")
                if cleanup_info.get("cleaned"):
                    root_state = "root_cleaned"
                elif c_status == "retained_expected" and (
                    "仍有子目录" in c_reason
                    or "仍有视频" in c_reason
                    or "层级过浅" in c_reason
                    or "超出或等于源库根目录" in c_reason
                ):
                    root_state = "root_retained_expected"
                else:
                    root_state = "root_cleanup_pending"
                    outcome = "archived_pending_cleanup"

            c_reason = str(cleanup_info.get("reason") or "")
            rec.archive_target_path = norm_target_season
            try:
                rec_ev = json.loads(getattr(rec, "evidence_json", None) or "{}")
                if not isinstance(rec_ev, dict):
                    rec_ev = {}
            except Exception:
                rec_ev = {}

            rec_ev["source_season_cleanup"] = {
                "verified": not season_dir_failed,
                "source_path": norm_src_season,
                "archive_target": norm_target_season,
            }
            rec_ev["source_root_cleanup"] = {k: v for k, v in cleanup_info.items() if k != "deferred_parent_verify"}
            rec_ev["root_cleanup_state"] = root_state

            if outcome == "archived_pending_cleanup":
                rec_ev["source_root_followup"] = True
                rec.status = "already_archived"
                rec.status_detail = f"季已归档，外层待收尾（{norm_target_season}）：{c_reason}"
            else:
                rec_ev.pop("source_root_followup", None)
                rec.status = "archived"
                migrated_cnt = len(cleanup_info.get("migrated_assets") or [])
                mig_note = f"（已补齐 {migrated_cnt} 项剧根公共资产并清除源剧集目录）" if root_state == "root_cleaned" and migrated_cnt > 0 else (
                    "（已清除源剧集目录）" if root_state == "root_cleaned" else ""
                )
                rec.status_detail = f"经两端对账核实已完成归档至 {norm_target_season}" + (
                    f"（本次续传 {len(newly_moved)} 个文件）" if newly_moved else ""
                ) + mig_note
                if root_state == "root_retained_expected" and c_reason:
                    rec.status_detail += f"（{c_reason}）"

            rec.evidence_json = json.dumps(rec_ev, ensure_ascii=False)
            if last_log:
                last_log.status = "completed"
                log_detail["outcome"] = outcome
                log_detail["root_state"] = root_state
                log_detail["merged_files"] = arrived_files
                last_log.detail_json = json.dumps(log_detail, ensure_ascii=False)

            if callable(getattr(db, "scalars", None)) and callable(getattr(db, "add", None)):
                from app.models.directory_audit import SourceDirectoryLedger, record_directory_cleanup_audit
                from app.services.show_root_cleanup_service import sync_archive_receipts_for_show_root

                if root_state == "root_cleaned" and norm_src_show and not cleanup_info.get("deferred_parent_verify"):
                    await _reconcile_sibling_virtual_shell_records(db, norm_src_show)
                    for l_row in (
                        await db.scalars(select(SourceDirectoryLedger).where(SourceDirectoryLedger.dir_path == norm_src_show))
                    ).all():
                        l_row.ledger_status = "deleted_verified"
                        l_row.total_file_count = 0
                        l_row.video_file_count = 0

                await sync_archive_receipts_for_show_root(
                    db,
                    [rec.id],
                    root_state=root_state,
                    reason=c_reason,
                    migrated_assets=cleanup_info.get("migrated_assets") or [],
                    retained_items=cleanup_info.get("retained_items") or [],
                )
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=norm_src_show,
                    source_scope_root=norm_source_root,
                    show_name=getattr(rec, "show_name", "") or "",
                    tmdb_id=getattr(rec, "tmdb_id", None),
                    action="reconcile_archive_season",
                    season_state="season_archived",
                    root_state=root_state,
                    archive_target_path=norm_target_parent,
                    associated_seasons=[int(getattr(rec, "season_number", 1) or 1)],
                    detail={
                        "outcome": outcome,
                        "reason": c_reason,
                        "newly_moved": newly_moved,
                        "migrated_assets": cleanup_info.get("migrated_assets") or [],
                        "retained_items": cleanup_info.get("retained_items") or [],
                    },
                    origin_task_id=getattr(rec, "task_id", None),
                )

            out_payload: dict[str, Any] = {
                "ok": True,
                "season_record_id": rec.id,
                "show_name": rec.show_name,
                "season_number": rec.season_number,
                "outcome": outcome,
                "season_status": rec.status,
                "root_state": root_state,
                "migrated_assets": cleanup_info.get("migrated_assets") or [],
                "arrived_files": arrived_files,
                "newly_moved": newly_moved,
                "remaining_in_source": remaining_in_source,
                "message": rec.status_detail,
            }
            if cleanup_info.get("deferred_parent_verify"):
                out_payload["_deferred_parent_verify"] = {
                    **cleanup_info["deferred_parent_verify"],
                    "season_record_id": rec.id,
                    "show_name": rec.show_name,
                    "season_number": rec.season_number,
                }
            return out_payload

        if had_explicit_plan and missing_planned and not remaining_in_source:
            if rec.status == "archived":
                rec.status = "review_needed"
            rec.status_detail = f"两端对账待核实：原归档计划仍有 {len(missing_planned)} 个文件未在目标季核实到位 ({', '.join(missing_planned[:3])})"
            return {
                "ok": False,
                "season_record_id": rec.id,
                "outcome": "archive_unverified",
                "arrived_files": arrived_files,
                "missing_planned_files": missing_planned,
                "newly_moved": newly_moved,
                "remaining_in_source": remaining_in_source,
                "message": rec.status_detail,
            }

        rec.status = "review_needed"
        rec.status_detail = f"两端对账：目标已到位 {len(arrived_files)} 个文件，源端仍余 {len(remaining_in_source)} 个待迁移文件"
        return {
            "ok": True,
            "season_record_id": rec.id,
            "outcome": "partial_archived",
            "arrived_files": arrived_files,
            "newly_moved": newly_moved,
            "remaining_in_source": remaining_in_source,
            "message": rec.status_detail,
        }
    finally:
        _release_show_locks(locks)


async def _close_verified_archive_issues(db, results, records):
    """按本轮已确认的回执联动，历史幂等回放、暂缓和未通过复核的记录均不结案。"""
    from app.services.open_issue_service import resolve_linked_external_issues
    verified = {
        r["season_record_id"]: r for r in results
        if r.get("season_record_id") and r.get("outcome") == "archived" and not r.get("already_done")
    }
    if not verified:
        return
    seasons = [r.season_path for r in records if r.id in verified]
    roots = [r.show_path for r in records if verified.get(r.id, {}).get("root_state") == "root_cleaned"]
    await resolve_linked_external_issues(
        db, season_paths=seasons, handled_problems={"redundant_source_covered_by_archive"},
        summary_note="已在内部完成归档并通过复核",
    )
    await resolve_linked_external_issues(
        db, show_paths=roots, handled_problems={"empty_shell_directory"},
        summary_note="已核实归档并回收源剧根空壳",
    )


@router.post("/reconcile")
async def reconcile_archive_season(
    body: ArchiveReconcileRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """核对两端 / 复查收尾 — 支持单季与批量一键自动补齐剧根公共刮削、清除源剧集空壳并同步全链路回执 (v2.6.14)。"""
    is_batch = bool(body.season_record_ids)
    target_ids = list(dict.fromkeys(body.season_record_ids if is_batch else ([body.season_record_id] if body.season_record_id else [])))
    if not target_ids:
        raise HTTPException(status_code=400, detail="未提供需要复查收尾的季度记录 ID")

    settings = get_settings()
    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    norm_archive_root = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""

    if not is_batch and len(target_ids) == 1:
        rec = await db.get(SeasonRecord, target_ids[0])
        if not rec:
            raise HTTPException(status_code=404, detail="季度记录不存在")
        cd2 = CloudDrive2Client()
        try:
            res = await _reconcile_single_archive_record(
                rec,
                resume_remaining=body.resume_remaining,
                cd2=cd2,
                db=db,
                norm_source_root=norm_source_root,
                norm_archive_root=norm_archive_root,
                defer_parent_refresh=False,
            )
            await _refresh_task_summary(rec.task_id, db)
            await db.commit()
            await _close_verified_archive_issues(db, [res], [rec])
            return res
        finally:
            await cd2.close()

    # 批量一键复查收尾：合并公共分类父目录强刷，避免多次重复刷新同一分类目录
    cd2 = CloudDrive2Client()
    results: list[dict[str, Any]] = []
    deferred_list: list[dict[str, Any]] = []
    reconcile_records = []
    affected_tasks: set[str] = set()
    try:
        for rid in target_ids:
            rec = await db.get(SeasonRecord, rid)
            if not rec:
                results.append({"ok": False, "season_record_id": rid, "outcome": "missing", "message": "季度记录不存在"})
                continue
            affected_tasks.add(rec.task_id)
            reconcile_records.append(rec)
            item_res = await _reconcile_single_archive_record(
                rec,
                resume_remaining=body.resume_remaining,
                cd2=cd2,
                db=db,
                norm_source_root=norm_source_root,
                norm_archive_root=norm_archive_root,
                defer_parent_refresh=len(target_ids) > 1,
            )
            def_v = item_res.pop("_deferred_parent_verify", None)
            if def_v:
                deferred_list.append(def_v)
            results.append(item_res)

        if deferred_list:
            fake_failures = await _verify_deferred_deleted_dirs_batch(cd2, db, deferred_list)
            if fake_failures:
                from app.services.show_root_cleanup_service import sync_archive_receipts_for_show_root

                failed_rids = {failure["season_record_id"] for failure in fake_failures}
                for r_it in results:
                    if r_it.get("season_record_id") in failed_rids:
                        r_it["outcome"] = "archived_pending_cleanup"
                        r_it["root_state"] = "root_cleanup_pending"
                        r_it["message"] = "源剧根删除后在父目录仍可见，保持待收尾"
                        await sync_archive_receipts_for_show_root(
                            db, [r_it["season_record_id"]], root_state="root_cleanup_pending", reason=r_it["message"]
                        )
            else:
                from app.models.directory_audit import SourceDirectoryLedger

                for dv in deferred_list:
                    del_p = dv["deleted_path"]
                    await _reconcile_sibling_virtual_shell_records(db, del_p, exclude_record_id=dv["season_record_id"])
                    for l_row in (
                        await db.scalars(select(SourceDirectoryLedger).where(SourceDirectoryLedger.dir_path == del_p))
                    ).all():
                        l_row.ledger_status = "deleted_verified"
                        l_row.total_file_count = 0
                        l_row.video_file_count = 0

        for tid in affected_tasks:
            await _refresh_task_summary(tid, db)
        await db.commit()
        await _close_verified_archive_issues(db, results, reconcile_records)
    finally:
        await cd2.close()

    done_cnt = sum(1 for r in results if r.get("outcome") == "archived")
    pending_cnt = sum(1 for r in results if r.get("outcome") != "archived")
    return {
        "ok": done_cnt > 0,
        "total": len(results),
        "archived_count": done_cnt,
        "pending_count": pending_cnt,
        "results": results,
        "message": (
            f"批量收尾完成：{done_cnt}/{len(results)} 季已完成公共资产补齐并清除源剧集目录"
            if pending_cnt == 0
            else f"批量收尾已处理：{done_cnt} 季完成，{pending_cnt} 季仍待核对"
        ),
    }


class CleanCheckRequest(BaseModel):
    plan_id: str | None = None
    season_record_id: str | None = None
    season_record_ids: list[str] = []
    task_id: str | None = None
    force_clean: bool = False


class CleanupResponse(StatusResponse):
    outcome: str
    warnings: list[str] = []
    stage: str = ""
    reason_code: str = ""
    reason_codes: list[str] = []
    season_number: int | None = None
    season_record_id: str = ""
    show_name: str = ""
    changes: list[dict[str, Any]] = []
    deleted_videos: int = 0
    deleted_companions: int = 0
    target_missing_count: int = 0
    failed_count: int = 0
    remaining_count: int = 0
    next_action: str = ""
    diagnostic_id: str = ""
    source_path: str = ""
    archive_target_path: str = ""
    checked_at: str = ""
    summary_counts: dict[str, int] = {}


def _cleanup_error(exc: Exception) -> str:
    detail = str(exc).strip() or type(exc).__name__
    return detail[:160]


def _is_record_airing_protected(rec: SeasonRecord, work_context: dict[str, Any]) -> bool:
    """统一预览、只读核对、单季清理与推荐批处理的连载保护口径。"""
    return bool(
        work_context.get("airing_protected")
        or work_context.get("main_category") == "airing"
        or rec.status == "airing"
    )


def _is_confirmed_clean_plan_valid(confirmed: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(confirmed, dict)
        and confirmed.get("rules_version") == REVIEW_RULES_VERSION
        and confirmed.get("plan_schema_version") == CLEAN_PLAN_SCHEMA_VERSION
        and isinstance(confirmed.get("confirmed_objects"), list)
    )


def _record_clean_diagnostic_log(
    db: AsyncSession,
    *,
    rec: SeasonRecord,
    diagnostic_id: str,
    stage: str,
    reason_code: str,
    reason_codes: list[str],
    diagnostic_summary: dict[str, Any] | None = None,
    deleted_videos: int = 0,
    deleted_companions: int = 0,
    remaining_count: int = 0,
    status: str = "blocked",
) -> None:
    """将拦截/核对诊断单独写入 OperationLog(action='clean_diagnostic')，严禁输出原始令牌、完整路径或整份文件清单。"""
    summary = dict(diagnostic_summary or {})
    sanitized_detail = {
        "diagnostic_id": diagnostic_id,
        "task_id": rec.task_id,
        "season_record_id": rec.id,
        "show_name": rec.show_name,
        "season_number": int(rec.season_number or 0),
        "previewed_at": str(summary.get("previewed_at") or ""),
        "checked_at": str(summary.get("checked_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
        "rules_version": str(summary.get("rules_version") or REVIEW_RULES_VERSION),
        "plan_schema_version": summary.get("plan_schema_version", CLEAN_PLAN_SCHEMA_VERSION),
        "strategy": str(summary.get("strategy") or "consistency_first"),
        "has_manual_override": bool(summary.get("has_manual_override")),
        "protection_state": {
            "was_airing": bool((summary.get("protection_state") or {}).get("was_airing")),
            "record_status": str((summary.get("protection_state") or {}).get("record_status") or rec.status or ""),
            "work_category": str((summary.get("protection_state") or {}).get("work_category") or ""),
        },
        "stage": stage,
        "reason_code": reason_code,
        "reason_codes": list(reason_codes or ([reason_code] if reason_code else [])),
        "changed_episodes": list(summary.get("changed_episodes") or []),
        "changed_fields": list(summary.get("changed_fields") or []),
        "missing_id_count": int(summary.get("missing_id_count") or 0),
        "duplicate_id_count": int(summary.get("duplicate_id_count") or 0),
        "missing_modified_count": int(summary.get("missing_modified_count") or 0),
        "confirmed_keep_count": int(summary.get("confirmed_keep_count") or 0),
        "confirmed_delete_count": int(summary.get("confirmed_delete_count") or 0),
        "recomputed_keep_count": int(summary.get("recomputed_keep_count") or 0),
        "recomputed_delete_count": int(summary.get("recomputed_delete_count") or 0),
        "deleted_videos": int(deleted_videos),
        "deleted_companions": int(deleted_companions),
        "remaining_count": int(remaining_count),
    }
    db.add(OperationLog(
        task_id=rec.task_id,
        season_record_id=rec.id,
        action="clean_diagnostic",
        status=status,
        detail_json=json.dumps(sanitized_detail, ensure_ascii=False),
    ))
    log.info(
        "清理预检诊断 [%s] %s S%02d stage=%s reason=%s eps=%s fields=%s missing_id=%d dup_id=%d del_v=%d del_c=%d rem=%d",
        diagnostic_id,
        rec.show_name,
        int(rec.season_number or 0),
        stage,
        reason_code or "ok",
        sanitized_detail["changed_episodes"],
        sanitized_detail["changed_fields"],
        sanitized_detail["missing_id_count"],
        sanitized_detail["duplicate_id_count"],
        deleted_videos,
        deleted_companions,
        remaining_count,
    )


async def _precheck_single_clean_record(
    rec: SeasonRecord,
    db: AsyncSession,
    *,
    cd2: CloudDrive2Client,
    confirmed: dict[str, Any],
    force_clean: bool,
    deleted_history_names: set[str],
    active_dl_paths: set[str] | None,
    activity_checked: bool,
    check_only: bool = False,
) -> dict[str, Any]:
    """普通清理与 clean-check 共用的只读预检：严禁在此函数内执行任何删除或成功状态流转。"""
    diagnostic_id = uuid4().hex[:12]
    season_path = rec.season_path
    work_context = await get_record_work_context(db, rec)
    work_cat = str(work_context.get("main_category") or "")
    was_airing = _is_record_airing_protected(rec, work_context)
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _blocked(
        reason_code: str,
        message: str,
        *,
        warnings: list[str] | None = None,
        reason_codes: list[str] | None = None,
        changes: list[dict[str, Any]] | None = None,
        next_action: str = "repreview",
        summary_counts: dict[str, int] | None = None,
        diagnostic_summary: dict[str, Any] | None = None,
        has_io_error: bool = False,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "has_io_error": has_io_error,
            "diagnostic_id": diagnostic_id,
            "was_airing": was_airing,
            "active_dl_paths": active_dl_paths,
            "activity_checked": activity_checked,
            "all_files": [],
            "plan": None,
            "response": CleanupResponse(
                ok=False,
                outcome="failed" if has_io_error else "skipped",
                message=message,
                warnings=list(warnings or ([message] if message else [])),
                stage="before_delete",
                reason_code=reason_code,
                reason_codes=list(reason_codes or ([reason_code] if reason_code else [])),
                season_number=int(rec.season_number or 0),
                season_record_id=rec.id,
                show_name=rec.show_name,
                changes=list(changes or []),
                deleted_videos=0,
                deleted_companions=0,
                next_action=next_action,
                diagnostic_id=diagnostic_id,
                source_path=season_path,
                archive_target_path=rec.archive_target_path or "",
                checked_at=checked_at,
                summary_counts=dict(summary_counts or {}),
            ),
            "diagnostic_summary": dict(diagnostic_summary or {
                "previewed_at": str((confirmed or {}).get("previewed_at") or ""),
                "checked_at": checked_at,
                "rules_version": str((confirmed or {}).get("rules_version") or ""),
                "plan_schema_version": (confirmed or {}).get("plan_schema_version"),
                "strategy": str((confirmed or {}).get("strategy") or "consistency_first"),
                "has_manual_override": bool((confirmed or {}).get("has_manual_override")),
                "protection_state": {"was_airing": was_airing, "work_category": work_cat, "record_status": rec.status},
            }),
        }

    if not _is_confirmed_clean_plan_valid(confirmed):
        return _blocked("plan_expired", f"{rec.show_name} S{rec.season_number:02d} 旧清单已失效或清理规则已更新，请重新预览本季。本次未删除文件。")

    if season_path != confirmed.get("season_path") or confirmed.get("task_id", rec.task_id) != rec.task_id:
        return _blocked("protection_changed", f"{rec.show_name} S{rec.season_number:02d} 目录或任务范围已变化，请重新预览。本次未删除文件。")

    if was_airing:
        if not activity_checked:
            active_dl_paths = await _active_cleanup_paths()
            activity_checked = True
        if work_cat != "review" or active_dl_paths is None:
            return _blocked("protection_changed", f"{rec.show_name} S{rec.season_number:02d} 连载季没有已核实可清理的稳定副本，或未能核对活跃下载，本季已保留。本次未删除文件。")

    block_reason = _duplicate_cleanup_block_reason(rec)
    if block_reason:
        return _blocked("protection_changed", f"{rec.show_name} S{rec.season_number:02d}：{block_reason}。本次未删除文件。")

    blocked_group = await find_blocking_group_for_record(
        db, rec, cd2_client=cd2, operation="clean_duplicates"
    )
    if blocked_group is not None:
        if not check_only:
            await db.commit()
        return _blocked(
            "protection_changed",
            f"{rec.show_name} S{rec.season_number:02d} 存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），已暂停自动清理。本次未删除文件。",
        )

    try:
        if check_only:
            all_files = await asyncio.wait_for(
                cd2.list_files(season_path, force_refresh=True),
                timeout=25.0,
            )
        else:
            all_files = await cd2.list_files(season_path, force_refresh=True)
    except asyncio.TimeoutError:
        return _blocked(
            "protection_changed",
            f"{rec.show_name} S{rec.season_number:02d} 核对实盘目录超时（25s），请稍后重试。本次未删除文件。",
            has_io_error=True,
        )
    except Exception as e:
        return _blocked(
            "protection_changed",
            f"{rec.show_name} S{rec.season_number:02d} 列出网盘文件失败: {_cleanup_error(e)}",
            has_io_error=True,
        )

    total_eps = rec.total_episodes or len(all_files)
    binding_enabled = bool(getattr(get_settings(), "clean_object_binding_enabled", True))
    prot_ctx = {
        "show_name": rec.show_name,
        "task_id": rec.task_id,
        "season_path": season_path,
        "show_path": rec.show_path,
        "was_airing": was_airing,
        "work_category": work_cat,
        "record_status": rec.status,
    }
    v_res = verify_confirmed_clean_plan(
        confirmed,
        all_files,
        season_number=rec.season_number,
        total_episodes=total_eps,
        force_clean=force_clean,
        active_download_paths=active_dl_paths if was_airing else None,
        verified_deleted_video_names=deleted_history_names,
        object_binding_enabled=binding_enabled,
        protection_context=prot_ctx,
    )

    # 缺必要元数据或 ID 瞬态缺失时，最多做一次有限的只读复查；仍不全则直接返回具体缺项
    if not v_res["ok"] and v_res.get("retryable_metadata_gap"):
        try:
            if check_only:
                all_files_retry = await asyncio.wait_for(
                    cd2.list_files(season_path, force_refresh=True),
                    timeout=25.0,
                )
            else:
                all_files_retry = await cd2.list_files(season_path, force_refresh=True)
            v_retry = verify_confirmed_clean_plan(
                confirmed,
                all_files_retry,
                season_number=rec.season_number,
                total_episodes=total_eps,
                force_clean=force_clean,
                active_download_paths=active_dl_paths if was_airing else None,
                verified_deleted_video_names=deleted_history_names,
                object_binding_enabled=binding_enabled,
                protection_context=prot_ctx,
            )
            all_files = all_files_retry
            v_res = v_retry
        except Exception:
            pass

    if not v_res["ok"]:
        return _blocked(
            v_res["reason_code"],
            v_res["message"],
            warnings=v_res["warnings"],
            reason_codes=v_res["reason_codes"],
            changes=v_res["changes"],
            next_action=v_res["next_action"],
            summary_counts=v_res.get("summary_counts"),
            diagnostic_summary=v_res.get("diagnostic_summary"),
        )

    return {
        "ok": True,
        "has_io_error": False,
        "diagnostic_id": diagnostic_id,
        "was_airing": was_airing,
        "active_dl_paths": active_dl_paths,
        "activity_checked": activity_checked,
        "all_files": all_files,
        "plan": v_res["verified_plan"],
        "verification": v_res,
        "response": CleanupResponse(
            ok=True,
            outcome="verified",
            message=v_res["message"] + ("（检查结果仅反映当前时刻，正式确认时仍会再次核实）" if check_only else ""),
            warnings=[],
            stage="check_only",
            reason_code="",
            reason_codes=[],
            season_number=int(rec.season_number or 0),
            season_record_id=rec.id,
            show_name=rec.show_name,
            changes=[],
            deleted_videos=0,
            deleted_companions=0,
            next_action="ready_to_clean",
            diagnostic_id=diagnostic_id,
            source_path=season_path,
            archive_target_path=rec.archive_target_path or "",
            checked_at=v_res["checked_at"],
            summary_counts=dict(v_res.get("summary_counts") or {}),
        ),
        "diagnostic_summary": dict(v_res.get("diagnostic_summary") or {}),
    }


@router.post("/clean-check", response_model=CleanupResponse)
async def clean_duplicates_check(
    body: CleanCheckRequest,
    db: AsyncSession = Depends(get_db),
) -> CleanupResponse:
    """只读复核已确认清理计划与实盘差异 — 严禁执行删除、更新为已清理或放行归档。"""
    target_ids = list(body.season_record_ids or ([body.season_record_id] if body.season_record_id else []))
    confirmed = await media_plans.load_plan(db, body.plan_id, "clean_preview")
    if (
        not _is_confirmed_clean_plan_valid(confirmed)
        or (target_ids and target_ids != [confirmed["season_record_id"]])
        or (body.task_id and body.task_id != confirmed.get("task_id"))
        or body.force_clean != confirmed["force_clean"]
    ):
        return CleanupResponse(
            ok=False,
            outcome="skipped",
            stage="before_delete",
            reason_code="plan_expired",
            reason_codes=["plan_expired"],
            next_action="repreview",
            message="旧清单已失效或清理规则已更新，请重新预览本季。本次未删除文件。",
            warnings=["请重新预览本季以生成最新确认清单。"],
            deleted_videos=0,
            deleted_companions=0,
        )
    rec = await db.get(SeasonRecord, confirmed["season_record_id"])
    if rec is None:
        return CleanupResponse(
            ok=False,
            outcome="skipped",
            stage="before_delete",
            reason_code="plan_expired",
            reason_codes=["plan_expired"],
            next_action="repreview",
            message="未找到匹配的季度记录，请刷新任务后重新预览。本次未删除文件。",
            deleted_videos=0,
            deleted_companions=0,
        )
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(confirmed["task_id"], asyncio.Lock())
    if lock.locked():
        return CleanupResponse(
            ok=False,
            outcome="skipped",
            stage="before_delete",
            reason_code="protection_changed",
            reason_codes=["protection_changed"],
            season_number=int(rec.season_number or 0),
            season_record_id=rec.id,
            show_name=rec.show_name,
            next_action="repreview",
            message="该任务正在处理，请稍后核对或更新预览。本次未删除文件。",
            deleted_videos=0,
            deleted_companions=0,
        )
    deleted_history = await _verified_deleted_names(db, [rec.id])
    cd2 = CloudDrive2Client()
    async with lock:
        path_locks = await _acquire_show_locks([confirmed["show_path"]])
        try:
            pre = await _precheck_single_clean_record(
                rec,
                db,
                cd2=cd2,
                confirmed=confirmed,
                force_clean=body.force_clean,
                deleted_history_names=deleted_history.get(rec.id, set()),
                active_dl_paths=None,
                activity_checked=False,
                check_only=True,
            )
            if not pre["ok"]:
                _record_clean_diagnostic_log(
                    db,
                    rec=rec,
                    diagnostic_id=pre["diagnostic_id"],
                    stage="before_delete",
                    reason_code=pre["response"].reason_code,
                    reason_codes=pre["response"].reason_codes,
                    diagnostic_summary=pre.get("diagnostic_summary"),
                    status="check_blocked",
                )
                await db.commit()
            return pre["response"]
        finally:
            await cd2.close()
            _release_show_locks(path_locks)


@router.post("/clean", response_model=CleanupResponse)
async def clean_duplicates(
    body: _ArchiveRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """清理重复文件 — 按已确认对象严格核实后执行清理，连带清理归属核验通过的伴生文件，自动重新诊断并流转状态。

    核心安全原则：
    1. 外挂字幕 (.srt, .ass 等) 绝对不删；
    2. 全局资料 (poster.jpg, season.nfo, tvshow.nfo) 绝对不删；
    3. 清理冗余视频主文件的同时，连带清理经核验仅归属于本次已确认删除视频的单集 .nfo 与截图 .jpg；
    4. 清理完毕自动重新识别集号，若无重复且集全，自动流转至 archive_ready（齐全可归档）；
    5. 级联刷新任务统计 summary_json。
    """
    confirmed = await media_plans.load_plan(db, body.plan_id, "clean_preview")
    if (
        not _is_confirmed_clean_plan_valid(confirmed)
        or body.season_record_ids != [confirmed["season_record_id"]]
        or body.force_clean != confirmed["force_clean"]
    ):
        return CleanupResponse(
            ok=False,
            outcome="skipped",
            stage="before_delete",
            reason_code="plan_expired",
            reason_codes=["plan_expired"],
            next_action="repreview",
            message="清理计划已变化或过期，请更新预览。本次未删除文件。",
            warnings=["旧清单已失效或清理规则已更新，请重新预览本季。"],
            deleted_videos=0,
            deleted_companions=0,
        )
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(confirmed["task_id"], asyncio.Lock())
    if lock.locked():
        return CleanupResponse(
            ok=False,
            outcome="skipped",
            stage="before_delete",
            reason_code="protection_changed",
            reason_codes=["protection_changed"],
            next_action="repreview",
            message="该任务正在处理，请稍后更新预览。本次未删除文件。",
            deleted_videos=0,
            deleted_companions=0,
        )
    async with lock:
        path_locks = await _acquire_show_locks([confirmed["show_path"]])
        try:
            return await _clean_duplicates_impl(body, db, confirmed=confirmed)
        finally:
            _release_show_locks(path_locks)


async def _active_cleanup_paths() -> set[str] | None:
    settings = get_settings()
    if not settings.mp_url or not settings.mp_token:
        return None
    client = MoviePilotClient()
    try:
        rows = await client.get_active_downloads()
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None
        paths = set()
        for row in rows:
            identifiers = {str(row[key]).strip() for key in ("path", "save_path", "content_path", "target_path", "title", "name") if row.get(key)}
            if not identifiers:
                return None
            paths.update(identifiers)
        return paths
    except Exception as exc:
        log.warning("清理前未能核对 MoviePilot 活跃下载：%s", type(exc).__name__)
        return None
    finally:
        await client.close()


def _clean_selection(plan: dict) -> dict:
    # CD2 同名序号可能变动，用稳定 ID 和文件属性核对已确认的两组对象。
    fps = plan.get("file_fingerprints") or {}
    result = {}
    for group in ("to_keep", "to_delete"):
        identities = []
        for entry in plan.get(group) or []:
            path = entry.get("path") or entry.get("name") or ""
            info = fps.get(path) or {}
            identities.append([str(info.get("id") or path), int(info.get("size") or 0), str(info.get("modified") or "")])
        result[group] = sorted(identities)
    return result


def _duplicate_cleanup_block_reason(rec) -> str:
    # archive_check 仅表示归档端待核验，不妨碍本季已证实的等价副本清理。
    if rec.status in ("identity_review", "already_archived", "manually_handled", "verified_complete", "source_absent"):
        return "当前状态不适用重复版本清理"
    try:
        conflict = json.loads(rec.conflict_json or "{}")
    except (TypeError, ValueError):
        return "身份冲突资料无法读取"
    if isinstance(conflict, dict) and conflict.get("blocking"):
        return "存在未解除的身份冲突"
    return ""


async def _clean_duplicates_impl(
    body: _ArchiveRequest,
    db: AsyncSession,
    *,
    cd2_client: CloudDrive2Client | None = None,
    active_dl_paths_override: set[str] | None = None,
    activity_checked: bool = False,
    confirmed: dict | None = None,
    skip_summary_refresh: bool = False,
) -> StatusResponse:
    if not body.season_record_ids:
        return CleanupResponse(ok=False, outcome="skipped", message="未选择任何项目")

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    records = list(result.scalars().all())

    if not records:
        return CleanupResponse(ok=False, outcome="skipped", message="未找到匹配的季度记录")

    deleted_history = await _verified_deleted_names(db, [r.id for r in records])
    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    total_deleted_videos = 0
    total_deleted_orphans = 0
    total_target_missing = 0
    total_failed = 0
    total_remaining = 0
    has_execution_error = False
    halted_any = False
    errors: list[str] = []
    affected_tasks: set[str] = set()
    verified_duplicate_paths: set[str] = set()
    single_blocked_response: CleanupResponse | None = None
    last_rec: SeasonRecord | None = None
    last_diagnostic_id = ""

    try:
        active_dl_paths = active_dl_paths_override
        activity_checked = activity_checked or active_dl_paths is not None
        for rec in records:
            last_rec = rec
            season_path = rec.season_path
            plan_overrides: dict[str, list[str]] | None = None
            pre_rebound_swapped_eps: list[int] = []

            if confirmed is not None:
                pre = await _precheck_single_clean_record(
                    rec,
                    db,
                    cd2=cd2,
                    confirmed=confirmed,
                    force_clean=body.force_clean,
                    deleted_history_names=deleted_history.get(rec.id, set()),
                    active_dl_paths=active_dl_paths,
                    activity_checked=activity_checked,
                    check_only=False,
                )
                active_dl_paths = pre["active_dl_paths"]
                activity_checked = pre["activity_checked"]
                was_airing = pre["was_airing"]
                last_diagnostic_id = pre["diagnostic_id"]
                if not pre["ok"]:
                    if pre["has_io_error"]:
                        has_execution_error = True
                    resp_obj: CleanupResponse = pre["response"]
                    _record_clean_diagnostic_log(
                        db,
                        rec=rec,
                        diagnostic_id=pre["diagnostic_id"],
                        stage=resp_obj.stage or "before_delete",
                        reason_code=resp_obj.reason_code,
                        reason_codes=resp_obj.reason_codes,
                        diagnostic_summary=pre.get("diagnostic_summary"),
                        status="blocked",
                    )
                    errors.append(resp_obj.message)
                    if len(records) == 1:
                        single_blocked_response = resp_obj
                    continue
                all_files = pre["all_files"]
                plan = pre["plan"]
                plan_overrides = confirmed.get("manual_keep_overrides") or None
                pre_rebound_swapped_eps = list((pre.get("verification") or {}).get("swapped_episodes") or [])
            else:
                work_context = await get_record_work_context(db, rec)
                work_cat = work_context.get("main_category", "")
                was_airing = _is_record_airing_protected(rec, work_context)
                if was_airing:
                    if not activity_checked:
                        active_dl_paths = await _active_cleanup_paths()
                        activity_checked = True
                    if work_cat != "review" or active_dl_paths is None:
                        errors.append(f"{rec.show_name}：连载季没有已核实可清理的稳定副本，或未能核对活跃下载，本季已保留")
                        continue
                block_reason = _duplicate_cleanup_block_reason(rec)
                if block_reason:
                    errors.append(f"{rec.show_name}：{block_reason}")
                    continue
                blocked_group = await find_blocking_group_for_record(
                    db, rec, cd2_client=cd2, operation="clean_duplicates"
                )
                if blocked_group is not None:
                    errors.append(
                        f"{rec.show_name}: 存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），已暂停自动清理"
                    )
                    await db.commit()
                    continue

                # 获取该季目录在 CD2 上的实时最新文件（强制刷新缓存）
                try:
                    all_files = await cd2.list_files(season_path, force_refresh=True)
                except Exception as e:
                    has_execution_error = True
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: 列出网盘文件失败: {_cleanup_error(e)}")
                    continue

                total_eps = rec.total_episodes or len(all_files)
                plan_strategy = body.strategy or "consistency_first"
                plan_overrides = (
                    (body.manual_keep_overrides or {}).get(rec.id)
                    if isinstance(body.manual_keep_overrides, dict)
                    else None
                )
                try:
                    plan = generate_review_clean_plan(
                        files=all_files,
                        season_number=rec.season_number,
                        total_episodes=total_eps,
                        force_clean=body.force_clean,
                        active_download_paths=active_dl_paths if was_airing else None,
                        verified_deleted_video_names=deleted_history.get(rec.id, set()),
                        strategy=plan_strategy,
                        manual_keep_overrides=plan_overrides,
                    )
                except ValueError as ov_err:
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: {ov_err}")
                    continue

                if body.expected_fingerprints:
                    planned_del_set = {d.get("path", "") for d in (plan.get("to_delete") or []) if d.get("path")}
                    fp_diff = compare_plan_fingerprints(body.expected_fingerprints, all_files, planned_del_set)
                    if fp_diff.get("needs_repreview"):
                        errors.append(
                            f"{rec.show_name} S{rec.season_number:02d}: 预览后检测到目录文件发生变化（新增/变动视频 {len(fp_diff['added_videos']) + len(fp_diff['modified_videos'])} 个），已拦截执行，请先更新预览后再确认"
                        )
                        continue

            # G26 & v2.6.25 V15: 若无可清理副本（或外部已手动清理），必须基于实时 all_files 完整重解析集号再重判状态，严禁沿用旧 recognized_episodes_json
            if not plan.get("can_clean") and (plan.get("all_distinct_retained") or (plan.get("status") == "clean_done" and not plan.get("unparsed_videos") and not plan.get("preserved_subdirs") and not plan.get("deferred_files"))):
                affected_tasks.add(rec.task_id)
                try:
                    ev_cur = json.loads(rec.evidence_json or "{}") if getattr(rec, "evidence_json", None) else {}
                except Exception:
                    ev_cur = {}
                if not isinstance(ev_cur, dict):
                    ev_cur = {}
                ev_cur["review_resolution"] = {
                    "all_distinct_retained": bool(plan.get("all_distinct_retained")),
                    "fingerprint": ev_cur.get("asset_fingerprint") or "",
                    "note": plan.get("distinct_retention_note") or "实时核验已无可清理副本",
                }
                ev_cur["review_plan_preview"] = {
                    "plan_id": plan.get("plan_id") or "",
                    "rules_version": plan.get("rules_version") or REVIEW_RULES_VERSION,
                    "can_clean": False,
                    "to_delete_count": 0,
                    "all_distinct_retained": bool(plan.get("all_distinct_retained")),
                    "distinct_retention_note": plan.get("distinct_retention_note") or "实时核验已无可清理副本",
                }
                # 实时重解析目录内剩余正片（防止外部误删唯一正片导致假齐全）
                live_parsed = [
                    parse_episode(f["name"], f["path"], f.get("size", 0))
                    for f in all_files
                    if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                ]
                regular_live = [ep for ep in live_parsed if _verified_video(ep, rec.season_number)]
                all_live_eps: list[int] = []
                for lv in regular_live:
                    all_live_eps.extend(lv.episode_numbers)
                live_seg = analyze_regular_segment_integrity(
                    all_files, rec.season_number, rec.total_episodes, require_positive_size=True
                )
                live_inc_eps = (
                    set(live_seg["incomplete_episodes"].keys())
                    if (not rec.status.startswith("period_") and rec.total_episodes and live_seg["incomplete_episodes"])
                    else set()
                )
                live_recognized = sorted(set(all_live_eps) - live_inc_eps)
                live_missing = (
                    sorted(set(range(1, rec.total_episodes + 1)) - set(live_recognized))
                    if rec.total_episodes
                    else []
                )
                rec.local_episode_count = len(regular_live)
                rec.recognized_episodes_json = json.dumps(live_recognized)
                rec.missing_episodes_json = json.dumps(live_missing)
                rec.evidence_json = json.dumps(ev_cur, ensure_ascii=False)
                rec.duplicate_episodes_json = "[]"
                if was_airing:
                    rec.status = "airing"
                    rec.season_finished = False
                    rec.status_detail = f"多内容版本均已保留，返回连载留源（{plan.get('distinct_retention_note') or ''}）"
                elif rec.status == "review_needed":
                    re_st, re_det = diagnose_season(
                        recognized=live_recognized,
                        total_episodes=rec.total_episodes,
                        season_finished=rec.season_finished,
                        has_duplicates=False,
                        duplicate_episodes=[],
                        allow_bonus_specials=False,
                    )
                    rec.status = re_st
                    note_tail = plan.get("distinct_retention_note") or "实时核验已无可清理副本"
                    rec.status_detail = f"{re_det}（{note_tail}）"
                if regular_live and not live_missing:
                    verified_duplicate_paths.add(season_path)
                continue

            if not plan.get("can_clean", False):
                reason_str = plan.get("reason", "未满足清理条件")
                log.info("剧季 %s S%02d 暂缓清理: %s", rec.show_name, rec.season_number, reason_str)
                errors.append(f"{rec.show_name} S{rec.season_number:02d}: 暂缓清理 ({reason_str})")
                continue

            to_delete = plan.get("to_delete", [])
            if not to_delete:
                v_note = plan.get("version_note", "无需清理")
                log.info("剧季 %s S%02d 无需清理文件 (%s)", rec.show_name, rec.season_number, v_note)
                continue

            # 依方案第一阶段：先处理待删视频，再处理仅属于本次已确认删除视频的伴生文件
            from collections import Counter as _Counter
            from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp as _is_ignorable_temp

            video_items = [it for it in to_delete if is_video_file(it.get("name", ""))]
            orphan_items = [it for it in to_delete if not is_video_file(it.get("name", ""))]

            deleted_video_paths: list[str] = []
            deleted_video_ids: set[str] = set()
            deleted_files_this_season: list[str] = []
            deleted_id_by_planned_path: dict[str, str] = {}
            target_missing_items: list[str] = []
            failed_items: list[str] = []
            remaining_items: list[str] = []
            halted_mid_execution = False

            original_files = {str(f.get("path") or ""): f for f in all_files if not f.get("isDirectory")}
            base_counts = _Counter(_strip_cd2_dup_suffix(p) for p in original_files)
            volatile_base_groups: set[str] = {bk for bk, cnt in base_counts.items() if cnt > 1}
            if pre_rebound_swapped_eps:
                for it in to_delete:
                    volatile_base_groups.add(_strip_cd2_dup_suffix(str(it.get("path") or "")))
            planned_keep_ids: set[str] = {
                str(k.get("file_id") or (original_files.get(str(k.get("path") or "")) or {}).get("id") or "")
                for k in (plan.get("to_keep") or [])
                if (k.get("file_id") or (original_files.get(str(k.get("path") or "")) or {}).get("id"))
            }
            initial_temp_paths: set[str] = {
                str(f.get("path") or "")
                for f in all_files
                if not f.get("isDirectory")
                and TMP_DOWNLOAD_REGEX.search(str(f.get("name") or ""))
                and not _is_ignorable_temp(str(f.get("name") or ""))
            }
            mutated_name_groups: set[str] = set()
            norm_season_dir = season_path.rstrip("/")

            async def delete_planned_file(item_entry: dict[str, Any]) -> tuple[str, str, str, bool]:
                """返回 (status, actual_path, detail, is_dir_instability)。

                status 仅允许: 'deleted'（收到明确成功回执）| 'target_missing'（目标已不在，绝不计为成功）| 'failed'（失败或未知）。
                所有易变同名组在首次删除前及每次同组变更后均重新读取并核验 ID、最新路径、属性与保留对象仍在。
                """
                planned_path = str(item_entry.get("path") or "")
                group_key = _strip_cd2_dup_suffix(planned_path)
                original = original_files.get(planned_path) or {}
                file_id = str(item_entry.get("file_id") or original.get("id") or "")
                actual_path = planned_path

                if group_key in volatile_base_groups or group_key in mutated_name_groups:
                    if not file_id:
                        return ("failed", planned_path, "同名组缺少稳定文件 ID，已停止删除，需更新预览", True)
                    current = await cd2.list_files(season_path, force_refresh=True)
                    curr_non_dir = [f for f in current if not f.get("isDirectory")]
                    curr_id_cnt = _Counter(str(f.get("id") or "") for f in curr_non_dir if str(f.get("id") or ""))
                    if any(cnt > 1 for cnt in curr_id_cnt.values()):
                        return ("failed", planned_path, "删除前复核发现重复文件 ID，已停止剩余删除", True)
                    for cf in curr_non_dir:
                        cf_name = str(cf.get("name") or "")
                        cf_path = str(cf.get("path") or "")
                        if TMP_DOWNLOAD_REGEX.search(cf_name) and not _is_ignorable_temp(cf_name) and cf_path not in initial_temp_paths:
                            return ("failed", planned_path, "删除前复核检测到并发写入临时文件，已停止剩余删除", True)
                        if MEDIA_REGEX.search(cf_name) and int(cf.get("size") or 0) <= 0:
                            return ("failed", planned_path, "删除前复核检测到 0 字节写入中视频，已停止剩余删除", True)
                    curr_ids_now = set(curr_id_cnt.keys())
                    if planned_keep_ids and not planned_keep_ids.issubset(curr_ids_now):
                        return ("failed", planned_path, "删除前复核发现计划保留对象已不在目录中，已停止剩余删除", True)
                    if file_id in planned_keep_ids:
                        return ("failed", planned_path, "目标对象属于计划保留项，已熔断禁止删除", True)

                    matches = [f for f in curr_non_dir if str(f.get("id") or "") == file_id]
                    if not matches:
                        return ("target_missing", planned_path, "目标稳定 ID 已不在目录中（未计为本次删除）", False)
                    if len(matches) > 1:
                        return ("failed", planned_path, "同名组检测到重复稳定 ID，已停止删除", True)
                    matching = matches[0]
                    orig_size = int(original.get("size") if "size" in original else (item_entry.get("size") or 0))
                    orig_mod = str(original.get("modified") or item_entry.get("modified") or "")
                    if int(matching.get("size") or 0) != orig_size:
                        return ("failed", planned_path, "同名文件内容大小已变化，已停止删除，需更新预览", True)
                    if orig_mod and str(matching.get("modified") or "") != orig_mod:
                        return ("failed", planned_path, "同名文件修改时间已变化，已停止删除，需更新预览", True)
                    actual_path = str(matching.get("path") or "")
                    if not actual_path or posixpath.dirname(actual_path.rstrip("/")) != norm_season_dir:
                        return ("failed", actual_path or planned_path, "目标路径不在当前季目录范围内，已停止删除", True)

                mutated_name_groups.add(group_key)
                receipt = await cd2.delete_file(actual_path)
                if not isinstance(receipt, dict) or not receipt.get("success"):
                    return ("failed", actual_path, "网盘未确认删除", False)
                return ("deleted", actual_path, "", False)

            # 1. 优先按顺序执行主视频删除
            for item in video_items:
                fpath = item["path"]
                fname = item["name"]
                fid = str(item.get("file_id") or (original_files.get(fpath) or {}).get("id") or "")
                if halted_mid_execution:
                    remaining_items.append(fpath)
                    continue
                try:
                    del_status, actual_del_path, del_detail, is_instability = await delete_planned_file(item)
                except Exception as de:
                    del_status, actual_del_path, del_detail, is_instability = ("failed", fpath, _cleanup_error(de), False)

                if del_status == "deleted":
                    deleted_video_paths.append(fpath)
                    if fid:
                        deleted_video_ids.add(fid)
                        deleted_id_by_planned_path[fpath] = fid
                    deleted_files_this_season.append(fpath)
                    total_deleted_videos += 1
                    log.info("已安全清理冗余视频: %s (%s)", fname, item.get("reason", ""))
                elif del_status == "target_missing":
                    target_missing_items.append(fpath)
                    errors.append(f"视频 {fname} 已不在目录中（未计为本次删除，关联附件已保留）")
                    if deleted_files_this_season:
                        halted_mid_execution = True
                        halted_any = True
                else:
                    has_execution_error = True
                    failed_items.append(fpath)
                    errors.append(f"删除视频 {fname} 失败: {del_detail}")
                    if is_instability:
                        halted_mid_execution = True
                        halted_any = True

            # 2. 仅删除归属本次已确认删除主视频（或已核验历史删除回执）的伴生文件；主视频未确认删除或目标已不在时严格保留附件
            for item in orphan_items:
                fpath = item["path"]
                fname = item["name"]
                fid = str(item.get("file_id") or (original_files.get(fpath) or {}).get("id") or "")
                if halted_mid_execution:
                    remaining_items.append(fpath)
                    continue
                parent_path = item.get("parent_video_path")
                parent_vid_id = str(item.get("parent_video_id") or "")
                parent_confirmed = (
                    (bool(parent_vid_id) and parent_vid_id in deleted_video_ids)
                    or (bool(parent_path) and parent_path in deleted_video_paths)
                    or (not parent_path and not parent_vid_id and bool(item.get("historical_parent")))
                )
                if not parent_confirmed:
                    failed_items.append(fpath)
                    errors.append(f"伴生文件 {fname} 的主视频尚未确认删除")
                    continue
                try:
                    del_status, actual_del_path, del_detail, is_instability = await delete_planned_file(item)
                except Exception as de:
                    del_status, actual_del_path, del_detail, is_instability = ("failed", fpath, _cleanup_error(de), False)

                if del_status == "deleted":
                    if fid:
                        deleted_id_by_planned_path[fpath] = fid
                    deleted_files_this_season.append(fpath)
                    total_deleted_orphans += 1
                    log.info("已安全清理伴生文件: %s", fname)
                elif del_status == "target_missing":
                    target_missing_items.append(fpath)
                    errors.append(f"伴生文件 {fname} 已不在目录中（未计为本次删除）")
                    if deleted_files_this_season:
                        halted_mid_execution = True
                        halted_any = True
                else:
                    has_execution_error = True
                    failed_items.append(fpath)
                    errors.append(f"删除伴生文件 {fname} 失败: {del_detail}")
                    if is_instability:
                        halted_mid_execution = True
                        halted_any = True

            total_target_missing += len(target_missing_items)
            total_failed += len(failed_items)
            total_remaining += len(remaining_items)

            # 3. 若有实际删除发生，强读实盘目录做双向实物核验与状态诊断
            if deleted_files_this_season:
                affected_tasks.add(rec.task_id)
                try:
                    fresh_files = await cd2.list_files(season_path, force_refresh=True)
                    fresh_by_path = {str(f.get("path") or ""): f for f in fresh_files if not f.get("isDirectory")}
                    fresh_paths = set(fresh_by_path.keys())
                    orig_by_path = {str(f.get("path") or ""): f for f in all_files if not f.get("isDirectory")}
                    orig_id_by_path = {
                        p: str(f.get("id") or "")
                        for p, f in orig_by_path.items()
                        if f.get("id")
                    }
                    fresh_by_id = {
                        str(f.get("id") or ""): f
                        for f in fresh_files
                        if not f.get("isDirectory") and f.get("id")
                    }
                    fresh_ids = set(fresh_by_id.keys())
                    use_id_verify = bool(orig_id_by_path) and (bool(fresh_ids) or not fresh_files)

                    # 双向核验：待删对象确已不在网盘，计划保留对象依然完整且大小未变（支持 CD2 删除同名文件后 (1) 后缀自动收缩）
                    phantom_files = [
                        p for p in deleted_files_this_season
                        if (
                            (orig_id_by_path[p] in fresh_ids)
                            if (use_id_verify and p in orig_id_by_path)
                            else (p in fresh_paths)
                        )
                    ]
                    missing_keep: list[str] = []
                    for k in plan.get("to_keep", []):
                        kp = str(k.get("path") or "")
                        kid = str(k.get("file_id") or orig_id_by_path.get(kp) or "")
                        orig_k_size = int((orig_by_path.get(kp) or {}).get("size") or k.get("size") or 0)
                        if use_id_verify and kid:
                            fk = fresh_by_id.get(kid)
                            if fk is None or (orig_k_size > 0 and int(fk.get("size") or 0) != orig_k_size):
                                missing_keep.append(kp)
                        else:
                            fk = fresh_by_path.get(kp)
                            if fk is None or (orig_k_size > 0 and int(fk.get("size") or 0) != orig_k_size):
                                missing_keep.append(kp)

                    verification_passed = (
                        len(phantom_files) == 0
                        and len(missing_keep) == 0
                        and len(failed_items) == 0
                        and len(target_missing_items) == 0
                        and len(remaining_items) == 0
                    )

                    # 复用初检正片过滤口径，基于实物重新诊断
                    fresh_parsed = [
                        parse_episode(f["name"], f["path"], f.get("size", 0))
                        for f in fresh_files
                        if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                    ]
                    regular_fresh = [ep for ep in fresh_parsed if _verified_video(ep, rec.season_number)]

                    all_fresh_eps: list[int] = []
                    for fv in regular_fresh:
                        all_fresh_eps.extend(fv.episode_numbers)

                    from collections import Counter
                    fresh_seg = analyze_regular_segment_integrity(
                        fresh_files, rec.season_number, rec.total_episodes, require_positive_size=True
                    )
                    fresh_inc_eps = (
                        set(fresh_seg["incomplete_episodes"].keys())
                        if (not rec.status.startswith("period_") and rec.total_episodes and fresh_seg["incomplete_episodes"])
                        else set()
                    )
                    fresh_recognized = sorted(set(all_fresh_eps) - fresh_inc_eps)

                    # 清理后立即以统一内容等价引擎重算是否还存在真重复副本（防止加长版/普通版共存被判成重复循环 · G26）
                    surviving_base_names = {
                        posixpath.basename(_strip_cd2_dup_suffix(str(f.get("name") or "")))
                        for f in fresh_files
                        if not f.get("isDirectory") and is_video_file(str(f.get("name") or ""))
                    }
                    raw_hist_names = deleted_history.get(rec.id, set()) | {posixpath.basename(p) for p in deleted_video_paths}
                    historical_names = {
                        n for n in raw_hist_names
                        if posixpath.basename(_strip_cd2_dup_suffix(n)) not in surviving_base_names
                    }
                    post_plan = generate_review_clean_plan(
                        verified_deleted_video_names=historical_names,
                        files=fresh_files,
                        season_number=rec.season_number,
                        total_episodes=rec.total_episodes or len(fresh_files),
                        active_download_paths=active_dl_paths if was_airing else None,
                    )
                    # 若用户明确手工保留了某组多份副本，且其余删除项均已核验通过，不应误判本轮失败；但仍保持 fresh_duplicates 让该季留在 review_needed
                    manual_retained_multi = False
                    if post_plan.get("can_clean") and plan_overrides:
                        try:
                            post_plan_manual = generate_review_clean_plan(
                                verified_deleted_video_names=historical_names,
                                files=fresh_files,
                                season_number=rec.season_number,
                                total_episodes=rec.total_episodes or len(fresh_files),
                                active_download_paths=active_dl_paths if was_airing else None,
                                strategy=plan.get("strategy", "consistency_first"),
                                manual_keep_overrides=plan_overrides,
                            )
                            manual_retained_multi = not post_plan_manual.get("can_clean")
                        except ValueError:
                            manual_retained_multi = False

                    if post_plan.get("can_clean"):
                        ep_cnt = Counter(all_fresh_eps)
                        fresh_duplicates = sorted([n for n, c in ep_cnt.items() if c > 1])
                    else:
                        fresh_duplicates = []

                    fresh_missing = []
                    if rec.total_episodes:
                        fresh_missing = sorted(set(range(1, rec.total_episodes + 1)) - set(fresh_recognized))

                    try:
                        ev_after = json.loads(rec.evidence_json or "{}") if getattr(rec, "evidence_json", None) else {}
                    except Exception:
                        ev_after = {}
                    if not isinstance(ev_after, dict):
                        ev_after = {}
                    ev_after["review_plan_preview"] = {
                        "plan_id": post_plan.get("plan_id") or "",
                        "rules_version": post_plan.get("rules_version") or REVIEW_RULES_VERSION,
                        "can_clean": bool(post_plan.get("can_clean")),
                        "to_delete_count": len(post_plan.get("to_delete") or []),
                        "all_distinct_retained": bool(post_plan.get("all_distinct_retained")),
                        "distinct_retention_note": str(post_plan.get("distinct_retention_note") or ""),
                    }
                    if post_plan.get("all_distinct_retained") and not post_plan.get("can_clean"):
                        ev_after["review_resolution"] = {
                            "all_distinct_retained": True,
                            "fingerprint": ev_after.get("asset_fingerprint") or "",
                            "note": post_plan.get("distinct_retention_note") or "多内容版本均已保留",
                        }

                    if post_plan.get("can_clean") and not manual_retained_multi:
                        verification_passed = False
                        errors.append(f"{rec.show_name}：核验后仍有推荐清理项，请更新预览")
                    if not verification_passed and not errors:
                        errors.append(f"{rec.show_name}：清理后实物核验未通过")
                    if verification_passed:
                        if was_airing:
                            new_status = "airing"
                            new_detail = f"已清理 {len(deleted_video_paths)} 个稳定重复副本，保全连载期其余内容，已返回「连载留源」"
                        else:
                            new_status, new_detail = diagnose_season(
                                recognized=fresh_recognized,
                                total_episodes=rec.total_episodes,
                                season_finished=rec.season_finished,
                                has_duplicates=bool(fresh_duplicates),
                                duplicate_episodes=fresh_duplicates,
                                allow_bonus_specials=False,
                            )
                            if (ev_after.get("tmdb_order_evidence") or {}).get("explanation") and new_status == "review_needed":
                                new_detail = str(ev_after["tmdb_order_evidence"]["explanation"])
                            if manual_retained_multi and fresh_duplicates:
                                new_status = "review_needed"
                                new_detail = f"已按人工选择完成本轮清理，第 {','.join(map(str, fresh_duplicates[:6]))} 集保留多版本继续留在待复核"
                        p_ev = ev_after.get("period_evidence") or {}
                        period_status = p_ev.get("source_status") or (rec.status if rec.status.startswith("period_") else "")
                        if not was_airing and not manual_retained_multi and period_status in ("period_ready", "period_missing", "period_review"):
                            from app.core.segments import diagnose_periods
                            period_result = diagnose_periods(
                                fresh_files, rec.season_number, p_ev.get("mapping") or {}, p_ev.get("ordinals") or {},
                                rec.total_episodes, rec.season_finished, False,
                                whole_period_verified=bool(p_ev.get("whole_period_verified")),
                            ) if p_ev.get("mapping") else None
                            if period_result:
                                new_status, new_detail, fresh_missing, fresh_recognized = period_result
                            else:
                                new_status = period_status
                                new_detail = "稳定副本已核验清理，沿用已确认的期段覆盖结论"
                                fresh_recognized = json.loads(rec.recognized_episodes_json or "[]")
                                fresh_missing = json.loads(rec.missing_episodes_json or "[]")
                        if rec.status == "archive_check" and not was_airing and not manual_retained_multi:
                            new_status = "archive_check"
                            new_detail = f"本季稳定副本已清理；{rec.status_detail or '归档端覆盖仍需核验'}"
                        op_status = "completed"
                    else:
                        new_status = "review_needed"
                        issue_desc = []
                        if phantom_files:
                            issue_desc.append(f"{len(phantom_files)} 个已删文件仍残留")
                        if missing_keep:
                            issue_desc.append(f"{len(missing_keep)} 个保留文件缺失或变化")
                        if target_missing_items:
                            issue_desc.append(f"{len(target_missing_items)} 个目标已不在目录中")
                        if failed_items:
                            issue_desc.append(f"{len(failed_items)} 个文件未确认删除或已保留")
                        if remaining_items:
                            issue_desc.append(f"{len(remaining_items)} 个剩余项未开始")
                        new_detail = f"部分执行待核实: {', '.join(issue_desc)}"
                        op_status = "partial_success"
                        _record_clean_diagnostic_log(
                            db,
                            rec=rec,
                            diagnostic_id=last_diagnostic_id or uuid4().hex[:12],
                            stage="during_delete" if halted_mid_execution else "after_delete",
                            reason_code="object_changed",
                            reason_codes=["object_changed"],
                            deleted_videos=len(deleted_video_paths),
                            deleted_companions=len(deleted_files_this_season) - len(deleted_video_paths),
                            remaining_count=len(remaining_items),
                            status="partial_halted",
                        )

                    rec.local_episode_count = len(regular_fresh)
                    rec.recognized_episodes_json = json.dumps(fresh_recognized)
                    rec.duplicate_episodes_json = json.dumps(fresh_duplicates)
                    rec.missing_episodes_json = json.dumps(fresh_missing)
                    rec.status = new_status
                    rec.status_detail = new_detail
                    rec.evidence_json = json.dumps(ev_after, ensure_ascii=False)
                    log.info("季度状态自动重新计算: %s S%02d -> %s (%s)", rec.show_name, rec.season_number, new_status, new_detail)

                    op_log = OperationLog(
                        task_id=rec.task_id,
                        season_record_id=rec.id,
                        action="clean_duplicate",
                        status=op_status,
                        detail_json=json.dumps({
                            "show": rec.show_name,
                            "season": rec.season_number,
                            "plan_id": plan.get("plan_id"),
                            "strategy": plan.get("strategy", "consistency_first"),
                            "manual_override_groups": plan.get("manual_override_groups") or [],
                            "has_manual_override": bool(plan.get("has_manual_override") or plan.get("manual_override_groups")),
                            "bound_from_confirmed_plan": bool(plan.get("bound_from_confirmed_plan")),
                            "version_note": plan["version_note"],
                            "deleted_paths": deleted_files_this_season,
                            "deleted_videos": len(deleted_video_paths),
                            "deleted_companions": len(deleted_files_this_season) - len(deleted_video_paths),
                            "target_missing_paths": target_missing_items,
                            "failed_paths": failed_items,
                            "remaining_paths": remaining_items,
                            "verification_passed": verification_passed,
                            "next_status": new_status,
                        }, ensure_ascii=False),
                    )
                    db.add(op_log)
                    if verification_passed and not fresh_duplicates and not fresh_missing and regular_fresh:
                        verified_duplicate_paths.add(season_path)

                except Exception as fe:
                    log.warning("清理后实物核验与重新诊断失败: %s", fe)
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: 清理后实物核验失败: {fe}")

        # 5. 级联刷新受影响的任务统计
        if not skip_summary_refresh:
            for tid in affected_tasks:
                await _refresh_task_summary(tid, db)

        await db.commit()
        if verified_duplicate_paths:
            from app.services.open_issue_service import resolve_linked_external_issues
            await resolve_linked_external_issues(
                db, season_paths=verified_duplicate_paths, handled_problems={"duplicate_episode_versions"},
                summary_note="已完成同集重复版本清理并通过实盘复核",
            )

    finally:
        if owns_cd2:
            await cd2.close()

    if single_blocked_response is not None and total_deleted_videos == 0 and total_deleted_orphans == 0:
        return single_blocked_response

    is_ok = not errors

    if is_ok:
        outcome, label = "completed", "核对完成"
        stage_out = "completed"
        next_action_out = ""
    elif total_deleted_videos or total_deleted_orphans:
        outcome, label = "partial", "部分执行，仍需核对"
        stage_out = "during_delete" if halted_any else "after_delete"
        next_action_out = "reconcile_remaining"
    elif has_execution_error:
        outcome, label = "failed", "清理未确认成功"
        stage_out = "during_delete"
        next_action_out = "repreview"
    else:
        outcome, label = "skipped", "本次暂缓"
        stage_out = "before_delete"
        next_action_out = "repreview"

    if outcome == "partial":
        parts = [f"已确认删除 {total_deleted_videos} 个视频、{total_deleted_orphans} 个伴生文件"]
        if total_target_missing:
            parts.append(f"{total_target_missing} 项已不在目录中")
        if total_failed:
            parts.append(f"{total_failed} 项失败或未收到回执")
        if total_remaining:
            parts.append(f"{total_remaining} 项未开始")
        msg = f"{label}。{'，'.join(parts)}"
    else:
        msg = f"{label}。删除回执涉及 {total_deleted_videos} 个视频、{total_deleted_orphans} 个伴生文件"
    if errors:
        msg += f"，遇到 {len(errors)} 项提醒: {'; '.join(errors[:2])}"

    return CleanupResponse(
        ok=is_ok,
        outcome=outcome,
        message=msg,
        warnings=errors,
        stage=stage_out,
        season_number=int(last_rec.season_number) if (last_rec is not None and len(records) == 1) else None,
        season_record_id=last_rec.id if (last_rec is not None and len(records) == 1) else "",
        show_name=last_rec.show_name if (last_rec is not None and len(records) == 1) else "",
        deleted_videos=total_deleted_videos,
        deleted_companions=total_deleted_orphans,
        target_missing_count=total_target_missing,
        failed_count=total_failed,
        remaining_count=total_remaining,
        next_action=next_action_out,
        diagnostic_id=last_diagnostic_id,
        source_path=last_rec.season_path if (last_rec is not None and len(records) == 1) else "",
        archive_target_path=(last_rec.archive_target_path or "") if (last_rec is not None and len(records) == 1) else "",
    )


# ---------- 试跑预览与源端冗余清理 ----------

class CleanPreviewItem(BaseModel):
    season_record_id: str
    show_name: str
    season_number: int
    can_clean: bool
    reason: str
    version_note: str
    to_keep: list[dict]
    to_delete: list[dict]
    plan_id: str = ""
    rules_version: str = REVIEW_RULES_VERSION
    plan_schema_version: int = CLEAN_PLAN_SCHEMA_VERSION
    strategy: str = "consistency_first"
    season_consensus_summary: str = ""
    decision_groups: list[dict[str, Any]] = []
    manual_override_groups: list[str] = []
    manual_kept_all: bool = False
    already_resolved_on_disk: bool = False
    resolved_summary: str = ""
    reclaimable_bytes: int = 0
    file_fingerprints: dict[str, dict[str, Any]] = {}
    deferred_files: list[dict] = []
    all_distinct_retained: bool = False
    distinct_retention_note: str = ""
    is_airing: bool = False
    total_episodes: int = 0
    recognized_count: int = 0
    duplicate_group_count: int = 0
    to_delete_video_count: int = 0
    to_delete_companion_count: int = 0
    source_path: str = ""
    archive_target_path: str = ""
    identity_unverified: bool = False
    identity_issues: list[dict[str, Any]] = []
    reason_code: str = ""


class CleanPreviewResponse(BaseModel):
    ok: bool
    message: str
    previews: list[CleanPreviewItem]


@router.post("/clean-preview", response_model=CleanPreviewResponse)
async def clean_duplicates_preview(
    body: _ArchiveRequest,
    db: AsyncSession = Depends(get_db),
) -> CleanPreviewResponse:
    """试跑复核清理计划 — 预览将要保留与删除的文件列表、内容等价理由与文件指纹，不执行真实删除。"""
    if not body.season_record_ids:
        return CleanPreviewResponse(ok=False, message="未选择任何项目", previews=[])

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    records = list(result.scalars().all())

    if not records:
        return CleanPreviewResponse(ok=False, message="未找到匹配的季度记录", previews=[])

    cd2 = CloudDrive2Client()
    previews: list[CleanPreviewItem] = []
    pending_plans = []

    contexts = await _batch_work_contexts(db, records)
    deleted_history = await _verified_deleted_names(db, [r.id for r in records])
    activity_checked = False
    active_dl_paths = None
    try:
        for rec in records:
            season_path = rec.season_path
            work_context = contexts.get(rec.id, {})
            was_airing = _is_record_airing_protected(rec, work_context)
            if was_airing and not activity_checked:
                active_dl_paths = await _active_cleanup_paths()
                activity_checked = True
            blocked = _duplicate_cleanup_block_reason(rec)
            if was_airing and (work_context.get("main_category") != "review" or active_dl_paths is None):
                blocked = "连载季没有已核实可清理的稳定副本，或未能核对活跃下载"
            if blocked:
                previews.append(CleanPreviewItem(season_record_id=rec.id, show_name=rec.show_name,
                    season_number=rec.season_number, can_clean=False, reason=blocked,
                    version_note="", to_keep=[], to_delete=[], is_airing=was_airing,
                    total_episodes=int(rec.total_episodes or 0), source_path=season_path,
                    archive_target_path=rec.archive_target_path or "", reason_code="protection_changed"))
                continue
            try:
                all_files = await cd2.list_files(season_path, force_refresh=True)
            except Exception as e:
                previews.append(CleanPreviewItem(
                    season_record_id=rec.id,
                    show_name=rec.show_name,
                    season_number=rec.season_number,
                    can_clean=False,
                    reason=f"列出网盘文件失败: {e}",
                    version_note="",
                    to_keep=[],
                    to_delete=[],
                    is_airing=was_airing,
                ))
                continue

            total_eps = rec.total_episodes or len(all_files)
            rec_overrides = (
                (body.manual_keep_overrides or {}).get(rec.id)
                if isinstance(body.manual_keep_overrides, dict)
                else None
            )
            try:
                plan = generate_review_clean_plan(
                    verified_deleted_video_names=deleted_history.get(rec.id, set()),
                    files=all_files,
                    season_number=rec.season_number,
                    total_episodes=total_eps,
                    force_clean=body.force_clean,
                    active_download_paths=active_dl_paths if was_airing else None,
                    strategy=body.strategy or "consistency_first",
                    manual_keep_overrides=rec_overrides,
                )
            except ValueError as ov_err:
                previews.append(CleanPreviewItem(
                    season_record_id=rec.id,
                    show_name=rec.show_name,
                    season_number=rec.season_number,
                    can_clean=False,
                    reason=str(ov_err),
                    version_note="",
                    strategy=body.strategy or "consistency_first",
                    to_keep=[],
                    to_delete=[],
                    is_airing=was_airing,
                ))
                continue
            already_resolved = bool(
                not plan.get("can_clean")
                and not plan.get("identity_unverified")
                and plan.get("status") == "clean_done"
                and not plan.get("unparsed_videos")
                and not plan.get("preserved_subdirs")
                and not plan.get("deferred_files")
                and not plan.get("manual_kept_all")
            )
            resolved_summary = (
                "网盘实盘已无可清理的重复副本，无需删除文件，可立即同步最新状态。"
                if already_resolved
                else ""
            )
            to_del_list = list(plan.get("to_delete", []))
            to_keep_list = list(plan.get("to_keep", []))
            del_video_cnt = sum(1 for d in to_del_list if is_video_file(str(d.get("name") or "")))
            del_comp_cnt = len(to_del_list) - del_video_cnt
            recog_ep_set = {
                int(e)
                for k in to_keep_list
                if k.get("content_kind", "regular") == "regular"
                for e in (k.get("episodes") or ([k["episode"]] if isinstance(k.get("episode"), int) else []))
                if isinstance(e, int) and e > 0
            }
            previewed_at_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
            token = ""
            if not plan.get("identity_unverified"):
                token = media_plans.new_plan_id()
                snapshot = build_confirmed_clean_snapshot(
                    plan,
                    task_id=rec.task_id,
                    season_record_id=rec.id,
                    show_name=rec.show_name,
                    season_number=rec.season_number,
                    show_path=rec.show_path,
                    season_path=season_path,
                    total_episodes=total_eps,
                    total_episodes_basis="record" if rec.total_episodes else "file_count",
                    force_clean=body.force_clean,
                    manual_keep_overrides=rec_overrides or {},
                    protection_state={
                        "was_airing": bool(was_airing),
                        "work_category": str(work_context.get("main_category") or ""),
                        "record_status": str(rec.status or ""),
                        "has_active_downloads": bool(active_dl_paths),
                        "active_download_checked": bool(activity_checked),
                        "deferred_count": len(plan.get("deferred_files") or []),
                    },
                    previewed_at=previewed_at_utc,
                )
                pending_plans.append((token, rec.task_id, snapshot))
            previews.append(CleanPreviewItem(
                season_record_id=rec.id,
                show_name=rec.show_name,
                season_number=rec.season_number,
                can_clean=bool(plan.get("can_clean", False)),
                reason=str(plan.get("reason", "")),
                version_note=str(plan.get("version_note", "")),
                to_keep=to_keep_list,
                to_delete=to_del_list,
                plan_id=token,
                rules_version=str(plan.get("rules_version", REVIEW_RULES_VERSION)),
                plan_schema_version=CLEAN_PLAN_SCHEMA_VERSION,
                strategy=str(plan.get("strategy", "consistency_first")),
                season_consensus_summary=str(plan.get("season_consensus_summary", "")),
                decision_groups=list(plan.get("decision_groups") or []),
                manual_override_groups=list(plan.get("manual_override_groups") or []),
                manual_kept_all=bool(plan.get("manual_kept_all", False)),
                already_resolved_on_disk=already_resolved,
                resolved_summary=resolved_summary,
                reclaimable_bytes=int(plan.get("reclaimable_bytes", 0)),
                file_fingerprints=dict(plan.get("file_fingerprints") or {}),
                deferred_files=list(plan.get("deferred_files") or []),
                all_distinct_retained=bool(plan.get("all_distinct_retained", False)),
                distinct_retention_note=str(plan.get("distinct_retention_note", "")),
                is_airing=was_airing,
                total_episodes=int(rec.total_episodes or 0),
                recognized_count=len(recog_ep_set),
                duplicate_group_count=len(plan.get("decision_groups") or []),
                to_delete_video_count=del_video_cnt,
                to_delete_companion_count=del_comp_cnt,
                source_path=season_path,
                archive_target_path=rec.archive_target_path or "",
                identity_unverified=bool(plan.get("identity_unverified", False)),
                identity_issues=list(plan.get("identity_issues") or []),
                reason_code=str(plan.get("reason_code") or ""),
            ))
    finally:
        await cd2.close()

    await media_plans.save_plans(db, "clean_preview", pending_plans)
    await db.commit()
    return CleanPreviewResponse(
        ok=True,
        message=f"已生成 {len(previews)} 季的复核清理预览",
        previews=previews,
    )


@router.post("/clean-source-redundant", response_model=StatusResponse)
async def clean_source_redundant(
    body: _ArchiveRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """一键清理源端冗余季目录 — 用于归档库已完整存在、源端仅剩历史残留的情况。

    执行步骤：
    1. 校验源季目录真实性；
    2. 安全删除源端季目录 (cd2.delete_file)；
    3. 保留剧集父目录和其他季度；
    4. 更新数据库状态为 cleaned_redundant，写入操作日志；
    5. 级联刷新任务统计。
    """
    return await _clean_source_redundant_impl(body, db)


async def _close_verified_source_issues(db, season_paths, shell_paths):
    from app.services.open_issue_service import resolve_linked_external_issues
    await resolve_linked_external_issues(
        db, season_paths=season_paths, handled_problems={"redundant_source_covered_by_archive", "empty_shell_directory"},
        summary_note="已核实归档覆盖并清理源端冗余季目录",
    )
    await resolve_linked_external_issues(
        db, show_paths=shell_paths, handled_problems={"empty_shell_directory"},
        summary_note="已回收源剧根空壳并经父目录强刷确认",
    )


async def _verify_deferred_deleted_dirs_batch(
    cd2: CloudDrive2Client,
    db: AsyncSession,
    pending_verifications: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """对批量清源期间延迟刷新的公共父目录执行去重统一强刷，并逐一后验已删剧根消失（含短退避重试与假删除回退）。"""
    if not pending_verifications:
        return []

    by_parent: dict[str, list[dict[str, Any]]] = {}
    for item in pending_verifications:
        p_dir = str(item.get("parent") or "").strip()
        if p_dir:
            by_parent.setdefault(p_dir, []).append(item)

    failures: list[dict[str, Any]] = []
    for parent_dir, items in by_parent.items():
        expected_gone = {str(it["deleted_path"]) for it in items if it.get("deleted_path")}
        still_visible: set[str] = set()
        read_err_msg = ""
        for attempt, delay in enumerate((0.0, 0.5, 1.0)):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                siblings = checked_listing(await cd2.list_files(parent_dir, force_refresh=True), parent_dir)
                read_err_msg = ""
            except Exception as exc:
                read_err_msg = str(exc)
                still_visible = set(expected_gone)
                break
            vis = {str(f.get("path") or "") for f in siblings} & expected_gone
            still_visible = vis
            if not still_visible:
                break
            log.info("父目录 %s 强刷后仍有 %d 个刚删剧根可见 (attempt %d)，短退避复核...", parent_dir, len(still_visible), attempt + 1)

        if not still_visible and not read_err_msg:
            from app.models.directory_audit import SourceDirectoryLedger
            for it in items:
                d_path = str(it.get("deleted_path") or "")
                if d_path:
                    await _reconcile_sibling_virtual_shell_records(
                        db, d_path, exclude_record_id=str(it.get("season_record_id") or "")
                    )
                    for l_row in (await db.scalars(select(SourceDirectoryLedger).where(SourceDirectoryLedger.dir_path == d_path))).all():
                        l_row.ledger_status = "deleted_verified"
                        l_row.total_file_count = 0
                        l_row.video_file_count = 0
            continue

        reason_suffix = f"读取父目录核验失败 ({read_err_msg})" if read_err_msg else "源剧根空壳删除后仍可见"
        for it in items:
            d_path = str(it.get("deleted_path") or "")
            if not read_err_msg and d_path not in still_visible:
                continue
            rec_obj = await db.get(SeasonRecord, it["season_record_id"])
            if rec_obj is not None:
                try:
                    ev_obj = json.loads(rec_obj.evidence_json or "{}")
                    if not isinstance(ev_obj, dict):
                        ev_obj = {}
                except Exception:
                    ev_obj = {}
                sc_info = dict(ev_obj.get("source_root_cleanup") or {})
                sc_info["cleaned"] = False
                sc_info["status"] = "cleanup_failed"
                sc_info["reason"] = reason_suffix
                sc_info.pop("deferred_parent_verify", None)
                ev_obj["source_root_cleanup"] = sc_info
                rec_obj.evidence_json = json.dumps(ev_obj, ensure_ascii=False)
                rec_obj.status = "already_archived"
                rec_obj.status_detail = f"本季已清理，剧集外层待处理：{reason_suffix}"
                db.add(
                    OperationLog(
                        task_id=rec_obj.task_id,
                        season_record_id=rec_obj.id,
                        action="clean_source_redundant",
                        status="partial",
                        detail_json=json.dumps(
                            {
                                "season_deleted": True,
                                "shell_cleaned": False,
                                "shell_cleanup": sc_info,
                                "receipt": rec_obj.status_detail,
                            },
                            ensure_ascii=False,
                        ),
                    )
                )
            failures.append(
                {
                    "season_record_id": it["season_record_id"],
                    "show_name": it.get("show_name") or "",
                    "season_number": int(it.get("season_number") or 1),
                    "error": f"本季已清理，剧集外层待处理：{reason_suffix}",
                }
            )
    return failures


async def _reconcile_sibling_virtual_shell_records(
    db: AsyncSession,
    deleted_show_path: str,
    *,
    exclude_record_id: str = "",
) -> list[str]:
    """当源剧根空壳已强读确认物理移除后，同步收敛同剧根下其余仅剩虚拟外层外壳的已归档季记录。"""
    norm_deleted = posixpath.normpath(deleted_show_path.rstrip("/")) if deleted_show_path else ""
    if not norm_deleted:
        return []
    sib_rows = list(
        (
            await db.scalars(
                select(SeasonRecord).where(
                    SeasonRecord.show_path == deleted_show_path,
                    SeasonRecord.status == "already_archived",
                )
            )
        ).all()
    )
    closed_ids: list[str] = []
    for sib in sib_rows:
        if sib.id == exclude_record_id or int(sib.local_episode_count or 0) > 0:
            continue
        if posixpath.normpath((sib.show_path or "").rstrip("/")) != norm_deleted:
            continue
        try:
            sib_ev = json.loads(sib.evidence_json or "{}")
            if not isinstance(sib_ev, dict):
                sib_ev = {}
        except Exception:
            sib_ev = {}
        if sib_ev.get("source_root_preservation") or sib_ev.get("source_cleanup_auxiliary"):
            continue
        dual_sib = sib_ev.get("dual_archive_info") if isinstance(sib_ev.get("dual_archive_info"), dict) else {}
        arc_eps_sib = {
            int(x) for x in ((dual_sib or {}).get("archived_episodes") or []) if str(x).isdigit() and int(x) > 0
        }
        if sib.total_episodes and sib.total_episodes > 0 and not (set(range(1, sib.total_episodes + 1)) <= arc_eps_sib):
            continue
        sib_ev["source_root_cleanup"] = {
            "cleaned": True,
            "status": "cleaned",
            "reason": "同剧源外层空壳已随其他季清源一并移除",
            "retained_items": [],
            "migrated_assets": [],
        }
        sib.evidence_json = json.dumps(sib_ev, ensure_ascii=False)
        sib.status = "cleaned_redundant"
        sib.status_detail = "本季已清理，剧集外层已随同剧其他季一并移除；归档已保留"
        db.add(
            OperationLog(
                task_id=sib.task_id,
                season_record_id=sib.id,
                action="clean_source_redundant",
                status="completed",
                detail_json=json.dumps(
                    {
                        "show": sib.show_name,
                        "season": sib.season_number,
                        "deleted_path": sib.season_path,
                        "shell_cleaned": True,
                        "receipt": sib.status_detail,
                    },
                    ensure_ascii=False,
                ),
            )
        )
        closed_ids.append(sib.id)
    return closed_ids


def _compact_single_clean_source_error(raw_msg: str, label: str) -> str:
    """剥离单季清源回执外层的批量统计包裹头与重复剧名，避免批次失败提示出现套娃重复。"""
    s = str(raw_msg or "").strip()
    marker = "项提醒:"
    if s.startswith("清源结果：0/1 季完成") and marker in s:
        s = s.split(marker, 1)[1].strip()
    if label and s.startswith(f"{label}:"):
        s = s[len(label) + 1 :].strip()
    return s or str(raw_msg or "").strip()


async def _clean_source_redundant_impl(
    body: _ArchiveRequest,
    db: AsyncSession,
    *,
    cd2_client: CloudDrive2Client | None = None,
    skip_summary_refresh: bool = False,
    defer_parent_refresh: bool = False,
    deferred_verifications_out: list[dict[str, Any]] | None = None,
) -> StatusResponse:
    if not body.season_record_ids:
        return StatusResponse(ok=False, message="未选择任何项目")

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    records = list(result.scalars().all())

    if not records:
        return StatusResponse(ok=False, message="未找到匹配的季度记录")

    owns_cd2 = cd2_client is None
    cd2 = cd2_client or CloudDrive2Client()
    effective_defer = bool(defer_parent_refresh or len(records) > 1)
    local_deferred_verifications: list[dict[str, Any]] = []
    target_deferred_list = deferred_verifications_out if deferred_verifications_out is not None else local_deferred_verifications
    verified_redundant: dict[str, str] = {}
    verified_shells: dict[str, str] = {}
    success_count = 0
    errors: list[str] = []
    affected_tasks: set[str] = set()
    cleanup_notes: list[str] = []

    try:
        for rec in records:
            source_season_path = rec.season_path
            show_path = rec.show_path

            # 【P0-1 & P1-1: 物理安全门禁：连载保护、状态、路径隔离、两端集号与独有附件覆盖核验】
            from app.core.season_classifier import is_airing_protected as _is_airing_protected_clean
            if _is_airing_protected_clean(rec):
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 本季受连载留源/排期待更新保护，安全拦截源端清理！"
                log.warning(err_msg)
                errors.append(err_msg)
                continue
            if rec.status not in {"already_archived", "cleaned_redundant"}:
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 当前状态为 {rec.status}，非已归档状态，安全拦截源端删除！"
                log.warning(err_msg)
                errors.append(err_msg)
                continue

            import posixpath
            settings = get_settings()
            norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
            norm_archive_root = posixpath.normpath(settings.archive_root.rstrip("/")) if settings.archive_root else ""
            norm_src = posixpath.normpath(source_season_path)

            # 门禁 1: 源季路径必须为受控源根目录的严格子目录
            if not norm_source_root or not (norm_src.startswith(norm_source_root + "/") and norm_src != norm_source_root):
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源季路径非受控源根严格子目录 ({source_season_path})，拦截删除！"
                log.error(err_msg)
                errors.append(err_msg)
                continue

            archive_target = rec.archive_target_path
            if not archive_target:
                if norm_src.startswith(norm_source_root + "/"):
                    relative = norm_src[len(norm_source_root):]
                    archive_target = norm_archive_root + relative
                else:
                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 无法安全推导归档目标路径，需要重新初检，拦截删除！"
                    log.warning(err_msg)
                    errors.append(err_msg)
                    continue

            norm_target = posixpath.normpath(archive_target)

            # 门禁 2: 目标路径必须属于归档库根目录，且源与目标路径绝对不能重叠
            if not norm_archive_root or not (norm_target.startswith(norm_archive_root + "/") and norm_target != norm_archive_root):
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 归档目标非受控归档根严格子目录 ({archive_target})，拦截删除！"
                log.error(err_msg)
                errors.append(err_msg)
                continue

            if norm_src == norm_target or norm_src.startswith(norm_target + "/") or norm_target.startswith(norm_src + "/"):
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 严重危险拦截：源路径与目标路径重叠 ({norm_src} vs {norm_target})，拒绝删除！"
                log.error(err_msg)
                errors.append(err_msg)
                continue

            try:
                source_present = await source_entry(cd2, source_season_path, norm_source_root) is not None
                show_present = await source_entry(cd2, show_path, norm_source_root) is not None if not source_present else True
                if not source_present and not show_present:
                    # 整个源剧根已在外部消失：只结束源端待办，不声称本次删除或已归档。
                    ev = json.loads(rec.evidence_json or "{}")
                    if ev.get("source_root_preservation") or ev.get("source_cleanup_auxiliary"):
                        # 有本应用未完成的保全事务时仍走原后验，不能以源消失掩盖资料丢失。
                        pass
                    else:
                        await record_source_absent(db, rec, show_absent=True)
                        affected_tasks.add(rec.task_id)
                        success_count += 1
                        cleanup_notes.append(f"{rec.show_name}: 源剧集外层已不存在，已对账移出待办；未执行删除，不代表归档完成")
                        continue
            except Exception as exc:
                errors.append(f"{rec.show_name}: 源目录状态未核实（{exc}），保留待办")
                continue

            blocked_group = await find_blocking_group_for_record(
                db, rec, cd2_client=cd2, operation="clean_source_redundant"
            )
            if blocked_group is not None:
                err_msg = (
                    f"{rec.show_name} S{rec.season_number:02d}: 存在未确认或已标记共存的{blocked_group.title or '多目录组'}"
                    f"（TMDB {blocked_group.tmdb_id}），已暂停删除源端冗余：{blocked_group.invalidated_reason or '请先确认归档目标'}"
                )
                log.warning(err_msg)
                errors.append(err_msg)
                await db.commit()
                continue

            # 门禁 3: 若属于纯剧根外壳或同 ID 嵌套无视频外壳记录，统一走剧根级逐层取证与收尾
            ev_pre_check = json.loads(rec.evidence_json or "{}")
            norm_show_dir = posixpath.normpath(show_path) if show_path else ""
            if (
                ev_pre_check.get("is_pure_show_root_shell")
                or (ev_pre_check.get("nested_hierarchy") or {}).get("is_nested_same_id")
                or (norm_src == norm_show_dir and ev_pre_check.get("source_root_followup"))
            ):
                from app.services.show_root_cleanup_service import (
                    build_show_root_cleanup_preview,
                    execute_show_root_cleanup_plan,
                )

                sh_prev = await build_show_root_cleanup_preview(
                    db,
                    task_id=rec.task_id,
                    season_record_ids=[rec.id],
                    cd2_client=cd2,
                )
                if not sh_prev.get("ok") or not sh_prev.get("plan_id"):
                    blk_msg = (
                        (sh_prev.get("items") or [{}])[0].get("block_reason")
                        or sh_prev.get("message")
                        or "剧根收尾核验未通过"
                    )
                    errors.append(f"{rec.show_name}: {blk_msg}")
                    continue
                sh_exec = await execute_show_root_cleanup_plan(
                    db,
                    plan_id=sh_prev["plan_id"],
                    cd2_client=cd2,
                )
                sh_res0 = (sh_exec.get("results") or [{}])[0]
                if sh_res0.get("cleaned"):
                    verified_shells[rec.id] = show_path
                    success_count += 1
                    affected_tasks.add(rec.task_id)
                    cleanup_notes.append(f"{rec.show_name}: {sh_res0.get('reason') or '剧集外层已移除'}")
                else:
                    errors.append(f"{rec.show_name}: {sh_res0.get('reason') or sh_exec.get('message')}")
                continue

            # 门禁 3B: 重新实时获取源端与目标端文件清单，执行集号与独有附件覆盖比对
            try:
                import re
                expected_target = norm_archive_root + norm_src[len(norm_source_root):]
                if norm_src != source_season_path or norm_target != archive_target:
                    raise ValueError("路径含未规范化的目录层级")
                if (posixpath.dirname(norm_src) != show_path or
                        _parse_season_number(posixpath.basename(norm_src)) != rec.season_number):
                    raise ValueError("源目录并非本剧的独立季目录")
                if norm_target != expected_target:
                    src_parent = posixpath.dirname(expected_target)
                    dst_parent = posixpath.dirname(norm_target)
                    tag = re.search(r"\[tmdbid[=:](\d+)\]", posixpath.basename(src_parent), re.I)
                    src_cat_dir = posixpath.dirname(src_parent)
                    dst_cat_dir = posixpath.dirname(dst_parent)
                    same_cat = (src_cat_dir == dst_cat_dir)
                    same_media_group = (
                        not same_cat
                        and posixpath.dirname(src_cat_dir) == posixpath.dirname(dst_cat_dir)
                        and posixpath.dirname(src_cat_dir).startswith(norm_archive_root + "/")
                    )
                    if not tag or str(rec.tmdb_id) != tag[1] or not (same_cat or same_media_group):
                        raise ValueError("归档别名目录的作品或分类不匹配")
                    category = await cd2.list_files(dst_cat_dir, force_refresh=True)
                    matches = [i["path"] for i in category if i["isDirectory"]
                               and re.search(rf"\[tmdbid[=:]{tag[1]}\]", i["name"], re.I)]
                    seasons = await cd2.list_files(dst_parent, force_refresh=True)
                    paths = [i["path"] for i in seasons if i["isDirectory"]
                             and _parse_season_number(i["name"]) == rec.season_number]
                    if (dst_parent not in matches or paths != [norm_target]) if len(matches) > 1 else (matches != [dst_parent] or paths != [norm_target]):
                        raise ValueError("同作品及季号未匹配到唯一归档目录")
                cleanup_evidence = json.loads(rec.evidence_json or "{}")
                deleted_marker = cleanup_evidence.get("source_season_cleanup") or {}
                season_already_deleted = rec.status == "cleaned_redundant" or (
                    deleted_marker.get("verified") is True
                    and deleted_marker.get("source_path") == source_season_path
                    and deleted_marker.get("archive_target") == archive_target)
                if season_already_deleted:
                    category = posixpath.dirname(show_path)
                    shows = checked_listing(await cd2.list_files(category, force_refresh=True), category)
                    show_exists = any(f["path"] == show_path for f in shows)
                    source_children = checked_listing(await cd2.list_files(show_path, force_refresh=True), show_path) if show_exists else []
                    if any(f["path"] == source_season_path for f in source_children):
                        raise ValueError("本季曾完成删除但源季重新出现，禁止按旧回执再次删除，请重新核对")
                    src_files = []
                elif not source_present:
                    # 外部已删本季但剧根仍在：跳过重复删除，仍核验归档与外层保全。
                    season_already_deleted = True
                    src_files = []
                else:
                    src_files = await cd2.list_files(source_season_path, force_refresh=True)
                try:
                    target_files = await cd2.list_files(archive_target, force_refresh=True)
                except Exception as target_read_err:
                    # 自愈回退（v2.5.87–v2.5.88）：若 archive_target 指向未新建的同名预期路径，
                    # 先在同一归档分类、再在同一受控媒体大类兄弟分类下按显式 [tmdbid=ID] 与季号严格核查唯一真实归档季目录。
                    src_parent_for_alias = posixpath.dirname(expected_target)
                    tag_alias = re.search(r"\[tmdbid[=:](\d+)\]", posixpath.basename(src_parent_for_alias), re.I)
                    resolved_alias_target = ""
                    if (
                        norm_target == expected_target
                        and tag_alias
                        and str(rec.tmdb_id or "").strip() == tag_alias.group(1)
                    ):
                        tid_val = tag_alias.group(1)
                        archive_cat_dir = posixpath.dirname(src_parent_for_alias)
                        alias_matches: list[str] = []
                        try:
                            cat_entries = await cd2.list_files(archive_cat_dir, force_refresh=True)
                        except Exception:
                            cat_entries = None
                        if isinstance(cat_entries, list):
                            alias_matches = [
                                posixpath.normpath(i["path"])
                                for i in cat_entries
                                if isinstance(i, dict)
                                and i.get("isDirectory")
                                and i.get("path")
                                and re.search(rf"\[tmdbid[=:]{tid_val}\]", str(i.get("name") or ""), re.I)
                            ]
                        media_group_dir = posixpath.dirname(archive_cat_dir)
                        if not alias_matches and media_group_dir.startswith(norm_archive_root + "/"):
                            try:
                                sib_cats = await cd2.list_files(media_group_dir, force_refresh=True)
                            except Exception:
                                sib_cats = None
                            if isinstance(sib_cats, list):
                                for sc in sib_cats:
                                    if not isinstance(sc, dict) or not sc.get("isDirectory") or not sc.get("path"):
                                        continue
                                    sc_path = posixpath.normpath(sc["path"])
                                    if sc_path == archive_cat_dir:
                                        continue
                                    try:
                                        sc_entries = await cd2.list_files(sc_path, force_refresh=True)
                                    except Exception:
                                        sc_entries = None
                                    if isinstance(sc_entries, list):
                                        for i in sc_entries:
                                            if (
                                                isinstance(i, dict)
                                                and i.get("isDirectory")
                                                and i.get("path")
                                                and re.search(rf"\[tmdbid[=:]{tid_val}\]", str(i.get("name") or ""), re.I)
                                            ):
                                                alias_matches.append(posixpath.normpath(i["path"]))
                        if len(alias_matches) == 1:
                            alias_show_dir = alias_matches[0]
                            try:
                                alias_seasons = await cd2.list_files(alias_show_dir, force_refresh=True)
                            except Exception:
                                alias_seasons = None
                            if isinstance(alias_seasons, list):
                                season_matches = [
                                    posixpath.normpath(s["path"])
                                    for s in alias_seasons
                                    if isinstance(s, dict)
                                    and s.get("isDirectory")
                                    and s.get("path")
                                    and _parse_season_number(str(s.get("name") or "")) == rec.season_number
                                ]
                                if len(season_matches) == 1:
                                    resolved_alias_target = season_matches[0]
                    if not resolved_alias_target:
                        raise target_read_err
                    log.info(
                        "%s S%02d: 预期归档目录不存在，已按同分类唯一 [tmdbid=%s] 自愈对齐至真实归档季目录: %s",
                        rec.show_name, rec.season_number, rec.tmdb_id, resolved_alias_target,
                    )
                    archive_target = resolved_alias_target
                    norm_target = resolved_alias_target
                    rec.archive_target_path = resolved_alias_target
                    target_files = await cd2.list_files(archive_target, force_refresh=True)
                checked_listing(src_files, source_season_path)
                checked_listing(target_files, archive_target)

                from app.core.auxiliary_inventory import (
                    is_ignorable_junk_or_scrape_temp,
                    is_standard_scrape_asset,
                )
                from app.core.episode_parser import is_slot_eligible_derivative
                from app.core.segments import (
                    count_effective_segmented_units,
                    is_story_arc_episode_title_part,
                )

                src_video_eps: set[int] = set()
                src_subs: list[dict] = []
                auxiliary_folders = []
                preserved_auxiliary = []
                previous_auxiliary = cleanup_evidence.get("source_cleanup_auxiliary")
                if previous_auxiliary and not any(f["path"] == previous_auxiliary.get("source_path") for f in src_files):
                    if previous_auxiliary.get("cleaned_in_place"):
                        preserved_auxiliary.append(previous_auxiliary)
                    else:
                        previous_target = previous_auxiliary.get("target_path", "")
                        if (previous_auxiliary.get("source_path") != norm_src + "/合并保留"
                                or not (previous_target == norm_target + "/合并保留"
                                        or previous_target.startswith(norm_target + "/合并保留/"))
                                or posixpath.normpath(previous_target) != previous_target):
                            raise ValueError("既有附件保全回执与本季路径不一致")
                        await verify_preserved_folder(cd2, previous_auxiliary)
                        preserved_auxiliary.append(previous_auxiliary)
                src_unique_content_videos: list[tuple[dict, tuple]] = []
                unrecognized_videos: list[dict] = []
                for sf in src_files:
                    if sf.get("isDirectory"):
                        if sf["name"] != "合并保留":
                            raise ValueError("源季内另有子目录：" + sf["name"])
                        auxiliary_folders.append((sf["path"], await read_auxiliary_tree(cd2, sf["path"])))
                        continue
                    sf_name = sf.get("name", "")
                    if is_video_file(sf_name):
                        p_sf = parse_episode(sf_name, sf.get("path", ""), sf.get("size", 0))
                        # G10: 识别源端独有的加更/加长版/Vlog/纯享/先导等明确内容版本（先保全至归档再清源）
                        is_distinct_known_content = (
                            (p_sf.content_kind in ("vlog", "extra_ep", "pure", "pilot", "interview", "easter_egg"))
                            or (p_sf.content_kind == "regular" and p_sf.edit_version != "standard" and bool(p_sf.episode_numbers))
                        )
                        if is_distinct_known_content and int(sf.get("size") or 0) > 0:
                            src_unique_content_videos.append((sf, p_sf.content_unit_key))
                        elif _verified_video(p_sf, rec.season_number) and (
                            not segment_number(sf_name) or is_story_arc_episode_title_part(sf_name)
                        ):
                            src_video_eps.update(p_sf.episode_numbers)
                        else:
                            unrecognized_videos.append(sf)
                    elif is_subtitle_file(sf_name):
                        src_subs.append(sf)
                    elif (
                        not is_ignorable_junk_or_scrape_temp(sf_name)
                        and not is_standard_scrape_asset(sf_name)
                        and posixpath.splitext(sf_name)[1].lower() not in {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".tbn"}
                    ):
                        raise ValueError("源端另有待核对文件：" + sf_name)

                target_video_eps: set[int] = set()
                target_content_keys: set[tuple] = set()
                target_names_lower: set[str] = set()
                target_sub_sizes = {}
                for tf in target_files:
                    if tf.get("isDirectory"):
                        continue
                    tf_name = tf.get("name", "")
                    target_names_lower.add(tf_name.casefold())
                    if is_video_file(tf_name):
                        p_tf = parse_episode(tf_name, tf.get("path", ""), tf.get("size", 0))
                        target_content_keys.add(p_tf.content_unit_key)
                        if (
                            _verified_video(p_tf, rec.season_number)
                            and (not segment_number(tf_name) or is_story_arc_episode_title_part(tf_name))
                        ) or (
                            p_tf.file_size_bytes > 0
                            and p_tf.season_number in (None, rec.season_number)
                            and is_slot_eligible_derivative(p_tf)
                        ):
                            target_video_eps.update(
                                e for e in p_tf.episode_numbers if isinstance(e, int) and e > 0
                            )
                    elif is_subtitle_file(tf_name):
                        target_sub_sizes[tf_name.casefold()] = tf.get("size")

                if rec.total_episodes and rec.total_episodes > 0 and target_files:
                    arc_unit_check = count_effective_segmented_units(target_files, rec.season_number)
                    if (
                        arc_unit_check.get("contiguous")
                        and not arc_unit_check.get("has_incomplete")
                        and arc_unit_check.get("has_paired_parts")
                        and int(arc_unit_check.get("unit_count") or 0) >= int(rec.total_episodes)
                    ):
                        target_video_eps.update(range(1, int(rec.total_episodes) + 1))
                    elif not (set(range(1, rec.total_episodes + 1)) <= target_video_eps):
                        sf_clean = (
                            cleanup_evidence.get("source_fusion")
                            if isinstance(cleanup_evidence.get("source_fusion"), dict)
                            else {}
                        )
                        dual_clean = (
                            cleanup_evidence.get("dual_archive_info")
                            if isinstance(cleanup_evidence.get("dual_archive_info"), dict)
                            else {}
                        )
                        db_tot_clean = int((sf_clean or {}).get("douban_total") or 0)
                        persisted_arc_eps = {
                            int(x)
                            for x in ((dual_clean or {}).get("archived_episodes") or [])
                            if str(x).isdigit() and int(x) > 0
                        }
                        if (
                            bool((sf_clean or {}).get("is_split_edition"))
                            and db_tot_clean > 0
                            and set(range(1, db_tot_clean + 1)) <= target_video_eps
                            and set(range(1, int(rec.total_episodes) + 1)) <= persisted_arc_eps
                        ):
                            target_video_eps.update(range(1, int(rec.total_episodes) + 1))

                # 核验 A: 源端若含有无法识别集号的正片视频，绝对拦截删除（源集数与记录不变）
                if unrecognized_videos:
                    unrec_names = [f.get("name", "") for f in unrecognized_videos[:2]]
                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源端含有未识别集号的正片视频 ({unrec_names})，证据不足拦截删除！"
                    log.warning(err_msg)
                    errors.append(err_msg)
                    continue

                if not src_video_eps and not src_unique_content_videos:
                    # 源端仅剩附件且归档已独立完整覆盖全季（Section 6.1），或源季已确认清理仅继续收尾外层
                    if (season_already_deleted and target_video_eps) or (
                        rec.total_episodes and set(range(1, rec.total_episodes + 1)) <= target_video_eps
                    ):
                        pass
                    else:
                        has_video = any(not f.get("isDirectory") and is_video_file(f.get("name", "")) for f in src_files)
                        reason = "本层的视频均标记为花絮" if has_video else "源季目录本层没有支持的视频文件"
                        err_msg = f"{rec.show_name} S{rec.season_number:02d}: {reason}，已保留源目录。"
                        log.warning(err_msg)
                        errors.append(err_msg)
                        continue

                # 核验 B: 目标端必须完整包含源端所有正片集号 (source_eps ⊆ target_eps)，证据不足坚决拦截
                uncovered_eps = sorted(src_video_eps - target_video_eps)
                if rec.total_episodes and not set(range(1, rec.total_episodes + 1)) <= target_video_eps:
                    raise ValueError("归档目录已无法核实全季覆盖")
                if uncovered_eps:
                    err_msg = f"{rec.show_name} S{rec.season_number:02d}: 源端含有归档库未包含的集数 {uncovered_eps}，拦截删除！"
                    log.warning(err_msg)
                    errors.append(err_msg)
                    continue

                if any(posixpath.dirname(f["path"]) != norm_src for f in src_files):
                    raise ValueError("文件路径与源季目录不一致")

                # 核验 C (G10): 先保全源端独有加更/加长版/Vlog/纯享内容至归档目录，核验到达后再清源
                preserved_unique_names: set[str] = set()
                for uf, u_ckey in src_unique_content_videos:
                    u_name = uf.get("name", "")
                    if u_ckey in target_content_keys or u_name.casefold() in target_names_lower:
                        continue
                    try:
                        mv_u = await cd2.move_file(uf.get("path"), archive_target, skip_existing=True)
                        if not mv_u.get("success", False):
                            raise ValueError(f"网盘未确认独有内容 {u_name} 迁入归档成功")
                        preserved_unique_names.add(u_name)
                        log.info("源端清源前已安全保全独有内容至归档: %s -> %s", u_name, archive_target)
                    except Exception as u_mv_err:
                        raise ValueError(f"保全源端独有内容 {u_name} 失败") from u_mv_err

                # 核验 D: 源端独有外挂字幕自动迁移至目标库
                for sub in src_subs:
                    s_name = sub.get("name", "")
                    if s_name.casefold() in target_sub_sizes and sub.get("size") != target_sub_sizes[s_name.casefold()]:
                        raise ValueError("两端存在同名但大小不同的字幕：" + s_name)
                    if s_name.casefold() not in target_sub_sizes:
                        try:
                            moved = await cd2.move_file(sub.get("path"), archive_target, skip_existing=True)
                            if not moved.get("success", False):
                                raise ValueError("网盘未确认字幕移动成功")
                            log.info("源端残留清理前已安全迁移独有字幕: %s -> %s", s_name, archive_target)
                        except Exception as sub_mv_err:
                            raise ValueError(f"迁移字幕 {s_name} 失败") from sub_mv_err
                moved_names = {s["name"] for s in src_subs if s["name"].casefold() not in target_sub_sizes} | preserved_unique_names
                # v2.5.85：对已强读确认 100% 纯冗余刮削的历史遗留「合并保留」目录原地安全清理，绝不再迁入归档库造成污染。
                for folder_path, inventory in auxiliary_folders:
                    cleanup_evidence["source_cleanup_auxiliary"] = dict(
                        source_path=folder_path, target_path="", cleaned_in_place=True,
                        file_count=sum(not f["isDirectory"] for f in inventory.values()), state="pending"
                    )
                    rec.evidence_json = json.dumps(cleanup_evidence, ensure_ascii=False)
                    await db.commit()
                    preserved_auxiliary.append(await clean_legacy_auxiliary_folder(cd2, folder_path, inventory))
                    moved_names.add(posixpath.basename(folder_path))
                def signature(files):
                    return sorted((f["path"], f.get("size"), f.get("modified"), f.get("isDirectory"), str(f.get("id", "")))
                                  for f in files)
                fresh_source = [] if season_already_deleted else await cd2.list_files(source_season_path, force_refresh=True)
                checked_listing(fresh_source, source_season_path)
                if signature(fresh_source) != signature([f for f in src_files if f["name"] not in moved_names]):
                    raise ValueError("源季内容已变化，请重新初检")

                # 若保全了独有内容，核验目标归档目录中确已存在
                if preserved_unique_names:
                    fresh_target_after = await cd2.list_files(archive_target, force_refresh=True)
                    fresh_target_names = {f.get("name", "").casefold() for f in fresh_target_after}
                    missing_preserved = [n for n in preserved_unique_names if n.casefold() not in fresh_target_names]
                    if missing_preserved:
                        raise ValueError(f"归档目标未核验到保全文件: {missing_preserved}")

                if preserved_auxiliary:
                    # 附件迁移可能耗时：删除前复查归档正片和附件，不能沿用移动前的覆盖快照。
                    fresh_target = checked_listing(await cd2.list_files(archive_target, force_refresh=True), archive_target)
                    original_media = [f for f in target_files if not f["isDirectory"] and is_video_file(f["name"])]
                    original_paths = {f["path"] for f in original_media}
                    if signature([f for f in fresh_target if f["path"] in original_paths]) != signature(original_media):
                        raise ValueError("附件保全期间归档正片清单已变化，暂不清源")
                    for receipt in preserved_auxiliary:
                        await verify_preserved_folder(cd2, receipt)
                    final_source = [] if season_already_deleted else checked_listing(await cd2.list_files(source_season_path, force_refresh=True), source_season_path)
                    if signature(final_source) != signature(fresh_source):
                        raise ValueError("附件后验期间源季清单已变化，暂不清源")

            except Exception as chk_err:
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 校验两端文件清单失败 ({chk_err})，安全拦截源端删除！"
                log.warning(err_msg)
                errors.append(err_msg)
                continue

            try:
                # 1. 安全回收源端冗余季目录
                log.info("已通过全部覆盖门禁，正在安全清理源端冗余季目录: %s", source_season_path)
                if not season_already_deleted:
                    delete_receipt = await cd2.delete_file(source_season_path)
                    if not isinstance(delete_receipt, dict) or delete_receipt.get("success") is not True:
                        raise ValueError("源季删除回执未确认成功")
                    remaining_seasons = checked_listing(await cd2.list_files(show_path, force_refresh=True), show_path)
                    if any(f["path"] == source_season_path for f in remaining_seasons):
                        raise ValueError("源季删除后仍可见，尚未确认清理完成")
                cleanup_evidence["source_season_cleanup"] = dict(
                    verified=True, source_path=source_season_path, archive_target=archive_target)
                rec.evidence_json = json.dumps(cleanup_evidence, ensure_ascii=False)
                await db.commit()

                # 2. 空壳检查：仅在剧根仅剩空壳且无其他季/内容时清理剧根
                async def persist_root_intent(receipt):
                    cleanup_evidence["source_root_preservation"] = dict(receipt, state="pending")
                    rec.evidence_json = json.dumps(cleanup_evidence, ensure_ascii=False)
                    await db.commit()
                cleanup_info = await _inspect_and_cleanup_source_show_dir(
                    cd2, show_path, posixpath.dirname(archive_target), before_move=persist_root_intent,
                    previous_receipt=cleanup_evidence.get("source_root_preservation"),
                    defer_parent_refresh=effective_defer)
                shell_cleaned = bool(cleanup_info.get("cleaned"))
                deferred_verify_item = cleanup_info.get("deferred_parent_verify")
                cleanup_evidence["source_root_cleanup"] = cleanup_info
                if shell_cleaned and cleanup_evidence.get("source_root_preservation"):
                    cleanup_evidence["source_root_preservation"]["state"] = "completed"
                rec.evidence_json = json.dumps(cleanup_evidence, ensure_ascii=False)
                if cleanup_info.get("status") in {"cleanup_failed", "retained_unknown_attachments", "blocked_active_download"}:
                    from app.models.directory_audit import record_directory_cleanup_audit

                    rec.status = "already_archived"
                    rec.status_detail = "本季已清理，剧集外层待处理（外层待收尾）：" + str(cleanup_info.get("reason", ""))
                    affected_tasks.add(rec.task_id)
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: {rec.status_detail}")
                    await record_directory_cleanup_audit(
                        db,
                        source_show_path=show_path,
                        source_scope_root=norm_source_root,
                        show_name=rec.show_name or "",
                        tmdb_id=rec.tmdb_id,
                        action="clean_source_redundant",
                        season_state="season_cleaned",
                        root_state="root_cleanup_pending",
                        archive_target_path=posixpath.dirname(archive_target),
                        associated_seasons=[int(rec.season_number or 1)],
                        detail=cleanup_info,
                        origin_task_id=rec.task_id,
                    )
                    db.add(OperationLog(task_id=rec.task_id, season_record_id=rec.id,
                        action="clean_source_redundant", status="partial",
                        detail_json=json.dumps(dict(season_deleted=True, shell_cleaned=False,
                            shell_cleanup=cleanup_info, receipt=rec.status_detail), ensure_ascii=False)))
                    continue

                # 3. 仅在归档季实际迁入过独有字幕且尚未重读时刷新 archive_target；公共父目录避免无变动或重复强刷
                refresh_errors: list[str] = []
                if moved_names and not preserved_unique_names and not preserved_auxiliary and archive_target:
                    try:
                        await cd2.list_files(archive_target, force_refresh=True)
                    except Exception as re_err:
                        refresh_errors.append(f"{archive_target}: {re_err}")

                if shell_cleaned and deferred_verify_item:
                    target_deferred_list.append({
                        **deferred_verify_item,
                        "season_record_id": rec.id,
                        "show_name": rec.show_name,
                        "season_number": rec.season_number,
                    })
                elif shell_cleaned and show_path:
                    await _reconcile_sibling_virtual_shell_records(
                        db, show_path, exclude_record_id=rec.id
                    )
                    from app.models.directory_audit import SourceDirectoryLedger
                    for l_row in (await db.scalars(select(SourceDirectoryLedger).where(SourceDirectoryLedger.dir_path == posixpath.normpath(show_path)))).all():
                        l_row.ledger_status = "deleted_verified"
                        l_row.total_file_count = 0
                        l_row.video_file_count = 0

                success_count += 1
                rec.status = "cleaned_redundant"
                cleanup_evidence.pop("source_root_followup", None)
                cleanup_evidence["root_cleanup_state"] = "root_cleaned" if shell_cleaned else "root_retained_expected"
                if preserved_auxiliary:
                    cleanup_evidence["source_cleanup_auxiliary"]["state"] = "completed"
                rec.evidence_json = json.dumps(cleanup_evidence, ensure_ascii=False)
                if callable(getattr(db, "scalars", None)):
                    from app.services.show_root_cleanup_service import sync_archive_receipts_for_show_root

                    await sync_archive_receipts_for_show_root(
                        db,
                        [rec.id],
                        root_state="root_cleaned" if shell_cleaned else "root_retained_expected",
                        reason=str(cleanup_info.get("reason", "")),
                        migrated_assets=cleanup_info.get("migrated_assets") or [],
                        retained_items=cleanup_info.get("retained_items") or [],
                    )
                preserved_note = f"（已先保全 {len(preserved_unique_names)} 个独有内容至归档）" if preserved_unique_names else ""
                if preserved_auxiliary:
                    preserved_note += f"（已原地清理遗留合并保留目录内 {sum(r['file_count'] for r in preserved_auxiliary)} 个冗余刮削文件）"
                root_note = "剧集外层已移除" if shell_cleaned else "剧集外层保留：" + str(cleanup_info.get("reason", ""))
                rec.status_detail = f"本季已清理，{root_note}；归档已保留{preserved_note}"
                cleanup_notes.append(f"{rec.show_name} S{rec.season_number:02d}: {root_note}")
                affected_tasks.add(rec.task_id)
                from app.models.directory_audit import record_directory_cleanup_audit
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=show_path,
                    source_scope_root=norm_source_root,
                    show_name=rec.show_name or "",
                    tmdb_id=rec.tmdb_id,
                    action="clean_source_redundant",
                    season_state="season_cleaned",
                    root_state="root_cleaned" if shell_cleaned else "root_retained_expected",
                    archive_target_path=posixpath.dirname(archive_target),
                    associated_seasons=[int(rec.season_number or 1)],
                    detail=cleanup_info,
                    origin_task_id=rec.task_id,
                )

                op_log = OperationLog(
                    task_id=rec.task_id,
                    season_record_id=rec.id,
                    action="clean_source_redundant",
                    status="completed",
                    detail_json=json.dumps({
                        "show": rec.show_name,
                        "season": rec.season_number,
                        "deleted_path": source_season_path,
                        "preserved_unique_files": sorted(preserved_unique_names),
                        "preserved_auxiliary_folders": [{k: v for k, v in r.items() if k != "inventory"} for r in preserved_auxiliary],
                        "shell_cleaned": shell_cleaned,
                        "shell_cleanup": cleanup_info,
                        "refresh_errors": refresh_errors,
                        "receipt": rec.status_detail,
                    }, ensure_ascii=False),
                )
                db.add(op_log)
                if not refresh_errors and not (deferred_verify_item and deferred_verifications_out is not None):
                    verified_redundant[rec.id] = source_season_path
                    if shell_cleaned:
                        verified_shells[rec.id] = show_path

            except Exception as e:
                err_msg = f"{rec.show_name} S{rec.season_number:02d}: 清理失败 - {str(e)[:150]}"
                log.error(err_msg)
                errors.append(err_msg)

        if deferred_verifications_out is None and local_deferred_verifications:
            batch_failures = await _verify_deferred_deleted_dirs_batch(cd2, db, local_deferred_verifications)
            for bf in batch_failures:
                verified_redundant.pop(bf["season_record_id"], None)
                verified_shells.pop(bf["season_record_id"], None)
                success_count = max(0, success_count - 1)
                errors.append(f"{bf['show_name']} S{bf['season_number']:02d}: {bf['error']}")

        if not skip_summary_refresh:
            for tid in affected_tasks:
                await _refresh_task_summary(tid, db)

        await db.commit()
        if verified_shells or verified_redundant:
            await _close_verified_source_issues(db, verified_redundant.values(), verified_shells.values())

    finally:
        if owns_cd2:
            await cd2.close()

    msg = f"清源结果：{success_count}/{len(records)} 季完成，其余未确认完成"
    if cleanup_notes:
        msg += "；" + "; ".join(cleanup_notes[:2])
    if errors:
        msg += f"，遇到 {len(errors)} 项提醒: {'; '.join(errors[:2])}"

    return StatusResponse(ok=success_count > 0, message=msg)


@router.post("/calibrate-episodes", response_model=StatusResponse)
async def calibrate_episodes(
    body: CalibrateEpisodesRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """人工校准剧季官方总集数（解决综艺拆分、网络短剧TMDB虚标等元数据失真问题）。"""
    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        return StatusResponse(ok=False, message="剧季记录不存在")

    # SCAN-08 安全门禁：总集数必须大于 0，非法输入明确拒绝
    if body.total_episodes is None or body.total_episodes <= 0:
        return StatusResponse(ok=False, message=f"非法总集数 ({body.total_episodes})，总集数必须为大于 0 的正整数")

    if rec.status in ("archive_check", "period_review", "period_ready", "period_missing", "identity_review", "already_archived", "manually_handled", "verified_complete"):
        return StatusResponse(ok=False, message="归档核对记录需通过重新初检更新")
    c_info = json.loads(rec.conflict_json or "{}") if getattr(rec, "conflict_json", None) else {}
    if isinstance(c_info, dict) and c_info.get("blocking"):
        return StatusResponse(ok=False, message="存在作品身份冲突，请先在身份确认面板核对或撤销后再校准")

    old_total = rec.total_episodes
    rec.total_episodes = body.total_episodes

    recognized = json.loads(rec.recognized_episodes_json or "[]")
    duplicates = json.loads(rec.duplicate_episodes_json or "[]")

    expected = set(range(1, body.total_episodes + 1))
    missing = sorted(expected - set(recognized))
    rec.missing_episodes_json = json.dumps(missing)

    eff_finished = bool(rec.season_finished) if rec.season_finished is not None else False
    new_status, new_detail = diagnose_season(
        recognized=recognized,
        total_episodes=body.total_episodes,
        season_finished=eff_finished,
        has_duplicates=bool(duplicates),
        duplicate_episodes=duplicates,
    )
    rec.status = new_status
    rec.status_detail = f"人工已校准总集数为 {body.total_episodes} 集（原 {old_total} 集）：{new_detail}"

    await _refresh_task_summary(rec.task_id, db)
    await db.commit()

    return StatusResponse(
        ok=True,
        message=f"已成功将 {rec.show_name} S{rec.season_number:02d} 总集数校准为 {body.total_episodes} 集，最新状态：{new_status}"
    )


class DeleteSourceShowRequest(BaseModel):
    season_record_id: str


@router.post("/delete-source-show", response_model=StatusResponse)
async def delete_source_show(
    body: DeleteSourceShowRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """彻底删除源端整个剧集目录及其所有文件，并在删除后强制刷新父目录。"""
    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        return StatusResponse(ok=False, message="剧季记录不存在")

    show_path = rec.show_path
    if not show_path or len(show_path.strip("/").split("/")) < 2:
        return StatusResponse(ok=False, message=f"非法或不安全的剧集源路径: {show_path}")

    import posixpath
    settings = get_settings()
    norm_show_path = posixpath.normpath(show_path)

    # 安全红线 1: 绝对禁止将根目录或顶层作为剧集删除
    if not norm_show_path or norm_show_path in ("/", ".", "..") or len(norm_show_path.strip("/").split("/")) < 2:
        return StatusResponse(ok=False, message=f"非法或危险的剧集源路径: {show_path}")

    # 安全红线 2: 绝对禁止删除配置的源根目录自身 (P0-3)
    source_root = settings.source_root.rstrip("/")
    norm_source_root = posixpath.normpath(source_root) if source_root else ""
    if norm_source_root:
        if norm_show_path == norm_source_root:
            return StatusResponse(ok=False, message=f"严重危险拦截：禁止删除受控源根目录本身 ({show_path})！")
        if not norm_show_path.startswith(norm_source_root + "/"):
            return StatusResponse(ok=False, message=f"目标路径不在受控源目录下: {show_path}")

    # 安全红线 3: 绝对禁止将归档根目录及其子项作为源端删除
    archive_root = settings.archive_root.rstrip("/")
    norm_archive_root = posixpath.normpath(archive_root) if archive_root else ""
    if norm_archive_root:
        if norm_show_path == norm_archive_root or norm_show_path.startswith(norm_archive_root + "/"):
            return StatusResponse(ok=False, message=f"严重危险拦截：目标路径属于归档库根目录或其子路径，严禁删除: {show_path}")

    if rec.status in ("download_needed", "period_missing"):
        return StatusResponse(ok=False, message="缺集待补剧集严禁删除源端整剧，仅支持推送补缺")
    return StatusResponse(
        ok=False,
        message="安全拦截：异常剧集模块已禁止整剧级删除父目录，仅支持单季级受控清理",
    )
    c_info = json.loads(rec.conflict_json or "{}") if getattr(rec, "conflict_json", None) else {}
    if isinstance(c_info, dict) and c_info.get("blocking"):
        return StatusResponse(ok=False, message="存在作品身份冲突，安全拦截删除源端目录")

    cd2 = CloudDrive2Client()
    try:
        blocked_group = await find_blocking_group_for_record(
            db, rec, cd2_client=cd2, operation="delete_source_show"
        )
        if blocked_group is not None:
            await db.commit()
            return StatusResponse(
                ok=False,
                message=(
                    f"存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），"
                    f"安全拦截删除源端目录：{blocked_group.invalidated_reason or '请先确认归档目标或标记有意共存'}"
                ),
            )
        # 1. 物理删除源端剧集完整目录（移至回收站）
        log.warning("用户主动请求删除源端剧集目录: %s (关联记录: %s)", show_path, rec.id)
        await cd2.delete_file(show_path)

        # 2. 刷新父级目录（强制同步网盘最新文件列表）
        parent_dir = show_path.rsplit("/", 1)[0]
        try:
            await cd2.list_files(parent_dir, force_refresh=True)
            log.info("已成功强制刷新源端父级目录: %s", parent_dir)
        except Exception as ref_err:
            log.warning("强制刷新源端父级目录失败: %s - %s", parent_dir, ref_err)

        # 3. 从数据库中级联清理同属该 task_id 和该 show_path 的所有季记录
        stmt = select(SeasonRecord).where(
            SeasonRecord.task_id == rec.task_id,
            SeasonRecord.show_path == show_path,
        )
        show_recs = (await db.scalars(stmt)).all()
        for sr in show_recs:
            await db.delete(sr)

        task_id = rec.task_id
        await _refresh_task_summary(task_id, db)
        await db.commit()

        # 4. 记录审计日志 (F04 修复字段模型定义)
        op_log = OperationLog(
            task_id=task_id,
            season_record_id=rec.id,
            action="delete_source_show",
            status="completed",
            detail_json=json.dumps({
                "show_name": rec.show_name,
                "deleted_show_path": show_path,
                "refreshed_parent": parent_dir,
            }, ensure_ascii=False),
        )
        db.add(op_log)
        await db.commit()

        return StatusResponse(
            ok=True,
            message=f"已成功删除源端剧集目录: {rec.show_name}，并完成源路径强制刷新！"
        )
    except Exception as e:
        log.error("删除源端剧集失败 %s: %s", show_path, e)
        return StatusResponse(ok=False, message=f"删除源端失败: {str(e)[:200]}")
    finally:
        await cd2.close()


def _fmt_bytes(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return "0 B"
    gb = 1024 ** 3
    mb = 1024 ** 2
    if size_bytes >= gb:
        return f"{size_bytes / gb:.2f} GiB"
    return f"{size_bytes / mb:.1f} MiB"


class DeleteSourceSeasonPreviewRequest(BaseModel):
    season_record_id: str


class DeleteSourceSeasonRequest(BaseModel):
    season_record_id: str
    confirm_abandon: bool = True


@router.post("/delete-source-season/preview")
async def preview_delete_source_season(
    body: DeleteSourceSeasonPreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """预览单季源端删除影响 — 用于放弃补缺时，展示将失去的正片、附件及活跃任务状态。"""
    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        return {"ok": False, "message": "剧季记录不存在"}

    from app.core.season_classifier import get_record_work_main_category
    work_cat = await get_record_work_main_category(db, rec)
    if work_cat == "airing" or rec.status == "airing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前作品季处于「连载留源」状态，连载期严禁执行单季删源"
        )

    if rec.status != "already_archived":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"「缺集待补」已取消删除源端入口，单季清源仅限「待复核清理」中经核验通过的归档已齐季（already_archived）执行，当前状态为: {rec.status}"
        )

    season_path = rec.season_path
    if not season_path or len(season_path.strip("/").split("/")) < 2:
        return {"ok": False, "message": f"非法或不安全的剧季源路径: {season_path}"}

    settings = get_settings()
    norm_season_path = posixpath.normpath(season_path)
    source_root = settings.source_root.rstrip("/")
    norm_source_root = posixpath.normpath(source_root) if source_root else ""
    archive_root = settings.archive_root.rstrip("/")
    norm_archive_root = posixpath.normpath(archive_root) if archive_root else ""

    if not norm_source_root or not (norm_season_path.startswith(norm_source_root + "/") and norm_season_path != norm_source_root):
        return {"ok": False, "message": f"目标路径不在受控源目录下或属于根目录: {season_path}"}
    if norm_archive_root and (norm_season_path == norm_archive_root or norm_season_path.startswith(norm_archive_root + "/")):
        return {"ok": False, "message": f"严重危险拦截：目标路径属于归档库根目录或其子路径: {season_path}"}

    stmt_shared = select(SeasonRecord).where(
        SeasonRecord.task_id == rec.task_id,
        SeasonRecord.season_path == rec.season_path,
        SeasonRecord.id != rec.id,
    )
    shared_recs = list((await db.scalars(stmt_shared)).all())
    if shared_recs:
        other_seasons = [f"S{s.season_number:02d}" for s in shared_recs]
        return {
            "ok": False,
            "message": f"该路径被多个季度共享 ({', '.join(other_seasons)})，为平铺整剧目录，禁止按季单独删除目录以防误伤其他季正片！",
        }

    # 检查当前任务或数据库中该剧目是否已无其他有效剧季记录
    stmt_other = (
        select(SeasonRecord).where(
            SeasonRecord.show_path == rec.show_path,
            SeasonRecord.id != rec.id,
        )
        if rec.show_path
        else select(SeasonRecord).where(
            SeasonRecord.task_id == rec.task_id,
            SeasonRecord.show_name == rec.show_name,
            SeasonRecord.id != rec.id,
        )
    )
    other_recs = list((await db.scalars(stmt_other)).all())
    active_other_seasons = [s for s in other_recs if s.status != "source_absent"]

    task = await db.get(Task, rec.task_id)
    task_source_path = posixpath.normpath(task.source_path) if (task and task.source_path) else ""

    will_delete_show_dir = False
    target_delete_path = norm_season_path
    if len(active_other_seasons) == 0 and rec.show_path:
        norm_show_path = posixpath.normpath(rec.show_path)
        if (
            norm_source_root
            and norm_show_path.startswith(norm_source_root + "/")
            and norm_show_path != norm_source_root
            and norm_show_path != task_source_path
            and not (norm_archive_root and (norm_show_path == norm_archive_root or norm_show_path.startswith(norm_archive_root + "/")))
            and len(norm_show_path.strip("/").split("/")) >= 2
        ):
            will_delete_show_dir = True
            target_delete_path = norm_show_path

    cd2 = CloudDrive2Client()
    files_list: list[dict] = []
    total_size = 0
    video_files: list[dict] = []
    sub_files: list[dict] = []
    extra_files: list[dict] = []
    present_eps: set[int] = set()

    try:
        raw_files = await cd2.list_files(season_path, force_refresh=True)
        for f in raw_files:
            if f.get("isDirectory"):
                continue
            fname = str(f.get("name") or "")
            fsize = int(f.get("size") or 0)
            total_size += fsize
            fitem = {"name": fname, "size": fsize, "size_display": _fmt_bytes(fsize)}
            files_list.append(fitem)
            if is_video_file(fname):
                video_files.append(fitem)
                ep_obj = parse_episode(fname, f.get("path", ""), fsize)
                if _verified_video(ep_obj, rec.season_number):
                    present_eps.update(ep_obj.episode_numbers)
            elif is_subtitle_file(fname):
                sub_files.append(fitem)
            else:
                extra_files.append(fitem)
    except Exception as list_err:
        log.warning("读取源端季文件清单异常: %s", list_err)
    finally:
        await cd2.close()

    active_downloads: list[dict] = []
    if settings.mp_url and settings.mp_token:
        try:
            from app.clients.moviepilot import MoviePilotClient
            mp = MoviePilotClient()
            try:
                dls = await mp.get_active_downloads()
                if isinstance(dls, list):
                    for dl in dls:
                        dl_title = str(dl.get("title") or dl.get("name") or "")
                        dl_tid = str(dl.get("tmdb_id") or dl.get("tmdbid") or "")
                        if rec.tmdb_id and dl_tid and str(rec.tmdb_id) == dl_tid:
                            active_downloads.append({"title": dl_title, "id": dl.get("id") or dl.get("download_id")})
                        elif rec.show_name and rec.show_name in dl_title:
                            active_downloads.append({"title": dl_title, "id": dl.get("id") or dl.get("download_id")})
            finally:
                await mp.close()
        except Exception:
            pass

    sorted_present = sorted(present_eps)
    loss_msg = (
        f"源端本季现有 {len(sorted_present)} 集正片（{', '.join(f'E{e:02d}' for e in sorted_present[:10])}{'...' if len(sorted_present) > 10 else ''}），"
        f"删除后将彻底失去这 {len(sorted_present)} 集文件！"
        if sorted_present else "源端本季未发现有效正片文件（仅有残余非视频或空目录）"
    )

    warnings_list = [loss_msg] if loss_msg else []
    if will_delete_show_dir:
        warnings_list.append(
            f"检测到该剧目在当前任务/数据库中已无其他有效剧季，本次将直接删除整剧目录【{target_delete_path}】"
            f"（彻底清除海报、nfo等刮削伴生文件），删除后将在初检目录【{task_source_path or posixpath.dirname(target_delete_path)}】中执行 CloudDrive2 强制刷新。"
        )

    payload = {
        "season_record_id": rec.id,
        "show_name": rec.show_name,
        "season_number": rec.season_number,
        "season_path": rec.season_path,
        "show_path": rec.show_path or "",
        "task_source_path": task_source_path,
        "will_delete_show_dir": will_delete_show_dir,
        "target_delete_path": target_delete_path,
        "active_other_seasons_count": len(active_other_seasons),
        "archive_target_path": rec.archive_target_path or "",
        "archive_impact": "none",
        "archive_impact_note": "仅删除源端本季范围，归档库与同剧其他季目录不受影响",
        "total_files": len(files_list),
        "total_size_bytes": total_size,
        "total_size_display": _fmt_bytes(total_size),
        "video_count": len(video_files),
        "sub_count": len(sub_files),
        "extra_count": len(extra_files),
        "file_stats": {
            "video_count": len(video_files),
            "sub_count": len(sub_files),
            "other_count": len(extra_files),
            "total_size_bytes": total_size,
            "total_size_display": _fmt_bytes(total_size),
        },
        "present_episodes": sorted_present,
        "episodes": [f"S{rec.season_number:02d}E{ep:02d}" for ep in sorted_present],
        "missing_episodes": json.loads(rec.missing_episodes_json or "[]"),
        "has_active_downloads": len(active_downloads) > 0,
        "has_active_mp_downloads": len(active_downloads) > 0,
        "active_downloads": active_downloads,
        "loss_warning": loss_msg,
        "warnings": warnings_list,
    }

    return {
        "ok": True,
        **payload,
        "data": payload,
    }


@router.post("/delete-source-season", response_model=StatusResponse)
async def delete_source_season(
    body: DeleteSourceSeasonRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """彻底删除源端本季目录及其所有文件，放弃补缺并结案。"""
    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        return StatusResponse(ok=False, message="剧季记录不存在")

    from app.core.season_classifier import get_record_work_main_category
    work_cat = await get_record_work_main_category(db, rec)
    if work_cat == "airing" or rec.status == "airing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前作品季处于「连载留源」状态，连载期严禁执行单季删源"
        )

    if rec.status != "already_archived":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"「缺集待补」已取消删除源端入口，单季清源仅限「待复核清理」中经核验通过的归档已齐季（already_archived）执行，当前状态为: {rec.status}"
        )

    if not body.confirm_abandon:
        return StatusResponse(ok=False, message="未确认执行源端清理")

    # 统一委派至归档已齐安全清源引擎（先保全独有加更/加长/Vlog/字幕 -> 核验归档 -> 回收源季 -> 空壳清理 -> 刷新 -> 结案）
    return await clean_source_redundant(_ArchiveRequest(season_record_ids=[rec.id]), db)

    season_path = rec.season_path
    if not season_path or len(season_path.strip("/").split("/")) < 2:
        return StatusResponse(ok=False, message=f"非法或不安全的剧季源路径: {season_path}")

    settings = get_settings()
    norm_season_path = posixpath.normpath(season_path)
    source_root = settings.source_root.rstrip("/")
    norm_source_root = posixpath.normpath(source_root) if source_root else ""
    archive_root = settings.archive_root.rstrip("/")
    norm_archive_root = posixpath.normpath(archive_root) if archive_root else ""

    if not norm_source_root or not (norm_season_path.startswith(norm_source_root + "/") and norm_season_path != norm_source_root):
        return StatusResponse(ok=False, message=f"目标路径不在受控源目录下或属于根目录: {season_path}")
    if norm_archive_root and (norm_season_path == norm_archive_root or norm_season_path.startswith(norm_archive_root + "/")):
        return StatusResponse(ok=False, message=f"严重危险拦截：目标路径属于归档库根目录或其子路径: {season_path}")

    stmt_shared = select(SeasonRecord).where(
        SeasonRecord.task_id == rec.task_id,
        SeasonRecord.season_path == rec.season_path,
        SeasonRecord.id != rec.id,
    )
    shared_recs = list((await db.scalars(stmt_shared)).all())
    if shared_recs:
        other_seasons = [f"S{s.season_number:02d}" for s in shared_recs]
        return StatusResponse(
            ok=False,
            message=f"该路径被多个季度共享 ({', '.join(other_seasons)})，为平铺整剧目录，严禁按季删除整剧目录！",
        )

    # 检查当前任务或数据库中该剧目是否已无其他有效剧季记录
    stmt_other = (
        select(SeasonRecord).where(
            SeasonRecord.show_path == rec.show_path,
            SeasonRecord.id != rec.id,
        )
        if rec.show_path
        else select(SeasonRecord).where(
            SeasonRecord.task_id == rec.task_id,
            SeasonRecord.show_name == rec.show_name,
            SeasonRecord.id != rec.id,
        )
    )
    other_recs = list((await db.scalars(stmt_other)).all())
    active_other_seasons = [s for s in other_recs if s.status != "source_absent"]

    task = await db.get(Task, rec.task_id)
    task_source_path = posixpath.normpath(task.source_path) if (task and task.source_path) else ""

    will_delete_show_dir = False
    target_delete_path = norm_season_path
    delete_type = "season_dir"

    if len(active_other_seasons) == 0 and rec.show_path:
        norm_show_path = posixpath.normpath(rec.show_path)
        if (
            norm_source_root
            and norm_show_path.startswith(norm_source_root + "/")
            and norm_show_path != norm_source_root
            and norm_show_path != task_source_path
            and not (norm_archive_root and (norm_show_path == norm_archive_root or norm_show_path.startswith(norm_archive_root + "/")))
            and len(norm_show_path.strip("/").split("/")) >= 2
        ):
            will_delete_show_dir = True
            target_delete_path = norm_show_path
            delete_type = "show_dir"

    cd2 = CloudDrive2Client()
    try:
        blocked_group = await find_blocking_group_for_record(
            db, rec, cd2_client=cd2, operation="delete_source_season"
        )
        if blocked_group is not None:
            await db.commit()
            return StatusResponse(
                ok=False,
                message=(
                    f"存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），"
                    f"安全拦截删除源端目录：{blocked_group.invalidated_reason or '请先确认归档目标或标记有意共存'}"
                ),
            )

        log.warning(
            "用户主动放弃补缺，删除%s: %s (关联记录: %s, 无其他有效季=%s)",
            "整剧目录" if delete_type == "show_dir" else "源端本季目录",
            target_delete_path,
            rec.id,
            will_delete_show_dir,
        )
        await cd2.delete_file(target_delete_path)

        # 删除后在该任务的初检目录中执行CloudDrive2的刷新操作
        refresh_dir = task_source_path or posixpath.dirname(target_delete_path)
        try:
            await cd2.list_files(refresh_dir, force_refresh=True)
            log.info("已成功在初检目录强制刷新 CloudDrive2 缓存: %s", refresh_dir)
        except Exception as ref_err:
            log.warning("强制刷新初检目录缓存失败: %s - %s", refresh_dir, ref_err)

        rec.status = "source_absent"
        if delete_type == "show_dir":
            rec.status_detail = f"用户主动放弃补缺，该剧目已无其他有效季，已直接删除整剧目录 ({target_delete_path})"
        else:
            rec.status_detail = f"用户主动放弃补缺，已删除源端本季目录 ({target_delete_path})"

        from app.models.gap_fill import GapFillEpisode
        ep_rows = list((await db.scalars(
            select(GapFillEpisode).where(
                GapFillEpisode.task_id == rec.task_id,
                GapFillEpisode.season_path == season_path.rstrip("/"),
            )
        )).all())
        for ep in ep_rows:
            ep.state = "cancelled_or_failed"
            ep.outcome_code = "user_abandoned_deleted"
            ep.reason = "用户主动放弃补缺并删除源端目录"

        task_id = rec.task_id
        await _refresh_task_summary(task_id, db)
        await db.commit()

        op_log = OperationLog(
            task_id=task_id,
            season_record_id=rec.id,
            action="delete_source_season",
            status="completed",
            detail_json=json.dumps({
                "show_name": rec.show_name,
                "season_number": rec.season_number,
                "season_path": season_path,
                "deleted_path": target_delete_path,
                "delete_type": delete_type,
                "will_delete_show_dir": will_delete_show_dir,
                "refreshed_dir": refresh_dir,
                "task_source_path": task_source_path,
                "reason": "user_abandoned_deleted",
            }, ensure_ascii=False),
        )
        db.add(op_log)
        await db.commit()

        success_msg = (
            f"已成功删除【{rec.show_name}】整剧目录并在初检目录刷新云盘缓存！"
            if delete_type == "show_dir"
            else f"已成功删除【{rec.show_name} S{rec.season_number:02d}】源端目录并在初检目录刷新云盘缓存！"
        )
        return StatusResponse(
            ok=True,
            message=success_msg,
        )
    except Exception as e:
        log.error("删除源端本季目录失败 %s: %s", season_path, e)
        return StatusResponse(ok=False, message=f"删除源端本季目录失败: {str(e)[:200]}")
    finally:
        await cd2.close()


async def _verified_deleted_names(db: AsyncSession, record_ids: list[str]) -> dict[str, set[str]]:
    """一次读取成功实物核验的清理回执，用于辨认历史残留附件。"""
    result: dict[str, set[str]] = {}
    if not record_ids:
        return result
    logs = (await db.scalars(select(OperationLog).where(
        OperationLog.season_record_id.in_(record_ids),
        OperationLog.action == "clean_duplicate",
        OperationLog.status == "completed",
    ))).all()
    for row in logs:
        try:
            detail = json.loads(row.detail_json or "{}")
        except (ValueError, TypeError):
            continue
        if detail.get("verification_passed") is not True:
            continue
        names = result.setdefault(row.season_record_id, set())
        names.update(posixpath.basename(p) for p in detail.get("deleted_paths", []) if is_video_file(p))
    return result


# ---------- 统一批量「执行推荐处理」预览与闭环执行 (v2.5.45 · Section 9 / G23 / G24 / G28) ----------

_RECOMMENDED_BATCH_PLANS: dict[str, dict[str, Any]] = {}


class RecommendedPlanRequest(BaseModel):
    task_id: str
    season_record_ids: list[str] | None = None
    group_ids: list[str] | None = None
    mode: str = "all"  # "all" | "merge_directory" | "redundant_clean"


class RecommendedExecuteRequest(BaseModel):
    task_id: str
    plan_id: str


@router.post("/recommended-plan")
async def build_recommended_batch_plan(
    body: RecommendedPlanRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """为当前任务（或选定项目）生成「执行推荐处理」统一批量预览计划（不执行写入）。

    汇总三类可执行动作：
    1. 同 ID 目录规范化归并 (merge_items)
    2. 同内容副本清理 (clean_items)
    3. 归档已齐源端清理 (redundant_source_items)
    分别统计作品季数、目录组数、文件数和预计可回收容量，避免重复计数。
    """
    from uuid import uuid4
    from app.core.directory_merge import build_directory_merge_plan
    from app.core.season_classifier import TERMINAL_STATUSES, consolidate_seasons_to_work_records
    from app.models.directory_group import DirectoryGroup

    task = await db.get(Task, body.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    mode = str(body.mode or "all").strip().lower()
    if mode not in ("all", "merge_directory", "redundant_clean"):
        raise HTTPException(status_code=400, detail=f"不支持的批量处理模式: {mode}")
    include_merge = mode in ("all", "merge_directory")
    include_clean = mode in ("all", "redundant_clean")

    rows = list((await db.scalars(
        select(SeasonRecord).where(
            SeasonRecord.task_id == body.task_id,
            SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES)),
        )
    )).all())
    pending_groups = list((await db.scalars(
        select(DirectoryGroup).where(
            DirectoryGroup.task_id == body.task_id,
            DirectoryGroup.status == "pending_confirm",
        )
    )).all())
    pending_dg_ids = {g.id for g in pending_groups}

    work_records, _ = consolidate_seasons_to_work_records(rows, pending_dg_ids)
    review_works = [w for w in work_records if w.get("main_category") == "review"]
    if body.season_record_ids:
        sel_set = set(body.season_record_ids)
        review_works = [
            w for w in review_works
            if w.get("id") in sel_set or any(pid in sel_set for pid in (w.get("participating_record_ids") or []))
        ]

    merge_items: list[dict[str, Any]] = []
    clean_items: list[dict[str, Any]] = []
    redundant_source_items: list[dict[str, Any]] = []
    legacy_hebing_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []

    cd2 = CloudDrive2Client()
    sem = asyncio.Semaphore(10)
    plans_to_persist: list[tuple[DirectoryGroup, dict[str, Any]]] = []
    try:
        # 1. 同 ID 多目录规范化归并组级计划 (G06-G08) — 并发只读盘点，避免持锁阻塞 SQLite
        target_groups = pending_groups if include_merge else []
        if include_merge and body.group_ids:
            g_sel = set(body.group_ids)
            target_groups = [g for g in pending_groups if g.id in g_sel]

        async def _plan_one_group(grp: DirectoryGroup) -> tuple[DirectoryGroup, dict[str, Any] | None, str | None]:
            async with sem:
                try:
                    m_plan = await asyncio.wait_for(
                        build_directory_merge_plan(
                            db,
                            body.task_id,
                            grp.id,
                            all_seasons=True,
                            auto_canonical_target=True,
                            smart_collision=True,
                            cd2_client=cd2,
                            persist_plan=False,
                            force_refresh=False,
                            task_obj=task,
                            group_obj=grp,
                            prefetched_season_records=rows,
                        ),
                        timeout=20.0,
                    )
                    return grp, m_plan, None
                except asyncio.TimeoutError:
                    return grp, None, "读取目录超时 (20s)，请稍后重试或单独处理"
                except Exception as mg_err:
                    return grp, None, str(mg_err)

        group_results = await asyncio.gather(*(_plan_one_group(g) for g in target_groups))
        for grp, m_plan, err_msg in group_results:
            entries = json.loads(grp.paths_json or "[]")
            work_title = next((r.show_name for r in rows if str(r.tmdb_id) == str(grp.tmdb_id)), "")
            group_title = work_title or next((e.get("raw_name") for e in entries if e.get("raw_name")), f"TMDB {grp.tmdb_id}")
            group_context = {"tmdb_id": grp.tmdb_id, "paths": [e.get("norm_path") for e in entries if e.get("norm_path")]}
            if err_msg or m_plan is None:
                skipped_items.append({
                    "kind": "merge_directory",
                    "group_id": grp.id,
                    "title": group_title,
                    **group_context,
                    "reason": err_msg or "未知错误",
                    "reason_type": "read_error",
                    "next_action": "恢复目录读取后重新预览",
                })
            elif m_plan.get("can_execute") and (m_plan.get("files_to_move") or m_plan.get("collision_dedup_items") or m_plan.get("assets_to_preserve") or m_plan.get("directories_to_clean") or m_plan.get("junk_files_to_clean") or m_plan.get("align_only")):
                plans_to_persist.append((grp, m_plan))
                merge_items.append({
                    "group_id": grp.id,
                    "title": group_title,
                    "tmdb_id": grp.tmdb_id,
                    "plan_id": m_plan["plan_id"],
                    "canonical_dir_name": m_plan.get("canonical_dir_name") or "",
                    "naming_basis": m_plan.get("naming_basis") or "",
                    "source_target_show_path": m_plan["source_target_show_path"],
                    "source_target_will_create": bool(m_plan.get("source_target_will_create")),
                    "merge_from_show_paths": m_plan.get("merge_from_show_paths") or [],
                    "affected_seasons": m_plan.get("affected_seasons") or [1],
                    "file_count": len(m_plan.get("files_to_move") or []),
                    "asset_count": len(m_plan.get("assets_to_preserve") or []),
                    "empty_dir_count": len(m_plan.get("directories_to_clean") or []),
                    "junk_file_count": len(m_plan.get("junk_files_to_clean") or []),
                    "is_empty_shell_cleanup": bool(m_plan.get("is_empty_shell_cleanup")),
                    "align_only": bool(m_plan.get("align_only")),
                    "changes_season_files": bool(m_plan.get("files_to_move") or m_plan.get("collision_dedup_items")),
                    "dedup_count": len(m_plan.get("collision_dedup_items") or []),
                    "isolated_conflicts": m_plan.get("isolated_conflicts") or [],
                    "prefix_selection_basis": m_plan.get("prefix_selection_basis") or "",
                })
            else:
                isolated = m_plan.get("isolated_conflicts") or []
                deferred = m_plan.get("deferred_active_downloads") or []
                reasons = m_plan.get("block_reasons") or []
                reason_type = "directory_blocked"
                if not reasons and isolated:
                    reasons = list(dict.fromkeys(i.get("reason") or "文件归属待核实" for i in isolated))
                    reason_type = "file_conflict"
                elif not reasons and deferred:
                    reasons = [f"{len(deferred)} 个文件仍有下载写入，稳定文件已独立处理"]
                    reason_type = "active_download"
                skipped_items.append({
                    "kind": "merge_directory",
                    "group_id": grp.id,
                    "title": group_title,
                    **group_context,
                    "reason": "; ".join(reasons[:3]) or "未生成有效目录动作，需重新读取本组文件清单",
                    "reason_type": reason_type,
                    "affected_files": [{"name":i.get("filename"), "path":i.get("source_path"), "reason":i.get("reason")} for i in (isolated+deferred)],
                    "next_action": "下载结束后更新预览" if deferred and not isolated else "查看本作品的具体文件与路径",
                })

        # 2. 同内容副本清理 & 归档已齐清源 — 并发盘点文件指纹
        clean_candidates: list[dict[str, Any]] = []
        row_by_id = {r.id: r for r in rows}
        executable_group_ids = {m["group_id"] for m in merge_items}

        def pending_group_for_work(work):
            row = row_by_id.get(work.get("id"))
            if row is None:
                return None
            for group in pending_groups:
                entries = json.loads(group.paths_json or "[]")
                if any(normalize_dir_path(e.get("norm_path")) == normalize_dir_path(row.show_path) for e in entries):
                    return group
            return None

        for w in (review_works if include_clean else []):
            rec_id = w.get("id")
            if not rec_id:
                continue
            r_kind = w.get("review_action_kind") or ""
            if r_kind == "clean_redundant_source" or w.get("status") == "already_archived":
                group = pending_group_for_work(w)
                if group is not None and group.id not in executable_group_ids:
                    skipped_items.append({"kind": "clean_redundant_source", "season_record_id": rec_id,
                        "title": f"{w.get('show_name')} S{int(w.get('season_number') or 1):02d}",
                        "reason": "等待同作品目录归并完成后再核验清源条件", "reason_type": "dependency",
                        "next_action": "请先点击「批量处理多目录问题」完成目录归并" if mode == "redundant_clean" else "先解决目录组阻塞",
                        "group_id": group.id})
                    continue
                redundant_source_items.append({
                    "season_record_id": rec_id,
                    "show_name": w.get("show_name") or "",
                    "season_number": int(w.get("season_number") or 1),
                    "season_path": w.get("season_path") or "",
                    "archive_target_path": w.get("archive_target_path") or "",
                    "predicted_next_label": "源端已清理，归档已保留",
                })
                continue

            if "clean_duplicates" in (w.get("review_actions") or []) or r_kind == "clean_duplicates":
                row = row_by_id.get(rec_id)
                reason = _duplicate_cleanup_block_reason(row) if row else "季记录已不存在"
                if reason:
                    skipped_items.append({"kind": "clean_duplicates", "season_record_id": rec_id,
                        "title": w.get("show_name"), "reason": reason, "reason_type": "fact_conflict",
                        "next_action": "核实具体冲突事实后自动重算"})
                else:
                    clean_candidates.append(w)

        deleted_history = await _verified_deleted_names(db, [w["id"] for w in clean_candidates])

        async def _plan_one_clean(w: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
            async with sem:
                try:
                    live_files = await asyncio.wait_for(
                        cd2.list_files(w.get("season_path") or "", force_refresh=True),
                        timeout=15.0,
                    )
                    c_plan = generate_review_clean_plan(
                        verified_deleted_video_names=deleted_history.get(w["id"], set()),
                        files=live_files,
                        season_number=int(w.get("season_number") or 1),
                        total_episodes=int(w.get("total_episodes") or len(live_files)),
                    )
                    return w, c_plan, None
                except asyncio.TimeoutError:
                    return w, None, "读取目录超时 (15s)"
                except Exception as cl_err:
                    return w, None, str(cl_err)

        clean_results = await asyncio.gather(*(_plan_one_clean(w) for w in clean_candidates))
        for w, c_plan, err_msg in clean_results:
            rec_id = w.get("id")
            if err_msg or c_plan is None:
                skipped_items.append({
                    "kind": "clean_duplicates",
                    "season_record_id": rec_id,
                    "title": f"{w.get('show_name')} S{int(w.get('season_number') or 1):02d}",
                    "reason": err_msg or "未知错误",
                })
                continue
            if c_plan.get("can_clean") or c_plan.get("all_distinct_retained") or (not c_plan.get("identity_unverified") and c_plan.get("status") == "clean_done" and not c_plan.get("unparsed_videos") and not c_plan.get("preserved_subdirs") and not c_plan.get("deferred_files")):
                to_del = c_plan.get("to_delete") or []
                to_keep = c_plan.get("to_keep") or []
                row_obj = row_by_id.get(rec_id)
                s_num = int(w.get("season_number") or 1)
                tot_ep = int(w.get("total_episodes") or (row_obj.total_episodes if row_obj else 0) or len(c_plan.get("file_fingerprints") or {}))
                was_airing_item = bool(w.get("airing_protected") or (row_obj and row_obj.status == "airing"))
                snap = build_confirmed_clean_snapshot(
                    c_plan,
                    task_id=body.task_id,
                    season_record_id=rec_id,
                    show_name=w.get("show_name") or "",
                    season_number=s_num,
                    show_path=(row_obj.show_path if row_obj else posixpath.dirname(w.get("season_path") or "")),
                    season_path=w.get("season_path") or "",
                    total_episodes=tot_ep,
                    total_episodes_basis="record" if (w.get("total_episodes") or (row_obj and row_obj.total_episodes)) else "file_count",
                    force_clean=False,
                    manual_keep_overrides={},
                    protection_state={
                        "was_airing": was_airing_item,
                        "work_category": str(w.get("main_category") or "review"),
                        "record_status": str(row_obj.status if row_obj else ""),
                        "deferred_count": len(c_plan.get("deferred_files") or []),
                    },
                    previewed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                clean_items.append({
                    **snap,
                    "airing_protected": was_airing_item,
                    "plan_id": c_plan.get("plan_id") or "",
                    "can_clean": bool(c_plan.get("can_clean")),
                    "all_distinct_retained": bool(c_plan.get("all_distinct_retained")),
                    "distinct_retention_note": str(c_plan.get("distinct_retention_note") or ""),
                    "version_note": str(c_plan.get("version_note") or ""),
                    "delete_count": len(to_del),
                    "keep_count": len(to_keep),
                    "reclaimable_bytes": int(c_plan.get("reclaimable_bytes") or 0),
                    "predicted_next_category": w.get("predicted_next_category") or "",
                    "predicted_next_label": w.get("predicted_next_category_label") or "",
                })
            else:
                skipped_items.append({
                    "kind": "clean_duplicates",
                    "season_record_id": rec_id,
                    "title": f"{w.get('show_name')} S{int(w.get('season_number') or 1):02d}",
                    "reason": c_plan.get("reason") or "尚无可安全执行的清理动作",
                    "reason_code": str(c_plan.get("reason_code") or ""),
                    "reason_type": (
                        "identity_unverified"
                        if c_plan.get("identity_unverified")
                        else ("deferred" if c_plan.get("deferred_files") else "inventory_blocked")
                    ),
                })

        # 2B. 扫描并清理任务内各活动剧集根与季目录下的历史遗留「合并保留」冗余刮削目录 (v2.5.85)
        if include_clean:
            redundant_season_paths = {normalize_dir_path(r["season_path"]) for r in redundant_source_items if r.get("season_path")}
            merge_covered_paths = {
                normalize_dir_path(p)
                for m in merge_items
                for p in [m.get("source_target_show_path"), *(m.get("merge_from_show_paths") or [])]
                if p
            }
            candidate_containers: dict[str, tuple[str, str]] = {}
            for r in rows:
                if body.season_record_ids and r.id not in set(body.season_record_ids):
                    continue
                sh_p = normalize_dir_path(r.show_path or "")
                sn_p = normalize_dir_path(r.season_path or "")
                sh_title = r.show_name or posixpath.basename(sh_p)
                if sh_p and sh_p not in merge_covered_paths:
                    candidate_containers.setdefault(sh_p, (sh_title, "剧集根目录"))
                if sn_p and sn_p != sh_p and sn_p not in redundant_season_paths and sh_p not in merge_covered_paths:
                    candidate_containers.setdefault(sn_p, (sh_title, f"S{int(r.season_number or 1):02d} 季目录"))

            async def _probe_legacy_hebing(container_path: str, show_title: str, scope_label: str):
                async with sem:
                    try:
                        entries_c = await asyncio.wait_for(cd2.list_files(container_path, force_refresh=False), timeout=10.0)
                    except Exception:
                        return None
                    if not isinstance(entries_c, list):
                        return None
                    hb_entry = next((e for e in entries_c if isinstance(e, dict) and e.get("isDirectory") and e.get("name") == "合并保留"), None)
                    if not hb_entry:
                        return None
                    hb_path = normalize_dir_path(hb_entry.get("path") or f"{container_path}/合并保留")
                    try:
                        inv = await asyncio.wait_for(read_auxiliary_tree(cd2, hb_path), timeout=15.0)
                        f_cnt = sum(1 for v in inv.values() if not v.get("isDirectory"))
                        return ("ok", {
                            "folder_path": hb_path,
                            "parent_path": container_path,
                            "show_name": show_title,
                            "scope_label": scope_label,
                            "file_count": f_cnt,
                            "inventory": inv,
                        })
                    except Exception as hb_err:
                        return ("skip", {
                            "kind": "clean_legacy_hebing",
                            "title": f"{show_title} ({scope_label})",
                            "paths": [hb_path],
                            "reason": f"遗留「合并保留」目录包含待人工核对文件：{hb_err}",
                            "reason_type": "file_conflict",
                            "next_action": "人工核查该目录内非刮削文件",
                        })

            if candidate_containers:
                hb_results = await asyncio.gather(*(
                    _probe_legacy_hebing(cp, info[0], info[1])
                    for cp, info in candidate_containers.items()
                ))
                for hb_res in hb_results:
                    if not hb_res:
                        continue
                    tag, payload = hb_res
                    if tag == "ok":
                        legacy_hebing_items.append(payload)
                    else:
                        skipped_items.append(payload)
    finally:
        await cd2.close()

    # 3. 并发盘点全部完成后再一次性写入 group.evidence_json 并立刻提交（持锁 <50ms）
    for grp, m_plan in plans_to_persist:
        try:
            grp_ev = json.loads(grp.evidence_json or "{}")
        except Exception:
            grp_ev = {}
        grp_ev["latest_merge_plan"] = m_plan
        grp.evidence_json = json.dumps(grp_ev, ensure_ascii=False)

    work_season_ids = {c["season_record_id"] for c in clean_items} | {r["season_record_id"] for r in redundant_source_items}
    total_files_affected = (
        sum(m["file_count"] + m["dedup_count"] + m.get("asset_count", 0) for m in merge_items)
        + sum(c["delete_count"] for c in clean_items)
        + sum(h["file_count"] for h in legacy_hebing_items)
    )
    total_reclaimable_bytes = sum(c["reclaimable_bytes"] for c in clean_items)

    empty_shell_count = sum(1 for m in merge_items if m.get("is_empty_shell_cleanup"))

    # 按模式精确计算本批次范围记录，防止多目录模式与冗余清理模式结果互相串扰
    if mode == "merge_directory":
        merge_group_paths: set[str] = set()
        for grp in target_groups:
            for e in json.loads(grp.paths_json or "[]"):
                if e.get("norm_path"):
                    merge_group_paths.add(normalize_dir_path(e["norm_path"]))
        scoped_works = [
            w for w in work_records
            if normalize_dir_path(w.get("show_path") or "") in merge_group_paths
            or any(
                normalize_dir_path(getattr(row_by_id.get(pid), "show_path", "") or "") in merge_group_paths
                for pid in (w.get("participating_record_ids") or [])
            )
        ]
        scope_record_ids = sorted({
            rid
            for w in scoped_works
            for rid in [w["id"], *(w.get("participating_record_ids") or [])]
        })
        before_categories = {w["id"]: w.get("main_category") for w in scoped_works}
    elif mode == "redundant_clean":
        clean_scoped_ids = (
            {c["season_record_id"] for c in clean_items}
            | {r["season_record_id"] for r in redundant_source_items}
            | {s["season_record_id"] for s in skipped_items if s.get("season_record_id")}
        )
        scoped_works = [
            w for w in review_works
            if w.get("id") in clean_scoped_ids
            or bool(set(w.get("participating_record_ids") or []) & clean_scoped_ids)
        ]
        scope_record_ids = sorted(
            clean_scoped_ids
            | {rid for w in scoped_works for rid in [w["id"], *(w.get("participating_record_ids") or [])]}
        )
        before_categories = {w["id"]: w.get("main_category") for w in scoped_works}
    else:
        scope_record_ids = sorted({rid for w in review_works for rid in [w["id"], *(w.get("participating_record_ids") or [])]})
        before_categories = {w["id"]: w.get("main_category") for w in review_works}

    plan_id = f"plan_rec_{uuid4().hex[:12]}"
    plan_payload = {
        "ok": True,
        "plan_id": plan_id,
        "mode": mode,
        "rules_version": REVIEW_RULES_VERSION,
        "plan_schema_version": CLEAN_PLAN_SCHEMA_VERSION,
        "task_id": body.task_id,
        "created_at": datetime.now().isoformat(),
        "counts": {
            "work_season_count": len(work_season_ids),
            "dir_group_count": len(merge_items),
            "empty_shell_count": empty_shell_count,
            "file_count": total_files_affected,
            "reclaimable_bytes": total_reclaimable_bytes,
            "reclaimable_display": _fmt_bytes(total_reclaimable_bytes),
            "merge_count": len(merge_items),
            "clean_count": len(clean_items),
            "redundant_source_count": len(redundant_source_items),
            "legacy_hebing_count": len(legacy_hebing_items),
        },
        "merge_items": merge_items,
        "clean_items": clean_items,
        "redundant_source_items": redundant_source_items,
        "legacy_hebing_items": legacy_hebing_items,
        "skipped_items": skipped_items,
        "step_receipts": {},
        "scope_record_ids": scope_record_ids,
        "before_categories": before_categories,
    }
    _RECOMMENDED_BATCH_PLANS[plan_id] = plan_payload
    batch_journal.save(plan_id, plan_payload)
    await db.commit()

    # 返回精简摘要给前端弹窗渲染，避免超大文件指纹载荷导致浏览器解析/渲染卡顿
    return {
        "ok": True,
        "plan_id": plan_id,
        "mode": mode,
        "rules_version": REVIEW_RULES_VERSION,
        "plan_schema_version": CLEAN_PLAN_SCHEMA_VERSION,
        "task_id": body.task_id,
        "created_at": plan_payload["created_at"],
        "counts": plan_payload["counts"],
        "merge_items": [
            {
                "group_id": m["group_id"],
                "title": m["title"],
                "canonical_dir_name": m["canonical_dir_name"],
                "affected_seasons": m.get("affected_seasons") or [],
                "file_count": m["file_count"],
                "dedup_count": m["dedup_count"],
                "asset_count": m.get("asset_count", 0),
                "empty_dir_count": m.get("empty_dir_count", 0),
                "junk_file_count": m.get("junk_file_count", 0),
                "is_empty_shell_cleanup": bool(m.get("is_empty_shell_cleanup")),
                "align_only": m.get("align_only", False),
            }
            for m in merge_items
        ],
        "clean_items": [
            {
                "season_record_id": c["season_record_id"],
                "show_name": c["show_name"],
                "season_number": c["season_number"],
                "delete_count": c["delete_count"],
                "keep_count": c["keep_count"],
                "reclaimable_bytes": c["reclaimable_bytes"],
                "predicted_next_label": c["predicted_next_label"],
            }
            for c in clean_items
        ],
        "redundant_source_items": [
            {
                "season_record_id": r["season_record_id"],
                "show_name": r["show_name"],
                "season_number": r["season_number"],
                "predicted_next_label": r["predicted_next_label"],
            }
            for r in redundant_source_items
        ],
        "legacy_hebing_items": [
            {
                "folder_path": h["folder_path"],
                "show_name": h["show_name"],
                "scope_label": h["scope_label"],
                "file_count": h["file_count"],
            }
            for h in legacy_hebing_items
        ],
        "skipped_items": skipped_items,
    }


_RECOMMENDED_EXECUTE_JOBS: dict[str, dict[str, Any]] = {}


def _build_recommended_job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": job.get("status") != "failed",
        "job_id": job["job_id"],
        "plan_id": job["plan_id"],
        "task_id": job["task_id"],
        "status": job["status"],
        "phase": job.get("phase", ""),
        "message": job.get("message", ""),
        "done_steps": int(job.get("done_steps") or 0),
        "total_steps": int(job.get("total_steps") or 0),
        "current_item": job.get("current_item", ""),
        "result": job.get("result"),
        "error": job.get("error"),
    }


_RECOMMENDED_TASK_LOCKS: dict[str, asyncio.Lock] = {}


async def _run_recommended_batch_plan(body, db, *, progress_cb=None):
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(body.task_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="该任务已有推荐处理正在执行")
    async with lock:
        return await _run_recommended_batch_plan_locked(body, db, progress_cb=progress_cb)


async def _run_recommended_batch_plan_locked(
    body: RecommendedExecuteRequest,
    db: AsyncSession,
    *,
    progress_cb: Any | None = None,
) -> dict[str, Any]:
    """执行已确认预览的「执行推荐处理」批次计划，支持并发指纹复核 (G24)、合并与清理联动、幂等恢复 (G23) 与四类去向汇总 (G28)。"""
    from app.core.directory_merge import execute_directory_merge
    from app.core.season_classifier import TERMINAL_STATUSES, consolidate_seasons_to_work_records
    from app.models.directory_group import DirectoryGroup

    def _emit(phase: str, message: str, done_steps: int, total_steps: int, current_item: str = "") -> None:
        if progress_cb is not None:
            try:
                progress_cb({
                    "phase": phase,
                    "message": message,
                    "done_steps": done_steps,
                    "total_steps": total_steps,
                    "current_item": current_item,
                })
            except Exception:
                pass

    loaded_from_journal = body.plan_id not in _RECOMMENDED_BATCH_PLANS
    plan = _RECOMMENDED_BATCH_PLANS.get(body.plan_id) or batch_journal.load(body.plan_id)
    if not plan or plan.get("task_id") != body.task_id:
        raise HTTPException(status_code=404, detail="未找到匹配且有效的批量推荐处理计划，请重新生成预览")

    has_legacy_clean_items = any(
        (c.get("file_fingerprints") or c.get("to_delete") or c.get("to_keep") or c.get("plan_id"))
        and not _is_confirmed_clean_plan_valid(c)
        for c in (plan.get("clean_items") or [])
    )
    if (
        (plan.get("rules_version") and plan["rules_version"] != REVIEW_RULES_VERSION)
        or (plan.get("plan_schema_version") is not None and plan.get("plan_schema_version") != CLEAN_PLAN_SCHEMA_VERSION)
        or (loaded_from_journal and not plan.get("inflight_step") and (plan.get("rules_version") != REVIEW_RULES_VERSION or plan.get("plan_schema_version") != CLEAN_PLAN_SCHEMA_VERSION))
        or has_legacy_clean_items
    ):
        return {
            "ok": False,
            "needs_repreview": True,
            "reason_code": "plan_expired",
            "message": "处理规则或计划结构已更新，请重新生成本批次预览；旧版计划不会继续执行",
        }
    _RECOMMENDED_BATCH_PLANS[body.plan_id] = plan
    if plan.get("inflight_step") or plan.get("requires_repreview"):
        return {"ok": False, "needs_repreview": True, "message": "上次执行在文件操作中中断，请更新剩余项预览，先对账再继续"}
    plan["stop_requested"] = False
    step_receipts: dict[str, dict[str, Any]] = plan.setdefault("step_receipts", {})
    merge_items = plan.get("merge_items") or []
    clean_items = plan.get("clean_items") or []
    redundant_items = plan.get("redundant_source_items") or []
    legacy_hebing_items = plan.get("legacy_hebing_items") or []
    total_steps = len(merge_items) + len(clean_items) + len(redundant_items) + len(legacy_hebing_items)

    # G24: 并发对所有待删清理项执行与单季完全一致的只读对象对齐与差异诊断（Semaphore=10）
    pending_clean_checks = [
        c_item for c_item in clean_items
        if step_receipts.get(f"clean:{c_item['season_record_id']}", {}).get("status") != "completed"
        and (c_item.get("confirmed_objects") is not None or (c_item.get("file_fingerprints") or {}))
    ]
    _emit("fingerprint_check", f"正在并发校验 {len(pending_clean_checks)} 个待清理目录对象一致性...", 0, total_steps)

    cd2_check = CloudDrive2Client()
    changed_seasons: list[dict[str, Any]] = []
    sem = asyncio.Semaphore(10)
    batch_deleted_history = await _verified_deleted_names(db, [c["season_record_id"] for c in pending_clean_checks])
    binding_enabled = bool(getattr(get_settings(), "clean_object_binding_enabled", True))

    async def _check_one_fp(c_item: dict[str, Any]) -> dict[str, Any] | None:
        async with sem:
            try:
                curr_files = await asyncio.wait_for(
                    cd2_check.list_files(c_item["season_path"], force_refresh=True),
                    timeout=15.0,
                )
                if _is_confirmed_clean_plan_valid(c_item):
                    s_num = int(c_item.get("season_number") or 1)
                    tot_ep = int(c_item.get("total_episodes") or len(curr_files))
                    v_res = verify_confirmed_clean_plan(
                        c_item,
                        curr_files,
                        season_number=s_num,
                        total_episodes=tot_ep,
                        force_clean=bool(c_item.get("force_clean")),
                        verified_deleted_video_names=batch_deleted_history.get(c_item["season_record_id"], set()),
                        object_binding_enabled=binding_enabled,
                        protection_context={"show_name": c_item.get("show_name") or "", "season_path": c_item.get("season_path") or ""},
                    )
                    if not v_res["ok"] and v_res.get("retryable_metadata_gap"):
                        try:
                            curr_retry = await asyncio.wait_for(
                                cd2_check.list_files(c_item["season_path"], force_refresh=True),
                                timeout=15.0,
                            )
                            v_res = verify_confirmed_clean_plan(
                                c_item,
                                curr_retry,
                                season_number=s_num,
                                total_episodes=tot_ep,
                                force_clean=bool(c_item.get("force_clean")),
                                verified_deleted_video_names=batch_deleted_history.get(c_item["season_record_id"], set()),
                                object_binding_enabled=binding_enabled,
                                protection_context={"show_name": c_item.get("show_name") or "", "season_path": c_item.get("season_path") or ""},
                            )
                        except Exception:
                            pass
                    if not v_res["ok"]:
                        return {
                            "season_record_id": c_item["season_record_id"],
                            "show_name": c_item["show_name"],
                            "season_number": c_item["season_number"],
                            "reason_code": v_res["reason_code"],
                            "reason_codes": v_res["reason_codes"],
                            "message": v_res["message"],
                            "warnings": v_res["warnings"],
                            "changes": v_res["changes"],
                            "added_videos": [ch["current_name"] for ch in v_res["changes"] if "added" in (ch.get("changed_fields") or [])],
                            "modified_videos": [ch["current_name"] or ch["confirmed_name"] for ch in v_res["changes"] if ch.get("kind") == "video" and "added" not in (ch.get("changed_fields") or [])],
                        }
                else:
                    saved_fps = c_item.get("file_fingerprints") or {}
                    del_paths = {d.get("path", "") for d in (c_item.get("to_delete") or []) if d.get("path")}
                    diff = compare_plan_fingerprints(saved_fps, curr_files, del_paths)
                    if diff.get("needs_repreview"):
                        return {
                            "season_record_id": c_item["season_record_id"],
                            "show_name": c_item["show_name"],
                            "season_number": c_item["season_number"],
                            "reason_code": "object_changed",
                            "added_videos": diff["added_videos"],
                            "modified_videos": diff["modified_videos"],
                            "modified_details": diff.get("modified_details", {}),
                        }
            except Exception as exc:
                return {"season_record_id": c_item["season_record_id"], "show_name": c_item["show_name"], "season_number": c_item["season_number"], "reason_code": "protection_changed", "error": f"文件指纹读取失败: {type(exc).__name__}", "added_videos": [], "modified_videos": []}
        return None

    try:
        if pending_clean_checks:
            fp_results = await asyncio.gather(*(_check_one_fp(c) for c in pending_clean_checks))
            changed_seasons = [r for r in fp_results if r is not None]
    finally:
        await cd2_check.close()

    if changed_seasons:
        return {
            "ok": False,
            "needs_repreview": True,
            "changed_seasons": changed_seasons,
            "message": f"检测到 {len(changed_seasons)} 个季的文件信息与预览不一致或目录读取未完成，已暂停执行，请更新预览后再确认。",
        }

    executed_merges: list[dict[str, Any]] = []
    executed_cleans: list[dict[str, Any]] = []
    executed_redundant: list[dict[str, Any]] = []
    executed_hebing: list[dict[str, Any]] = []
    failed_steps: list[dict[str, Any]] = []
    touched_record_ids: set[str] = set()
    verified_merge_paths: set[str] = set()
    merged_show_paths_norm: set[str] = set()
    merged_target_by_from_norm: dict[str, str] = {}
    done_steps = 0

    cd2_exec = CloudDrive2Client()
    active_dl_paths = None
    activity_checked = False

    try:
        # 1. 执行同 ID 目录规范化归并（幂等跳过已完成步骤）
        for idx, m_item in enumerate(merge_items, start=1):
            label = m_item.get("canonical_dir_name") or m_item.get("title") or m_item["group_id"]
            _emit("merge", f"正在归并同作品目录 ({idx}/{len(merge_items)})：{label}", done_steps, total_steps, label)
            step_key = f"merge:{m_item['group_id']}"
            src_target_norm = normalize_dir_path(m_item.get("source_target_show_path") or "")
            from_norms = [normalize_dir_path(p) for p in (m_item.get("merge_from_show_paths") or []) if p]
            if step_receipts.get(step_key, {}).get("status") == "completed":
                executed_merges.append(step_receipts[step_key])
                if src_target_norm and m_item.get("changes_season_files", True):
                    merged_show_paths_norm.add(src_target_norm)
                for fn in from_norms:
                    if m_item.get("changes_season_files", True):
                        merged_show_paths_norm.add(fn)
                    if m_item.get("source_target_show_path"):
                        merged_target_by_from_norm[fn] = m_item["source_target_show_path"]
                done_steps += 1
                continue
            if plan.get("stop_requested"):
                break
            plan["inflight_step"] = step_key
            batch_journal.save(body.plan_id, plan)
            try:
                res = await execute_directory_merge(
                    db, body.task_id, m_item["group_id"], plan_id=m_item["plan_id"], cd2_client=cd2_exec, skip_summary_refresh=True
                )
                if res.get("ok") and not res.get("refresh_failed"):
                    verified_merge_paths.update(res.get("cleaned_dirs") or [])
                rec_obj = {"status": "completed", "group_id": m_item["group_id"], "title": m_item["title"], "result": res}
                step_receipts[step_key] = rec_obj
                executed_merges.append(rec_obj)
                if src_target_norm and m_item.get("changes_season_files", True):
                    merged_show_paths_norm.add(src_target_norm)
                for fn in from_norms:
                    if m_item.get("changes_season_files", True):
                        merged_show_paths_norm.add(fn)
                    if m_item.get("source_target_show_path"):
                        merged_target_by_from_norm[fn] = m_item["source_target_show_path"]
            except Exception as e:
                failed_steps.append({"step": step_key, "kind": "merge_directory", "title": label, "error": str(e)})
            plan.pop("inflight_step", None)
            batch_journal.save(body.plan_id, plan)
            done_steps += 1

        # 2. 执行同内容副本清理
        for idx, c_item in enumerate(clean_items, start=1):
            rec_id = c_item["season_record_id"]
            label = f"{c_item['show_name']} S{int(c_item.get('season_number') or 1):02d}"
            _emit("clean", f"正在清理重复版本 ({idx}/{len(clean_items)})：{label}", done_steps, total_steps, label)
            touched_record_ids.add(rec_id)
            step_key = f"clean:{rec_id}"
            if step_receipts.get(step_key, {}).get("status") == "completed":
                executed_cleans.append(step_receipts[step_key])
                done_steps += 1
                continue
            if plan.get("stop_requested"):
                break
            plan["inflight_step"] = step_key
            batch_journal.save(body.plan_id, plan)
            try:
                target_rec_id = rec_id
                exp_fps = c_item.get("file_fingerprints")
                rec_row = await db.get(SeasonRecord, rec_id)
                c_show_norm = normalize_dir_path(posixpath.dirname(c_item.get("season_path") or ""))
                c_rec_show_norm = normalize_dir_path(rec_row.show_path) if rec_row and rec_row.show_path else c_show_norm

                # 若前序目录归并已将本季并入主目录并退场，则转而核验归并后的主目录同季记录
                if rec_row is not None and rec_row.status in TERMINAL_STATUSES:
                    merged_dst_show = merged_target_by_from_norm.get(c_show_norm) or merged_target_by_from_norm.get(c_rec_show_norm)
                    if merged_dst_show:
                        dst_norm = normalize_dir_path(merged_dst_show)
                        cand_rows = list((await db.scalars(
                            select(SeasonRecord).where(
                                SeasonRecord.task_id == body.task_id,
                                SeasonRecord.season_number == int(c_item.get("season_number") or 1),
                                SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES)),
                            )
                        )).all())
                        surviving = next(
                            (r for r in cand_rows if normalize_dir_path(r.show_path) == dst_norm),
                            None,
                        )
                        if surviving is None:
                            rec_obj = {
                                "status": "completed",
                                "season_record_id": rec_id,
                                "show_name": c_item["show_name"],
                                "season_number": c_item["season_number"],
                                "message": "已随目录规范化归并完成",
                            }
                            step_receipts[step_key] = rec_obj
                            executed_cleans.append(rec_obj)
                            done_steps += 1
                            plan.pop("inflight_step", None)
                            batch_journal.save(body.plan_id, plan)
                            continue
                        target_rec_id = surviving.id
                        touched_record_ids.add(target_rec_id)
                        raise ValueError("目录归并已完成；归并后清理范围需更新预览，未执行额外删除")
                    else:
                        rec_obj = {
                            "status": "completed",
                            "season_record_id": rec_id,
                            "show_name": c_item["show_name"],
                            "season_number": c_item["season_number"],
                            "message": f"状态已更新为 {rec_row.status}",
                        }
                        step_receipts[step_key] = rec_obj
                        executed_cleans.append(rec_obj)
                        done_steps += 1
                        plan.pop("inflight_step", None)
                        batch_journal.save(body.plan_id, plan)
                        continue
                elif c_show_norm in merged_show_paths_norm or c_rec_show_norm in merged_show_paths_norm:
                    # 目录刚在步骤 1 接收合并文件，清空合并前旧指纹并按合并后实目录重算计划
                    raise ValueError("目录归并已完成；归并后清理范围需更新预览，未执行额外删除")

                if not activity_checked and c_item.get("airing_protected", True):
                    active_dl_paths = await _active_cleanup_paths()
                    activity_checked = True
                res = await _clean_duplicates_impl(
                    _ArchiveRequest(
                        season_record_ids=[target_rec_id],
                        plan_id=c_item.get("plan_id") if exp_fps else None,
                        expected_fingerprints=exp_fps,
                    ),
                    db,
                    cd2_client=cd2_exec,
                    active_dl_paths_override=active_dl_paths,
                    activity_checked=activity_checked,
                    confirmed=c_item,
                    skip_summary_refresh=True,
                )
                if res.ok:
                    rec_obj = {
                        "status": "completed",
                        "season_record_id": target_rec_id,
                        "show_name": c_item["show_name"],
                        "season_number": c_item["season_number"],
                        "message": res.message,
                    }
                    step_receipts[step_key] = rec_obj
                    executed_cleans.append(rec_obj)
                else:
                    failed_steps.append({"step": step_key, "kind": "clean_duplicates", "title": label, "error": res.message})
            except Exception as e:
                failed_steps.append({"step": step_key, "kind": "clean_duplicates", "title": label, "error": str(e)})
            plan.pop("inflight_step", None)
            batch_journal.save(body.plan_id, plan)
            done_steps += 1

        # 3. 执行归档已齐源端清理（延迟合并刷新公共父目录，防止高频刷新触发 115 限流）
        batch_deferred_verifications: list[dict[str, Any]] = []
        for idx, r_item in enumerate(redundant_items, start=1):
            rec_id = r_item["season_record_id"]
            label = f"{r_item['show_name']} S{int(r_item.get('season_number') or 1):02d}"
            _emit("redundant", f"正在清理已归档源端 ({idx}/{len(redundant_items)})：{label}", done_steps, total_steps, label)
            touched_record_ids.add(rec_id)
            step_key = f"redundant:{rec_id}"
            if step_receipts.get(step_key, {}).get("status") == "completed":
                executed_redundant.append(step_receipts[step_key])
                done_steps += 1
                continue
            if plan.get("stop_requested"):
                break
            plan["inflight_step"] = step_key
            batch_journal.save(body.plan_id, plan)
            try:
                res = await _clean_source_redundant_impl(
                    _ArchiveRequest(season_record_ids=[rec_id]),
                    db,
                    cd2_client=cd2_exec,
                    skip_summary_refresh=True,
                    defer_parent_refresh=True,
                    deferred_verifications_out=batch_deferred_verifications,
                )
                if res.ok:
                    rec_obj = {"status": "completed", "season_record_id": rec_id, "show_name": r_item["show_name"], "season_number": r_item["season_number"], "message": "源端已清理，归档已保留"}
                    step_receipts[step_key] = rec_obj
                    executed_redundant.append(rec_obj)
                else:
                    failed_steps.append({
                        "step": step_key,
                        "kind": "clean_redundant_source",
                        "title": label,
                        "error": _compact_single_clean_source_error(res.message, label),
                    })
            except Exception as e:
                failed_steps.append({"step": step_key, "kind": "clean_redundant_source", "title": label, "error": str(e)})
            plan.pop("inflight_step", None)
            batch_journal.save(body.plan_id, plan)
            done_steps += 1

        # 3B. 原地安全清理任务内遗留的纯刮削「合并保留」目录 (v2.5.85)
        hebing_parents_to_refresh: set[str] = set()
        for idx, h_item in enumerate(legacy_hebing_items, start=1):
            hb_path = h_item["folder_path"]
            label = f"{h_item['show_name']} ({h_item['scope_label']})"
            _emit("legacy_hebing", f"正在清理遗留合并保留目录 ({idx}/{len(legacy_hebing_items)})：{label}", done_steps, total_steps, label)
            step_key = f"hebing:{hb_path}"
            if step_receipts.get(step_key, {}).get("status") == "completed":
                executed_hebing.append(step_receipts[step_key])
                done_steps += 1
                continue
            if plan.get("stop_requested"):
                break
            plan["inflight_step"] = step_key
            batch_journal.save(body.plan_id, plan)
            try:
                hb_res = await clean_legacy_auxiliary_folder(cd2_exec, hb_path, h_item.get("inventory"))
                if h_item.get("parent_path"):
                    hebing_parents_to_refresh.add(str(h_item["parent_path"]))
                rec_obj = {
                    "status": "completed",
                    "folder_path": hb_path,
                    "show_name": h_item["show_name"],
                    "scope_label": h_item["scope_label"],
                    "deleted_files": hb_res.get("file_count", 0),
                }
                step_receipts[step_key] = rec_obj
                executed_hebing.append(rec_obj)
            except Exception as e:
                failed_steps.append({"step": step_key, "kind": "clean_legacy_hebing", "title": label, "error": str(e)})
            plan.pop("inflight_step", None)
            batch_journal.save(body.plan_id, plan)
            done_steps += 1

        # 3C. 整批统一强刷去重后的公共父目录并核验所有已删剧根确已消失
        verified_parents: set[str] = set()
        if batch_deferred_verifications:
            _emit("redundant", f"正在统一刷新网盘父目录并核验 {len(batch_deferred_verifications)} 个源目录清理结果...", done_steps, total_steps)
            verified_parents = {str(it.get("parent") or "") for it in batch_deferred_verifications if it.get("parent")}
            verify_failures = await _verify_deferred_deleted_dirs_batch(cd2_exec, db, batch_deferred_verifications)
            if verify_failures:
                failed_rec_ids = {vf["season_record_id"] for vf in verify_failures}
                executed_redundant = [er for er in executed_redundant if er.get("season_record_id") not in failed_rec_ids]
                for vf in verify_failures:
                    rid = vf["season_record_id"]
                    step_receipts.pop(f"redundant:{rid}", None)
                    failed_steps.append({
                        "step": f"redundant:{rid}",
                        "kind": "clean_redundant_source",
                        "title": f"{vf['show_name']} S{vf['season_number']:02d}",
                        "error": vf["error"],
                    })
                batch_journal.save(body.plan_id, plan)
                await db.commit()

        for hp in (hebing_parents_to_refresh - verified_parents):
            if hp:
                try:
                    await cd2_exec.list_files(hp, force_refresh=True)
                except Exception:
                    pass
    finally:
        await cd2_exec.close()

    # 4. 刷新任务汇总并按四类去向分类汇报 (G28)
    _emit("recalc", "正在全局重算任务汇总与五模块分类状态...", done_steps, total_steps)
    summary = await _refresh_task_summary(body.task_id, db)
    await db.commit()

    all_rows_after = list((await db.scalars(
        select(SeasonRecord).where(SeasonRecord.task_id == body.task_id)
    )).all())
    if verified_merge_paths:
        from app.services.open_issue_service import resolve_linked_external_issues
        await resolve_linked_external_issues(
            db, show_paths=verified_merge_paths, handled_problems={"empty_shell_directory", "multi_directory_conflict"},
            summary_note="已在内部工作台合并目录并清理已核实的旧目录",
        )
    if batch_deferred_verifications:
        verified_ids = {it["season_record_id"] for it in batch_deferred_verifications}
        verified_ids -= {it["season_record_id"] for it in verify_failures}
        verified_ids &= {it["season_record_id"] for it in executed_redundant}
        await _close_verified_source_issues(
            db, [r.season_path for r in all_rows_after if r.id in verified_ids],
            [it["deleted_path"] for it in batch_deferred_verifications if it["season_record_id"] in verified_ids],
        )
    pending_dg_after = {
        g.id for g in (await db.scalars(
            select(DirectoryGroup).where(DirectoryGroup.task_id == body.task_id, DirectoryGroup.status == "pending_confirm")
        )).all()
    }
    active_after = [r for r in all_rows_after if r.status not in TERMINAL_STATUSES]
    work_after, _ = consolidate_seasons_to_work_records(active_after, pending_dg_after)

    outcomes: dict[str, list[dict[str, Any]]] = {
        "to_download": [],
        "to_airing": [],
        "to_archive": [],
        "source_cleaned": [
            {"season_record_id": x["season_record_id"], "show_name": x["show_name"], "season_number": x["season_number"], "receipt": "源端已清理，归档已保留"}
            for x in executed_redundant
        ],
        "remaining_anomalies": [],
        "remaining_review": [],
        "skipped_items": list(plan.get("skipped_items") or []),
    }
    scope_ids = set(plan.get("scope_record_ids") or touched_record_ids)
    for w in work_after:
        wid = w.get("id")
        part_ids = set(w.get("participating_record_ids") or [])
        if wid not in scope_ids and not (part_ids & scope_ids):
            continue
        cat = w.get("main_category")
        brief = {
            "season_record_id": wid,
            "show_name": w.get("show_name") or "",
            "season_number": int(w.get("season_number") or 1),
            "status_detail": w.get("status_detail") or "",
            "anomaly_problem_label": w.get("anomaly_problem_label") or "",
        }
        brief["previous_category"] = (plan.get("before_categories") or {}).get(wid, "")
        if cat == "review":
            brief["reason"] = w.get("status_detail") or {"clean_duplicates": "仍有副本或关联附件待处理", "merge_directory": "目录归并尚未完成", "clean_redundant_source": "源端清理尚未完成"}.get(w.get("review_action_kind"), "仍有待处理项")
            outcomes["remaining_review"].append(brief)
        elif cat == "anomaly":
            outcomes["remaining_anomalies"].append(brief)
        elif cat == "held":
            outcomes["skipped_items"].append(brief)
        else:
            if cat == "download":
                outcomes["to_download"].append(brief)
            elif cat == "airing":
                outcomes["to_airing"].append(brief)
            elif cat == "archive":
                outcomes["to_archive"].append(brief)

    unresolved_count = len(outcomes["remaining_review"]) + len(outcomes["remaining_anomalies"]) + len(outcomes["skipped_items"])
    fully_resolved = not failed_steps and unresolved_count == 0 and not plan.get("stop_requested")
    progress_made = bool(executed_merges or executed_cleans or executed_redundant or executed_hebing)
    no_progress = not fully_resolved and not progress_made and not plan.get("stop_requested")
    if failed_steps:
        plan["requires_repreview"] = True
    batch_journal.save(body.plan_id, plan)
    plan_mode = str(plan.get("mode") or "all")
    hb_msg_part = f"、遗留合并保留清理 {len(executed_hebing)} 处" if executed_hebing else ""
    if plan_mode == "merge_directory":
        final_msg = (
            f"批量处理多目录完成：目录归并 {len(executed_merges)} 组"
            f"；待复核剩余 {len(outcomes['remaining_review'])} 季、待核实异常 {len(outcomes['remaining_anomalies'])} 季、失败 {len(failed_steps)} 项"
        )
    elif plan_mode == "redundant_clean":
        final_msg = (
            f"批量冗余清理完成：副本清理 {len(executed_cleans)} 季、源端清源 {len(executed_redundant)} 季{hb_msg_part}"
            f"；待复核剩余 {len(outcomes['remaining_review'])} 季、待核实异常 {len(outcomes['remaining_anomalies'])} 季、失败 {len(failed_steps)} 项"
        )
    else:
        final_msg = (
            f"本轮执行结束：目录归并 {len(executed_merges)} 组、副本清理 {len(executed_cleans)} 季、源端清源 {len(executed_redundant)} 季{hb_msg_part}"
            + f"；待复核清理剩余 {len(outcomes['remaining_review'])} 季、待核实异常 {len(outcomes['remaining_anomalies'])} 季、失败 {len(failed_steps)} 项"
        )
    return {
        "ok": len(failed_steps) == 0,
        "mode": plan_mode,
        "fully_resolved": fully_resolved,
        "no_progress": no_progress,
        "can_refresh_remaining": bool(not fully_resolved and (progress_made or plan.get("stop_requested"))),
        "stopped": bool(plan.get("stop_requested")),
        "unresolved_count": unresolved_count,
        "partial_success": bool(failed_steps and (executed_merges or executed_cleans or executed_redundant or executed_hebing)),
        "plan_id": body.plan_id,
        "executed_merges": executed_merges,
        "executed_cleans": executed_cleans,
        "executed_redundant": executed_redundant,
        "executed_hebing": executed_hebing,
        "failed_steps": failed_steps,
        "outcomes": outcomes,
        "summary": summary,
        "message": final_msg,
    }


@router.post("/recommended-execute")
async def execute_recommended_batch_plan(
    body: RecommendedExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """同步执行已确认预览的「执行推荐处理」批次计划。"""
    return await _run_recommended_batch_plan(body, db)


@router.post("/recommended-execute-start")
async def start_recommended_batch_plan_job(
    body: RecommendedExecuteRequest,
) -> dict[str, Any]:
    """异步启动「执行推荐处理」后台作业并立即返回 job_id，供前端轮询实时进度与防超时断连。"""
    from uuid import uuid4
    from app.database import async_session

    plan = _RECOMMENDED_BATCH_PLANS.get(body.plan_id) or batch_journal.load(body.plan_id)
    if not plan or plan.get("task_id") != body.task_id:
        raise HTTPException(status_code=404, detail="未找到匹配且有效的批量推荐处理计划，请重新生成预览")

    # 幂等防重：同 plan_id 若已有进行中作业直接复用
    for existing in _RECOMMENDED_EXECUTE_JOBS.values():
        if existing.get("task_id") == body.task_id and existing.get("status") == "running":
            if existing.get("plan_id") != body.plan_id:
                raise HTTPException(status_code=409, detail="该任务已有推荐处理正在执行")
            return _build_recommended_job_snapshot(existing)

    total_steps = (
        len(plan.get("merge_items") or [])
        + len(plan.get("clean_items") or [])
        + len(plan.get("redundant_source_items") or [])
    )
    job_id = f"job_rec_{uuid4().hex[:12]}"
    job: dict[str, Any] = {
        "job_id": job_id,
        "plan_id": body.plan_id,
        "task_id": body.task_id,
        "status": "running",
        "phase": "fingerprint_check",
        "message": "正在启动推荐处理后台执行...",
        "done_steps": 0,
        "total_steps": total_steps,
        "current_item": "",
        "result": None,
        "error": None,
    }
    _RECOMMENDED_EXECUTE_JOBS[job_id] = job
    batch_journal.save(job_id, job)

    def _on_progress(ev: dict[str, Any]) -> None:
        job.update({
            "phase": ev.get("phase", job["phase"]),
            "message": ev.get("message", job["message"]),
            "done_steps": ev.get("done_steps", job["done_steps"]),
            "total_steps": ev.get("total_steps", job["total_steps"]),
            "current_item": ev.get("current_item", ""),
        })
        batch_journal.save(job_id, job)

    async def _worker() -> None:
        try:
            async with async_session() as bg_db:
                res = await _run_recommended_batch_plan(body, bg_db, progress_cb=_on_progress)
            job["result"] = res
            if res.get("needs_repreview"):
                job["status"] = "needs_repreview"
                job["phase"] = "needs_repreview"
                job["message"] = res.get("message") or "检测到目录文件变化，需重新预览"
            else:
                job["status"] = "completed" if res.get("fully_resolved") else ("blocked" if res.get("no_progress") else "partial_success")
                job["phase"] = "done"
                if not res.get("stopped"):
                    job["done_steps"] = job["total_steps"]
                job["message"] = res.get("message") or "推荐处理执行完成"
        except Exception as exc:
            log.exception("后台执行推荐处理失败: %s", exc)
            job["status"] = "failed"
            job["phase"] = "failed"
            job["error"] = str(exc)
            job["message"] = f"执行失败: {exc}"
        finally:
            batch_journal.save(job_id, job)

    asyncio.create_task(_worker())
    return _build_recommended_job_snapshot(job)


@router.get("/recommended-execute-status/{job_id}")
async def get_recommended_batch_plan_status(job_id: str) -> dict[str, Any]:
    """查询「执行推荐处理」后台作业实时进度与结果。"""
    job = _RECOMMENDED_EXECUTE_JOBS.get(job_id)
    if not job:
        job = batch_journal.load(job_id)
        if job and job.get("status") == "running":
            job.update(status="needs_repreview", message="服务曾中断，请重新盘点剩余步骤", result={"needs_repreview": True})
    if not job:
        raise HTTPException(status_code=404, detail="未找到对应的推荐处理执行任务")
    return _build_recommended_job_snapshot(job)


@router.post("/recommended-execute-stop/{job_id}")
async def stop_recommended_batch_plan(job_id: str) -> dict[str, Any]:
    job = _RECOMMENDED_EXECUTE_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="未找到运行中的批次")
    plan = _RECOMMENDED_BATCH_PLANS.get(job["plan_id"])
    if plan and job.get("status") == "running":
        plan["stop_requested"] = True
        batch_journal.save(job["plan_id"], plan)
        job["message"] = "已请求停止；当前步骤核验结束后停止，已完成结果保留"
    return _build_recommended_job_snapshot(job)


class NormalizeSeasonExtrasRequest(BaseModel):
    season_record_id: str


@router.post("/normalize-season-extras")
async def normalize_season_emby_extras(
    body: NormalizeSeasonExtrasRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一键将源季内越界/无集号彩蛋花絮（如 S01E25 彩蛋）按 Emby 官方规范重命名并归入本季 extras 目录，随后局部刷新该季状态。"""
    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="未找到对应的剧季记录")

    locks = await _acquire_show_locks([rec.show_path])
    try:
        await db.refresh(rec)
        return await _normalize_locked_season_extras(rec, db)
    finally:
        _release_show_locks(locks)


async def _normalize_locked_season_extras(rec, db):
    from app.core.season_classifier import TERMINAL_STATUSES
    if rec.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="本季已结束处理，请刷新清单")
    context = await get_record_work_context(db, rec)
    if rec.status == "airing" or context.get("airing_protected"):
        raise HTTPException(status_code=409, detail="本季正在连载或待播，花絮与伴生文件均留在源目录")
    settings = get_settings()
    norm_source_root = posixpath.normpath(settings.source_root.rstrip("/")) if settings.source_root else ""
    norm_season = posixpath.normpath((rec.season_path or "").rstrip("/"))
    if not norm_source_root or not (norm_season.startswith(norm_source_root + "/") and norm_season != norm_source_root):
        raise HTTPException(status_code=400, detail="源季路径不在受控源库范围内，安全拦截")

    cd2 = CloudDrive2Client()
    try:
        try:
            contents = await cd2.list_files(norm_season, force_refresh=True)
        except Exception as read_err:
            raise HTTPException(status_code=503, detail=f"读取源季目录失败: {read_err}") from read_err

        spec_info = _identify_specials_in_season(contents, "", [])
        plan_info = _identify_emby_extras_in_season(
            spec_info["regular_contents"], rec.show_name, rec.season_number, rec.total_episodes
        )
        if not plan_info["extra_plans"]:
            return {
                "ok": True,
                "moved_count": 0,
                "moved_extras": [],
                "message": "当前季目录未检测到需要按 Emby 规范智能命名的越界/无集号彩蛋花絮",
            }

        try:
            mig_res = await _migrate_or_normalize_emby_extras(
                cd2=cd2,
                contents=spec_info["regular_contents"],
                source_season_path=norm_season,
                target_season_path=norm_season,
                show_name=rec.show_name,
                season_number=rec.season_number,
                total_episodes=rec.total_episodes,
            )
        except Exception as exc:
            message = f"花絮整理尚未通过核验，请核对本季和 extras 内的文件：{exc}"
            db.add(OperationLog(task_id=rec.task_id, season_record_id=rec.id,
                action="normalize_emby_extras", status="unverified",
                detail_json=json.dumps({"season_path": norm_season, "message": message,
                    "planned_files": [{"video": ep["old_name"], "target_name": ep["new_name"],
                        "companions": [x["old_name"] for x in ep["companions"]]} for ep in plan_info["extra_plans"]]},
                    ensure_ascii=False)))
            await db.commit()
            raise HTTPException(status_code=409, detail=message) from exc
        moved_list = mig_res.get("moved_extras") or []
        db.add(
            OperationLog(
                task_id=rec.task_id,
                season_record_id=rec.id,
                action="normalize_emby_extras",
                status="completed",
                detail_json=json.dumps(
                    {
                        "show": rec.show_name,
                        "season": rec.season_number,
                        "season_path": norm_season,
                        "moved_extras": moved_list,
                    },
                    ensure_ascii=False,
                ),
            )
        )

        # 原地重新核验本季状态
        from app.api.tasks import _apply_in_place_recalculate
        await _apply_in_place_recalculate(db, rec, fetch_remote=True)
        summary = await _refresh_task_summary(rec.task_id, db) if rec.task_id else {}
        await db.commit()
        from app.services.open_issue_service import resolve_linked_external_issues
        await resolve_linked_external_issues(
            db,
            season_paths=[norm_season], handled_problems={"unnormalized_extras"},
            summary_note=f"已按 Emby 规范智能命名并移入 extras 目录（共 {len(moved_list)} 部花絮/彩蛋）",
        )
        return {
            "ok": True,
            "moved_count": len(moved_list),
            "moved_extras": moved_list,
            "status": rec.status,
            "status_detail": rec.status_detail,
            "summary": summary,
            "message": f"已按 Emby 规范智能命名并移入 extras 目录（共 {len(moved_list)} 部花絮/彩蛋）",
        }
    finally:
        await cd2.close()


class ShowRootCleanupPreviewRequest(BaseModel):
    task_id: str | None = None
    show_paths: list[str] = []
    season_record_ids: list[str] = []


class ShowRootCleanupExecuteRequest(BaseModel):
    plan_id: str
    selected_show_paths: list[str] | None = None
    scope_root: str | None = ""


@router.post("/show-root-cleanup/preview")
async def preview_show_root_cleanup(
    body: ShowRootCleanupPreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """生成当前业务记录对应的剧集外层收尾实时预览计划（v2.6.40 仅接受当前业务记录范围）."""
    from app.core.directory_governance import resolve_effective_top_show_path
    from app.services.show_root_cleanup_service import build_show_root_cleanup_preview

    record_ids = [str(rid).strip() for rid in (body.season_record_ids or []) if str(rid).strip()]
    req_task_id = str(body.task_id or "").strip() or None
    req_paths = [str(p).strip() for p in (body.show_paths or []) if str(p).strip()]

    if not record_ids and not req_task_id:
        raise HTTPException(
            status_code=400,
            detail="外层收尾预览仅支持按当前业务剧季记录或任务范围发起，禁止提交任意脱离业务的目录路径",
        )

    settings = get_settings()
    norm_source_root = normalize_dir_path(settings.source_root) if settings.source_root else ""

    allowed_top_paths: set[str] = set()
    if record_ids:
        rows = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.id.in_(record_ids)))).all())
        if not rows:
            raise HTTPException(status_code=404, detail="未找到对应的剧季业务记录")
        if req_task_id and any(r.task_id != req_task_id for r in rows):
            raise HTTPException(status_code=400, detail="所选剧季记录不属于当前任务范围")
        for r in rows:
            top_sp = resolve_effective_top_show_path(r.show_path or "", norm_source_root) if norm_source_root else normalize_dir_path(r.show_path or "")
            if top_sp:
                allowed_top_paths.add(top_sp)
    elif req_task_id:
        task_row = await db.get(Task, req_task_id)
        if not task_row:
            raise HTTPException(status_code=404, detail="任务不存在")
        rows = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.task_id == req_task_id))).all())
        for r in rows:
            top_sp = resolve_effective_top_show_path(r.show_path or "", norm_source_root) if norm_source_root else normalize_dir_path(r.show_path or "")
            if top_sp:
                allowed_top_paths.add(top_sp)

    scoped_show_paths: list[str] = []
    if req_paths:
        for raw_sp in req_paths:
            top_sp = resolve_effective_top_show_path(raw_sp, norm_source_root) if norm_source_root else normalize_dir_path(raw_sp)
            if not top_sp or top_sp not in allowed_top_paths:
                raise HTTPException(
                    status_code=400,
                    detail="请求的外层目录超出当前业务记录范围，已拒绝生成预览",
                )
            if top_sp not in scoped_show_paths:
                scoped_show_paths.append(top_sp)

    return await build_show_root_cleanup_preview(
        db,
        task_id=req_task_id,
        show_paths=scoped_show_paths,
        season_record_ids=record_ids,
    )


@router.post("/show-root-cleanup/execute")
async def execute_show_root_cleanup(
    body: ShowRootCleanupExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """执行已确认预览的剧根收尾计划（支持由内到外逐层清理与父目录强刷核验）."""
    from app.services.show_root_cleanup_service import execute_show_root_cleanup_plan

    result = await execute_show_root_cleanup_plan(
        db,
        plan_id=body.plan_id,
        selected_show_paths=body.selected_show_paths,
        scope_root=body.scope_root or "",
    )
    verified = [
        r.get("source_show_path") for r in result.get("results", [])
        if r.get("cleaned") and r.get("root_state") == "root_cleaned"
    ]
    if verified:
        await _close_verified_source_issues(db, [], verified)
    return result


class OverflowSpecialPreviewRequest(BaseModel):
    season_record_id: str
    mode: Literal["move_tail_to_season0", "renumber_dvd_to_aired"] = "move_tail_to_season0"
    target_special_episode: int | None = None
    shift_from_position: int | None = None


class OverflowSpecialExecuteRequest(BaseModel):
    plan_id: str


@router.post("/overflow-special/preview")
async def preview_overflow_special(
    body: OverflowSpecialPreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """生成超范围尾集迁入 Season 0 或 DVD 偏移重编号的只读预览计划（v2.6.25，严格零覆盖）。"""
    from app.core.overflow_order import build_overflow_special_preview

    rec = await db.get(SeasonRecord, body.season_record_id)
    if not rec:
        raise HTTPException(status_code=404, detail="剧季记录不存在")
    cd2 = CloudDrive2Client()
    try:
        plan = await build_overflow_special_preview(
            cd2,
            rec,
            mode=body.mode,
            target_special_episode=body.target_special_episode,
            shift_from_position=body.shift_from_position,
        )
    finally:
        await cd2.close()
    if plan.get("ok") and plan.get("can_execute"):
        token = media_plans.new_plan_id()
        await media_plans.save_plans(db, "overflow_special_preview", [(token, rec.task_id, plan)])
        await db.commit()
        plan["plan_id"] = token
    return plan


@router.post("/overflow-special/execute")
async def execute_overflow_special(
    body: OverflowSpecialExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """执行已确认预览的 Season 0 迁入或 DVD 偏移重编号计划，完成后强读重算剧季状态。"""
    from app.core.overflow_order import OVERFLOW_SPECIAL_RULES_VERSION, execute_overflow_special_plan

    confirmed = await media_plans.load_plan(db, body.plan_id, "overflow_special_preview")
    if not confirmed or confirmed.get("rules_version") != OVERFLOW_SPECIAL_RULES_VERSION:
        return {"ok": False, "message": "处置计划已变化或过期，请重新预览"}
    rec = await db.get(SeasonRecord, confirmed.get("season_record_id"))
    if not rec:
        return {"ok": False, "message": "剧季记录已不存在"}
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(rec.task_id, asyncio.Lock())
    if lock.locked():
        return {"ok": False, "message": "该任务正在处理，请稍后重试"}
    async with lock:
        path_locks = await _acquire_show_locks([rec.show_path])
        cd2 = CloudDrive2Client()
        try:
            exec_res = await execute_overflow_special_plan(cd2, confirmed)
            if exec_res.get("ok"):
                # 立即强读目录并基于最新实物重算本季状态
                fresh_files = await cd2.list_files(rec.season_path, force_refresh=True)
                fresh_parsed = [
                    parse_episode(f["name"], f["path"], f.get("size", 0))
                    for f in fresh_files
                    if not f.get("isDirectory") and is_video_file(f.get("name", ""))
                ]
                regular_fresh = [ep for ep in fresh_parsed if _verified_video(ep, rec.season_number)]
                all_fresh_eps: list[int] = []
                for fv in regular_fresh:
                    all_fresh_eps.extend(fv.episode_numbers)
                from collections import Counter
                ep_cnt = Counter(all_fresh_eps)
                fresh_recognized = sorted(set(all_fresh_eps))
                fresh_duplicates = sorted(n for n, c in ep_cnt.items() if c > 1)
                fresh_missing = (
                    sorted(set(range(1, rec.total_episodes + 1)) - set(fresh_recognized))
                    if rec.total_episodes
                    else []
                )
                new_status, new_detail = diagnose_season(
                    recognized=fresh_recognized,
                    total_episodes=rec.total_episodes,
                    season_finished=rec.season_finished,
                    has_duplicates=bool(fresh_duplicates),
                    duplicate_episodes=fresh_duplicates,
                    allow_bonus_specials=False,
                )
                try:
                    ev_after = json.loads(rec.evidence_json or "{}") if rec.evidence_json else {}
                except Exception:
                    ev_after = {}
                if isinstance(ev_after, dict):
                    if not rec.total_episodes or not fresh_recognized or max(fresh_recognized) <= rec.total_episodes:
                        ev_after.pop("tmdb_order_evidence", None)
                    ev_after["overflow_special_handled"] = {
                        "mode": confirmed.get("mode"),
                        "moved": exec_res.get("moved") or [],
                        "renamed": exec_res.get("renamed") or [],
                        "dropped_placeholders": exec_res.get("dropped_placeholders") or [],
                        "handled_at": datetime.now().isoformat(),
                    }
                    rec.evidence_json = json.dumps(ev_after, ensure_ascii=False)
                rec.local_episode_count = len(regular_fresh)
                rec.recognized_episodes_json = json.dumps(fresh_recognized)
                rec.duplicate_episodes_json = json.dumps(fresh_duplicates)
                rec.missing_episodes_json = json.dumps(fresh_missing)
                rec.status = new_status
                rec.status_detail = new_detail
                db.add(OperationLog(
                    task_id=rec.task_id,
                    season_record_id=rec.id,
                    action="overflow_special_handle",
                    status="completed",
                    detail_json=json.dumps({
                        "mode": confirmed.get("mode"),
                        "moved": exec_res.get("moved") or [],
                        "renamed": exec_res.get("renamed") or [],
                        "dropped_placeholders": exec_res.get("dropped_placeholders") or [],
                        "next_status": new_status,
                    }, ensure_ascii=False),
                ))
                summary = await _refresh_task_summary(rec.task_id, db)
                await db.commit()
                from app.services.open_issue_service import resolve_linked_external_issues
                await resolve_linked_external_issues(
                    db,
                    season_paths=[rec.season_path], handled_problems={"tail_special_overflow", "unnormalized_extras"},
                    summary_note="已完成超范围尾集迁入 Season 0 或 DVD 重编号并通过实盘复核",
                )
                exec_res["status"] = new_status
                exec_res["status_detail"] = new_detail
                exec_res["summary"] = summary
            return exec_res
        finally:
            await cd2.close()
            _release_show_locks(path_locks)


# 用户主动放弃缺集季与归档已齐清源分离，旧接口门禁不放宽。
from app.api.source_discard import router as source_discard_router
router.include_router(source_discard_router)
