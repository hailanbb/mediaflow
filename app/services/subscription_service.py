"""订阅资源核查、状态管理与已确认源文件的可恢复清理。

严格遵循：
- 《MediaFlow剧集订阅智能清理需求与交互方案-v2.6.23.md》
- 《MediaFlow电影订阅智能清理需求与交互方案-v2.6.2.md》
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update

from app.clients.clouddrive2 import CloudDrive2Client, GrpcError
from app.clients.moviepilot import MoviePilotClient, parse_season_str, subscription_season, checked_transfer_queue
from app.config import get_settings
from app.core.directory_governance import (
    extract_dir_tmdb_id,
    find_blocking_group_for_record,
    normalize_dir_path,
    resolve_category_key,
)
from app.core.episode_parser import is_video_file, parse_episode
from app.core.identity_resolver import normalize_title_token
from app.core.subscription_cleaner import diagnose_subscription
from app.models.directory_group import DirectoryGroup
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from app.core.auxiliary_inventory import (
    KNOWN_PUBLIC_ASSET_EXTS,
    is_ignorable_junk_or_scrape_temp,
    is_scrape_artwork_subdir,
)
from app.core.source_cleanup_assets import checked_listing
from app.services.show_root_cleanup_service import is_active_download_temp_file
from app.services.source_presence import source_entry
from app.services.subscription_cd2_index import (
    _extract_dir_identity,
    _parse_season_dirname,
    _safe_list_files,
    load_cd2_snapshot,
    save_cd2_snapshot,
)

log = logging.getLogger("mediaflow.subscription_service")

_SAFE_SHOW_ROOT_COMPANION_EXTS = KNOWN_PUBLIC_ASSET_EXTS | {".txt"}
_FAST_DELETE_CONCURRENCY = 8
_single_op_progress: dict[str, dict[str, Any]] = {}


def update_single_operation_progress(operation_id: str, **kwargs: Any) -> dict[str, Any]:
    """更新单条订阅退订/删源操作的内存实时进度（毫秒级读取，零数据库锁开销）。"""
    if not operation_id:
        return {}
    entry = _single_op_progress.get(operation_id)
    if entry is None:
        if len(_single_op_progress) >= 120:
            oldest_key = next(iter(_single_op_progress))
            _single_op_progress.pop(oldest_key, None)
        entry = {
            "operation_id": operation_id,
            "status": "pending",
            "stage": "init",
            "progress_pct": 0,
            "deleted_files": 0,
            "total_files": 0,
            "message": "等待执行...",
        }
        _single_op_progress[operation_id] = entry
    entry.update(kwargs)
    entry["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return dict(entry)


def get_single_operation_progress(operation_id: str) -> dict[str, Any] | None:
    """读取单条订阅退订/删源操作的实时进度快照。"""
    entry = _single_op_progress.get(operation_id)
    return dict(entry) if isinstance(entry, dict) else None


def _is_safe_show_root_companion(item: dict[str, Any]) -> bool:
    """判断剧集根目录下除待删季之外的残留项是否仅为纯刮削元数据/海报或系统临时垃圾（严禁含视频、字幕、STRM 或活跃下载临时文件）。"""
    if item.get("isDirectory"):
        return False
    name = str(item.get("name") or "").strip()
    if not name or is_video_file(name) or name.lower().endswith(".strm") or is_active_download_temp_file(name):
        return False
    if is_ignorable_junk_or_scrape_temp(name):
        return True
    ext = posixpath.splitext(name.lower())[1]
    return ext in _SAFE_SHOW_ROOT_COMPANION_EXTS


async def _evict_deleted_source_from_cd2_snapshot(
    db,
    tid: str,
    season: int | None,
    deleted_season_path: str,
    show_dir_deleted: bool = False,
    *,
    snap_override: dict[str, Any] | None = None,
    defer_save: bool = False,
) -> bool:
    """退订+删源成功后同步剔除本地 CD2 库存快照中的已删源路径，避免重查前残留旧源端集数。"""
    if not tid or not tid.isdigit() or season is None:
        return False
    try:
        snap = snap_override if isinstance(snap_override, dict) else await load_cd2_snapshot(db)
        if not isinstance(snap, dict):
            return False
        tv_by_key = snap.get("tv_by_key")
        if not isinstance(tv_by_key, dict):
            return False
        key = f"{tid}:{season}"
        entry = tv_by_key.get(key)
        if not isinstance(entry, dict):
            return False
        norm_del = posixpath.normpath(deleted_season_path)
        norm_show = posixpath.dirname(norm_del)
        old_paths = [str(p) for p in (entry.get("paths") or []) if p]
        new_paths = [
            p for p in old_paths
            if posixpath.normpath(p) != norm_del
            and not (show_dir_deleted and posixpath.normpath(p) == norm_show)
        ]
        arch_cnt = int(entry.get("archive_count") or 0)
        entry["paths"] = new_paths
        entry["source_count"] = 0
        if arch_cnt <= 0:
            entry["total_count"] = 0
            entry["merged_episodes"] = []
            entry["video_file_count"] = 0
        else:
            entry["total_count"] = arch_cnt
        if not defer_save:
            await save_cd2_snapshot(db, snap)
        return True
    except Exception as exc:
        log.debug("清理 CD2 快照源路径记录跳过: %s", exc)
        return False


def is_movie_sub(sub: dict[str, Any]) -> bool:
    """精准判断订阅是否为电影类型。"""
    raw_type = str(sub.get("type") or sub.get("mtype") or sub.get("media_type") or "").strip().lower()
    return (
        raw_type in ("movie", "电影")
        or "电影" in raw_type
        or "movie" in raw_type
        or (sub.get("season") is None and not sub.get("total_episode") and bool(sub.get("year")))
    )


def identity(sub: dict[str, Any]) -> tuple[str, int | None]:
    """提取作品 TMDB ID 与季号（电影季号为 None，剧集季号缺失时保留未知）。"""
    tid = str(sub.get("tmdbid") or sub.get("tmdb_id") or "")
    if is_movie_sub(sub):
        return tid, None
    return tid, subscription_season(sub.get("season"))


def stamp(sub: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id", "name", "tmdbid", "tmdb_id", "season", "state", "completed_episode", "lack_episode",
        "total_episode", "best_version", "best_version_full", "custom_words", "type", "mtype"
    )
    return {k: sub.get(k) for k in keys}


async def subscription(mp: MoviePilotClient, sub_id: int) -> dict[str, Any] | None:
    subs = await mp.list_subscriptions()
    return next((s for s in subs if int(s.get("id") or s.get("sub_id") or 0) == sub_id), None)


async def resource_check(mp: MoviePilotClient, sub: dict[str, Any]) -> dict[str, Any]:
    """对订阅开展多站点可用资源检索与缺口诊断（剧集/电影严格类型隔离）。"""
    tid, season = identity(sub)
    title = str(sub.get("name") or sub.get("title") or "")
    is_movie = is_movie_sub(sub)

    if not tid.isdigit():
        return {"status": "unknown", "message": "作品 ID 未确认，请先核对作品身份", "resources": []}

    try:
        if is_movie:
            # 🎬 电影模式：取消季号与集号要求，关键词不追加 S01，以电影 mtype 检索
            rows = await mp.search_resources(tmdb_id=int(tid), title=title, media_type="movie")
            if not rows and title:
                rows = await mp.search_resources(title=title, media_type="movie")

            resources = []
            for row in rows:
                media, meta, torrent = (row.get(k) or {} for k in ("media_info", "meta_info", "torrent_info"))
                row_tid = str(media.get("tmdb_id") or "")
                if row_tid and row_tid != tid:
                    continue
                resources.append({
                    "title": torrent.get("title"),
                    "seeders": torrent.get("seeders") or 0,
                    "size": torrent.get("size") or 0,
                    "site_name": torrent.get("site_name") or "",
                })
            return {
                "status": "found" if resources else "no_match",
                "message": f"找到 {len(resources)} 个电影候选资源" if resources else "本次全网搜索未命中可用电影资源",
                "resources": resources,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "site_coverage": "checked",
                "media_type": "movie",
            }
        else:
            # 📺 电视剧模式：严格指定季号，匹配同季与集数缺口
            season_num = season if season is not None else 1
            rows = await mp.search_resources(tmdb_id=int(tid), season=season_num, title=title, media_type="tv")
            if not rows:
                rows = await mp.search_resources(title=title, season=season_num, media_type="tv")
            resources = []
            for row in rows:
                media, meta, torrent = (row.get(k) or {} for k in ("media_info", "meta_info", "torrent_info"))
                if str(media.get("tmdb_id") or "") != tid:
                    continue
                seasons = meta.get("season_list") or [meta.get("begin_season")]
                if season_num not in seasons:
                    continue
                resources.append({
                    "title": torrent.get("title"),
                    "seeders": torrent.get("seeders") or 0,
                    "episodes": meta.get("episode_list") or [],
                    "total": meta.get("total_episode"),
                    "site_name": torrent.get("site_name") or "",
                })
            return {
                "status": "found" if resources else "no_match",
                "message": f"找到 {len(resources)} 个同季资源，需核对是否覆盖缺集" if resources else "本次搜索未命中；站点完整性未知",
                "resources": resources,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "site_coverage": "checked",
                "media_type": "tv",
            }
    except Exception as exc:
        return {"status": "unknown", "message": "资源查询未完成：" + type(exc).__name__, "resources": []}


async def check_queues(
    mp: MoviePilotClient,
    sub: dict[str, Any],
    *,
    prefetched_queues: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> None:
    """检查活动下载与整理队列，严格按作品 ID、媒体类型与季度隔离任务阻塞（正常做种不阻塞退订）。"""
    tid, season = identity(sub)
    is_movie = is_movie_sub(sub)
    sub_name = str(sub.get("name") or sub.get("title") or "").strip()

    if prefetched_queues is not None:
        active_downloads, transfer_queue = prefetched_queues
    else:
        active_downloads, transfer_queue = await asyncio.gather(mp.get_active_downloads(), mp.get_transfer_queue())

    try:
        transfer_queue = checked_transfer_queue(transfer_queue)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    for queue, q_name in ((active_downloads, "下载"), (transfer_queue, "整理")):
        if not isinstance(queue, list):
            raise HTTPException(409, f"{q_name}队列状态未知，请稍后重试")

        for item in queue:
            # 状态检查：正常做种任务 (seeding / finished / upload) 不持续阻挡完成退订 (F10, T09)
            item_state = str(item.get("state") or item.get("status") or "").lower()
            if item_state in ("seeding", "uploading", "completed", "finished", "done", "paused"):
                continue

            name = str(item.get("title") or item.get("name") or "")
            item_id = str(
                item.get("tmdbid")
                or item.get("tmdb_id")
                or (item.get("media_info") or {}).get("tmdb_id")
                or ""
            )

            # 如果任务没有 ID 且标题完全不含当前作品名，说明属于无关作品，不阻断当前订阅
            if not item_id and sub_name and sub_name not in name:
                continue

            # 身份匹配核验
            matched_id = bool(tid and item_id and item_id == tid)
            matched_name = bool(sub_name and sub_name in name)

            if matched_id or matched_name:
                if is_movie:
                    # 电影若仍在活跃下载或整理中，阻塞退订
                    raise HTTPException(409, f"本片尚在{q_name}队列中处理，请先等待入库或在下载器中处理")
                else:
                    # 电视剧：核对季号，不同季的下载不误阻塞当前季
                    if season is not None:
                        item_seasons = parse_season_str(
                            item.get("seasons") or (
                                item["season"] if item.get("season") is not None
                                else (item.get("meta_info") or {}).get("season")
                            )
                        )
                        if item_seasons and season not in item_seasons:
                            # 属于同部剧的其他季度，不阻塞本季
                            continue
                    raise HTTPException(409, f"本剧该季尚在{q_name}队列中处理，请先处理队列")


def fingerprint(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in ("name", "path", "size", "modified", "id", "isDirectory")}


def source_path(path: str) -> str:
    settings = get_settings()
    normalized = posixpath.normpath(path)
    root = posixpath.normpath(settings.source_root) if settings.source_root else ""
    protected = [posixpath.normpath(p) for p in (settings.archive_root, settings.library_root) if p]
    if not root or not normalized.startswith(root.rstrip("/") + "/") or normalized != path:
        raise HTTPException(409, "源季路径不属于受控源根的严格子目录")
    if any(normalized == p or normalized.startswith(p + "/") or p.startswith(normalized + "/") for p in protected):
        raise HTTPException(409, "源季路径与归档或媒体库重叠")
    return normalized


async def pause_subscription(mp: MoviePilotClient, sub_id: int) -> dict[str, Any]:
    """将订阅置为暂停观察状态 (S) 并返回更新结果。"""
    res = await mp.update_subscription_status(sub_id, "S")
    return {"ok": True, "sub_id": sub_id, "state": "S", "message": "已将订阅置为暂停观察状态 (S)", "raw": res}


async def resume_subscription(mp: MoviePilotClient, sub_id: int) -> dict[str, Any]:
    """将订阅恢复为活跃追更状态 (R) 并返回更新结果。"""
    res = await mp.update_subscription_status(sub_id, "R")
    return {"ok": True, "sub_id": sub_id, "state": "R", "message": "已将订阅恢复为活跃追更状态 (R)", "raw": res}


async def discover_source_season_entries(
    db,
    disk: CloudDrive2Client | None,
    sub: dict[str, Any],
    *,
    allow_live_scan: bool = True,
    cd2_snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """只读定位剧集订阅对应的受控源季目录（优先 SeasonRecord；无初检记录时回退 CD2 快照与源根目录实盘扫描）。

    安全边界：
    - 电影订阅直接返回空列表；
    - 仅接受严格位于 source_root 下且基名明确为目标季目录（_parse_season_dirname == season）的路径；
    - 绝不返回归档/媒体库目录或整剧根目录。
    """
    if is_movie_sub(sub):
        return []
    tid, season = identity(sub)
    if season is None:
        return []

    unique: dict[str, dict[str, Any]] = {}
    if tid.isdigit():
        rows = await db.scalars(select(SeasonRecord).where(
            SeasonRecord.tmdb_id == tid,
            SeasonRecord.season_number == season,
            SeasonRecord.status != "manually_handled",
        ))
        for row in rows:
            if row.season_path:
                unique[row.season_path] = {
                    "id": row.id,
                    "path": row.season_path,
                    "origin": "season_record",
                }
    if unique:
        return list(unique.values())

    settings = get_settings()
    src_root = posixpath.normpath(settings.source_root) if settings.source_root else ""
    if not src_root:
        return []

    title = str(sub.get("name") or sub.get("title") or "").strip()
    norm_title = normalize_title_token(title)

    def _accept_cd2_season_path(raw_path: str) -> str | None:
        if not raw_path:
            return None
        norm_p = posixpath.normpath(str(raw_path))
        if _parse_season_dirname(posixpath.basename(norm_p)) != season:
            return None
        try:
            return source_path(norm_p)
        except HTTPException:
            return None

    # 1. 优先尝试已落盘的 CD2 订阅实盘快照（零额外远端扫描耗时）
    snap = cd2_snapshot if isinstance(cd2_snapshot, dict) else await load_cd2_snapshot(db)
    if isinstance(snap, dict):
        tv_by_key = snap.get("tv_by_key") or {}
        tv_by_title = snap.get("tv_by_title") or {}
        hit = tv_by_key.get(f"{tid}:{season}") if tid.isdigit() else None
        if hit is None and norm_title:
            hit = tv_by_title.get(f"{norm_title}:{season}")
        if isinstance(hit, dict):
            for p in hit.get("paths") or []:
                accepted = _accept_cd2_season_path(p)
                if accepted:
                    unique[accepted] = {"id": f"cd2:{accepted}", "path": accepted, "origin": "cd2"}
        if unique:
            return list(unique.values())

    # 2. 快照未命中或尚未同步时，按 source_root/{电视剧,动漫}/* 实时只读扫描源季目录
    # 批量清理场景在已有完整 CD2 快照 (tv_scanned_ok=True) 且明确未命中时，直接跳过全盘重扫避免重复耗时
    if disk is None or (not allow_live_scan and isinstance(snap, dict) and snap.get("tv_scanned_ok")):
        return []

    sem = asyncio.Semaphore(4)
    cat_dirs: list[str] = []
    for top in ("电视剧", "动漫"):
        entries, _ = await _safe_list_files(disk, f"{src_root.rstrip('/')}/{top}", timeout=25.0)
        for e in entries:
            if e.get("isDirectory") and e.get("path"):
                cat_dirs.append(str(e["path"]))

    matched_show_dirs: list[str] = []

    async def _scan_cat_dir(cpath: str) -> None:
        async with sem:
            items, _ = await _safe_list_files(disk, cpath, timeout=35.0)
        for it in items:
            if not it.get("isDirectory") or not it.get("path"):
                continue
            e_tid, e_nt, _ = _extract_dir_identity(str(it.get("name") or ""))
            if tid.isdigit() and e_tid and e_tid == tid:
                matched_show_dirs.append(str(it["path"]))
            elif not e_tid and norm_title and e_nt == norm_title:
                matched_show_dirs.append(str(it["path"]))

    if cat_dirs:
        await asyncio.gather(*(_scan_cat_dir(cp) for cp in cat_dirs))

    for show_dir in dict.fromkeys(matched_show_dirs):
        async with sem:
            children, _ = await _safe_list_files(disk, show_dir, timeout=30.0)
        for child in children:
            if not child.get("isDirectory") or not child.get("path"):
                continue
            accepted = _accept_cd2_season_path(str(child["path"]))
            if accepted:
                unique[accepted] = {"id": f"cd2:{accepted}", "path": accepted, "origin": "cd2"}

    return list(unique.values())


async def _group_still_conflicts_on_cd2(
    disk: CloudDrive2Client | None,
    group: DirectoryGroup,
) -> bool:
    """向 CD2 实时核验未确认目录组在网盘侧是否仍真实存在 >=2 个冲突目录（若其余异名/重复目录已被合并删除、仅剩唯一目录，则自动解除阻塞）。"""
    if disk is None:
        return True
    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        return True
    if not isinstance(entries, list) or not entries:
        return True

    target_tid = str(group.tmdb_id or "").strip()
    recorded_paths: set[str] = set()
    parent_dirs: set[str] = set()
    for e in entries:
        if not isinstance(e, dict):
            continue
        np = normalize_dir_path(e.get("norm_path") or e.get("path") or "")
        if np:
            recorded_paths.add(np)
            pdir = posixpath.dirname(np)
            if pdir and pdir != "/":
                parent_dirs.add(pdir)

    if not parent_dirs:
        return True

    live_dirs: set[str] = set()
    for pdir in parent_dirs:
        try:
            listing = await disk.list_files(pdir, force_refresh=True)
        except FileNotFoundError:
            continue
        except GrpcError as ge:
            if ge.status == 5:
                continue
            return True
        except Exception as err:
            if "not found" in str(err).lower() or "不存在" in str(err):
                continue
            return True

        if not isinstance(listing, list):
            return True
        for it in listing:
            if not isinstance(it, dict) or not it.get("isDirectory"):
                continue
            it_name = str(it.get("name") or "")
            it_path = normalize_dir_path(it.get("path") or f"{pdir}/{it_name}")
            if (target_tid and extract_dir_tmdb_id(it_name) == target_tid) or (it_path in recorded_paths):
                live_dirs.add(it_path)

    return len(live_dirs) >= 2


async def _find_live_blocking_group_for_cleanup(
    db,
    disk: CloudDrive2Client | None,
    *,
    tid: str,
    show_path: str,
    settings,
    check_recs: list[SeasonRecord] | None = None,
) -> DirectoryGroup | None:
    """检查订阅退订删源是否受到【当前存活任务】且【CD2 实盘仍存在 >=2 个同作品目录冲突】的多目录组阻塞。"""
    if not getattr(settings, "enable_multi_dir_governance", False):
        return None

    recs = check_recs or []
    for cr in recs:
        if cr.task_id and (await db.get(Task, cr.task_id)) is None:
            continue
        blocked_group = await find_blocking_group_for_record(
            db, cr, cd2_client=disk, operation="subscription_cleanup"
        )
        if blocked_group is not None and await _group_still_conflicts_on_cd2(disk, blocked_group):
            return blocked_group

    if not recs and tid and tid.isdigit():
        norm_show = normalize_dir_path(show_path)
        cat_key = resolve_category_key(norm_show, settings.source_root, settings.archive_root)
        active_groups = list(
            await db.scalars(
                select(DirectoryGroup).where(
                    DirectoryGroup.tmdb_id == tid,
                    DirectoryGroup.status == "pending_confirm",
                    DirectoryGroup.task_id.in_(select(Task.id)),
                )
            )
        )
        for g in active_groups:
            try:
                g_entries = json.loads(g.paths_json or "[]")
            except Exception:
                g_entries = []
            paths_in_group = {
                normalize_dir_path(e.get("norm_path") or "")
                for e in g_entries
                if isinstance(e, dict)
            }
            if norm_show in paths_in_group or (cat_key and g.category_key == cat_key):
                if await _group_still_conflicts_on_cd2(disk, g):
                    return g
    return None


async def _resolve_preview_evidence(
    db,
    mp: MoviePilotClient,
    sub: dict[str, Any],
    *,
    skip_live_resource_check: bool = False,
) -> dict[str, Any]:
    """退订预览证据获取：默认保持完整接口兼容；UI 快速退订模式直接读取本地站点核验缓存，免除 15~60 秒全网搜种阻塞。"""
    if not skip_live_resource_check:
        return await resource_check(mp, sub)

    is_movie = is_movie_sub(sub)
    tid, season = identity(sub)
    sub_id = int(sub.get("id") or sub.get("sub_id") or 0)
    try:
        from app.services.subscription_governance_service import (
            _lookup_item_in_resource_cache,
            load_resource_audit_cache,
        )

        res_cache = await load_resource_audit_cache(db)
        hit = _lookup_item_in_resource_cache(
            res_cache,
            sub_id=sub_id,
            media_type="movie" if is_movie else "tv",
            tmdb_id=tid,
            season=season,
        )
        if isinstance(hit, dict):
            a_status = str(hit.get("audit_status") or "").strip()
            msg = str(hit.get("reason") or hit.get("plan_summary") or "").strip()
            if a_status == "downloadable":
                return {
                    "status": "found",
                    "message": f"本地站点核验缓存：已筛出可补缺资源（{msg or '可补缺'}）",
                    "resources": list(hit.get("selected_torrents") or []),
                    "checked_at": hit.get("checked_at"),
                    "site_coverage": "cached",
                    "media_type": "movie" if is_movie else "tv",
                }
            if a_status == "no_resource":
                return {
                    "status": "no_match",
                    "message": f"本地站点核验缓存：{msg or '所选站点暂无合格资源'}",
                    "resources": [],
                    "checked_at": hit.get("checked_at"),
                    "site_coverage": "cached",
                    "media_type": "movie" if is_movie else "tv",
                }
            if msg:
                return {
                    "status": a_status or "cached",
                    "message": f"本地核验记录：{msg}",
                    "resources": list(hit.get("selected_torrents") or []),
                    "checked_at": hit.get("checked_at"),
                    "site_coverage": "cached",
                    "media_type": "movie" if is_movie else "tv",
                }
    except Exception as cache_err:
        log.debug("读取本地站点核验缓存跳过: %s", cache_err)

    return {
        "status": "skipped_live",
        "message": "已跳过退订前全网站点重搜，直接校验活动队列与受控源目录",
        "resources": [],
        "site_coverage": "skipped",
        "media_type": "movie" if is_movie else "tv",
    }


async def preview(
    db,
    mp,
    disk,
    sub_id,
    cleanup,
    record_id=None,
    *,
    skip_live_resource_check: bool = False,
    auto_degrade_no_source: bool = False,
):
    sub = await subscription(mp, sub_id)
    if not sub:
        raise HTTPException(404, "订阅不存在")

    is_movie = is_movie_sub(sub)
    if is_movie and cleanup:
        # 严格隔离规范（v2.5.40 第 7 节）：电影自动操作严禁联动删除源视频！
        raise HTTPException(400, "电影暂不支持联动删除源视频文件，仅支持取消订阅！电影操作与剧季源目录严格隔离。")

    if diagnose_subscription(sub).is_protected:
        raise HTTPException(409, "订阅处于保护状态，请先核对保护设置")

    evidence, _ = await asyncio.gather(
        _resolve_preview_evidence(db, mp, sub, skip_live_resource_check=skip_live_resource_check),
        check_queues(mp, sub),
    )

    no_source_fallback = False
    data = {
        "sub_id": sub_id,
        "subscription": stamp(sub),
        "cleanup": cleanup,
        "media_type": "movie" if is_movie else "tv",
        "evidence": evidence,
        "deleted": [],
        "unsubscribed": False,
        "files": [],
        "inventory": [],
    }

    if cleanup and not is_movie:
        tid, season = identity(sub)
        if not tid.isdigit() or season is None:
            raise HTTPException(409, "作品 ID 或季号未确认，请保留源文件")
        records = list(await db.scalars(select(SeasonRecord).where(
            SeasonRecord.tmdb_id == tid, SeasonRecord.season_number == season
        )))
        active_records = [r for r in records if r.status != "manually_handled" and r.season_path]
        use_cd2_fallback = (not active_records) or (isinstance(record_id, str) and record_id.startswith("cd2:"))
        path: str | None = None
        if not use_cd2_fallback:
            target_recs = [r for r in active_records if record_id is None or r.id == record_id]
            settings = get_settings()
            blocked_group = await _find_live_blocking_group_for_cleanup(
                db,
                disk,
                tid=tid,
                show_path=target_recs[0].show_path if target_recs else "",
                settings=settings,
                check_recs=target_recs,
            )
            if blocked_group is not None:
                await db.commit()
                raise HTTPException(
                    409,
                    f"存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），"
                    f"已暂停退订联动清理：{blocked_group.invalidated_reason or '请先确认归档目标或标记有意共存'}",
                )
            paths = {r.season_path for r in target_recs if r.season_path}
            if len(paths) > 1 and auto_degrade_no_source and record_id is None:
                return {
                    "needs_source_choice": True,
                    "sub_id": sub_id,
                    "subscription": stamp(sub),
                    "sources": [{"id": r.id, "path": r.season_path, "origin": "season_record"} for r in target_recs],
                }
            if len(paths) != 1:
                raise HTTPException(409, "未定位到唯一源季目录，请先初检或明确选择该季记录")
            path = source_path(paths.pop())
            data["record_ids"] = [r.id for r in target_recs]
            if any(r.show_path == path for r in records):
                raise HTTPException(409, "该目录与整剧目录相同，请先人工确认季目录")
        else:
            if isinstance(record_id, str) and record_id.startswith("cd2:"):
                candidate_paths = [posixpath.normpath(record_id[4:])]
                discovered = [{"id": record_id, "path": candidate_paths[0], "origin": "cd2"}]
            else:
                cd2_snap = await load_cd2_snapshot(db)
                allow_scan = not (auto_degrade_no_source and isinstance(cd2_snap, dict) and cd2_snap.get("tv_scanned_ok"))
                discovered = await discover_source_season_entries(
                    db, disk, sub, allow_live_scan=allow_scan, cd2_snapshot=cd2_snap
                )
                candidate_paths = list(dict.fromkeys(str(e["path"]) for e in discovered if e.get("path")))

            if len(candidate_paths) == 0 and auto_degrade_no_source and record_id is None:
                cleanup = False
                data["cleanup"] = False
                no_source_fallback = True
            elif len(candidate_paths) > 1 and auto_degrade_no_source and record_id is None:
                return {
                    "needs_source_choice": True,
                    "sub_id": sub_id,
                    "subscription": stamp(sub),
                    "sources": discovered,
                }
            elif len(candidate_paths) != 1:
                raise HTTPException(409, "CD2 源目录中未定位到唯一源季目录（可能已归档或存在多目录），可选择仅退订")
            else:
                path = source_path(candidate_paths[0])
                if _parse_season_dirname(posixpath.basename(path)) != season:
                    raise HTTPException(409, "目标目录非明确的季子目录（拒绝定位整剧根目录），请先人工核对")

                settings = get_settings()
                blocked_group = await _find_live_blocking_group_for_cleanup(
                    db,
                    disk,
                    tid=tid,
                    show_path=posixpath.dirname(path),
                    settings=settings,
                    check_recs=None,
                )
                if blocked_group is not None:
                    raise HTTPException(
                        409,
                        f"存在未确认的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），"
                        f"已暂停退订联动清理：{blocked_group.invalidated_reason or '请先确认归档目标或标记有意共存'}",
                    )
                data["record_ids"] = []

        if cleanup and path:
            try:
                items = await disk.list_files(path, force_refresh=True)
            except Exception as list_err:
                if auto_degrade_no_source and ("not found" in str(list_err).lower() or "不存在" in str(list_err)):
                    cleanup = False
                    data["cleanup"] = False
                    data.pop("record_ids", None)
                    no_source_fallback = True
                    items = []
                else:
                    raise
            if cleanup:
                if any(f.get("isDirectory") for f in items):
                    raise HTTPException(409, "季内含子目录，请先核对目录归属")
                data.update(path=path, inventory=[fingerprint(f) for f in items])
                has_verified_video = False
                for item in items:
                    if is_video_file(item["name"]):
                        parsed = parse_episode(item["name"], item["path"], item.get("size", 0))
                        if parsed.season_number is not None and parsed.season_number != season:
                            raise HTTPException(409, f"源季目录内含跨季视频（S{parsed.season_number:02d}），请先核对")
                        has_verified_video = True
                    if posixpath.dirname(item["path"]) != path:
                        raise HTTPException(409, "返回的文件路径超出源季目录")
                    data["files"].append(fingerprint(item))
                if not has_verified_video and not data["files"]:
                    if auto_degrade_no_source:
                        cleanup = False
                        data["cleanup"] = False
                        data.pop("path", None)
                        data["inventory"] = []
                        no_source_fallback = True
                    else:
                        raise HTTPException(409, "该季没有可确认的源文件，可选择仅退订")

    op = OperationLog(action="subscription_cleanup", status="pending", detail_json=json.dumps(data, ensure_ascii=False))
    db.add(op)
    await db.commit()
    update_single_operation_progress(
        op.id,
        status="pending",
        stage="ready",
        progress_pct=0,
        deleted_files=0,
        total_files=len(data["files"]),
        message="已生成退订清理预览，等待确认执行",
    )
    out_payload = {
        "operation_id": op.id,
        **data,
        "bytes": sum(f.get("size") or 0 for f in data["files"]),
        "notice": (
            "退订并彻底删除该季源目录（包含视频、同季衍生/花絮、字幕、NFO与元数据）；"
            "若该剧无其他季度（仅剩剧根刮削元数据或已空），将一并清理源端剧集目录并通过 CD2 刷新"
            if cleanup
            else "仅退订订阅记录，源端和媒体库所有文件均完整保留"
        ),
    }
    if no_source_fallback:
        out_payload["_no_source_fallback"] = True
    return out_payload


async def _finish_source_directories(disk, path: str, source_root: str) -> tuple[bool, bool]:
    """逐级核验空目录和父目录回执；本季移除后若源端剧集根目录无其他季且仅剩纯刮削伴生文件，一并清理源端剧集目录并刷新 CD2。"""
    if await disk.list_files(path, force_refresh=True) != []:
        raise HTTPException(409, "季内仍有文件，已保留目录，请更新预览")
    if (await disk.delete_file(path)).get("success") is not True:
        raise HTTPException(409, "季目录删除尚未确认，请重新核对")
    show_path = posixpath.dirname(path)
    siblings = checked_listing(await disk.list_files(show_path, force_refresh=True), show_path)
    if any(item["path"] == path for item in siblings):
        for delay in (0.4, 0.8):
            await asyncio.sleep(delay)
            siblings = checked_listing(await disk.list_files(show_path, force_refresh=True), show_path)
            if not any(item["path"] == path for item in siblings):
                break
    if any(item["path"] == path for item in siblings):
        raise HTTPException(409, "父目录尚未确认本季已移除")
    root = posixpath.normpath(source_root or "")
    if not source_root or not show_path.startswith(root.rstrip("/") + "/") or posixpath.dirname(show_path) == root:
        return True, False
    source_path(show_path)
    if siblings:
        subdirs = [it for it in siblings if it.get("isDirectory")]
        non_dirs = [it for it in siblings if not it.get("isDirectory")]
        if any(not is_scrape_artwork_subdir(str(d.get("name") or "")) for d in subdirs):
            return True, False
        if not all(_is_safe_show_root_companion(f) for f in non_dirs):
            return True, False
        artwork_children_map: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for d in subdirs:
            d_path = source_path(str(d["path"]))
            d_items = checked_listing(await disk.list_files(d_path, force_refresh=True), d_path)
            if any(ch.get("isDirectory") or not _is_safe_show_root_companion(ch) for ch in d_items):
                return True, False
            artwork_children_map.append((d, d_items))
        for d, d_items in artwork_children_map:
            for start in range(0, len(d_items), _FAST_DELETE_CONCURRENCY):
                chunk = d_items[start : start + _FAST_DELETE_CONCURRENCY]
                res_list = await asyncio.gather(*(disk.delete_file(ch["path"]) for ch in chunk), return_exceptions=True)
                if any(not isinstance(r, dict) or r.get("success") is not True for r in res_list):
                    return True, False
            if checked_listing(await disk.list_files(d["path"], force_refresh=True), d["path"]) != []:
                return True, False
            if (await disk.delete_file(d["path"])).get("success") is not True:
                return True, False
        for start in range(0, len(non_dirs), _FAST_DELETE_CONCURRENCY):
            chunk = non_dirs[start : start + _FAST_DELETE_CONCURRENCY]
            res_list = await asyncio.gather(*(disk.delete_file(f["path"]) for f in chunk), return_exceptions=True)
            if any(not isinstance(r, dict) or r.get("success") is not True for r in res_list):
                return True, False
        if checked_listing(await disk.list_files(show_path, force_refresh=True), show_path) != []:
            return True, False
    if (await disk.delete_file(show_path)).get("success") is not True:
        raise HTTPException(409, "本季已移除，剧集外层尚未确认")
    parent = posixpath.dirname(show_path)
    remaining = checked_listing(await disk.list_files(parent, force_refresh=True), parent)
    if any(item["path"] == show_path for item in remaining):
        for delay in (0.4, 0.8):
            await asyncio.sleep(delay)
            remaining = checked_listing(await disk.list_files(parent, force_refresh=True), parent)
            if not any(item["path"] == show_path for item in remaining):
                break
    if any(item["path"] == show_path for item in remaining):
        raise HTTPException(409, "本季已移除，剧集外层仍待核验")
    return True, True


async def execute(db, mp, disk, operation_id):
    op = await db.get(OperationLog, operation_id)
    if not op or op.action != "subscription_cleanup":
        raise HTTPException(404, "操作不存在")
    if op.status == "completed":
        return {"ok": True, "message": "操作已完成", "operation_id": op.id}
    original = op.detail_json
    data = json.loads(original)
    if op.status == "executing" and time.time() - data.get("lease", 0) < 300:
        raise HTTPException(409, "操作正在执行，请稍后查看")
    data["lease"] = time.time()
    claimed = await db.execute(update(OperationLog).where(
        OperationLog.id == op.id, OperationLog.detail_json == original
    ).values(status="executing", detail_json=json.dumps(data, ensure_ascii=False)))
    await db.commit()
    if not claimed.rowcount:
        raise HTTPException(409, "操作状态已变化，请重试")
    others = await db.scalars(select(OperationLog).where(
        OperationLog.action == "subscription_cleanup", OperationLog.status == "executing", OperationLog.id != op.id
    ))
    if any(json.loads(other.detail_json).get("sub_id") == data["sub_id"] for other in others):
        op.status = "failed"
        await db.commit()
        raise HTTPException(409, "同一订阅已有执行中的操作，请先处理该操作")

    async def save(status):
        op.status = status
        op.detail_json = json.dumps(data, ensure_ascii=False)
        await db.commit()

    sub_title = str((data.get("subscription") or {}).get("name") or f"#{data.get('sub_id')}")
    total_plan_files = len(data.get("files") or [])
    update_single_operation_progress(
        op.id,
        status="running",
        stage="verify",
        progress_pct=8,
        deleted_files=len(data.get("deleted") or []),
        total_files=total_plan_files,
        message=f"正在校验《{sub_title}》订阅状态、活跃队列与源目录清单...",
    )

    try:
        current = await subscription(mp, data["sub_id"])
        if current:
            if stamp(current) != data["subscription"] or diagnose_subscription(current).is_protected:
                raise HTTPException(409, "订阅已变化，请重新预览")
        elif not data["unsubscribed"]:
            data["unsubscribed"] = True

        await check_queues(mp, current or data["subscription"])
        season_already_gone = False
        actual: dict[str, dict[str, Any]] = {}

        if data["cleanup"] and data.get("media_type") != "movie":
            path = source_path(data["path"])
            _, planned_season = identity(data["subscription"])
            if planned_season is None or _parse_season_dirname(posixpath.basename(path)) != planned_season:
                raise HTTPException(409, "季号与预览路径不一致，请保留源文件并重新预览")
            check_recs = list(await db.scalars(select(SeasonRecord).where(SeasonRecord.season_path == path)))
            if check_recs:
                sub_tid, _ = identity(data.get("subscription") or {})
                blocked_group = await _find_live_blocking_group_for_cleanup(
                    db,
                    disk,
                    tid=sub_tid,
                    show_path=posixpath.dirname(path),
                    settings=get_settings(),
                    check_recs=check_recs,
                )
                if blocked_group is not None:
                    op.status = "failed"
                    await db.commit()
                    raise HTTPException(
                        409,
                        f"存在未确认或已失效的{blocked_group.title or '同 ID 多目录组'}（TMDB {blocked_group.tmdb_id}），已中止退订清理",
                    )
            if data.get("season_cleanup_started"):
                season_already_gone = await source_entry(disk, path, get_settings().source_root) is None
            items = [] if season_already_gone else [fingerprint(f) for f in await disk.list_files(path, force_refresh=True)]
            expected = [f for f in data["inventory"] if f["path"] not in data["deleted"]]
            actual = {f["path"]: f for f in items}
            removable = {f["path"] for f in data["files"]}
            expected_paths = {f["path"] for f in expected}
            if any(actual.get(f["path"]) != f and (f["path"] in actual or f["path"] not in removable) for f in expected) or any(f["path"] not in expected_paths for f in items):
                raise HTTPException(409, "源目录内容已变化，请重新预览剩余文件")

        if current:
            update_single_operation_progress(
                op.id,
                status="running",
                stage="unsubscribe",
                progress_pct=20 if data["cleanup"] else 60,
                message=f"正在取消 MoviePilot 订阅：《{sub_title}》...",
            )
            await mp.delete_subscription(data["sub_id"])
            data["unsubscribed"] = True
            await save("executing")

        show_dir_deleted = False
        season_dir_deleted = False
        if data["cleanup"] and data.get("media_type") != "movie":
            await check_queues(mp, current or data["subscription"])
            deleted_set = set(data["deleted"])
            live_to_delete: list[dict[str, Any]] = []
            already_absent_changed = False
            for f in data["files"]:
                fpath = f["path"]
                if fpath in deleted_set:
                    continue
                if season_already_gone or fpath not in actual:
                    data["deleted"].append(fpath)
                    deleted_set.add(fpath)
                    already_absent_changed = True
                else:
                    live_to_delete.append(f)
            if already_absent_changed:
                await save("executing")

            # 首文件单并发探针（兼容断连即停与断点续删测试）+ 后续 8 并发批量删除（省去逐文件 2 次冗余 get_file_info 与逐文件刷库）
            waves: list[list[dict[str, Any]]] = []
            if live_to_delete:
                waves.append(live_to_delete[:1])
                for start in range(1, len(live_to_delete), _FAST_DELETE_CONCURRENCY):
                    waves.append(live_to_delete[start : start + _FAST_DELETE_CONCURRENCY])

            for wave in waves:
                update_single_operation_progress(
                    op.id,
                    status="running",
                    stage="delete_files",
                    progress_pct=22 + int(63 * len(data["deleted"]) / max(1, total_plan_files)),
                    deleted_files=len(data["deleted"]),
                    total_files=total_plan_files,
                    message=f"正在清理受控源季文件 ({len(data['deleted'])}/{total_plan_files})...",
                )
                if len(wave) == 1:
                    f0 = wave[0]
                    result = await disk.delete_file(f0["path"])
                    if not isinstance(result, dict) or result.get("success") is not True:
                        raise RuntimeError("网盘未确认删除成功")
                    data["deleted"].append(f0["path"])
                    await save("executing")
                else:
                    res_list = await asyncio.gather(
                        *(disk.delete_file(wf["path"]) for wf in wave),
                        return_exceptions=True,
                    )
                    first_err: BaseException | None = None
                    progressed = False
                    for wf, res in zip(wave, res_list):
                        if isinstance(res, dict) and res.get("success") is True:
                            data["deleted"].append(wf["path"])
                            progressed = True
                        elif first_err is None:
                            first_err = res if isinstance(res, BaseException) else RuntimeError("网盘未确认删除成功")
                    if progressed:
                        await save("executing")
                    if first_err is not None:
                        raise first_err

            update_single_operation_progress(
                op.id,
                status="running",
                stage="finish_dirs",
                progress_pct=88,
                deleted_files=len(data["deleted"]),
                total_files=total_plan_files,
                message="源文件已清理完毕，正在核验空目录并刷新 CD2 目录树...",
            )

            if season_already_gone:
                season_dir_deleted = True
                show_dir_deleted = await source_entry(disk, posixpath.dirname(data["path"]), get_settings().source_root) is None
            else:
                data["season_cleanup_started"] = True
                await save("executing")
                season_dir_deleted, show_dir_deleted = await _finish_source_directories(
                    disk, data["path"], get_settings().source_root,
                )

            records = list(await db.scalars(select(SeasonRecord).where(SeasonRecord.season_path == data["path"])))
            for record in records:
                if record.status != "manually_handled":
                    record.status = "archive_check"
                    record.local_episode_count = 0
                    record.recognized_episodes_json = "[]"
                    record.missing_episodes_json = "[]"
                    record.duplicate_episodes_json = "[]"
                    record.status_detail = "已彻底清理该季源目录（含视频、字幕与元数据）" + ("，并清理剧集空目录" if show_dir_deleted else "")
            from app.api.archive import _refresh_task_summary
            for task_id in {r.task_id for r in records}:
                await _refresh_task_summary(task_id, db)

        await save("completed")
        if data.get("cleanup") and data.get("media_type") != "movie" and data.get("path"):
            sub_stamp = data.get("subscription") or {}
            ev_tid, ev_season = identity(sub_stamp)
            await _evict_deleted_source_from_cd2_snapshot(
                db, ev_tid, ev_season, str(data["path"]), show_dir_deleted=show_dir_deleted
            )
        try:
            from app.services.subscription_governance_service import mutate_unified_snapshot_on_delete
            await mutate_unified_snapshot_on_delete(db, [int(data["sub_id"])])
        except Exception as snap_err:
            log.warning("刷新单条退订本地快照失败: %s", snap_err)
        del_msg = (
            f"已退订，已彻底删除该季源目录及 {len(data['deleted'])} 个文件"
            + ("（该剧无其它季，已一并清理剧集空目录并刷新 CD2）" if show_dir_deleted else "（已刷新 CD2 剧集目录）")
            if data["cleanup"]
            else "已成功退订，媒体与做种任务完整保留"
        )
        update_single_operation_progress(
            op.id,
            status="completed",
            stage="done",
            progress_pct=100,
            deleted_files=len(data["deleted"]),
            total_files=total_plan_files,
            message=del_msg,
        )
        return {
            "ok": True,
            "message": del_msg,
            "operation_id": op.id,
            "season_dir_deleted": season_dir_deleted,
            "show_dir_deleted": show_dir_deleted,
        }
    except Exception as exc:
        await save("failed")
        if data.get("unsubscribed"):
            try:
                from app.services.subscription_governance_service import mutate_unified_snapshot_on_delete
                await mutate_unified_snapshot_on_delete(db, [int(data["sub_id"])])
            except Exception:
                pass
        message = exc.detail if isinstance(exc, HTTPException) else type(exc).__name__
        fail_msg = f"{'已退订' if data['unsubscribed'] else '退订未确认'}；{message}，可使用同一操作重试"
        update_single_operation_progress(
            op.id,
            status="failed",
            stage="failed",
            deleted_files=len(data.get("deleted") or []),
            total_files=total_plan_files,
            message=fail_msg,
        )
        return {
            "ok": False,
            "message": fail_msg,
            "operation_id": op.id,
        }


async def cleanup_subscription_source_season(
    db,
    disk: CloudDrive2Client,
    sub: dict[str, Any],
    *,
    cd2_snapshot: dict[str, Any] | None = None,
    persist_cd2_snapshot: bool = True,
    progress_cb=None,
) -> dict[str, Any]:
    """批量「退订+删源」专用的受控源季目录彻底清理函数（仅限电视剧，绝不触碰归档/媒体库）。

    规则与单条「退订+删源」完全一致：
    1. 仅定位严格位于 source_root 下且基名明确为目标季目录的唯一源季路径；
    2. 源端无目录/文件时安全返回 status="no_source"（不阻断退订）；
    3. 删除季内全部文件（视频、字幕、NFO、海报等）及该季文件夹本身；
    4. 刷新剧集父目录，若该剧无其它季或有效文件，一并删除剧集空目录并刷新分类父目录。
    """
    if is_movie_sub(sub):
        return {
            "status": "skipped_movie",
            "path": None,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": "电影订阅禁止联动删源",
        }

    tid, season = identity(sub)
    if not tid.isdigit() or season is None:
        return {
            "status": "skipped",
            "path": None,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": "作品 TMDB ID 或季号未确认",
        }

    entries = await discover_source_season_entries(
        db, disk, sub, allow_live_scan=False, cd2_snapshot=cd2_snapshot
    )
    if not entries:
        return {
            "status": "no_source",
            "path": None,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": "CD2 源目录无对应季文件",
        }

    candidate_paths = list(dict.fromkeys(str(e["path"]) for e in entries if e.get("path")))
    if len(candidate_paths) != 1:
        return {
            "status": "skipped",
            "path": None,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": f"定位到 {len(candidate_paths)} 个源季候选目录，为安全起见跳过自动删源",
        }

    try:
        path = source_path(candidate_paths[0])
    except HTTPException as exc:
        return {
            "status": "skipped",
            "path": candidate_paths[0],
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": str(exc.detail),
        }

    if _parse_season_dirname(posixpath.basename(path)) != season:
        return {
            "status": "skipped",
            "path": path,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": "目标路径非明确的季子目录",
        }

    settings = get_settings()
    # 多目录治理冲突保护（仅校验存活任务且 CD2 实盘仍存在 >=2 个同作品冲突目录）
    check_recs = list(await db.scalars(select(SeasonRecord).where(SeasonRecord.season_path == path)))
    blocked_group = await _find_live_blocking_group_for_cleanup(
        db,
        disk,
        tid=tid,
        show_path=posixpath.dirname(path),
        settings=settings,
        check_recs=check_recs or None,
    )
    if blocked_group is not None:
        return {
            "status": "skipped",
            "path": path,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": f"存在未确认的多目录冲突组（TMDB {blocked_group.tmdb_id}）",
        }

    try:
        items = await disk.list_files(path, force_refresh=True)
    except Exception as list_err:
        # 目录在网盘侧已不存在时视为无源
        if "not found" in str(list_err).lower() or "不存在" in str(list_err):
            return {
                "status": "no_source",
                "path": path,
                "deleted_files": 0,
                "season_dir_deleted": False,
                "show_dir_deleted": False,
                "reason": "源季目录已不存在",
            }
        raise

    if any(f.get("isDirectory") for f in items):
        return {
            "status": "skipped",
            "path": path,
            "deleted_files": 0,
            "season_dir_deleted": False,
            "show_dir_deleted": False,
            "reason": "源季目录内含未知子目录，为安全起见跳过自动删源",
        }

    for item in items:
        if posixpath.dirname(item.get("path") or "") != path:
            return {
                "status": "skipped",
                "path": path,
                "deleted_files": 0,
                "season_dir_deleted": False,
                "show_dir_deleted": False,
                "reason": "返回的文件路径超出源季目录",
            }
        if is_video_file(item.get("name") or ""):
            parsed = parse_episode(item["name"], item["path"], item.get("size", 0))
            if parsed.season_number is not None and parsed.season_number != season:
                return {
                    "status": "skipped",
                    "path": path,
                    "deleted_files": 0,
                    "season_dir_deleted": False,
                    "show_dir_deleted": False,
                    "reason": f"源季目录内含跨季视频（S{parsed.season_number:02d}），跳过自动删源",
                }

    file_paths = [str(item["path"]) for item in items if item.get("path")]
    total_files = len(file_paths)
    deleted_files = 0
    if file_paths:
        waves: list[list[str]] = [file_paths[:1]]
        for start in range(1, total_files, _FAST_DELETE_CONCURRENCY):
            waves.append(file_paths[start : start + _FAST_DELETE_CONCURRENCY])

        for wave in waves:
            if callable(progress_cb):
                progress_cb(deleted_files, total_files, "deleting_files")
            res_list = await asyncio.gather(*(disk.delete_file(fp) for fp in wave), return_exceptions=True)
            for fp, res in zip(wave, res_list):
                if isinstance(res, BaseException):
                    raise res
                if not isinstance(res, dict) or res.get("success") is not True:
                    raise RuntimeError(f"网盘未确认文件删除成功: {fp}")
                deleted_files += 1

    if callable(progress_cb):
        progress_cb(deleted_files, total_files, "finishing_dirs")
    season_dir_deleted, show_dir_deleted = await _finish_source_directories(disk, path, settings.source_root)
    snap_mutated = await _evict_deleted_source_from_cd2_snapshot(
        db,
        tid,
        season,
        path,
        show_dir_deleted=show_dir_deleted,
        snap_override=cd2_snapshot,
        defer_save=not persist_cd2_snapshot,
    )

    for record in check_recs:
        if record.status != "manually_handled":
            record.status = "archive_check"
            record.local_episode_count = 0
            record.recognized_episodes_json = "[]"
            record.missing_episodes_json = "[]"
            record.duplicate_episodes_json = "[]"
            record.status_detail = "已按批量退订+删源彻底清理源季目录" + ("，并清理剧集空目录" if show_dir_deleted else "")
    if check_recs:
        from app.api.archive import _refresh_task_summary
        for task_id in {r.task_id for r in check_recs}:
            await _refresh_task_summary(task_id, db)

    return {
        "status": "cleaned",
        "path": path,
        "deleted_files": deleted_files,
        "season_dir_deleted": season_dir_deleted,
        "show_dir_deleted": show_dir_deleted,
        "snapshot_mutated": snap_mutated,
        "reason": "已彻底清理源季目录" + ("及空剧集目录" if show_dir_deleted else ""),
    }
