"""媒体整理修复服务层 — 安全基线、跨机存储核验、智能诊断、预览执行、落地核验与后台调度。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.moviepilot import MoviePilotClient
from app.core.transfer_repair import (
    MIN_QUALIFIED_VIDEO_BYTES,
    VIDEO_EXTENSIONS,
    build_idempotency_key,
    build_mp_manual_transfer_payload,
    calculate_plan_hash,
    classify_error_category,
    diagnose_failure_record,
    extract_raw_error,
    extract_season_and_episodes,
    find_companion_subtitles,
    format_episode_detail,
    is_qualified_target_video,
    normalize_file_path,
    parse_clean_title,
    parse_mp_preview_response,
    parse_mp_season_number,
    sanitize_fileitem,
)
from app.models.transfer_repair import (
    TransferRepairBaseline,
    DismissedRepairHistory,
    TransferRepairItem,
    TransferRepairRule,
)

log = logging.getLogger("mediaflow.transfer_repair_service")

# 进程内路径互斥锁（与同文件并发提交、归档及目录合并防冲突，第 7.4 节 R27）
_ACTIVE_REPAIR_PATHS: set[str] = set()

# 重试退避阶梯（分钟）：10 分钟、30 分钟、2 小时（第 7.4 节）
_RETRY_BACKOFF_MINUTES = [10, 30, 120]

# 待处理状态集合
PENDING_STATUSES = (
    "discovered",
    "diagnosing",
    "ready",
    "needs_confirmation",
    "waiting_source",
    "waiting_environment",
    "conflict",
)


def is_repair_path_locked(path: str) -> bool:
    """检查指定路径是否正在被整理修复流程锁定（供归档/目录合并共享互斥，R27）。"""
    norm = normalize_file_path(path)
    return bool(norm and norm in _ACTIVE_REPAIR_PATHS)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _today_start_utc() -> datetime:
    """按本地自然日零点换算为 UTC 时间，确保‘今日修复/今日结案’统计口径准确。"""
    local_now = datetime.now().astimezone()
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_start.astimezone(timezone.utc)


_TMDB_TAG_RE = re.compile(r"(?i)\[(?:tmdbid|tmdb)[=:-](\d+)\]")
_YEAR_TAG_RE = re.compile(r"\((?:19|20)\d{2}\)")
_LIBRARY_SUBPATH_RE = re.compile(
    r"(/(?:电视剧|剧集|电影|动漫|番剧|综艺|纪录片|动画|动画电影|TV|Movies)(?:/.*)?)$",
    re.IGNORECASE,
)


def _norm_title_key(raw: str) -> str:
    cleaned = parse_clean_title(raw) or str(raw or "")
    return re.sub(r"[\s·•:：\-_.,，。!！?？'\"()（）\[\]【】]+", "", cleaned).casefold()


def _is_maybe_missing_dir_error(err: str) -> bool:
    low = str(err or "").lower()
    return any(
        tok in low
        for tok in ("http 500", "status 500", "[500]", "not found", "no such file", "不存在")
    )


def _match_season_dir_number(dir_name: str) -> int | None:
    low = str(dir_name or "").strip().lower()
    if low in ("specials", "sps", "sp", "特别篇"):
        return 0
    m = re.match(r"^(?:season\s*(\d{1,2})|s(\d{1,2})|第\s*(\d{1,2})\s*季)$", low)
    if m:
        g = m.group(1) or m.group(2) or m.group(3)
        return int(g)
    return parse_mp_season_number(dir_name)


def _is_explicit_video_file_path(path: str, base_dir: str = "") -> bool:
    """判断路径是否为明确的视频文件路径（而非目标根目录）。"""
    norm = normalize_file_path(path)
    if not norm or norm == "/":
        return False
    if base_dir and norm == normalize_file_path(base_dir):
        return False
    ext = posixpath.splitext(norm)[1].lower()
    return ext in VIDEO_EXTENSIONS


class _StorageProbeCache:
    """单轮扫描/核验内的远程目录级缓存与跨库归档核验缓存，避免重复调用 MP/CD2。"""

    def __init__(
        self,
        mp_client: MoviePilotClient | None,
        *,
        cd2_client: Any | None = None,
        archive_roots: list[str] | None = None,
    ) -> None:
        self.mp = mp_client
        self._dir_cache: dict[tuple[str, str], tuple[bool, list[dict[str, Any]], str]] = {}
        self._success_history_cache: dict[str, list[dict[str, Any]]] = {}
        self._failure_history_cache: dict[str, list[dict[str, Any]]] = {}
        self._queue_cache: tuple[bool, list[dict[str, Any]]] | None = None
        self._target_cfg_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._expected_target_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._cd2 = cd2_client
        self._owns_cd2 = False
        self._cd2_dir_cache: dict[str, tuple[bool, list[dict[str, Any]]]] = {}
        self._archive_index_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._archive_roots: list[str] = []
        self._cd2_ready = False

        if archive_roots is not None:
            seen_r: set[str] = set()
            for r in archive_roots:
                nr = normalize_file_path(r)
                if nr and nr != "/" and nr not in seen_r:
                    seen_r.add(nr)
                    self._archive_roots.append(nr)
            self._cd2_ready = bool(self._archive_roots and cd2_client is not None)
        elif cd2_client is not None or (
            type(mp_client) is MoviePilotClient
            and os.environ.get("MEDIAFLOW_ISOLATED_TEST") != "1"
        ):
            try:
                from app.config import get_settings
                settings = get_settings()
                src_root = normalize_file_path(settings.source_root)
                seen_r = set()
                for cand in (settings.archive_root, settings.library_root):
                    nr = normalize_file_path(cand)
                    if nr and nr != "/" and nr != src_root and nr not in seen_r:
                        seen_r.add(nr)
                        self._archive_roots.append(nr)
                self._cd2_ready = bool(
                    self._archive_roots
                    and (cd2_client is not None or (settings.cd2_url and settings.cd2_token))
                )
            except Exception:
                self._cd2_ready = False

    @property
    def archive_enabled(self) -> bool:
        return self._cd2_ready and bool(self._archive_roots)

    async def close(self) -> None:
        if self._owns_cd2 and self._cd2 is not None:
            try:
                client_inner = getattr(self._cd2, "_client", None)
                if client_inner is not None and hasattr(client_inner, "aclose"):
                    await client_inner.aclose()
                elif hasattr(self._cd2, "close"):
                    await self._cd2.close()
            except Exception:
                pass
            self._cd2 = None
            self._owns_cd2 = False

    async def get_mp_queue_tasks(self) -> tuple[bool, list[dict[str, Any]]]:
        """单轮共享读取 MoviePilot 实时整理队列，避免逐条目重复请求。"""
        if self._queue_cache is not None:
            return self._queue_cache
        if not self.mp or not hasattr(self.mp, "get_transfer_queue"):
            self._queue_cache = (False, [])
            return self._queue_cache
        try:
            raw_q = await self.mp.get_transfer_queue()
            tasks = MoviePilotClient.flatten_transfer_queue(raw_q)
            self._queue_cache = (True, tasks)
        except Exception as exc:
            log.debug("读取 MoviePilot 整理队列异常: %s", exc)
            self._queue_cache = (False, [])
        return self._queue_cache

    async def is_work_in_mp_queue(
        self,
        *,
        source_path: str = "",
        tmdb_id: int | None = None,
        title: str = "",
        season_number: int | None = None,
    ) -> bool:
        """检查目标文件或同作品同季当前是否在 MP 整理队列中（规避 JobManager 同季预览锁）。"""
        ok, tasks = await self.get_mp_queue_tasks()
        if not ok or not tasks:
            return False
        norm_src = normalize_file_path(source_path)
        title_clean = str(title or "").strip()
        for q_task in tasks:
            q_src = normalize_file_path(q_task.get("src_path") or "")
            if norm_src and q_src and q_src == norm_src:
                return True
            q_season = _parse_queue_season_num(q_task.get("season"))
            q_tmdb = q_task.get("tmdbid")
            q_title = str(q_task.get("title") or "").strip()
            if tmdb_id and q_tmdb and int(q_tmdb) == int(tmdb_id) and q_season == season_number:
                return True
            if title_clean and q_title and q_title == title_clean and q_season == season_number:
                return True
        return False

    async def resolve_expected_target_path(
        self,
        *,
        source_path: str,
        src_storage: str,
        src_fileitem: dict[str, Any] | None,
        media_type: str,
        title: str,
        tmdb_id: int | None,
        season_number: int | None,
        episode_numbers: list[int],
        part: str | None = None,
        episode_offset: int = 0,
        transfer_type: str | None = None,
    ) -> dict[str, Any]:
        """只读解析 MP 预期落盘文件路径（用于 copy 失败且无 dest_fileitem 时的主动目标核查）。"""
        if not self.mp or not (
            hasattr(self.mp, "get_manual_target_path") and hasattr(self.mp, "manual_transfer_v2")
        ):
            return {"ok": False, "target_path": "", "target_storage": src_storage or "local"}

        norm_src = normalize_file_path(source_path)
        eff_src_storage = src_storage or "local"
        cache_key = (
            eff_src_storage,
            norm_src,
            media_type,
            tmdb_id,
            season_number,
            tuple(episode_numbers or []),
            part or "",
            int(episode_offset or 0),
        )
        if cache_key in self._expected_target_cache:
            return self._expected_target_cache[cache_key]

        # 避免同作品同季正在 MP 整理队列运行时触发 JobManager._job_view 并发锁
        if await self.is_work_in_mp_queue(
            source_path=norm_src,
            tmdb_id=tmdb_id,
            title=title,
            season_number=season_number,
        ):
            res = {"ok": False, "skipped_busy": True, "target_path": "", "target_storage": eff_src_storage}
            self._expected_target_cache[cache_key] = res
            return res

        parent_dir = posixpath.dirname(norm_src) or "/"
        cfg_key = (eff_src_storage, parent_dir)
        if cfg_key not in self._target_cfg_cache:
            cfg: dict[str, Any] = {
                "target_storage": eff_src_storage,
                "target_dir": "",
                "transfer_type": transfer_type,
                "scrape": None,
                "library_type_folder": None,
                "library_category_folder": None,
            }
            try:
                tp_res = await self.mp.get_manual_target_path(src_fileitem or norm_src, storage=eff_src_storage)
                tp_data = tp_res.get("data") if isinstance(tp_res, dict) else None
                if isinstance(tp_data, dict):
                    cfg["target_storage"] = str(tp_data.get("target_storage") or eff_src_storage)
                    cfg["target_dir"] = str(tp_data.get("target_path") or "")
                    cfg["transfer_type"] = tp_data.get("transfer_type") or transfer_type
                    if isinstance(tp_data.get("scrape"), bool):
                        cfg["scrape"] = tp_data["scrape"]
                    if isinstance(tp_data.get("library_type_folder"), bool):
                        cfg["library_type_folder"] = tp_data["library_type_folder"]
                    if isinstance(tp_data.get("library_category_folder"), bool):
                        cfg["library_category_folder"] = tp_data["library_category_folder"]
            except Exception as exc:
                log.debug("预期目标目录匹配异常(%s): %s", norm_src, exc)
            self._target_cfg_cache[cfg_key] = cfg

        cfg = self._target_cfg_cache[cfg_key]
        target_storage = str(cfg.get("target_storage") or eff_src_storage)
        target_dir = str(cfg.get("target_dir") or "")
        payload = build_mp_manual_transfer_payload(
            logid=None,
            fileitem=src_fileitem,
            source_path=norm_src,
            src_storage=eff_src_storage,
            media_type=media_type,
            tmdb_id=tmdb_id,
            season_number=season_number,
            episode_numbers=episode_numbers,
            part=part,
            episode_offset=int(episode_offset or 0),
            target_storage=target_storage,
            target_path=target_dir or None,
            transfer_type=cfg.get("transfer_type") or transfer_type,
            scrape=cfg.get("scrape"),
            library_type_folder=cfg.get("library_type_folder"),
            library_category_folder=cfg.get("library_category_folder"),
            preview=True,
            background=False,
            allow_logid=False,
        )
        try:
            raw_pv = await self.mp.manual_transfer_v2(payload)
            parsed = parse_mp_preview_response(raw_pv, expected_source_path=norm_src)
        except Exception as exc:
            log.debug("只读预期目标预览异常(%s): %s", norm_src, exc)
            res = {"ok": False, "target_path": "", "target_storage": target_storage, "error": str(exc)}
            self._expected_target_cache[cache_key] = res
            return res

        exp_path = normalize_file_path(parsed.get("target_path") or "")
        is_file = _is_explicit_video_file_path(exp_path, base_dir=target_dir)
        res = {
            "ok": bool(parsed.get("ok") and is_file),
            "target_path": exp_path if is_file else "",
            "target_storage": target_storage,
            "target_dir": target_dir,
            "reason": str(parsed.get("reason") or ""),
        }
        self._expected_target_cache[cache_key] = res
        return res

    def invalidate_dir(self, storage: str, dir_path: str) -> None:
        norm_dir = normalize_file_path(dir_path)
        if norm_dir:
            self._dir_cache.pop((storage or "local", norm_dir), None)

    async def list_dir(self, storage: str, dir_path: str) -> tuple[bool, list[dict[str, Any]], str]:
        norm_dir = normalize_file_path(dir_path)
        if not norm_dir:
            return False, [], "空目录路径"
        key = (storage or "local", norm_dir)
        if key in self._dir_cache:
            return self._dir_cache[key]

        # 优先使用 MoviePilot 原生 storage/list（支持跨机 NAS/Docker/115/SMB 等一切后端）
        if self.mp and hasattr(self.mp, "list_storage_dir"):
            res = await self.mp.list_storage_dir(storage or "local", norm_dir)
            self._dir_cache[key] = res
            return res

        # 仅在离线单元测试（MockClient 未提供 list_storage_dir）时回退到本地文件系统检查
        if os.path.isdir(norm_dir):
            entries: list[dict[str, Any]] = []
            try:
                for name in os.listdir(norm_dir):
                    full = posixpath.join(norm_dir, name)
                    st_path = os.path.join(norm_dir, name)
                    is_dir = os.path.isdir(st_path)
                    entries.append({
                        "name": name,
                        "path": normalize_file_path(full),
                        "type": "dir" if is_dir else "file",
                        "size": 0 if is_dir else os.path.getsize(st_path),
                        "modify_time": os.path.getmtime(st_path),
                        "storage": storage or "local",
                    })
                res = (True, entries, "")
            except Exception as exc:
                res = (False, [], str(exc))
        else:
            res = (True, [], "")
        self._dir_cache[key] = res
        return res

    async def probe_file(
        self,
        storage: str,
        file_path: str,
    ) -> dict[str, Any]:
        """核查单个远程文件的真实存在性、体积、mtime 与同目录清单（用于清点伴随字幕）。"""
        st_name = storage or "local"
        norm = normalize_file_path(file_path)
        if not norm:
            return {
                "healthy": True,
                "exists": False,
                "size": 0,
                "mtime": None,
                "entry": None,
                "siblings": [],
                "error": "",
                "storage": st_name,
                "checked_dir": "",
            }
        parent = posixpath.dirname(norm) or "/"
        basename = posixpath.basename(norm)
        ok, entries, err = await self.list_dir(st_name, parent)
        resolved_missing_dir = False

        # 上游兼容修复：MoviePilot v2.15.6 /api/v1/storage/list 对尚不存在的子目录（如未创建的 Season 1）
        # 因 StorageChain.list_files() 返回 None 触发 FastAPI 响应模型校验 HTTP 500。
        # 向上回溯父目录：若祖先目录正常可读且确实不含该子目录，则证实“存储健康但目标子目录尚未创建”。
        if not ok and _is_maybe_missing_dir_error(err):
            curr = parent
            missing_chain: list[str] = [parent]
            for _ in range(4):
                anc = posixpath.dirname(curr)
                if not anc or anc == curr or anc == "/":
                    break
                child_name = posixpath.basename(curr)
                anc_ok, anc_entries, anc_err = await self.list_dir(st_name, anc)
                if anc_ok:
                    child_exists = any(
                        (str(e.get("name") or "") == child_name)
                        or (posixpath.basename(normalize_file_path(e.get("path") or "")) == child_name)
                        for e in anc_entries
                    )
                    if child_exists:
                        # 子目录实际存在于父目录列表中，但其自身列目录报 500 -> 真实目录读取异常，保持 unhealthy
                        break
                    # 若命中的祖先本身也是空目录（如空的剧集根目录），再向上核验一层确认挂载点未离线（R31）
                    anc_verified = bool(anc_entries)
                    if not anc_verified:
                        gp = posixpath.dirname(anc)
                        if gp and gp != anc and gp != "/":
                            gp_ok, _, _ = await self.list_dir(st_name, gp)
                            anc_verified = gp_ok
                        else:
                            anc_verified = True
                    if anc_verified:
                        for miss_p in missing_chain:
                            self._dir_cache[(st_name, miss_p)] = (True, [], "")
                        ok, entries, err = True, [], ""
                        resolved_missing_dir = True
                    break
                if _is_maybe_missing_dir_error(anc_err):
                    missing_chain.append(anc)
                    curr = anc
                    continue
                break

        if not ok:
            return {
                "healthy": False,
                "exists": False,
                "size": 0,
                "mtime": None,
                "entry": None,
                "siblings": [],
                "error": err,
                "storage": st_name,
                "checked_dir": parent,
            }

        hit = None
        for entry in entries:
            e_path = normalize_file_path(entry.get("path") or "")
            e_name = str(entry.get("name") or "")
            if (e_path and e_path == norm) or (e_name and e_name == basename):
                hit = entry
                break

        # 若当前父目录返回空，再向上探查一级确认存储本身未掉线（R31）
        if hit is None and not entries and not resolved_missing_dir:
            grandparent = posixpath.dirname(parent)
            if grandparent and grandparent != parent:
                gp_ok, _, gp_err = await self.list_dir(st_name, grandparent)
                if not gp_ok:
                    return {
                        "healthy": False,
                        "exists": False,
                        "size": 0,
                        "mtime": None,
                        "entry": None,
                        "siblings": [],
                        "error": gp_err,
                        "storage": st_name,
                        "checked_dir": grandparent,
                    }

        mtime_dt = None
        if hit and hit.get("modify_time"):
            try:
                mtime_dt = datetime.fromtimestamp(float(hit["modify_time"]), tz=timezone.utc)
            except Exception:
                mtime_dt = None

        return {
            "healthy": True,
            "exists": hit is not None,
            "size": int(hit.get("size") or 0) if hit else 0,
            "mtime": mtime_dt,
            "entry": sanitize_fileitem(hit) if hit else None,
            "siblings": entries,
            "error": "",
            "storage": st_name,
            "checked_dir": parent,
        }

    async def find_subsequent_success(
        self,
        title: str,
        src_path: str,
        min_history_id: int,
        tmdb_id: int | None = None,
        seasons: str = "",
        episodes: str = "",
    ) -> dict[str, Any]:
        """有边界地查询同作品后续成功整理记录，并经存储核实目标真实落地（R14）。"""
        if not self.mp or not title or not hasattr(self.mp, "get_transfer_history_paginated"):
            return {}
        cache_key = title.strip()
        if cache_key not in self._success_history_cache:
            try:
                res = await self.mp.get_transfer_history_paginated(status=True, title=cache_key, page=1, count=50)
                self._success_history_cache[cache_key] = res.get("list", [])
            except Exception as exc:
                log.debug("查询后续成功历史异常 (%s): %s", cache_key, exc)
                self._success_history_cache[cache_key] = []

        norm_src = normalize_file_path(src_path)
        for rec in self._success_history_cache[cache_key]:
            rec_id = int(rec.get("id") or 0)
            if rec_id <= min_history_id:
                continue
            rec_src = normalize_file_path(rec.get("src") or (rec.get("src_fileitem") or {}).get("path") or "")
            same_src = bool(norm_src and rec_src == norm_src)
            same_ep = bool(
                tmdb_id
                and int(rec.get("tmdbid") or 0) == int(tmdb_id)
                and seasons
                and str(rec.get("seasons") or "") == seasons
                and episodes
                and str(rec.get("episodes") or "") == episodes
            )
            if not (same_src or same_ep):
                continue
            dest_p = normalize_file_path(rec.get("dest") or (rec.get("dest_fileitem") or {}).get("path") or "")
            dest_st = str(rec.get("dest_storage") or (rec.get("dest_fileitem") or {}).get("storage") or "local")
            if dest_p:
                dest_probe = await self.probe_file(dest_st, dest_p)
                if dest_probe["healthy"] and dest_probe["exists"] and dest_probe["size"] > MIN_QUALIFIED_VIDEO_BYTES:
                    return {
                        "verified": True,
                        "history_id": rec_id,
                        "dest_path": dest_p,
                        "dest_storage": dest_st,
                        "dest_size": dest_probe["size"],
                        "date": str(rec.get("date") or ""),
                    }
        return {}

    async def find_subsequent_failure(
        self,
        title: str,
        src_path: str,
        min_history_id: int,
        submitted_at: datetime | None = None,
    ) -> dict[str, Any]:
        """查询提交整理后 MP 新产生的同源文件失败记录（例如后台 worker 秒级报 copy 失败）。"""
        if not self.mp or not title or not hasattr(self.mp, "get_transfer_history_paginated"):
            return {}
        cache_key = title.strip()
        if cache_key not in self._failure_history_cache:
            try:
                res = await self.mp.get_transfer_history_paginated(status=False, title=cache_key, page=1, count=50)
                self._failure_history_cache[cache_key] = res.get("list", [])
            except Exception as exc:
                log.debug("查询后续失败历史异常 (%s): %s", cache_key, exc)
                self._failure_history_cache[cache_key] = []

        norm_src = normalize_file_path(src_path)
        sub_epoch: float | None = None
        if submitted_at is not None:
            sub_dt = submitted_at.replace(tzinfo=timezone.utc) if submitted_at.tzinfo is None else submitted_at
            sub_epoch = sub_dt.timestamp() - 5.0

        best: dict[str, Any] = {}
        for rec in self._failure_history_cache[cache_key]:
            rec_id = int(rec.get("id") or 0)
            rec_src = normalize_file_path(rec.get("src") or (rec.get("src_fileitem") or {}).get("path") or "")
            if not norm_src or rec_src != norm_src:
                continue
            is_newer_id = min_history_id > 0 and rec_id > min_history_id
            is_after_submit = False
            rec_date_str = str(rec.get("date") or "").strip()
            if not is_newer_id and sub_epoch is not None and rec_date_str:
                try:
                    local_tz = datetime.now().astimezone().tzinfo
                    parsed_dt = datetime.strptime(rec_date_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=local_tz)
                    is_after_submit = parsed_dt.timestamp() >= sub_epoch
                except Exception:
                    is_after_submit = False
            if not (is_newer_id or is_after_submit):
                continue
            if not best or rec_id > int(best.get("history_id") or 0):
                best = {
                    "history_id": rec_id,
                    "errmsg": extract_raw_error(rec) or "MoviePilot 整理失败",
                    "date": rec_date_str,
                }
        return best

    async def _list_cd2_dir(self, dir_path: str) -> tuple[bool, list[dict[str, Any]]]:
        norm = normalize_file_path(dir_path)
        if not norm or not self.archive_enabled:
            return False, []
        if norm in self._cd2_dir_cache:
            return self._cd2_dir_cache[norm]
        if self._cd2 is None:
            try:
                from app.clients.clouddrive2 import CloudDrive2Client
                self._cd2 = CloudDrive2Client()
                self._owns_cd2 = True
            except Exception as exc:
                log.debug("初始化 CloudDrive2Client 失败: %s", exc)
                self._cd2_ready = False
                return False, []
        try:
            rows = await self._cd2.list_files(norm)
            res = (True, rows if isinstance(rows, list) else [])
        except Exception as exc:
            log.debug("CD2 归档目录探测未命中 (%s): %s", norm, exc)
            res = (False, [])
        self._cd2_dir_cache[norm] = res
        return res

    async def _get_archive_work_index(self, arc_root: str, media_type: str) -> dict[str, Any]:
        idx_key = (arc_root, "movie" if media_type == "movie" else "tv")
        if idx_key in self._archive_index_cache:
            return self._archive_index_cache[idx_key]

        by_tmdb: dict[int, list[dict[str, Any]]] = {}
        by_title: dict[str, list[dict[str, Any]]] = {}
        ok_root, top_entries = await self._list_cd2_dir(arc_root)
        if not ok_root:
            empty_idx = {"by_tmdb": by_tmdb, "by_title": by_title}
            self._archive_index_cache[idx_key] = empty_idx
            return empty_idx

        top_dirs = [e for e in top_entries if e.get("isDirectory")]
        if media_type == "movie":
            type_dirs = [d for d in top_dirs if any(k in str(d.get("name") or "").lower() for k in ("电影", "动画电影", "movie"))]
            if not type_dirs:
                type_dirs = [d for d in top_dirs if not any(k in str(d.get("name") or "").lower() for k in ("电视剧", "剧集", "综艺", "tv"))]
        else:
            type_dirs = [
                d for d in top_dirs
                if any(k in str(d.get("name") or "").lower() for k in ("电视剧", "剧集", "动漫", "番剧", "综艺", "纪录片", "动画", "tv", "anime", "show"))
            ]

        work_dirs: list[dict[str, Any]] = []
        cat_dirs: list[str] = []
        for td in type_dirs:
            ok_td, children = await self._list_cd2_dir(str(td.get("path") or f"{arc_root}/{td.get('name')}"))
            if not ok_td:
                continue
            for ch in children:
                if not ch.get("isDirectory"):
                    continue
                cname = str(ch.get("name") or "")
                cpath = normalize_file_path(ch.get("path") or "")
                if _TMDB_TAG_RE.search(cname) or _YEAR_TAG_RE.search(cname):
                    work_dirs.append(ch)
                elif cpath:
                    cat_dirs.append(cpath)

        if cat_dirs:
            sem = asyncio.Semaphore(4)

            async def _fetch_cat(p: str) -> list[dict[str, Any]]:
                async with sem:
                    ok_c, rows = await self._list_cd2_dir(p)
                    return [r for r in rows if r.get("isDirectory")] if ok_c else []

            nested_lists = await asyncio.gather(*(_fetch_cat(p) for p in cat_dirs))
            for sub_list in nested_lists:
                work_dirs.extend(sub_list)

        seen_paths: set[str] = set()
        for wd in work_dirs:
            wpath = normalize_file_path(wd.get("path") or "")
            wname = str(wd.get("name") or "")
            if not wpath or wpath in seen_paths:
                continue
            seen_paths.add(wpath)
            m_tid = _TMDB_TAG_RE.search(wname)
            tid_val = int(m_tid.group(1)) if m_tid else None
            entry_info = {"name": wname, "path": wpath, "tmdb_id": tid_val}
            if tid_val:
                by_tmdb.setdefault(tid_val, []).append(entry_info)
            tkey = _norm_title_key(wname)
            if tkey:
                by_title.setdefault(tkey, []).append(entry_info)

        built = {"by_tmdb": by_tmdb, "by_title": by_title}
        self._archive_index_cache[idx_key] = built
        return built

    def _verify_archive_dir_videos(
        self,
        dir_path: str,
        entries: list[dict[str, Any]],
        *,
        media_type: str,
        season_number: int | None,
        episode_numbers: list[int],
        part: str | None,
        source_file_size: int,
    ) -> dict[str, Any]:
        min_bytes = max(
            MIN_QUALIFIED_VIDEO_BYTES,
            int(source_file_size * 0.25) if source_file_size > MIN_QUALIFIED_VIDEO_BYTES else MIN_QUALIFIED_VIDEO_BYTES,
        )
        videos = [
            e for e in entries
            if not e.get("isDirectory")
            and posixpath.splitext(str(e.get("name") or ""))[1].lower() in VIDEO_EXTENSIONS
            and int(e.get("size") or 0) >= min_bytes
        ]
        if not videos:
            return {}

        if media_type == "movie":
            best_v = max(videos, key=lambda x: int(x.get("size") or 0))
            return {
                "verified": True,
                "archive_path": normalize_file_path(best_v.get("path") or f"{dir_path}/{best_v.get('name')}"),
                "archive_dir": normalize_file_path(dir_path),
                "archive_size": int(best_v.get("size") or 0),
            }

        if season_number is None or not episode_numbers:
            return {}

        req_part = str(part or "").strip().casefold()
        covered: dict[int, dict[str, Any]] = {}
        for v in videos:
            vname = str(v.get("name") or "")
            e_snum, e_eps, e_part, _, _ = extract_season_and_episodes(vname, parent_path=dir_path)
            if e_snum is not None and int(e_snum) != int(season_number):
                continue
            v_part = str(e_part or "").strip().casefold()
            if req_part and v_part != req_part:
                continue
            if not req_part and v_part:
                # 源文件为完整单集时，不用分段残片充当整集完备证据
                continue
            for ep in e_eps:
                prev = covered.get(int(ep))
                if prev is None or int(v.get("size") or 0) > int(prev.get("size") or 0):
                    covered[int(ep)] = v

        needed = [int(ep) for ep in dict.fromkeys(episode_numbers)]
        if needed and all(ep in covered for ep in needed):
            primary = covered[needed[0]]
            total_sz = sum(int(covered[ep].get("size") or 0) for ep in needed)
            return {
                "verified": True,
                "archive_path": normalize_file_path(primary.get("path") or f"{dir_path}/{primary.get('name')}"),
                "archive_dir": normalize_file_path(dir_path),
                "archive_size": total_sz,
            }
        return {}

    async def probe_archived_target(
        self,
        *,
        media_type: str,
        title: str,
        tmdb_id: int | None,
        season_number: int | None,
        episode_numbers: list[int],
        part: str | None = None,
        source_file_size: int = 0,
        dest_hint_path: str = "",
    ) -> dict[str, Any]:
        """跨库核查 CD2 归档库（如 nas.finish）是否已存在同作品同季集的合格视频。"""
        if not self.archive_enabled:
            return {}
        if media_type != "movie" and (season_number is None or not episode_numbers):
            return {}
        if media_type == "movie" and not tmdb_id and not str(title or "").strip():
            return {}

        # 1. 快速路径：若已有 MP 目标路径提示，直接映射相对媒体子路径到归档库探测
        norm_hint = normalize_file_path(dest_hint_path)
        if norm_hint:
            hint_dir = posixpath.dirname(norm_hint) if posixpath.splitext(posixpath.basename(norm_hint))[1] else norm_hint
            m_sub = _LIBRARY_SUBPATH_RE.search(hint_dir)
            if m_sub:
                rel_sub = m_sub.group(1).lstrip("/")
                for arc_root in self._archive_roots:
                    cand_dir = normalize_file_path(f"{arc_root}/{rel_sub}")
                    # 若提供了 tmdb_id，确保映射目录无冲突的 tmdbid 标签
                    m_dir_tid = _TMDB_TAG_RE.search(cand_dir)
                    if tmdb_id and m_dir_tid and int(m_dir_tid.group(1)) != int(tmdb_id):
                        continue
                    ok_d, entries = await self._list_cd2_dir(cand_dir)
                    if ok_d and entries:
                        hit = self._verify_archive_dir_videos(
                            cand_dir,
                            entries,
                            media_type=media_type,
                            season_number=season_number,
                            episode_numbers=episode_numbers,
                            part=part,
                            source_file_size=source_file_size,
                        )
                        if hit.get("verified"):
                            return hit

        # 2. 索引回退路径：跨分类目录（如纪录片 vs 综艺）按 tmdb_id / 清洗剧名检索全部同名归档剧根
        norm_t = _norm_title_key(title)
        for arc_root in self._archive_roots:
            idx = await self._get_archive_work_index(arc_root, media_type)
            cand_works: list[dict[str, Any]] = []
            seen_w: set[str] = set()
            if tmdb_id and int(tmdb_id) > 0:
                for w in idx["by_tmdb"].get(int(tmdb_id), []):
                    if w["path"] not in seen_w:
                        seen_w.add(w["path"])
                        cand_works.append(w)
                if norm_t:
                    for w in idx["by_title"].get(norm_t, []):
                        if w["tmdb_id"] is None and w["path"] not in seen_w:
                            seen_w.add(w["path"])
                            cand_works.append(w)
            elif norm_t:
                for w in idx["by_title"].get(norm_t, []):
                    if w["path"] not in seen_w:
                        seen_w.add(w["path"])
                        cand_works.append(w)

            for w in cand_works:
                w_path = w["path"]
                ok_w, w_entries = await self._list_cd2_dir(w_path)
                if not ok_w or not w_entries:
                    continue
                if media_type == "movie":
                    hit = self._verify_archive_dir_videos(
                        w_path,
                        w_entries,
                        media_type="movie",
                        season_number=None,
                        episode_numbers=[],
                        part=None,
                        source_file_size=source_file_size,
                    )
                    if hit.get("verified"):
                        return hit
                else:
                    for sub in w_entries:
                        if not sub.get("isDirectory"):
                            continue
                        s_match = _match_season_dir_number(str(sub.get("name") or ""))
                        if s_match != int(season_number):
                            continue
                        s_dir = normalize_file_path(sub.get("path") or f"{w_path}/{sub.get('name')}")
                        ok_s, s_entries = await self._list_cd2_dir(s_dir)
                        if not ok_s or not s_entries:
                            continue
                        hit = self._verify_archive_dir_videos(
                            s_dir,
                            s_entries,
                            media_type=media_type,
                            season_number=season_number,
                            episode_numbers=episode_numbers,
                            part=part,
                            source_file_size=source_file_size,
                        )
                        if hit.get("verified"):
                            return hit
        return {}


async def _fetch_mp_baseline_anchor(mp_client: MoviePilotClient) -> tuple[bool, int, str, str, str]:
    """实时探测 MP 实例，获取当前最新失败历史高水位与版本信息。

    返回 (ok, max_history_id, baseline_date, mp_version, error_msg)。
    """
    try:
        page_data = await mp_client.get_transfer_history_paginated(status=False, page=1, count=1)
        records = page_data.get("list", [])
        max_id = 0
        b_date = ""
        if records and isinstance(records[0], dict):
            max_id = int(records[0].get("id") or 0)
            b_date = str(records[0].get("date") or "")
        mp_ver = ""
        if hasattr(mp_client, "get_system_version"):
            try:
                mp_ver = await mp_client.get_system_version()
            except Exception:
                mp_ver = ""
        return True, max_id, b_date, mp_ver, ""
    except Exception as exc:
        return False, 0, "", "", f"{type(exc).__name__}: {exc}"


async def get_or_create_baseline(
    db: AsyncSession,
    mp_client: MoviePilotClient | None = None,
) -> TransferRepairBaseline:
    """获取或初始化接管基线（R01, R29, R32）。

    安全不变量：
    - 严禁在未成功读取 MP 历史时将 baseline_history_id=0 静默固化为 active；
    - 无 mp_client 或 MP 探测失败时标记为 pending_confirm，阻止全库旧历史误导入。
    """
    res = await db.execute(select(TransferRepairBaseline).order_by(TransferRepairBaseline.id.asc()).limit(1))
    baseline = res.scalar_one_or_none()
    mp_origin = str(getattr(mp_client, "origin", "") or "").rstrip("/")

    if baseline:
        # 若已有基线处于 pending_confirm 且本次传入了有效 mp_client，尝试自动完成首次锚定
        if baseline.baseline_status == "pending_confirm" and mp_client is not None:
            ok, max_id, b_date, mp_ver, err = await _fetch_mp_baseline_anchor(mp_client)
            if ok:
                baseline.baseline_history_id = max_id
                baseline.last_scanned_history_id = max_id
                baseline.baseline_date = b_date
                baseline.mp_origin = mp_origin or baseline.mp_origin
                baseline.mp_version = mp_ver or baseline.mp_version
                baseline.baseline_status = "active"
                baseline.takeover_at = _utc_now()
                await db.commit()
                await db.refresh(baseline)
                log.info("媒体整理修复接管基线已完成锚定: ID=%d, date=%s", max_id, b_date)
        elif baseline.baseline_history_id == 0 and baseline.baseline_status == "active" and baseline.last_scanned_history_id > 0:
            # 检测到历史遗留的 0 基线缺陷，标记为待确认/需重设，避免继续拉取旧历史
            baseline.baseline_status = "reset_required"
            await db.commit()
            await db.refresh(baseline)
        elif mp_client and mp_origin and baseline.mp_origin and baseline.mp_origin != mp_origin:
            # R32: 检测到 MP 实例更换，必须重新确认接管基线
            baseline.baseline_status = "reset_required"
            await db.commit()
            await db.refresh(baseline)
        return baseline

    # 初次建立基线
    max_history_id = 0
    b_date = ""
    mp_ver = ""
    b_status = "pending_confirm"

    if mp_client is not None:
        ok, max_id, b_date, mp_ver, err = await _fetch_mp_baseline_anchor(mp_client)
        if ok:
            max_history_id = max_id
            b_status = "active"
        else:
            log.warning("初次建立接管基线读取 MP 历史失败，保持 pending_confirm 阻止导入旧历史: %s", err)

    baseline = TransferRepairBaseline(
        instance_id="default",
        mp_origin=mp_origin,
        mp_version=mp_ver,
        baseline_status=b_status,
        takeover_at=_utc_now(),
        baseline_history_id=max_history_id,
        baseline_date=b_date,
        last_scanned_history_id=max_history_id,
        is_enabled=True,
        auto_repair_enabled=False,
    )
    db.add(baseline)
    await db.commit()
    await db.refresh(baseline)
    log.info("已初始化媒体整理修复基线: status=%s, baseline_id=%d", b_status, max_history_id)
    return baseline


async def reset_baseline(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    clear_existing_items: bool = True,
    custom_baseline_id: int | None = None,
) -> dict[str, Any]:
    """重新锚定接管基线至 MP 当前最新失败 ID（或指定 ID），并可清理此前误导入的脏记录（方案 A）。"""
    ok, latest_id, b_date, mp_ver, err = await _fetch_mp_baseline_anchor(mp_client)
    if not ok:
        return {"ok": False, "message": f"无法连接 MoviePilot 锚定基线: {err}"}

    target_baseline_id = int(custom_baseline_id) if custom_baseline_id is not None else latest_id
    mp_origin = str(getattr(mp_client, "origin", "") or "").rstrip("/")

    res = await db.execute(select(TransferRepairBaseline).order_by(TransferRepairBaseline.id.asc()).limit(1))
    baseline = res.scalar_one_or_none()

    cleared_items = 0
    if clear_existing_items:
        cnt_res = await db.execute(select(func.count(TransferRepairItem.id)))
        cleared_items = int(cnt_res.scalar() or 0)
        await db.execute(delete(TransferRepairItem))

    now = _utc_now()
    if baseline is None:
        baseline = TransferRepairBaseline(
            instance_id="default",
            mp_origin=mp_origin,
            mp_version=mp_ver,
            baseline_status="active",
            takeover_at=now,
            baseline_history_id=target_baseline_id,
            baseline_date=b_date,
            last_scanned_history_id=target_baseline_id,
            last_scanned_at=now,
            last_scan_truncated=False,
            last_scan_summary_json="{}",
            is_enabled=True,
            auto_repair_enabled=False,
        )
        db.add(baseline)
    else:
        baseline.mp_origin = mp_origin or baseline.mp_origin
        baseline.mp_version = mp_ver or baseline.mp_version
        baseline.baseline_status = "active"
        baseline.takeover_at = now
        baseline.baseline_history_id = target_baseline_id
        baseline.baseline_date = b_date
        baseline.last_scanned_history_id = target_baseline_id
        baseline.last_scanned_at = now
        baseline.last_scan_truncated = False
        baseline.last_scan_summary_json = "{}"
        _save_scan_cursor(
            baseline,
            {
                "latest_checked_id": target_baseline_id,
                "pending_gaps": [],
                "seen_history_ids": [],
                "last_total": 0,
                "last_head_only": False,
            },
        )
        baseline.updated_at = now

    await db.commit()
    return {
        "ok": True,
        "baseline_history_id": target_baseline_id,
        "baseline_date": b_date,
        "mp_version": mp_ver,
        "cleared_items": cleared_items,
        "message": f"已重设接管基线至 #{target_baseline_id}（清理旧记录 {cleared_items} 条），后续仅接管此起点之后的新失败。",
    }


def _load_scan_cursor(baseline: TransferRepairBaseline) -> dict[str, Any]:
    """从 baseline.config_json 读取断点续扫双游标状态（兼容旧库无新增列迁移）。"""
    try:
        cfg = json.loads(baseline.config_json or "{}")
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    sc = cfg.get("scan_cursor")
    if not isinstance(sc, dict):
        sc = {}
    floor_base = int(baseline.baseline_history_id or 0)
    raw_gaps = sc.get("pending_gaps") or []
    gaps: list[dict[str, int]] = []
    for g in raw_gaps:
        if isinstance(g, dict):
            low_id = max(floor_base, int(g.get("low_id") or 0))
            high_id = int(g.get("high_id") or 0)
            above = max(0, int(g.get("above_count") or 0))
            if high_id > low_id:
                gaps.append({"low_id": low_id, "high_id": high_id, "above_count": above})
    seen_ids = [int(x) for x in (sc.get("seen_history_ids") or []) if int(x or 0) > floor_base]
    latest_checked = max(
        floor_base,
        int(baseline.last_scanned_history_id or 0),
        int(sc.get("latest_checked_id") or 0),
    )
    return {
        "latest_checked_id": latest_checked,
        "pending_gaps": gaps,
        "seen_history_ids": seen_ids,
        "last_total": int(sc.get("last_total") or 0),
        "last_head_only": bool(sc.get("last_head_only", False)),
    }


def _save_scan_cursor(baseline: TransferRepairBaseline, cursor: dict[str, Any]) -> None:
    """持久化断点续扫双游标（最新检查 ID + 较早记录回补区间与已见 ID 去重集）。"""
    try:
        cfg = json.loads(baseline.config_json or "{}")
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    floor_base = int(baseline.baseline_history_id or 0)
    seen = sorted({int(x) for x in cursor.get("seen_history_ids", []) if int(x or 0) > floor_base})[-2000:]
    gaps = [
        {
            "low_id": max(floor_base, int(g["low_id"])),
            "high_id": int(g["high_id"]),
            "above_count": max(0, int(g.get("above_count") or 0)),
        }
        for g in (cursor.get("pending_gaps") or [])
        if int(g.get("high_id") or 0) > max(floor_base, int(g.get("low_id") or 0))
    ]
    latest_checked = max(floor_base, int(cursor.get("latest_checked_id") or 0))
    cfg["scan_cursor"] = {
        "latest_checked_id": latest_checked,
        "backfill_active": bool(gaps),
        "backfill_cursor_id": int(gaps[-1]["high_id"]) if gaps else floor_base,
        "backfill_floor_id": int(gaps[-1]["low_id"]) if gaps else floor_base,
        "pending_gaps": gaps,
        "seen_history_ids": seen,
        "last_total": max(0, int(cursor.get("last_total") or 0)),
        "last_head_only": bool(cursor.get("last_head_only", False)),
    }
    baseline.config_json = json.dumps(cfg, ensure_ascii=False)


async def _load_active_rules(db: AsyncSession) -> list[dict[str, Any]]:
    rules_res = await db.execute(
        select(TransferRepairRule).where(TransferRepairRule.is_active == True)  # noqa: E712
    )
    return [
        {
            "id": r.id,
            "scope_kind": r.scope_kind,
            "scope_key": r.scope_key,
            "show_title": r.show_title,
            "media_type": r.media_type,
            "tmdb_id": r.tmdb_id,
            "season_number": r.season_number,
            "episode_offset": r.episode_offset,
        }
        for r in rules_res.scalars().all()
    ]


async def _diagnose_record_with_probe(
    rec: dict[str, Any],
    probe_cache: _StorageProbeCache,
    active_rules: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """结合 MP 远程存储探测、目标核验、伴随字幕与后续成功历史，输出完整诊断结果。"""
    src_fi = sanitize_fileitem(rec.get("src_fileitem"))
    dest_fi = sanitize_fileitem(rec.get("dest_fileitem"))
    src_path = normalize_file_path(
        rec.get("src") or src_fi.get("path") or rec.get("source_path") or rec.get("file_path") or rec.get("path") or ""
    )
    dest_path = normalize_file_path(rec.get("dest") or dest_fi.get("path") or "")
    src_storage = str(rec.get("src_storage") or src_fi.get("storage") or "local")
    dest_storage = str(rec.get("dest_storage") or dest_fi.get("storage") or src_storage)

    # 1. 核查源文件（严格走 MP storage/list，不再在 Windows 上用 os.path.exists）
    src_probe = await probe_cache.probe_file(src_storage, src_path)

    # 2. 若存在目标引用（dest / dest_fileitem），核查目标文件真实存在性与大小
    dest_probe = (
        await probe_cache.probe_file(dest_storage, dest_path)
        if dest_path
        else {"healthy": True, "exists": False, "size": 0, "mtime": None, "entry": None, "siblings": [], "error": ""}
    )

    storage_healthy = bool(src_probe["healthy"] and dest_probe["healthy"])
    storage_error = src_probe["error"] or dest_probe["error"]
    failed_storage = ""
    failed_dir = ""
    if not src_probe["healthy"]:
        failed_storage = str(src_probe.get("storage") or src_storage or "local")
        failed_dir = str(src_probe.get("checked_dir") or posixpath.dirname(src_path) or "/")
    elif not dest_probe["healthy"]:
        failed_storage = str(dest_probe.get("storage") or dest_storage or "local")
        failed_dir = str(dest_probe.get("checked_dir") or posixpath.dirname(dest_path) or "/")

    # 3. 源不存在或目标待查时，查一次有边界的后续成功历史（R14）
    subsequent_success: dict[str, Any] = {}
    if storage_healthy and (not src_probe["exists"] or not dest_probe["exists"]):
        rec_id = int(rec.get("id") or 0)
        mp_title = str(rec.get("title") or "").strip()
        mp_tmdbid = int(rec.get("tmdbid") or 0) or None
        subsequent_success = await probe_cache.find_subsequent_success(
            title=mp_title,
            src_path=src_path,
            min_history_id=rec_id,
            tmdb_id=mp_tmdbid,
            seasons=str(rec.get("seasons") or ""),
            episodes=str(rec.get("episodes") or ""),
        )

    # 4. 清点同目录伴随外挂字幕（零额外请求，直接复用 src_probe.siblings）
    subs = find_companion_subtitles(posixpath.basename(src_path), src_probe.get("siblings"))

    diag = diagnose_failure_record(
        rec,
        source_exists=bool(src_probe["exists"]),
        target_exists=bool(dest_probe["exists"]),
        target_file_size=int(dest_probe["size"] or 0),
        source_file_size=int(src_probe["size"] or 0),
        storage_healthy=storage_healthy,
        storage_error=storage_error,
        active_rules=active_rules,
        dest_dir_sample=posixpath.dirname(dest_path) if dest_path else None,
        subsequent_success=subsequent_success,
        companion_subtitles=subs,
        failed_storage=failed_storage,
        failed_dir=failed_dir,
    )

    # 5. 跨库归档核查：若源存储健康且尚未结案，核查 CD2 归档库（如 nas.finish）是否已完备入库
    if storage_healthy and diag["status"] != "resolved" and probe_cache.archive_enabled:
        arch_hit = await probe_cache.probe_archived_target(
            media_type=diag["media_type"],
            title=diag["title"],
            tmdb_id=diag["tmdb_id"],
            season_number=diag["season_number"],
            episode_numbers=diag["episode_numbers"],
            part=diag["part"],
            source_file_size=int(src_probe["size"] or 0),
            dest_hint_path=dest_path,
        )
        if arch_hit.get("verified"):
            diag = diagnose_failure_record(
                rec,
                source_exists=bool(src_probe["exists"]),
                target_exists=bool(dest_probe["exists"]),
                target_file_size=int(dest_probe["size"] or 0),
                source_file_size=int(src_probe["size"] or 0),
                storage_healthy=storage_healthy,
                storage_error=storage_error,
                active_rules=active_rules,
                dest_dir_sample=posixpath.dirname(dest_path) if dest_path else None,
                subsequent_success=subsequent_success,
                companion_subtitles=subs,
                failed_storage=failed_storage,
                failed_dir=failed_dir,
                archived_target=arch_hit,
            )

    # 6. copy 失败且原历史无 dest_fileitem 时，主动向 MP 只读解析预期目标路径并实盘核查
    #    防止“拷贝尾步报错但目标视频其实已完整落盘”被误挂为待修复，或残缺目标未被及时拦截
    can_probe_expected = (
        storage_healthy
        and bool(src_probe["exists"])
        and not dest_path
        and diag["status"] != "resolved"
        and diag["error_category"] == "copy_failed"
        and (
            (diag["media_type"] == "movie" and bool(diag["tmdb_id"] or diag["title"]))
            or (
                diag["media_type"] != "movie"
                and bool(diag["title"])
                and diag["season_number"] is not None
                and bool(diag["episode_numbers"])
            )
        )
    )
    if can_probe_expected:
        plan_obj = diag.get("plan_json") or {}
        exp_res = await probe_cache.resolve_expected_target_path(
            source_path=src_path,
            src_storage=src_storage,
            src_fileitem=src_probe.get("entry") or src_fi or None,
            media_type=diag["media_type"],
            title=diag["title"],
            tmdb_id=diag["tmdb_id"],
            season_number=diag["season_number"],
            episode_numbers=list(diag["episode_numbers"] or []),
            part=diag["part"],
            episode_offset=int(plan_obj.get("episode_offset") or 0),
            transfer_type=diag.get("mp_mode") or None,
        )
        exp_path = normalize_file_path(exp_res.get("target_path") or "")
        exp_storage = str(exp_res.get("target_storage") or dest_storage or src_storage)
        if exp_res.get("ok") and exp_path:
            exp_probe = await probe_cache.probe_file(exp_storage, exp_path)
            if exp_probe["healthy"] and exp_probe["exists"]:
                diag = diagnose_failure_record(
                    rec,
                    source_exists=bool(src_probe["exists"]),
                    target_exists=True,
                    target_file_size=int(exp_probe["size"] or 0),
                    source_file_size=int(src_probe["size"] or 0),
                    storage_healthy=True,
                    storage_error="",
                    active_rules=active_rules,
                    dest_dir_sample=posixpath.dirname(exp_path),
                    subsequent_success=subsequent_success,
                    companion_subtitles=subs,
                    failed_storage="",
                    failed_dir="",
                )
                diag["target_path"] = exp_path
                diag["dest_storage"] = exp_storage
                sp_ev = diag.get("evidence_json", {}).get("storage_probe")
                if isinstance(sp_ev, dict):
                    sp_ev["target_path"] = exp_path
                    sp_ev["expected_target_path"] = exp_path
                    sp_ev["expected_target_storage"] = exp_storage
                    sp_ev["expected_target_probed"] = True
                tv_ev = diag.get("target_verify_json")
                if isinstance(tv_ev, dict):
                    tv_ev["dest_path"] = exp_path
                    tv_ev["dest_storage"] = exp_storage
                pl_ev = diag.get("plan_json")
                if isinstance(pl_ev, dict):
                    pl_ev["target_path"] = exp_path
                    pl_ev["target_dir"] = posixpath.dirname(exp_path)
                    pl_ev["target_storage"] = exp_storage
            elif exp_probe["healthy"]:
                sp_ev = diag.get("evidence_json", {}).get("storage_probe")
                if isinstance(sp_ev, dict):
                    sp_ev["expected_target_path"] = exp_path
                    sp_ev["expected_target_storage"] = exp_storage
                    sp_ev["expected_target_probed"] = True

    return diag, src_probe


def _apply_diag_to_item(
    item: TransferRepairItem,
    diag: dict[str, Any],
    src_probe: dict[str, Any],
) -> None:
    """将最新诊断结论写入持久化修复项（保护项与进行中项不强行覆盖）。"""
    item.file_size = int(src_probe.get("size") or item.file_size or 0)
    if src_probe.get("mtime"):
        item.file_mtime = src_probe["mtime"]
    item.storage = diag["src_storage"]
    item.src_storage = diag["src_storage"]
    item.dest_storage = diag["dest_storage"]
    item.raw_error = diag["raw_error"] or item.raw_error
    item.error_category = diag["error_category"]
    item.main_block_reason = diag["main_block_reason"]
    item.failure_group_key = diag["failure_group_key"]
    item.mp_title = diag["mp_title"] or item.mp_title
    item.mp_seasons = diag["mp_seasons"] or item.mp_seasons
    item.mp_episodes = diag["mp_episodes"] or item.mp_episodes
    item.mp_mode = diag["mp_mode"] or item.mp_mode
    item.mp_date = diag["mp_date"] or item.mp_date
    if diag["src_fileitem"]:
        item.src_fileitem_json = json.dumps(diag["src_fileitem"], ensure_ascii=False)
    elif src_probe.get("entry"):
        item.src_fileitem_json = json.dumps(src_probe["entry"], ensure_ascii=False)
    if diag["dest_fileitem"]:
        item.dest_fileitem_json = json.dumps(diag["dest_fileitem"], ensure_ascii=False)
    item.title = diag["title"]
    item.media_type = diag["media_type"]
    item.tmdb_id = diag["tmdb_id"]
    item.season_number = diag["season_number"]
    item.episode_numbers_json = json.dumps(diag["episode_numbers"], ensure_ascii=False)
    item.part = diag["part"]
    item.is_special = diag["is_special"]
    item.special_type = diag["special_type"]
    item.target_storage = diag["dest_storage"] or diag["src_storage"]
    item.target_path = diag["target_path"] or item.target_path
    item.evidence_json = json.dumps(diag["evidence_json"], ensure_ascii=False)
    item.target_verify_json = json.dumps(diag["target_verify_json"], ensure_ascii=False)
    item.plan_json = json.dumps(diag["plan_json"], ensure_ascii=False)
    item.plan_hash = diag["plan_hash"]
    item.status = diag["status"]
    item.resolution_code = diag["resolution_code"]
    item.skip_reason = diag["skip_reason"]
    if diag["status"] == "resolved" and item.resolved_at is None:
        item.resolved_at = _utc_now()
    item.updated_at = _utc_now()


async def scan_new_failures(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    max_pages: int = 5,
    page_size: int = 50,
) -> dict[str, Any]:
    """增量扫描 MoviePilot 接管基线之后的新失败并执行真实存储核查与诊断（R01, R02, R29, R30, R32）。"""
    baseline = await get_or_create_baseline(db, mp_client)
    if not baseline.is_enabled:
        return {"status": "disabled", "message": "自动发现扫描已暂停"}

    if baseline.baseline_status != "active":
        return {
            "status": "baseline_required",
            "baseline_status": baseline.baseline_status,
            "baseline_history_id": baseline.baseline_history_id,
            "message": "接管范围待确认或基线需重设（防止误导入旧历史），请先点击「重设基线」确认起点。",
            "new_failures_found": 0,
            "new_items_created": 0,
            "pending_new": 0,
            "resolved_verified": 0,
            "skipped_source_missing": 0,
            "items_updated": 0,
        }

    # 更新 MP 版本信息
    if hasattr(mp_client, "get_system_version"):
        try:
            ver = await mp_client.get_system_version()
            if ver:
                baseline.mp_version = ver
        except Exception:
            pass

    active_rules = await _load_active_rules(db)
    probe_cache = _StorageProbeCache(mp_client)

    max_pages = max(1, int(max_pages or 5))
    page_size = max(1, int(page_size or 50))
    floor_base = int(baseline.baseline_history_id or 0)

    cursor = _load_scan_cursor(baseline)
    prev_latest_id = max(floor_base, int(cursor["latest_checked_id"] or 0))
    pending_gaps: list[dict[str, int]] = list(cursor["pending_gaps"])
    prev_last_total = int(cursor.get("last_total") or 0)

    # 构建跨重启历史 ID 去重集（合并 config_json 游标记录 + 数据库已建项关联的所有历史 ID）
    known_seen_ids: set[int] = set(cursor["seen_history_ids"])
    known_seen_ids.update((await db.scalars(select(DismissedRepairHistory.history_id).where(
        DismissedRepairHistory.origin == (baseline.mp_origin or baseline.instance_id),
        DismissedRepairHistory.history_id > floor_base,
    ))).all())
    existing_id_rows = (await db.execute(select(TransferRepairItem.mp_history_ids_json))).scalars().all()
    for raw_json in existing_id_rows:
        try:
            for hid in json.loads(raw_json or "[]"):
                if int(hid or 0) > floor_base:
                    known_seen_ids.add(int(hid))
        except Exception:
            pass

    head_new_failures: list[dict[str, Any]] = []
    backfill_new_failures: list[dict[str, Any]] = []
    fetched_pages: set[int] = set()
    scanned_total = 0
    scanned_pages = 0
    highest_seen_id = prev_latest_id
    cur_total = 0

    # 预算分配：若存在未扫完的回补区间，同时兼顾顶部新失败与旧页回补
    last_head_only = False
    if not pending_gaps:
        head_page_budget = max_pages
    elif max_pages >= 2:
        head_page_budget = max_pages - 1
    else:
        if cursor.get("last_head_only"):
            head_page_budget = 0
            last_head_only = False
        else:
            head_page_budget = 1
            last_head_only = True

    head_records_above_prev = 0
    head_min_id_above_prev: int | None = None
    head_reached_prev = (head_page_budget == 0)

    # ── 阶段 A：扫描顶部新到达失败记录（最新检查到哪条） ──
    for page in range(1, head_page_budget + 1):
        try:
            data = await mp_client.get_transfer_history_paginated(status=False, page=page, count=page_size)
        except Exception as exc:
            log.error("扫描 MP 失败历史异常 (page %d): %s", page, exc)
            return {"status": "error", "message": f"读取 MoviePilot 失败历史失败: {exc}"}

        fetched_pages.add(page)
        if page == 1:
            cur_total = int(data.get("total") or 0)

        records = data.get("list", [])
        if not records:
            head_reached_prev = True
            pending_gaps.clear()
            break

        scanned_pages += 1
        scanned_total += len(records)

        if page == 1:
            page1_ids = [int(r.get("id") or 0) for r in records if isinstance(r, dict)]
            first_page_max_id = max(page1_ids) if page1_ids else 0
            # R32: 若 MP 当前最大失败 ID 小于已记录基线 ID，判定 MP 重建库或换实例，暂停接管
            if first_page_max_id > 0 and floor_base > 0 and first_page_max_id < floor_base:
                baseline.baseline_status = "reset_required"
                await db.commit()
                return {
                    "status": "baseline_reset_required",
                    "baseline_status": "reset_required",
                    "message": (
                        f"检测到 MoviePilot 当前最新历史 ID (#{first_page_max_id}) 小于已存基线 "
                        f"(#{floor_base})，疑似更换实例或重建库；已暂停导入，请重新确认基线。"
                    ),
                    "new_failures_found": 0,
                    "new_items_created": 0,
                }

        reached_floor_on_page = False
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rec_id = int(rec.get("id") or 0)
            if rec_id <= 0:
                continue
            if rec_id > highest_seen_id:
                highest_seen_id = rec_id

            # R29/R30: 严格隔离基线及之前的旧历史
            if rec_id <= floor_base:
                head_reached_prev = True
                reached_floor_on_page = True
                continue

            if rec_id > prev_latest_id:
                head_records_above_prev += 1
                if head_min_id_above_prev is None or rec_id < head_min_id_above_prev:
                    head_min_id_above_prev = rec_id
                if rec_id not in known_seen_ids:
                    known_seen_ids.add(rec_id)
                    head_new_failures.append(rec)
            else:
                head_reached_prev = True
                if rec_id not in known_seen_ids:
                    known_seen_ids.add(rec_id)
                    backfill_new_failures.append(rec)

        if reached_floor_on_page:
            pending_gaps.clear()
            break
        if len(records) < page_size:
            head_reached_prev = True
            pending_gaps.clear()
            break
        if head_reached_prev:
            break

    # 根据阶段 A 发现的新增偏移更新既有回补区间，并在顶部未触达上次高水位时压入新回补缺口
    if head_page_budget > 0:
        if cur_total > 0 and prev_last_total > 0:
            net_shift = cur_total - prev_last_total
            shift = min(head_records_above_prev, net_shift) if head_reached_prev else net_shift
        else:
            shift = head_records_above_prev

        for g in pending_gaps:
            g["above_count"] = max(0, int(g.get("above_count") or 0) + shift)

        if not head_reached_prev and head_min_id_above_prev is not None and head_min_id_above_prev > prev_latest_id:
            pending_gaps.insert(
                0,
                {
                    "low_id": prev_latest_id,
                    "high_id": head_min_id_above_prev,
                    "above_count": head_records_above_prev,
                },
            )

    # ── 阶段 B：从上次中断位置继续回补未扫完的较早失败页 ──
    while scanned_pages < max_pages and pending_gaps:
        use_oldest = bool(cur_total > 0 and prev_last_total > 0)
        gap = pending_gaps[-1] if use_oldest else pending_gaps[0]
        target_page = (max(0, int(gap.get("above_count") or 0)) // page_size) + 1
        if cur_total > 0:
            max_valid_page = max(1, ((cur_total - 1) // page_size) + 1)
            target_page = min(target_page, max_valid_page)
        if target_page in fetched_pages:
            target_page += 1

        try:
            data = await mp_client.get_transfer_history_paginated(status=False, page=target_page, count=page_size)
        except Exception as exc:
            log.error("回补扫描 MP 失败历史异常 (page %d): %s", target_page, exc)
            break

        fetched_pages.add(target_page)
        if cur_total == 0 and int(data.get("total") or 0) > 0:
            cur_total = int(data.get("total") or 0)

        records = data.get("list", [])
        if not records:
            pending_gaps.remove(gap)
            break

        scanned_pages += 1
        scanned_total += len(records)

        page_valid_ids: list[int] = []
        reached_gap_floor = False
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rec_id = int(rec.get("id") or 0)
            if rec_id <= 0:
                continue
            page_valid_ids.append(rec_id)
            if rec_id > highest_seen_id:
                highest_seen_id = rec_id
            if rec_id <= floor_base:
                reached_gap_floor = True
                continue
            if rec_id <= int(gap["low_id"]):
                reached_gap_floor = True
            if rec_id not in known_seen_ids:
                known_seen_ids.add(rec_id)
                if rec_id > prev_latest_id:
                    head_new_failures.append(rec)
                else:
                    backfill_new_failures.append(rec)

        if not page_valid_ids:
            pending_gaps.remove(gap)
            break

        p_min = min(page_valid_ids)
        if p_min >= int(gap["high_id"]):
            # 页码因新增记录下移尚未越过 high_id，推进游标继续向下翻页
            if len(records) < page_size:
                pending_gaps.remove(gap)
            else:
                gap["above_count"] = target_page * page_size
        else:
            if reached_gap_floor or p_min <= int(gap["low_id"]) or len(records) < page_size:
                pending_gaps.remove(gap)
            else:
                gap["high_id"] = p_min
                gap["above_count"] = (target_page - 1) * page_size + len(records)

    all_discovered_failures = head_new_failures + backfill_new_failures
    # 按源文件归并并执行真实存储核查与诊断（按时间顺序从旧到新处理，确保最新错误覆盖旧错误）
    all_discovered_failures.sort(key=lambda r: int(r.get("id") or 0))

    created_count = 0
    updated_count = 0
    pending_new = 0
    resolved_verified = 0
    skipped_missing = 0
    recovered_env_count = 0
    touched_source_paths: set[str] = set()

    for rec in all_discovered_failures:
        rec_id = int(rec.get("id") or 0)
        src_path = normalize_file_path(
            rec.get("src")
            or (rec.get("src_fileitem") or {}).get("path")
            or rec.get("source_path")
            or rec.get("file_path")
            or rec.get("path")
            or ""
        )
        if not src_path:
            continue
        touched_source_paths.add(src_path)

        item_res = await db.execute(
            select(TransferRepairItem).where(TransferRepairItem.source_path == src_path)
        )
        item = item_res.scalar_one_or_none()

        # 已保护或正在提交/核验中的条目只追加历史 ID，并记录提交后新失败供核验器即时回流
        if item and (item.is_protected or item.status in ("submitted", "verifying")):
            existing_ids = json.loads(item.mp_history_ids_json or "[]")
            if rec_id not in existing_ids:
                prev_hid = int(item.latest_history_id or 0)
                existing_ids.append(rec_id)
                item.mp_history_ids_json = json.dumps(existing_ids, ensure_ascii=False)
                item.latest_history_id = max(prev_hid, rec_id)
                new_err = extract_raw_error(rec)
                item.raw_error = new_err or item.raw_error
                if item.status in ("submitted", "verifying") and rec_id > prev_hid:
                    ver_obj = json.loads(item.verification_json or "{}")
                    ver_obj["post_submit_failure"] = {
                        "history_id": rec_id,
                        "errmsg": new_err or "MoviePilot 整理失败",
                        "date": str(rec.get("date") or ""),
                    }
                    item.verification_json = json.dumps(ver_obj, ensure_ascii=False)
                item.updated_at = _utc_now()
                updated_count += 1
            continue

        # 已结案且未产生更新的失败事件，无需重复诊断
        if item and item.status == "resolved" and rec_id <= item.latest_history_id:
            continue

        diag, src_probe = await _diagnose_record_with_probe(rec, probe_cache, active_rules)

        if item:
            existing_ids = json.loads(item.mp_history_ids_json or "[]")
            if rec_id not in existing_ids:
                existing_ids.append(rec_id)
            item.mp_history_ids_json = json.dumps(existing_ids, ensure_ascii=False)
            item.latest_history_id = max(item.latest_history_id, rec_id)
            _apply_diag_to_item(item, diag, src_probe)
            updated_count += 1
        else:
            item = TransferRepairItem(
                source_path=src_path,
                file_basename=posixpath.basename(src_path),
                mp_history_ids_json=json.dumps([rec_id], ensure_ascii=False),
                latest_history_id=rec_id,
            )
            _apply_diag_to_item(item, diag, src_probe)
            db.add(item)
            created_count += 1
            if diag["status"] in PENDING_STATUSES:
                pending_new += 1
            elif diag["status"] == "resolved":
                resolved_verified += 1
            elif diag["status"] == "skipped":
                skipped_missing += 1

    # ── 阶段 C：对此前因存储格式异常/超时处于待核实 (waiting_environment) 的条目自动重读恢复 ──
    now_dt = _utc_now()
    env_rows = (
        await db.execute(
            select(TransferRepairItem)
            .where(
                TransferRepairItem.status == "waiting_environment",
                TransferRepairItem.is_protected == False,  # noqa: E712
                (TransferRepairItem.next_retry_at == None) | (TransferRepairItem.next_retry_at <= now_dt),  # noqa: E711
            )
            .order_by(TransferRepairItem.updated_at.asc())
            .limit(20)
        )
    ).scalars().all()

    for env_item in env_rows:
        if env_item.source_path in touched_source_paths:
            continue
        env_rec = {
            "id": env_item.latest_history_id,
            "src": env_item.source_path,
            "dest": env_item.target_path,
            "src_storage": env_item.src_storage or env_item.storage or "local",
            "dest_storage": env_item.dest_storage or env_item.target_storage or "",
            "src_fileitem": json.loads(env_item.src_fileitem_json or "{}") or None,
            "dest_fileitem": json.loads(env_item.dest_fileitem_json or "{}") or None,
            "title": env_item.mp_title or env_item.title,
            "type": "电影" if env_item.media_type == "movie" else "电视剧",
            "tmdbid": env_item.tmdb_id,
            "seasons": env_item.mp_seasons,
            "episodes": env_item.mp_episodes,
            "mode": env_item.mp_mode,
            "date": env_item.mp_date,
            "errmsg": env_item.raw_error,
        }
        diag, src_probe = await _diagnose_record_with_probe(env_rec, probe_cache, active_rules)
        prev_st = env_item.status
        _apply_diag_to_item(env_item, diag, src_probe)
        if diag["status"] != prev_st:
            recovered_env_count += 1
            updated_count += 1

    backfill_active = bool(pending_gaps)
    backfill_cursor_id = int(pending_gaps[-1]["high_id"]) if pending_gaps else floor_base
    backfill_floor_id = int(pending_gaps[-1]["low_id"]) if pending_gaps else floor_base
    backfill_status_text = (
        f"历史回补进行中（最新检查至 #{highest_seen_id}，较早记录回补至 #{backfill_cursor_id}，待回补至基线 #{backfill_floor_id}）"
        if backfill_active
        else f"历史回补已完成（最新检查至 #{highest_seen_id}）"
    )

    _save_scan_cursor(
        baseline,
        {
            "latest_checked_id": highest_seen_id,
            "pending_gaps": pending_gaps,
            "seen_history_ids": list(known_seen_ids),
            "last_total": cur_total or prev_last_total,
            "last_head_only": last_head_only,
        },
    )

    scan_summary = {
        "scanned_at": _utc_now().isoformat(),
        "scanned_pages": scanned_pages,
        "scanned_records": scanned_total,
        "truncated": backfill_active,
        "new_failures_found": len(all_discovered_failures),
        "new_head_failures_found": len(head_new_failures),
        "backfill_failures_found": len(backfill_new_failures),
        "latest_checked_id": highest_seen_id,
        "backfill_active": backfill_active,
        "backfill_cursor_id": backfill_cursor_id,
        "backfill_floor_id": backfill_floor_id,
        "pending_gaps_count": len(pending_gaps),
        "backfill_status_text": backfill_status_text,
        "new_items_created": created_count,
        "pending_new": pending_new,
        "resolved_verified": resolved_verified,
        "skipped_source_missing": skipped_missing,
        "items_updated": updated_count,
        "env_recovered": recovered_env_count,
    }
    baseline.last_scanned_history_id = highest_seen_id
    baseline.last_scanned_at = _utc_now()
    baseline.last_scan_truncated = backfill_active
    baseline.last_scan_summary_json = json.dumps(scan_summary, ensure_ascii=False)
    await db.commit()
    await probe_cache.close()

    return {
        "status": "success",
        "baseline_status": baseline.baseline_status,
        "baseline_history_id": baseline.baseline_history_id,
        **scan_summary,
    }


async def recheck_single_item(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item_id: str,
) -> dict[str, Any]:
    """对单条修复项执行只读重诊断（不触发整理，第 10.3 节）。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}
    if item.status in ("submitted", "verifying"):
        return {"ok": False, "message": "当前条目正在执行或核验中，请等待核验结果"}

    active_rules = await _load_active_rules(db)
    probe_cache = _StorageProbeCache(mp_client)

    rec = {
        "id": item.latest_history_id,
        "src": item.source_path,
        "dest": item.target_path,
        "src_storage": item.src_storage or item.storage or "local",
        "dest_storage": item.dest_storage or item.target_storage or "",
        "src_fileitem": json.loads(item.src_fileitem_json or "{}") or None,
        "dest_fileitem": json.loads(item.dest_fileitem_json or "{}") or None,
        "title": item.mp_title or item.title,
        "type": "电影" if item.media_type == "movie" else "电视剧",
        "tmdbid": item.tmdb_id,
        "seasons": item.mp_seasons,
        "episodes": item.mp_episodes,
        "mode": item.mp_mode,
        "date": item.mp_date,
        "errmsg": item.raw_error,
    }
    try:
        diag, src_probe = await _diagnose_record_with_probe(rec, probe_cache, active_rules)
    finally:
        await probe_cache.close()
    if not item.is_protected:
        _apply_diag_to_item(item, diag, src_probe)
    else:
        item.evidence_json = json.dumps(diag["evidence_json"], ensure_ascii=False)
        item.target_verify_json = json.dumps(diag["target_verify_json"], ensure_ascii=False)
        item.updated_at = _utc_now()
    await db.commit()
    return {
        "ok": True,
        "id": item.id,
        "status": item.status,
        "main_block_reason": item.main_block_reason,
        "plan_hash": item.plan_hash,
        "message": f"重诊断完成，当前状态：{item.status}",
    }


async def preview_repair_item(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item_id: str,
) -> dict[str, Any]:
    """实时刷新源 FileItem、匹配目标目录并调用 MoviePilot preview=true 验证计划一致性（R17, R18）。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}

    probe_cache = _StorageProbeCache(mp_client)
    try:
        src_storage = item.src_storage or item.storage or "local"
        src_probe = await probe_cache.probe_file(src_storage, item.source_path)
        if not src_probe["healthy"]:
            checked_dir = src_probe.get("checked_dir") or posixpath.dirname(normalize_file_path(item.source_path)) or "/"
            ev = json.loads(item.evidence_json or "{}")
            ev.setdefault("storage_probe", {}).update({
                "storage_healthy": False,
                "storage_error": src_probe["error"],
                "checked_storage": src_storage,
                "checked_dir": checked_dir,
            })
            item.evidence_json = json.dumps(ev, ensure_ascii=False)
            item.status = "waiting_environment"
            item.skip_reason = None
            item.main_block_reason = (
                f"待核实：预览前存储 [{src_storage}] 目录 [{checked_dir}] 读取异常 ({src_probe['error']})，"
                "保留修复项待恢复后重查"
            )
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": False, "message": item.main_block_reason}
        if not src_probe["exists"]:
            item.status = "skipped"
            item.skip_reason = "source_missing"
            item.main_block_reason = "预览前核实源文件已不存在，跳过修复"
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": False, "message": item.main_block_reason}

        fresh_fi = src_probe["entry"] or json.loads(item.src_fileitem_json or "{}")
        if fresh_fi:
            item.src_fileitem_json = json.dumps(fresh_fi, ensure_ascii=False)
        item.file_size = int(src_probe["size"] or item.file_size or 0)

        # 调用 MP target-path 匹配推荐目标配置（含目录级 scrape / library_*_folder 策略透传）
        plan = json.loads(item.plan_json or "{}")
        target_storage = item.target_storage or item.dest_storage or src_storage
        target_dir = ""
        transfer_type = item.mp_mode or None
        scrape_flag: bool | None = plan.get("scrape") if isinstance(plan.get("scrape"), bool) else None
        lib_type_folder: bool | None = (
            plan.get("library_type_folder") if isinstance(plan.get("library_type_folder"), bool) else None
        )
        lib_cat_folder: bool | None = (
            plan.get("library_category_folder") if isinstance(plan.get("library_category_folder"), bool) else None
        )
        if hasattr(mp_client, "get_manual_target_path"):
            tp_res = await mp_client.get_manual_target_path(fresh_fi or item.source_path, storage=src_storage)
            tp_data = tp_res.get("data") if isinstance(tp_res, dict) else None
            if isinstance(tp_data, dict):
                target_storage = tp_data.get("target_storage") or target_storage
                target_dir = tp_data.get("target_path") or ""
                transfer_type = tp_data.get("transfer_type") or transfer_type
                if isinstance(tp_data.get("scrape"), bool):
                    scrape_flag = tp_data["scrape"]
                if isinstance(tp_data.get("library_type_folder"), bool):
                    lib_type_folder = tp_data["library_type_folder"]
                if isinstance(tp_data.get("library_category_folder"), bool):
                    lib_cat_folder = tp_data["library_category_folder"]

        episodes = json.loads(item.episode_numbers_json or "[]")
        dest_risk = bool(plan.get("dest_cleanup_risk") or json.loads(item.dest_fileitem_json or "{}"))

        payload = build_mp_manual_transfer_payload(
            logid=item.latest_history_id,
            fileitem=fresh_fi,
            source_path=item.source_path,
            src_storage=src_storage,
            media_type=item.media_type,
            tmdb_id=item.tmdb_id,
            season_number=item.season_number,
            episode_numbers=episodes,
            part=item.part,
            episode_offset=int(plan.get("episode_offset") or 0),
            target_storage=target_storage,
            target_path=target_dir or None,
            transfer_type=transfer_type,
            scrape=scrape_flag,
            library_type_folder=lib_type_folder,
            library_category_folder=lib_cat_folder,
            preview=True,
            allow_logid=not dest_risk,
        )

        try:
            raw_preview = await mp_client.manual_transfer_v2(payload)
        except Exception as exc:
            return {"ok": False, "message": f"调用 MoviePilot 预览失败: {exc}"}

        parsed = parse_mp_preview_response(raw_preview, expected_source_path=item.source_path)
        preview_record = {
            "checked_at": _utc_now().isoformat(),
            "ok": parsed["ok"],
            "reason": parsed["reason"],
            "target_path": parsed["target_path"] or target_dir,
            "target_storage": target_storage,
            "transfer_type": transfer_type or "",
            "scrape": scrape_flag,
            "library_type_folder": lib_type_folder,
            "library_category_folder": lib_cat_folder,
            "items": parsed["items"][:5],
            "source_size_snapshot": item.file_size,
            "plan_hash": item.plan_hash,
        }
        item.preview_json = json.dumps(preview_record, ensure_ascii=False)
        if parsed["target_path"]:
            item.target_path = parsed["target_path"]
            item.target_storage = target_storage
            plan["target_path"] = parsed["target_path"]
            plan["target_storage"] = target_storage
            plan["transfer_type"] = transfer_type or ""
            if scrape_flag is not None:
                plan["scrape"] = scrape_flag
            if lib_type_folder is not None:
                plan["library_type_folder"] = lib_type_folder
            if lib_cat_folder is not None:
                plan["library_category_folder"] = lib_cat_folder
            item.plan_json = json.dumps(plan, ensure_ascii=False)
            item.plan_hash = calculate_plan_hash(plan)

        # 预览拿到明确目标视频路径后，顺手实盘核查目标是否已完备存在或残缺冲突
        resolved_by_preview = False
        conflict_by_preview = False
        preview_msg = parsed["reason"]
        if parsed["ok"] and _is_explicit_video_file_path(parsed["target_path"] or "", base_dir=target_dir):
            target_probe = await probe_cache.probe_file(target_storage, parsed["target_path"])
            if target_probe["healthy"] and target_probe["exists"]:
                t_size = int(target_probe["size"] or 0)
                t_ok, t_reason = is_qualified_target_video(
                    target_exists=True,
                    target_file_size=t_size,
                    source_file_size=int(item.file_size or 0),
                )
                ev = json.loads(item.evidence_json or "{}")
                ev.setdefault("storage_probe", {}).update({
                    "target_exists": True,
                    "target_file_size": t_size,
                    "target_path": parsed["target_path"],
                    "expected_target_path": parsed["target_path"],
                    "target_qualified": t_ok,
                    "target_check_reason": t_reason,
                })
                item.evidence_json = json.dumps(ev, ensure_ascii=False)
                item.target_verify_json = json.dumps(
                    {
                        "dest_path": parsed["target_path"],
                        "dest_storage": target_storage,
                        "target_exists": True,
                        "target_file_size": t_size,
                        "source_file_size": int(item.file_size or 0),
                        "qualified": t_ok,
                        "archived_verified": False,
                        "reason": t_reason,
                    },
                    ensure_ascii=False,
                )
                if t_ok:
                    resolved_by_preview = True
                    item.status = "resolved"
                    item.resolution_code = "already_present_verified"
                    if item.resolved_at is None:
                        item.resolved_at = _utc_now()
                    item.main_block_reason = f"{t_reason}，无需重复整理；MediaFlow 已核实结案（保留 MP 原历史与源文件）"
                    preview_record["target_already_present"] = True
                    preview_record["reason"] = item.main_block_reason
                    item.preview_json = json.dumps(preview_record, ensure_ascii=False)
                    preview_msg = item.main_block_reason
                else:
                    conflict_by_preview = True
                    item.status = "conflict"
                    item.main_block_reason = f"预览发现目标同名文件核验未通过（{t_reason}），禁止自动覆盖；请人工对比处理"
                    preview_record["ok"] = False
                    preview_record["reason"] = item.main_block_reason
                    item.preview_json = json.dumps(preview_record, ensure_ascii=False)
                    preview_msg = item.main_block_reason

        item.updated_at = _utc_now()
        await db.commit()

        return {
            "ok": False if conflict_by_preview else parsed["ok"],
            "resolved": resolved_by_preview,
            "status": item.status,
            "preview": preview_record,
            "plan_hash": item.plan_hash,
            "message": preview_msg,
        }
    finally:
        await probe_cache.close()


async def verify_repair_item(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item_id: str,
    *,
    probe_cache: _StorageProbeCache | None = None,
    defer_auto_scrape: bool = False,
) -> dict[str, Any]:
    """对已提交整理的项目执行真实落地核验（第 7.3 节：绝不以接口返回成功冒充落地成功）。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}

    if item.status == "resolved":
        return {"ok": True, "status": item.status, "message": item.main_block_reason,
                "verification": json.loads(item.verification_json or "{}")}
    if item.status not in ("submitted", "verifying"):
        return {"ok": False, "status": item.status, "message": "仅已提交的整理任务可以核验落地"}

    owns_cache = probe_cache is None
    probe_cache = probe_cache or _StorageProbeCache(mp_client)
    try:
        return await _verify_repair_item_impl(
            db,
            mp_client,
            item,
            probe_cache,
            defer_auto_scrape=defer_auto_scrape,
        )
    finally:
        if owns_cache:
            await probe_cache.close()


async def _verify_repair_item_impl(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item: TransferRepairItem,
    probe_cache: _StorageProbeCache,
    *,
    defer_auto_scrape: bool = False,
) -> dict[str, Any]:
    evidence = json.loads(item.evidence_json or "{}")
    preview = json.loads(item.preview_json or "{}")
    plan = json.loads(item.plan_json or "{}")
    ver = json.loads(item.verification_json or "{}")

    stages = {
        "submitted": True,
        "mp_history_matched": False,
        "target_landed": False,
        "subtitles_verified": not bool(evidence.get("companion_subtitles")),
        "mediaserver_confirmed": False,
        "checked_at": _utc_now().isoformat(),
    }

    # 1. 优先查询 MP 后续成功历史定位真实落地目标路径（兼容从 preview.items[].target 提取真实文件路径）
    preview_item_target = ""
    for pv_it in (preview.get("items") or []):
        if isinstance(pv_it, dict) and (pv_it.get("target") or pv_it.get("dest")):
            preview_item_target = str(pv_it.get("target") or pv_it.get("dest") or "")
            break
    raw_dest = item.target_path or preview_item_target or preview.get("target_path") or ""
    if preview_item_target and raw_dest and not posixpath.splitext(posixpath.basename(raw_dest))[1]:
        raw_dest = preview_item_target
    dest_path = normalize_file_path(raw_dest)
    dest_storage = item.target_storage or item.dest_storage or item.src_storage or "local"
    episodes_list = json.loads(item.episode_numbers_json or "[]")
    ep_detail_str = (
        format_episode_detail(episodes_list)
        if item.media_type != "movie" and episodes_list
        else str(plan.get("episode_detail") or "")
    )

    sub_ok = await probe_cache.find_subsequent_success(
        title=item.title or item.mp_title,
        src_path=item.source_path,
        min_history_id=max(0, int(item.latest_history_id or 0)),
        tmdb_id=item.tmdb_id,
        seasons=f"S{item.season_number:02d}" if item.season_number is not None else "",
        episodes=ep_detail_str,
    )
    if sub_ok.get("verified"):
        stages["mp_history_matched"] = True
        stages["target_landed"] = True
        dest_path = sub_ok["dest_path"]
        dest_storage = sub_ok["dest_storage"]
        ver["landed_size"] = sub_ok["dest_size"]
        ver["matched_history_id"] = sub_ok["history_id"]
    elif dest_path and posixpath.splitext(posixpath.basename(dest_path))[1]:
        # 2. 直接通过 MP storage/list 核验预期目标视频文件（排除目录路径）是否已真实落地
        dest_probe = await probe_cache.probe_file(dest_storage, dest_path)
        if not dest_probe["healthy"]:
            ver["stages"] = stages
            ver["note"] = f"核验存储暂时不可达: {dest_probe['error']}"
            item.verification_json = json.dumps(ver, ensure_ascii=False)
            item.status = "verifying"
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": False, "status": "verifying", "message": ver["note"]}
        entry_type = str((dest_probe.get("entry") or {}).get("type") or "file").lower()
        ver.pop("note", None)
        if dest_probe["exists"] and entry_type != "dir" and dest_probe["size"] > MIN_QUALIFIED_VIDEO_BYTES:
            stages["target_landed"] = True
            ver["landed_size"] = dest_probe["size"]

    # 2b. 若源库目标尚未落地，跨库核查 CD2 归档库（如 nas.finish）是否已存在同作品同季集完备视频
    if not stages["target_landed"] and probe_cache.archive_enabled:
        arch_hit = await probe_cache.probe_archived_target(
            media_type=item.media_type or "tv",
            title=item.title or item.mp_title or "",
            tmdb_id=item.tmdb_id,
            season_number=item.season_number,
            episode_numbers=episodes_list,
            part=item.part,
            source_file_size=int(item.file_size or 0),
            dest_hint_path=dest_path,
        )
        if arch_hit.get("verified"):
            stages["target_landed"] = True
            ver["stages"] = stages
            ver["archived_verified"] = True
            ver["archive_path"] = arch_hit["archive_path"]
            ver["dest_path"] = arch_hit["archive_path"]
            ver["landed_size"] = arch_hit["archive_size"]
            ver["in_mp_queue"] = False
            ver.pop("note", None)
            ver.pop("post_submit_failure", None)
            ver.pop("mp_task_state", None)
            item.verification_json = json.dumps(ver, ensure_ascii=False)
            item.target_path = arch_hit["archive_path"]
            item.status = "resolved"
            item.resolution_code = "already_archived_verified"
            item.resolved_at = _utc_now()
            item.main_block_reason = (
                f"已核实归档库存在合格剧集 ({arch_hit['archive_path']})，"
                "无需重复整理回源库，MediaFlow 已自动结案"
            )
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": True, "status": "resolved", "message": item.main_block_reason, "verification": ver}

    expected_subs = evidence.get("companion_subtitles") or []
    if stages["target_landed"] and expected_subs:
        dest_probe = await probe_cache.probe_file(dest_storage, dest_path)
        dest_name = posixpath.basename(dest_path)
        dest_stem = posixpath.splitext(dest_name)[0]
        source_stem = posixpath.splitext(posixpath.basename(normalize_file_path(item.source_path)))[0]
        landed = {entry["name"][len(dest_stem):].casefold() for entry in
                  find_companion_subtitles(dest_name, dest_probe.get("siblings"))}
        missing = [entry["name"] for entry in expected_subs
                   if entry["name"][len(source_stem):].casefold() not in landed]
        stages["subtitles_verified"] = not missing
        if missing:
            ver["subtitle_warning"] = "主视频已落地，伴随字幕待核对：" + "、".join(missing)
        else:
            ver.pop("subtitle_warning", None)

    ver["stages"] = stages
    ver["dest_path"] = dest_path
    item.verification_json = json.dumps(ver, ensure_ascii=False)

    if stages["target_landed"]:
        ver["in_mp_queue"] = False
        ver.pop("note", None)
        ver.pop("post_submit_failure", None)
        ver.pop("mp_task_state", None)
        item.verification_json = json.dumps(ver, ensure_ascii=False)
        item.target_path = dest_path or item.target_path
        item.target_storage = dest_storage
        item.status = "resolved"
        item.resolution_code = "repaired"
        item.resolved_at = _utc_now()
        item.main_block_reason = (
            ver.get("subtitle_warning")
            or f"已完成整理并经存储实查核验目标视频落地 ({ver.get('landed_size', 0)} B)"
        )
        item.updated_at = _utc_now()
        await db.commit()
        auto_scrape_info: dict[str, Any] | None = None
        if not defer_auto_scrape:
            auto_scrape_info = await _auto_scrape_resolved_items(
                db, mp_client, [item], probe_cache=probe_cache
            )
            ver = json.loads(item.verification_json or "{}")
        return {
            "ok": True,
            "status": "resolved",
            "message": item.main_block_reason,
            "verification": ver,
            "auto_scrape": auto_scrape_info,
        }

    # 目标尚未核实落地 -> 对照 MP 实时整理队列判断是在拷贝排队还是已脱离队列（防假死盲等）
    q_ok, q_tasks = await probe_cache.get_mp_queue_tasks()
    norm_src = normalize_file_path(item.source_path)
    matched_q = next(
        (t for t in q_tasks if normalize_file_path(t.get("source_path") or "") == norm_src),
        None,
    )
    in_mp_queue: bool | None = None
    mp_task_state = ""
    if q_ok:
        if matched_q:
            mp_task_state = str(matched_q.get("state") or "running").lower()
            in_mp_queue = mp_task_state not in ("failed", "cancelled", "canceled")
        else:
            in_mp_queue = False
    ver["mp_queue_checked"] = q_ok
    ver["in_mp_queue"] = in_mp_queue
    if mp_task_state:
        ver["mp_task_state"] = mp_task_state
    else:
        ver.pop("mp_task_state", None)
    item.verification_json = json.dumps(ver, ensure_ascii=False)

    submitted = item.submitted_at
    if submitted and submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)

    # 3. 若 MP 整理队列已无该任务，核查提交后 MP 是否写入了新的失败历史（如后台 worker 秒级报 copy 失败），即时退回待处理展现真实报错
    if q_ok and in_mp_queue is False:
        post_fail = ver.get("post_submit_failure") if isinstance(ver.get("post_submit_failure"), dict) else None
        if not post_fail:
            last_exec = json.loads(item.last_execution_json or "{}")
            pre_submit_hid = int(last_exec.get("pre_submit_history_id") or item.latest_history_id or 0)
            if pre_submit_hid > 0:
                found_fail = await probe_cache.find_subsequent_failure(
                    title=item.title or item.mp_title or "",
                    src_path=item.source_path,
                    min_history_id=pre_submit_hid,
                    submitted_at=submitted,
                )
                if found_fail:
                    post_fail = found_fail

        if post_fail:
            new_hid = int(post_fail.get("history_id") or 0)
            err_text = str(post_fail.get("errmsg") or item.raw_error or "MoviePilot 整理失败").strip()
            existing_ids = json.loads(item.mp_history_ids_json or "[]")
            if new_hid > 0 and new_hid not in existing_ids:
                existing_ids.append(new_hid)
                item.mp_history_ids_json = json.dumps(existing_ids, ensure_ascii=False)
            if new_hid > int(item.latest_history_id or 0):
                item.latest_history_id = new_hid
            item.raw_error = err_text
            item.error_category = classify_error_category(err_text)
            ver.pop("post_submit_failure", None)
            ver.pop("note", None)
            ver["last_post_submit_failure"] = post_fail
            item.verification_json = json.dumps(ver, ensure_ascii=False)

            baseline = await get_or_create_baseline(db, mp_client)
            budget = max(1, int(baseline.retry_budget or 3))
            item.retry_count = int(item.retry_count or 0) + 1
            if item.error_category == "target_exists":
                item.status = "conflict"
                item.main_block_reason = f"MoviePilot 整理执行失败（同名冲突）：{err_text}"
            elif item.retry_count >= budget:
                item.status = "exhausted"
                item.main_block_reason = f"MoviePilot 整理执行失败且已达重试上限 ({item.retry_count}/{budget})：{err_text}"
            else:
                delay_min = _RETRY_BACKOFF_MINUTES[min(item.retry_count - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
                item.status = "waiting_environment"
                item.next_retry_at = _utc_now() + timedelta(minutes=delay_min)
                item.main_block_reason = f"MoviePilot 整理执行失败（已从核验退回待处理）：{err_text}"
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": False, "status": item.status, "message": item.main_block_reason, "verification": ver}

    elapsed = (_utc_now() - submitted).total_seconds() if submitted else 0
    item.status = "verifying"
    if elapsed > 900 and not in_mp_queue:
        item.main_block_reason = "已提交超过 15 分钟仍未核实目标落地（结果待确认），队列已空闲，请人工核查、点核验落地或退回待处理，暂不自动重复提交"
    elif matched_q and mp_task_state in ("failed", "cancelled", "canceled"):
        item.main_block_reason = f"MoviePilot 队列标记该文件处理异常 ({mp_task_state}) 且目标未落地，可点「退回待处理」修正后重提"
    elif in_mp_queue:
        if mp_task_state == "running":
            item.main_block_reason = "MoviePilot 正在拷贝/整理该文件（队列运行中），完成后将自动核验结案"
        else:
            item.main_block_reason = "已在 MoviePilot 整理队列排队等待处理，完成后将自动核验结案"
    elif q_ok and elapsed >= 20:
        item.main_block_reason = "MoviePilot 整理队列已无此任务但目标尚未落地，可点「核验落地」复查或「退回待处理」重新整理"
    else:
        item.main_block_reason = "请求已提交 MoviePilot 整理队列，正在等待处理并核验目标文件真实落地"
    item.updated_at = _utc_now()
    await db.commit()
    return {"ok": False, "status": "verifying", "message": item.main_block_reason, "verification": ver}


def _parse_queue_season_num(raw_season: Any) -> int | None:
    if raw_season is None:
        return None
    if isinstance(raw_season, int):
        return raw_season
    return parse_mp_season_number(str(raw_season))


async def execute_repair_plans(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item_ids: list[str],
    skip_preview: bool = False,
    *,
    automatic: bool = False,
) -> dict[str, Any]:
    """两阶段执行整理计划：阶段 A 统一预检与全量预览 → 阶段 B 异步入队（background=true）与落地初检。

    关键防坑（MoviePilot v2.15.6 JobManager 机制）：
    当同作品同季已有任务在 MP 整理队列运行或排队时，若对同季另一集调用 `preview=true`，
    MP 会将该文件写入 `_job_view` 且因同季作业未空而无法在预览结束时移除，导致紧随其后的正式整理被静默丢弃。
    因此：1) 同一批次必须先完成全部条目的 `preview=true` 再统一投递异步整理；
    2) 若 MP 实时队列中同季已有在途作业，跳过会污染 `_job_view` 的远程预览，仅执行本地存储与参数核验后直接入队。
    """
    baseline = await get_or_create_baseline(db, mp_client)
    res = await db.execute(select(TransferRepairItem).where(TransferRepairItem.id.in_(item_ids)))
    fetched_map = {it.id: it for it in res.scalars().all()}
    items = [fetched_map[iid] for iid in item_ids if iid in fetched_map]

    results_map: dict[str, dict[str, Any]] = {}
    probe_cache = _StorageProbeCache(mp_client)
    target_cfg_cache: dict[tuple[str, str], dict[str, Any]] = {}

    q_ok, q_tasks = await probe_cache.get_mp_queue_tasks()
    queued_src_paths = {
        normalize_file_path(t.get("source_path") or "")
        for t in q_tasks
        if t.get("source_path")
    }
    busy_tmdb_seasons: set[tuple[int, int | None]] = set()
    busy_title_seasons: set[tuple[str, int | None]] = set()
    for qt in q_tasks:
        q_snum = _parse_queue_season_num(qt.get("season"))
        q_tid = qt.get("tmdb_id")
        if q_tid and str(q_tid).isdigit() and int(q_tid) > 0:
            busy_tmdb_seasons.add((int(q_tid), q_snum))
        q_title = str(qt.get("title") or "").strip()
        if q_title:
            busy_title_seasons.add((q_title, q_snum))

    staged: list[dict[str, Any]] = []
    locked_paths: list[str] = []

    try:
        # ── 阶段 A：前置门禁、目录探测与全量预览（此时尚未向 MP 投递任何本批次运行任务） ──
        for item in items:
            if item.is_protected:
                results_map[item.id] = {"id": item.id, "ok": False, "reason": "条目已被搁置保护，请先恢复待处理"}
                continue

            if item.status != "ready" and (automatic or item.status != "needs_confirmation"):
                results_map[item.id] = {"id": item.id, "ok": False, "reason": f"当前状态 [{item.status}] 不支持直接执行"}
                continue

            plan = json.loads(item.plan_json or "{}")
            if plan.get("dest_cleanup_risk") or json.loads(item.dest_fileitem_json or "{}"):
                item.status = "conflict"
                item.main_block_reason = "检测到旧目标引用 (dest_fileitem)，阻断自动执行以防隐式删除旧目标"
                item.updated_at = _utc_now()
                results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                continue

            norm_src = normalize_file_path(item.source_path)
            if norm_src in _ACTIVE_REPAIR_PATHS:
                results_map[item.id] = {"id": item.id, "ok": False, "reason": "同一源文件正在被其他任务操作（并发互斥保护）"}
                continue

            if q_ok and norm_src in queued_src_paths:
                item.status = "verifying"
                item.submitted_at = item.submitted_at or _utc_now()
                item.main_block_reason = "该文件已在 MoviePilot 整理队列中排队或处理，等待核验落地"
                item.updated_at = _utc_now()
                results_map[item.id] = {
                    "id": item.id,
                    "ok": True,
                    "status": "verifying",
                    "verified": False,
                    "message": item.main_block_reason,
                }
                continue

            _ACTIVE_REPAIR_PATHS.add(norm_src)
            locked_paths.append(norm_src)

            src_storage = item.src_storage or item.storage or "local"
            src_probe = await probe_cache.probe_file(src_storage, norm_src)
            if not src_probe["healthy"]:
                checked_dir = src_probe.get("checked_dir") or posixpath.dirname(norm_src) or "/"
                ev = json.loads(item.evidence_json or "{}")
                ev.setdefault("storage_probe", {}).update({
                    "storage_healthy": False,
                    "storage_error": src_probe["error"],
                    "checked_storage": src_storage,
                    "checked_dir": checked_dir,
                })
                item.evidence_json = json.dumps(ev, ensure_ascii=False)
                item.status = "waiting_environment"
                item.skip_reason = None
                item.main_block_reason = (
                    f"待核实：提交前存储 [{src_storage}] 目录 [{checked_dir}] 读取异常 ({src_probe['error']})，"
                    "保留修复项待恢复后重查"
                )
                item.updated_at = _utc_now()
                results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                continue

            if not src_probe["exists"]:
                item.status = "skipped"
                item.skip_reason = "source_missing"
                item.main_block_reason = "提交前复核发现源文件已不存在，计划失效并跳过"
                item.updated_at = _utc_now()
                results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                continue

            if item.file_size > 0 and src_probe["size"] > 0 and src_probe["size"] != item.file_size:
                item.file_size = src_probe["size"]
                item.status = "diagnosing"
                item.main_block_reason = "提交前检测到源文件体积变化（仍在写入或被替换），旧计划已失效，请重新诊断"
                item.updated_at = _utc_now()
                results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                continue

            fresh_fi = src_probe["entry"] or json.loads(item.src_fileitem_json or "{}")
            episodes = json.loads(item.episode_numbers_json or "[]")
            if item.media_type != "movie" and (item.season_number is None or (not episodes and not item.is_special)):
                item.status = "needs_confirmation"
                item.main_block_reason = "缺少明确的季号或集号参数，请先补充选择后再执行整理"
                item.updated_at = _utc_now()
                results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                continue

            # 提交前跨库核查归档库（如 nas.finish）：若该集已在归档库完备入库，直接结案免重复拷贝与 FUSE 脏缓存冲突
            if probe_cache.archive_enabled:
                arch_hit = await probe_cache.probe_archived_target(
                    media_type=item.media_type or "tv",
                    title=item.title or item.mp_title or "",
                    tmdb_id=item.tmdb_id,
                    season_number=item.season_number,
                    episode_numbers=episodes,
                    part=item.part,
                    source_file_size=int(src_probe["size"] or item.file_size or 0),
                    dest_hint_path=item.target_path or str(plan.get("target_path") or ""),
                )
                if arch_hit.get("verified"):
                    item.target_path = arch_hit["archive_path"]
                    item.status = "resolved"
                    item.resolution_code = "already_archived_verified"
                    item.resolved_at = _utc_now()
                    item.main_block_reason = (
                        f"提交前核实归档库已存在合格剧集 ({arch_hit['archive_path']})，"
                        "自动核实结案（免重复拷贝）"
                    )
                    item.updated_at = _utc_now()
                    results_map[item.id] = {
                        "id": item.id,
                        "ok": True,
                        "status": "resolved",
                        "verified": True,
                        "message": item.main_block_reason,
                    }
                    continue

            parent_dir = posixpath.dirname(norm_src) or "/"
            cfg_key = (src_storage, parent_dir)
            target_storage = item.target_storage or item.dest_storage or src_storage
            target_dir = plan.get("target_dir") or ""
            transfer_type = plan.get("transfer_type") or item.mp_mode or None
            scrape_flag: bool | None = plan.get("scrape") if isinstance(plan.get("scrape"), bool) else None
            lib_type_folder: bool | None = (
                plan.get("library_type_folder") if isinstance(plan.get("library_type_folder"), bool) else None
            )
            lib_cat_folder: bool | None = (
                plan.get("library_category_folder") if isinstance(plan.get("library_category_folder"), bool) else None
            )
            if hasattr(mp_client, "get_manual_target_path"):
                if cfg_key not in target_cfg_cache:
                    tp_res = await mp_client.get_manual_target_path(fresh_fi or norm_src, storage=src_storage)
                    tp_data = tp_res.get("data") if isinstance(tp_res, dict) else None
                    if isinstance(tp_data, dict):
                        target_cfg_cache[cfg_key] = {
                            "target_storage": str(tp_data.get("target_storage") or target_storage),
                            "target_path": str(tp_data.get("target_path") or target_dir),
                            "transfer_type": tp_data.get("transfer_type") or transfer_type,
                            "scrape": tp_data["scrape"] if isinstance(tp_data.get("scrape"), bool) else scrape_flag,
                            "library_type_folder": (
                                tp_data["library_type_folder"]
                                if isinstance(tp_data.get("library_type_folder"), bool)
                                else lib_type_folder
                            ),
                            "library_category_folder": (
                                tp_data["library_category_folder"]
                                if isinstance(tp_data.get("library_category_folder"), bool)
                                else lib_cat_folder
                            ),
                        }
                    else:
                        target_cfg_cache[cfg_key] = {
                            "target_storage": target_storage,
                            "target_path": target_dir,
                            "transfer_type": transfer_type,
                            "scrape": scrape_flag,
                            "library_type_folder": lib_type_folder,
                            "library_category_folder": lib_cat_folder,
                        }
                cached_cfg = target_cfg_cache[cfg_key]
                target_storage = cached_cfg["target_storage"]
                target_dir = cached_cfg["target_path"]
                transfer_type = cached_cfg["transfer_type"]
                scrape_flag = cached_cfg["scrape"]
                if transfer_type not in ("copy", "link", "softlink"):
                    transfer_type = "copy"
                lib_type_folder = cached_cfg["library_type_folder"]
                lib_cat_folder = cached_cfg["library_category_folder"]

            same_season_busy = bool(
                (item.tmdb_id and (int(item.tmdb_id), item.season_number) in busy_tmdb_seasons)
                or ((item.title or "").strip() and ((item.title or "").strip(), item.season_number) in busy_title_seasons)
            )

            if not skip_preview and not same_season_busy:
                preview_payload = build_mp_manual_transfer_payload(
                    logid=item.latest_history_id,
                    fileitem=fresh_fi,
                    source_path=norm_src,
                    src_storage=src_storage,
                    media_type=item.media_type,
                    tmdb_id=item.tmdb_id,
                    season_number=item.season_number,
                    episode_numbers=episodes,
                    part=item.part,
                    episode_offset=int(plan.get("episode_offset") or 0),
                    target_storage=target_storage,
                    target_path=target_dir or None,
                    transfer_type=transfer_type,
                    scrape=scrape_flag,
                    library_type_folder=lib_type_folder,
                    library_category_folder=lib_cat_folder,
                    preview=True,
                    background=False,
                    allow_logid=False,
                )
                try:
                    pv_raw = await mp_client.manual_transfer_v2(preview_payload)
                except Exception as exc:
                    item.retry_count += 1
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "reason": f"预览请求异常: {exc}"}
                    continue

                pv_parsed = parse_mp_preview_response(pv_raw, expected_source_path=norm_src)
                item.preview_json = json.dumps(
                    {
                        "checked_at": _utc_now().isoformat(),
                        "ok": pv_parsed["ok"],
                        "reason": pv_parsed["reason"],
                        "target_path": pv_parsed["target_path"] or target_dir,
                        "items": pv_parsed["items"][:5],
                    },
                    ensure_ascii=False,
                )
                if not pv_parsed["ok"]:
                    item.main_block_reason = f"执行前预览未通过: {pv_parsed['reason']}"
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "reason": item.main_block_reason}
                    continue
                if pv_parsed["target_path"]:
                    item.target_path = pv_parsed["target_path"]
                    item.target_storage = target_storage
            elif not skip_preview and same_season_busy:
                existing_pv = json.loads(item.preview_json or "{}")
                if not existing_pv.get("checked_at"):
                    item.preview_json = json.dumps(
                        {
                            "checked_at": _utc_now().isoformat(),
                            "ok": True,
                            "reason": "同季整理任务正在 MP 队列运行，跳过远程预览以防 JobManager 锁冲突，已通过本地存储与参数核验",
                            "target_path": item.target_path or target_dir,
                            "items": existing_pv.get("items") or [],
                        },
                        ensure_ascii=False,
                    )

            # 提交前核查明确目标文件路径：若目标已完备落盘则直接结案免重复拷贝，若残缺则转冲突保护
            check_target_path = normalize_file_path(item.target_path or "")
            if _is_explicit_video_file_path(check_target_path, base_dir=target_dir):
                pre_t_probe = await probe_cache.probe_file(target_storage, check_target_path)
                if pre_t_probe["healthy"] and pre_t_probe["exists"]:
                    t_size = int(pre_t_probe["size"] or 0)
                    src_size_val = int(src_probe["size"] or item.file_size or 0)
                    t_ok, t_reason = is_qualified_target_video(
                        target_exists=True,
                        target_file_size=t_size,
                        source_file_size=src_size_val,
                    )
                    item.target_verify_json = json.dumps(
                        {
                            "dest_path": check_target_path,
                            "dest_storage": target_storage,
                            "target_exists": True,
                            "target_file_size": t_size,
                            "source_file_size": src_size_val,
                            "qualified": t_ok,
                            "archived_verified": False,
                            "reason": t_reason,
                        },
                        ensure_ascii=False,
                    )
                    if t_ok:
                        item.status = "resolved"
                        item.resolution_code = "already_present_verified"
                        if item.resolved_at is None:
                            item.resolved_at = _utc_now()
                        item.main_block_reason = f"提交前核实{t_reason}，无需重复整理；MediaFlow 已核实结案"
                        item.updated_at = _utc_now()
                        results_map[item.id] = {
                            "id": item.id,
                            "ok": True,
                            "status": "resolved",
                            "verified": True,
                            "message": item.main_block_reason,
                        }
                        continue
                    item.status = "conflict"
                    item.main_block_reason = f"提交前检测到目标同名文件核验未通过（{t_reason}），禁止自动覆盖；请人工对比处理"
                    item.updated_at = _utc_now()
                    results_map[item.id] = {
                        "id": item.id,
                        "ok": False,
                        "status": "conflict",
                        "reason": item.main_block_reason,
                    }
                    continue

            staged.append({
                "item": item,
                "norm_src": norm_src,
                "src_storage": src_storage,
                "src_size": int(src_probe["size"] or item.file_size or 0),
                "fresh_fi": fresh_fi,
                "episodes": episodes,
                "plan": plan,
                "target_storage": target_storage,
                "target_dir": target_dir,
                "transfer_type": transfer_type,
                "scrape": scrape_flag,
                "library_type_folder": lib_type_folder,
                "library_category_folder": lib_cat_folder,
            })

        await db.commit()

        # ── 阶段 B：全部预览通过后，逐项异步投递至 MoviePilot 整理队列（background=true） ──
        submitted_items: list[TransferRepairItem] = []
        for entry in staged:
            item = entry["item"]
            norm_src = entry["norm_src"]
            plan = entry["plan"]
            target_dir = entry["target_dir"]
            idem_key = build_idempotency_key(
                source_path=norm_src,
                file_size=entry["src_size"],
                plan_hash=item.plan_hash or calculate_plan_hash(plan),
                target_path=item.target_path or target_dir,
            )
            exec_payload = build_mp_manual_transfer_payload(
                logid=item.latest_history_id,
                fileitem=entry["fresh_fi"],
                source_path=norm_src,
                src_storage=entry["src_storage"],
                media_type=item.media_type,
                tmdb_id=item.tmdb_id,
                season_number=item.season_number,
                episode_numbers=entry["episodes"],
                part=item.part,
                episode_offset=int(plan.get("episode_offset") or 0),
                target_storage=entry["target_storage"],
                target_path=target_dir or None,
                transfer_type=entry["transfer_type"] if entry["transfer_type"] in ("copy", "link", "softlink") else "copy",
                scrape=entry["scrape"],
                library_type_folder=entry["library_type_folder"],
                library_category_folder=entry["library_category_folder"],
                preview=False,
                background=True,
                allow_logid=False,
            )
            from app.models.automation import AutomationWork
            if automatic:
                control = await db.get(AutomationWork, "automation", populate_existing=True)
                if control and control.paused:
                    results_map[item.id] = {"id": item.id, "ok": False, "reason": "已暂停自动处理"}
                    continue
            pre_submit_hid = int(item.latest_history_id or 0)
            item.idempotency_key = idem_key
            item.status = "submitted"
            item.submitted_at = _utc_now()
            item.main_block_reason = "正在向 MoviePilot 整理队列提交任务..."
            ver_clean = json.loads(item.verification_json or "{}")
            ver_clean.pop("post_submit_failure", None)
            ver_clean.pop("note", None)
            item.verification_json = json.dumps(ver_clean, ensure_ascii=False)
            item.last_execution_json = json.dumps(
                {
                    "idempotency_key": idem_key,
                    "pre_submit_history_id": pre_submit_hid,
                    "submitted_at": item.submitted_at.isoformat(),
                    "payload": {k: v for k, v in exec_payload.items() if k != "fileitem"},
                },
                ensure_ascii=False,
            )
            await db.commit()

            try:
                mp_res = await mp_client.manual_transfer_v2(exec_payload)
                if not isinstance(mp_res, dict) or not isinstance(mp_res.get("success"), bool):
                    item.status = "verifying"
                    item.main_block_reason = "MoviePilot 未返回明确的提交回执，等待核验目标文件"
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "status": "verifying", "reason": item.main_block_reason}
                    continue
                if mp_res["success"] is False:
                    msg = str(mp_res.get("message") or "MoviePilot 拒绝了整理请求")
                    item.retry_count += 1
                    if item.retry_count >= baseline.retry_budget:
                        item.status = "exhausted"
                        item.main_block_reason = f"重试已达上限 ({baseline.retry_budget} 次): {msg}"
                    else:
                        delay_min = _RETRY_BACKOFF_MINUTES[min(item.retry_count - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
                        item.status = "waiting_environment"
                        item.next_retry_at = _utc_now() + timedelta(minutes=delay_min)
                        item.main_block_reason = f"提交失败（第 {item.retry_count}/{baseline.retry_budget} 次，{delay_min} 分钟后退避重试）: {msg}"
                    item.last_execution_json = json.dumps(
                        {
                            "idempotency_key": idem_key,
                            "submitted_at": item.submitted_at.isoformat() if item.submitted_at else None,
                            "response": mp_res if isinstance(mp_res, dict) else str(mp_res),
                        },
                        ensure_ascii=False,
                    )
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "reason": msg}
                    continue

                item.last_execution_json = json.dumps(
                    {
                        "idempotency_key": idem_key,
                        "pre_submit_history_id": pre_submit_hid,
                        "submitted_at": item.submitted_at.isoformat() if item.submitted_at else None,
                        "payload": {k: v for k, v in exec_payload.items() if k != "fileitem"},
                        "response": mp_res,
                    },
                    ensure_ascii=False,
                )
                item.status = "verifying"
                item.updated_at = _utc_now()
                await db.commit()
                submitted_items.append(item)
            except Exception as exc:
                if item.status == "submitted":
                    item.status = "verifying"
                    item.main_block_reason = f"提交阶段发生网络异常 ({exc})，已转入核验避免重复提交"
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "status": "verifying", "reason": item.main_block_reason}
                else:
                    item.retry_count += 1
                    item.updated_at = _utc_now()
                    results_map[item.id] = {"id": item.id, "ok": False, "reason": f"执行异常: {exc}"}

        # ── 阶段 C：共享一次探测缓存完成入队初检，并对本轮即刻落地的条目按目录去重自动补刮削 ──
        if submitted_items:
            verify_cache = _StorageProbeCache(mp_client)
            newly_resolved: list[TransferRepairItem] = []
            try:
                for item in submitted_items:
                    verify_res = await verify_repair_item(
                        db, mp_client, item.id, probe_cache=verify_cache, defer_auto_scrape=True
                    )
                    if verify_res.get("status") == "resolved":
                        newly_resolved.append(item)
                    results_map[item.id] = {
                        "id": item.id,
                        "ok": verify_res.get("status") in ("submitted", "verifying", "resolved"),
                        "status": verify_res.get("status", "verifying"),
                        "verified": bool(verify_res.get("ok")),
                        "reason": verify_res.get("message") if verify_res.get("status") not in ("submitted", "verifying", "resolved") else None,
                        "message": verify_res.get("message") or "已提交 MoviePilot 整理队列，进入目标落地核验",
                    }
                if newly_resolved:
                    await _auto_scrape_resolved_items(db, mp_client, newly_resolved, probe_cache=verify_cache)
            finally:
                await verify_cache.close()
    finally:
        await probe_cache.close()
        for p in locked_paths:
            _ACTIVE_REPAIR_PATHS.discard(p)

    await db.commit()
    ordered_results = [results_map[it.id] for it in items if it.id in results_map]
    return {"results": ordered_results, "total": len(items)}


async def get_repair_summary(
    db: AsyncSession,
    mp_client: MoviePilotClient | None = None,
) -> dict[str, Any]:
    """获取媒体整理修复仪表盘统计数据（第 9.1 节，严格按自然日区分‘今日修复/今日结案’）。"""
    baseline = await get_or_create_baseline(db, mp_client)

    mp_queue_tasks: list[dict[str, Any]] = []
    queue_status = "unconfigured"
    mp_version = baseline.mp_version or ""
    if mp_client:
        try:
            raw_q = await mp_client.get_transfer_queue()
            mp_queue_tasks = MoviePilotClient.flatten_transfer_queue(raw_q)
            queue_status = "ready"
        except Exception:
            queue_status = "unavailable"
        if not mp_version and hasattr(mp_client, "get_system_version"):
            try:
                mp_version = await mp_client.get_system_version()
                if mp_version:
                    baseline.mp_version = mp_version
                    await db.commit()
            except Exception:
                pass

    now_utc = _utc_now()
    today_start = _today_start_utc()
    cutoff_3d = now_utc - timedelta(days=3)
    cutoff_7d = now_utc - timedelta(days=7)
    cutoff_30d = now_utc - timedelta(days=30)

    status = TransferRepairItem.status
    code = TransferRepairItem.resolution_code
    when = func.coalesce(TransferRepairItem.resolved_at, TransferRepairItem.updated_at)
    res = await db.execute(
        select(
            status,
            code,
            func.count(),
            func.sum(case((when >= today_start, 1), else_=0)),
            func.sum(case((when >= cutoff_3d, 1), else_=0)),
            func.sum(case((when >= cutoff_7d, 1), else_=0)),
            func.sum(case((when >= cutoff_30d, 1), else_=0)),
        )
        .group_by(status, code)
    )
    counts = dict.fromkeys((
        "pending", "ready", "waiting_env", "needs_confirmation", "conflict", "executing",
        "resolved_today", "resolved_total", "resolved_3d", "resolved_7d", "resolved_30d",
        "already_present_verified", "already_archived_verified",
        "repaired_today", "skipped", "protected", "exhausted",
    ), 0)
    for st, res_code, total, today, cnt_3d, cnt_7d, cnt_30d in res:
        if st in PENDING_STATUSES or st == "exhausted":
            counts["pending"] += total
        if st in ("ready", "needs_confirmation", "conflict", "skipped", "protected", "exhausted"):
            counts[st] += total
        elif st == "waiting_environment":
            counts["waiting_env"] += total
        elif st in ("submitted", "verifying"):
            counts["executing"] += total
        elif st == "resolved":
            counts["resolved_total"] += total
            counts["resolved_today"] += int(today or 0)
            counts["resolved_3d"] += int(cnt_3d or 0)
            counts["resolved_7d"] += int(cnt_7d or 0)
            counts["resolved_30d"] += int(cnt_30d or 0)
            if res_code in ("already_present_verified", "superseded_by_success", "already_archived_verified"):
                counts["already_present_verified"] += int(today or 0)
            if res_code == "already_archived_verified":
                counts["already_archived_verified"] += int(today or 0)
            elif res_code == "repaired":
                counts["repaired_today"] += int(today or 0)

    cursor = _load_scan_cursor(baseline)
    pending_gaps = cursor["pending_gaps"]
    floor_base = int(baseline.baseline_history_id or 0)
    latest_checked_id = int(cursor["latest_checked_id"] or floor_base)
    backfill_active = bool(pending_gaps) or bool(baseline.last_scan_truncated)
    backfill_cursor_id = int(pending_gaps[-1]["high_id"]) if pending_gaps else floor_base
    backfill_floor_id = int(pending_gaps[-1]["low_id"]) if pending_gaps else floor_base
    last_scan_summary = json.loads(baseline.last_scan_summary_json or "{}")
    backfill_status_text = (
        f"历史回补进行中（最新检查至 #{latest_checked_id}，较早记录回补至 #{backfill_cursor_id}，待回补至基线 #{backfill_floor_id}）"
        if backfill_active
        else (
            f"历史回补已完成（最新检查至 #{latest_checked_id}）"
            if baseline.last_scanned_at
            else "尚未执行扫描"
        )
    )

    return {
        "baseline_status": baseline.baseline_status,
        "baseline_history_id": baseline.baseline_history_id,
        "baseline_date": baseline.baseline_date,
        "last_scanned_history_id": latest_checked_id,
        "backfill_active": backfill_active,
        "backfill_cursor_id": backfill_cursor_id,
        "backfill_floor_id": backfill_floor_id,
        "backfill_status_text": backfill_status_text,
        "mp_version": mp_version,
        "takeover_at": baseline.takeover_at.isoformat() if baseline.takeover_at else None,
        "last_scanned_at": baseline.last_scanned_at.isoformat() if baseline.last_scanned_at else None,
        "last_scan_truncated": backfill_active,
        "last_scan_summary": last_scan_summary,
        "is_enabled": baseline.is_enabled,
        "auto_repair_enabled": baseline.auto_repair_enabled,
        "max_concurrency": baseline.max_concurrency,
        "batch_quota": baseline.batch_quota,
        "retry_budget": baseline.retry_budget,
        "scan_interval_minutes": baseline.scan_interval_minutes,
        "mp_queue_status": queue_status,
        "mp_queue_count": len(mp_queue_tasks) if queue_status == "ready" else None,
        "mp_queue_tasks": mp_queue_tasks[:20],
        "counts": counts,
    }


async def get_repair_items(
    db: AsyncSession,
    tab: str = "pending",
    category: str | None = None,
    keyword: str | None = None,
    group_by: str = "work",
    limit: int = 100,
    offset: int = 0,
    days: int | None = None,
) -> dict[str, Any]:
    """查询媒体整理修复项列表，支持按标签页分流、已解决按近 N 天筛选与按作品/季/发布包或故障组聚合（第 9.2 节）。"""
    query = select(TransferRepairItem)
    resolved_when = func.coalesce(TransferRepairItem.resolved_at, TransferRepairItem.updated_at)
    effective_days = int(days) if (days is not None and int(days) > 0) else None

    if tab == "pending":
        query = query.where(TransferRepairItem.status.in_(list(PENDING_STATUSES) + ["exhausted"]))
    elif tab == "executing":
        query = query.where(TransferRepairItem.status.in_(["submitted", "verifying"]))
    elif tab == "resolved":
        query = query.where(TransferRepairItem.status == "resolved")
        if effective_days is not None:
            cutoff = _utc_now() - timedelta(days=effective_days)
            query = query.where(resolved_when >= cutoff)
    elif tab == "rules_records":
        query = query.where(TransferRepairItem.status.in_(["skipped", "protected"]))

    if category:
        query = query.where(TransferRepairItem.error_category == category)
    if keyword:
        query = query.where(
            (TransferRepairItem.title.ilike(f"%{keyword}%"))
            | (TransferRepairItem.mp_title.ilike(f"%{keyword}%"))
            | (TransferRepairItem.file_basename.ilike(f"%{keyword}%"))
        )

    total_res = await db.execute(select(func.count()).select_from(query.subquery()))
    total = int(total_res.scalar() or 0)

    if tab == "resolved":
        query = query.order_by(resolved_when.desc(), TransferRepairItem.latest_history_id.desc()).offset(offset).limit(limit)
    else:
        query = query.order_by(TransferRepairItem.latest_history_id.desc(), TransferRepairItem.updated_at.desc()).offset(offset).limit(limit)
    items = (await db.execute(query)).scalars().all()

    items_data: list[dict[str, Any]] = []
    for it in items:
        items_data.append({
            "id": it.id,
            "source_path": it.source_path,
            "file_basename": it.file_basename,
            "file_size": it.file_size,
            "src_storage": it.src_storage or it.storage or "local",
            "dest_storage": it.dest_storage or it.target_storage or "",
            "latest_history_id": it.latest_history_id,
            "history_ids": json.loads(it.mp_history_ids_json or "[]"),
            "mp_title": it.mp_title,
            "mp_seasons": it.mp_seasons,
            "mp_episodes": it.mp_episodes,
            "mp_mode": it.mp_mode,
            "mp_date": it.mp_date,
            "title": it.title,
            "media_type": it.media_type,
            "tmdb_id": it.tmdb_id,
            "season_number": it.season_number,
            "episode_numbers": json.loads(it.episode_numbers_json or "[]"),
            "part": it.part,
            "is_special": it.is_special,
            "special_type": it.special_type,
            "target_path": it.target_path,
            "status": it.status,
            "error_category": it.error_category,
            "main_block_reason": it.main_block_reason,
            "failure_group_key": it.failure_group_key,
            "raw_error": it.raw_error,
            "resolution_code": it.resolution_code,
            "skip_reason": it.skip_reason,
            "plan_hash": it.plan_hash,
            "plan": json.loads(it.plan_json or "{}"),
            "evidence": json.loads(it.evidence_json or "{}"),
            "target_verify": json.loads(it.target_verify_json or "{}"),
            "preview": json.loads(it.preview_json or "{}"),
            "verification": json.loads(it.verification_json or "{}"),
            "is_protected": it.is_protected,
            "retry_count": it.retry_count,
            "resolved_at": it.resolved_at.isoformat() if it.resolved_at else None,
            "updated_at": it.updated_at.isoformat() if it.updated_at else None,
        })

    # 构建分组聚合视图（默认按作品/季/发布包；可选按故障组）
    groups_map: dict[str, dict[str, Any]] = {}
    if group_by != "none":
        for d in items_data:
            if group_by == "failure":
                g_key = f"{d['error_category']}:{d['status']}:{d['src_storage']}"
                g_label = f"{d['error_category']} ({d['status']} · {d['src_storage']})"
            else:
                g_key = d["failure_group_key"] or f"{d['title'] or '未识别'}:S{d['season_number'] or 0}"
                season_s = f"S{int(d['season_number']):02d}" if d["season_number"] is not None else ("电影" if d["media_type"] == "movie" else "季待定")
                g_label = f"{d['title'] or d['mp_title'] or '未识别作品'} · {season_s}"

            if g_key not in groups_map:
                groups_map[g_key] = {
                    "group_key": g_key,
                    "label": g_label,
                    "title": d["title"] or d["mp_title"] or "未识别作品",
                    "tmdb_id": d["tmdb_id"],
                    "media_type": d["media_type"],
                    "season_number": d["season_number"],
                    "primary_status": d["status"],
                    "primary_reason": d["main_block_reason"],
                    "ready_count": 0,
                    "items": [],
                }
            g = groups_map[g_key]
            g["items"].append(d)
            if d["status"] == "ready":
                g["ready_count"] += 1

    return {
        "total": total,
        "days": effective_days,
        "items": items_data,
        "groups": list(groups_map.values()),
    }


async def update_item_plan_choice(
    db: AsyncSession,
    item_id: str,
    choice_data: dict[str, Any],
) -> dict[str, Any]:
    """用户补充一次选择并重新生成核验计划（第 9.4 节，支持同包/同目录规则持久化与复用）。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}

    title = str(choice_data.get("title") or item.title or "").strip()
    media_type = str(choice_data.get("media_type") or item.media_type or "tv")
    tmdb_id = choice_data.get("tmdb_id")
    if tmdb_id is not None and str(tmdb_id).strip():
        tmdb_id = int(tmdb_id)
    else:
        tmdb_id = item.tmdb_id

    if media_type == "movie":
        season_number = None
        episodes: list[int] = []
        part_str = None
        is_special = False
        special_type = None
    else:
        season_number = choice_data.get("season_number")
        if season_number is not None:
            season_number = int(season_number)
        episodes_in = choice_data.get("episode_numbers")
        if episodes_in is not None and isinstance(episodes_in, list):
            episodes = [int(e) for e in episodes_in]
        else:
            episodes = json.loads(item.episode_numbers_json or "[]")
        part_str = choice_data.get("part") if "part" in choice_data else item.part
        is_special = bool(choice_data.get("is_special", item.is_special))
        special_type = choice_data.get("special_type") or item.special_type

    episode_offset = int(choice_data.get("episode_offset") or 0)
    special_handling = str(choice_data.get("special_handling") or "standard")

    plan = json.loads(item.plan_json or "{}")
    if special_handling == "hold":
        item.status = "resolved"
        item.resolution_code = "user_disposition"
        item.resolved_at = _utc_now()
        item.main_block_reason = "用户选择保留源文件暂不整理（已结案，不计入自动修复成功）"
        plan["safe_to_execute"] = False
    else:
        safe_exec = bool(
            title
            and not plan.get("dest_cleanup_risk")
            and (media_type == "movie" or (season_number is not None and (episodes or is_special)))
        )
        plan.update({
            "title": title,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "season_number": season_number,
            "episode_numbers": episodes,
            "episode_detail": format_episode_detail(episodes) if media_type != "movie" else None,
            "part": part_str,
            "episode_offset": episode_offset,
            "is_special": is_special,
            "special_type": special_type,
            "special_handling": special_handling,
            "user_confirmed": True,
            "safe_to_execute": safe_exec,
            "updated_at": _utc_now().isoformat(),
        })
        if safe_exec:
            item.status = "ready"
            item.main_block_reason = f"用户已确认《{title}》参数，可生成预览并执行整理"
        else:
            item.status = "needs_confirmation"

    p_hash = calculate_plan_hash(plan)
    item.title = title
    item.media_type = media_type
    item.tmdb_id = tmdb_id
    item.season_number = season_number
    item.episode_numbers_json = json.dumps(episodes, ensure_ascii=False)
    item.part = part_str
    item.is_special = is_special
    item.special_type = special_type
    item.plan_json = json.dumps(plan, ensure_ascii=False)
    item.plan_hash = p_hash
    item.updated_at = _utc_now()

    remember_scope = choice_data.get("remember_scope")
    if remember_scope in ("this_package", "this_dir_template"):
        parent_dir = posixpath.dirname(item.source_path)
        scope_key = posixpath.basename(parent_dir) if remember_scope == "this_package" else parent_dir
        rule = TransferRepairRule(
            scope_kind=remember_scope,
            scope_key=scope_key,
            show_title=title,
            media_type=media_type,
            tmdb_id=tmdb_id,
            season_number=season_number if season_number is not None else 1,
            numbering_mode=str(choice_data.get("numbering_mode") or ("offset" if episode_offset else "standard")),
            episode_offset=episode_offset,
            special_handling=special_handling,
            note=f"由修复项 #{item.id[:8]} 确认保存",
        )
        db.add(rule)

    await db.commit()
    return {"ok": True, "plan_hash": p_hash, "status": item.status, "message": "选择已更新并生成计划"}


async def restore_repair_item(
    db: AsyncSession,
    mp_client: MoviePilotClient | None,
    item_id: str,
    *,
    probe_cache: _StorageProbeCache | None = None,
) -> dict[str, Any]:
    """将已保护/已跳过/重试耗尽或脱离 MP 整理队列的卡滞条目恢复至待处理（保留用户已填季集参数）。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}
    if item.status == "resolved":
        return {"ok": False, "status": "resolved", "message": "该条目已核实落地结案，无需恢复待处理"}

    owns_cache = probe_cache is None and mp_client is not None
    active_cache = probe_cache or (_StorageProbeCache(mp_client) if mp_client else None)
    try:
        if item.status in ("submitted", "verifying") and mp_client and active_cache:
            ver_res = await verify_repair_item(db, mp_client, item_id, probe_cache=active_cache)
            if ver_res.get("status") == "resolved":
                return {"ok": True, "status": "resolved", "message": ver_res.get("message") or "目标文件已落地核实，自动结案"}
            ver_data = ver_res.get("verification") or {}
            if ver_data.get("in_mp_queue") is True:
                return {
                    "ok": False,
                    "status": item.status,
                    "message": "该文件当前正在 MoviePilot 整理队列中排队或拷贝，请等待处理完成",
                }

        item.is_protected = False
        item.skip_reason = None
        item.retry_count = 0
        item.next_retry_at = None

        plan = json.loads(item.plan_json or "{}")
        episodes = json.loads(item.episode_numbers_json or "[]")
        has_valid_params = bool(
            item.title
            and not plan.get("dest_cleanup_risk")
            and (
                item.media_type == "movie"
                or (item.season_number is not None and (episodes or item.is_special))
            )
        )
        if has_valid_params:
            if item.media_type != "movie":
                plan["episode_detail"] = format_episode_detail(episodes)
            plan["season_number"] = item.season_number
            plan["episode_numbers"] = episodes
            plan["safe_to_execute"] = True
            plan["updated_at"] = _utc_now().isoformat()
            item.plan_json = json.dumps(plan, ensure_ascii=False)
            item.plan_hash = calculate_plan_hash(plan)
            item.status = "ready"
            ep_label = (
                "电影"
                if item.media_type == "movie"
                else f"S{int(item.season_number):02d}E" + "-E".join(f"{int(e):02d}" for e in episodes)
            )
            item.main_block_reason = f"已恢复《{item.title}》{ep_label} 至待处理就绪状态，可直接执行整理"
            item.updated_at = _utc_now()
            await db.commit()
            return {"ok": True, "id": item.id, "status": item.status, "message": item.main_block_reason}

        if mp_client:
            await db.commit()
            return await recheck_single_item(db, mp_client, item_id)

        item.status = "needs_confirmation"
        item.main_block_reason = "已解除搁置，请补充季集或作品信息后执行整理"
        item.updated_at = _utc_now()
        await db.commit()
        return {"ok": True, "id": item.id, "status": item.status, "message": item.main_block_reason}
    finally:
        if owns_cache and active_cache is not None:
            await active_cache.close()


async def restore_repair_items_batch(
    db: AsyncSession,
    mp_client: MoviePilotClient | None,
    *,
    item_ids: list[str] | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """批量恢复跳过/搁置记录或批量退回已脱离 MP 队列的卡滞核验项（共享单轮探测缓存）。"""
    target_ids: list[str] = []
    if item_ids:
        target_ids = [str(x) for x in item_ids if str(x).strip()]
    elif scope == "stalled_executing":
        rows = (
            await db.execute(
                select(TransferRepairItem.id)
                .where(TransferRepairItem.status.in_(["submitted", "verifying"]))
                .order_by(TransferRepairItem.updated_at.asc())
                .limit(100)
            )
        ).scalars().all()
        target_ids = list(rows)
    elif scope == "skipped_and_protected":
        rows = (
            await db.execute(
                select(TransferRepairItem.id)
                .where(TransferRepairItem.status.in_(["skipped", "protected"]))
                .order_by(TransferRepairItem.updated_at.desc())
                .limit(200)
            )
        ).scalars().all()
        target_ids = list(rows)

    if not target_ids:
        return {"ok": True, "total": 0, "restored": 0, "resolved": 0, "busy": 0, "message": "当前没有需要批量恢复的条目"}

    probe_cache = _StorageProbeCache(mp_client) if mp_client else None
    restored_cnt = 0
    resolved_cnt = 0
    busy_cnt = 0
    try:
        for iid in target_ids:
            r = await restore_repair_item(db, mp_client, iid, probe_cache=probe_cache)
            if r.get("status") == "resolved":
                resolved_cnt += 1
            elif r.get("ok"):
                restored_cnt += 1
            else:
                busy_cnt += 1
    finally:
        if probe_cache is not None:
            await probe_cache.close()

    parts = [f"恢复待处理 {restored_cnt} 项"]
    if resolved_cnt:
        parts.append(f"核实已入库自动结案 {resolved_cnt} 项")
    if busy_cnt:
        parts.append(f"队列运行中保留 {busy_cnt} 项")
    return {
        "ok": True,
        "total": len(target_ids),
        "restored": restored_cnt,
        "resolved": resolved_cnt,
        "busy": busy_cnt,
        "message": "批量处理完成：" + "，".join(parts),
    }


async def delete_repair_items_batch(
    db: AsyncSession,
    *,
    item_ids: list[str] | None = None,
    scope: str | None = None,
    days: int | None = None,
) -> dict[str, Any]:
    """批量删除跳过/搁置或已解决记录（仅清理 MediaFlow 本地台账，保留已见 MP 历史 ID 防下次扫描回灌）。"""
    allowed_skip_statuses = ["skipped", "protected"]
    cleaned_ids = list(dict.fromkeys(str(x).strip() for x in (item_ids or []) if str(x).strip()))
    effective_days = int(days) if (days is not None and int(days) > 0) else None
    is_resolved_scope = scope in ("resolved_selected", "resolved_all", "resolved_only")

    if scope == "resolved_selected":
        if not cleaned_ids:
            return {
                "ok": False,
                "deleted": 0,
                "ignored": 0,
                "skipped_deleted": 0,
                "protected_deleted": 0,
                "resolved_deleted": 0,
                "message": "请先勾选要删除的已解决记录",
            }
        rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.id.in_(cleaned_ids),
                    TransferRepairItem.status == "resolved",
                )
            )
        ).scalars().all()
        ignored_cnt = max(0, len(cleaned_ids) - len(rows))
    elif scope in ("resolved_all", "resolved_only"):
        stmt = select(TransferRepairItem).where(TransferRepairItem.status == "resolved")
        if effective_days is not None:
            cutoff = _utc_now() - timedelta(days=effective_days)
            resolved_when = func.coalesce(TransferRepairItem.resolved_at, TransferRepairItem.updated_at)
            stmt = stmt.where(resolved_when >= cutoff)
        rows = (await db.execute(stmt)).scalars().all()
        ignored_cnt = 0
    elif cleaned_ids:
        rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.id.in_(cleaned_ids),
                    TransferRepairItem.status.in_(allowed_skip_statuses),
                )
            )
        ).scalars().all()
        ignored_cnt = max(0, len(cleaned_ids) - len(rows))
    elif scope == "skipped_and_protected":
        rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.status.in_(allowed_skip_statuses)
                )
            )
        ).scalars().all()
        ignored_cnt = 0
    elif scope == "skipped_only":
        rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.status == "skipped"
                )
            )
        ).scalars().all()
        ignored_cnt = 0
    elif scope == "protected_only":
        rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.status == "protected"
                )
            )
        ).scalars().all()
        ignored_cnt = 0
    else:
        return {
            "ok": False,
            "deleted": 0,
            "ignored": 0,
            "skipped_deleted": 0,
            "protected_deleted": 0,
            "resolved_deleted": 0,
            "message": "请先勾选要删除的记录或指定清理范围",
        }

    if not rows:
        if is_resolved_scope:
            msg = (
                f"所选 {ignored_cnt} 条记录均不在已解决状态，未执行删除"
                if ignored_cnt > 0
                else (f"近 {effective_days} 天内没有可清除的已解决记录" if effective_days else "当前没有可清除的已解决记录")
            )
        else:
            msg = "当前没有可删除的跳过或搁置记录"
            if ignored_cnt > 0:
                msg = f"所选 {ignored_cnt} 条记录均不在跳过/搁置状态，未执行删除"
        return {
            "ok": True,
            "deleted": 0,
            "ignored": ignored_cnt,
            "skipped_deleted": 0,
            "protected_deleted": 0,
            "resolved_deleted": 0,
            "message": msg,
        }

    # 将被删记录关联的 MP 历史 ID 同步沉淀到基线 scan_cursor.seen_history_ids，避免下次扫描回灌旧失败
    deleted_ids: list[str] = []
    deleted_history_ids: set[int] = set()
    skipped_deleted = 0
    protected_deleted = 0
    resolved_deleted = 0
    for it in rows:
        deleted_ids.append(it.id)
        if it.status == "resolved":
            resolved_deleted += 1
        elif it.status == "protected" or it.is_protected:
            protected_deleted += 1
        else:
            skipped_deleted += 1
        if int(it.latest_history_id or 0) > 0:
            deleted_history_ids.add(int(it.latest_history_id))
        try:
            for hid in json.loads(it.mp_history_ids_json or "[]"):
                if int(hid or 0) > 0:
                    deleted_history_ids.add(int(hid))
        except Exception:
            pass

    baseline = (await db.execute(select(TransferRepairBaseline).limit(1))).scalar_one_or_none()
    if baseline is not None and deleted_history_ids:
        from sqlalchemy.dialects.sqlite import insert
        await db.execute(insert(DismissedRepairHistory).on_conflict_do_nothing(), [
            {"origin": baseline.mp_origin or baseline.instance_id, "history_id": hid}
            for hid in deleted_history_ids
        ])
        cursor = _load_scan_cursor(baseline)
        merged_seen = set(cursor.get("seen_history_ids") or []) | deleted_history_ids
        max_deleted_hid = max(deleted_history_ids)
        cursor["seen_history_ids"] = list(merged_seen)
        cursor["latest_checked_id"] = max(int(cursor.get("latest_checked_id") or 0), max_deleted_hid)
        _save_scan_cursor(baseline, cursor)
        baseline.last_scanned_history_id = max(int(baseline.last_scanned_history_id or 0), max_deleted_hid)
        baseline.updated_at = _utc_now()

    await db.execute(delete(TransferRepairItem).where(TransferRepairItem.id.in_(deleted_ids)))
    await db.commit()

    parts: list[str] = []
    if resolved_deleted:
        parts.append(f"近 {effective_days} 天已解决记录 {resolved_deleted} 条" if (is_resolved_scope and effective_days) else f"已解决记录 {resolved_deleted} 条")
    if skipped_deleted:
        parts.append(f"跳过记录 {skipped_deleted} 条")
    if protected_deleted:
        parts.append(f"搁置记录 {protected_deleted} 条")
    detail = "（" + "、".join(parts) + "）" if parts else ""
    extra = (
        f"，另有 {ignored_cnt} 条非目标状态项已自动忽略"
        if ignored_cnt
        else ""
    )
    return {
        "ok": True,
        "deleted": len(deleted_ids),
        "ignored": ignored_cnt,
        "skipped_deleted": skipped_deleted,
        "protected_deleted": protected_deleted,
        "resolved_deleted": resolved_deleted,
        "message": f"已清除 {len(deleted_ids)} 条本地记录{detail}{extra}（未触碰 MoviePilot 历史与媒体文件）",
    }


def _resolve_scrape_target(item: TransferRepairItem) -> tuple[str, str, str, str, str] | None:
    """解析已落地条目的补刮削目标（安全边界：季/作品专属目录用 dir，平铺分类目录严格降级为 file）。"""
    ver = json.loads(item.verification_json or "{}")
    preview = json.loads(item.preview_json or "{}")
    pv_target = ""
    for pv_it in (preview.get("items") or []):
        if isinstance(pv_it, dict) and (pv_it.get("target") or pv_it.get("dest")):
            pv_target = str(pv_it.get("target") or pv_it.get("dest") or "")
            break
    dest_file = normalize_file_path(ver.get("dest_path") or item.target_path or pv_target or "")
    storage = (item.target_storage or item.dest_storage or item.src_storage or "local").strip() or "local"
    if not dest_file or not posixpath.splitext(posixpath.basename(dest_file))[1]:
        return None

    parent_dir = posixpath.dirname(dest_file) or "/"
    dir_name = posixpath.basename(parent_dir.rstrip("/"))
    dir_lower = dir_name.lower()
    is_dedicated_dir = bool(
        dir_lower.startswith("season ")
        or dir_lower in ("specials", "sps")
        or "[tmdbid=" in parent_dir.lower()
        or (item.title and item.title.strip() in dir_name)
    )
    scrape_path = parent_dir if is_dedicated_dir else dest_file
    scrape_type = "dir" if is_dedicated_dir else "file"
    return storage, scrape_path, scrape_type, parent_dir, dest_file


def _inspect_dir_metadata(entries: list[dict[str, Any]], dest_file: str) -> tuple[int, int, bool]:
    """清点目录内 NFO/图片数量，并判断该视频的专属 NFO 与图片是否已齐全。"""
    dest_stem = posixpath.splitext(posixpath.basename(dest_file))[0].casefold()
    nfo_cnt = 0
    img_cnt = 0
    has_item_nfo = False
    has_item_img = False
    for e in entries:
        name = str(e.get("name") or "")
        lower = name.casefold()
        ext = posixpath.splitext(lower)[1]
        if ext == ".nfo":
            nfo_cnt += 1
            if lower == f"{dest_stem}.nfo" or lower == "movie.nfo":
                has_item_nfo = True
        elif ext in (".jpg", ".jpeg", ".png", ".webp"):
            img_cnt += 1
            stem = posixpath.splitext(lower)[0]
            if (
                stem == dest_stem
                or stem.startswith(f"{dest_stem}-")
                or stem.startswith(f"{dest_stem}.")
                or stem in ("poster", "fanart", "folder", "landscape", "backdrop")
            ):
                has_item_img = True
    return nfo_cnt, img_cnt, bool(has_item_nfo and has_item_img)


async def _auto_scrape_resolved_items(
    db: AsyncSession,
    mp_client: MoviePilotClient | None,
    items: list[TransferRepairItem],
    *,
    probe_cache: _StorageProbeCache | None = None,
    max_targets: int | None = None,
) -> dict[str, Any]:
    """对新落地结案条目按目标目录去重自动补刮削元数据（不阻塞结案、尊重目录 scrape=False 与归档库豁免）。"""
    summary = {"targets": 0, "scraped": 0, "already_complete": 0, "skipped": 0, "failed": 0}
    if not items:
        return summary

    # 按 (storage, scrape_path, scrape_type, parent_dir) 去重聚合，避免同季多集重复刮同一目录
    grouped: dict[tuple[str, str, str, str], list[tuple[TransferRepairItem, str]]] = {}
    dirty = False
    for it in items:
        if it.status != "resolved":
            continue
        ver = json.loads(it.verification_json or "{}")
        if it.resolution_code == "already_archived_verified":
            if ver.get("auto_scrape_status") != "skipped_archived":
                ver["auto_scrape_status"] = "skipped_archived"
                it.verification_json = json.dumps(ver, ensure_ascii=False)
                dirty = True
            summary["skipped"] += 1
            continue
        plan = json.loads(it.plan_json or "{}")
        if plan.get("scrape") is False:
            if ver.get("auto_scrape_status") != "skipped_by_config":
                ver["auto_scrape_status"] = "skipped_by_config"
                it.verification_json = json.dumps(ver, ensure_ascii=False)
                dirty = True
            summary["skipped"] += 1
            continue
        resolved_target = _resolve_scrape_target(it)
        if not resolved_target:
            summary["skipped"] += 1
            continue
        storage, scrape_path, scrape_type, parent_dir, dest_file = resolved_target
        grouped.setdefault((storage, scrape_path, scrape_type, parent_dir), []).append((it, dest_file))

    if not grouped:
        if dirty:
            await db.commit()
        return summary

    if not mp_client or not hasattr(mp_client, "scrape_media_path"):
        for group_entries in grouped.values():
            for it, _ in group_entries:
                ver = json.loads(it.verification_json or "{}")
                if not ver.get("auto_scrape_status"):
                    ver["auto_scrape_status"] = "unsupported"
                    it.verification_json = json.dumps(ver, ensure_ascii=False)
                    dirty = True
        if dirty:
            await db.commit()
        return summary

    owns_cache = probe_cache is None
    cache = probe_cache or _StorageProbeCache(mp_client)
    try:
        for (storage, scrape_path, scrape_type, parent_dir), group_entries in grouped.items():
            if max_targets is not None and summary["targets"] >= max_targets:
                break
            summary["targets"] += 1

            ok_pre, pre_entries, _ = await cache.list_dir(storage, parent_dir)
            if ok_pre:
                all_complete = True
                nfo_cnt = 0
                img_cnt = 0
                for _, d_file in group_entries:
                    n_c, i_c, item_ok = _inspect_dir_metadata(pre_entries, d_file)
                    nfo_cnt, img_cnt = n_c, i_c
                    if not item_ok:
                        all_complete = False
                if all_complete:
                    now_dt = _utc_now()
                    now_iso = now_dt.isoformat()
                    for it, _ in group_entries:
                        ver = json.loads(it.verification_json or "{}")
                        ver["scraped_at"] = ver.get("scraped_at") or now_iso
                        ver["scrape_path"] = scrape_path
                        ver["scrape_type"] = scrape_type
                        ver["nfo_count"] = nfo_cnt
                        ver["image_count"] = img_cnt
                        ver["auto_scraped"] = True
                        ver["auto_scrape_status"] = "already_complete"
                        ver.pop("auto_scrape_error", None)
                        it.verification_json = json.dumps(ver, ensure_ascii=False)
                        it.updated_at = now_dt
                        dirty = True
                    summary["already_complete"] += 1
                    continue

            try:
                mp_res = await mp_client.scrape_media_path(scrape_path, storage=storage, item_type=scrape_type)
            except Exception as exc:
                mp_res = {"success": False, "message": f"调用 MoviePilot 自动补刮削异常: {exc}"}

            now_dt = _utc_now()
            now_iso = now_dt.isoformat()
            if isinstance(mp_res, dict) and mp_res.get("success") is True:
                cache.invalidate_dir(storage, parent_dir)
                ok_post, post_entries, _ = await cache.list_dir(storage, parent_dir)
                nfo_cnt, img_cnt = (0, 0)
                if ok_post:
                    nfo_cnt, img_cnt, _ = _inspect_dir_metadata(post_entries, group_entries[0][1])
                for it, _ in group_entries:
                    ver = json.loads(it.verification_json or "{}")
                    ver["scraped_at"] = now_iso
                    ver["scrape_path"] = scrape_path
                    ver["scrape_type"] = scrape_type
                    ver["nfo_count"] = nfo_cnt
                    ver["image_count"] = img_cnt
                    ver["auto_scraped"] = True
                    ver["auto_scrape_status"] = "completed"
                    ver.pop("auto_scrape_error", None)
                    it.verification_json = json.dumps(ver, ensure_ascii=False)
                    it.updated_at = now_dt
                    dirty = True
                summary["scraped"] += 1
            else:
                reason = str((mp_res or {}).get("message") or "MoviePilot 返回补刮削失败")
                for it, _ in group_entries:
                    ver = json.loads(it.verification_json or "{}")
                    ver["scrape_path"] = scrape_path
                    ver["scrape_type"] = scrape_type
                    ver["auto_scrape_status"] = "failed"
                    ver["auto_scrape_attempts"] = int(ver.get("auto_scrape_attempts") or 0) + 1
                    ver["auto_scrape_error"] = reason
                    it.verification_json = json.dumps(ver, ensure_ascii=False)
                    it.updated_at = now_dt
                    dirty = True
                summary["failed"] += 1
    finally:
        if owns_cache:
            await cache.close()

    if dirty:
        await db.commit()
    return summary


async def scrape_repair_target(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    item_id: str,
) -> dict[str, Any]:
    """对已落地结案条目的所属季目录（或电影专属目录/单文件）调用 MP 原生补刮削并实盘清点 NFO/图片。"""
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        return {"ok": False, "message": "修复项不存在"}
    if item.resolution_code == "already_archived_verified":
        return {
            "ok": True,
            "already_archived": True,
            "message": "该条目已在归档库完备入库，无需通过 MoviePilot 源库重复补刮削",
        }

    resolved_target = _resolve_scrape_target(item)
    if not resolved_target:
        return {"ok": False, "message": "尚未记录有效的落地视频文件路径，请先完成整理落地核验"}
    storage, scrape_path, scrape_type, parent_dir, dest_file = resolved_target

    if not hasattr(mp_client, "scrape_media_path"):
        return {"ok": False, "message": "当前客户端不支持远程补刮削接口"}

    try:
        mp_res = await mp_client.scrape_media_path(scrape_path, storage=storage, item_type=scrape_type)
    except Exception as exc:
        return {"ok": False, "message": f"调用 MoviePilot 补刮削异常: {exc}"}

    if not isinstance(mp_res, dict) or mp_res.get("success") is not True:
        reason = str((mp_res or {}).get("message") or "MoviePilot 返回补刮削失败")
        return {"ok": False, "message": reason, "scrape_path": scrape_path}

    probe_cache = _StorageProbeCache(mp_client)
    try:
        ok_list, entries, _ = await probe_cache.list_dir(storage, parent_dir)
    finally:
        await probe_cache.close()
    nfo_cnt, img_cnt = (0, 0)
    if ok_list:
        nfo_cnt, img_cnt, _ = _inspect_dir_metadata(entries, dest_file)

    now_dt = _utc_now()
    now_iso = now_dt.isoformat()
    ver = json.loads(item.verification_json or "{}")
    ver["scraped_at"] = now_iso
    ver["scrape_path"] = scrape_path
    ver["scrape_type"] = scrape_type
    ver["nfo_count"] = nfo_cnt
    ver["image_count"] = img_cnt
    ver["auto_scrape_status"] = "completed"
    ver.pop("auto_scrape_error", None)
    item.verification_json = json.dumps(ver, ensure_ascii=False)
    item.updated_at = now_dt

    # 目录级补刮削同步刷新同季/同目录下其他已解决条目的刮削状态快照
    if scrape_type == "dir":
        peer_rows = (
            await db.execute(
                select(TransferRepairItem).where(
                    TransferRepairItem.status == "resolved",
                    TransferRepairItem.id != item.id,
                    TransferRepairItem.resolution_code != "already_archived_verified",
                )
            )
        ).scalars().all()
        for peer in peer_rows:
            p_target = _resolve_scrape_target(peer)
            if p_target and p_target[0] == storage and p_target[1] == scrape_path:
                p_ver = json.loads(peer.verification_json or "{}")
                p_ver["scraped_at"] = now_iso
                p_ver["scrape_path"] = scrape_path
                p_ver["scrape_type"] = scrape_type
                p_ver["nfo_count"] = nfo_cnt
                p_ver["image_count"] = img_cnt
                p_ver["auto_scrape_status"] = "completed"
                p_ver.pop("auto_scrape_error", None)
                peer.verification_json = json.dumps(p_ver, ensure_ascii=False)
                peer.updated_at = now_dt

    await db.commit()

    return {
        "ok": True,
        "scrape_path": scrape_path,
        "scrape_type": scrape_type,
        "nfo_count": nfo_cnt,
        "image_count": img_cnt,
        "message": f"已完成补刮削：{scrape_path}（实盘核实 NFO {nfo_cnt} 个、图片 {img_cnt} 张）",
    }


async def verify_inflight_items(
    db: AsyncSession,
    mp_client: MoviePilotClient,
    limit: int = 20,
) -> dict[str, Any]:
    """批量推进当前在途（submitted/verifying）条目的落地核验，并对新结案条目按目录去重自动补刮削。"""
    ver_res = await db.execute(
        select(TransferRepairItem.id)
        .where(TransferRepairItem.status.in_(["submitted", "verifying"]))
        .order_by(TransferRepairItem.updated_at, TransferRepairItem.id)
        .limit(max(1, min(int(limit or 20), 50)))
    )
    ids = [row[0] for row in ver_res.all()]
    if not ids:
        return {"verified": 0, "resolved": 0, "auto_scraped": 0, "executing_remaining": 0}

    probe_cache = _StorageProbeCache(mp_client)
    resolved_cnt = 0
    failed_back_cnt = 0
    newly_resolved_ids: list[str] = []
    auto_scrape_summary = {"targets": 0, "scraped": 0, "already_complete": 0, "skipped": 0, "failed": 0}
    try:
        for item_id in ids:
            r = await verify_repair_item(
                db, mp_client, item_id, probe_cache=probe_cache, defer_auto_scrape=True
            )
            if r.get("status") == "resolved":
                resolved_cnt += 1
                newly_resolved_ids.append(item_id)
            elif r.get("status") not in ("submitted", "verifying"):
                failed_back_cnt += 1

        if newly_resolved_ids:
            resolved_rows = (
                await db.execute(
                    select(TransferRepairItem).where(TransferRepairItem.id.in_(newly_resolved_ids))
                )
            ).scalars().all()
            auto_scrape_summary = await _auto_scrape_resolved_items(
                db, mp_client, resolved_rows, probe_cache=probe_cache
            )
    finally:
        await probe_cache.close()

    rem_res = await db.execute(
        select(func.count()).select_from(TransferRepairItem).where(
            TransferRepairItem.status.in_(["submitted", "verifying"])
        )
    )
    remaining = int(rem_res.scalar() or 0)
    return {
        "verified": len(ids),
        "resolved": resolved_cnt,
        "auto_scraped": int(auto_scrape_summary.get("scraped", 0)),
        "auto_scrape_summary": auto_scrape_summary,
        "returned_to_pending": failed_back_cnt,
        "executing_remaining": remaining,
    }


async def run_transfer_repair_tick(db: AsyncSession, mp_client: MoviePilotClient) -> dict[str, Any]:
    """后台调度器单次心跳：核验在途项并自动补刮削 → 近 24h 结案兜底补刮削 → 定时增量扫描 → 自动修复 ready 项。"""
    from app.models.automation import AutomationWork
    control = await db.get(AutomationWork, "automation")
    if control and control.paused:
        return {"verified": 0, "auto_scraped": 0, "scanned": False, "auto_executed": 0,
                "executing_remaining": 0, "paused": True}
    baseline = await get_or_create_baseline(db, mp_client)
    tick_info: dict[str, Any] = {
        "verified": 0,
        "auto_scraped": 0,
        "scanned": False,
        "auto_executed": 0,
        "executing_remaining": 0,
    }

    # 1. 恢复并核验所有 submitted / verifying 项（R19），新结案条目按目标目录去重自动补刮削
    ver_res = await db.execute(
        select(TransferRepairItem.id)
        .where(TransferRepairItem.status.in_(["submitted", "verifying"]))
        .order_by(TransferRepairItem.updated_at, TransferRepairItem.id)
        .limit(20)
    )
    probe_cache = _StorageProbeCache(mp_client)
    newly_resolved_ids: list[str] = []
    try:
        for (item_id,) in ver_res.all():
            r = await verify_repair_item(
                db, mp_client, item_id, probe_cache=probe_cache, defer_auto_scrape=True
            )
            tick_info["verified"] += 1
            if r.get("status") == "resolved":
                newly_resolved_ids.append(item_id)

        if newly_resolved_ids:
            resolved_rows = (
                await db.execute(
                    select(TransferRepairItem).where(TransferRepairItem.id.in_(newly_resolved_ids))
                )
            ).scalars().all()
            scrape_res = await _auto_scrape_resolved_items(
                db, mp_client, resolved_rows, probe_cache=probe_cache
            )
            tick_info["auto_scraped"] += int(scrape_res.get("scraped", 0))

        # 1b. 近 24 小时内结案但尚未补刮削（或曾失败且重试 < 2 次）的条目轻量自动补刮兜底（每轮最多 3 个目录）
        if hasattr(mp_client, "scrape_media_path"):
            recent_cutoff = _utc_now() - timedelta(hours=24)
            resolved_when = func.coalesce(TransferRepairItem.resolved_at, TransferRepairItem.updated_at)
            meta = case((func.json_valid(TransferRepairItem.verification_json) == 1,
                         TransferRepairItem.verification_json), else_="{}")
            status = func.coalesce(func.json_extract(meta, "$.auto_scrape_status"), "")
            attempts = func.coalesce(func.json_extract(meta, "$.auto_scrape_attempts"), 0)
            recent_rows = (
                await db.execute(
                    select(TransferRepairItem)
                    .where(
                        TransferRepairItem.status == "resolved",
                        TransferRepairItem.resolution_code.in_(
                            ["repaired", "already_present_verified", "superseded_by_success"]
                        ),
                        resolved_when >= recent_cutoff,
                        func.coalesce(func.json_extract(meta, "$.scraped_at"), "") == "",
                        status.notin_(("completed", "already_complete", "skipped_by_config", "skipped_archived", "unsupported")),
                        (status != "failed") | (attempts < 2),
                        (TransferRepairItem.verification_json.is_(None) | (func.json_valid(TransferRepairItem.verification_json) == 1)),
                    )
                    .order_by(resolved_when, TransferRepairItem.id)
                    .limit(30)
                )
            ).scalars().all()
            pending_scrape_rows = list(recent_rows)
            if pending_scrape_rows:
                fallback_scrape = await _auto_scrape_resolved_items(
                    db, mp_client, pending_scrape_rows, probe_cache=probe_cache, max_targets=3
                )
                tick_info["auto_scraped"] += int(fallback_scrape.get("scraped", 0))
    finally:
        await probe_cache.close()

    # 2. 达到扫描周期则执行增量扫描
    if baseline.is_enabled and baseline.baseline_status == "active":
        interval_sec = max(60, int(baseline.scan_interval_minutes or 10) * 60)
        due = (
            baseline.last_scanned_at is None
            or (_utc_now() - (baseline.last_scanned_at.replace(tzinfo=timezone.utc) if baseline.last_scanned_at.tzinfo is None else baseline.last_scanned_at)).total_seconds()
            >= interval_sec
        )
        if due:
            await scan_new_failures(db, mp_client)
            tick_info["scanned"] = True

    # 3. 若用户开启自动修复，按 batch_quota 执行高确定性 ready 项及到期退避重试项
    if baseline.auto_repair_enabled and baseline.baseline_status == "active":
        now = _utc_now()
        quota = max(1, min(int(baseline.batch_quota or 20), 20))
        ready_res = await db.execute(
            select(TransferRepairItem)
            .where(
                TransferRepairItem.is_protected == False,  # noqa: E712
                (
                    (TransferRepairItem.status == "ready")
                    | (
                        (TransferRepairItem.status == "waiting_environment")
                        & (TransferRepairItem.next_retry_at != None)  # noqa: E711
                        & (TransferRepairItem.next_retry_at <= now)
                        & (TransferRepairItem.retry_count < baseline.retry_budget)
                    )
                ),
            )
            .order_by(TransferRepairItem.updated_at, TransferRepairItem.id)
            .limit(quota)
        )
        ids = []
        for item in ready_res.scalars().all():
            if item.status == "waiting_environment":
                item.next_retry_at = now + timedelta(minutes=_RETRY_BACKOFF_MINUTES[0])
                await recheck_single_item(db, mp_client, item.id)
            if item.status == "ready":
                ids.append(item.id)
        if ids:
            exec_res = await execute_repair_plans(db, mp_client, ids, automatic=True)
            tick_info["auto_executed"] = sum(
                result.get("status") in ("verifying", "resolved") for result in exec_res["results"]
            )

    rem_res = await db.execute(
        select(func.count()).select_from(TransferRepairItem).where(
            TransferRepairItem.status.in_(["submitted", "verifying"])
        )
    )
    tick_info["executing_remaining"] = int(rem_res.scalar() or 0)
    return tick_info


async def transfer_repair_scheduler_loop(poll_seconds: int = 60) -> None:
    """挂入 FastAPI lifespan 的轻量后台调度循环，在途核验期间自动缩短至 15s 心跳。"""
    from app.config import get_settings
    from app.database import async_session

    await asyncio.sleep(15)
    while True:
        sleep_sec = poll_seconds
        try:
            settings = get_settings()
            if settings.mp_url and settings.mp_token:
                mp = MoviePilotClient()
                try:
                    async with async_session() as db:
                        info = await run_transfer_repair_tick(db, mp)
                        if info.get("executing_remaining", 0) > 0:
                            sleep_sec = min(poll_seconds, 15)
                finally:
                    await mp.close()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            log.warning("媒体整理修复后台调度心跳异常: %s", exc)
        await asyncio.sleep(sleep_sec)
