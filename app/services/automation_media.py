"""自动补缺与复制归档。所有在途结果在正常运行和恢复时都按实盘核验。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import shutil
import stat
from pathlib import Path

from sqlalchemy import select, func, text
from app.core.video_guard import move_no_replace
from app.core.source_cleanup_assets import checked_listing
from app.database import async_session
from app.models.automation import ArchiveCopy, AutomationEvent
from app.models.gap_fill import GapFillEpisode as Episode
from app.services.automation_queue import event, now
from app.services.gap_fill_tracker import BLOCKING_GAP_FILL_STATES, reconcile_gap_fill_records

GIB = 1024 ** 3


async def reconcile(db, rec, cd2, mp):
    inflight = await db.scalar(select(Episode).where(
        Episode.season_path == rec.season_path, Episode.state.in_(BLOCKING_GAP_FILL_STATES)))
    if inflight is None:
        return False
    if not inflight.season_record_id:
        return True
    await reconcile_gap_fill_records(inflight.task_id, db, cd2_client=cd2, mp_client=mp,
                                     season_record_id=inflight.season_record_id)
    await db.commit()
    return True


async def reserve_download(db, work_id, rec, eps, size, cfg):
    """先拿 SQLite 写锁，再复核当天预算及跨任务的同集预留。与逐集意图一起提交。"""
    await db.commit()
    await db.execute(text("BEGIN IMMEDIATE"))
    count, used = (await db.execute(select(func.count(), func.sum(AutomationEvent.size)).where(
        AutomationEvent.event == "download_reserved", AutomationEvent.created >= now()//86400*86400))).one()
    busy = await db.scalar(select(Episode.id).where(Episode.season_path == rec.season_path,
                            Episode.episode_number.in_(eps), Episode.state.in_(BLOCKING_GAP_FILL_STATES)))
    if (busy or not eps or not size or size < 1 or count >= cfg.automation_daily_items
            or size + (used or 0) > cfg.automation_daily_gib * GIB
            or not cfg.automation_download_root or not Path(cfg.automation_download_root).is_absolute()
            or not Path(cfg.automation_download_root).is_dir() or shutil.disk_usage(cfg.automation_download_root).free
            < size + max(0, cfg.automation_reserve_gib) * GIB):
        await db.commit()
        return False
    event(db, work_id, "download_reserved", json.dumps(sorted(eps)), size)
    return True


async def fill(db, work, rec, gaps, cfg, can_write):
    from app.services.download_service import execute_gap_fill_download
    from app.models.transfer_repair import TransferRepairItem
    repair_rows = await db.scalars(select(TransferRepairItem).where(
        TransferRepairItem.tmdb_id == int(rec.tmdb_id), TransferRepairItem.season_number == rec.season_number,
        TransferRepairItem.status.not_in(("resolved", "dismissed"))))
    for row in repair_rows:
        episodes = json.loads(row.episode_numbers_json or "[]")
        if not episodes or set(episodes).intersection(gaps):
            return "已有整理修复项，等待整理调度核验，不重复下载"
    if not cfg.automation_preserve_downloads or not cfg.automation_download_root:
        return f"已确认缺集 {gaps}，等待验证下载卷、保留原件及可用容量"
    if not await can_write():
        return "暂停下载"
    result = await execute_gap_fill_download([rec.id], db, selected_episodes=gaps,
                                              automation=(work.id, can_write))
    if result.get("submitted"):
        return f"已登记补缺 {gaps}，等待逐集入库核对"
    return f"缺集 {gaps}，暂无符合站点、免费、可用容量和保护策略的资源"


def mount_path(root, logical, mount, create=False):
    """仅使用管理员已绑定的本地卷。根、目录、文件名称均不来自外部备注。"""
    prefix = root.rstrip("/") + "/"
    if not mount or not prefix.startswith("/") or prefix == "/" or not logical.startswith(prefix):
        raise ValueError("unmapped")
    base = Path(mount)
    if not base.is_absolute() or not base.is_dir() or base.resolve() != base.absolute() or base.parent == base:
        raise ValueError("invalid_mount")
    cur = base
    for part in logical[len(prefix):].split("/"):
        if not part or part in {".", ".."} or "\\" in part or ":" in part or part.rstrip(". ") != part:
            raise ValueError("unsafe_segment")
        cur = cur / part
        if cur.is_symlink() or cur.resolve() != cur.absolute():
            raise ValueError("symlink")
        if create:
            cur.mkdir(exist_ok=True)
    return cur


def fingerprint(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        raise ValueError("invalid_object")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def digest(path):
    before = fingerprint(path)
    with path.open("rb") as f:
        value = hashlib.file_digest(f, "sha256").hexdigest()
    if before != fingerprint(path):
        raise ValueError("file_changed")
    return value


def copy_verified(src, dst, expected, key, reserve):
    """不可覆盖发布。中断仅留下独立暂存件，永不清源或截断已有文件。"""
    original = fingerprint(src)
    if original[2] != expected or src.resolve() == dst.resolve() or dst.is_symlink():
        raise ValueError("source_changed")
    value = digest(src)
    if not dst.exists():
        tmp = dst.with_name(".mf-" + key + ".partial")
        if not tmp.exists():
            if shutil.disk_usage(dst.parent).free < reserve + expected:
                raise OSError("quota")
            with src.open("rb") as origin, tmp.open("xb") as target:
                shutil.copyfileobj(origin, target, 2**20)
                target.flush()
                os.fsync(target.fileno())
        if digest(tmp) != value or original != fingerprint(src):
            raise ValueError("stage_mismatch")
        move_no_replace(str(tmp), str(dst))
    if digest(dst) != value or original != fingerprint(src):
        raise ValueError("target_conflict")
    return value


async def archive_preserving(work, rec, report, cd2, cfg, can_write):
    from app.services.show_tree_inspector import _entries_hash
    source = rec.season_path
    target = rec.archive_target_path.rstrip("/")
    if not cfg.automation_source_mount or not cfg.automation_archive_mount:
        return False, "已齐全，等待绑定支持独占创建的源端和归档卷，原件留源"
    from app.services.show_tree_inspector import _is_show_tree_video
    if not any(not f["isDirectory"] and _is_show_tree_video(f["name"]) for f in report.inventories[source]):
        return False, "未核实本季文件，保留原件"
    if target != cfg.archive_root.rstrip("/") + source[len(cfg.source_root.rstrip("/")):]:
        return False, "非直接映射，保留原件并核实归档位置"
    paths = [(source, target), (report.show_path, posixpath.dirname(target))]
    copied = 0
    for src, dst in paths:
        entries = report.inventories[src]
        fresh = checked_listing(await cd2.list_files(src, force_refresh=True), src)
        if _entries_hash(entries) != _entries_hash(fresh):
            return False, "源端清单发生变化，暂停归档"
        if any(it["isDirectory"] for it in entries) and src == source:
            return False, "季内含独立子目录，保留原件等待完整核验"
        for item in entries:
            if item["isDirectory"]:
                continue
            name = item["name"]
            if not item.get("id") or not item.get("size") or item.get("size_known") is False:
                return False, "原件身份或大小未核实"
            if not await can_write():
                return False, "已暂停归档，保留双方文件"
            destination = posixpath.join(dst, name)
            raw = json.dumps(item, sort_keys=True, ensure_ascii=False)
            key = hashlib.sha256((raw + destination).encode()).hexdigest()
            async with async_session() as db:
                row = await db.get(ArchiveCopy, key)
                if not row:
                    db.add(ArchiveCopy(id=key, work_id=work.id, source=item["path"], target=destination,
                                       original=raw, updated=now(), state="copying"))
                    await db.commit()
            try:
                local = mount_path(cfg.source_root, item["path"], cfg.automation_source_mount)
                dest = mount_path(cfg.archive_root, destination, cfg.automation_archive_mount)
                if not await can_write():
                    return False, "已暂停归档"
                mount_path(cfg.archive_root, dst, cfg.automation_archive_mount, True)
                value = await asyncio.to_thread(copy_verified, local, dest, item["size"], key,
                                                max(0, cfg.automation_reserve_gib)*GIB)
            except (OSError, ValueError, RuntimeError) as exc:
                return False, f"目标冲突、空间或副本未核实，原件保留 ({type(exc).__name__})"
            async with async_session() as db:
                row = await db.get(ArchiveCopy, key)
                row.digest, row.state, row.updated = value, "copied", now()
                await db.commit()
            copied += 1
        after = checked_listing(await cd2.list_files(src, force_refresh=True), src)
        remote = checked_listing(await cd2.list_files(dst, force_refresh=True), dst)
        if _entries_hash(entries) != _entries_hash(after):
            return False, "复制后源端变化，等待复核"
        names = {(e["name"], e["size"]) for e in remote if not e["isDirectory"] and e.get("id")}
        if any((e["name"], e["size"]) not in names for e in entries if not e["isDirectory"]):
            return False, "归档副本等待网盘可见性复验"
    return True, f"已逐文件校验 {copied} 份归档副本，源端全部保留"

async def restore_companions(work, report, policy, cd2, cfg, can_write, *, scope=None):
    """只在已绑定双库、同名视频逐字节相同时复制缺失配套，绝不替换原有文件。"""
    from app.services.show_tree_inspector import _check_policy_path_allowed, _is_show_tree_video, _entries_hash
    if not cfg.automation_source_mount or not cfg.automation_archive_mount:
        return []
    src = report.storage_zone == "source_root"
    if not (policy.allow_source_scrape if src else policy.allow_archive_scrape):
        return []
    left, right = cfg.source_root.rstrip("/"), cfg.archive_root.rstrip("/")
    local, remote = cfg.automation_source_mount, cfg.automation_archive_mount
    peer_zone = "archive_root" if src else "source_root"
    if not src:
        left, right, local, remote = right, left, remote, local
    peer_show = right + report.show_path[len(left):]
    if not left or not right or not _check_policy_path_allowed(peer_show, peer_zone, policy)[0]:
        return []
    if not report.observed_tmdb_id or not report.observed_directory_id:
        return []
    made = []
    for path, files in report.inventories.items():
        if scope is not None and path not in scope:
            continue
        if path == report.show_path or any(f.problem_code in {"identity_or_season_mismatch", "file_tmdb_mixed",
                "directory_id_mismatch", "duplicate_tmdb_in_container", "duplicate_season_number_dir"}
                for f in report.findings):
            continue
        other = right + path[len(left):]
        try:
            entries = checked_listing(await cd2.list_files(other, force_refresh=True), other)
        except Exception:
            continue
        names = {f["name"].casefold() for f in files}
        available = {e["name"]: e for e in entries if not e["isDirectory"] and e.get("id") and e.get("size", 0)}
        for f in files:
            name = f["name"]
            if (f["isDirectory"] or not _is_show_tree_video(name) or not f.get("id") or name not in available
                    or not f.get("size") or f.get("size") != available[name].get("size")):
                continue
            stem = posixpath.splitext(name)[0]
            candidates = []
            for other_name, entry in available.items():
                if other_name.casefold() in names or not other_name.startswith(stem + "."):
                    continue
                ext = posixpath.splitext(other_name)[1].lower()
                if ext in (".srt", ".ass", ".ssa", ".vtt") or (
                        policy.allow_episode_nfo_scrape and other_name == stem + ".nfo" and entry["size"] >= 1024):
                    candidates.append(entry)
            if not candidates:
                continue
            try:
                video = mount_path(left, f["path"], local)
                peer = mount_path(right, available[name]["path"], remote)
                if await asyncio.to_thread(digest, video) != await asyncio.to_thread(digest, peer):
                    continue
                for asset in candidates:
                    target = path + "/" + asset["name"]
                    if not await can_write():
                        return made
                    before = checked_listing(await cd2.list_files(path, force_refresh=True), path)
                    if _entries_hash(before) != _entries_hash(files):
                        return made
                    src_file = mount_path(right, asset["path"], remote)
                    dst_file = mount_path(left, target, local)
                    key = hashlib.sha256((str(asset["id"]) + target).encode()).hexdigest()
                    async with async_session() as db:
                        if not await db.get(ArchiveCopy, key):
                            db.add(ArchiveCopy(id=key, work_id=work.id, source=asset["path"], target=target,
                                   original=json.dumps(asset, ensure_ascii=False), updated=now(), state="copying"))
                            await db.commit()
                    value = await asyncio.to_thread(copy_verified, src_file, dst_file, asset["size"], key,
                                                    max(0, cfg.automation_reserve_gib)*GIB)
                    after = checked_listing(await cd2.list_files(path, force_refresh=True), path)
                    fresh = next((e for e in after if e["path"] == target), None)
                    if not fresh or fresh.get("size") != asset["size"] or not fresh.get("id"):
                        raise ValueError("pending_visibility")
                    if _entries_hash([e for e in after if e != fresh]) != _entries_hash(files):
                        raise ValueError("unexpected_change")
                    async with async_session() as db:
                        row = await db.get(ArchiveCopy, key)
                        row.digest, row.state, row.updated = value, "verified", now()
                        await db.commit()
                    files = after
                    names.add(asset["name"].casefold())
                    made.append(asset["name"])
            except FileNotFoundError:
                if made:
                    return made
                continue
    return made


async def pause_duplicate_subscriptions(work, rec, mp, cfg, can_write):
    """仅暂停同一明确保存目录、同规则、同身份的重复运行订阅，最早一条不动。"""
    from app.services.subscription_service import check_queues, identity
    if not mp or not cfg.automation_preserve_subscriptions or not cfg.automation_mp_source:
        return 0
    bound = cfg.automation_mp_source.rstrip("/") + rec.season_path[len(cfg.source_root.rstrip("/")):]
    rows = [s for s in await mp.list_subscriptions() if identity(s) == (str(rec.tmdb_id), rec.season_number)
            and s.get("state") == "R" and s.get("save_path") == bound and s.get("id")
            and not s.get("best_version") and not s.get("custom_words")]
    if len(rows) < 2:
        return 0
    ordered = sorted(rows, key=lambda s: int(s["id"]))
    original = ordered[0]
    paused = 0
    for row in ordered[1:]:
        if {k:v for k,v in original.items() if k != "id"} != {k:v for k,v in row.items() if k != "id"}:
            continue
        await check_queues(mp, row)
        live = {item["id"]: item for item in await mp.list_subscriptions() if item.get("id")}
        if live.get(row["id"]) != row or live.get(original["id"]) != original or not await can_write():
            continue
        key = str(row["id"])
        async with async_session() as db:
            if await db.scalar(select(AutomationEvent.id).where(AutomationEvent.event == "pause_intent",
                            AutomationEvent.work_id == work.id, AutomationEvent.detail == key)):
                continue
            event(db, work.id, "pause_intent", key)
            await db.commit()
        await mp.update_subscription_status(int(key), "S")
        if any(s.get("id") == row["id"] and s.get("state") == "S" for s in await mp.list_subscriptions()):
            async with async_session() as db:
                event(db, work.id, "paused_duplicate", key)
                await db.commit()
            paused += 1
    return paused
