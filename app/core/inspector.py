"""初检引擎 — 扫描剧集目录并生成诊断结果。

工作流：
1. 通过 CD2 列出目标目录下的所有子目录（每个子目录视为一部剧）
2. 进入每部剧的子目录，识别 Season 文件夹
3. 对每个 Season 文件夹中的视频文件进行集号解析
4. 通过 TMDB/MoviePilot 获取该季官方总集数
5. 对比本地文件与官方数据，生成诊断状态

诊断状态：
- archive_ready:   齐全可归档（本地集数 ≥ 官方集数 且该季已完结 且无重复）
- review_needed:   需要人工复核（存在重复集、可疑文件等）
- download_needed: 缺集待补（该季已完结但本地缺少已播出集）
- airing:          连载中（该季尚未完结）
- unknown:         无法判断（无法匹配 TMDB 信息等）
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import posixpath
import time
import urllib.parse
import httpx
import re

BIZ_TZ = timezone(timedelta(hours=8))


def _classify_episode_air_time(air_date_str: str, now_biz: datetime) -> tuple[str, str, bool]:
    """区分已播、今日仅日期、今日具体未来时刻与未来日期（A03：不得仅因带时间字符串就算已播）。"""
    ad = str(air_date_str or "").strip()
    if not ad:
        return "undated", "", False
    try:
        ep_d = datetime.strptime(ad[:10], "%Y-%m-%d").date()
    except Exception:
        return "undated", "", False
    today_d = now_biz.date()
    iso_d = ep_d.isoformat()
    if ep_d < today_d:
        return "aired", iso_d, len(ad) > 10
    if ep_d > today_d:
        return "upcoming", iso_d, len(ad) > 10
    # 当天：无时刻时只能标记今日排播待确认；带具体时刻时必须与业务当前时刻比对
    if len(ad) <= 10:
        return "today_date_only", iso_d, False
    try:
        norm_ad = ad.replace(" ", "T")
        if norm_ad.endswith("Z"):
            norm_ad = norm_ad[:-1] + "+00:00"
        ep_dt = datetime.fromisoformat(norm_ad)
        if ep_dt.tzinfo is None:
            ep_dt = ep_dt.replace(tzinfo=BIZ_TZ)
        else:
            ep_dt = ep_dt.astimezone(BIZ_TZ)
        if ep_dt <= now_biz:
            return "aired", iso_d, True
        return "today_future_time", iso_d, True
    except Exception:
        return "today_date_only", iso_d, False
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from app.clients import douban_gateway
from app.clients.clouddrive2 import GrpcError
from app.core.directory_governance import (
    build_physical_dir_entry,
    classify_tmdb_directory_group,
    extract_dir_tmdb_id,
    normalize_dir_path,
    resolve_category_key,
    serialize_directory_group,
    sync_directory_groups_for_task,
)
from app.core.segments import (
    analyze_regular_segment_integrity,
    count_effective_segmented_units,
    diagnose_periods,
    diagnose_periods_structured,
    episode_segments,
    format_incomplete_segments_brief,
    segment_number,
)
from app.core.review_engine import generate_review_clean_plan
from app.core.episode_parser import (
    ParsedEpisode,
    build_emby_extra_filename,
    is_slot_eligible_derivative,
    is_video_file,
    parse_episode,
)
from app.core.identity_resolver import (
    analyze_season_release_signals,
    compute_episode_title_overlap,
    get_verified_metadata_snapshot,
    is_short_or_shared_title,
    normalize_title_token,
    resolve_active_season_mapping,
    save_verified_metadata_snapshot,
    translate_search_to_local_episodes,
)
from app.core.overflow_order import (
    investigate_overflow_episode_order,
    is_non_regular_tmdb_episode,
)

# 非正片判定正则（预告、片花、特辑、宣传片、花絮、Trailer、Teaser 等，杜绝污染正片总集数）
NON_REGULAR_EP_PATTERN = re.compile(
    r"(?:预告|片花|特辑|花絮|宣传|特番|番外|制作特辑|花絮篇|Trailer|Teaser|Preview|Making\s*of|Extra|Special)",
    re.IGNORECASE,
)


@dataclass
class SeasonDiagnosis:
    """单季诊断结果。"""

    show_name: str
    show_path: str
    season_number: int
    season_path: str

    # 本地数据
    local_files: list[ParsedEpisode] = field(default_factory=list)
    local_episode_count: int = 0
    recognized_episodes: list[int] = field(default_factory=list)
    duplicate_episodes: list[int] = field(default_factory=list)

    # 远程数据
    tmdb_id: str | None = None
    total_episodes: int | None = None
    season_finished: bool = False

    # 缺失集
    missing_episodes: list[int] = field(default_factory=list)

    # 诊断结论
    status: str = "unknown"  # archive_ready / review_needed / download_needed / airing / unknown
    status_detail: str = ""
    archive_target_path: str | None = None

    # 证据、冲突与跨条目映射详情
    evidence: dict[str, Any] = field(default_factory=dict)
    conflict: dict[str, Any] = field(default_factory=dict)
    mapping: dict[str, Any] = field(default_factory=dict)


@dataclass
class InspectionResult:
    """一次完整初检的结果。"""

    task_id: str
    source_path: str
    seasons: list[SeasonDiagnosis] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    # 汇总
    archive_ready_count: int = 0
    review_needed_count: int = 0
    download_needed_count: int = 0
    airing_count: int = 0
    archive_check_count: int = 0
    already_archived_count: int = 0
    discovered_show_dirs: int = 0
    skipped_empty_dirs: int = 0
    directory_groups: list[dict[str, Any]] = field(default_factory=list)
    root_read_failed: bool = False
    directory_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed_directories: list[dict[str, Any]] = field(default_factory=list)
    unscanned_directories: list[str] = field(default_factory=list)
    top_level_ledger: list[dict[str, Any]] = field(default_factory=list)
    physical_season_dir_count: int = 0
    total_file_count: int = 0
    video_file_count: int = 0

    def compute_summary(self) -> None:
        """根据 seasons 计算汇总统计。"""
        self.archive_ready_count = sum(1 for s in self.seasons if s.status in ("archive_ready", "period_ready"))
        self.review_needed_count = sum(1 for s in self.seasons if s.status in ("review_needed", "period_review", "identity_review"))
        self.download_needed_count = sum(1 for s in self.seasons if s.status in ("download_needed", "period_missing"))
        self.airing_count = sum(1 for s in self.seasons if s.status == "airing")
        self.archive_check_count = sum(s.status == "archive_check" for s in self.seasons)
        self.already_archived_count = sum(1 for s in self.seasons if s.status == "already_archived")


_TRANSIENT_RETRY_COOLDOWN_SEC = 2.0
_RECOVERABLE_DIR_ERROR_TOKENS = (
    "all connection attempts failed",
    "connecterror",
    "connecttimeout",
    "connection refused",
    "connection reset",
    "connection aborted",
    "remoteprotocolerror",
    "server disconnected",
    "pooltimeout",
    "readerror",
    "writeerror",
    "timeout",
    "timed out",
    "deadline exceeded",
    "超时",
    "http 错误 [429]",
    "http 错误 [502]",
    "http 错误 [503]",
    "http 错误 [504]",
    "响应帧不完整",
    "缺少有效终态",
    "temporary failure",
    "name or service not known",
    "getaddrinfo failed",
)


def _classify_dir_read_error(exc: BaseException) -> str:
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if (
        isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException))
        or "timeout" in cls_name
        or "timeout" in msg
        or "timed out" in msg
        or "deadline exceeded" in msg
        or "超时" in msg
    ):
        return "timeout"
    return "read_error"


def _is_recoverable_dir_read_error(exc_or_msg: BaseException | str, err_kind: str = "") -> bool:
    """判定目录读取失败是否属于疑似网络/连接/超时瞬断，适合初检末尾冷却后自动补扫 1 轮。"""
    if err_kind == "timeout":
        return True
    if isinstance(exc_or_msg, BaseException):
        if isinstance(
            exc_or_msg,
            (
                TimeoutError,
                asyncio.TimeoutError,
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.WriteError,
                httpx.PoolTimeout,
                ConnectionError,
            ),
        ):
            return True
        msg = f"{type(exc_or_msg).__name__}: {exc_or_msg}".lower()
    else:
        msg = str(exc_or_msg or "").lower()
    return any(tok in msg for tok in _RECOVERABLE_DIR_ERROR_TOKENS)


def compute_archive_target(show_path: str, season_path: str, archive_root: str, global_source_root: str = "") -> str:
    """计算归档目标路径（若存在显式同 TMDB ID 祖孙嵌套，自动对齐至顶层剧根位置，避免复制多余嵌套层）。"""
    if not archive_root:
        return ""
    arch_norm = archive_root.rstrip("/")
    if season_path.startswith(arch_norm + "/") or season_path == arch_norm:
        return season_path

    from app.core.directory_governance import resolve_effective_top_show_path

    norm_season = normalize_dir_path(season_path)
    norm_show = normalize_dir_path(show_path) if show_path else posixpath.dirname(norm_season)
    probe_show = posixpath.dirname(norm_season) if (norm_season and norm_season != norm_show) else norm_show
    top_show = resolve_effective_top_show_path(probe_show, global_source_root, archive_root)

    effective_season_src = season_path
    if top_show and probe_show and (top_show != probe_show or top_show != norm_show):
        if norm_season == probe_show or norm_season == norm_show:
            effective_season_src = top_show
        elif norm_season.startswith(top_show + "/"):
            # 折叠同 ID 内层嵌套目录，保留其下的 Season 子目录结构
            inner_tail = norm_season[len(top_show):].lstrip("/")
            tail_parts = [p for p in inner_tail.split("/") if p]
            top_tid = extract_dir_tmdb_id(posixpath.basename(top_show))
            cleaned_tail = [p for p in tail_parts if not (top_tid and extract_dir_tmdb_id(p) == top_tid)]
            effective_season_src = f"{top_show}/{'/'.join(cleaned_tail)}" if cleaned_tail else top_show

    if global_source_root:
        src_norm = global_source_root.rstrip("/")
        if effective_season_src.startswith(src_norm + "/") or effective_season_src == src_norm:
            rel = effective_season_src[len(src_norm):].lstrip("/")
            return f"{arch_norm}/{rel}"
    parts = effective_season_src.rstrip("/").split("/")
    if len(parts) >= 2:
        return f"{arch_norm}/{parts[-2]}/{parts[-1]}"
    return f"{arch_norm}/{parts[-1]}"


async def _find_archive_season(
    cd2,
    cache: dict[str, list[dict]],
    expected_path: str,
    season_number: int,
    tagged_show: re.Match | None,
    mapped_targets: list[dict[str, Any]] | None = None,
    extra_targets_out: list[dict[str, Any]] | None = None,
    confirmed_target_dir: str = "",
    multi_archive_dirs_out: list[str] | None = None,
    archive_root: str = "",
) -> tuple[str | None, bool]:
    """在归档分类内（及同媒体大类兄弟分类下）按显式作品 ID 和季号匹配；兼容跨条目映射目标目录双向取证。"""
    async def directories(path):
        if path not in cache:
            try:
                entries = await cd2.list_files(path)
            except (FileNotFoundError, KeyError):
                entries = []
            except GrpcError as exc:
                if exc.status != 5:
                    raise
                entries = []
            cache[path] = [e for e in entries if e["isDirectory"]]
        return cache[path]

    parent, season_name = expected_path.rsplit("/", 1)
    is_season_folder = _parse_season_number(season_name) == season_number
    category = parent.rsplit("/", 1)[0] if "/" in parent else ""

    # 若存在跨条目映射，在同一归档分类下兼容独立条目归档目录（例如 银色恶魔 [tmdbid=323903]/S01）
    if mapped_targets and category:
        cat_dirs = await directories(category or "/")
        seen_mapped: set[str] = set()
        for mt in mapped_targets:
            target_tid = mt.get("tmdb_id")
            target_sn = int(mt.get("season") or 1)
            aliases = [normalize_title_token(a) for a in (mt.get("aliases") or []) if a]
            matched_shows: list[str] = []
            for d in cat_dirs:
                dname = d["name"]
                if target_tid and re.search(rf"\[tmdbid[=:]{int(target_tid)}\]", dname, re.I):
                    matched_shows.append(dname)
                    continue
                if aliases:
                    d_norm = normalize_title_token(dname)
                    if any(a and (a == d_norm or (len(a) >= 3 and a in d_norm)) for a in aliases):
                        matched_shows.append(dname)
            for sdir_name in matched_shows:
                show_dir = f"{category}/{sdir_name}"
                for sub in await directories(show_dir):
                    if _parse_season_number(sub["name"]) == target_sn:
                        mpath = f"{show_dir}/{sub['name']}"
                        if mpath not in seen_mapped and extra_targets_out is not None:
                            seen_mapped.add(mpath)
                            extra_targets_out.append({
                                "path": mpath,
                                "season": target_sn,
                                "tmdb_id": target_tid,
                                "title": sdir_name,
                            })

    alias = False
    if tagged_show and is_season_folder:
        cat_prefix, expected_name = parent.rsplit("/", 1)
        tag = tagged_show.group(1)
        same_work = [e["name"] for e in await directories(cat_prefix or "/")
                     if re.search(rf"\[tmdbid[=:]{tag}\]", e["name"], re.I)]
        if len(same_work) > 1:
            chosen_name = ""
            if confirmed_target_dir:
                cand_base = posixpath.basename(confirmed_target_dir.rstrip("/"))
                for sw in same_work:
                    if sw == cand_base or f"{cat_prefix}/{sw}" == confirmed_target_dir.rstrip("/"):
                        chosen_name = sw
                        break
            if not chosen_name:
                if multi_archive_dirs_out is not None:
                    multi_archive_dirs_out.extend(f"{cat_prefix}/{sw}" for sw in same_work)
                    return None, True
                raise ValueError("同分类有多个相同 TMDB ID 的归档目录：" + "、".join(same_work))
            same_work = [chosen_name]
        if same_work:
            alias = same_work[0] != expected_name
            parent = f"{cat_prefix}/{same_work[0]}"
        else:
            # 跨二级分类按显式 [tmdbid=ID] 回退定位（例如源端在「电视剧/日本剧集/人类标本 [tmdbid=298203]」，
            # 实际已归档在「电视剧/欧美剧集/人体标本 [tmdbid=298203]」）：严格限定在同一受控媒体大类目录内。
            arch_norm = archive_root.rstrip("/") if archive_root else ""
            media_group_dir = cat_prefix.rsplit("/", 1)[0] if "/" in cat_prefix else ""
            cross_paths: list[str] = []
            if (
                arch_norm
                and media_group_dir
                and media_group_dir != arch_norm
                and media_group_dir.startswith(arch_norm + "/")
            ):
                for sib_cat in await directories(media_group_dir):
                    sib_cat_path = f"{media_group_dir}/{sib_cat['name']}"
                    if sib_cat_path == cat_prefix:
                        continue
                    for d_ent in await directories(sib_cat_path):
                        if re.search(rf"\[tmdbid[=:]{tag}\]", d_ent["name"], re.I):
                            cross_paths.append(f"{sib_cat_path}/{d_ent['name']}")
            if len(cross_paths) > 1:
                chosen_cross = ""
                if confirmed_target_dir:
                    norm_conf = confirmed_target_dir.rstrip("/")
                    for cp in cross_paths:
                        if cp == norm_conf:
                            chosen_cross = cp
                            break
                if not chosen_cross:
                    if multi_archive_dirs_out is not None:
                        multi_archive_dirs_out.extend(cross_paths)
                        return None, True
                    raise ValueError("归档库跨分类存在多个相同 TMDB ID 的目录：" + "、".join(cross_paths))
                cross_paths = [chosen_cross]
            if not cross_paths:
                return None, False
            alias = True
            parent = cross_paths[0]

    names = [e["name"] for e in await directories(parent)
             if e["name"] == season_name or
             (is_season_folder and _parse_season_number(e["name"]) == season_number)]
    if len(names) > 1:
        raise ValueError("多个归档目录对应同一季：" + "、".join(names))
    if not names:
        return None, alias
    return f"{parent}/{names[0]}", alias


def _verified_video(ep: ParsedEpisode, season_number: int) -> bool:
    return (ep.file_size_bytes > 0 and not ep.is_extra and not ep.is_special
            and ep.season_number in (None, season_number) and bool(ep.episode_numbers))


def _source_inventory(items: list[dict], parsed: list[ParsedEpisode], season_number: int) -> str:
    if not items:
        return "源季目录为空"
    folders = sum(item["isDirectory"] for item in items)
    types = Counter(PurePosixPath(item["name"]).suffix.lower() for item in items
                    if not item["isDirectory"] and not is_video_file(item["name"]))
    images = {".jpg", ".jpeg", ".png", ".webp"}
    labels = []
    for ext, count in types.most_common():
        kind = ext.lstrip(".").upper() or "无扩展名"
        labels.append(f"{count} 张 {kind} 图片" if ext in images else f"{count} 个 {kind} 文件")
    types_text = "、".join(labels)
    sidecars = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".srt", ".ass", ".ssa", ".sub", ".idx", ".sup"}
    if not parsed:
        if not folders and types.keys() <= sidecars:
            return f"源季目录只有 {types_text}，没有视频文件"
        detail = "源季目录本层没有支持的视频文件"
        if types:
            detail += f"，有 {types_text}"
    else:
        detail = f"源季目录有 {len(parsed)} 个视频文件"
        reasons: dict[str, list[str]] = {}
        for ep in parsed:
            if ep.is_extra or ep.is_special:
                reason = "标记为花絮或特别篇"
            elif ep.file_size_bytes <= 0:
                reason = "文件大小为零或未知"
            elif ep.season_number not in (None, season_number):
                reason = "文件名标注了其他季号"
            elif not ep.episode_numbers:
                reason = "未能从文件名解析出集号"
            else:
                continue
            reasons.setdefault(reason, []).append(ep.filename)
        for reason, names in reasons.items():
            detail += f"；{len(names)} 个{reason}（如 {names[0]}）"
        if not reasons:
            detail += "，均已识别出本季集号"
    if folders:
        detail += f"；另有 {folders} 个子目录，尚未核对里面的文件"
    return detail


def separate_outliers(ep_nums: list[int], expected_max: int | None = None) -> tuple[list[int], list[int]]:
    """将断崖式孤立异常集号（如正片为 1..12，跳空至 56）从正片集号序列中剥离。

    规则与底线保护：
    1. 只要集号在官方总集数内（ep <= expected_max），绝对属于正片范围，严禁作为 outlier 剥离；
    2. 只有当集号超出官方总集数（ep > expected_max），且与前一段连续集号出现严重断崖（gap >= 8 或跳空到 50+）时，
       或者在无官方集数时出现严重突兀跳空（gap >= 15 且集号 >= 50 且仅 1~2 个孤立集），才判定为孤立断崖花絮予以剥离。

    Returns:
        (regular_ep_nums, outlier_ep_nums)
    """
    if not ep_nums:
        return [], []
    sorted_eps = sorted(set(ep_nums))
    if len(sorted_eps) <= 1:
        return sorted_eps, []

    regular: list[int] = []
    outliers: list[int] = []

    for i, ep in enumerate(sorted_eps):
        if i == 0:
            regular.append(ep)
            continue
        prev = regular[-1]
        gap = ep - prev
        remaining = len(sorted_eps) - i

        is_break = False
        if expected_max and expected_max > 0:
            if ep > expected_max:
                if gap >= 8 or (ep >= 50 and gap >= 5) or (remaining <= 2 and gap >= 10):
                    is_break = True
        else:
            if gap >= 15 and ep >= 50 and remaining <= 2:
                is_break = True

        if is_break:
            outliers.extend(sorted_eps[i:])
            break
        else:
            regular.append(ep)

    return regular, outliers


def _number_ranges(numbers):
    """以实际编号区间显示缺口，避免把数量误读为集号。"""
    ranges = []
    for n in sorted(set(numbers)):
        if ranges and n == ranges[-1][1] + 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    return "、".join(f"E{a:02d}" if a == b else f"E{a:02d}–E{b:02d}" for a, b in ranges)


def _split_tail_basis(info, total, period_count):
    """仅接受逐条有标题的完整期段序列，以及连续的通用标题尾项。"""
    if not period_count or not total or info.get("partial_listing") or not info.get("finished"):
        return None
    titles = info.get("episode_titles") or {}
    if not isinstance(titles, dict) or len(titles) != total:
        return None
    periods, tail = {}, []
    for n in range(1, total + 1):
        title = str(titles.get(n, titles.get(str(n), ""))).strip()
        match = re.match(r"^第\s*(\d+)\s*期\s*([上中下])(?:[：:\s]|$)", title)
        if match and not tail:
            periods.setdefault(int(match[1]), []).append(match[2])
        elif re.fullmatch(rf"(?:第\s*{n}\s*集|Episode\s+{n})", title, re.I):
            tail.append(n)
        else:
            return None
    if (not tail or list(periods) != list(range(1, period_count + 1))
            or any(parts not in (["上", "下"], ["上", "中", "下"]) for parts in periods.values())):
        return None
    b = info.get("broadcast_evidence") or {}
    if not b.get("schedule_verified") or b.get("status") != "finished" or b.get("upcoming_episodes") or b.get("today_scheduled_episodes"):
        return None
    end = tail[0] - 1
    aired = set(b.get("aired_episodes") or [])
    if not set(range(1, end + 1)) <= aired:
        return None
    return end, tail, set(tail) <= set(b.get("undated_episodes") or []) and not aired.intersection(tail)


def diagnose_season(
    recognized: list[int],
    total_episodes: int | None,
    season_finished: bool,
    has_duplicates: bool,
    duplicate_episodes: list[int] | None = None,
    allow_bonus_specials: bool = False,
) -> tuple[str, str]:
    """根据本地集号与官方数据做诊断。

    Args:
        recognized: 已识别的集号列表（去重后）
        total_episodes: 官方总集数（None 表示无法获取）
        season_finished: 该季是否已完结
        has_duplicates: 是否有重复集
        duplicate_episodes: 可选，具体重复的集数列表
        allow_bonus_specials: 是否允许在正片全齐时容纳紧邻的 1~3 集加更特辑直接归档

    Returns:
        (status, detail) 元组
    """
    if total_episodes is None or total_episodes <= 0:
        return "unknown", "无法获取该季的官方集数信息"

    recognized_set = set(recognized)
    expected_set = set(range(1, total_episodes + 1))
    missing = sorted(expected_set - recognized_set)
    out_of_range = sorted(recognized_set - expected_set)
    regular_duplicates = [d for d in (duplicate_episodes or []) if d > 0]
    has_regular_dup = bool(regular_duplicates) or (has_duplicates and duplicate_episodes is None)

    # 1. 连载中剧集（官方尚未完结）：暂留源或复核
    if not season_finished:
        if has_regular_dup:
            dup_text = f"第 {','.join(str(d) for d in sorted(regular_duplicates))} 集" if regular_duplicates else "部分分集"
            return "review_needed", f"连载中存在重复版本 ({dup_text})，需清理低质冗余"
        return "airing", f"尚未确认本季播毕，当前已识别 {len(recognized_set)}/{total_episodes} 集，留源跟踪"

    # 2. 已完结但有真实缺集：【集齐大于一切】缺集属实时优先归入“真缺集待补”
    if missing:
        missing_text = f"第 {','.join(str(m) for m in missing[:5])} 集" if len(missing) <= 5 else f"{len(missing)} 集（{_number_ranges(missing)}）"
        out_desc = f"（同时包含超范围集: {out_of_range}）" if out_of_range else ""
        if has_regular_dup:
            dup_text = f"第 {','.join(str(d) for d in sorted(regular_duplicates))} 集" if regular_duplicates else "部分分集"
            return "download_needed", f"已完结但缺失 {missing_text}{out_desc}（同时存在重复集: {dup_text}，优先补缺，亦可顺带清理冗余）"
        else:
            return "download_needed", f"已完结但缺失 {missing_text}{out_desc}"

    # 3. 超范围集号容错与异常保护 (P1-4):
    if out_of_range:
        # 先导片/季前特辑智能容错：超范围集号仅为 [0]，正片 1..total 全部就绪且无正片重复版本，
        # 视为附随先导特辑直接就绪可归档（即使本地存在多份先导片/特别企划特辑，也沿用特别篇整理流程，归档时智能移入 Season 0）
        if out_of_range == [0] and not has_regular_dup:
            spec_note = "附带第 0 集先导特辑/特别篇" if len(duplicate_episodes or []) > 0 else "附带第 0 集先导特辑"
            return "archive_ready", f"全 {total_episodes} 集齐全（{spec_note}，归档时智能移入 Season 0），可归档"

        # 若允许加更特辑容错且官方总集数正常 (>=6)，超出部分紧邻总集数（<= total + 4 且数量 <= 3），无正片重复集，视为附随特辑直接就绪可归档
        if allow_bonus_specials and total_episodes >= 6 and max(out_of_range) <= total_episodes + 4 and len(out_of_range) <= 3 and not has_regular_dup:
            extra_desc = f"（另有集号 {out_of_range}，保留原文件与编号，不改写资料总数）"
            return "archive_ready", f"全 {total_episodes} 集齐全{extra_desc}，可归档"
        dup_note = f"；第 {','.join(map(str, regular_duplicates or duplicate_episodes))} 集另有重复版本" if (regular_duplicates or duplicate_episodes) else ""
        return "review_needed", f"当前资料收录 {total_episodes} 集，本地另有集号 {out_of_range} 待核实{dup_note}。"

    # 4. 已完结且全部集数已就绪，但存在同集重复版本：进入复核清理
    if has_regular_dup:
        dup_text = f"第 {','.join(str(d) for d in sorted(regular_duplicates))} 集" if regular_duplicates else "部分分集"
        return "review_needed", f"全 {total_episodes} 集已齐，但存在重复版本 ({dup_text})，请复核同集文件后再归档"

    # 5. 已完结、无缺集、无正片重复、无超范围：完美就绪，可归档
    return "archive_ready", f"全 {total_episodes} 集齐全，可归档"


async def _fetch_candidate_season_episodes(
    cid: int,
    season_num: int,
    mp_client,
    tmdb_client,
) -> list[dict[str, Any]]:
    """拉取候选 TMDB 条目指定季分集清单（优先英文以核对原始发行文件名集名）。"""
    if tmdb_client is not None:
        if callable(getattr(type(tmdb_client), "fetch_season_detail", None)):
            sd_en, status_en, _ = await tmdb_client.fetch_season_detail(cid, season_num, language="en-US")
            if status_en == "ok" and isinstance(sd_en, dict) and sd_en.get("episodes"):
                return list(sd_en["episodes"])
            sd_zh, status_zh, _ = await tmdb_client.fetch_season_detail(cid, season_num)
            if status_zh == "ok" and isinstance(sd_zh, dict) and sd_zh.get("episodes"):
                return list(sd_zh["episodes"])
        elif callable(getattr(type(tmdb_client), "get_season_detail", None)):
            try:
                sd = await tmdb_client.get_season_detail(cid, season_num)
                if isinstance(sd, dict) and sd.get("episodes"):
                    return list(sd["episodes"])
            except Exception:
                pass
    if mp_client is not None:
        try:
            eps = await mp_client.get_tmdb_episodes(cid, season_num)
            if isinstance(eps, list):
                return eps
        except Exception:
            pass
    return []


async def _search_conflict_candidates(
    query: str,
    season_num: int,
    exclude_tmdb_id: int | None,
    tmdb_client,
    mp_client,
) -> list[dict[str, Any]]:
    """根据发行标题线索检索候选 TMDB 条目（仅检查确实包含目标季号的候选）。"""
    if not query:
        return []
    raw_pool: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    if tmdb_client is not None:
        try:
            if callable(getattr(type(tmdb_client), "fetch_search_tv", None)):
                res, _, _ = await tmdb_client.fetch_search_tv(query)
            else:
                res = await tmdb_client.search_tv(query)
            for item in (res or [])[:8]:
                cid = item.get("id")
                if cid and int(cid) not in seen_ids:
                    seen_ids.add(int(cid))
                    raw_pool.append(dict(item))
        except Exception:
            pass

    if not raw_pool and mp_client is not None:
        try:
            for item in (await mp_client.search_media(query, source="tmdb") or [])[:8]:
                cid = item.get("tmdb_id") or item.get("tmdbid") or item.get("id")
                if str(cid or "").isdigit() and int(cid) not in seen_ids:
                    seen_ids.add(int(cid))
                    raw_pool.append({
                        "id": int(cid),
                        "name": item.get("title") or item.get("name") or "",
                        "original_name": item.get("original_title") or "",
                        "first_air_date": str(item.get("year") or ""),
                    })
        except Exception:
            pass

    enriched: list[dict[str, Any]] = []
    for cand in raw_pool[:6]:
        cid = int(cand["id"])
        if exclude_tmdb_id and cid == int(exclude_tmdb_id):
            continue
        summary, _, _ = await _fetch_tv_summary(cid, mp_client, tmdb_client)
        season_match = next(
            (s for s in (summary.get("seasons_raw") or []) if s.get("season_number") == season_num),
            None,
        )
        if not season_match and mp_client is not None and not summary.get("seasons_raw"):
            try:
                mp_seasons = await mp_client.get_tmdb_seasons(cid)
                season_match = next(
                    (s for s in (mp_seasons or []) if isinstance(s, dict) and s.get("season_number") == season_num),
                    None,
                )
            except Exception:
                pass
        if not season_match:
            continue
        cnt = int(season_match.get("episode_count") or 0)
        enriched.append({
            "tmdb_id": cid,
            "name": summary.get("name") or cand.get("name") or "",
            "original_name": summary.get("original_name") or cand.get("original_name") or "",
            "status": summary.get("status") or "",
            "first_air_date": summary.get("first_air_date") or cand.get("first_air_date") or "",
            "season_number": season_num,
            "episode_count": cnt,
            "season_year": str(season_match.get("air_date") or "")[:4],
        })
    return enriched


async def _investigate_season_identity(
    show_name: str,
    tmdb_id_num: int | None,
    season_num: int,
    season_files: list[dict[str, Any]],
    parsed_episodes: list[ParsedEpisode],
    primary_work_info: dict[str, Any],
    primary_seasons_data: dict[int, dict],
    meta_evidence: dict[str, Any],
    active_tmdb,
    mp_client,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """分析文件发行证据并裁决是 作品归属冲突(强证据) 还是 同名作品待确认(弱证据/短词)."""
    release_signals = analyze_season_release_signals(
        season_files=season_files,
        parsed_episodes=parsed_episodes,
        show_name=show_name,
        primary_work=primary_work_info,
    )
    if not parsed_episodes and not release_signals.get("video_count"):
        return {}, release_signals

    primary_name = str(primary_work_info.get("name") or show_name)
    present_seasons = primary_work_info.get("seasons_present") or sorted(sn for sn in primary_seasons_data if sn > 0)
    present_label = "、".join(f"S{s:02d}" for s in present_seasons) if present_seasons else "未知"

    # 0. 文件名显式携带与目录主条目冲突的 [tmdbid=...] 或多套显式 TMDB ID 混装：始终高优拦截
    explicit_file_conflicts = release_signals.get("explicit_file_tmdb_conflicts") or []
    distinct_file_ids = release_signals.get("distinct_file_tmdb_ids") or []
    if len(distinct_file_ids) >= 2:
        return {
            "kind": "mixed_works",
            "blocking": True,
            "ambiguous": False,
            "message": f"同季目录内文件显式携带多个不同 TMDB ID（{', '.join(distinct_file_ids)}），请拆清来源或人工确认后处理。",
            "detected_work": {},
            "clues": distinct_file_ids,
            "sample_files": release_signals.get("sample_files") or [],
        }, release_signals
    if explicit_file_conflicts:
        bad = explicit_file_conflicts[0]
        return {
            "kind": "identity_conflict",
            "blocking": True,
            "ambiguous": False,
            "message": (
                f"作品归属冲突：目录主条目 {primary_name} (TMDB {tmdb_id_num or '?'})，"
                f"但文件 {bad['filename']} 显式标注了外部 TMDB {bad['file_tmdb_id']}。"
            ),
            "detected_work": {"tmdb_id": int(bad["file_tmdb_id"])} if str(bad["file_tmdb_id"]).isdigit() else {},
            "clues": [str(bad["file_tmdb_id"])],
            "sample_files": [c["filename"] for c in explicit_file_conflicts],
        }, release_signals

    # 1. 同季目录混放多个发行作品文件（已语义合并同作品多前缀）
    if release_signals.get("mixed_works"):
        titles = " / ".join(release_signals.get("distinct_release_titles") or [])
        return {
            "kind": "release_title_unverified",
            "blocking": True,
            "ambiguous": True,
            "message": f"发行名对应关系尚未核实（{titles}）。已保留相关文件；需核实这些发行名是否属于同一作品，不能仅凭名称差异认定混放。",
            "detected_work": {},
            "clues": release_signals.get("distinct_release_titles") or [],
            "sample_files": release_signals.get("sample_files") or [],
        }, release_signals

    # 核心判决顺序：当目录带有明确且有效的 TMDB ID、目录内仅为单一作品发行文件且当前季已收录在该作品官方季表中时，
    # 不得仅因外文发行名、双语/字幕组前缀差异或缺少英文译名而误报 identity_conflict / mixed_works。
    has_explicit_dir_tmdb = bool(tmdb_id_num and re.search(r"\[tmdbid[=:]\d+\]", show_name, re.I))
    season_listed_in_primary = bool(tmdb_id_num and present_seasons and season_num in present_seasons)
    if has_explicit_dir_tmdb and season_listed_in_primary:
        return {}, release_signals

    # 2. 文件实际发行片名与目录主作品明确不一致（例如 Gravesend 目录内实为 The.Neighborhood）
    dominant = str(release_signals.get("dominant_release_title") or "")
    if release_signals.get("incompatible_with_primary") and dominant:
        cands = await _search_conflict_candidates(
            query=dominant,
            season_num=season_num,
            exclude_tmdb_id=tmdb_id_num,
            tmdb_client=active_tmdb,
            mp_client=mp_client,
        )
        from app.core.identity_resolver import _titles_pair_compatible
        best_cand = next((c for c in cands if ("score" not in c or float(c.get("score") or 0) > 0)
                          and any(_titles_pair_compatible(dominant, str(c.get(k) or "")) for k in ("name", "original_name"))), {})
        ep_matches: list[dict[str, Any]] = []
        if best_cand.get("tmdb_id") and release_signals.get("ep_title_hints"):
            ep_list = await _fetch_candidate_season_episodes(
                best_cand["tmdb_id"], season_num, mp_client, active_tmdb
            )
            ep_matches = compute_episode_title_overlap(release_signals["ep_title_hints"], ep_list)

        cand_desc = (
            f"《{best_cand.get('name') or dominant}》(TMDB {best_cand['tmdb_id']}, S{season_num:02d} 共 {best_cand.get('episode_count') or '?'} 集)"
            if best_cand.get("tmdb_id")
            else f"《{dominant}》"
        )
        ep_desc = f"，{len(ep_matches)} 集分集英文名吻合" if ep_matches else ""
        msg = (
            f"作品归属冲突：目录主条目 {primary_name} (TMDB {tmdb_id_num or '?'}) 仅收录 {present_label}，"
            f"本地文件包含发行片名「{dominant}」，与目录名称存在差异；参考 {cand_desc}{ep_desc}。发行名差异尚不能单独证明错配，请核对身份依据。"
        )
        return {
            "kind": "identity_conflict",
            "blocking": True,
            "ambiguous": False,
            "message": msg,
            "detected_work": best_cand,
            "episode_title_matches": ep_matches[:6],
            "clues": [dominant, *release_signals.get("platform_tags", []), *(str(y) for y in release_signals.get("release_years", []))],
            "sample_files": release_signals.get("incompatible_files") or release_signals.get("sample_files") or [],
        }, release_signals

    # 3. 主条目有效但未收录当前季号，且存在年份/平台/同名短词特征（如 Kingdom 2025 Baha vs 搏击王国 61427）
    season_unlisted = bool(tmdb_id_num and present_seasons and season_num not in present_seasons)
    conflict_cands = (meta_evidence.get("candidate_conflicts") or {}).get(season_num) or []
    release_years = release_signals.get("release_years") or []
    platform_tags = release_signals.get("platform_tags") or []
    primary_status = str(primary_work_info.get("status") or "")

    if season_unlisted and (release_years or platform_tags or conflict_cands):
        if not conflict_cands and dominant:
            conflict_cands = await _search_conflict_candidates(
                query=dominant,
                season_num=season_num,
                exclude_tmdb_id=tmdb_id_num,
                tmdb_client=active_tmdb,
                mp_client=mp_client,
            )
        if not conflict_cands and primary_work_info.get("original_name"):
            conflict_cands = await _search_conflict_candidates(
                query=str(primary_work_info["original_name"]),
                season_num=season_num,
                exclude_tmdb_id=tmdb_id_num,
                tmdb_client=active_tmdb,
                mp_client=mp_client,
            )

        matched_homonym = None
        for cand in conflict_cands:
            if "score" in cand and float(cand.get("score") or 0) <= 0:
                continue
            from app.core.identity_resolver import _titles_pair_compatible
            if not any(_titles_pair_compatible(dominant or primary_work_info.get("original_name") or show_name, str(cand.get(k) or "")) for k in ("name", "original_name")):
                continue
            c_year = cand.get("season_year") or str(cand.get("first_air_date") or "")[:4]
            if release_years and c_year and c_year.isdigit() and int(c_year) not in release_years:
                continue
            matched_homonym = cand
            break

        if matched_homonym:
            shared = is_short_or_shared_title(
                dominant or matched_homonym.get("original_name") or matched_homonym.get("name") or "",
                primary_work_info,
                show_name,
            )
            clue_items = [
                *(str(y) for y in release_years),
                *platform_tags,
            ]
            if dominant and dominant not in clue_items:
                clue_items.insert(0, dominant)
            clue_str = "、".join(clue_items) if clue_items else f"S{season_num:02d}"
            cand_label = f"《{matched_homonym.get('name') or '?'}》(TMDB {matched_homonym['tmdb_id']}, S{season_num:02d})"
            if shared:
                msg = (
                    f"同名作品待确认：主条目 {primary_name} (TMDB {tmdb_id_num}, 状态:{primary_status or '已完结'}) 仅收录 {present_label}，"
                    f"但 S{season_num:02d} 文件含线索（{clue_str}），疑似另一同名作品 {cand_label}；同名短词严禁自动改绑，请人工确认是否仅改绑本季。"
                )
                return {
                    "kind": "ambiguous_title",
                    "blocking": True,
                    "ambiguous": True,
                    "message": msg,
                    "detected_work": matched_homonym,
                    "clues": clue_items,
                    "sample_files": release_signals.get("sample_files") or [],
                }, release_signals
            else:
                msg = (
                    f"作品归属疑点：主条目 {primary_name} (TMDB {tmdb_id_num}) 仅收录 {present_label}，"
                    f"未收录 S{season_num:02d}，候选 {cand_label}（线索：{clue_str}），请确认后再行补缺或归档。"
                )
                return {
                    "kind": "identity_conflict",
                    "blocking": True,
                    "ambiguous": False,
                    "message": msg,
                    "detected_work": matched_homonym,
                    "clues": clue_items,
                    "sample_files": release_signals.get("sample_files") or [],
                }, release_signals

    return {}, release_signals


async def run_inspection(
    task_id: str,
    source_path: str,
    cd2_client=None,
    mp_client=None,
    tmdb_client=None,
    archive_root: str = "",
    global_source_root: str = "",
    progress_callback=None,
    control_event=None,
    cancelled_tasks=None,
    concurrency: int = 3,
    only_season_path: str | None = None,
    db=None,
    stop_event=None,
    persist_metadata: bool = True,
    neodb_client=None,
    recheck_mode: str = "standard",
    cached_season_meta: dict[int, dict[str, Any]] | None = None,
    timings_out: dict[str, Any] | None = None,
    sync_directory_groups: bool = True,
) -> InspectionResult:
    """执行初检流程 — 扫描 CD2 目录、解析集号、查询 TMDB、生成诊断。

    流程：
    1. CD2 列出 source_path 下的子目录（每个 = 一部剧）
    2. 对每部剧，扫描 Season 子目录
    3. 解析每个视频文件的集号
    4. 通过 MoviePilot/TMDB 获取官方集数与完结状态
    5. 调用 diagnose_season() 生成诊断

    Args:
        task_id: 任务 ID
        source_path: 待检目录路径（CD2 路径）
        cd2_client: CloudDrive2 客户端实例
        mp_client: MoviePilot 客户端实例
        tmdb_client: TMDB 客户端实例
        archive_root: 归档根路径，用于计算归档目标

    Returns:
        InspectionResult 初检结果
    """
    async def save_inspection_snapshot(*args, **kwargs):
        # 补缺执行前复查只读缓存，避免缓存 autoflush 跨网络请求占用写锁。
        if persist_metadata:
            await save_verified_metadata_snapshot(*args, **kwargs)


    import logging

    log = logging.getLogger("mediaflow.inspector")
    result = InspectionResult(task_id=task_id, source_path=source_path)

    if not cd2_client:
        log.warning("未提供 CD2 客户端，返回空结果")
        return result

    local_tmdb_client = None
    if tmdb_client is None:
        try:
            from app.clients.tmdb import TMDBClient
            local_tmdb_client = TMDBClient()
        except Exception:
            local_tmdb_client = None
    active_tmdb = tmdb_client or local_tmdb_client

    local_neodb_client = None
    if neodb_client is None:
        try:
            from app.clients.neodb import NeoDBClient
            from app.config import get_settings as _get_mf_settings
            if _get_mf_settings().neodb_enabled:
                local_neodb_client = NeoDBClient()
        except Exception:
            local_neodb_client = None
    active_neodb = neodb_client or local_neodb_client

    # ── 1. 递归发现剧集目录 ──────────────────────────────
    # 目录结构可能是多级分类：源根/电视剧/国产剧/XXX (2024)/Season 1/
    # 需要递归直到找到含 Season 子目录或视频文件的目录
    show_list: list[dict] = []  # [{"name": ..., "path": ...}]
    archive_show_cache: dict[str, list[dict]] = {}  # 跨库感知：归档目录内容缓存
    if progress_callback:
        await progress_callback(0, 0, "", "正在扫描目录结构...")
    norm_source_path = normalize_dir_path(source_path)
    entry = PurePosixPath(source_path)
    entry_label = re.sub(r"\s*[（(]\d{4}[)）]$", "", entry.name)
    single_season = any(pattern.fullmatch(entry_label) for pattern in _SEASON_PATTERNS)
    scan_stats: dict[str, int] = {"skipped_empty_dirs": 0}
    if single_season and entry.parent.name:
        parent_norm = normalize_dir_path(str(entry.parent))
        result.directory_states[norm_source_path] = {
            "path": norm_source_path,
            "name": entry.name,
            "state": "unscanned",
            "error": "",
            "error_kind": "",
            "is_root": True,
        }
        show_list.append({"name": entry.parent.name, "path": parent_norm})
    else:
        await _discover_shows(
            cd2_client,
            source_path,
            show_list,
            max_depth=4,
            log=log,
            progress_callback=progress_callback,
            cancelled_tasks=cancelled_tasks,
            task_id=task_id,
            is_root=True,
            scan_stats=scan_stats,
            dir_states=result.directory_states,
            failed_dirs_out=result.failed_directories,
        )
        for fd in result.failed_directories:
            if fd.get("is_root"):
                result.root_read_failed = True
            err_line = f"扫描目录 {fd.get('path')} 失败: {fd.get('error')}"
            if err_line not in result.errors:
                result.errors.append(err_line)

    total_shows = len(show_list)
    result.discovered_show_dirs = total_shows
    result.skipped_empty_dirs = int(scan_stats.get("skipped_empty_dirs", 0))
    log.info("源目录 %s 下递归发现 %d 个剧集目录 (跳过纯空杂项目录 %d 个)", source_path, total_shows, result.skipped_empty_dirs)
    if progress_callback:
        await progress_callback(0, total_shows, "", f"发现 {total_shows} 个剧集目录，开始逐一分析...")

    # ── 2. 多子任务并发加速分析 ─────────────────────────
    completed_shows = 0
    lock = asyncio.Lock()
    db_lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, concurrency))
    physical_dir_entries_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    tmdb_meta_by_id: dict[str, dict[str, Any]] = {}
    confirmed_targets_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    task_ms_cache: dict[int, dict] = {}
    if db is not None:
        try:
            from sqlalchemy import select as _sa_select
            from app.models.directory_group import DirectoryGroup as _DirGroup

            async with db_lock:
                dg_rows = list(
                    (
                        await db.scalars(
                            _sa_select(_DirGroup).where(_DirGroup.task_id == task_id)
                        )
                    ).all()
                )
            for dg in dg_rows:
                confirmed_targets_by_key[(str(dg.category_key), str(dg.tmdb_id))] = {
                    "id": dg.id,
                    "status": dg.status,
                    "confirmation_mode": dg.confirmation_mode,
                    "confirmed_target_path": dg.confirmed_target_path or "",
                    "paths_signature": dg.paths_signature or "",
                }
        except Exception:
            confirmed_targets_by_key = {}

    def _mark_show_unscanned(sp: str, sname: str) -> None:
        nsp = normalize_dir_path(sp)
        if nsp:
            result.directory_states[nsp] = {
                "path": nsp,
                "name": sname,
                "state": "unscanned",
                "error": "",
                "error_kind": "",
                "is_root": nsp == norm_source_path,
            }

    def _record_dir_failure(dp: str, dname: str, exc: BaseException, *, is_root_dir: bool = False) -> None:
        ndp = normalize_dir_path(dp)
        if not ndp:
            return
        ek = _classify_dir_read_error(exc)
        rec_state = {
            "path": ndp,
            "name": dname or posixpath.basename(ndp),
            "state": "read_failed",
            "error": str(exc),
            "error_kind": ek,
            "is_root": bool(is_root_dir or ndp == norm_source_path),
        }
        result.directory_states[ndp] = rec_state
        if rec_state["is_root"]:
            result.root_read_failed = True
        if not any(normalize_dir_path(x.get("path") or "") == ndp for x in result.failed_directories):
            result.failed_directories.append({
                "path": ndp,
                "name": rec_state["name"],
                "error": str(exc),
                "error_kind": ek,
                "is_root": rec_state["is_root"],
            })

    async def _inspect_single_show(
        show_item: dict,
        *,
        target_season_paths: set[str] | None = None,
    ) -> list[SeasonDiagnosis]:
        nested_info = show_item.get("nested_hierarchy") if isinstance(show_item.get("nested_hierarchy"), dict) else None
        inner_show_name = show_item["name"]
        inner_show_path = show_item["path"]
        if nested_info and not nested_info.get("has_sibling_other_dirs") and nested_info.get("outer_show_path"):
            show_name = str(nested_info.get("outer_show_name") or inner_show_name)
            show_path = str(nested_info.get("outer_show_path") or inner_show_path)
        else:
            show_name = inner_show_name
            show_path = inner_show_path
        norm_show = normalize_dir_path(show_path)
        if cancelled_tasks and task_id and task_id in cancelled_tasks:
            _mark_show_unscanned(show_path, show_name)
            return []
        diagnosed_seasons: list[SeasonDiagnosis] = []

        has_cached_entries = "entries" in show_item and isinstance(show_item.get("entries"), list)
        cached_entries = show_item.pop("entries", None)
        if has_cached_entries:
            all_items = cached_entries
        else:
            try:
                all_items = await cd2_client.list_files(inner_show_path)
                result.directory_states[norm_show] = {
                    "path": norm_show,
                    "name": show_name,
                    "state": "verified_non_empty" if all_items else "verified_empty",
                    "error": "",
                    "error_kind": "",
                    "is_root": norm_show == norm_source_path,
                }
            except Exception as e:
                result.errors.append(f"扫描 {show_name} 失败: {e}")
                log.error("扫描 %s 失败: %s", show_path, e)
                async with lock:
                    _record_dir_failure(
                        norm_source_path if single_season else show_path,
                        entry.name if single_season else show_name,
                        e,
                        is_root_dir=bool(single_season or norm_show == norm_source_path),
                    )
                return []

        season_dirs: list[tuple[int, dict]] = []
        loose_files: list[dict] = []

        for item in all_items:
            name = item["name"]
            if item["isDirectory"]:
                sn = _parse_season_number(name)
                if sn is not None and (not single_season or item["path"] == str(entry)):
                    season_dirs.append((sn, item))
            else:
                if is_video_file(name):
                    loose_files.append(item)

        if not single_season and not season_dirs and loose_files:
            season_dirs = [(1, {"name": show_name, "path": show_path, "isDirectory": True})]
        elif not single_season and not season_dirs and not loose_files and only_season_path is None:
            non_aux_dirs = [
                it for it in all_items
                if it.get("isDirectory") and it.get("name") not in _SKIP_DIRS and it.get("name") != "合并保留"
            ]
            if not non_aux_dirs:
                archived_shell_seasons: list[int] = []
                if archive_root:
                    exp_arc_show = compute_archive_target(
                        show_path, f"{show_path}/Season 1", archive_root, global_source_root
                    ).rsplit("/", 1)[0]
                    try:
                        arc_show_entries = await cd2_client.list_files(exp_arc_show)
                        if isinstance(arc_show_entries, list):
                            for ae in arc_show_entries:
                                if ae.get("isDirectory"):
                                    asn = _parse_season_number(str(ae.get("name") or ""))
                                    if asn is not None and asn > 0:
                                        archived_shell_seasons.append(asn)
                    except Exception:
                        arc_show_entries = None
                    if not archived_shell_seasons:
                        tid_hint = extract_dir_tmdb_id(show_name)
                        arc_cat_parent = posixpath.dirname(normalize_dir_path(exp_arc_show)) if exp_arc_show else ""
                        if tid_hint and arc_cat_parent:
                            async with lock:
                                cached_arc_cat = archive_show_cache.get(arc_cat_parent)
                            if cached_arc_cat is None:
                                try:
                                    cached_arc_cat = await cd2_client.list_files(arc_cat_parent)
                                    if isinstance(cached_arc_cat, list):
                                        async with lock:
                                            archive_show_cache[arc_cat_parent] = cached_arc_cat
                                except Exception:
                                    cached_arc_cat = []
                            same_tid_arc = [
                                ad["path"] for ad in (cached_arc_cat or [])
                                if ad.get("isDirectory") and extract_dir_tmdb_id(str(ad.get("name") or "")) == tid_hint
                            ]
                            if len(same_tid_arc) == 1:
                                try:
                                    alias_arc_entries = await cd2_client.list_files(same_tid_arc[0])
                                    for ae in (alias_arc_entries or []):
                                        if ae.get("isDirectory"):
                                            asn = _parse_season_number(str(ae.get("name") or ""))
                                            if asn is not None and asn > 0:
                                                archived_shell_seasons.append(asn)
                                except Exception:
                                    pass
                if archived_shell_seasons:
                    season_dirs = [
                        (
                            sn,
                            {
                                "name": f"Season {sn}",
                                "path": f"{show_path}/Season {sn}",
                                "isDirectory": True,
                                "_virtual_missing_season": True,
                            },
                        )
                        for sn in sorted(set(archived_shell_seasons))
                    ]
                elif show_item.get("is_shell_show_dir"):
                    season_dirs = [(1, {"name": show_name, "path": show_path, "isDirectory": True, "_shell_root_show": True})]

        if only_season_path is not None:
            season_dirs = [(sn, item) for sn, item in season_dirs if item["path"] == only_season_path]
        if target_season_paths is not None:
            season_dirs = [
                (sn, item)
                for sn, item in season_dirs
                if normalize_dir_path(item["path"]) in target_season_paths
            ]
        if not season_dirs:
            return []

        tmdb_id_num: int | None = None
        tmdb_seasons_data: dict[int, dict] = {}
        meta_evidence: dict[str, Any] = {}

        tmdb_match = re.search(r"\[tmdbid[=:](\d+)\]", show_name, re.IGNORECASE)
        if tmdb_match:
            tmdb_id_num = int(tmdb_match.group(1))

        # 预加载已生效的单季映射，确保只作用于目标单季而不污染全剧
        season_mappings: dict[int, dict[str, Any]] = {}
        for sn, sitem in season_dirs:
            spath = sitem["path"]
            async with db_lock:
                mp_map = await resolve_active_season_mapping(db, tmdb_id_num, sn, show_path, spath)
            if mp_map:
                season_mappings[sn] = mp_map

        needed_seasons = [sn for sn, _ in season_dirs]
        known_douban_bindings = {}
        if db is not None and tmdb_id_num:
            async with db_lock:
                for sn in needed_seasons:
                    saved = await get_verified_metadata_snapshot(db, f"douban_binding:{tmdb_id_num}:S{sn}", ttl_seconds=365 * 86400)
                    if saved and saved.get("douban_id"):
                        known_douban_bindings[sn] = saved["douban_id"]
        async def resolve_metadata():
            if recheck_mode == "files_only" and cached_season_meta is not None:
                return tmdb_id_num, {int(k): dict(v) for k, v in cached_season_meta.items()}
            _t0_meta = time.monotonic()
            try:
                try:
                    return await _resolve_show_metadata(
                        show_name=show_name,
                        needed_seasons=needed_seasons,
                        tmdb_id_num=tmdb_id_num,
                        mp_client=mp_client,
                        tmdb_client=active_tmdb,
                        log=log,
                        evidence_out=meta_evidence,
                        known_douban_bindings=known_douban_bindings,
                        neodb_client=active_neodb,
                        recheck_mode=recheck_mode,
                        timings_out=timings_out,
                    )
                except TypeError:
                    # 兼容测试环境中对 _resolve_show_metadata 的 5/6/8/9 参 Patch
                    try:
                        return await _resolve_show_metadata(
                            show_name=show_name,
                            needed_seasons=needed_seasons,
                            tmdb_id_num=tmdb_id_num,
                            mp_client=mp_client,
                            tmdb_client=active_tmdb,
                            log=log,
                            evidence_out=meta_evidence,
                            known_douban_bindings=known_douban_bindings,
                            neodb_client=active_neodb,
                        )
                    except TypeError:
                        try:
                            return await _resolve_show_metadata(
                                show_name=show_name,
                                needed_seasons=needed_seasons,
                                tmdb_id_num=tmdb_id_num,
                                mp_client=mp_client,
                                tmdb_client=active_tmdb,
                                log=log,
                                evidence_out=meta_evidence,
                                known_douban_bindings=known_douban_bindings,
                            )
                        except TypeError:
                            return await _resolve_show_metadata(
                                show_name=show_name,
                                needed_seasons=needed_seasons,
                                tmdb_id_num=tmdb_id_num,
                                mp_client=mp_client,
                                tmdb_client=active_tmdb,
                                log=log,
                            )
            finally:
                if timings_out is not None:
                    timings_out["metadata_total_ms"] = round((time.monotonic() - _t0_meta) * 1000, 1)

        # 单季核对时将独立的文件清单读取与主源资料查询并行执行，降低等待耗时 (Section 4.2/4.3)
        prefetched_season_files: dict[str, list[dict] | Exception] = {}

        async def _prefetch_single_season_files():
            if not only_season_path or len(season_dirs) != 1:
                return
            _, _sitem = season_dirs[0]
            _spath = _sitem.get("path") or ""
            if not _spath or _spath == show_path or _sitem.get("_virtual_missing_season"):
                return
            _t0_f = time.monotonic()
            try:
                prefetched_season_files[_spath] = await cd2_client.list_files(_spath)
            except Exception as _pf_err:
                prefetched_season_files[_spath] = _pf_err
            finally:
                if timings_out is not None:
                    timings_out["source_files_ms"] = round((time.monotonic() - _t0_f) * 1000, 1)

        if stop_event is None:
            if only_season_path and len(season_dirs) == 1:
                (resolved_tmdb_id, tmdb_seasons_data), _ = await asyncio.gather(
                    resolve_metadata(),
                    _prefetch_single_season_files(),
                )
            else:
                resolved_tmdb_id, tmdb_seasons_data = await resolve_metadata()
        else:
            lookup = asyncio.create_task(resolve_metadata())
            stopped = asyncio.create_task(stop_event.wait())
            try:
                await asyncio.wait((lookup, stopped), return_when=asyncio.FIRST_COMPLETED)
                if stop_event.is_set():
                    async with lock:
                        _mark_show_unscanned(show_path, show_name)
                    return []
                resolved_tmdb_id, tmdb_seasons_data = lookup.result()
            finally:
                for pending in (lookup, stopped):
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(lookup, stopped, return_exceptions=True)

        if cancelled_tasks and task_id and task_id in cancelled_tasks:
            async with lock:
                _mark_show_unscanned(show_path, show_name)
            return []

        if db is not None and resolved_tmdb_id:
            async with db_lock:
                for sn, info in tmdb_seasons_data.items():
                    if info.get("douban_id") and not info.get("candidate_id"):
                        await save_inspection_snapshot(db, f"douban_binding:{resolved_tmdb_id}:S{sn}",
                            "douban_binding", str(resolved_tmdb_id), sn,
                            {"douban_id":info["douban_id"], "title":show_name, "season_number":sn,
                             "identity_checked":True, "checked_at":datetime.now().isoformat()})

        primary_work_info: dict[str, Any] = dict(meta_evidence.get("work_info") or {})
        primary_work_valid = bool(primary_work_info.get("seasons_present") or tmdb_seasons_data)

        if db is not None and primary_work_info.get("tmdb_id") and primary_work_info.get("seasons_present"):
            async with db_lock:
                await save_inspection_snapshot(
                    db,
                    f"tmdb_tv:{primary_work_info['tmdb_id']}",
                    "tmdb_tv",
                    str(primary_work_info["tmdb_id"]),
                    None,
                    {"seasons": primary_work_info.get("seasons_present"), **primary_work_info},
                )
                if primary_work_info.get("aliases"):
                    await save_inspection_snapshot(
                        db,
                        f"tmdb_aliases:{primary_work_info['tmdb_id']}",
                        "tmdb_aliases",
                        str(primary_work_info["tmdb_id"]),
                        None,
                        {
                            "aliases": primary_work_info.get("aliases") or [],
                            "en_name": primary_work_info.get("en_name") or "",
                        },
                    )
        if db is not None and (tmdb_id_num or primary_work_info.get("tmdb_id")) and not primary_work_info.get("aliases"):
            alias_tid = primary_work_info.get("tmdb_id") or tmdb_id_num
            async with db_lock:
                cached_aliases = await get_verified_metadata_snapshot(db, f"tmdb_aliases:{alias_tid}")
            if isinstance(cached_aliases, dict):
                if cached_aliases.get("aliases"):
                    primary_work_info["aliases"] = list(cached_aliases["aliases"])
                if cached_aliases.get("en_name") and not primary_work_info.get("en_name"):
                    primary_work_info["en_name"] = str(cached_aliases["en_name"])

        if resolved_tmdb_id:
            if tmdb_match and str(resolved_tmdb_id) != tmdb_match.group(1):
                for info in tmdb_seasons_data.values():
                    info.setdefault("candidate_id", resolved_tmdb_id)
            else:
                tmdb_id_num = resolved_tmdb_id

        show_cat_key = resolve_category_key(show_path, global_source_root, archive_root)
        show_tid_str = str(tmdb_id_num or (tmdb_match.group(1) if tmdb_match else "") or "").strip()
        if show_tid_str.isdigit():
            confirmed_group_info = confirmed_targets_by_key.get((show_cat_key, show_tid_str), {})
            confirmed_target_dir = (
                confirmed_group_info.get("confirmed_target_path") or ""
                if confirmed_group_info.get("status") == "confirmed"
                and confirmed_group_info.get("confirmation_mode") == "use_archive_target"
                else ""
            )
            # 单季局部重检时补充扫描源端同分类父目录，避免漏检同侧重复目录
            if only_season_path is not None:
                src_parent_dir = posixpath.dirname(normalize_dir_path(show_path))
                if src_parent_dir and src_parent_dir != "/":
                    try:
                        sibs = await cd2_client.list_files(src_parent_dir)
                        sib_entries = []
                        for sib in sibs:
                            if sib.get("isDirectory") and extract_dir_tmdb_id(sib.get("name")) == show_tid_str:
                                sp = normalize_dir_path(sib.get("path") or f"{src_parent_dir}/{sib.get('name')}")
                                sib_entries.append(
                                    build_physical_dir_entry(
                                        side="source",
                                        category=show_cat_key,
                                        show_path=sp,
                                        tmdb_id=show_tid_str,
                                        stable_id=str(sib.get("id") or sib.get("fileId") or ""),
                                    )
                                )
                        if sib_entries:
                            async with lock:
                                physical_dir_entries_by_key.setdefault((show_cat_key, show_tid_str), []).extend(sib_entries)
                    except Exception:
                        pass
        else:
            confirmed_target_dir = ""

        show_src_ep_map: dict[str, list[int]] = {}
        show_src_seasons: list[int] = []

        sorted_season_dirs = sorted(season_dirs, key=lambda x: x[0])
        async with lock:
            for _, pre_sitem in sorted_season_dirs:
                pre_sp = normalize_dir_path(pre_sitem["path"])
                if pre_sp and pre_sp != norm_show and not pre_sitem.get("_virtual_missing_season"):
                    result.directory_states.setdefault(pre_sp, {
                        "path": pre_sp,
                        "name": pre_sitem.get("name") or posixpath.basename(pre_sp),
                        "state": "unscanned",
                        "error": "",
                        "error_kind": "",
                        "is_root": pre_sp == norm_source_path,
                    })

        for season_num, season_item in sorted_season_dirs:
            if cancelled_tasks and task_id in cancelled_tasks:
                break
            season_path = season_item["path"]
            norm_season = normalize_dir_path(season_path)
            is_virtual_missing_season = bool(season_item.get("_virtual_missing_season"))
            try:
                if is_virtual_missing_season:
                    season_files = []
                elif season_path == show_path:
                    season_files = all_items
                elif season_path in prefetched_season_files:
                    pf_val = prefetched_season_files[season_path]
                    if isinstance(pf_val, Exception):
                        raise pf_val
                    season_files = pf_val
                else:
                    _t0_sf = time.monotonic()
                    season_files = await cd2_client.list_files(season_path)
                    if timings_out is not None:
                        timings_out["source_files_ms"] = round((time.monotonic() - _t0_sf) * 1000, 1)
                from app.core.auxiliary_inventory import mark_verified_auxiliary_folders
                if season_files:
                    season_files = await mark_verified_auxiliary_folders(season_files, cd2_client)
                video_items = [f for f in season_files if not f["isDirectory"] and is_video_file(f["name"])]
                if norm_season and not is_virtual_missing_season:
                    s_file_cnt = sum(1 for x in season_files if not x.get("isDirectory")) if season_path != show_path else 0
                    s_vid_cnt = len(video_items) if season_path != show_path else 0
                    async with lock:
                        result.directory_states[norm_season] = {
                            "path": norm_season,
                            "name": season_item.get("name") or posixpath.basename(norm_season),
                            "state": "verified_non_empty" if season_files else "verified_empty",
                            "error": "",
                            "error_kind": "",
                            "is_root": norm_season == norm_source_path,
                            "ledger_kind": "season_dir" if season_path != show_path else "flat_show_season",
                            "file_count": s_file_cnt,
                            "video_count": s_vid_cnt,
                        }
            except Exception as e:
                result.errors.append(f"扫描 {show_name}/S{season_num:02d} 失败: {e}")
                async with lock:
                    _record_dir_failure(
                        season_path,
                        f"{show_name}/S{season_num:02d}",
                        e,
                        is_root_dir=bool(norm_season == norm_source_path),
                    )
                continue

            parsed_episodes: list[ParsedEpisode] = []
            for vf in video_items:
                parsed_episodes.append(parse_episode(vf["name"], vf["path"], vf.get("size", 0)))

            regular_episodes = [ep for ep in parsed_episodes if _verified_video(ep, season_num)]

            all_ep_nums: list[int] = []
            for ep in regular_episodes:
                all_ep_nums.extend(ep.episode_numbers)

            total_eps: int | None = None
            season_finished = False
            edition_note = ""
            db_tot: int | None = None
            tmdb_tot: int | None = None
            is_split = False
            active_mapping = season_mappings.get(season_num)
            mapped_work_info: dict[str, Any] = {}
            mapped_fetch_failed = False

            if active_mapping:
                target_tid = active_mapping.get("target_tmdb_id")
                target_sn = int(active_mapping.get("target_season") or 1)
                target_did = active_mapping.get("target_douban_id") or ""
                mapped_probe: dict[str, Any] = {}
                mapped_seasons: dict[int, dict] = {}
                if target_tid and (mp_client or active_tmdb):
                    try:
                        mapped_seasons = await _fetch_seasons_by_tmdb_id(
                            mp_client, int(target_tid), log, tmdb_client=active_tmdb, meta_out=mapped_probe, needed_seasons=[target_sn]
                        )
                    except TypeError:
                        mapped_seasons = await _fetch_seasons_by_tmdb_id(mp_client, int(target_tid), log)
                    mapped_work_info = dict(mapped_probe.get("work_info") or {})
                    if mapped_probe.get("fetch_failed") and not mapped_seasons:
                        mapped_fetch_failed = True
                info = dict(mapped_seasons.get(target_sn, {}))
                if not info.get("total") and db is not None and target_tid:
                    async with db_lock:
                        cached_mapped = await get_verified_metadata_snapshot(
                            db, f"tmdb:{int(target_tid)}:S{target_sn}"
                        )
                    if cached_mapped:
                        info = dict(cached_mapped)
                        info["stale_cache_reused"] = True
                if not info.get("total") and target_did:
                    from app.clients import douban_gateway
                    db_detail: dict[str, Any] = {}
                    if mp_client and not douban_gateway.should_skip_mp():
                        try:
                            db_detail = await mp_client.get_douban_media_info(target_did, type_name="电视剧") or {}
                            if db_detail:
                                douban_gateway.record_mp_success()
                            elif douban_gateway.has_fallback_configured():
                                douban_gateway.record_mp_failure("MoviePilot 豆瓣详情返回为空")
                        except Exception as exc:
                            if douban_gateway.has_fallback_configured():
                                douban_gateway.record_mp_failure(f"MoviePilot 豆瓣详情异常: {type(exc).__name__}")
                    if not db_detail and douban_gateway.has_fallback_configured():
                        try:
                            async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as _fb_http:
                                db_detail = await douban_gateway.fetch_detail_fallback(target_did, _fb_http)
                        except Exception:
                            db_detail = {}
                    if db_detail:
                        db_parsed = _douban_evidence(
                            db_detail, target_did, "", active_mapping.get("target_title") or show_name,
                            {season_num, target_sn}, target_tid, season_num, None,
                        )
                        db_hit = db_parsed.get(season_num) or db_parsed.get(target_sn)
                        if db_hit:
                            info = {**info, **db_hit}
                info["mapped"] = True
                info["mapping_id"] = active_mapping.get("mapping_id")
                if info.get("total") and db is not None and target_tid and not info.get("stale_cache_reused"):
                    async with db_lock:
                        await save_inspection_snapshot(
                            db, f"tmdb:{int(target_tid)}:S{target_sn}",
                            "tmdb_season", str(target_tid), target_sn, info,
                        )
            else:
                info = dict(tmdb_seasons_data.get(season_num, {}))
                if not info.get("total") and db is not None and tmdb_id_num and meta_evidence.get("fetch_failed"):
                    async with db_lock:
                        cached_primary = await get_verified_metadata_snapshot(
                            db, f"tmdb:{int(tmdb_id_num)}:S{season_num}"
                        )
                    if cached_primary and not cached_primary.get("candidate_id"):
                        info = dict(cached_primary)
                        info["stale_cache_reused"] = True
                elif info.get("total") and not info.get("candidate_id") and db is not None and tmdb_id_num:
                    async with db_lock:
                        await save_inspection_snapshot(
                            db, f"tmdb:{int(tmdb_id_num)}:S{season_num}",
                            "tmdb_season", str(tmdb_id_num), season_num, info,
                        )

            # 候选条目的集数不是目录作品的已核实集数，也不能写入其缓存。
            if not active_mapping and info.get("candidate_id"):
                meta_evidence.setdefault("candidates", []).append({
                    "tmdb_id": info["candidate_id"], "season_number": season_num,
                    "episode_count": info.get("total"), "result": "reference_only",
                    "reason": "仅供资料核对，尚未确认与目录作品的对应关系",
                })
                info = {}

            if (not active_mapping and _can_query_douban(mp_client) and info.get("total") and max(all_ep_nums, default=0) > info["total"]
                    and not info.get("douban_checked")):
                _, secondary = await _fetch_seasons_via_douban(
                    mp_client, show_name, log, [season_num], tmdb_id=tmdb_id_num,
                    season_years={season_num: info.get("season_year")})
                info = _merge_season_sources(info, secondary.get(season_num))
            # 本地最大集号超出 TMDB total 且豆瓣未覆盖时，按需触发/复评 NeoDB Pass 3.5（策略 B2 残缺词条补全）
            _local_max_ep = max(all_ep_nums, default=0)
            if (
                not active_mapping
                and not info.get("candidate_id")
                and not meta_evidence.get("fetch_failed")
                and info.get("total")
                and _local_max_ep > int(info.get("total") or 0)
                and int(info.get("douban_total") or 0) < _local_max_ep
                and active_neodb is not None
            ):
                _existing_nb = (info.get("source_fusion") or {}).get("neodb_lookup") if isinstance(info.get("source_fusion"), dict) else None
                if not _existing_nb or _existing_nb.get("status") == "reference_only":
                    _sn_map = {season_num: dict(info)}
                    await _fetch_seasons_via_neodb(
                        show_name=show_name,
                        needed_seasons=[season_num],
                        seasons_data=_sn_map,
                        tmdb_id=tmdb_id_num,
                        work_info=primary_work_info,
                        mp_client=mp_client,
                        neodb_client=active_neodb,
                        douban_diagnostics=meta_evidence.get("rejected_douban"),
                        evidence_out=meta_evidence,
                        local_max_by_season={season_num: _local_max_ep},
                        log=log,
                    )
                    if season_num in _sn_map:
                        info = _sn_map[season_num]
                        tmdb_seasons_data[season_num] = dict(info)
                        if db is not None and tmdb_id_num and not info.get("candidate_id"):
                            async with db_lock:
                                if info.get("douban_id"):
                                    await save_inspection_snapshot(
                                        db, f"douban_binding:{int(tmdb_id_num)}:S{season_num}",
                                        "douban_binding", str(int(tmdb_id_num)), season_num,
                                        {"douban_id": info["douban_id"], "title": show_name, "season_number": season_num,
                                         "identity_checked": True, "checked_at": datetime.now().isoformat()},
                                    )
                                if info.get("total"):
                                    await save_inspection_snapshot(
                                        db, f"tmdb:{int(tmdb_id_num)}:S{season_num}",
                                        "tmdb_season", str(int(tmdb_id_num)), season_num, info,
                                    )
            raw_tmdb_tot = 0
            mp_pack_tot = 0
            mp_pack_ev: dict[str, Any] = {}
            if info:
                total_eps = info.get("total")
                season_finished = info.get("finished", False)
                db_tot = info.get("douban_total")
                tmdb_tot = info.get("tmdb_total") or total_eps
                is_split = info.get("is_split_edition", False)
                raw_tmdb_tot = int(info.get("raw_tmdb_total") or 0)
                mp_pack_tot = int(info.get("mp_pack_total") or 0)
                if isinstance(info.get("mp_pack_evidence"), dict):
                    mp_pack_ev = dict(info["mp_pack_evidence"])

            slot_deriv_episodes = [
                ep for ep in parsed_episodes
                if ep not in regular_episodes
                and ep.file_size_bytes > 0
                and ep.season_number in (None, season_num)
                and is_slot_eligible_derivative(ep)
            ]
            max_official_bound = max(total_eps or 0, raw_tmdb_tot, db_tot or 0, mp_pack_tot)
            slot_in_range_nums: set[int] = {
                int(n)
                for ep in slot_deriv_episodes
                for n in (ep.episode_numbers or [])
                if isinstance(n, int) and n > 0 and (max_official_bound <= 0 or n <= max_official_bound)
            }
            cand_max_ep = max([*all_ep_nums, *slot_in_range_nums], default=0)

            # 当流媒体连号发行（含超前营业/加更等独立占号集）与 TMDB 原始未剥离分集总数严丝合缝对齐时（如快乐老友记 S02 15/15），自动还原完整口径
            if (
                raw_tmdb_tot > (total_eps or 0)
                and (total_eps or 0) < cand_max_ep <= raw_tmdb_tot
            ):
                total_eps = raw_tmdb_tot
                tmdb_tot = raw_tmdb_tot
                if info and info.get("raw_all_aired"):
                    season_finished = True

            # 当 MoviePilot 站点整季包核实了完结期数/集数（如「一起开麦吧 第一季 全10期」），收敛无日期虚高条目
            if mp_pack_tot > 0:
                if not total_eps:
                    total_eps = mp_pack_tot
                elif mp_pack_tot != total_eps and not db_tot and cand_max_ep <= mp_pack_tot:
                    total_eps = mp_pack_tot

            # 智能核验正片分段完整性（v2.5.97）：孤立残缺单分段（如仅存 S03E01-part4 而无整集/前序分段）
            # 在非期号分段表中不充当已收齐完整正片，自动归入缺集待补寻源补齐
            is_period_table_season = any(any(v) for v in (info.get("parts") or {}).values())
            seg_integrity = analyze_regular_segment_integrity(
                season_files, season_num, total_eps, require_positive_size=True
            )
            incomplete_seg_eps: set[int] = (
                set(seg_integrity["incomplete_episodes"].keys())
                if (not is_period_table_season and seg_integrity["incomplete_episodes"])
                else set()
            )

            # 智能剥离断崖孤立集号（如正片 1..12，断崖孤立出现 56），同时兼容纯享/加更等独立占号或与正片并存
            combined_ep_nums = sorted(set(all_ep_nums) | slot_in_range_nums)
            ref_max = max(db_tot or 0, total_eps or 0) or None
            regular_nums, outlier_nums = separate_outliers(combined_ep_nums, expected_max=ref_max)
            recognized = sorted(set(regular_nums)) if regular_nums else list(combined_ep_nums)
            if not regular_nums:
                outlier_nums = []
            if incomplete_seg_eps and (total_eps or info.get("broadcast_evidence")):
                recognized = [e for e in recognized if e not in incomplete_seg_eps]

            source_total_conflict_info: dict[str, Any] | None = None
            if db_tot and tmdb_tot and db_tot != tmdb_tot:
                smaller, larger = sorted((db_tot, tmdb_tot))
                consensus_missing = [ep for ep in range(1, smaller + 1) if ep not in set(recognized)]
                disputed_tail = list(range(smaller + 1, larger + 1))
                b_ev_curr = (info.get("broadcast_evidence") or {}) if isinstance(info.get("broadcast_evidence"), dict) else {}
                undated_ignored = {int(x) for x in (b_ev_curr.get("undated_extra_ignored") or []) if str(x).isdigit()}
                undated_all = {int(x) for x in (b_ev_curr.get("undated_episodes") or []) if str(x).isdigit()}
                tail_all_undated = bool(
                    db_tot < tmdb_tot
                    and disputed_tail
                    and (set(disputed_tail) <= undated_ignored or set(disputed_tail) <= undated_all)
                )
                tail_unverified = bool(
                    info.get("partial_listing")
                    or b_ev_curr.get("status") == "evidence_pending"
                    or tail_all_undated
                )
                if is_split:
                    if (info.get("bound") or info.get("partial_listing")) and db_tot == larger:
                        total_eps = db_tot
                    elif info.get("bound") and db_tot == smaller and (max(recognized, default=0) <= smaller or tail_unverified):
                        # 已绑定豆瓣同季条目收录正片期数，TMDB 含大量加更/衍生扩展条目时，按豆瓣正片期数核对（G11/G12）
                        total_eps = smaller
                    elif max(recognized, default=0) > smaller:
                        total_eps = larger
                    elif recognized == list(range(1, smaller + 1)):
                        total_eps = smaller
                elif tail_unverified and max(recognized, default=0) <= smaller:
                    total_eps = smaller
                    if consensus_missing or tail_all_undated or info.get("finished"):
                        season_finished = True
                elif db_tot > tmdb_tot:
                    total_eps = db_tot
                if info.get("partial_listing") and not info.get("douban_finished") and not (tail_unverified and consensus_missing):
                    season_finished = False
                tail_label = "、".join(f"E{e:02d}" for e in disputed_tail)
                if total_eps == smaller and disputed_tail:
                    edition_note = (
                        f"（TMDB 收录 {tmdb_tot} 集，豆瓣条目 {info['douban_id']} 收录 {db_tot} 集；"
                        f"1–{smaller} 集映射一致可独立补缺，尾集 {tail_label} 因两来源总数冲突且缺分集排播实证暂缓补缺）"
                    )
                    tail_basis = f"尾集 {tail_label} 因两来源总数冲突且缺少已核实排播日期暂缓补缺"
                else:
                    basis_src = f"豆瓣条目 {info['douban_id']}" if db_tot == total_eps else "TMDB 季收录"
                    edition_note = (
                        f"（TMDB 收录 {tmdb_tot} 集，豆瓣条目 {info['douban_id']} "
                        f"收录 {db_tot} 集，本次按 {total_eps} 集核对；尾集 {tail_label} 依据 {basis_src} 判定）"
                    )
                    tail_basis = f"尾集 {tail_label} 依据 {basis_src}（{total_eps} 集口径）纳入核对"
                source_total_conflict_info = {
                    "tmdb_total": tmdb_tot,
                    "douban_total": db_tot,
                    "douban_id": info.get("douban_id"),
                    "effective_total": total_eps,
                    "consensus_max": smaller,
                    "consensus_missing_episodes": consensus_missing,
                    "disputed_tail_episodes": disputed_tail,
                    "tail_deferred": bool(total_eps == smaller and disputed_tail),
                    "tail_basis": tail_basis,
                }

            split_review_note = ""
            basis = _split_tail_basis(info, tmdb_tot, db_tot) if is_split and not is_period_table_season else None
            if basis and total_eps == tmdb_tot and source_total_conflict_info:
                end, tail, undated = basis
                # 已有实际尾号或整包证据支持其他总数时，不静默收缩范围。
                if max(recognized, default=0) <= end and mp_pack_tot in (0, db_tot, end):
                    total_eps = end
                    note = f"资料中 {db_tot} 期对应 E01–E{end:02d}；{_number_ranges(tail)}"
                    note += " 为无日期的通用标题尾项，暂缓补缺" if undated else " 有播期但内容未标明，须核实其与正片的关系"
                    edition_note = "（" + note + "）"
                    source_total_conflict_info.update(effective_total=end, disputed_tail_episodes=tail,
                                                      tail_deferred=True, tail_basis=note)
                    only_editions = sorted(slot_in_range_nums - set(all_ep_nums))
                    if not undated or only_editions:
                        split_review_note = note
                        if only_editions:
                            split_review_note += f"；{_number_ranges(only_editions)} 已见同号衍生版本，正片段对应关系待核实"

            if mp_pack_ev and not edition_note:
                edition_note = (
                    f"（完结与期数依据：MoviePilot 站点「{mp_pack_ev.get('site') or 'PT'}」"
                    f"整季包「全{mp_pack_ev.get('count')}{mp_pack_ev.get('unit') or '集'}」）"
                )

            if total_eps and total_eps > 0:
                slot_only_overflow = {
                    n for n in (slot_in_range_nums - set(all_ep_nums)) if n > total_eps
                }
                if slot_only_overflow:
                    recognized = [e for e in recognized if e not in slot_only_overflow]

            set_recognized = set(recognized)
            ep_counter = Counter(n for n in all_ep_nums if n in set_recognized)
            duplicates = sorted([n for n, cnt in ep_counter.items() if cnt > 1])

            # 身份冲突与同名歧义核查（先于自动校准，避免同名/错位污染主条目）
            identity_conflict: dict[str, Any] = {}
            release_signals: dict[str, Any] = {}
            if not active_mapping:
                identity_conflict, release_signals = await _investigate_season_identity(
                    show_name=show_name,
                    tmdb_id_num=tmdb_id_num,
                    season_num=season_num,
                    season_files=season_files,
                    parsed_episodes=parsed_episodes,
                    primary_work_info=primary_work_info,
                    primary_seasons_data=tmdb_seasons_data,
                    meta_evidence=meta_evidence,
                    active_tmdb=active_tmdb,
                    mp_client=mp_client,
                )
            else:
                release_signals = analyze_season_release_signals(
                    season_files, parsed_episodes, show_name, mapped_work_info or primary_work_info
                )
                if release_signals.get("mixed_works"):
                    identity_conflict = {
                        "kind": "mixed_works",
                        "blocking": True,
                        "ambiguous": False,
                        "message": f"发行名对应关系尚未核实（{' / '.join(release_signals.get('distinct_release_titles') or [])}），相关文件保留，不能仅凭名称差异认定混放。",
                        "sample_files": release_signals.get("sample_files") or [],
                    }

            # 超范围集数/缺失官方集数智能自愈校准保护 (仅当目录未绑定有效季且无作品冲突/接口失败时触发)
            bound_id = _DOUBAN_SEASON_IDS.get(str(tmdb_id_num), {}).get(str(season_num))
            season_unlisted_on_valid_primary = bool(
                tmdb_match and primary_work_valid and season_num not in tmdb_seasons_data
            )
            if (
                recognized
                and not total_eps
                and not bound_id
                and not active_mapping
                and not tmdb_match
                and not identity_conflict
                and not season_unlisted_on_valid_primary
                and not meta_evidence.get("fetch_failed")
                and not info.get("episodes_tba")
            ):
                calib_total, calib_finished, calib_tmdb_id, calib_src = await auto_recalibrate_season(
                    show_name=show_name,
                    season_num=season_num,
                    recognized=recognized,
                    current_total=total_eps,
                    current_tmdb_id=tmdb_id_num,
                    tmdb_client=active_tmdb,
                    mp_client=mp_client,
                    log=log,
                    neodb_client=active_neodb,
                )
                if calib_total and calib_total >= max(recognized):
                    if log:
                        log.info(
                            "剧集 %s S%02d 触发超范围自愈校准：原集数 %s -> 校准为 %d 集 (来源: %s)",
                            show_name, season_num, total_eps, calib_total, calib_src
                        )
                    total_eps = calib_total
                    edition_note = f"（集数来源：{calib_src}）"
                    season_finished = calib_finished
                    if tmdb_match and calib_tmdb_id and str(calib_tmdb_id) != tmdb_match.group(1):
                        info["candidate_id"] = calib_tmdb_id
                    elif calib_tmdb_id:
                        if not tmdb_match and calib_tmdb_id != tmdb_id_num:
                            info["candidate_id"] = calib_tmdb_id
                        tmdb_id_num = calib_tmdb_id
                    tmdb_seasons_data[season_num] = {"total": total_eps, "finished": season_finished}

            pending_emby_extras: list[dict[str, Any]] = []
            for ep_cand in parsed_episodes:
                if (
                    ep_cand.file_size_bytes <= 0
                    or ep_cand.season_number not in (None, season_num)
                    or not (ep_cand.is_extra or ep_cand.is_special)
                    or (0 in (ep_cand.episode_numbers or []))
                ):
                    continue
                is_out_of_range_extra = bool(
                    total_eps
                    and total_eps > 0
                    and ep_cand.episode_numbers
                    and any(n > total_eps for n in ep_cand.episode_numbers)
                )
                is_unnumbered_extra = not ep_cand.episode_numbers
                if is_out_of_range_extra or is_unnumbered_extra:
                    pending_emby_extras.append({
                        "old_name": ep_cand.filename,
                        "old_path": ep_cand.filepath,
                        "new_name": build_emby_extra_filename(ep_cand.filename, show_name, ep_cand),
                        "target_subdir": "extras",
                        "content_kind": ep_cand.content_kind,
                        "episode_numbers": list(ep_cand.episode_numbers or []),
                    })

            # 按需执行 TMDB 超范围直连复核 + 剧集分组（Episode Groups）与本地编号口径取证 (v2.6.25)
            tmdb_order_evidence: dict[str, Any] | None = None
            if (
                recognized
                and total_eps
                and total_eps > 0
                and max(recognized) > total_eps
                and tmdb_id_num
                and active_tmdb is not None
                and not active_mapping
                and not identity_conflict
                and not is_period_table_season
            ):
                try:
                    overflow_res = await investigate_overflow_episode_order(
                        tmdb_id=int(tmdb_id_num),
                        season_num=season_num,
                        show_name=show_name,
                        recognized=recognized,
                        current_total=int(total_eps),
                        season_files=season_files,
                        tmdb_client=active_tmdb,
                        episodes_from_mp=bool((info or {}).get("episodes_from_mp")),
                        aired_episodes_info=(info or {}).get("raw_episodes_brief"),
                        legacy_non_regular_pattern=NON_REGULAR_EP_PATTERN,
                    )
                    direct_up = overflow_res.get("direct_upgrade")
                    if isinstance(direct_up, dict) and int(direct_up.get("total") or 0) > int(total_eps):
                        upgraded_tot = int(direct_up["total"])
                        total_eps = upgraded_tot
                        tmdb_tot = upgraded_tot
                        if direct_up.get("finished"):
                            season_finished = True
                        if isinstance(info, dict):
                            info["total"] = upgraded_tot
                            info["raw_tmdb_total"] = int(direct_up.get("raw_tmdb_total") or upgraded_tot)
                            info["finished"] = season_finished
                            if direct_up.get("episode_titles"):
                                info["episode_titles"] = direct_up["episode_titles"]
                        edition_note = (edition_note or "") + f"（已直连 TMDB 复核更新为最新 {upgraded_tot} 集）"
                        if db is not None and isinstance(info, dict):
                            async with db_lock:
                                await save_inspection_snapshot(
                                    db, f"tmdb:{int(tmdb_id_num)}:S{season_num}",
                                    "tmdb_season", str(tmdb_id_num), season_num, info,
                                )
                    if isinstance(overflow_res.get("tmdb_order_evidence"), dict):
                        tmdb_order_evidence = overflow_res["tmdb_order_evidence"]
                except Exception as _ord_err:
                    log.debug("TMDB 剧集分组取证异常: %s", _ord_err)

            status, detail = diagnose_season(
                recognized=recognized,
                total_episodes=total_eps,
                season_finished=season_finished,
                has_duplicates=bool(duplicates),
                duplicate_episodes=duplicates,
                allow_bonus_specials=False,
            )
            if tmdb_order_evidence and status == "review_needed" and tmdb_order_evidence.get("explanation"):
                dup_suffix = ""
                if duplicates:
                    pos_d = [d for d in duplicates if d > 0]
                    if pos_d:
                        dup_suffix = f"；第 {','.join(map(str, pos_d))} 集另有重复版本"
                detail = f"{tmdb_order_evidence['explanation']}{dup_suffix}"
            if outlier_nums:
                detail = f"{detail}（已自动隔离断崖集: {outlier_nums}）"
            if pending_emby_extras and status in ("archive_ready", "period_ready"):
                detail = f"{detail}（识别到 {len(pending_emby_extras)} 个彩蛋/花絮，归档时自动按 Emby 规范智能命名至 extras 目录）"
            if incomplete_seg_eps and status == "download_needed":
                inc_brief = format_incomplete_segments_brief(seg_integrity["incomplete_episodes"])
                detail = f"{detail}（源端 {inc_brief} 缺少完整正片或配对分段，已自动归入缺集待补）"

            archive_target = ""
            archive_verified = False
            archive_items = []
            actual = None
            alias = False
            extra_archive_targets: list[dict[str, Any]] = []
            multi_archive_dirs: list[str] = []
            archived_eps_this_season: list[int] = []
            if archive_root:
                if confirmed_target_dir:
                    if normalize_dir_path(season_path) == normalize_dir_path(show_path):
                        archive_target = confirmed_target_dir
                    else:
                        archive_target = f"{confirmed_target_dir}/{posixpath.basename(normalize_dir_path(season_path))}"
                else:
                    archive_target = compute_archive_target(show_path, season_path, archive_root, global_source_root)

            missing: list[int] = []
            if total_eps and total_eps > 0:
                missing = [ep for ep in range(1, total_eps + 1) if ep not in recognized]

            dual_archive_info: dict[str, Any] = {}
            mediaserver_check: dict[str, Any] = {}
            if archive_target and not identity_conflict:
                mapped_targets_arg = None
                if active_mapping:
                    mapped_targets_arg = [{
                        "tmdb_id": active_mapping.get("target_tmdb_id"),
                        "season": int(active_mapping.get("target_season") or 1),
                        "aliases": [
                            active_mapping.get("target_title") or "",
                            active_mapping.get("target_original_title") or "",
                            *(active_mapping.get("archive_aliases") or []),
                        ],
                    }]
                try:
                    actual, alias = await _find_archive_season(
                        cd2_client, archive_show_cache, archive_target, season_num,
                        tmdb_match if season_path != show_path else None,
                        mapped_targets=mapped_targets_arg,
                        extra_targets_out=extra_archive_targets,
                        confirmed_target_dir=confirmed_target_dir,
                        multi_archive_dirs_out=multi_archive_dirs,
                        archive_root=archive_root,
                    )
                    if multi_archive_dirs:
                        tid_label = show_tid_str or (tmdb_match.group(1) if tmdb_match else "?")
                        status = "archive_check"
                        detail = (
                            f"归档库同一 TMDB ID ({tid_label}) 存在多个（{len(multi_archive_dirs)} 个）目录，"
                            "已归并到组级复核卡，确认目标目录前暂停写入与删除。"
                        )
                        if show_tid_str.isdigit():
                            same_cat_multi = [
                                mp_dir for mp_dir in multi_archive_dirs
                                if resolve_category_key(mp_dir, global_source_root, archive_root) == show_cat_key
                            ]
                            if same_cat_multi:
                                arc_entries = [
                                    build_physical_dir_entry(
                                        side="archive",
                                        category=show_cat_key,
                                        show_path=mp_dir,
                                        tmdb_id=show_tid_str,
                                    )
                                    for mp_dir in same_cat_multi
                                ]
                                async with lock:
                                    physical_dir_entries_by_key.setdefault((show_cat_key, show_tid_str), []).extend(arc_entries)
                    archived_eps: set[int] = set()
                    is_cross_category_archive = False
                    arc_segmented_verified = False
                    if actual:
                        archive_target = actual
                        archive_items = await cd2_client.list_files(actual)
                        for item in archive_items:
                            if item["isDirectory"] or not is_video_file(item["name"]):
                                continue
                            ep = parse_episode(item["name"], item["path"], item.get("size", 0))
                            if _verified_video(ep, season_num) or (
                                ep.file_size_bytes > 0
                                and ep.season_number in (None, season_num)
                                and is_slot_eligible_derivative(ep)
                            ):
                                archived_eps.update(
                                    e for e in ep.episode_numbers
                                    if isinstance(e, int) and e > 0 and (not total_eps or e <= total_eps or _verified_video(ep, season_num))
                                )
                        if total_eps and total_eps > 0 and archive_items:
                            arc_unit_check = count_effective_segmented_units(archive_items, season_num)
                            if (
                                arc_unit_check.get("contiguous")
                                and not arc_unit_check.get("has_incomplete")
                                and arc_unit_check.get("has_paired_parts")
                                and int(arc_unit_check.get("unit_count") or 0) >= int(total_eps)
                            ):
                                arc_segmented_verified = True
                                archived_eps.update(range(1, int(total_eps) + 1))
                            else:
                                arc_parts_map = (info.get("parts") or {}) if info else {}
                                if any(any(v) for v in arc_parts_map.values()):
                                    arc_p_tot = len(arc_parts_map)
                                    if db_tot and db_tot > arc_p_tot and (info.get("bound") or db_tot > (tmdb_tot or 0)):
                                        arc_p_tot = db_tot
                                    arc_reg_parsed = [
                                        parse_episode(it["name"], it["path"], it.get("size", 0))
                                        for it in archive_items
                                        if not it["isDirectory"] and is_video_file(it["name"])
                                    ]
                                    arc_reg_only = [ep_a for ep_a in arc_reg_parsed if _verified_video(ep_a, season_num)]
                                    arc_whole_ver = bool(
                                        season_finished
                                        and arc_p_tot > 0
                                        and (
                                            (db_tot and db_tot == arc_p_tot)
                                            or (
                                                len(arc_reg_only) >= arc_p_tot
                                                and all(ep_a.segment_part is None for ep_a in arc_reg_only)
                                                and set(range(1, arc_p_tot + 1)) <= {e for ep_a in arc_reg_only for e in ep_a.episode_numbers}
                                            )
                                        )
                                    )
                                    arc_p_struct = diagnose_periods_structured(
                                        archive_items,
                                        season_num,
                                        arc_parts_map,
                                        info.get("ordinals", {}) if info else {},
                                        arc_p_tot,
                                        season_finished,
                                        False,
                                        douban_total=db_tot,
                                        whole_period_verified=arc_whole_ver,
                                    )
                                    if arc_p_struct.get("period_complete") or (arc_p_struct.get("result") or (None,))[0] == "period_ready":
                                        arc_segmented_verified = True
                                        archived_eps.update(range(1, int(total_eps) + 1))
                        archived_eps_this_season = sorted(archived_eps)
                        actual_show_dir = (
                            normalize_dir_path(actual)
                            if normalize_dir_path(season_path) == normalize_dir_path(show_path)
                            else posixpath.dirname(normalize_dir_path(actual))
                        )
                        actual_cat_key = resolve_category_key(actual_show_dir, global_source_root, archive_root)
                        is_cross_category_archive = bool(actual_cat_key != show_cat_key)
                        if show_tid_str.isdigit() and not is_cross_category_archive:
                            async with lock:
                                physical_dir_entries_by_key.setdefault((show_cat_key, show_tid_str), []).append(
                                    build_physical_dir_entry(
                                        side="archive",
                                        category=show_cat_key,
                                        show_path=actual_show_dir,
                                        tmdb_id=show_tid_str,
                                        seasons=[season_num],
                                        episodes_by_season={str(season_num): archived_eps_this_season},
                                    )
                                )

                    mapped_archive_eps: set[int] = set()
                    mapped_archive_items: list[dict] = []
                    for mt in extra_archive_targets:
                        mpath = mt["path"]
                        if actual and mpath == actual:
                            continue
                        mitems = await cd2_client.list_files(mpath)
                        mapped_archive_items.extend(mitems)
                        for item in mitems:
                            if item["isDirectory"] or not is_video_file(item["name"]):
                                continue
                            ep = parse_episode(item["name"], item["path"], item.get("size", 0))
                            if _verified_video(ep, int(mt["season"])):
                                local_eps = translate_search_to_local_episodes(ep.episode_numbers, active_mapping)
                                mapped_archive_eps.update(local_eps)

                    if mapped_archive_eps:
                        archived_eps.update(mapped_archive_eps)

                    if actual or extra_archive_targets:
                        if incomplete_seg_eps and archive_items:
                            comb_seg = analyze_regular_segment_integrity(
                                season_files + archive_items, season_num, total_eps, require_positive_size=True
                            )
                            resolved_eps = incomplete_seg_eps - set(comb_seg["incomplete_episodes"].keys())
                            if resolved_eps:
                                recognized = sorted(set(recognized) | resolved_eps)
                                incomplete_seg_eps -= resolved_eps
                        source_eps = set(recognized)
                        source_pos_eps_list = sorted(e for e in source_eps if isinstance(e, int) and e > 0)
                        expected = set(range(1, (total_eps or 0) + 1))
                        combined = source_eps | archived_eps
                        archive_verified = bool(expected) and (expected <= archived_eps or arc_segmented_verified)
                        missing = sorted(expected - combined)

                        def _is_benign_non_regular(ep_item: ParsedEpisode) -> bool:
                            if ep_item.file_size_bytes <= 0 or ep_item.season_number not in (None, season_num):
                                return False
                            if is_slot_eligible_derivative(ep_item) and bool(ep_item.episode_numbers):
                                return True
                            if 0 in (ep_item.episode_numbers or []):
                                return True
                            return any(pe.get("old_name") == ep_item.filename for pe in pending_emby_extras)

                        uncertain_source = (
                            any(ep_item not in regular_episodes and not _is_benign_non_regular(ep_item) for ep_item in parsed_episodes)
                            or any(i["isDirectory"] and not i.get("verified_auxiliary_only") for i in season_files)
                        )
                        dual_archive_info = {
                            "primary_path": actual or "",
                            "mapped_paths": [m["path"] for m in extra_archive_targets],
                            "source_episodes": source_pos_eps_list,
                            "archived_episodes": sorted(archived_eps),
                            "combined_episodes": sorted(combined),
                            "cross_category_archive": bool(is_cross_category_archive),
                        }
                        if actual:
                            s0_content_covered = True
                            if season_num == 0 and parsed_episodes:
                                src_s0_keys = {ep.content_unit_key for ep in parsed_episodes if ep.file_size_bytes > 0}
                                arc_s0_keys = {
                                    parse_episode(it["name"], it["path"], it.get("size", 0)).content_unit_key
                                    for it in archive_items
                                    if not it["isDirectory"] and is_video_file(it["name"]) and int(it.get("size") or 0) > 0
                                }
                                s0_content_covered = bool(src_s0_keys) and (src_s0_keys <= arc_s0_keys)
                            alias_covered = (alias and archive_verified and source_eps and source_eps <= archived_eps
                                             and s0_content_covered
                                             and not pending_emby_extras
                                             and not uncertain_source and actual != season_path
                                             and not any(segment_number(i["name"]) for i in season_files + archive_items))
                            if alias_covered and season_finished:
                                status = "already_archived"
                                detail = (f"按同一 TMDB ID 和季号核实别名归档目录，已齐 {total_eps}/{total_eps} 集。"
                                          f"源端 {len(source_eps)} 集在归档中均有对应正片，可删除本季源端。")
                            elif not source_eps or alias or uncertain_source or actual == season_path or (season_num == 0 and not s0_content_covered):
                                if season_finished or actual == season_path or alias or (season_num == 0 and not s0_content_covered):
                                    status = "archive_check"
                                    official = f"本季资料共 {total_eps} 集" if expected else "资料总集数未知"
                                    coverage = (f"归档库已核实 {len(expected & archived_eps)}/{total_eps} 集"
                                                if expected else f"归档库已识别 {len(archived_eps)} 集")
                                    if season_num == 0 and not s0_content_covered:
                                        coverage += "（特辑/加更文件名与归档现有特辑内容不同，不可按集号直接当覆盖证据）"
                                    if missing:
                                        coverage += f"，两库尚未核实的集号 {missing}"
                                    if actual == season_path:
                                        coverage += "（源端和归档指向同一目录）"
                                    if alias:
                                        coverage += "（按相同 TMDB ID 匹配到别名目录）"
                                    detail = f"{_source_inventory(season_files, parsed_episodes, season_num)}。{official}，{coverage}。"
                                else:
                                    recognized = sorted(combined)
                            elif season_finished and status != "airing":
                                if total_eps and any(n > total_eps for n in source_eps):
                                    status = "review_needed"
                                    detail += "。归档前请核对超出资料范围的视频"
                                elif source_eps <= archived_eps and archive_verified and s0_content_covered and not pending_emby_extras:
                                    status = "already_archived"
                                    detail = f"归档库已包含源端正片集号 {sorted(source_eps)}，可复核源端重复版本"
                                elif expected and not missing and not duplicates:
                                    status = "archive_ready"
                                    detail = f"两库合计已齐，源端含增量集 {sorted(source_eps - archived_eps)}"
                                elif duplicates and not missing:
                                    status = "review_needed"
                                    detail = f"源端存在重复集 {duplicates}，需复核"
                                elif expected:
                                    status = "download_needed"
                                    detail = f"两库合计仍缺 {missing}"
                                recognized = sorted(combined)
                            else:
                                recognized = sorted(combined)
                        else:
                            # 仅命中跨条目独立归档目录（例如 银色恶魔 [tmdbid=323903]/S01）
                            if not archive_target or archive_target == compute_archive_target(show_path, season_path, archive_root, global_source_root):
                                archive_target = extra_archive_targets[0]["path"]
                            if not uncertain_source and season_finished and status != "airing":
                                if source_eps and source_eps <= archived_eps and archive_verified:
                                    status = "already_archived"
                                    detail = f"跨条目归档目录已齐 {total_eps}/{total_eps} 集，已覆盖源端正片 {sorted(source_eps)}"
                                elif expected and not missing and not duplicates:
                                    status = "archive_ready"
                                    detail = f"与跨条目归档目录合并已齐 {total_eps}/{total_eps} 集（跨条目已有 {sorted(archived_eps)}，源端含 {sorted(source_eps - archived_eps)}）"
                                elif duplicates and not missing:
                                    status = "review_needed"
                                    detail = f"跨条目归档已齐，但源端存在重复集 {duplicates}"
                                elif expected:
                                    status = "download_needed"
                                    detail = f"结合跨条目归档目录（已有 {sorted(archived_eps)}），两库合计仍缺 {missing}"
                                recognized = sorted(combined)
                            elif not season_finished:
                                recognized = sorted(combined)
                            elif expected:
                                status = "download_needed" if (missing and season_finished) else "archive_check"
                                detail = f"跨条目归档已识别 {sorted(archived_eps)}；结合源端仍缺 {missing}" if missing else detail
                    elif not recognized and not multi_archive_dirs:
                        inv_desc = _source_inventory(season_files, parsed_episodes, season_num)
                        has_subdirs = any(i["isDirectory"] for i in season_files)
                        can_check_emby = (
                            bool(tmdb_match)
                            and bool(tmdb_id_num)
                            and not parsed_episodes
                            and not has_subdirs
                            and bool(archive_root)
                            and not extra_archive_targets
                            and not identity_conflict
                            and not season_unlisted_on_valid_primary
                            and bool(total_eps and total_eps > 0)
                            and mp_client is not None
                            and callable(getattr(mp_client, "check_mediaserver_exists_remote", None))
                        )
                        if can_check_emby:
                            tid_key = int(tmdb_id_num)
                            if tid_key not in task_ms_cache:
                                task_ms_cache[tid_key] = await mp_client.check_mediaserver_exists_remote(
                                    tid_key,
                                    title=str(primary_work_info.get("name") or ""),
                                    year=str(primary_work_info.get("first_air_date") or "")[:4],
                                    media_type="电视剧",
                                )
                            ms_res = task_ms_cache[tid_key]
                            emby_eps = list((ms_res.get("season_episodes") or {}).get(season_num, []))
                            mediaserver_check = {
                                "checked": bool(ms_res.get("checked")),
                                "server_type": "emby",
                                "season_episodes": emby_eps,
                                "error": str(ms_res.get("error") or ""),
                            }
                            if ms_res.get("checked"):
                                all_covered = sorted(set(recognized) | set(emby_eps))
                                expected_set = set(range(1, total_eps + 1))
                                actual_missing = sorted(expected_set - set(all_covered))
                                if not all_covered:
                                    if season_finished:
                                        status = "download_needed"
                                        missing = list(range(1, total_eps + 1))
                                        detail = (
                                            f"归档库与媒体服务器 (Emby) 均确认第 S{season_num:02d} 季 0 集入库"
                                            f"（{inv_desc}），缺失全部 {total_eps} 集，已自动转入「缺集待补」。"
                                        )
                                    elif (info.get("broadcast_evidence") or {}).get("status") in ("airing", "upcoming") and (info.get("broadcast_evidence") or {}).get("schedule_verified"):
                                        status = "airing"
                                        detail = f"本季已核实仍在连载或待播；{inv_desc}，附件留源，按播期继续跟踪。"
                                    else:
                                        status = "archive_check"
                                        detail = (
                                            f"资料总集数 {total_eps}；未找到对应归档季。{inv_desc}。"
                                            f"媒体服务器 (Emby) 当前同样 0 集，且官方尚未确认本季完结，保留在源目录。"
                                        )
                                elif not actual_missing:
                                    status = "archive_check"
                                    missing = []
                                    detail = (
                                        f"资料总集数 {total_eps}；Emby 媒体库索引显示存在 {len(emby_eps)} 集记录，"
                                        f"但 CD2 源端与归档库均未定位到物理正片（可能为 Emby 索引滞后未刷新，或文件存放于当前归档根之外），已移出补缺待办（转入异常待核实）。"
                                    )
                                elif season_finished:
                                    status = "download_needed"
                                    missing = actual_missing
                                    sample_missing = f"E{actual_missing[0]:02d}–E{actual_missing[-1]:02d}" if len(actual_missing) > 1 and actual_missing == list(range(actual_missing[0], actual_missing[-1] + 1)) else ", ".join(f"E{e:02d}" for e in actual_missing[:4])
                                    detail = (
                                        f"全 {total_eps} 集已播毕；各端已覆盖 {len(all_covered)} 集"
                                        f"（源端 {len(recognized)}、Emby {len(emby_eps)}），实缺 {len(actual_missing)} 集"
                                        f"（{sample_missing}），已转入「缺集待补」。"
                                    )
                                else:
                                    status = "airing"
                                    missing = actual_missing
                                    detail = (
                                        f"连载中：各端已覆盖 {len(all_covered)}/{total_eps} 集，"
                                        f"尚缺 {len(actual_missing)} 集，留源保留。"
                                    )
                            else:
                                status = "archive_check"
                                err_hint = mediaserver_check["error"] or "未连接"
                                detail = (
                                    f"资料总集数 {total_eps or '未知'}；未找到对应归档季。{inv_desc}。"
                                    f"（媒体服务器 Emby 核查未完成: {err_hint}）"
                                )
                        else:
                            status = "archive_check"
                            detail = f"资料总集数 {total_eps or '未知'}；未找到对应归档季。{inv_desc}。"
                    elif alias and status == "archive_ready" and not multi_archive_dirs:
                        status = "archive_check"
                        detail = "归档分类中存在同 TMDB ID 的别名目录，但未找到对应季，需核对归档位置。"
                except Exception as arc_err:
                    status = "archive_check"
                    detail = f"归档季核对未完成：{arc_err}。资料总集数 {total_eps or '未知'}，源端已识别 {len(recognized)} 集。"
                    log.warning("归档季核对未完成 %s: %s", archive_target, arc_err)

            parts = info.get("parts") or {}
            segmented = any(any(v) for v in parts.values())
            period_evidence = {}
            if segmented and status != "archive_check" and not identity_conflict:
                period_total = len(parts)
                if db_tot and db_tot > period_total and (info.get("bound") or db_tot > (tmdb_tot or 0)):
                    period_total = db_tot
                    season_finished = info.get("douban_finished", False)

                # 判断是否具备整期发行版自动核验依据（如豆瓣总期数一致，或本地所有正片均无分段标记且1..period_total齐全）
                whole_period_verified = bool(
                    season_finished
                    and period_total > 0
                    and (
                        (db_tot and db_tot == period_total)
                        or (
                            len(regular_episodes) >= period_total
                            and all(ep.segment_part is None for ep in regular_episodes)
                            and set(range(1, period_total + 1)) <= {e for ep in regular_episodes for e in ep.episode_numbers}
                        )
                    )
                )

                # 分别核验源端与归档端覆盖情况，避免混淆两端独有内容
                src_period_struct = diagnose_periods_structured(
                    season_files, season_num, parts,
                    info.get("ordinals", {}), period_total, season_finished, False,
                    douban_total=db_tot,
                    whole_period_verified=whole_period_verified,
                )
                src_period = src_period_struct.get("result")
                arc_period = diagnose_periods(
                    archive_items, season_num, parts,
                    info.get("ordinals", {}), period_total, season_finished, True,
                    douban_total=db_tot,
                    whole_period_verified=whole_period_verified,
                ) if archive_items else None

                period_struct = diagnose_periods_structured(
                    season_files + archive_items, season_num, parts,
                    info.get("ordinals", {}), period_total, season_finished, bool(actual),
                    archive_files=archive_items if actual else None,
                    douban_total=db_tot,
                    whole_period_verified=whole_period_verified,
                )
                period = period_struct.get("result")
                if period:
                    status, detail, missing, recognized = period
                    if status == "period_ready" and alias and not actual:
                        status, detail = "archive_check", "同作品的别名归档目录缺少本季。请核对归档位置后重新初检。"
                    total_eps = period_total
                    if info.get("partial_listing") and not db_tot and status == "airing":
                        total_eps = None
                        partial_note_match = re.findall(r"第\s*\d+\s*期上段已收，下段播期待确认", detail)
                        base_p_detail = f"目前仅取得 {len(parts)} 期的分段资料，全季总期数待公布。"
                        if partial_note_match:
                            base_p_detail = "；".join(partial_note_match) + "；" + base_p_detail
                        detail = base_p_detail
                    duplicates = []
                    edition_note = f"（豆瓣条目 {info['douban_id']} 收录 {db_tot} 集）" if db_tot else ""
                    period_evidence = {
                        "is_segmented": True,
                        "parts_total": len(parts),
                        "mapping": parts,
                        "ordinals": info.get("ordinals") or {},
                        "outcome_kind": period_struct.get("outcome_kind", "ok"),
                        "source_status": src_period[0] if src_period else None,
                        "archive_status": arc_period[0] if arc_period else None,
                        "combined_status": status,
                        "confirmed_missing": missing,
                        "whole_period_verified": whole_period_verified,
                        "partial_period_notes": re.findall(r"第\s*\d+\s*期上段已收，下段播期待确认", detail),
                    }
                else:
                    status = "archive_check"
                    detail = period_struct.get("detail") or "文件内容待识别：目录中存在未核实子目录或未编号视频，请核查具体文件。"
                    period_evidence = {
                        "is_segmented": True,
                        "parts_total": len(parts),
                        "mapping": parts,
                        "ordinals": info.get("ordinals") or {},
                        "outcome_kind": period_struct.get("outcome_kind", "unrecognized_content"),
                        "subdirs": period_struct.get("subdirs") or [],
                        "unrecognized_videos": period_struct.get("unrecognized_videos") or [],
                        "strm_files": period_struct.get("strm_files") or [],
                    }

            # 组装季级播出证据与三组进度 (L01-L09)
            raw_b_ev = dict(info.get("broadcast_evidence") or {})
            b_status = str(raw_b_ev.get("status") or "")
            source_only_pos_eps = sorted({
                ep_n
                for p_ep in regular_episodes
                for ep_n in p_ep.episode_numbers
                if isinstance(ep_n, int) and ep_n > 0 and ep_n not in incomplete_seg_eps
            })
            trailer_or_e00_files = [
                f["name"]
                for f in season_files
                if not f.get("isDirectory")
                and is_video_file(f["name"])
                and (
                    NON_REGULAR_EP_PATTERN.search(f["name"])
                    or any(
                        p_ep.filename == f["name"] and (0 in p_ep.episode_numbers or p_ep.is_special or p_ep.is_extra)
                        for p_ep in parsed_episodes
                    )
                )
            ]
            all_cov_pos = sorted(
                set(source_only_pos_eps)
                | {e for e in archived_eps_this_season if isinstance(e, int) and e > 0}
                | {e for e in (mediaserver_check.get("season_episodes") or []) if isinstance(e, int) and e > 0}
                | {e for e in recognized if isinstance(e, int) and e > 0}
            )
            aired_eps_list = sorted({int(x) for x in (raw_b_ev.get("aired_episodes") or []) if str(x).isdigit() and int(x) > 0})
            today_eps_list = sorted({int(x) for x in (raw_b_ev.get("today_scheduled_episodes") or []) if str(x).isdigit() and int(x) > 0})
            upcoming_eps_list = sorted({int(x) for x in (raw_b_ev.get("upcoming_episodes") or []) if str(x).isdigit() and int(x) > 0})
            undated_eps_list = sorted({int(x) for x in (raw_b_ev.get("undated_episodes") or []) if str(x).isdigit() and int(x) > 0})

            # 今日排播集若已实际收到实物，则证实已播出 (L09)
            if today_eps_list:
                promoted_today = [e for e in today_eps_list if e in all_cov_pos]
                if promoted_today:
                    aired_eps_list = sorted(set(aired_eps_list) | set(promoted_today))
                    today_eps_list = [e for e in today_eps_list if e not in all_cov_pos]
                    if (
                        not raw_b_ev.get("partial_listing")
                        and not upcoming_eps_list
                        and not today_eps_list
                        and not undated_eps_list
                        and total_eps
                        and len(aired_eps_list) >= int(total_eps)
                    ):
                        b_status = "finished"
                        season_finished = True

            has_any_physical_file = any(
                not f.get("isDirectory") for f in (all_items if is_virtual_missing_season else season_files)
            )
            if b_status == "upcoming" and has_any_physical_file and not identity_conflict and not multi_archive_dirs:
                status = "airing"
                season_finished = False
                recognized = [e for e in recognized if isinstance(e, int) and e > 0]
                missing = []
                next_ad = raw_b_ev.get("next_air_date") or ""
                detail = "待首播 · 正片尚未播出"
                if next_ad:
                    detail += f"（预计 {next_ad} 首播）"
                if trailer_or_e00_files:
                    detail += f"；先导片/预告 {len(trailer_or_e00_files)} 个已单列"
                detail += "。文件保留在源目录，本轮无需操作。"
            elif (
                b_status == "evidence_pending"
                and not identity_conflict
                and not multi_archive_dirs
                and status not in ("archive_check", "unknown")
                and not (status == "airing" and segmented and raw_b_ev.get("partial_listing"))
                and not (source_total_conflict_info and source_total_conflict_info.get("tail_deferred") and missing)
            ):
                status = "period_review"
                season_finished = False
                missing = []
                pend_reason = raw_b_ev.get("missing_evidence_reason") or "欠缺本季播期或终集依据"
                detail = f"播期资料待核实：{pend_reason}。源端已识别 {len(source_only_pos_eps)} 集正片，文件保留在源目录。"
            elif b_status == "airing" and not identity_conflict and not multi_archive_dirs:
                season_finished = False
                uncollected_aired = sorted(set(aired_eps_list) - set(all_cov_pos))
                missing = uncollected_aired
                if not segmented and status == "airing" and (aired_eps_list or upcoming_eps_list or today_eps_list):
                    coll_aired_cnt = len(set(aired_eps_list) & set(all_cov_pos))
                    aired_cnt = len(aired_eps_list)
                    upc_cnt = len(upcoming_eps_list)
                    if aired_cnt > 0 and not uncollected_aired:
                        detail = f"已播 {aired_cnt} 集，已收齐（已收 {coll_aired_cnt} 集）；后续 {upc_cnt} 集待播。"
                    elif aired_cnt > 0:
                        uncoll_txt = "、".join(f"E{e:02d}" for e in uncollected_aired[:6])
                        detail = f"已播 {aired_cnt} 集，已收 {coll_aired_cnt} 集（已播未见：{uncoll_txt}）；后续 {upc_cnt} 集待播。"
                    else:
                        detail = f"已播 0 集，已收 {len(all_cov_pos)} 集；后续 {upc_cnt} 集待播。"
                    if today_eps_list:
                        t_txt = "、".join(f"E{e:02d}" for e in today_eps_list)
                        detail += f" 今日排播：{t_txt}（待证实播出后计入已播）。"

            broadcast_evidence_payload = {
                **raw_b_ev,
                "status": b_status or ("finished" if season_finished else ("airing" if status == "airing" else "unknown")),
                "schedule_verified": bool(
                    raw_b_ev.get("schedule_verified")
                    and b_status != "evidence_pending"
                    and not (raw_b_ev.get("partial_listing") and not upcoming_eps_list and not today_eps_list and not raw_b_ev.get("continuing_announcement"))
                ),
                "total_unknown": total_eps is None and status == "airing",
                "aired_episodes": aired_eps_list,
                "today_scheduled_episodes": today_eps_list,
                "upcoming_episodes": upcoming_eps_list,
                "undated_episodes": undated_eps_list,
                "uncollected_aired_episodes": sorted(set(aired_eps_list) - (set(source_only_pos_eps) | {int(e) for e in archived_eps_this_season if isinstance(e, int) and e > 0})) if aired_eps_list else [],
                "source_episodes": source_only_pos_eps,
                "archived_episodes": sorted(e for e in archived_eps_this_season if isinstance(e, int) and e > 0),
                "emby_episodes": sorted(e for e in (mediaserver_check.get("season_episodes") or []) if isinstance(e, int) and e > 0),
                "covered_episodes": all_cov_pos,
                "trailer_or_e00_files": trailer_or_e00_files,
                "season_year": str(raw_b_ev.get("season_year") or (info.get("season_year") if info else "") or ""),
                "episode_titles": dict(raw_b_ev.get("episode_titles") or (info.get("episode_titles") if info else {}) or {}),
            }

            if status == "review_needed" and total_eps:
                overflow = [e.filename for e in regular_episodes if any(n > total_eps for n in e.episode_numbers)]
                if overflow:
                    detail += " 请核对越界文件：" + "、".join(overflow[:3]) + "。"
            from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp, is_standard_scrape_asset
            attachments = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".tbn", ".svg", ".xml"}
            source_root_followup_flag = False
            pure_show_root_shell_flag = False

            def _is_pure_scrape_or_junk(f_item: dict) -> bool:
                if f_item.get("isDirectory"):
                    return False
                fname = str(f_item.get("name") or "")
                return (
                    PurePosixPath(fname).suffix.lower() in attachments
                    or is_standard_scrape_asset(fname)
                    or is_ignorable_junk_or_scrape_temp(fname)
                )

            if (
                status == "archive_check"
                and season_finished
                and actual
                and normalize_dir_path(actual) != normalize_dir_path(season_path)
                and not parsed_episodes
            ):
                if is_virtual_missing_season and (archive_verified or len(archived_eps) > 0):
                    root_check_items = [
                        it for it in all_items
                        if not (it.get("isDirectory") and (it.get("name") in _SKIP_DIRS or it.get("name") == "合并保留"))
                    ]
                    if all(_is_pure_scrape_or_junk(it) for it in root_check_items):
                        status = "already_archived"
                        source_root_followup_flag = True
                        pure_show_root_shell_flag = True
                        if archive_verified and total_eps:
                            detail = (
                                f"归档库全 {total_eps}/{total_eps} 集正片已齐，本季源目录已清理、仅剩剧集外层刮削外壳，"
                                "可执行「继续清理剧集外层」回收残留目录。"
                            )
                        else:
                            detail = (
                                f"本季源目录已移走、仅剩剧集外层标准刮削外壳；同分类归档库已核实存在 {len(archived_eps)} 个有效剧集编号媒体，"
                                "可生成剧根级收尾预览核验后回收残留目录。"
                            )
                elif nested_info and not nested_info.get("has_sibling_other_dirs") and (archive_verified or len(archived_eps) > 0):
                    outer_files_only = [
                        it for it in (nested_info.get("outer_entries") or [])
                        if not it.get("isDirectory")
                    ]
                    inner_files_only = [
                        it for it in all_items
                        if not it.get("isDirectory")
                    ]
                    if (
                        not loose_files
                        and all(_is_pure_scrape_or_junk(f) for f in season_files)
                        and all(_is_pure_scrape_or_junk(f) for f in inner_files_only)
                        and all(_is_pure_scrape_or_junk(f) for f in outer_files_only)
                    ):
                        status = "already_archived"
                        source_root_followup_flag = True
                        detail = (
                            f"同 TMDB ID 祖孙目录嵌套（顶层：{show_name}，内层：{inner_show_name}），"
                            f"源端内外层均仅剩刮削附件且归档剧根已核实对应季度媒体，可按由内到外顺序预览收尾。"
                        )
                elif archive_verified and all(_is_pure_scrape_or_junk(f) for f in season_files):
                    status = "already_archived"
                    if alias:
                        detail = (
                            f"已按同一 TMDB ID 核实归档库目录（{actual}）全 {total_eps}/{total_eps} 集正片已齐；"
                            "当前源季仅残留元数据附件（无视频文件），可执行「清理已归档源端」回收残留目录。"
                        )
                    else:
                        detail = (
                            f"归档库全 {total_eps}/{total_eps} 集正片已齐，"
                            "当前源季仅残留元数据附件（无视频文件），可执行「清理已归档源端」回收残留目录。"
                        )
            if status == "archive_check":
                if not parsed_episodes and not any(i["isDirectory"] for i in season_files):
                    detail += " 源端仅见附件，未找到正片文件。"
                elif parsed_episodes and all(ep.is_special or ep.is_extra for ep in parsed_episodes):
                    detail += " 源端仅含花絮或特别篇，尚未定位正片。"
                elif archive_verified:
                    detail += " 归档已有对应集号，源端仍有未核实内容（如分段、子目录或异常文件）。"

            # 明确区分“查询失败”“季未收录”“季存在集数未公布”的元数据状态
            meta_status = "ok"
            if active_mapping:
                meta_status = "mapped"
            present_list_check = (
                primary_work_info.get("seasons_present")
                or sorted(sn for sn in tmdb_seasons_data if sn > 0)
            )
            if total_eps is None and not identity_conflict and status != "airing":
                if (meta_evidence.get("fetch_failed") or mapped_fetch_failed) and not info.get("stale_cache_reused"):
                    meta_status = "fetch_failed"
                    if status != "archive_check":
                        status = "unknown"
                        detail = f"元数据查询失败（{meta_evidence.get('meta_error') or '请求超时或接口异常'}），请稍后重新核算/重试（未覆盖历史核实记录）。"
                    else:
                        detail += f"（元数据查询失败：{meta_evidence.get('meta_error') or '请求超时'}）"
                elif info.get("episodes_tba"):
                    meta_status = "episodes_tba"
                    if status != "archive_check":
                        status = "unknown"
                        detail = f"已找到第 S{season_num:02d} 季条目，但官方总集数尚未公布（待定/TBA），暂不借用其他季集数或盲推缺集。"
                elif primary_work_valid and not active_mapping and present_list_check and season_num not in present_list_check:
                    meta_status = "not_listed"
                    present_text = "、".join(f"S{s:02d}" for s in present_list_check)
                    unlisted_note = (
                        f"主条目 TMDB {tmdb_id_num or '?'} 仅收录 {present_text}，"
                        f"当前季表未收录 S{season_num:02d}（存在跨作品或季号错配疑点），请人工核对片源来源。"
                    )
                    if status != "archive_check":
                        status = "unknown"
                        detail = unlisted_note
                    else:
                        detail += f" {unlisted_note}"
                else:
                    meta_status = "no_candidate"

            if info.get("candidate_id") and not active_mapping:
                # 无显式 ID 的自愈候选也可能在文件解析之后产生，仍须隔离。
                meta_evidence.setdefault("candidates", []).append({
                    "tmdb_id": info["candidate_id"], "season_number": season_num,
                    "episode_count": total_eps, "result": "reference_only",
                    "reason": "自动校准候选尚未确认作品对应关系",
                })
                total_eps = None
                season_finished = False
                edition_note = ""
                broadcast_evidence_payload.update(status="evidence_pending", schedule_verified=False, total_unknown=True)
            reference_candidates = unverified_metadata_candidates(meta_evidence, tmdb_id_num, season_num)
            if reference_candidates and not total_eps and not active_mapping and not identity_conflict:
                status = "unknown"
                meta_status = "metadata_unverified"
                detail = metadata_reference_note(tmdb_id_num, season_num, reference_candidates, recognized)
                missing = []

            if identity_conflict:
                status = "identity_review"
                detail = identity_conflict["message"]
                missing = []
                meta_status = identity_conflict.get("kind") or "identity_conflict"

            if split_review_note and meta_status == "ok" and not identity_conflict and status in (
                "download_needed", "archive_ready", "already_archived", "review_needed"
            ):
                status, missing = "period_review", []
                detail = split_review_note + "。暂缓本季补缺与归档，保留全部版本。"
                edition_note = ""
                broadcast_evidence_payload["uncollected_aired_episodes"] = []

            if edition_note:
                detail += edition_note

            from app.core.manual_confirmation import (
                compute_asset_fingerprint,
                evaluate_confirmation_outcome,
                resolve_active_manual_confirmation,
            )

            file_sigs = [
                f"{f.get('name')}:{f.get('size', 0)}"
                for f in season_files
                if not f.get("isDirectory")
            ]

            # 统一内容等价组内存预分析（G01-G05, G26）：区分真重复副本 vs 不同内容/剪辑版本共存
            review_plan_preview: dict[str, Any] = {}
            review_resolution: dict[str, Any] = {}
            if season_files and not identity_conflict:
                try:
                    _rp = generate_review_clean_plan(
                        files=season_files,
                        season_number=season_num,
                        total_episodes=int(total_eps or max(recognized, default=0) or 0),
                    )
                    review_plan_preview = {
                        "plan_id": _rp.get("plan_id") or "",
                        "rules_version": _rp.get("rules_version") or "v2.5.45",
                        "can_clean": bool(_rp.get("can_clean")),
                        "to_delete_count": len(_rp.get("to_delete") or []),
                        "reclaimable_bytes": int(_rp.get("reclaimable_bytes") or 0),
                        "version_note": str(_rp.get("version_note") or ""),
                        "reason": str(_rp.get("reason") or ""),
                        "all_distinct_retained": bool(_rp.get("all_distinct_retained")),
                        "distinct_retention_note": str(_rp.get("distinct_retention_note") or ""),
                    }
                    if _rp.get("all_distinct_retained") and not _rp.get("can_clean"):
                        # 全部同集多文件经内容等价判定属于不同内容/剪辑版本 -> 消除分流循环 (G26)
                        raw_dups_preserved = list(duplicates)
                        duplicates = []
                        if status == "review_needed":
                            re_st, re_det = diagnose_season(
                                recognized=recognized,
                                total_episodes=total_eps,
                                season_finished=season_finished,
                                has_duplicates=False,
                                duplicate_episodes=[],
                                allow_bonus_specials=False,
                            )
                            status = re_st
                            detail = f"{re_det}（{_rp.get('distinct_retention_note') or '多内容版本均已保留'}）"
                            if incomplete_seg_eps and status == "download_needed":
                                inc_brief = format_incomplete_segments_brief(seg_integrity["incomplete_episodes"])
                                detail += f"（源端 {inc_brief} 缺少完整正片，已归入缺集待补）"
                        review_resolution = {
                            "all_distinct_retained": True,
                            "raw_duplicate_episodes": raw_dups_preserved,
                            "note": _rp.get("distinct_retention_note") or "多内容版本均已保留",
                        }
                except Exception as _rp_err:
                    log.debug("预分析复核清理计划异常: %s", _rp_err)

            asset_fp = compute_asset_fingerprint(
                recognized_episodes=recognized,
                duplicate_episodes=duplicates,
                local_episode_count=len(parsed_episodes),
                file_signatures=file_sigs,
                archived_episodes=list(archived_eps_this_season),
                total_episodes=total_eps,
                season_finished=season_finished,
                meta_status=meta_status,
                broadcast_status=broadcast_evidence_payload.get("status") or "",
            )
            if review_resolution:
                review_resolution["fingerprint"] = asset_fp

            _source_fusion_payload = dict(info.get("source_fusion") or ({"douban_lookup": {
                "status": "failed" if any(d.get("status") == "failed" for d in meta_evidence.get("rejected_douban", [])) else "not_adopted",
                "attempts": meta_evidence.get("rejected_douban", [])[-32:],
            }} if meta_evidence.get("rejected_douban") else {}))
            _ev_neodb_lookup = (meta_evidence.get("neodb_lookups") or {}).get(season_num)
            if isinstance(_ev_neodb_lookup, dict) and "neodb_lookup" not in _source_fusion_payload:
                _source_fusion_payload["neodb_lookup"] = _ev_neodb_lookup

            _neodb_lk_for_prov = _source_fusion_payload.get("neodb_lookup") if isinstance(_source_fusion_payload.get("neodb_lookup"), dict) else {}
            _unit_kind = (
                "period"
                if (
                    bool(segmented)
                    or bool((period_evidence or {}).get("is_segmented"))
                    or status in ("period_missing", "period_ready")
                )
                else "episode"
            )
            if _neodb_lk_for_prov.get("status") == "bridged_douban":
                _total_ep_source = "douban_bridge"
            elif _neodb_lk_for_prov.get("status") == "adopted" and _neodb_lk_for_prov.get("adopted_basis") in ("neodb_snapshot", "neodb_incomplete_patch"):
                _total_ep_source = str(_neodb_lk_for_prov.get("adopted_basis"))
            elif _source_fusion_payload.get("douban_id") and not info.get("tmdb_total"):
                _total_ep_source = "douban"
            elif mp_pack_ev and mp_pack_ev.get("count") and not info.get("tmdb_total"):
                _total_ep_source = "mp_pack"
            elif total_eps and (info.get("total") or info.get("tmdb_total")):
                _total_ep_source = "tmdb"
            else:
                _total_ep_source = "unknown"
            _identity_basis = (
                "manual_mapping"
                if active_mapping
                else ("tmdb_binding" if (tmdb_id_num and bool(info.get("total") and not info.get("candidate_id"))) else "unverified")
            )
            _broadcast_basis = str(broadcast_evidence_payload.get("source") or ("schedule_verified" if broadcast_evidence_payload.get("schedule_verified") else "unknown"))
            _last_ok_read_at = (
                datetime.now(timezone.utc).isoformat(timespec="seconds")
                if status != "read_failed"
                else ""
            )

            evidence_payload = {
                "meta_status": meta_status,
                "metadata_binding_verified": bool(active_mapping or (info.get("total") and not info.get("candidate_id"))),
                "unit_kind": _unit_kind,
                "source_only_episodes": list(source_only_pos_eps),
                "video_file_count": len(video_items),
                "tmdb_total": int(tmdb_tot) if (tmdb_tot and str(tmdb_tot).isdigit() and int(tmdb_tot) > 0) else None,
                "douban_total": int(db_tot) if (db_tot and str(db_tot).isdigit() and int(db_tot) > 0) else None,
                "douban_bound": bool(info.get("bound")) if info else False,
                "episodes_from_mp": bool(info.get("episodes_from_mp")) if info else False,
                "raw_episodes_brief": list(info.get("raw_episodes_brief") or [])[:60] if info else [],
                "season_year": str(info.get("season_year") or "") if info else "",
                "episode_titles": dict(info.get("episode_titles") or {}) if info else {},
                "evidence_provenance": {
                    "identity_basis": _identity_basis,
                    "total_episodes_source": _total_ep_source,
                    "broadcast_basis": _broadcast_basis,
                    "last_successful_read_at": _last_ok_read_at,
                },
                "asset_fingerprint": asset_fp,
                "source_total_conflict": source_total_conflict_info,
                "source_fusion": _source_fusion_payload,
                "review_plan_preview": review_plan_preview,
                "review_resolution": review_resolution,
                "segment_integrity": seg_integrity if (seg_integrity.get("has_any_segment_tag") or seg_integrity.get("incomplete_episodes")) else {},
                "meta_error": meta_evidence.get("meta_error") or "",
                "stale_cache_reused": bool(info.get("stale_cache_reused")),
                "matched_work": (
                    {
                        "tmdb_id": active_mapping.get("target_tmdb_id"),
                        "name": mapped_work_info.get("name") or active_mapping.get("target_title") or "",
                        "original_name": mapped_work_info.get("original_name") or active_mapping.get("target_original_title") or "",
                        "status": mapped_work_info.get("status") or active_mapping.get("expected_status") or "",
                        "seasons_present": mapped_work_info.get("seasons_present") or [],
                        "douban_id": active_mapping.get("target_douban_id") or "",
                    }
                    if active_mapping
                    else {
                        "tmdb_id": tmdb_id_num,
                        "name": primary_work_info.get("name") or "",
                        "original_name": primary_work_info.get("original_name") or "",
                        "en_name": primary_work_info.get("en_name") or "",
                        "aliases": list(primary_work_info.get("aliases") or []),
                        "status": primary_work_info.get("status") or "",
                        "seasons_present": primary_work_info.get("seasons_present") or sorted(sn for sn in tmdb_seasons_data if sn > 0),
                    }
                ),
                "candidates": (meta_evidence.get("candidates") or [])[:8],
                "release_evidence": {
                    "dominant_release_title": release_signals.get("dominant_release_title") or "",
                    "distinct_release_titles": release_signals.get("distinct_release_titles") or [],
                    "raw_release_titles": release_signals.get("raw_release_titles") or [],
                    "release_title_bridged": bool(release_signals.get("release_title_bridged")),
                    "release_years": release_signals.get("release_years") or [],
                    "platform_tags": release_signals.get("platform_tags") or [],
                    "sample_files": release_signals.get("sample_files") or [],
                    "explicit_file_tmdb_conflicts": release_signals.get("explicit_file_tmdb_conflicts") or [],
                    "mixed_works": bool(release_signals.get("mixed_works")),
                },
                "dual_archive_info": dual_archive_info,
                "mediaserver_check": mediaserver_check,
                "period_evidence": period_evidence,
                "broadcast_evidence": broadcast_evidence_payload,
                **({"mp_pack_evidence": mp_pack_ev} if mp_pack_ev else {}),
                **({"tmdb_order_evidence": tmdb_order_evidence} if tmdb_order_evidence else {}),
                **({"raw_tmdb_total": int(info["raw_tmdb_total"])} if info and info.get("raw_tmdb_total") else {}),
                **({"filtered_non_regular_episodes": list(info["filtered_non_regular_episodes"])} if info and info.get("filtered_non_regular_episodes") else {}),
                **({"emby_extras_plan": pending_emby_extras} if pending_emby_extras else {}),
                **({"source_root_followup": True} if source_root_followup_flag else {}),
                **({"is_pure_show_root_shell": True} if pure_show_root_shell_flag else {}),
                **(
                    {
                        "nested_hierarchy": {
                            "is_nested_same_id": True,
                            "outer_show_path": str(nested_info.get("outer_show_path") or show_path),
                            "outer_show_name": str(nested_info.get("outer_show_name") or show_name),
                            "inner_show_path": normalize_dir_path(inner_show_path),
                            "inner_show_name": inner_show_name,
                            "has_sibling_other_dirs": bool(nested_info.get("has_sibling_other_dirs")),
                        }
                    }
                    if nested_info
                    else {}
                ),
            }

            if db is not None:
                manual_conf = await resolve_active_manual_confirmation(
                    db,
                    tmdb_id=tmdb_id_num,
                    season_number=season_num,
                    season_path=season_path,
                    show_path=show_path,
                )
                if manual_conf:
                    emby_eps = (
                        list(mediaserver_check.get("season_episodes") or [])
                        if mediaserver_check.get("trusted_match") is not False
                        else []
                    )
                    m_outcome = evaluate_confirmation_outcome(
                        conf=manual_conf,
                        tmdb_id=tmdb_id_num,
                        season_number=season_num,
                        recognized_episodes=recognized,
                        archived_episodes=list(archived_eps_this_season),
                        emby_episodes=emby_eps,
                        duplicate_episodes=duplicates,
                        current_total_episodes=total_eps,
                        current_season_finished=season_finished,
                        current_status=status,
                        current_status_detail=detail,
                        evidence=evidence_payload,
                        conflict=identity_conflict,
                    )
                    status = m_outcome["status"]
                    detail = m_outcome["status_detail"]
                    total_eps = m_outcome["total_episodes"]
                    season_finished = m_outcome["season_finished"]
                    missing = m_outcome["missing_episodes"]
                    if m_outcome.get("identity_cleared"):
                        if isinstance(identity_conflict, dict) and identity_conflict.get("blocking") and identity_conflict.get("kind") != "mixed_works":
                            identity_conflict = {**identity_conflict, "blocking": False, "resolved_by_manual_confirmation": True}
                        evidence_payload["meta_status"] = "manual_confirmed" if total_eps else "total_episodes_pending"
                    _ev_prov = dict(evidence_payload.get("evidence_provenance") or {})
                    if manual_conf.get("identity_confirmed") or manual_conf.get("confirmed_tmdb_id"):
                        _ev_prov["identity_basis"] = "manual_confirmation"
                    if manual_conf.get("confirmed_total_episodes"):
                        _ev_prov["total_episodes_source"] = "manual_confirmation"
                    if manual_conf.get("broadcast_status") in ("finished", "airing"):
                        _ev_prov["broadcast_basis"] = "manual_confirmation"
                    evidence_payload["evidence_provenance"] = _ev_prov
                    if manual_conf.get("broadcast_status") == "airing":
                        evidence_payload["broadcast_evidence"] = {
                            **broadcast_evidence_payload,
                            "status": "airing",
                            "schedule_verified": True,
                            "source": "manual_confirmation",
                        }
                    elif manual_conf.get("broadcast_status") == "finished" and not m_outcome["contradiction"].get("has_contradiction"):
                        evidence_payload["broadcast_evidence"] = {
                            **broadcast_evidence_payload,
                            "status": "finished",
                            "schedule_verified": True,
                            "source": "manual_confirmation",
                        }
                    evidence_payload["manual_confirmation"] = {
                        **manual_conf,
                        "contradiction": m_outcome["contradiction"],
                    }

            if not is_virtual_missing_season:
                show_src_seasons.append(season_num)
                show_src_ep_map[str(season_num)] = list(recognized)

            diag = SeasonDiagnosis(
                show_name=show_name,
                show_path=show_path,
                tmdb_id=tmdb_id_num,
                season_number=season_num,
                season_path=season_path,
                total_episodes=total_eps,
                local_episode_count=len(parsed_episodes),
                recognized_episodes=recognized,
                missing_episodes=missing,
                duplicate_episodes=duplicates,
                status=status,
                status_detail=detail,
                archive_target_path=archive_target,
                season_finished=season_finished,
                evidence=evidence_payload,
                conflict=identity_conflict,
                mapping=active_mapping or {},
            )
            diagnosed_seasons.append(diag)

        # 登记本剧集源端物理目录条目及归档分类下同 TMDB ID 存在的物理别名目录（不含尚未建立的预期目录）
        if show_tid_str.isdigit():
            entries_to_add = [
                build_physical_dir_entry(
                    side="source",
                    category=show_cat_key,
                    show_path=show_path,
                    tmdb_id=show_tid_str,
                    stable_id=str(show_item.get("stable_id") or ""),
                    seasons=show_src_seasons,
                    episodes_by_season=show_src_ep_map,
                )
            ]
            if archive_root:
                exp_arch_show = (
                    compute_archive_target(show_path, f"{show_path}/Season 1", archive_root, global_source_root).rsplit("/", 1)[0]
                    if show_path
                    else ""
                )
                arc_cat_dir = posixpath.dirname(normalize_dir_path(exp_arch_show)) if exp_arch_show else ""
                for arc_d in archive_show_cache.get(arc_cat_dir, []) or []:
                    if arc_d.get("isDirectory") and extract_dir_tmdb_id(arc_d.get("name")) == show_tid_str:
                        arc_show_path = normalize_dir_path(arc_d.get("path") or f"{arc_cat_dir}/{arc_d.get('name')}")
                        from app.core.directory_governance import probe_archive_entry_seasons
                        probed_sns, probed_eps = await probe_archive_entry_seasons(cd2_client, arc_show_path)
                        entries_to_add.append(
                            build_physical_dir_entry(
                                side="archive",
                                category=show_cat_key,
                                show_path=arc_show_path,
                                tmdb_id=show_tid_str,
                                stable_id=str(arc_d.get("id") or arc_d.get("fileId") or ""),
                                seasons=probed_sns,
                                episodes_by_season=probed_eps,
                            )
                        )
            async with lock:
                physical_dir_entries_by_key.setdefault((show_cat_key, show_tid_str), []).extend(entries_to_add)
                if isinstance(primary_work_info, dict) and primary_work_info.get("name"):
                    tmdb_meta_by_id.setdefault(show_tid_str, dict(primary_work_info))

        return diagnosed_seasons

    async def _worker(show_item: dict):
        nonlocal completed_shows
        show_name = show_item["name"]

        # 检查停止信号
        if cancelled_tasks and task_id in cancelled_tasks:
            return

        # 检查暂停挂起信号
        if control_event and not control_event.is_set():
            if progress_callback:
                try:
                    await progress_callback(completed_shows, total_shows, show_name, "初检任务已暂停，等待恢复...")
                except Exception:
                    pass
            await control_event.wait()

        if cancelled_tasks and task_id in cancelled_tasks:
            async with lock:
                _mark_show_unscanned(show_item["path"], show_item["name"])
            return

        async with sem:
            if cancelled_tasks and task_id in cancelled_tasks:
                async with lock:
                    _mark_show_unscanned(show_item["path"], show_item["name"])
                return

            seasons = await _inspect_single_show(show_item)

            async with lock:
                result.seasons.extend(seasons)
                completed_shows += 1
                if progress_callback:
                    try:
                        pct = int((completed_shows / total_shows) * 100) if total_shows > 0 else 100
                        await progress_callback(
                            completed_shows,
                            total_shows,
                            show_name,
                            f"正在并行加速分析 ({completed_shows}/{total_shows}): {show_name}",
                        )
                    except Exception:
                        pass

    if show_list:
        tasks = [asyncio.create_task(_worker(item)) for item in show_list]
        await asyncio.gather(*tasks)

    # ── 2.5 初检末尾自动冷却 + 串行补扫 1 轮（针对疑似网络/连接/超时瞬断目录）──
    def _is_inspection_cancelled() -> bool:
        return bool(
            (cancelled_tasks and task_id and task_id in cancelled_tasks)
            or (stop_event is not None and stop_event.is_set())
        )

    recoverable_fds = [
        dict(fd)
        for fd in result.failed_directories
        if isinstance(fd, dict)
        and _is_recoverable_dir_read_error(str(fd.get("error") or ""), str(fd.get("error_kind") or ""))
    ]
    if recoverable_fds and not _is_inspection_cancelled():
        cooldown_sec = max(0.0, float(_TRANSIENT_RETRY_COOLDOWN_SEC))
        log.info(
            "初检末尾检测到 %d 个疑似网络瞬断失败目录，冷却 %.1fs 后自动串行补扫 1 轮...",
            len(recoverable_fds),
            cooldown_sec,
        )
        if progress_callback:
            try:
                await progress_callback(
                    completed_shows,
                    total_shows,
                    "",
                    f"检测到 {len(recoverable_fds)} 个目录瞬断失败，冷却后自动补扫中...",
                )
            except Exception:
                pass
        if cooldown_sec > 0:
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=cooldown_sec)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(cooldown_sec)

        if control_event and not control_event.is_set() and not _is_inspection_cancelled():
            await control_event.wait()

        if not _is_inspection_cancelled():
            show_by_norm: dict[str, dict] = {}
            for s_item in show_list:
                n_sp = normalize_dir_path(s_item.get("path") or "")
                if n_sp:
                    show_by_norm[n_sp] = s_item
                nested = s_item.get("nested_hierarchy") if isinstance(s_item.get("nested_hierarchy"), dict) else None
                if nested and not nested.get("has_sibling_other_dirs") and nested.get("outer_show_path"):
                    n_outer = normalize_dir_path(str(nested.get("outer_show_path") or ""))
                    if n_outer:
                        show_by_norm[n_outer] = s_item

            # 将可恢复失败目录归类为：已有剧集的剧根/季补扫 vs 阶段 1 发现失败目录重扫
            show_retry_targets: dict[str, set[str] | None] = {}  # norm_show_key -> None(整剧) or {norm_season_path}
            show_retry_items: dict[str, dict] = {}
            show_retry_fd_paths: dict[str, set[str]] = {}
            discover_retry_fds: list[dict] = []

            for fd in recoverable_fds:
                fd_path = normalize_dir_path(fd.get("path") or "")
                if not fd_path:
                    continue
                if fd_path in show_by_norm:
                    show_retry_items[fd_path] = show_by_norm[fd_path]
                    show_retry_targets[fd_path] = None
                    show_retry_fd_paths.setdefault(fd_path, set()).add(fd_path)
                    continue
                matched_show_key: str | None = None
                for sk in show_by_norm:
                    if fd_path.startswith(sk + "/"):
                        matched_show_key = sk
                        break
                if matched_show_key is not None:
                    show_retry_items[matched_show_key] = show_by_norm[matched_show_key]
                    if matched_show_key not in show_retry_targets:
                        show_retry_targets[matched_show_key] = {fd_path}
                    elif show_retry_targets[matched_show_key] is not None:
                        show_retry_targets[matched_show_key].add(fd_path)
                    show_retry_fd_paths.setdefault(matched_show_key, set()).add(fd_path)
                else:
                    discover_retry_fds.append(fd)

            def _merge_seasons_dedup(new_seasons: list[SeasonDiagnosis]) -> None:
                if not new_seasons:
                    return
                idx_by_path = {
                    normalize_dir_path(s.season_path): i
                    for i, s in enumerate(result.seasons)
                    if s.season_path
                }
                for ns in new_seasons:
                    np = normalize_dir_path(ns.season_path)
                    if np and np in idx_by_path:
                        result.seasons[idx_by_path[np]] = ns
                    else:
                        if np:
                            idx_by_path[np] = len(result.seasons)
                        result.seasons.append(ns)

            recovered_paths: set[str] = set()
            recovered_error_tokens: set[str] = set()

            # A. 串行补扫已有剧集的失败剧根 / 失败季目录
            for sk, s_item in show_retry_items.items():
                if _is_inspection_cancelled():
                    break
                if control_event and not control_event.is_set():
                    await control_event.wait()
                if _is_inspection_cancelled():
                    break
                retry_item = {k: v for k, v in s_item.items() if k != "entries"}
                t_paths = show_retry_targets.get(sk)
                expected_paths = show_retry_fd_paths.get(sk) or set()
                if progress_callback:
                    try:
                        await progress_callback(
                            completed_shows,
                            total_shows,
                            str(retry_item.get("name") or ""),
                            f"正在自动补扫瞬断目录: {retry_item.get('name') or sk}",
                        )
                    except Exception:
                        pass
                # 补扫前临时清除待重扫路径的旧 read_failed，由本轮真实结果决定是否仍失败
                for ep in expected_paths:
                    old_st = result.directory_states.get(ep)
                    if isinstance(old_st, dict) and old_st.get("state") == "read_failed":
                        old_st["state"] = "retrying"
                new_seasons = await _inspect_single_show(retry_item, target_season_paths=t_paths)
                _merge_seasons_dedup(new_seasons)
                for ep in expected_paths:
                    st = result.directory_states.get(ep)
                    if isinstance(st, dict) and st.get("state") in ("verified_non_empty", "verified_empty"):
                        recovered_paths.add(ep)
                        recovered_error_tokens.add(ep)
                        s_nm = str(retry_item.get("name") or "")
                        if s_nm:
                            ep_base = posixpath.basename(ep)
                            sn_parsed = _parse_season_number(ep_base)
                            if sn_parsed is not None:
                                recovered_error_tokens.add(f"扫描 {s_nm}/S{sn_parsed:02d} 失败:")
                            else:
                                recovered_error_tokens.add(f"扫描 {s_nm} 失败:")
                    elif isinstance(st, dict) and st.get("state") == "retrying":
                        # 若目录在补扫时未再触发 list_files（如剧根仍失败），恢复原失败态
                        st["state"] = "read_failed"

            # B. 串行补扫阶段 1 目录发现失败的目录（含根目录或子分类目录）
            for fd in discover_retry_fds:
                if _is_inspection_cancelled():
                    break
                if control_event and not control_event.is_set():
                    await control_event.wait()
                if _is_inspection_cancelled():
                    break
                fd_path = normalize_dir_path(fd.get("path") or "")
                if not fd_path:
                    continue
                is_root_fd = bool(fd.get("is_root") or fd_path == norm_source_path)
                depth_left = 4
                if not is_root_fd and norm_source_path and fd_path.startswith(norm_source_path + "/"):
                    rel_parts = [p for p in fd_path[len(norm_source_path) + 1:].split("/") if p]
                    depth_left = max(1, 4 - len(rel_parts))
                retry_shows: list[dict] = []
                retry_failed: list[dict] = []
                await _discover_shows(
                    cd2_client,
                    fd_path,
                    retry_shows,
                    max_depth=depth_left,
                    log=log,
                    progress_callback=progress_callback,
                    cancelled_tasks=cancelled_tasks,
                    task_id=task_id,
                    is_root=is_root_fd,
                    scan_stats=scan_stats,
                    dir_states=result.directory_states,
                    failed_dirs_out=retry_failed,
                )
                retry_failed_norm = {normalize_dir_path(x.get("path") or "") for x in retry_failed if isinstance(x, dict)}
                if fd_path not in retry_failed_norm:
                    recovered_paths.add(fd_path)
                    recovered_error_tokens.add(f"扫描目录 {fd_path} 失败:")
                for rfd in retry_failed:
                    rfd_norm = normalize_dir_path(rfd.get("path") or "")
                    if rfd_norm and not any(
                        normalize_dir_path(x.get("path") or "") == rfd_norm for x in result.failed_directories
                    ):
                        result.failed_directories.append(rfd)
                for rs in retry_shows:
                    if _is_inspection_cancelled():
                        break
                    rs_norm = normalize_dir_path(rs.get("path") or "")
                    if rs_norm and rs_norm not in show_by_norm:
                        show_list.append(rs)
                        show_by_norm[rs_norm] = rs
                    new_seasons = await _inspect_single_show(rs)
                    _merge_seasons_dedup(new_seasons)
                    completed_shows += 1

            if recovered_paths:
                result.failed_directories = [
                    fd for fd in result.failed_directories
                    if normalize_dir_path(fd.get("path") or "") not in recovered_paths
                ]
                result.errors = [
                    err for err in result.errors
                    if not any(tok and tok in err for tok in recovered_error_tokens)
                ]
            # 清理可能因再次失败产生的重复报错行，保持错误信息简洁
            if result.errors:
                result.errors = list(dict.fromkeys(result.errors))
            result.root_read_failed = any(bool(fd.get("is_root")) for fd in result.failed_directories)
            result.discovered_show_dirs = len(show_list)
            result.skipped_empty_dirs = int(scan_stats.get("skipped_empty_dirs", 0))
            log.info(
                "自动补扫完成: 恢复 %d 个目录，剩余失败 %d 个目录",
                len(recovered_paths),
                len(result.failed_directories),
            )

    if show_list or result.seasons:
        # 汇总同一分类、同一 TMDB ID 下的多目录 / 异名目录组级状态
        raw_groups: list[dict[str, Any]] = []
        for (_, tid_k), entries in sorted(physical_dir_entries_by_key.items()):
            grp = classify_tmdb_directory_group(
                entries,
                tmdb_meta=tmdb_meta_by_id.get(str(tid_k)),
                source_root=global_source_root,
                archive_root=archive_root,
            )
            if grp:
                raw_groups.append(grp)

        if db is not None and sync_directory_groups:
            is_cancelled = bool(cancelled_tasks and task_id in cancelled_tasks)
            partial_keys_arg = (
                {
                    (
                        resolve_category_key(s.show_path, global_source_root, archive_root),
                        str(s.tmdb_id or extract_dir_tmdb_id(s.show_name) or ""),
                    )
                    for s in result.seasons
                    if str(s.tmdb_id or extract_dir_tmdb_id(s.show_name) or "").isdigit()
                }
                if (
                    only_season_path is not None
                    or is_cancelled
                    or bool(result.failed_directories)
                    or any(v.get("state") == "unscanned" for v in result.directory_states.values())
                )
                else None
            )
            synced = await sync_directory_groups_for_task(
                db, task_id, raw_groups, partial_keys=partial_keys_arg
            )
            result.directory_groups = [serialize_directory_group(g) for g in synced]
        else:
            result.directory_groups = [
                {
                    **g,
                    "status": "pending_confirm",
                    "requires_confirm": True,
                    "confirmed_target_path": "",
                    "confirmation_mode": "",
                    "invalidated_reason": "",
                }
                for g in raw_groups
            ]

        group_by_key: dict[tuple[str, str], dict[str, Any]] = {
            (str(g.get("category_key") or ""), str(g.get("tmdb_id") or "")): g
            for g in result.directory_groups
        }
        primary_card_marked: set[tuple[str, str]] = set()
        for diag in result.seasons:
            tid_k = str(diag.tmdb_id or extract_dir_tmdb_id(diag.show_name) or "").strip()
            cat_k = resolve_category_key(diag.show_path, global_source_root, archive_root)
            ginfo = group_by_key.get((cat_k, tid_k))
            if not ginfo:
                continue
            is_primary = (cat_k, tid_k) not in primary_card_marked
            if is_primary:
                primary_card_marked.add((cat_k, tid_k))
            diag.evidence["directory_group"] = {
                "id": ginfo.get("id") or f"{cat_k}:{tid_k}",
                "tmdb_id": tid_k,
                "group_kind": ginfo.get("group_kind") or "",
                "title": ginfo.get("title") or "",
                "status": ginfo.get("status") or "pending_confirm",
                "requires_confirm": bool(ginfo.get("requires_confirm", True)),
                "confirmation_mode": ginfo.get("confirmation_mode") or "",
                "confirmed_target_path": ginfo.get("confirmed_target_path") or "",
                "suggested_target_path": ginfo.get("suggested_target_path") or "",
                "canonical_tmdb_title": ginfo.get("canonical_tmdb_title") or "",
                "canonical_tmdb_original_name": ginfo.get("canonical_tmdb_original_name") or "",
                "canonical_tmdb_year": ginfo.get("canonical_tmdb_year") or "",
                "candidate_targets": ginfo.get("candidate_targets") or [],
                "invalidated_reason": ginfo.get("invalidated_reason") or "",
                "entries": ginfo.get("entries") or [],
                "is_primary_group_card": is_primary,
            }

        result.compute_summary()
    result.unscanned_directories = sorted(
        k for k, v in result.directory_states.items() if isinstance(v, dict) and v.get("state") == "unscanned"
    )
    try:
        from app.services.directory_ledger_service import build_top_level_ledger_from_inspection

        ledger_out = build_top_level_ledger_from_inspection(
            source_path=norm_source_path,
            scan_stats=scan_stats,
            directory_states=result.directory_states,
            seasons=result.seasons,
            failed_directories=result.failed_directories,
        )
        result.top_level_ledger = list(ledger_out.get("items") or [])
        l_counts = ledger_out.get("counts") or {}
        result.physical_season_dir_count = int(l_counts.get("physical_season_dir_count") or 0)
        result.total_file_count = int(l_counts.get("total_file_count") or 0)
        result.video_file_count = int(l_counts.get("video_file_count") or 0)
    except Exception as led_err:
        log.warning("汇总实盘目录账本异常: %s", led_err)
    log.info(
        "初检完成: %d季 (归档=%d, 复核=%d, 补集=%d, 连载=%d, 已归档=%d)",
        len(result.seasons),
        result.archive_ready_count,
        result.review_needed_count,
        result.download_needed_count,
        result.airing_count,
        result.already_archived_count,
    )
    if local_tmdb_client:
        try:
            await local_tmdb_client.close()
        except Exception:
            pass
    if local_neodb_client:
        try:
            await local_neodb_client.close()
        except Exception:
            pass
    return result


# ──────────────────────────────────────────────────────────────────
# 辅助函数
# ──────────────────────────────────────────────────────────────────

_SEASON_PATTERNS = [
    re.compile(r"[Ss]eason\s*(\d+)", re.IGNORECASE),
    re.compile(r"[Ss](\d{1,2})(?:\s|$|[-_])"),
    re.compile(r"第\s*(\d+)\s*季"),
    re.compile(r"^Specials?$", re.IGNORECASE),  # Season 0
]

# 不应被视为剧集目录的目录名
_SKIP_DIRS = {"mount-check", ".recycle", "@eaDir", "#recycle", ".trash"}


async def _discover_shows(
    cd2_client,
    dir_path: str,
    results: list[dict],
    max_depth: int = 4,
    log=None,
    progress_callback=None,
    stable_id: str = "",
    cancelled_tasks=None,
    task_id: str | None = None,
    is_root: bool = True,
    scan_stats: dict[str, Any] | None = None,
    dir_states: dict[str, dict[str, Any]] | None = None,
    failed_dirs_out: list[dict[str, Any]] | None = None,
    force_refresh: bool = False,
    nested_ancestor: dict[str, Any] | None = None,
    top_dir_key: str = "",
) -> None:
    """递归发现剧集目录。

    判断标准：如果目录下包含 Season 子目录、视频文件，或非根层级且已无普通子目录但携带明确剧集标识/刮削特征，
    则视为剧集目录。否则继续递归其子目录（如分类目录 电视剧/国产剧 等）。

    Args:
        cd2_client: CD2 客户端
        dir_path: 当前扫描路径
        results: 累积的剧集目录列表
        max_depth: 最大递归深度
        log: 日志记录器
        progress_callback: 进度回调
    """
    norm_dir = normalize_dir_path(dir_path)
    dir_basename = norm_dir.rsplit("/", 1)[-1] if "/" in norm_dir else norm_dir
    if max_depth <= 0:
        return
    if cancelled_tasks and task_id and task_id in cancelled_tasks:
        if dir_states is not None and norm_dir:
            dir_states.setdefault(norm_dir, {
                "path": norm_dir,
                "name": dir_basename,
                "state": "unscanned",
                "error": "",
                "error_kind": "",
                "is_root": is_root,
            })
        return

    if progress_callback:
        try:
            await progress_callback(0, 0, dir_basename, f"正在递归探测目录: {dir_basename}")
        except Exception:
            pass

    try:
        items = await cd2_client.list_files(dir_path, force_refresh=True) if force_refresh else await cd2_client.list_files(dir_path)
    except Exception as e:
        if log:
            log.warning("递归扫描 %s 失败: %s", dir_path, e)
        err_kind = _classify_dir_read_error(e)
        if dir_states is not None and norm_dir:
            dir_states[norm_dir] = {
                "path": norm_dir,
                "name": dir_basename,
                "state": "read_failed",
                "error": str(e),
                "error_kind": err_kind,
                "is_root": is_root,
            }
        if failed_dirs_out is not None and norm_dir:
            if not any(normalize_dir_path(x.get("path") or "") == norm_dir for x in failed_dirs_out):
                failed_dirs_out.append({
                    "path": norm_dir,
                    "name": dir_basename,
                    "error": str(e),
                    "error_kind": err_kind,
                    "is_root": is_root,
                })
        return

    if cancelled_tasks and task_id and task_id in cancelled_tasks:
        return

    has_season_dir = False
    has_video = False
    subdirs: list[dict] = []
    season_dir_count_here = 0
    file_count_here = 0
    video_count_here = 0

    for item in items:
        name = item["name"]
        if item["isDirectory"]:
            if name in _SKIP_DIRS:
                continue
            sn = _parse_season_number(name)
            if sn is not None:
                has_season_dir = True
                season_dir_count_here += 1
            subdirs.append(item)
        else:
            file_count_here += 1
            if is_video_file(name):
                has_video = True
                video_count_here += 1

    if scan_stats is not None:
        if is_root:
            top_entries = []
            for sub in subdirs:
                nsub = normalize_dir_path(sub.get("path") or f"{norm_dir}/{sub.get('name','')}")
                top_entries.append({
                    "path": nsub,
                    "name": str(sub.get("name") or posixpath.basename(nsub)),
                    "cd2_id": str(sub.get("id") or sub.get("fileId") or ""),
                })
            scan_stats["top_level_entries"] = top_entries
            scan_stats.setdefault("top_dir_metrics", {})
        elif top_dir_key:
            t_metrics = scan_stats.setdefault("top_dir_metrics", {}).setdefault(
                top_dir_key,
                {"files": 0, "videos": 0, "season_dirs": 0, "is_shell": False, "is_nested": False},
            )
            t_metrics["files"] += file_count_here
            t_metrics["videos"] += video_count_here
            t_metrics["season_dirs"] += season_dir_count_here

    labelled_children = any(re.search(r"\[tmdbid[=:]\d+\]|[（(]\d{4}[)）]", sub["name"], re.I)
                            for sub in subdirs)
    dir_name = dir_path.rstrip("/").rsplit("/", 1)[-1] if "/" in dir_path else dir_path
    non_aux_subdirs = [s for s in subdirs if s.get("name") != "合并保留"]
    outer_tid = extract_dir_tmdb_id(dir_name) if not is_root else ""
    same_tid_children = [
        s for s in non_aux_subdirs
        if outer_tid and extract_dir_tmdb_id(str(s.get("name") or "")) == outer_tid
    ]
    other_non_aux_subdirs = [s for s in non_aux_subdirs if s not in same_tid_children]

    has_show_scrape_marker = any(
        not item["isDirectory"]
        and (
            str(item.get("name") or "").lower() in ("tvshow.nfo", "season.nfo")
            or bool(re.match(r"^season\d+-", str(item.get("name") or ""), re.I))
        )
        for item in items
    )
    has_show_name_tag = bool(
        re.search(r"\[tmdbid[=:]\d+\]|\{tmdb[-=:]\d+\}|[（(](?:19|20)\d{2}[)）]\s*$", dir_name, re.I)
    )
    is_shell_show_dir = (
        (not is_root or has_show_name_tag)
        and not has_season_dir
        and not has_video
        and not non_aux_subdirs
        and (has_show_name_tag or has_show_scrape_marker)
    )
    if has_season_dir or (has_video and not labelled_children) or is_shell_show_dir:
        if dir_states is not None and norm_dir:
            dir_states[norm_dir] = {
                "path": norm_dir,
                "name": dir_name,
                "state": "verified_non_empty" if items else "verified_empty",
                "error": "",
                "error_kind": "",
                "is_root": is_root,
                "ledger_kind": "attachment_shell" if is_shell_show_dir else "show_root",
                "file_count": file_count_here,
                "video_count": video_count_here,
                "season_dir_count": season_dir_count_here,
            }
        if scan_stats is not None and top_dir_key and is_shell_show_dir:
            scan_stats["top_dir_metrics"][top_dir_key]["is_shell"] = True
        # 这是一个剧集目录，携带已列出的目录项供本剧直接消费，避免进入分析后重复 list_files
        item_rec: dict[str, Any] = {"name": dir_name, "path": dir_path, "entries": items}
        if is_shell_show_dir:
            item_rec["is_shell_show_dir"] = True
        if stable_id:
            item_rec["stable_id"] = stable_id
        if nested_ancestor and outer_tid and outer_tid == str(nested_ancestor.get("outer_tmdb_id") or ""):
            item_rec["nested_hierarchy"] = dict(nested_ancestor)
        results.append(item_rec)
    else:
        if dir_states is not None and norm_dir:
            dir_states[norm_dir] = {
                "path": norm_dir,
                "name": dir_name,
                "state": "verified_non_empty" if (subdirs or has_video or file_count_here > 0) else "verified_empty",
                "error": "",
                "error_kind": "",
                "is_root": is_root,
                "ledger_kind": "nested_same_id" if same_tid_children else ("empty_dir" if (not subdirs and file_count_here == 0) else "category_container"),
                "nested_children": [normalize_dir_path(c.get("path") or "") for c in same_tid_children] if same_tid_children else [],
                "file_count": file_count_here,
                "video_count": video_count_here,
            }
            for sub in subdirs:
                norm_sub = normalize_dir_path(sub.get("path") or "")
                if norm_sub:
                    dir_states.setdefault(norm_sub, {
                        "path": norm_sub,
                        "name": sub.get("name") or posixpath.basename(norm_sub),
                        "state": "unscanned",
                        "error": "",
                        "error_kind": "",
                        "is_root": False,
                    })
        if scan_stats is not None and top_dir_key and same_tid_children:
            scan_stats["top_dir_metrics"][top_dir_key]["is_nested"] = True
        if not is_root and not subdirs and not has_video and scan_stats is not None:
            scan_stats["skipped_empty_dirs"] = int(scan_stats.get("skipped_empty_dirs", 0)) + 1
        # 这是分类目录或同 ID 嵌套外层目录，继续递归
        for sub in subdirs:
            if cancelled_tasks and task_id and task_id in cancelled_tasks:
                return
            sub_sid = str(sub.get("id") or sub.get("fileId") or "")
            norm_sub_p = normalize_dir_path(sub.get("path") or "")
            child_top_key = norm_sub_p if is_root else top_dir_key
            child_nested_ctx = None
            if sub in same_tid_children:
                child_nested_ctx = nested_ancestor or {
                    "outer_show_path": norm_dir,
                    "outer_show_name": dir_name,
                    "outer_tmdb_id": outer_tid,
                    "outer_entries": items,
                    "outer_stable_id": stable_id,
                    "has_sibling_other_dirs": bool(other_non_aux_subdirs),
                }
            await _discover_shows(
                cd2_client,
                sub["path"],
                results,
                max_depth - 1,
                log,
                progress_callback,
                stable_id=sub_sid,
                cancelled_tasks=cancelled_tasks,
                task_id=task_id,
                is_root=False,
                scan_stats=scan_stats,
                dir_states=dir_states,
                failed_dirs_out=failed_dirs_out,
                force_refresh=force_refresh,
                nested_ancestor=child_nested_ctx,
                top_dir_key=child_top_key,
            )



def _parse_season_number(dirname: str) -> int | None:
    """从目录名提取季号。返回 None 表示不是 Season 目录。"""
    # 分类目录中常有片名包含 Season、Special 的剧。作品标签和上映年份标记的是剧目录。
    if re.search(r"\[tmdbid[=:]\d+\]", dirname, re.I):
        return None
    label = re.sub(r"\s*[（(]\d{4}[)）]$", "", dirname)
    if label != dirname:
        if not any(pattern.fullmatch(label) for pattern in _SEASON_PATTERNS):
            return None
        dirname = label
    for i, pat in enumerate(_SEASON_PATTERNS):
        m = pat.search(dirname)
        if m:
            if i == 3:  # Specials
                return 0
            return int(m.group(1))
    return None


async def _fetch_tv_summary(
    tmdb_id: int,
    mp_client=None,
    tmdb_client=None,
) -> tuple[dict[str, Any], str, str | None]:
    """读取 TMDB 条目的标题、原名、连载状态与季列表概况，明确区分未收录与网络失败。"""
    detail: dict[str, Any] = {}
    status_kind = "ok"
    err_msg: str | None = None

    if tmdb_client is not None:
        if callable(getattr(type(tmdb_client), "fetch_tv_detail", None)):
            detail, status_kind, err_msg = await tmdb_client.fetch_tv_detail(tmdb_id)
        elif callable(getattr(type(tmdb_client), "get_tv_detail", None)):
            try:
                raw = await tmdb_client.get_tv_detail(tmdb_id)
                if isinstance(raw, dict):
                    detail = raw
                    if not detail:
                        status_kind = "not_found"
            except Exception as exc:
                status_kind = "error"
                err_msg = str(exc)

    if not detail and mp_client is not None and callable(getattr(type(mp_client), "get_media_info", None)):
        try:
            mp_info = await mp_client.get_media_info(tmdb_id)
            if isinstance(mp_info, dict) and mp_info:
                detail = {
                    "id": tmdb_id,
                    "name": mp_info.get("title") or mp_info.get("name") or "",
                    "original_name": mp_info.get("original_title") or mp_info.get("original_name") or "",
                    "status": mp_info.get("status") or "",
                    "first_air_date": mp_info.get("release_date") or mp_info.get("first_air_date") or "",
                    "alternative_titles": mp_info.get("names") or [],
                }
                status_kind = "ok"
        except Exception:
            pass

    if not isinstance(detail, dict):
        detail = {}
    seasons_present = sorted(
        int(s["season_number"])
        for s in (detail.get("seasons") or [])
        if isinstance(s, dict) and s.get("season_number") is not None and int(s["season_number"]) > 0
    )
    aliases: list[str] = []
    for t in (detail.get("alternative_titles") or detail.get("names") or []):
        sval = t if isinstance(t, str) else (str(t.get("title") or "") if isinstance(t, dict) else "")
        if sval.strip() and sval.strip() not in aliases:
            aliases.append(sval.strip())
    en_name = ""
    translations_ok = False
    if tmdb_client is not None and callable(getattr(type(tmdb_client), "fetch_tv_aliases", None)):
        try:
            al_info = await tmdb_client.fetch_tv_aliases(tmdb_id)
            if isinstance(al_info, dict):
                translations_ok = bool(al_info.get("translations_ok"))
                en_name = str(al_info.get("en_name") or "").strip()
                for a in (al_info.get("aliases") or []):
                    sa = str(a or "").strip()
                    if sa and sa not in aliases:
                        aliases.append(sa)
        except Exception:
            translations_ok = False
    summary = {
        "tmdb_id": int(tmdb_id),
        "name": str(detail.get("name") or detail.get("title") or ""),
        "original_name": str(detail.get("original_name") or detail.get("original_title") or ""),
        "en_name": en_name,
        "status": str(detail.get("status") or ""),
        "first_air_date": str(detail.get("first_air_date") or ""),
        "alternative_titles": aliases,
        "aliases": aliases,
        "translations_ok": translations_ok,
        "seasons_present": seasons_present,
        "seasons_raw": [s for s in (detail.get("seasons") or []) if isinstance(s, dict)],
    }
    return summary, status_kind, err_msg


async def _fetch_seasons_by_tmdb_id(
    mp_client,
    tmdb_id: int,
    log,
    tmdb_client=None,
    meta_out: dict[str, Any] | None = None,
    needed_seasons: list[int] | set[int] | None = None,
) -> dict[int, dict]:
    """已知 tmdb_id，获取季度信息并进行非正片预告剔除与科学完结判定。

    按需抓取分集详情：仅对本地目标季拉取分集详情，其余季保留完整季表摘要，大幅减少外部网络请求。

    Returns:
        {season_num: {"total": N, "finished": bool, ...}}
    """
    from datetime import datetime as _dt

    seasons_data: dict[int, dict] = {}
    mp_error: str | None = None
    seasons_raw: Any = None
    tv_summary: dict[str, Any] = {}
    tv_status = "ok"
    tv_err: str | None = None

    if mp_client is not None:
        try:
            seasons_raw = await mp_client.get_tmdb_seasons(tmdb_id)
        except Exception as e:
            mp_error = str(e)
            if log:
                log.warning("获取 tmdb_id=%d 的季度信息失败: %s", tmdb_id, e)

    need_tv_detail = (
        tmdb_client is not None
        and (
            callable(getattr(type(tmdb_client), "fetch_tv_detail", None))
            or mp_error is not None
            or not isinstance(seasons_raw, list)
            or not seasons_raw
        )
    )
    if need_tv_detail:
        tv_summary, tv_status, tv_err = await _fetch_tv_summary(tmdb_id, mp_client, tmdb_client)
        if not isinstance(seasons_raw, list) or not seasons_raw:
            if tv_summary.get("seasons_raw"):
                seasons_raw = tv_summary["seasons_raw"]

    if not tv_summary and mp_client is not None and callable(getattr(type(mp_client), "get_media_info", None)):
        tv_summary, _, _ = await _fetch_tv_summary(tmdb_id, mp_client, None)

    if isinstance(seasons_raw, list) and seasons_raw:
        now_biz = _dt.now(BIZ_TZ)
        today = _dt.now(timezone.utc)
        today_date = now_biz.date()
        work_status = str((tv_summary or {}).get("status") or "")
        needed_set = set(needed_seasons) if needed_seasons is not None else None
        for s in seasons_raw:
            sn = s.get("season_number")
            if sn is None:
                continue
            sn = int(sn)
            raw_ep_count = int(s.get("episode_count") or 0)
            partial_listing = False
            finished = False
            real_total = raw_ep_count
            parts = {}
            ordinals = {}
            episode_titles: dict[int, str] = {}
            aired_date_by_ep: dict[str, str] = {}
            has_any_datetime_precision = False
            aired_episodes: list[int] = []
            today_scheduled_episodes: list[int] = []
            upcoming_episodes: list[int] = []
            upcoming_schedule: list[dict[str, Any]] = []
            undated_episodes: list[int] = []
            broadcast_status = "unknown"
            schedule_verified = False
            missing_evidence_reason = ""
            heuristic_180d_blocked = False
            next_ep_num: int | None = None
            next_air_date = ""
            episodes_info = None
            raw_listed_total = 0
            raw_all_aired = False
            episodes_from_mp = False
            filtered_non_regular_episodes: list[dict[str, Any]] = []
            raw_episodes_brief: list[dict[str, Any]] = []

            should_fetch_episodes = (needed_set is None or sn in needed_set) and raw_ep_count > 0

            if should_fetch_episodes:
                try:
                    episodes_info = await mp_client.get_tmdb_episodes(tmdb_id, sn) if mp_client else None
                    if isinstance(episodes_info, list) and episodes_info:
                        episodes_from_mp = True
                    if not episodes_info and tmdb_client is not None and callable(getattr(type(tmdb_client), "fetch_season_detail", None)):
                        sd, _, _ = await tmdb_client.fetch_season_detail(tmdb_id, sn)
                        episodes_info = sd.get("episodes") if isinstance(sd, dict) else None
                        episodes_from_mp = False
                    if isinstance(episodes_info, list) and episodes_info:
                        raw_listed_total = len(episodes_info)
                        raw_episodes_brief = [
                            {
                                "episode_number": ep.get("episode_number"),
                                "name": str(ep.get("name") or ""),
                                "air_date": str(ep.get("air_date") or ""),
                                "episode_type": str(ep.get("episode_type") or ""),
                            }
                            for ep in episodes_info
                        ]
                        raw_aired_cnt = 0
                        raw_future_or_undated = False
                        for raw_ep in episodes_info:
                            rad = str(raw_ep.get("air_date") or "").strip()
                            if not rad:
                                raw_future_or_undated = True
                                continue
                            ep_cls, _, _ = _classify_episode_air_time(rad, now_biz)
                            if ep_cls == "aired":
                                raw_aired_cnt += 1
                            else:
                                raw_future_or_undated = True
                        raw_all_aired = bool(
                            raw_listed_total > 0
                            and raw_aired_cnt == raw_listed_total
                            and not raw_future_or_undated
                            and len(episodes_info) >= raw_ep_count
                        )
                        regular_eps = []
                        for ep in episodes_info:
                            ep_name = str(ep.get("name") or "")
                            if is_non_regular_tmdb_episode(ep, NON_REGULAR_EP_PATTERN):
                                filtered_non_regular_episodes.append({
                                    "episode_number": ep.get("episode_number"),
                                    "name": ep_name,
                                    "air_date": str(ep.get("air_date") or ""),
                                })
                                if log:
                                    log.info("TMDB tmdb_id=%d S%02d: 自动剔除非正片条目 [%s]", tmdb_id, sn, ep_name)
                                continue
                            regular_eps.append(ep)
                            if isinstance(ep.get("episode_number"), int) and ep_name:
                                episode_titles[int(ep["episode_number"])] = ep_name

                        parts = episode_segments(regular_eps)
                        if parts and all(isinstance(e.get("episode_number"), int) for e in regular_eps):
                            ordinals = {e["episode_number"]: int(re.search(r"第\s*(\d+)\s*期", e["name"])[1])
                                        for e in regular_eps}
                            if len(ordinals) != len(regular_eps):
                                ordinals = {}
                        if regular_eps:
                            partial_listing = len(episodes_info) < raw_ep_count
                            real_total = len(regular_eps) + max(0, raw_ep_count - len(episodes_info))

                        valid_air_dates = []
                        for idx_ep, ep in enumerate(regular_eps or episodes_info, start=1):
                            ep_num = int(ep.get("episode_number") or idx_ep)
                            ad = str(ep.get("air_date") or "").strip()
                            if ad:
                                ep_cls, iso_d, has_time = _classify_episode_air_time(ad, now_biz)
                                if ep_cls == "undated":
                                    if ep in regular_eps and ep_num > 0:
                                        undated_episodes.append(ep_num)
                                else:
                                    valid_air_dates.append(_dt.strptime(iso_d, "%Y-%m-%d"))
                                    if has_time:
                                        has_any_datetime_precision = True
                                    if ep in regular_eps and ep_num > 0:
                                        if ep_cls == "aired":
                                            aired_episodes.append(ep_num)
                                            aired_date_by_ep[str(ep_num)] = iso_d
                                        elif ep_cls == "today_date_only":
                                            today_scheduled_episodes.append(ep_num)
                                            upcoming_schedule.append({
                                                "episode_number": ep_num,
                                                "air_date": iso_d,
                                                "is_today": True,
                                                "has_time": False,
                                                "not_yet_reached": False,
                                            })
                                        elif ep_cls == "today_future_time":
                                            today_scheduled_episodes.append(ep_num)
                                            upcoming_schedule.append({
                                                "episode_number": ep_num,
                                                "air_date": iso_d,
                                                "air_datetime": ad,
                                                "is_today": True,
                                                "has_time": True,
                                                "not_yet_reached": True,
                                            })
                                        else:
                                            upcoming_episodes.append(ep_num)
                                            upcoming_schedule.append({
                                                "episode_number": ep_num,
                                                "air_date": iso_d,
                                                "is_today": False,
                                                "has_time": has_time,
                                                "not_yet_reached": True,
                                            })
                            elif ep in regular_eps and ep_num > 0:
                                undated_episodes.append(ep_num)

                        if partial_listing and regular_eps:
                            for unl_ep in range(len(regular_eps) + 1, real_total + 1):
                                if unl_ep not in undated_episodes:
                                    undated_episodes.append(unl_ep)

                        if upcoming_schedule:
                            upcoming_schedule.sort(key=lambda x: (x["air_date"], x["episode_number"]))
                            next_ep_num = upcoming_schedule[0]["episode_number"]
                            next_air_date = upcoming_schedule[0]["air_date"]

                        if not regular_eps:
                            season_air = str(s.get("air_date") or "").strip()
                            s_future = False
                            if season_air:
                                try:
                                    if _dt.strptime(season_air[:10], "%Y-%m-%d").date() > today_date:
                                        s_future = True
                                        next_air_date = season_air[:10]
                                except Exception:
                                    pass
                            if s_future:
                                finished = False
                                broadcast_status = "upcoming"
                                schedule_verified = True
                            else:
                                finished = False
                                broadcast_status = "evidence_pending"
                                missing_evidence_reason = "季明细中仅含预告或花絮，尚无正片排期"
                        elif not valid_air_dates:
                            finished = False
                            broadcast_status = "evidence_pending"
                            schedule_verified = False
                            missing_evidence_reason = "分集表缺少有效播出日期，欠缺本季播期或终集依据"
                        elif (
                            not partial_listing
                            and len(aired_episodes) == len(regular_eps)
                            and not upcoming_episodes
                            and not today_scheduled_episodes
                            and not undated_episodes
                        ):
                            finished = True
                            broadcast_status = "finished"
                            schedule_verified = True
                        elif not aired_episodes and (upcoming_episodes or today_scheduled_episodes):
                            finished = False
                            broadcast_status = "upcoming"
                            schedule_verified = True
                        elif aired_episodes and (
                            upcoming_episodes
                            or today_scheduled_episodes
                            or s.get("continuing_announcement")
                        ):
                            finished = False
                            broadcast_status = "airing"
                            schedule_verified = True
                        else:
                            finished = False
                            broadcast_status = "evidence_pending"
                            schedule_verified = False
                            missing_evidence_reason = (
                                "季表仅返回部分已播明细，后续集数排期尚未公布或同步"
                                if partial_listing
                                else "部分正片缺少播出日期且无后续排期或终集依据"
                            )
                    else:
                        season_air = str(s.get("air_date") or "").strip()
                        s_date = None
                        if season_air:
                            try:
                                s_date = _dt.strptime(season_air[:10], "%Y-%m-%d")
                            except Exception:
                                s_date = None
                        if s_date and s_date.date() > today_date:
                            finished = False
                            broadcast_status = "upcoming"
                            schedule_verified = True
                            next_air_date = season_air[:10]
                        elif (
                            episodes_info is None
                            and work_status == "Ended"
                            and not s.get("episode_detail_missing")
                            and not (s_date is not None and 180 <= (today_date - s_date.date()).days <= 360)
                        ):
                            finished = True
                            broadcast_status = "finished"
                        else:
                            finished = False
                            broadcast_status = "evidence_pending"
                            heuristic_180d_blocked = True
                            missing_evidence_reason = "本季分集播期明细缺失，仅凭本季首播时间（如超 180 天）或整剧状态无法证实播毕或排期"
                except Exception:
                    pass
            elif raw_ep_count > 0:
                season_air = str(s.get("air_date") or "").strip()
                if season_air:
                    try:
                        s_date = _dt.strptime(season_air[:10], "%Y-%m-%d")
                        if s_date.date() > today_date:
                            finished = False
                            broadcast_status = "upcoming"
                            next_air_date = season_air[:10]
                        elif work_status == "Ended":
                            finished = True
                            broadcast_status = "finished"
                    except Exception:
                        pass
                elif work_status == "Ended":
                    finished = True
                    broadcast_status = "finished"

            last_aired_on = max(aired_date_by_ep.values()) if aired_date_by_ep else ""
            seasons_data[sn] = {
                "total": real_total if real_total > 0 else None,
                "season_listed": True,
                "episodes_tba": raw_ep_count <= 0,
                "raw_episode_count": raw_ep_count,
                "raw_tmdb_total": raw_listed_total if raw_listed_total > 0 else None,
                "raw_all_aired": raw_all_aired,
                "episodes_from_mp": episodes_from_mp,
                "filtered_non_regular_episodes": filtered_non_regular_episodes,
                "raw_episodes_brief": raw_episodes_brief,
                "partial_listing": partial_listing,
                "parts": parts,
                "ordinals": ordinals,
                "episode_titles": episode_titles,
                "season_year": str(s.get("air_date") or "")[:4],
                "finished": finished,
                "broadcast_evidence": {
                    "status": broadcast_status,
                    "schedule_verified": schedule_verified,
                    "source": "tmdb_episodes" if (should_fetch_episodes and episodes_info) else "tmdb_season_summary",
                    "fetched_at": today.isoformat(timespec="seconds"),
                    "date_precision": "datetime" if has_any_datetime_precision else ("day" if (aired_episodes or upcoming_episodes or today_scheduled_episodes) else "none"),
                    "schedule_complete": not partial_listing and not undated_episodes and bool(aired_episodes or upcoming_episodes),
                    "partial_listing": partial_listing,
                    "season_year": str(s.get("air_date") or "")[:4],
                    "last_aired_on": last_aired_on,
                    "aired_date_by_ep": aired_date_by_ep,
                    "episode_titles": {str(k): v for k, v in episode_titles.items()},
                    "aired_episodes": sorted(set(aired_episodes)),
                    "today_scheduled_episodes": sorted(set(today_scheduled_episodes)),
                    "upcoming_episodes": sorted(set(upcoming_episodes)),
                    "upcoming_schedule": upcoming_schedule,
                    "undated_episodes": sorted(set(undated_episodes)),
                    "next_episode_number": next_ep_num,
                    "next_air_date": next_air_date,
                    "heuristic_180d_blocked": heuristic_180d_blocked,
                    "missing_evidence_reason": missing_evidence_reason,
                },
            }
        if log:
            log.info("TMDB tmdb_id=%d: 获取到 %d 季信息 (已清洗非正片)", tmdb_id, len(seasons_data))
    elif mp_error or tv_status == "error":
        if meta_out is not None:
            meta_out["fetch_failed"] = True
            meta_out["error"] = mp_error or tv_err or "TMDB/MP 接口请求失败"

    if meta_out is not None:
        if tv_summary:
            present = sorted(sn for sn in seasons_data if sn > 0) or tv_summary.get("seasons_present") or []
            meta_out["work_info"] = {**tv_summary, "seasons_present": present}
        elif seasons_data:
            meta_out["work_info"] = {
                "tmdb_id": int(tmdb_id),
                "name": "",
                "original_name": "",
                "status": "",
                "seasons_present": sorted(sn for sn in seasons_data if sn > 0),
            }

    return seasons_data


async def _fetch_tmdb_via_mp(
    mp_client, show_name: str, log
) -> tuple[int | None, dict[int, dict]]:
    """通过 MoviePilot 搜索剧集并获取 TMDB 季度信息。

    Returns:
        (tmdb_id, {season_num: {"total": N, "finished": bool}})
    """
    tmdb_id: int | None = None
    seasons_data: dict[int, dict] = {}

    # 清洗剧名：去掉年份、括号/方括号内容等
    clean_name = re.sub(r"\s*[\(\[（].*?[\)\]）]\s*", " ", show_name).strip()
    clean_name = re.sub(r"\s*\(\d{4}\)\s*", " ", clean_name).strip()
    clean_name = re.sub(r"\s+\d{4}$", "", clean_name).strip()

    if not clean_name:
        clean_name = show_name

    try:
        year = re.search(r"[（(](\d{4})[)）]", show_name)
        for source in ("douban", "tmdb"):
            candidates = set()
            for item in await mp_client.search_media(clean_name, source=source) or []:
                if not isinstance(item, dict):
                    continue
                titles = [item.get("title"), item.get("original_title"), item.get("name")]
                if _series_title(clean_name) not in {_series_title(t) for t in titles if t}:
                    continue
                if year and str(item.get("year") or str(item.get("first_air_date") or "")[:4]) != year[1]:
                    continue
                # 豆瓣搜索结果的通用 id 属于豆瓣，只有显式映射才能用来查询 TMDB。
                cid = item.get("tmdb_id") or item.get("tmdbid") or (item.get("id") if source == "tmdb" else None)
                if str(cid or "").isdigit():
                    candidates.add(int(cid))
            if len(candidates) == 1:
                tmdb_id = candidates.pop()
                break

        if tmdb_id:
            seasons_data = await _fetch_seasons_by_tmdb_id(mp_client, tmdb_id, log)
            log.info("TMDB 搜索匹配: %s → tmdb_id=%s", show_name, tmdb_id)

    except Exception as e:
        log.warning("搜索 %s 的 TMDB 信息失败: %s", show_name, e)

    return tmdb_id, seasons_data

_DOUBAN_SUFFIX_VARIANTS = {
    "殿": ["传", "篇", "录", "志"],
    "传": ["殿", "篇", "记", "录"],
    "篇": ["季", "传", "章"],
    "记": ["传", "录", "志"],
    "录": ["志", "传", "记"],
}

_CN_SEASON_NUMS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10
}


def _parse_season_from_text(text: str) -> int | None:
    """从剧集标题、别名（又名）或描述文本中推断季号（支持中文数字与阿拉伯数字）。"""
    if not text:
        return None

    # 1. 阿拉伯数字匹配: 第3季, 第03季, Season 3, S3
    m1 = re.search(r"第\s*(\d{1,2})\s*[季部辑]", text)
    if m1:
        return int(m1.group(1))

    m2 = re.search(r"[Ss]eason\s*(\d{1,2})", text, re.IGNORECASE)
    if m2:
        return int(m2.group(1))

    m3 = re.search(r"[Ss](\d{1,2})(?:\s|$|[-_])", text)
    if m3:
        return int(m3.group(1))

    # 2. 中文数字匹配: 第一季, 第二季, 第三季, 第十季, 第十二季, 第二十一季
    m_cn = re.search(r"第\s*([一二两三四五六七八九十]+)\s*[季部辑]", text)
    if m_cn:
        cn_str = m_cn.group(1)
        if len(cn_str) == 1 and cn_str in _CN_SEASON_NUMS:
            return _CN_SEASON_NUMS[cn_str]
        elif cn_str.startswith("十"):
            if len(cn_str) == 1:
                return 10
            elif len(cn_str) == 2 and cn_str[1] in _CN_SEASON_NUMS:
                return 10 + _CN_SEASON_NUMS[cn_str[1]]
        elif len(cn_str) == 2 and cn_str[1] == "十" and cn_str[0] in _CN_SEASON_NUMS:
            return _CN_SEASON_NUMS[cn_str[0]] * 10
        elif len(cn_str) == 3 and cn_str[1] == "十" and cn_str[0] in _CN_SEASON_NUMS and cn_str[2] in _CN_SEASON_NUMS:
            return _CN_SEASON_NUMS[cn_str[0]] * 10 + _CN_SEASON_NUMS[cn_str[2]]

    return None


def _generate_search_queries(show_name: str, file_hints: list[str] | None = None) -> list[str]:
    """生成 TMDB 与豆瓣多维智能搜索的候选关键词。"""
    clean = re.sub(r"\s*\[.*?\]\s*", " ", show_name)
    clean = re.sub(r"\s*[\(\[（].*?[\)\]）]\s*", " ", clean).strip()
    clean = re.sub(r"\s*\(\d{4}\)\s*", " ", clean).strip()
    clean = re.sub(r"\s+\d{4}$", "", clean).strip()
    if not clean:
        clean = show_name

    # 中英文粘连拆分: Inside百万奖金真人秀 -> Inside 百万奖金真人秀
    spaced = re.sub(r"([a-zA-Z]+)([\u4e00-\u9fa5])", r"\1 \2", clean)
    spaced = re.sub(r"([\u4e00-\u9fa5])([a-zA-Z]+)", r"\1 \2", spaced)

    # 标点符号统一与归一化
    norm = spaced.replace("：", ": ").replace("，", ", ")
    no_punct = re.sub(r"[:：\-_·,，!！?？]+", " ", spaced).strip()
    no_punct = re.sub(r"\s+", " ", no_punct)

    queries: list[str] = []
    for cand in [clean, spaced, norm, no_punct]:
        c_str = cand.strip()
        if c_str and c_str not in queries:
            queries.append(c_str)

    # 变体字替换 (殿 <-> 传, 篇 <-> 季)
    for q_base in list(queries):
        for orig_char, replacements in _DOUBAN_SUFFIX_VARIANTS.items():
            if orig_char in q_base:
                for rep in replacements:
                    var = q_base.replace(orig_char, rep)
                    if var not in queries:
                        queries.append(var)

    # 主次成分拆分
    parts = [p.strip() for p in re.split(r"[:：\-_·\s]+", spaced) if p.strip()]
    if len(parts) >= 2:
        main_part = parts[0]
        sub_part = parts[1]
        combo = f"{main_part} {sub_part}"
        if combo not in queries:
            queries.append(combo)
        for orig_char, replacements in _DOUBAN_SUFFIX_VARIANTS.items():
            if orig_char in sub_part:
                for rep in replacements:
                    var_sub = sub_part.replace(orig_char, rep)
                    if var_sub not in queries:
                        queries.append(var_sub)
                    var_combo = f"{main_part} {var_sub}"
                    if var_combo not in queries:
                        queries.append(var_combo)
        if sub_part not in queries and len(sub_part) >= 2:
            queries.append(sub_part)
        if len(sub_part) > 2 and sub_part[:-1] not in queries:
            queries.append(sub_part[:-1])
        if main_part not in queries and len(main_part) >= 2:
            queries.append(main_part)

    # 提取纯中文片段
    cn_parts = re.findall(r"[\u4e00-\u9fa5]{2,}", spaced)
    for cp in cn_parts:
        if cp not in queries:
            queries.append(cp)

    # 提取纯英文片段
    en_parts = re.findall(r"[a-zA-Z]{3,}(?:\s+[a-zA-Z]{3,})*", spaced)
    for ep in en_parts:
        if ep not in queries:
            queries.append(ep)

    if file_hints:
        for fh in file_hints:
            if fh and fh not in queries:
                queries.append(fh)

    return queries

_generate_douban_queries = _generate_search_queries

# 绑定保存作品与季度的外部标识；集数始终读取详情。
_DOUBAN_SEASON_IDS = json.loads(Path(__file__).with_name("douban_season_ids.json").read_text(encoding="utf-8"))


def _series_title(text: str) -> str:
    text = re.sub(r"第\s*[零一二两三四五六七八九十0-9]+\s*[季部辑]|\bseason\s*\d+|\bS\d+\b", "", text, flags=re.I)
    return re.sub(r"[\W_]+", "", text).casefold()


def _can_query_douban(mp_client: Any) -> bool:
    return bool(mp_client) or douban_gateway.has_fallback_configured()


def _years_compatible(db_year: Any, ref_year: Any, *, allow_adjacent: bool = False) -> bool:
    """校验豆瓣年份与参考年份兼容性：续季（S02+）容忍跨年首播/点映产生的 ±1 年偏差，同时拦截 ≥2 年的翻拍版碰撞。"""
    y1, y2 = str(db_year or "").strip(), str(ref_year or "").strip()
    if not (y1.isdigit() and len(y1) == 4 and y2.isdigit() and len(y2) == 4):
        return True
    return abs(int(y1) - int(y2)) <= (1 if allow_adjacent else 0)


def _douban_evidence(detail, subject_id, search_title, show_name, wanted, tmdb_id, bound_season=None, season_years=None):
    """仅返回身份、季号都可核实的季表；单季条目有时使用键 1。"""
    if not isinstance(detail, dict) or not detail:
        return {}
    if str(detail.get("type") or "").casefold() in ("电影", "movie"):
        return {}
    if detail.get("douban_id") and str(detail["douban_id"]) != subject_id:
        return {}
    if tmdb_id and detail.get("tmdb_id") and str(detail["tmdb_id"]) != str(tmdb_id):
        return {}
    aliases = [a for a in detail.get("names") or [] if isinstance(a, str)]
    titles = [detail.get("title") or search_title, detail.get("original_title") or "", *aliases]
    clean = _generate_search_queries(show_name)[0]
    # 数字可能是片名的一部分。仅在季号与独立身份或首播年份相符时认可紧连数字的续季标题。
    series = _series_title(clean)
    same_id = bool(tmdb_id and str(detail.get("tmdb_id")) == str(tmdb_id))
    numbered_season = next(
        (
            sn
            for sn in wanted
            if sn > 1
            and _series_title(titles[0]) == series + str(sn)
            and (
                same_id
                or (
                    bool((season_years or {}).get(sn))
                    and bool(detail.get("year"))
                    and _years_compatible(detail.get("year"), (season_years or {}).get(sn), allow_adjacent=True)
                )
            )
        ),
        None,
    )
    if bound_season is None and not numbered_season and series not in {_series_title(t) for t in titles}:
        if not tmdb_id or str(detail.get("tmdb_id")) != str(tmdb_id):
            return {}

    season = _parse_season_from_text(titles[0]) or numbered_season or _parse_season_from_text(search_title)
    field = str(detail.get("season") or "")
    if field.isdigit():
        if season and int(field) not in (1, season):
            return {}
        season = season or int(field)
    if season in (None, 1) and not _parse_season_from_text(titles[0]):
        season = next((sn for a in aliases if (sn := _parse_season_from_text(a))), season)

    entries = detail.get("seasons") or {}
    counts = {}
    for key, episodes in entries.items() if isinstance(entries, dict) else ():
        if not str(key).isdigit() or not isinstance(episodes, list) or not episodes:
            continue
        sn = int(key)
        if len(entries) == 1:
            if sn == 1 and season:
                sn = season
            elif season and sn != season:
                continue
        numbers = [e.get("episode_number") if isinstance(e, dict) else e for e in episodes]
        if all(str(n).isdigit() for n in numbers):
            nums = {int(n) for n in numbers}
            if nums == set(range(1, len(nums) + 1)):
                counts[sn] = len(nums)
    if not entries and str(detail.get("number_of_episodes") or "").isdigit():
        counts[season or 1] = int(detail["number_of_episodes"])
    year = re.search(r"[（(](\d{4})[)）]", show_name)
    if bound_season is None and year and detail.get("year") and str(detail["year"]) != year[1]:
        counts.pop(1, None)
    if bound_season is None and detail.get("year"):
        counts = {
            sn: n
            for sn, n in counts.items()
            if not (season_years or {}).get(sn)
            or _years_compatible(detail["year"], season_years[sn], allow_adjacent=(sn >= 2))
        }
    return {sn: {"total": n, "douban_id": subject_id, "bound": bound_season is not None,
                 "finished": (detail.get("status") or "") in ("Ended", "已完结", "已播完")}
            for sn, n in counts.items()
            if n > 0 and (not wanted or sn in wanted) and bound_season in (None, sn)}


def _douban_lookup_status(attempts, adopted=False):
    if adopted:
        return "adopted"
    if any(a.get("status") in ("rejected", "ambiguous") for a in attempts):
        return "not_adopted"
    if any(a.get("status") in ("failed", "blocked", "unavailable") for a in attempts):
        return "failed"
    return "not_found"


async def _fetch_seasons_via_douban(mp_client, show_name, log=None, needed_seasons=None,
                                  extra_queries=None, tmdb_id=None, season_years=None, diagnostics=None,
                                  known_bindings=None, direct_bindings_only: bool = False):
    from app.clients import douban_gateway
    from app.core.douban_lookup import search_items, normalize_detail, search_page_candidates, subject_page_detail, lookup_error_reason
    diagnostics = diagnostics if diagnostics is not None else []
    wanted = set(needed_seasons or [])
    bindings = _DOUBAN_SEASON_IDS.get(str(tmdb_id), {})
    result = {}
    detail_cache = {}
    def _detail_has_core_info(d: dict[str, Any]) -> bool:
        return bool(
            d.get("seasons")
            or d.get("number_of_episodes")
            or (d.get("title") and str(d.get("type") or "").casefold() in ("电影", "movie"))
        )

    async def read(subject_id, title, season=None, shared_http=None):
        subject_id = str(subject_id)
        if not subject_id.isdigit():
            return {}
        try:
            if subject_id not in detail_cache:
                detail = {}
                channels = [("moviepilot_media", "get_douban_media_info"), ("moviepilot_detail", "get_douban_detail")]
                mp_tried = False
                mp_failed_err = ""
                if mp_client is not None and not douban_gateway.should_skip_mp():
                    for channel, method in channels:
                        if not callable(getattr(type(mp_client), method, None)):
                            continue
                        mp_tried = True
                        try:
                            response = await asyncio.wait_for(getattr(mp_client, method)(subject_id), timeout=8.0)
                            detail = normalize_detail(response)
                            if _detail_has_core_info(detail):
                                douban_gateway.record_mp_success()
                                break
                            diagnostics.append({"source":channel, "subject_id":subject_id, "title":title, "status":"unavailable", "reason":"详情缺少季集数，切换备用渠道"})
                        except Exception as exc:
                            mp_failed_err = f"{type(exc).__name__}"
                            diagnostics.append({"source":channel, "subject_id":subject_id, "title":title, "status":"failed", "reason":lookup_error_reason(exc), "error_type":type(exc).__name__})
                    if mp_tried and not _detail_has_core_info(detail) and douban_gateway.has_fallback_configured():
                        douban_gateway.record_mp_failure(mp_failed_err or "MoviePilot 豆瓣详情缺少季集数")
                if not _detail_has_core_info(detail) and douban_gateway.has_fallback_configured():
                    if shared_http is not None:
                        detail = await douban_gateway.fetch_detail_fallback(subject_id, shared_http, diagnostics=diagnostics)
                    else:
                        async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as http:
                            detail = await douban_gateway.fetch_detail_fallback(subject_id, http, diagnostics=diagnostics)
                if not _detail_has_core_info(detail) and not douban_gateway.has_fallback_configured():
                    async with httpx.AsyncClient(timeout=8.0) as http:
                        response = await http.get(f"https://movie.douban.com/subject/{subject_id}/", headers={"User-Agent":"Mozilla/5.0"})
                        if response.status_code != 200:
                            raise ValueError(f"豆瓣详情 HTTP {response.status_code}")
                        detail = subject_page_detail(response.text, subject_id)
                if isinstance(detail, dict) and detail:
                    detail_cache[subject_id] = detail
            else:
                detail = detail_cache[subject_id]
            if not isinstance(detail, dict) or not detail:
                return {}
            found = _douban_evidence(detail, subject_id, title, show_name, wanted, tmdb_id, season, season_years)
            if found:
                reason = "身份与季号匹配，取得季资料"
            elif detail.get("tmdb_id") and tmdb_id and str(detail["tmdb_id"]) != str(tmdb_id):
                reason = "详情绑定另一 TMDB 作品，未采纳"
            elif str(detail.get("type") or "").casefold() in ("电影", "movie"):
                reason = "候选是电影，未采纳"
            elif (cand_sn := _parse_season_from_text(str(detail.get("title") or title or ""))) is not None and wanted and cand_sn not in wanted:
                reason = f"候选为第 {cand_sn} 季，与当前待核验季不符"
            elif detail.get("year") and any(
                (season_years or {}).get(sn)
                and not _years_compatible(detail.get("year"), (season_years or {}).get(sn), allow_adjacent=(sn >= 2))
                for sn in (wanted or [1])
            ):
                reason = f"条目年份 ({detail.get('year')}) 与目标季年份差距过大，未采纳"
            elif (
                (year_m := re.search(r"[（(](\d{4})[)）]", show_name))
                and (not wanted or 1 in wanted)
                and detail.get("year")
                and str(detail.get("year")) != year_m[1]
            ):
                reason = f"条目年份 ({detail.get('year')}) 与首播年份 ({year_m[1]}) 不符，未采纳"
            else:
                reason = "未取得可匹配的季号、年份或连续集数资料"
            diagnostics.append({"source": "douban_detail", "subject_id": str(subject_id), "title":title,
                                "status": "matched" if found else "rejected", "reason": reason})
            return found
        except Exception as exc:
            diagnostics.append({"source": "douban_detail", "subject_id": str(subject_id), "title":title,
                                "status": "failed", "reason": lookup_error_reason(exc), "error_type": type(exc).__name__})
            if log:
                log.warning("豆瓣条目 %s 读取失败 (%s)", subject_id, type(exc).__name__)
            return {}

    for sn in wanted:
        did = bindings.get(str(sn))
        if did:
            result.update(await read(did, "", sn))
    for sn, did in (known_bindings or {}).items():
        if int(sn) in wanted and int(sn) not in result:
            result.update(await read(did, "", int(sn) if direct_bindings_only else None))
    if direct_bindings_only:
        return next((i["douban_id"] for i in result.values()), None), result
    unbound = wanted - set(result)
    if not wanted or unbound:
        base_queries = _generate_search_queries(show_name)
        season_labels = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二"}
        seasonal = []
        chinese_title = bool(re.search(r"[\u4e00-\u9fff]", base_queries[0]))
        for sn in sorted(unbound):
            if sn > 0:
                seasonal.append(f"{base_queries[0]} 第{season_labels.get(sn, sn)}季" if chinese_title
                                else f"{base_queries[0]} Season {sn}")
            if sn > 1 and chinese_title:
                seasonal.append(f"{base_queries[0]}{sn}")
        queries = list(dict.fromkeys(base_queries[:1] + seasonal + base_queries[1:] + list(extra_queries or [])))
        candidates = {}
        use_gateway_fallback = douban_gateway.has_fallback_configured()
        search_sem = asyncio.Semaphore(1 if use_gateway_fallback else 3)
        matches = {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as http:
            async def search(q):
                async with search_sem:
                    found = {}
                    if use_gateway_fallback:
                        fb_hits = await douban_gateway.search_fallback(q, http, diagnostics=diagnostics)
                        found.update(fb_hits)
                    if not found and not use_gateway_fallback:
                        try:
                            resp = await http.get("https://movie.douban.com/j/subject_suggest", params={"q": q},
                                                  headers={"User-Agent": "Mozilla/5.0"})
                            if resp.status_code == 200:
                                suggest_hits = search_items(resp.json())
                                diagnostics.append({"source":"douban_suggest", "query":q, "status":"returned" if suggest_hits else "empty", "candidate_count":len(suggest_hits), "reason":"返回候选" if suggest_hits else "此搜索接口返回空列表（不代表网站无条目）"})
                                for it in suggest_hits:
                                    if str(it.get("id") or "").isdigit():
                                        found[str(it["id"])] = it.get("title") or ""
                            else:
                                diagnostics.append({"source":"douban_suggest", "query":q, "status":"failed", "reason":f"HTTP {resp.status_code}"})
                        except (ValueError, httpx.HTTPError, AttributeError) as exc:
                            diagnostics.append({"source":"douban_suggest", "query":q, "status":"failed", "reason":lookup_error_reason(exc), "error_type":type(exc).__name__})
                    if mp_client is not None and not douban_gateway.should_skip_mp():
                        try:
                            hits = await asyncio.wait_for(mp_client.search_media(q, source="douban"), timeout=10.0)
                            hits = search_items(hits)
                            diagnostics.append({"source":"moviepilot_douban", "query":q, "status":"returned" if hits else "empty", "candidate_count":len(hits), "reason":"返回候选" if hits else "MoviePilot 豆瓣搜索返回空列表"})
                            mp_added = False
                            for it in hits:
                                did = str(it.get("douban_id") or it.get("media_id") or it.get("id") or "")
                                if did.isdigit():
                                    found[did] = it.get("title") or ""
                                    mp_added = True
                            if mp_added:
                                douban_gateway.record_mp_success()
                            elif found and use_gateway_fallback:
                                douban_gateway.record_mp_failure("MoviePilot 豆瓣搜索返回空列表")
                        except Exception as exc:
                            if use_gateway_fallback:
                                douban_gateway.record_mp_failure(f"MoviePilot 豆瓣搜索异常: {type(exc).__name__}")
                            diagnostics.append({"source":"moviepilot_douban", "query":q, "status":"failed", "reason":lookup_error_reason(exc), "error_type":type(exc).__name__})
                    return found
            allowed_series = {_series_title(q) for q in [*base_queries, *(extra_queries or [])] if _series_title(q)}
            numbered_series = {f"{s}{sn}" for s in allowed_series for sn in unbound if sn > 1}

            def _candidate_tier(c_title: str) -> int | None:
                raw_t = str(c_title or "")
                parsed_sn = _parse_season_from_text(raw_t)
                if unbound and parsed_sn is not None and parsed_sn not in unbound:
                    return None
                if unbound and all(sn > 0 for sn in unbound) and re.search(r"电影版|剧场版", raw_t):
                    return None
                cs = _series_title(raw_t)
                is_exact = cs in allowed_series or cs in numbered_series
                is_prefix = bool(cs) and any(len(s) >= 2 and (cs.startswith(s) or s.startswith(cs)) for s in allowed_series)
                if is_exact and unbound and (parsed_sn in unbound or cs in numbered_series):
                    return 0
                if is_exact:
                    return 1
                if is_prefix and unbound and parsed_sn in unbound:
                    return 2
                if is_prefix:
                    return 3
                return 4

            if use_gateway_fallback and douban_gateway.should_skip_mp():
                # 备选通道下顺序查询，且仅当每个待核验季均已出现系列名精确匹配的该季候选时才提前短路
                for q in queries[:6]:
                    found = await search(q)
                    candidates.update(found)
                    if douban_gateway.is_cf_proxy_in_backoff() and not candidates:
                        break
                    if candidates and (
                        not unbound
                        or all(
                            any(
                                _candidate_tier(t) == 0
                                and (_parse_season_from_text(t) == sn or _series_title(t) in {f"{s}{sn}" for s in allowed_series})
                                for t in candidates.values()
                            )
                            for sn in unbound
                        )
                    ):
                        break
            else:
                for found in await asyncio.gather(*(search(q) for q in queries[:8])):
                    candidates.update(found)

            # 过滤明写其它季号或电影版的条目，并按「精确系列+目标季 > 精确系列 > 前缀系列 > 其它」分层排序
            tiered_candidates = [(did, c_title, tier) for did, c_title in candidates.items() if (tier := _candidate_tier(c_title)) is not None]
            if not tiered_candidates and candidates:
                tiered_candidates = [(did, c_title, 4) for did, c_title in candidates.items()]
            if use_gateway_fallback and douban_gateway.should_skip_mp():
                strong_tiers = [it for it in tiered_candidates if it[2] <= 3]
                if strong_tiers:
                    tiered_candidates = strong_tiers
            ranked = [(did, c_title) for did, c_title, _ in sorted(tiered_candidates, key=lambda it: it[2])]
            detail_sem = asyncio.Semaphore(1 if (use_gateway_fallback and douban_gateway.should_skip_mp()) else 3)
            detail_limit = min(8, max(4, 2 * len(unbound))) if (use_gateway_fallback and douban_gateway.should_skip_mp()) else min(48, max(24, 4 * len(unbound)))
            async def bounded_read(did, title):
                async with detail_sem:
                    return await read(did, title, shared_http=http if use_gateway_fallback else None)
            if use_gateway_fallback and douban_gateway.should_skip_mp():
                for did, title in ranked[:detail_limit]:
                    found = await bounded_read(did, title)
                    for sn, info in found.items():
                        if sn not in result:
                            matches.setdefault(sn, []).append(info)
                    if unbound and unbound.issubset(set(result) | set(matches)):
                        break
            else:
                for found in await asyncio.gather(*(bounded_read(did, title) for did, title in ranked[:detail_limit])):
                    for sn, info in found.items():
                        if sn not in result:
                            matches.setdefault(sn, []).append(info)
        for sn, hits in matches.items():
            if len(hits) == 1:
                result[sn] = hits[0]
            else:
                diagnostics.append({"source": "douban", "season": sn, "status": "ambiguous", "reason": "多个候选均匹配，未自动绑定"})
        if (not result or (wanted - set(result))) and not use_gateway_fallback:
            async with httpx.AsyncClient(timeout=8.0) as http:
                web_queries = [(q, source, url, params) for q in queries[:2] for source, url, params in (
                    ("douban_search_page", "https://search.douban.com/movie/subject_search", {"search_text":q,"cat":"1002"}),
                    ("douban_classic_search", "https://www.douban.com/search", {"q":q,"cat":"1002"}),
                )]
                for q, web_source, url, params in web_queries:
                    try:
                        resp = await http.get(url, params=params, headers={"User-Agent":"Mozilla/5.0"})
                        if resp.status_code != 200:
                            raise ValueError(f"HTTP {resp.status_code}")
                        found, state = search_page_candidates(resp.text)
                        new_candidates = [(did, title) for did, title in found.items() if did not in candidates]
                        new_candidates.sort(key=lambda item: _parse_season_from_text(item[1]) not in (wanted - set(result)))
                        for detail_result in await asyncio.gather(*(bounded_read(did, title) for did, title in new_candidates[:12])):
                            for sn, info in detail_result.items():
                                matches.setdefault(sn, []).append(info)
                        candidates.update(found)
                        diagnostics.append({"source":web_source, "query":q, "status":state,
                            "candidate_count":len(found), "reason": {"returned":"网页返回条目候选", "empty":"网页明确显示无结果",
                            "blocked":"豆瓣网页要求验证，未取得搜索结果", "unavailable":"网页没有可读取的结果，可能需要动态加载或登录"}[state]})
                    except (ValueError, httpx.HTTPError, AttributeError) as exc:
                        diagnostics.append({"source":web_source, "query":q, "status":"failed", "reason":lookup_error_reason(exc), "error_type":type(exc).__name__})
                    for sn, hits in matches.items():
                        unique = {info["douban_id"]: info for info in hits}
                        if sn not in result and len(unique) == 1:
                            result[sn] = next(iter(unique.values()))
                    if result and (not wanted or wanted <= set(result)):
                        break
    if not diagnostics:
        diagnostics.append({"source": "douban", "status": "no_match", "reason": "搜索未返回可用候选"})
    return next((i["douban_id"] for i in result.values()), None), result


def _neodb_is_archive_finished(release_date: str | None, year: str | int | None) -> bool:
    """NeoDB 播期审慎判定：仅当首播日（无日按年末折算）距今超过 180 天时判为已完结。"""
    raw_date = str(release_date or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        try:
            dt = datetime.strptime(raw_date, "%Y-%m-%d")
            return (datetime.now() - dt).days > 180
        except ValueError:
            pass
    raw_year = str(year or "").strip()
    if raw_year.isdigit() and len(raw_year) == 4:
        try:
            dt = datetime(int(raw_year), 12, 31)
            return (datetime.now() - dt).days > 180
        except ValueError:
            pass
    return False


def _neodb_season_evidence(
    item: dict[str, Any],
    *,
    wanted: set[int],
    tmdb_id: int | str | None,
    allowed_series: set[str],
    season_years: dict[int, Any] | None = None,
    show_year: int | None = None,
    base_url: str = "https://neodb.social",
) -> tuple[dict[str, Any] | None, str]:
    """对单个 NeoDB 候选条目执行 4 道身份与季号严格核验护栏。"""
    from app.clients.neodb import build_neodb_web_url, extract_external_ids

    if not isinstance(item, dict) or not item:
        return None, "候选为空"
    item_type = str(item.get("type") or "").strip()
    if item_type and item_type.casefold() in ("movie",):
        return None, "候选为电影条目，未采纳"
    if item_type and item_type != "TVSeason":
        return None, f"候选类型 {item_type} 非剧季条目，未采纳"

    ext_ids = extract_external_ids(item)
    cand_tmdb = str(ext_ids.get("tmdb_id") or "").strip()
    cand_tmdb_season = ext_ids.get("tmdb_season")
    target_tmdb = str(tmdb_id or "").strip()

    # 1. TMDB ID 排他校验（最高红线）
    if target_tmdb and cand_tmdb and cand_tmdb != target_tmdb:
        return None, f"绑定另一 TMDB 作品 ({cand_tmdb})，未采纳"
    same_tmdb = bool(target_tmdb and cand_tmdb and cand_tmdb == target_tmdb)

    # 收集候选全部标题（主标题、展示名、原名、多语言本地化标题）
    raw_titles: list[str] = []
    for k in ("display_title", "title", "orig_title"):
        v = str(item.get(k) or "").strip()
        if v and v not in raw_titles:
            raw_titles.append(v)
    for loc in item.get("localized_title") or []:
        if isinstance(loc, dict):
            lt = str(loc.get("text") or "").strip()
            if lt and lt not in raw_titles:
                raw_titles.append(lt)

    # 2. 标题/原名语义匹配（未绑定同 TMDB ID 时必须精确命中）
    cand_series_tokens = {_series_title(t) for t in raw_titles if _series_title(t)}
    numbered_season: int | None = None
    for sn in sorted(wanted):
        if sn > 1:
            numbered_tokens = {f"{s}{sn}" for s in allowed_series if s}
            if cand_series_tokens & numbered_tokens:
                numbered_season = sn
                break
    title_matched = bool(cand_series_tokens & allowed_series) or (numbered_season is not None)
    if not same_tmdb and not title_matched:
        return None, "标题与原名均未精确匹配，未采纳"

    # 3. 季号归属校验
    raw_sn = item.get("season_number")
    field_sn: int | None = int(raw_sn) if (isinstance(raw_sn, int) or str(raw_sn or "").isdigit()) else None
    text_sn: int | None = None
    for t in raw_titles:
        parsed_sn = _parse_season_from_text(t)
        if parsed_sn is not None:
            text_sn = parsed_sn
            break

    if same_tmdb and cand_tmdb_season is not None and field_sn is not None and int(cand_tmdb_season) != field_sn:
        return None, f"外链季号 (S{int(cand_tmdb_season):02d}) 与条目季号 (S{field_sn:02d}) 冲突，未采纳"
    if field_sn is not None and text_sn is not None and field_sn not in (1, text_sn):
        return None, f"标题季号 (S{text_sn:02d}) 与字段季号 (S{field_sn:02d}) 冲突，未采纳"

    resolved_sn: int | None = None
    if same_tmdb and cand_tmdb_season is not None:
        resolved_sn = int(cand_tmdb_season)
    elif field_sn is not None:
        resolved_sn = field_sn
    elif text_sn is not None:
        resolved_sn = text_sn
    elif numbered_season is not None:
        resolved_sn = numbered_season
    elif 1 in wanted:
        resolved_sn = 1

    if resolved_sn is None or (wanted and resolved_sn not in wanted):
        return None, f"候选季号 ({resolved_sn}) 与目标待核验季不符，未采纳"

    # 4. 年份兼容校验（未绑同 TMDB 时校验；S01 严格同年，S02+ 允许 ±1 年跨年偏差）
    raw_release = str(item.get("release_date") or "").strip()
    raw_year = item.get("year")
    cand_year = str(raw_year).strip() if (isinstance(raw_year, int) or str(raw_year or "").isdigit()) else (raw_release[:4] if len(raw_release) >= 4 and raw_release[:4].isdigit() else "")
    if not same_tmdb and cand_year:
        ref_year = (season_years or {}).get(resolved_sn)
        if not ref_year and resolved_sn == 1 and show_year:
            ref_year = show_year
        if ref_year and not _years_compatible(cand_year, ref_year, allow_adjacent=(resolved_sn >= 2)):
            return None, f"条目年份 ({cand_year}) 与目标季年份 ({ref_year}) 不兼容，未采纳"

    raw_ep = item.get("episode_count")
    ep_count = int(raw_ep) if (isinstance(raw_ep, int) or str(raw_ep or "").isdigit()) and int(raw_ep) > 0 else None
    return {
        "season_number": resolved_sn,
        "neodb_uuid": str(item.get("uuid") or "").strip(),
        "neodb_url": build_neodb_web_url(item, base_url=base_url),
        "display_title": str(item.get("display_title") or item.get("title") or "").strip(),
        "orig_title": str(item.get("orig_title") or "").strip(),
        "episode_count": ep_count,
        "year": cand_year,
        "release_date": raw_release,
        "douban_id": str(ext_ids.get("douban_id") or "").strip(),
        "tmdb_id": cand_tmdb,
        "same_tmdb": same_tmdb,
    }, "身份、季号与年份核验通过"


async def _fetch_seasons_via_neodb(
    *,
    show_name: str,
    needed_seasons: list[int],
    seasons_data: dict[int, dict],
    tmdb_id: int | str | None = None,
    work_info: dict[str, Any] | None = None,
    mp_client=None,
    neodb_client=None,
    douban_diagnostics: list[dict[str, Any]] | None = None,
    evidence_out: dict[str, Any] | None = None,
    local_max_by_season: dict[int, int] | None = None,
    log=None,
) -> dict[int, dict[str, Any]]:
    """Pass 3.5：按需触发的 NeoDB 跨源 ID 桥接与季集快照兜底。

    仅在待查季存在集数缺失（total 为空/0）、豆瓣未采纳且播期 evidence_pending，或本地最大集号
    超出 TMDB total 时触发；常规剧季零请求。
    """
    from app.clients.neodb import NeoDBClient
    from app.config import get_settings as _get_mf_settings

    settings = _get_mf_settings()
    if neodb_client is None and not settings.neodb_enabled:
        return {}
    if neodb_client is not None and getattr(neodb_client, "enabled", True) is False:
        return {}

    # 筛选真正存在元数据缺口的待查季（常规已核实季 0 次 NeoDB 请求）
    gap_seasons: list[int] = []
    for sn in needed_seasons:
        s_info = seasons_data.get(sn) or {}
        if s_info.get("candidate_id"):
            continue
        tot = int(s_info.get("total") or 0)
        fusion = s_info.get("source_fusion") if isinstance(s_info.get("source_fusion"), dict) else {}
        dl = fusion.get("douban_lookup") if isinstance(fusion.get("douban_lookup"), dict) else {}
        douban_adopted = (dl.get("status") == "adopted") or bool(s_info.get("douban_id"))
        b_ev = s_info.get("broadcast_evidence") if isinstance(s_info.get("broadcast_evidence"), dict) else {}
        b_status = str(b_ev.get("status") or "")
        local_max = int((local_max_by_season or {}).get(sn) or 0)
        if tot <= 0 or (not douban_adopted and (b_status == "evidence_pending" or (local_max > 0 and local_max > tot))):
            gap_seasons.append(sn)

    if not gap_seasons:
        return {}

    owned_client = neodb_client is None
    client = neodb_client or NeoDBClient()
    base_url = str(getattr(client, "base_url", settings.neodb_base_url) or "https://neodb.social").rstrip("/")
    attempts: list[dict[str, Any]] = []
    raw_candidates: list[dict[str, Any]] = []
    seen_cand_keys: set[str] = set()
    had_network_failure = False

    def _collect_item(it: dict[str, Any]) -> None:
        if not isinstance(it, dict):
            return
        k = str(it.get("uuid") or it.get("url") or it.get("id") or "")
        if k and k in seen_cand_keys:
            return
        if k:
            seen_cand_keys.add(k)
        raw_candidates.append(it)

    clean_title = re.sub(r"\s*\[.*?\]\s*", " ", show_name)
    m_year = re.search(r"[（(](\d{4})[)）]", clean_title)
    show_year = int(m_year.group(1)) if m_year else None
    clean_title = re.sub(r"\s*[（(]\d{4}[)）]\s*", " ", clean_title).strip()
    clean_title = re.sub(r"\s+\d{4}$", "", clean_title).strip() or show_name
    base_queries = _generate_search_queries(show_name)
    main_title = base_queries[0] if base_queries else clean_title

    winfo = work_info if isinstance(work_info, dict) else {}
    orig_name = str(winfo.get("original_name") or "").strip()
    work_name = str(winfo.get("name") or "").strip()
    en_name = str(winfo.get("en_name") or "").strip()
    work_aliases = [str(a).strip() for a in (winfo.get("aliases") or []) if isinstance(a, str) and str(a).strip()]

    # 构建核验用可信标题集合
    allowed_series = {
        _series_title(t)
        for t in [clean_title, main_title, *base_queries, work_name, orig_name, en_name, *work_aliases]
        if isinstance(t, str) and _series_title(t)
    }

    try:
        # Step 1: 外链 302 快取直查（最多前 2 个缺口季）
        if tmdb_id and str(tmdb_id).isdigit():
            for sn in gap_seasons[:2]:
                ext_url = f"https://www.themoviedb.org/tv/{int(tmdb_id)}/season/{sn}"
                item, st, reason = await client.fetch_by_external_url(ext_url)
                att: dict[str, Any] = {
                    "source": "neodb_fetch",
                    "query": ext_url,
                    "status": st,
                    "reason": reason,
                }
                if isinstance(item, dict):
                    att["neodb_uuid"] = str(item.get("uuid") or "")
                    if item.get("episode_count") is not None:
                        att["episode_count"] = item.get("episode_count")
                    _collect_item(item)
                elif st == "failed":
                    had_network_failure = True
                attempts.append(att)

        # Step 2: 关键词检索（original_name 第一优先，上限 3 个去重词）
        season_labels = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二"}
        search_queries: list[str] = []

        def _add_query(q_str: str) -> None:
            q_clean = str(q_str or "").strip()
            if not q_clean:
                return
            if all(q_clean.casefold() != x.casefold() for x in search_queries):
                search_queries.append(q_clean)

        if orig_name and _series_title(orig_name) != _series_title(main_title):
            _add_query(orig_name)
        _add_query(main_title)
        chinese_title = bool(re.search(r"[\u4e00-\u9fff]", main_title))
        for sn in gap_seasons:
            if sn > 1:
                if chinese_title:
                    _add_query(f"{main_title} 第{season_labels.get(sn, sn)}季")
                else:
                    _add_query(f"{orig_name or main_title} Season {sn}")
                break
        if work_name:
            _add_query(work_name)

        for q in search_queries[:3]:
            items, st, reason = await client.search_tv(q)
            att = {
                "source": "neodb_search",
                "query": q,
                "status": st,
                "candidate_count": len(items),
                "reason": reason,
            }
            if st == "failed":
                had_network_failure = True
            attempts.append(att)
            for it in items:
                _collect_item(it)
    finally:
        if owned_client:
            await client.close()

    # Step 3: 对候选执行 4 道严格核验，并按季聚合分裂条目
    season_years = {sn: (seasons_data.get(sn) or {}).get("season_year") for sn in needed_seasons}
    wanted_set = set(gap_seasons)
    verified_by_season: dict[int, list[dict[str, Any]]] = {}
    for cand in raw_candidates:
        ev_item, v_reason = _neodb_season_evidence(
            cand,
            wanted=wanted_set,
            tmdb_id=tmdb_id,
            allowed_series=allowed_series,
            season_years=season_years,
            show_year=show_year,
            base_url=base_url,
        )
        if ev_item is not None:
            sn = int(ev_item["season_number"])
            verified_by_season.setdefault(sn, []).append(ev_item)
            att_m: dict[str, Any] = {
                "source": "neodb_verify",
                "status": "matched",
                "neodb_uuid": ev_item["neodb_uuid"],
                "title": ev_item["display_title"],
                "season": sn,
                "reason": v_reason,
            }
            if ev_item["episode_count"] is not None:
                att_m["episode_count"] = ev_item["episode_count"]
            if ev_item["douban_id"]:
                att_m["douban_id"] = ev_item["douban_id"]
            attempts.append(att_m)
        else:
            if len(attempts) < 28:
                attempts.append({
                    "source": "neodb_verify",
                    "status": "rejected",
                    "neodb_uuid": str(cand.get("uuid") or ""),
                    "title": str(cand.get("display_title") or cand.get("title") or ""),
                    "reason": v_reason,
                })

    tried_douban_ids = {
        str(d.get("subject_id") or "").strip()
        for d in (douban_diagnostics or [])
        if isinstance(d, dict) and str(d.get("subject_id") or "").strip().isdigit()
    }

    lookups_out: dict[int, dict[str, Any]] = {}
    checked_at = datetime.now().isoformat()

    for sn in gap_seasons:
        s_info = dict(seasons_data.get(sn) or {})
        tmdb_total = int(s_info.get("total") or 0)
        local_max = int((local_max_by_season or {}).get(sn) or 0)
        hits = verified_by_season.get(sn) or []

        if not hits:
            lookup_rec: dict[str, Any] = {
                "status": "failed" if had_network_failure else "not_found",
                "checked_at": checked_at,
                "neodb_uuid": "",
                "neodb_url": "",
                "display_title": "",
                "episode_count": None,
                "season_year": "",
                "discovered_douban_id": "",
                "adopted_basis": "none",
                "reason": "NeoDB 请求失败或触发限流，已降级保留原状态" if had_network_failure else "NeoDB 未命中通过核验的本季条目",
                "attempts": attempts[-16:],
            }
            lookups_out[sn] = lookup_rec
            if sn in seasons_data:
                fusion = dict(s_info.get("source_fusion") or {})
                fusion["neodb_lookup"] = lookup_rec
                s_info["source_fusion"] = fusion
                seasons_data[sn] = s_info
            continue

        # 合并同季分裂条目：提取唯一豆瓣 ID，优先选择带豆瓣外链且含集数的条目为主展示项
        douban_ids = list(dict.fromkeys(h["douban_id"] for h in hits if h.get("douban_id")))
        discovered_douban_id = douban_ids[0] if len(douban_ids) == 1 else ""
        # 按优先级挑代表条目：有豆瓣外链且有集数 > 有集数且更丰富 > 同 TMDB 强绑定 > 首个命中
        ranked_hits = sorted(
            hits,
            key=lambda h: (
                bool(h.get("douban_id") and h.get("episode_count")),
                bool(h.get("episode_count")),
                int(h.get("episode_count") or 0) if (tmdb_total == 0 or not h.get("same_tmdb") or int(h.get("episode_count") or 0) > tmdb_total) else 0,
                bool(h.get("same_tmdb")),
            ),
            reverse=True,
        )
        primary_hit = ranked_hits[0]
        neodb_ep = primary_hit.get("episode_count")
        neodb_same_tmdb = bool(primary_hit.get("same_tmdb")) or any(h.get("same_tmdb") and h.get("episode_count") == neodb_ep for h in hits)
        neodb_year = primary_hit.get("year") or next((h["year"] for h in hits if h.get("year")), "")
        neodb_release = primary_hit.get("release_date") or next((h["release_date"] for h in hits if h.get("release_date")), "")
        neodb_year_from_other = bool(not primary_hit.get("year") and neodb_year)
        neodb_release_from_other = bool(not primary_hit.get("release_date") and neodb_release)

        lookup_rec = {
            "status": "not_found",
            "checked_at": checked_at,
            "neodb_uuid": primary_hit["neodb_uuid"],
            "neodb_url": primary_hit["neodb_url"],
            "display_title": primary_hit["display_title"],
            "episode_count": neodb_ep,
            "neodb_snapshot_episode_count": neodb_ep,
            "primary_total_before": tmdb_total,
            "season_year": neodb_year,
            "release_date": neodb_release,
            "field_provenance": {
                "year_from_other_hit": neodb_year_from_other,
                "release_date_from_other_hit": neodb_release_from_other,
            },
            "discovered_douban_id": discovered_douban_id,
            "adopted_basis": "none",
            "reason": "",
            "attempts": attempts[-16:],
        }

        # ── 策略 A：反查豆瓣 ID 回喂豆瓣详情（最高优先级） ──
        bridged_done = False
        already_has_douban = bool(s_info.get("douban_id"))
        if (
            discovered_douban_id
            and not already_has_douban
            and discovered_douban_id not in tried_douban_ids
            and _can_query_douban(mp_client)
        ):
            bridge_diags: list[dict[str, Any]] = []
            try:
                _, db_seasons = await _fetch_seasons_via_douban(
                    mp_client=mp_client,
                    show_name=show_name,
                    log=log,
                    needed_seasons=[sn],
                    extra_queries=[primary_hit["display_title"], primary_hit["orig_title"]],
                    tmdb_id=int(tmdb_id) if str(tmdb_id or "").isdigit() else None,
                    season_years={sn: s_info.get("season_year") or neodb_year},
                    diagnostics=bridge_diags,
                    known_bindings={sn: discovered_douban_id},
                    direct_bindings_only=True,
                )
            except Exception as exc:
                db_seasons = {}
                bridge_diags.append({
                    "source": "douban_detail",
                    "subject_id": discovered_douban_id,
                    "status": "failed",
                    "reason": f"NeoDB 桥接回读豆瓣异常: {type(exc).__name__}",
                })
            db_hit = db_seasons.get(sn)
            if db_hit and int(db_hit.get("total") or 0) > 0:
                merged = _merge_season_sources(s_info, db_hit)
                db_tot_val = int(db_hit["total"])
                # 若 TMDB 为残缺词条且本地集数匹配豆瓣核实集数（如 TMDB 2 集 vs 豆瓣 8 集），同步修正 total 避免误报越界
                if (
                    tmdb_total > 0
                    and local_max > tmdb_total
                    and db_tot_val > tmdb_total
                    and (local_max == db_tot_val or local_max <= db_tot_val < 1.5 * max(local_max, tmdb_total))
                ):
                    merged["total"] = db_tot_val
                fusion = dict(merged.get("source_fusion") or {})
                fusion["douban_lookup"] = {
                    "status": "adopted",
                    "checked_at": checked_at,
                    "attempts": (list(douban_diagnostics or []) + bridge_diags)[-32:],
                }
                lookup_rec["status"] = "bridged_douban"
                lookup_rec["adopted_basis"] = "douban_bridge"
                lookup_rec["episode_count"] = db_tot_val
                lookup_rec["douban_verified_episode_count"] = db_tot_val
                lookup_rec["reason"] = f"通过 NeoDB 反查豆瓣 {discovered_douban_id} 并核验本季 {db_tot_val} 集资料"
                fusion["neodb_lookup"] = lookup_rec
                merged["source_fusion"] = fusion
                seasons_data[sn] = merged
                bridged_done = True
                if log:
                    log.info("NeoDB 桥接豆瓣成功 %s S%02d -> 豆瓣 %s (%d 集)", show_name, sn, discovered_douban_id, db_tot_val)

        if bridged_done:
            lookups_out[sn] = lookup_rec
            continue

        # ── 策略 B1：零集数兜底恢复（TMDB 404 / 未收录季） ──
        if tmdb_total <= 0:
            if neodb_ep and neodb_ep > 0:
                is_archive_done = _neodb_is_archive_finished(neodb_release, neodb_year)
                s_info["total"] = neodb_ep
                s_info["neodb_total"] = neodb_ep
                s_info["season_listed"] = True
                s_info["episodes_tba"] = False
                if neodb_year and not s_info.get("season_year"):
                    s_info["season_year"] = neodb_year
                s_info["finished"] = is_archive_done
                if is_archive_done:
                    s_info["broadcast_evidence"] = {
                        "status": "finished",
                        "schedule_verified": True,
                        "source": "neodb_archive",
                        "fetched_at": checked_at,
                        "date_precision": "day" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", neodb_release) else "year",
                        "inferred_finished": True,
                        "inferred_date": neodb_release or neodb_year,
                        "inference_method": "archive_date_over_180d",
                        "missing_evidence_reason": "",
                    }
                else:
                    s_info["broadcast_evidence"] = {
                        "status": "evidence_pending",
                        "schedule_verified": False,
                        "source": "neodb_snapshot",
                        "fetched_at": checked_at,
                        "date_precision": "day" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", neodb_release) else ("year" if neodb_year else "none"),
                        "missing_evidence_reason": f"NeoDB 收录 {neodb_ep} 集，缺少单集播期，待核实是否播毕",
                    }
                lookup_rec["status"] = "adopted"
                lookup_rec["adopted_basis"] = "neodb_snapshot"
                lookup_rec["reason"] = f"通过 NeoDB 季集快照恢复本季 {neodb_ep} 集" + ("（历史年份已超过 180 天）" if is_archive_done else "（播期待核实）")
                fusion = dict(s_info.get("source_fusion") or {})
                fusion["neodb_lookup"] = lookup_rec
                s_info["source_fusion"] = fusion
                seasons_data[sn] = s_info
                if log:
                    log.info("NeoDB 快照恢复 %s S%02d -> %d 集 (finished=%s)", show_name, sn, neodb_ep, is_archive_done)
            else:
                lookup_rec["status"] = "matched_no_count"
                lookup_rec["adopted_basis"] = "none"
                lookup_rec["reason"] = (
                    f"命中 NeoDB 条目但未收录集数，已提取豆瓣 {discovered_douban_id} 供参考"
                    if discovered_douban_id
                    else "命中 NeoDB 条目但未收录集数"
                )
                if sn in seasons_data:
                    fusion = dict(s_info.get("source_fusion") or {})
                    fusion["neodb_lookup"] = lookup_rec
                    s_info["source_fusion"] = fusion
                    seasons_data[sn] = s_info
            lookups_out[sn] = lookup_rec
            continue

        # ── 策略 B2（残缺词条补全）与 策略 C（口径冲突保护） ──
        if neodb_ep and neodb_ep > 0:
            b_ev = s_info.get("broadcast_evidence") if isinstance(s_info.get("broadcast_evidence"), dict) else {}
            is_incomplete_patch = (
                neodb_ep > tmdb_total
                and local_max > tmdb_total
                and (local_max == neodb_ep or local_max <= neodb_ep < 1.5 * max(local_max, tmdb_total))
            )
            is_split_conflict = (
                not neodb_same_tmdb
                and max(neodb_ep, tmdb_total) >= 1.5 * min(neodb_ep, tmdb_total)
            )
            if is_incomplete_patch:
                s_info["total"] = neodb_ep
                s_info["neodb_total"] = neodb_ep
                if not s_info.get("finished"):
                    new_b_ev = dict(b_ev)
                    if new_b_ev.get("status") not in ("finished", "airing", "upcoming"):
                        new_b_ev["status"] = "evidence_pending"
                        new_b_ev["schedule_verified"] = False
                        new_b_ev["missing_evidence_reason"] = f"已由 NeoDB 补齐残缺集数（{tmdb_total} -> {neodb_ep} 集），缺少单集播期，待核实是否播毕"
                    s_info["broadcast_evidence"] = new_b_ev
                lookup_rec["status"] = "adopted"
                lookup_rec["adopted_basis"] = "neodb_incomplete_patch"
                lookup_rec["reason"] = f"TMDB 仅收录 {tmdb_total} 集且本地已识别至第 {local_max} 集，采用 NeoDB {neodb_ep} 集补全"
            elif is_split_conflict:
                # 策略 C：严禁覆写主源 total，防动态漫/短剧拆分版制造假缺集
                lookup_rec["status"] = "reference_only"
                lookup_rec["adopted_basis"] = "none"
                lookup_rec["reason"] = f"NeoDB 收录 {neodb_ep} 集，与 TMDB ({tmdb_total} 集) 存在 >=1.5x 口径差异，仅作参考不覆写"
            else:
                lookup_rec["status"] = "reference_only"
                lookup_rec["adopted_basis"] = "none"
                lookup_rec["reason"] = f"NeoDB 收录 {neodb_ep} 集，已留作补充参考"
        else:
            lookup_rec["status"] = "matched_no_count"
            lookup_rec["adopted_basis"] = "none"
            lookup_rec["reason"] = (
                f"命中 NeoDB 条目但未收录集数，已提取豆瓣 {discovered_douban_id} 供参考"
                if discovered_douban_id
                else "命中 NeoDB 条目但未收录集数"
            )

        fusion = dict(s_info.get("source_fusion") or {})
        fusion["neodb_lookup"] = lookup_rec
        s_info["source_fusion"] = fusion
        seasons_data[sn] = s_info
        lookups_out[sn] = lookup_rec

    if evidence_out is not None and lookups_out:
        evidence_out.setdefault("neodb_lookups", {}).update(lookups_out)
    return lookups_out


async def auto_recalibrate_season(
    show_name: str,
    season_num: int,
    recognized: list[int],
    current_total: int | None,
    current_tmdb_id: int | None,
    tmdb_client=None,
    mp_client=None,
    log=None,
    neodb_client=None,
) -> tuple[int | None, bool, int | None, str | None]:
    """对存在超范围集数 (Overflow) 或缺失官方集数的季度进行自动自愈校准。

    核心逻辑：
    1. 当本地已识别集数超过官方总集数（如本地 18 集，元数据仅 10 集）时，不武断报错；
    2. 优先通过 TMDB 检索多候选条目，按照“集数拟合度（精确吻合 +80 分）+ 年份契合度 + 标题纯度”进行多维打分竞选；
    3. 若 TMDB 无法满足，自动升轨至豆瓣双轨检索（Suggest API + MoviePilot 媒体详情代理），
       定向检索对应季度条目，精准提取真实总集数；
    4. 成功校准后，自动返回更新后的总集数、完结状态与真实 TMDB ID。

    Returns:
        (calibrated_total, is_finished, calibrated_tmdb_id, source_desc)
    """
    if not recognized:
        return current_total, False, current_tmdb_id, None

    target_count = max(len(recognized), max(recognized))
    if target_count <= 0:
        return current_total, False, current_tmdb_id, None

    clean_title = re.sub(r"\s*\[.*?\]\s*", " ", show_name)
    m_year = re.search(r"\((\d{4})\)", clean_title)
    show_year = int(m_year.group(1)) if m_year else None
    clean_title = re.sub(r"\s*\(\d{4}\)\s*", " ", clean_title).strip()
    clean_title = re.sub(r"\s+\d{4}$", "", clean_title).strip()
    if not clean_title:
        clean_title = show_name

    # ── 1. TMDB 多候选深度集数拟合竞选 ─────────────────────
    if tmdb_client:
        try:
            queries = _generate_search_queries(show_name)
            candidate_pool: list[dict] = []
            seen_cids = set()

            for q in queries:
                try:
                    cands = await tmdb_client.search_tv(q)
                    for cand in cands[:8]:
                        cid = cand.get("id")
                        if not cid or cid in seen_cids:
                            continue
                        seen_cids.add(cid)
                        candidate_pool.append(cand)
                except Exception:
                    pass
                if len(candidate_pool) >= 12:
                    break

            best_cand = None
            best_score = -9999

            for cand in candidate_pool:
                cid = cand.get("id")
                if current_tmdb_id and str(cid) != str(current_tmdb_id):
                    continue
                cname = cand.get("name") or ""
                air_date = cand.get("first_air_date") or ""
                c_year = int(air_date[:4]) if len(air_date) >= 4 and air_date[:4].isdigit() else None

                try:
                    detail = await tmdb_client.get_tv_detail(cid)
                    for s in detail.get("seasons", []):
                        if s.get("season_number") == season_num:
                            cnt = s.get("episode_count") or 0
                            if cnt <= 0:
                                continue

                            score = 0
                            # A: 集数拟合度（核心权重）
                            if cnt == target_count:
                                score += 80  # 完美全覆盖且不产生任何超范围
                            elif cnt > target_count:
                                score += 25  # 官方更多（可能连载中或含花絮加更）
                            else:
                                score -= (target_count - cnt) * 12  # 官方仍少于本地，仍会造成溢出，重罚

                            # B: 年份契合度
                            if show_year and c_year:
                                if show_year == c_year:
                                    score += 35
                                elif abs(show_year - c_year) <= 1:
                                    score += 15
                                else:
                                    score -= 20

                            # C: 标题语义纯净度
                            if clean_title == cname.strip():
                                score += 25
                            elif clean_title in cname:
                                score += 15

                            s_finished = False
                            s_air = s.get("air_date") or ""
                            if s_air:
                                try:
                                    from datetime import datetime as _dt
                                    s_d = _dt.strptime(s_air, "%Y-%m-%d")
                                    if (_dt.now() - s_d).days > 180:
                                        s_finished = True
                                except Exception:
                                    pass

                            if score > best_score:
                                best_score = score
                                best_cand = {
                                    "tmdb_id": cid,
                                    "name": cname,
                                    "total": cnt,
                                    "finished": s_finished,
                                    "source": f"TMDB系列 [{cname}] (ID={cid})",
                                }
                except Exception:
                    pass

            if best_cand and best_score >= 50 and best_cand["total"] >= target_count:
                if log:
                    log.info(
                        "剧集 %s S%02d TMDB 自愈校准优胜选出: %s, 官方集数 %d 集 (拟合得分=%d)",
                        show_name, season_num, best_cand["source"], best_cand["total"], best_score
                    )
                return best_cand["total"], best_cand["finished"], best_cand["tmdb_id"], best_cand["source"]
        except Exception as e:
            if log:
                log.warning("TMDB 自愈校准执行异常: %s", e)

    if _can_query_douban(mp_client):
        _, seasons = await _fetch_seasons_via_douban(
            mp_client, show_name, log, [season_num], tmdb_id=current_tmdb_id)
        info = seasons.get(season_num)
        if info and info["total"] >= target_count:
            return info["total"], info["finished"], current_tmdb_id, f"豆瓣条目 {info['douban_id']}"

    # NeoDB 兜底校准（当 TMDB 与豆瓣均未能满足本地集数时）
    neodb_seasons: dict[int, dict] = (
        {season_num: {"total": current_total}} if current_total and current_total > 0 else {}
    )
    nb_lookups = await _fetch_seasons_via_neodb(
        show_name=show_name,
        needed_seasons=[season_num],
        seasons_data=neodb_seasons,
        tmdb_id=current_tmdb_id,
        mp_client=mp_client,
        neodb_client=neodb_client,
        local_max_by_season={season_num: target_count},
        log=log,
    )
    nb_info = neodb_seasons.get(season_num)
    nb_lookup = nb_lookups.get(season_num) or {}
    if (
        nb_info
        and int(nb_info.get("total") or 0) >= target_count
        and nb_lookup.get("status") in ("bridged_douban", "adopted")
    ):
        src_desc = (
            f"豆瓣条目 {nb_info['douban_id']}（NeoDB 桥接）"
            if nb_lookup.get("status") == "bridged_douban" and nb_info.get("douban_id")
            else f"NeoDB 条目 {nb_lookup.get('neodb_uuid') or 'snapshot'}"
        )
        return int(nb_info["total"]), bool(nb_info.get("finished", False)), current_tmdb_id, src_desc

    return current_total, False, current_tmdb_id, None


def _merge_season_sources(primary: dict, secondary: dict | None) -> dict:
    info = {**primary, "douban_checked": True}
    if not secondary:
        return info
    tmdb_total = primary.get("total") or 0
    db_total = int(secondary.get("total") or 0)
    if not tmdb_total:
        merged = {**info, **secondary}
        merged["source_fusion"] = {
            "tmdb_total": 0,
            "douban_total": db_total,
            "douban_id": secondary.get("douban_id"),
            "douban_bound": bool(secondary.get("bound")),
            "adopted_total": db_total,
            "adopted_basis": "douban_only",
        }
        return merged

    merged = {
        **info,
        "tmdb_total": tmdb_total,
        "douban_total": db_total,
        "douban_id": secondary["douban_id"],
        "bound": bool(secondary.get("bound")),
        "douban_finished": bool(secondary.get("finished", False)),
        "is_split_edition": (
            bool(db_total > 0 and max(tmdb_total, db_total) >= 1.5 * min(tmdb_total, db_total))
        ),
    }

    # 按事实融合豆瓣与 TMDB 播期证据：绝不让超出豆瓣正片期数的无日期衍生/加更条目（如 E42）覆盖整季正片播毕结论
    b_ev = dict(primary.get("broadcast_evidence") or {})
    if db_total > 0 and b_ev:
        reg_range = set(range(1, db_total + 1))
        aired_set = {int(x) for x in (b_ev.get("aired_episodes") or []) if str(x).isdigit() and int(x) > 0}
        upcoming_set = {int(x) for x in (b_ev.get("upcoming_episodes") or []) if str(x).isdigit() and int(x) > 0}
        today_set = {int(x) for x in (b_ev.get("today_scheduled_episodes") or []) if str(x).isdigit() and int(x) > 0}
        undated_set = {int(x) for x in (b_ev.get("undated_episodes") or []) if str(x).isdigit() and int(x) > 0}
        reg_future = reg_range & (upcoming_set | today_set)
        reg_undated = reg_range & undated_set
        extra_undated = sorted(e for e in undated_set if e > db_total)

        if b_ev.get("status") == "evidence_pending":
            if (reg_range <= aired_set or secondary.get("finished")) and not reg_future and not reg_undated:
                b_ev["status"] = "finished"
                b_ev["schedule_verified"] = True
                b_ev["source"] = "tmdb_douban_fused"
                b_ev["undated_extra_ignored"] = extra_undated
                b_ev["missing_evidence_reason"] = ""
                merged["finished"] = True
                merged["broadcast_evidence"] = b_ev
            elif reg_future:
                b_ev["status"] = "airing" if (aired_set & reg_range) else "upcoming"
                b_ev["schedule_verified"] = True
                b_ev["source"] = "tmdb_douban_fused"
                b_ev["missing_evidence_reason"] = ""
                merged["finished"] = False
                merged["broadcast_evidence"] = b_ev
            elif secondary.get("bound") and not reg_future and len(aired_set & reg_range) >= db_total:
                b_ev["status"] = "finished"
                b_ev["schedule_verified"] = True
                b_ev["source"] = "tmdb_douban_fused"
                b_ev["undated_extra_ignored"] = extra_undated
                b_ev["missing_evidence_reason"] = ""
                merged["finished"] = True
                merged["broadcast_evidence"] = b_ev

    merged["source_fusion"] = {
        "tmdb_total": tmdb_total,
        "douban_total": db_total,
        "douban_id": secondary.get("douban_id"),
        "douban_bound": bool(secondary.get("bound")),
        "douban_finished": bool(secondary.get("finished", False)),
        "tmdb_broadcast_status": (primary.get("broadcast_evidence") or {}).get("status") or "",
        "fused_broadcast_status": (merged.get("broadcast_evidence") or {}).get("status") or "",
        "is_split_edition": merged["is_split_edition"],
    }
    return merged


def unverified_metadata_candidates(evidence: dict, tmdb_id, season_number: int) -> list[dict]:
    """同时识别新参考候选和旧版本误当成主条目资料的候选。"""
    if evidence.get("metadata_binding_verified"):
        return []
    return [c for c in (evidence.get("candidates") or []) if isinstance(c, dict)
            and str(c.get("season_number")) == str(season_number)
            and (c.get("result") == "reference_only" or (
                c.get("result") == "accepted" and str(c.get("tmdb_id")) != str(tmdb_id)))]


def metadata_reference_note(
    tmdb_id, season_number: int, candidates: list[dict], recognized: list[int] | None = None
) -> str:
    candidate = candidates[0]
    count = candidate.get("episode_count") or "未知"
    pos_rec = sorted({int(x) for x in (recognized or []) if str(x).isdigit() and int(x) > 0})
    rec_prefix = ""
    if pos_rec:
        ep_span = f"E{pos_rec[0]:02d}–E{pos_rec[-1]:02d}" if len(pos_rec) > 1 else f"E{pos_rec[0]:02d}"
        rec_prefix = f"已识别 {ep_span}，共 {len(pos_rec)} 集；暂不确定全季总集数。"
    return (
        f"{rec_prefix}目录 TMDB {tmdb_id or '未标注'} 的第 {season_number} 季资料尚未核实；"
        f"搜索候选 TMDB {candidate.get('tmdb_id')} 收录 {count} 集，仅供参考。"
        "这不代表本地文件属于另一作品，也不据此要求修改目录 ID。"
        "若你已核实，可点击「人工确认」补充结果，必要时在详情中核对作品映射。"
    )


async def _resolve_show_metadata(
    show_name: str,
    needed_seasons: list[int],
    tmdb_id_num: int | None,
    mp_client,
    tmdb_client=None,
    log=None,
    evidence_out: dict[str, Any] | None = None,
    known_douban_bindings: dict[int, str] | None = None,
    neodb_client=None,
    local_max_by_season: dict[int, int] | None = None,
    recheck_mode: str = "standard",
    timings_out: dict[str, Any] | None = None,
) -> tuple[int | None, dict[int, dict]]:
    """多层闭环媒体元数据解析引擎：
    Pass 1: 本地指定的 TMDB ID 查询 (若有效则保留；若主条目有效但仅缺部分季，绝不把外剧强行当成同剧)
    Pass 2: TMDB 标题级多维智能打分检索（未绑定时匹配；已有目录 ID 时其他候选仅供核对）
    Pass 3: 豆瓣双轨深度检索（兼容拆分版口径与季号拒绝理由记录）
    Pass 4: MoviePilot TMDB 兜底检索

    Returns:
        (resolved_tmdb_id, seasons_data)
    """
    seasons_data: dict[int, dict] = {}
    resolved_id: int | None = tmdb_id_num
    meta_probe: dict[str, Any] = {}
    primary_valid = False
    ev = evidence_out if evidence_out is not None else {}
    ev.setdefault("candidates", [])
    ev.setdefault("candidate_conflicts", {})
    ev.setdefault("rejected_douban", [])

    def is_complete() -> bool:
        if not needed_seasons:
            return bool(seasons_data)
        for sn in needed_seasons:
            if sn not in seasons_data or not (seasons_data[sn].get("total") or 0) > 0:
                return False
        return True

    # 1. 优先尝试本地指定的 TMDB ID
    if tmdb_id_num and (mp_client or tmdb_client):
        try:
            seasons_data = await _fetch_seasons_by_tmdb_id(
                mp_client, tmdb_id_num, log, tmdb_client=tmdb_client, meta_out=meta_probe, needed_seasons=needed_seasons
            )
        except TypeError:
            # 兼容仅接受 3 参的老式单测 Mock
            seasons_data = await _fetch_seasons_by_tmdb_id(mp_client, tmdb_id_num, log)

        if seasons_data:
            primary_valid = True
        else:
            if meta_probe.get("fetch_failed"):
                ev["fetch_failed"] = True
                ev["meta_error"] = meta_probe.get("error") or "元数据请求超时/失败"
                if log:
                    log.warning("TMDB %d 元数据查询失败: %s（保留待重查状态，不清除绑定）", tmdb_id_num, ev["meta_error"])
            else:
                if log:
                    log.warning("目录 TMDB %d 未取得季资料，保留原 ID；搜索结果仅供核对", tmdb_id_num)

    if meta_probe.get("work_info"):
        ev["work_info"] = meta_probe["work_info"]

    # 2. TMDB 标题与母系列检索
    queries = _generate_search_queries(show_name)
    discovered_cn: list[str] = []

    clean_name = re.sub(r"\s*\[.*?\]\s*", " ", show_name)
    m_year = re.search(r"\((\d{4})\)", clean_name)
    show_year = int(m_year.group(1)) if m_year else None
    clean_name = re.sub(r"\s*\(\d{4}\)\s*", " ", clean_name).strip()
    clean_name = re.sub(r"\s+\d{4}$", "", clean_name).strip()

    if tmdb_client and not is_complete() and not ev.get("fetch_failed"):
        missing_seasons = [sn for sn in needed_seasons if sn not in seasons_data or not (seasons_data[sn].get("total") or 0) > 0]

        candidate_pool: list[dict] = []
        seen_cids = set()
        search_errors: list[str] = []

        for q in queries:
            try:
                if callable(getattr(type(tmdb_client), "fetch_search_tv", None)):
                    cands, s_status, s_err = await tmdb_client.fetch_search_tv(q)
                    if s_status == "error":
                        search_errors.append(s_err or "TMDB 搜索失败")
                        continue
                else:
                    cands = await tmdb_client.search_tv(q)
                for cand in (cands or [])[:8]:
                    cid = cand.get("id")
                    if not cid or cid in seen_cids:
                        continue
                    seen_cids.add(cid)
                    cname = cand.get("name") or ""
                    air_date = cand.get("first_air_date") or ""
                    c_year = int(air_date[:4]) if len(air_date) >= 4 and air_date[:4].isdigit() else None

                    cand_score = 0
                    if show_year and c_year:
                        if show_year == c_year:
                            cand_score += 40
                        elif abs(show_year - c_year) <= 1:
                            cand_score += 20
                        else:
                            cand_score -= 20

                    if clean_name and cname.strip() == clean_name:
                        cand_score += 30
                    elif clean_name and clean_name in cname:
                        cand_score += 15

                    candidate_pool.append({
                        "id": cid,
                        "name": cname,
                        "original_name": cand.get("original_name") or "",
                        "score": cand_score,
                        "exact": (_series_title(clean_name) in {_series_title(cname), _series_title(cand.get("original_name") or "")}
                                  and (not show_year or show_year == c_year)),
                        "year": c_year,
                    })
            except Exception as e:
                search_errors.append(str(e) or type(e).__name__)
                if log:
                    log.warning("TMDB 搜索 '%s' 异常: %s", q, e)
            if len(candidate_pool) >= 12:
                break

        if not candidate_pool and search_errors:
            ev["fetch_failed"] = True
            ev["meta_error"] = search_errors[0]

        candidate_pool.sort(key=lambda x: (str(x["id"]) == str(tmdb_id_num), x["exact"], x["score"]), reverse=True)
        exact_ids = {c["id"] for c in candidate_pool if c["exact"]}

        for cand in candidate_pool:
            cid = cand["id"]
            cname = cand["name"]
            if cname and cname not in discovered_cn:
                discovered_cn.append(cname)
            try:
                detail = await tmdb_client.get_tv_detail(cid)
                matched_any = False
                for s in detail.get("seasons", []):
                    sn = s.get("season_number")
                    cnt = s.get("episode_count") or 0
                    if sn in missing_seasons and cnt > 0 and sn not in seasons_data:
                        s_finished = False
                        s_air = s.get("air_date") or ""
                        if s_air:
                            try:
                                from datetime import datetime as _dt
                                s_d = _dt.strptime(s_air, "%Y-%m-%d")
                                if (_dt.now() - s_d).days > 180 or detail.get("status") == "Ended":
                                    s_finished = True
                            except Exception:
                                pass
                        # 目录已有显式 ID，即使此次未取得资料，也不能借用另一候选的集数。
                        if tmdb_id_num and str(cid) != str(tmdb_id_num):
                            candidate_reference = {
                                "tmdb_id": cid,
                                "name": cname,
                                "original_name": detail.get("original_name") or cand.get("original_name") or "",
                                "season_number": sn,
                                "episode_count": cnt,
                                "season_year": str(s_air)[:4],
                                "first_air_date": str(detail.get("first_air_date") or ""),
                                "status": detail.get("status") or "",
                                "score": cand["score"],
                            }
                            if primary_valid:
                                ev["candidate_conflicts"].setdefault(sn, []).append(candidate_reference)
                            ev["candidates"].append({
                                "tmdb_id": cid,
                                "name": cname,
                                "season_number": sn,
                                "episode_count": cnt,
                                "result": "rejected_as_primary" if primary_valid else "reference_only",
                                "reason": f"目录 TMDB {tmdb_id_num} 尚无本季可用资料；候选仅供核对，不用于判定文件归属或本季集数",
                            })
                            continue

                        seasons_data[sn] = {
                            "total": cnt,
                            "finished": s_finished,
                            "season_listed": True,
                            "episodes_tba": False,
                            "season_year": str(s_air)[:4],
                        }
                        if ((tmdb_id_num and str(cid) != str(tmdb_id_num)) or
                                (not tmdb_id_num and exact_ids != {cid})):
                            seasons_data[sn]["candidate_id"] = cid
                        ev["candidates"].append({
                            "tmdb_id": cid,
                            "name": cname,
                            "season_number": sn,
                            "episode_count": cnt,
                            "result": "accepted",
                            "reason": "按剧名/年份候选匹配",
                        })
                        matched_any = True
                        if log:
                            log.info("剧集 %s 缺失第 S%02d 季，通过 TMDB 检索系列 [%s] (ID=%d, 得分=%d) 成功补齐: %d 集",
                                     show_name, sn, cname, cid, cand["score"], cnt)
                if matched_any and not resolved_id:
                    resolved_id = cid
            except Exception:
                pass
            if is_complete():
                break

    # 3. 豆瓣双轨深度检索与交叉核对
    douban_diagnostics: list[dict[str, Any]] = []
    if _can_query_douban(mp_client):
        _t0_db = time.monotonic()
        db_id, db_seasons = await _fetch_seasons_via_douban(
            mp_client=mp_client,
            show_name=show_name,
            log=log,
            needed_seasons=needed_seasons,
            extra_queries=discovered_cn,
            tmdb_id=tmdb_id_num,
            season_years={sn: s.get("season_year") for sn, s in seasons_data.items()},
            diagnostics=douban_diagnostics,
            known_bindings=known_douban_bindings,
        )
        if timings_out is not None:
            timings_out["douban_ms"] = round((time.monotonic() - _t0_db) * 1000, 1)
        for sn in needed_seasons:
            if sn in db_seasons or sn in seasons_data:
                seasons_data[sn] = _merge_season_sources(seasons_data.get(sn, {}), db_seasons.get(sn))
                fusion = seasons_data[sn].setdefault("source_fusion", {})
                fusion["douban_lookup"] = {
                    "status": _douban_lookup_status(douban_diagnostics, sn in db_seasons),
                    "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "attempts": douban_diagnostics[-32:],
                }
        ev["rejected_douban"] = [d for d in douban_diagnostics if d["status"] != "matched"]
        if log and db_seasons:
            log.info("豆瓣季度核对 %s: %s", show_name, {sn: (v["douban_id"], v["total"]) for sn, v in db_seasons.items()})

    # 3.5 NeoDB 按需跨源 ID 桥接与季集快照兜底（常规已核实剧季零请求）
    if not ev.get("fetch_failed"):
        _t0_ndb = time.monotonic()
        await _fetch_seasons_via_neodb(
            show_name=show_name,
            needed_seasons=needed_seasons,
            seasons_data=seasons_data,
            tmdb_id=resolved_id or tmdb_id_num,
            work_info=ev.get("work_info"),
            mp_client=mp_client,
            neodb_client=neodb_client,
            douban_diagnostics=douban_diagnostics,
            evidence_out=ev,
            local_max_by_season=local_max_by_season,
            log=log,
        )
        if timings_out is not None:
            timings_out["neodb_ms"] = round((time.monotonic() - _t0_ndb) * 1000, 1)

    # 4. 若依然无信息且未指定有效 tmdb_id，通过 MoviePilot 兜底检索
    if not is_complete() and not resolved_id and not ev.get("fetch_failed") and mp_client:
        mp_tid, mp_tmdb_data = await _fetch_tmdb_via_mp(mp_client, show_name, log)
        if mp_tmdb_data:
            for sn, info in mp_tmdb_data.items():
                if sn not in seasons_data or not (seasons_data[sn].get("total") or 0) > 0:
                    seasons_data[sn] = info
            if mp_tid and not resolved_id:
                resolved_id = mp_tid

    # 5. 当 TMDB/豆瓣缺失播期或总集数（如 evidence_pending 或无集数）时，自动探测 MoviePilot 站点整季包信息（如「全10期」「Complete」）
    if mp_client and not ev.get("fetch_failed") and callable(getattr(mp_client, "search_resources", None)):
        probe_tid = resolved_id or tmdb_id_num
        work_info = ev.get("work_info") or {}
        trusted_aliases = ()
        if probe_tid and str(work_info.get("tmdb_id") or "") == str(probe_tid):
            trusted_aliases = tuple(dict.fromkeys(str(t).strip() for t in (
                work_info.get("name"), work_info.get("original_name"), work_info.get("en_name"),
                *(work_info.get("aliases") or []),
            ) if isinstance(t, str) and t.strip()))
        for sn in needed_seasons:
            s_info = seasons_data.get(sn) or {}
            if s_info.get("finished") or s_info.get("episodes_tba") or s_info.get("candidate_id"):
                continue
            b_ev = s_info.get("broadcast_evidence") if isinstance(s_info.get("broadcast_evidence"), dict) else {}
            b_status = str((b_ev or {}).get("status") or "")
            needs_pack_probe = (
                b_status == "evidence_pending"
                or (not s_info.get("total") and b_status not in ("airing", "upcoming"))
            )
            if not needs_pack_probe or b_ev.get("upcoming_episodes") or b_ev.get("today_scheduled_episodes"):
                continue
            # 符合排期待更新观察候选（近期 0-90 天有连续有日期前缀 + 尾段未知）时，常规核对不在前台等待慢速整季包搜索；仅深度核对执行
            if recheck_mode != "deep" and b_status == "evidence_pending":
                _aired_p = sorted({int(x) for x in (b_ev.get("aired_episodes") or []) if str(x).isdigit() and int(x) > 0})
                _und_p = sorted({int(x) for x in (b_ev.get("undated_episodes") or []) if str(x).isdigit() and int(x) > 0})
                _last_ad_p = str(b_ev.get("last_aired_on") or "")[:10]
                if (
                    _aired_p
                    and _aired_p == list(range(1, len(_aired_p) + 1))
                    and (_und_p and min(_und_p) > len(_aired_p))
                    and re.fullmatch(r"\d{4}-\d{2}-\d{2}", _last_ad_p)
                ):
                    try:
                        _days_p = (datetime.now(BIZ_TZ).date() - datetime.strptime(_last_ad_p, "%Y-%m-%d").date()).days
                        if 0 <= _days_p <= 90:
                            continue
                    except Exception:
                        pass
            _t0_pk = time.monotonic()
            conflict: dict[str, Any] = {}
            pack_ev = await _probe_mp_season_pack_evidence(
                mp_client=mp_client,
                show_name=show_name,
                clean_title=clean_name or show_name,
                tmdb_id=probe_tid,
                season_num=sn,
                season_year=str(s_info.get("season_year") or (show_year if sn == 1 else "") or ""),
                existing_total=s_info.get("total"),
                partial_listing=bool(s_info.get("partial_listing")),
                log=log,
                trusted_aliases=trusted_aliases,
                conflict=conflict,
            )
            if timings_out is not None:
                timings_out["season_pack_ms"] = round(timings_out.get("season_pack_ms", 0.0) + (time.monotonic() - _t0_pk) * 1000, 1)
            if pack_ev:
                last_aired = max((int(n) for n in b_ev.get("aired_episodes") or [] if str(n).isdigit()), default=0)
                if last_aired > pack_ev["count"]:
                    conflict = {
                        "candidates": [pack_ev], "last_aired": last_aired,
                        "message": f"整季包标注全 {pack_ev['count']} 集／期，但播出资料已记录第 {last_aired} 集／期，待核实本季播期。",
                    }
                    pack_ev = None
            if not pack_ev:
                if conflict:
                    seasons_data[sn] = {
                        **s_info,
                        "source_fusion": {**(s_info.get("source_fusion") or {}), "mp_pack_conflict": conflict},
                        "broadcast_evidence": {**b_ev, "status": "evidence_pending", "schedule_verified": False,
                                               "missing_evidence_reason": conflict["message"]},
                    }
                continue
            updated = dict(s_info)
            pack_cnt = int(pack_ev["count"])
            if not updated.get("total"):
                updated["total"] = pack_cnt
            updated["mp_pack_total"] = pack_cnt
            updated["mp_pack_evidence"] = pack_ev
            updated["finished"] = True
            updated["season_listed"] = True
            new_b_ev = dict(b_ev or {})
            new_b_ev["status"] = "finished"
            new_b_ev["schedule_verified"] = True
            new_b_ev["source"] = "mp_season_pack"
            new_b_ev["missing_evidence_reason"] = ""
            new_b_ev["mp_pack_evidence"] = pack_ev
            updated["broadcast_evidence"] = new_b_ev
            fusion = dict(updated.get("source_fusion") or {})
            fusion["mp_season_pack"] = pack_ev
            updated["source_fusion"] = fusion
            seasons_data[sn] = updated

    return resolved_id, seasons_data


_MP_PACK_PROBE_CACHE: dict[tuple, tuple[dict[str, Any] | None, dict, float]] = {}
_MP_PACK_CACHE_TTL = 1800.0


def _parse_mp_season_pack_torrents(
    torrents: list[dict],
    clean_title: str,
    tmdb_id: int | None,
    season_num: int,
    season_year: str = "",
    existing_total: int | None = None,
    partial_listing: bool = False,
    *,
    trusted_aliases: tuple[str, ...] = (),
    conflict: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """从 MoviePilot 站点资源列表中提取经严格校验的本季完结整季包集数/期数共识。"""
    if not isinstance(torrents, list) or not torrents:
        return None
    from app.services.download_service import candidate_title_matches_aliases, extract_candidate_year, verify_candidate_media_identity

    expected_titles = [clean_title, *trusted_aliases]
    buckets: dict[tuple[int, str], dict[str, Any]] = {}

    for raw in torrents:
        if not isinstance(raw, dict):
            continue
        ti = raw.get("torrent_info") if isinstance(raw.get("torrent_info"), dict) else raw
        mi = raw.get("media_info") if isinstance(raw.get("media_info"), dict) else {}
        title = str(ti.get("title") or "").strip()
        desc = str(ti.get("description") or "").strip()
        if not title:
            continue

        meta = raw.get("meta_info") if isinstance(raw.get("meta_info"), dict) else {}
        candidate_ids = {str(value).strip() for value in (mi.get("tmdb_id"), ti.get("tmdbid"), ti.get("tmdb_id"))
                         if value not in (None, "", 0, "0")}
        if len(candidate_ids) > 1 or (tmdb_id and candidate_ids and str(tmdb_id) not in candidate_ids):
            continue
        bound_id = bool(tmdb_id and str(tmdb_id) in candidate_ids)
        # 即使是按 TMDB ID 发起的查询，也逐条验证未绑定结果；关键词回退不继承查询身份。
        if not bound_id:
            candidate_title = re.split(r"第\s*[一二三四五六七八九十两\d]+\s*[季部辑]|全\s*\d+\s*[期集话]", title, maxsplit=1)[0].strip()
            if not candidate_title_matches_aliases({**ti, "title": candidate_title}, {}, expected_titles):
                continue
            if not _years_compatible(extract_candidate_year(ti, meta), season_year, allow_adjacent=season_num > 1):
                continue
        meta_seasons = meta.get("season_list") or []
        if not isinstance(meta_seasons, (tuple, list)):
            meta_seasons = [meta_seasons]
        if any(not str(n).isdigit() for n in meta_seasons):
            continue
        candidate = {"torrent_info": ti, "media_info": {"tmdb_id": next(iter(candidate_ids), "")},
                     "meta_info": {**meta, "season_list": meta_seasons}}
        season_ok, _, _ = verify_candidate_media_identity(
            candidate, search_tmdb_id=tmdb_id or 0, source_tmdb_id=tmdb_id or 0,
            search_season=season_num, source_season=season_num,
        )
        if not season_ok:
            continue
        combined = f"{title} {desc}".strip()

        # 排除多季合集包与连载未完结描述
        if re.search(
            r"\bS\d{1,2}\s*[-~～]\s*S\d{1,2}\b|\bS\d{1,2}\s*[-~～]\s*\d{1,2}\b(?![Ee])|全\s*\d+\s*[-~～]\s*\d+\s*季|\d+\s*[-~～]\s*\d+\s*季合集|更新至|连载中|未完结|\b(?:ongoing|incomplete|not\s+complete)\b",
            combined,
            re.IGNORECASE,
        ):
            continue

        # 排除单集资源与非 E01 起始的局部集段包
        se_hits = re.findall(r"[Ss]\d{1,2}[._\s-]?[Ee](\d{1,4})(?:\s*[-~～]\s*[Ee]?(\d{1,4}))?", title)
        if se_hits and any((not end_s) or int(start_s) != 1 for start_s, end_s in se_hits):
            continue
        bare_e_hits = re.findall(r"(?<![A-Za-z0-9])[Ee](\d{1,4})(?:\s*[-~～]\s*[Ee]?(\d{1,4}))?(?![A-Za-z0-9])", title)
        if bare_e_hits and any((not end_s) or int(start_s) != 1 for start_s, end_s in bare_e_hits):
            continue
        if re.search(r"第\s*\d+\s*(?:[-~～]\s*\d+\s*)?[集期话](?!\s*(?:全|完结))", title):
            m_cn_range = re.search(r"第\s*0*1\s*[-~～]\s*(\d{1,3})\s*[集期话]", title)
            if not m_cn_range:
                continue
        if re.search(r"第\s*\d+\s*[集期话](?!\s*(?:全|完结))", desc) and not re.search(r"全\s*\d+\s*[集期话]|共\s*\d+\s*[集期话]\s*(?:全|完结)", combined):
            continue

        # 核对季号一致性
        season_tokens = re.findall(
            r"(?<![A-Za-z0-9])S(\d{1,2})(?=[._\sEe-]|$)|\bSeason\s*(\d{1,2})\b|"
            r"(第\s*[一二两三四五六七八九十\d]+\s*[季部辑])",
            combined, re.I,
        )
        seasons = {int(short or english) if short or english else _parse_season_from_text(chinese)
                   for short, english, chinese in season_tokens}
        for n in (*meta_seasons, meta.get("begin_season"), meta.get("end_season")):
            if n is not None and str(n).isdigit():
                seasons.add(int(n))
        if seasons and seasons != {season_num}:
            continue
        if not seasons:
            if season_num > 1 or not bound_id:
                continue
            if not _years_compatible(extract_candidate_year(ti, meta), season_year, allow_adjacent=True):
                continue
        site_name = str(ti.get("site_name") or ti.get("site") or "").strip()

        explicit_counts = re.findall(
            r"全\s*(\d{1,3})\s*(期|集|话)|共\s*(\d{1,3})\s*(期|集|话)\s*(?:全|完结)", combined
        )
        counts = {(int(a or c), b or d) for a, b, c, d in explicit_counts}
        complete = bool(re.search(r"\bComplete\b|全集|完结", combined, re.IGNORECASE))
        if complete:
            ep_range = re.search(r"[Ee]0*1\s*[-~～]\s*[Ee]?(\d{1,3})\b", title)
            if ep_range:
                counts.add((int(ep_range.group(1)), "集"))
        explicit = bool(counts)
        if not explicit and complete and seasons and existing_total and not partial_listing:
            counts.add((int(existing_total), "集"))

        for n, unit in sorted(counts):
            if not 2 <= n <= 200:
                continue
            bucket = buckets.setdefault(
                (n, unit), {"hits": 0, "explicit_hits": 0, "sites": [], "sample": ""}
            )
            bucket["hits"] += 1
            bucket["explicit_hits"] += int(explicit)
            if site_name and site_name not in bucket["sites"]:
                bucket["sites"].append(site_name)
            if not bucket["sample"]:
                bucket["sample"] = desc if desc and re.search(r"全\s*\d+\s*[期集话]", desc) else title

    if not buckets:
        return None

    qualified = [
        (k, v)
        for k, v in buckets.items()
        if v["explicit_hits"] >= 1 or len(v["sites"]) >= 2
    ]
    if not qualified:
        return None

    if len({key[0] for key, _ in qualified}) > 1:
        if conflict is not None:
            variants = [{"count": n, "unit": unit, "sites": meta["sites"][:3]} for (n, unit), meta in sorted(qualified)]
            conflict.update({
                "candidates": variants,
                "message": "整季包集数不一致：" + "、".join(
                    f"{v['count']}{v['unit']}（{' / '.join(v['sites']) or '站点未标注'}）" for v in variants
                ) + "，待核实本季播期。",
            })
        return None

    qualified.sort(key=lambda kv: (kv[1]["explicit_hits"], len(kv[1]["sites"]), kv[1]["hits"]), reverse=True)
    (best_cnt, best_unit), best_meta = qualified[0]
    return {
        "count": best_cnt,
        "unit": best_unit,
        "sites": best_meta["sites"][:3],
        "site": " / ".join(best_meta["sites"][:2]) or "MoviePilot",
        "matched_torrents": best_meta["hits"],
        "sample": best_meta["sample"][:120],
    }


async def _probe_mp_season_pack_evidence(
    mp_client,
    show_name: str,
    clean_title: str,
    tmdb_id: int | None,
    season_num: int,
    season_year: str = "",
    existing_total: int | None = None,
    partial_listing: bool = False,
    log=None,
    *,
    trusted_aliases: tuple[str, ...] = (),
    conflict: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """当 TMDB/豆瓣缺失完结或集数依据时，通过 MoviePilot 搜索 PT 站点整季包核实完结期数/集数。"""
    import time as _time

    use_cache = type(mp_client).__name__ == "MoviePilotClient"
    cache_key = (getattr(mp_client, "origin", "") if use_cache else "", tmdb_id, clean_title, int(season_num),
                 season_year, existing_total, partial_listing, trusted_aliases)
    now_ts = _time.time()
    if use_cache and cache_key in _MP_PACK_PROBE_CACHE:
        cached_val, cached_conflict, exp_ts = _MP_PACK_PROBE_CACHE[cache_key]
        if exp_ts > now_ts:
            if conflict is not None:
                conflict.update(cached_conflict)
            return dict(cached_val) if cached_val else None

    torrents: list[dict] = []
    try:
        fn = getattr(mp_client, "search_resources", None)
        if not callable(fn):
            return None
        maybe_coro = fn(tmdb_id=tmdb_id, season=season_num, title=clean_title)
        if not asyncio.iscoroutine(maybe_coro) and not asyncio.isfuture(maybe_coro):
            return None
        res = await asyncio.wait_for(maybe_coro, timeout=15.0)
        if isinstance(res, list):
            torrents = res
        if not torrents and tmdb_id and clean_title:
            maybe_kw = fn(tmdb_id=None, season=season_num, title=clean_title)
            if asyncio.iscoroutine(maybe_kw) or asyncio.isfuture(maybe_kw):
                res_kw = await asyncio.wait_for(maybe_kw, timeout=15.0)
                if isinstance(res_kw, list):
                    torrents = res_kw
    except Exception as exc:
        if log:
            log.debug("MoviePilot 整季包探针检索跳过 (%s S%02d): %s", show_name, season_num, exc)
        return None

    pack_conflict: dict[str, Any] = {}
    parsed = _parse_mp_season_pack_torrents(
        torrents=torrents,
        clean_title=clean_title,
        tmdb_id=tmdb_id,
        season_num=season_num,
        season_year=season_year,
        existing_total=existing_total,
        partial_listing=partial_listing,
        trusted_aliases=trusted_aliases,
        conflict=pack_conflict,
    )
    if conflict is not None:
        conflict.update(pack_conflict)
    if use_cache:
        if len(_MP_PACK_PROBE_CACHE) >= 512:
            _MP_PACK_PROBE_CACHE.pop(next(iter(_MP_PACK_PROBE_CACHE)))
        _MP_PACK_PROBE_CACHE[cache_key] = (parsed, pack_conflict, now_ts + _MP_PACK_CACHE_TTL)
    if parsed and log:
        log.info(
            "MoviePilot 站点整季包核验命中 %s S%02d: 全 %d %s (站点: %s, 匹配种子: %d)",
            show_name,
            season_num,
            parsed["count"],
            parsed["unit"],
            parsed["site"],
            parsed["matched_torrents"],
        )
    return dict(parsed) if parsed else None
