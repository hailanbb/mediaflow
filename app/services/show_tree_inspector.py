"""整剧目录树黑盒核查引擎与受控动作复验 (v2.6.47)。

严格落实《cd2spect对接MediaFlow异常工单与自动化处理方案》第七至九章与 Emby 审查规则 V1.2：
1. 按剧根受理并冻结目标身份，强制读取剧根、全部季、特别篇、官方辅助/花絮目录及非法子目录；
2. 逐视频文件精确比对同名 NFO（R-20），独立校验剧根 tvshow.nfo（R-17）与海报（R-18），绝不以任意 NFO/海报放行；
3. 明确区分目录不存在、读取故障（R-35）、大小未知（size_known=False）与 0 字节损坏（R-31），以及 .strm（R-32）；
4. 支持整季对称双规格豁免（R-22 B1）、孤立残缺分段（R-28）、按期分段综艺双口径（R-29）、断崖异常集号剥离（R-30）及同容器重复 TMDB（R-02）；
5. 默认全只读核查（零台账写、零 MP 补刮、零删改）；受控刷新与受控补齐须全部满足 §8.2 / §8.3 门禁与写后实盘复验；
6. 任何未覆盖分支、未确认写动作或任意未解决分季明细均阻断误结案，父工单严格按 §9.1 顺序评估。
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import posixpath
import re
from typing import Any

from sqlalchemy import literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auxiliary_inventory import (
    _AUX_EXTENSIONS,
    _DUPLICATE_SCRAPE_COPY_RE,
    _EMBY_EXTRA_ALLOWED_EXTS,
    _IGNORABLE_JUNK_NAMES,
    allowed_extensions_for_scrape_subdir,
    is_emby_extra_subdir,
    is_scrape_artwork_subdir,
    is_standard_scrape_asset,
)
from app.core.directory_governance import extract_dir_tmdb_id, normalize_dir_path
from app.core.episode_parser import ParsedEpisode, SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS, parse_episode
from app.core.open_api_auth import OpenIssuePolicy, scrub_sensitive_text
from app.core.segments import analyze_regular_segment_integrity
from app.core.source_cleanup_assets import checked_listing
from app.models.directory_group import DirectoryGroup
from app.models.external_issue import (
    ExternalDirectoryIssue,
    ExternalIssueAction,
    ExternalIssueFinding,
    new_issue_action_id,
    new_issue_finding_id,
)
from app.models.season import SeasonRecord
from app.models.task import Task

log = logging.getLogger("mediaflow.show_tree_inspector")

# ── 扩展名与规则常量（对齐 Emby 审查规则 V1.2 §3 & §4）─────────

SHOW_TREE_VIDEO_EXTS: frozenset[str] = frozenset(
    VIDEO_EXTENSIONS | {".m4v", ".webm", ".iso", ".mpg", ".mpeg", ".vob", ".ogm", ".3gp"}
)
SHOW_TREE_POSTER_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})
SHOW_TREE_IMAGE_EXTS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".svg"}
)
SHOW_TREE_SUBTITLE_EXTS: frozenset[str] = frozenset(SUBTITLE_EXTENSIONS | {".vtt"})

MAX_AUX_DIR_ITEMS = 500
MAX_ILLEGAL_SCAN_DEPTH = 3
MAX_ILLEGAL_SCAN_ITEMS = 500
MAX_SEASONS_PER_SHOW = 200
SHOW_READ_CONCURRENCY = 2
DEFAULT_MP_VERIFY_DELAYS: tuple[float, ...] = (5.0, 20.0, 60.0, 180.0)

# §8.1.1 两端对照用的 35 条规则标识
RULE_TO_CD2SPECT: dict[str, str] = {
    "R-01": "R_TMDB_REQUIRED",
    "R-02": "R_TMDB_UNIQUE",
    "R-03": "R_FILE_TMDB_MIXED",
    "R-04": "R_FILE_TMDB_MISMATCH",
    "R-05": "R_RELEASE_TITLE_MIXED",
    "R-06": "R_MOVIE_NO_SUBDIR",
    "R-07": "R_TV_SEASON_REQUIRED",
    "R-08": "R_TV_NO_ILLEGAL_SUBDIR",
    "R-09": "R_TV_NO_DIRECT_MEDIA",
    "R-10": "R_SEASON_NO_SUBDIR",
    "R-11": "R_AUX_SUBDIR_INVALID",
    "R-12": "R_CONTAINER_EXTRA_FILES",
    "R-13": "R_EMPTY_DIR",
    "R-14": "R_MOVIE_MEDIA_REQUIRED",
    "R-15": "R_MOVIE_NFO_REQUIRED",
    "R-16": "R_MOVIE_POSTER_REQUIRED",
    "R-17": "R_TV_NFO_REQUIRED",
    "R-18": "R_TV_POSTER_REQUIRED",
    "R-19": "R_SEASON_MEDIA_REQUIRED",
    "R-20": "R_SEASON_EPISODE_NFO",
    "R-21": "R_CLOUD_CONFLICT_COPY",
    "R-22": "R_EP_DUPLICATE_CONTENT",
    "R-23": "R_ORPHAN_COMPANION_FILE",
    "R-24": "R_EP_PARSE_FAILED",
    "R-25": "R_EP_SEASON_MISMATCH",
    "R-26": "R_EP_START_FROM_ONE",
    "R-27": "R_EP_CONTINUITY",
    "R-28": "R_EP_PART_INTEGRITY",
    "R-29": "R_VARIETY_PERIOD_INTEGRITY",
    "R-30": "R_EP_CLIFF_OUTLIER",
    "R-31": "R_FILE_NON_EMPTY",
    "R-32": "R_NO_STRM_FILE",
    "R-33": "R_SCRAPER_TEMP_RESIDUE",
    "R-34": "R_EP_EMPTY_SHELL_NFO",
    "R-35": "R_FILE_METADATA_ACCESSIBLE",
}

OPEN_FINDING_STATUSES: frozenset[str] = frozenset({
    "unchecked",
    "confirmed",
    "pending_action",
    "pending_reverify",
    "insufficient_evidence",
})
CLOSED_FINDING_STATUSES: frozenset[str] = frozenset({
    "verified_resolved",
    "waived_no_action",
})

SHOW_TREE_PROBLEM_LABELS: dict[str, str] = {
    "missing_root_tmdb": "剧根目录缺少或存在非法 TMDB 标识",
    "duplicate_tmdb_in_container": "同分类容器下存在重复 TMDB 剧目录",
    "file_tmdb_mixed": "同季文件混杂多个不同 TMDB 标识",
    "identity_or_season_mismatch": "作品标识或季号存在冲突",
    "missing_season_dir": "剧根缺少合法季目录",
    "empty_shell_directory": "目录或季内无有效正片视频",
    "illegal_show_subdir": "剧根存在非标准或非法子目录",
    "duplicate_season_number_dir": "同一季号存在多个物理目录",
    "direct_media_in_show_root": "剧根直接散落视频文件",
    "illegal_season_subdir": "季目录内存在非法子目录",
    "aux_subdir_invalid": "辅助或花絮目录内容/层级/数量不合规",
    "missing_root_nfo": "剧根缺少 tvshow.nfo",
    "missing_root_poster": "剧根缺少合规海报（poster/folder）",
    "missing_episode_nfo": "存在单集视频缺少同名 .nfo",
    "cloud_conflict_copy": "检出网盘重名冲突副本",
    "duplicate_episode_versions": "同集存在非豁免重复视频版本",
    "orphan_companion_file": "存在无法匹配视频的孤儿伴生文件",
    "unrecognized_video": "存在无法解析集号的视频文件",
    "missing_leading_episodes": "剧集起始集号未从第 1 集开始",
    "missing_aired_episodes": "存在集号断档或已播缺集",
    "incomplete_segments": "存在残缺分段视频（如仅有上段/Part1）",
    "variety_period_integrity": "按期分段综艺完整性或口径待核",
    "tail_special_overflow": "存在断崖式异常大集号或超范围集号",
    "zero_byte_corrupted_video": "存在 0 字节文件或损坏视频",
    "strm_file_present": "检出违规 .strm 虚拟流文件",
    "scraper_temp_residue": "检出刮削器临时残留文件",
    "suspected_empty_shell_nfo": "疑似空壳占位单集 NFO（<1024B 且无缩略图）",
    "metadata_unreadable": "目录或关键文件元数据不可读取/大小未知",
    "container_not_show_root": "疑似包含多个作品的分类容器目录，已停止下钻",
    "directory_id_mismatch": "剧根稳定目录 ID 与外部断言不一致",
    "multi_directory_conflict": "源端存在同作品多目录待确认",
    "redundant_source_covered_by_archive": "源端与归档库覆盖关系待核对",
    "total_or_broadcast_dispute": "集数、播期或跨源核验结果待核实",
    "scan_incomplete": "整剧核查存在未覆盖分支或扫描受限",
    "unexpected_asset_mutation": "自动动作后检测到非预期文件变化，已停写待人工核查",
    "record_locked": "源端季记录已结案或核验期间发生变化，已保留内部结果",
    "files_changed": "核验期间目录成员或视频清单发生变化",
}

_TMDB_ANY_TAG_RE = re.compile(
    r"(?:\[\s*tmdbid\s*[=:]\s*([^\]]+)\s*\]|\{\s*tmdb[-=:]\s*([^}]+)\s*\})",
    re.IGNORECASE,
)
_STD_SEASON_RE = re.compile(r"^Season\s+(\d{1,3})$", re.IGNORECASE)
_NONSTD_SEASON_RE = re.compile(r"^(?:S(\d{1,3})|第\s*(\d{1,3})\s*季)$", re.IGNORECASE)
_HYPHENLESS_MULTI_EP_RE = re.compile(r"(?i)[Ss](\d{1,2})((?:[Ee]\d{1,4}){2,})")
_ROOT_POSTER_RE = re.compile(r"(?i)^(?:poster|folder)\.(?:jpg|jpeg|png|webp)$")
_EXPLICIT_COPY_RE = re.compile(r"(?i)(?:[\s._\-]*(?:副本|复本|copy)(?:\s*[(\（]?\d{1,2}[)\）]?)?)$")
_NUM_COPY_SUFFIX_RE = re.compile(r"(?:\s*[(\（](\d{1,3})[)\）]|[_-]\s*(\d{1,2}))$")
_SE_OR_TECH_TAG_RE = re.compile(
    r"(?i)(?:S\d{1,2}[._\s-]?E\d{1,4}|2160p|1080p|720p|4K|WEB-DL|WEBRip|BluRay|BDRip|HEVC|x265|x264|H\.?26[45])"
)
_UUID_TEMP_RE = re.compile(
    r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(?:nfo|jpg|jpeg|png|webp|avif|bmp|gif|tbn|svg)$"
)
_EXT_TEMP_SUFFIX_RE = re.compile(
    r"(?i)\.(?:nfo|jpg|jpeg|png|webp|avif|bmp|gif|tbn|svg)(?:\.tmp(?:_[a-z0-9_-]*)?|\.(?:temp|bak)|~|\.[a-z0-9_-]{6,12})$"
)
_HEX_TEMP_STEM_RE = re.compile(r"(?i)^[0-9a-f]{8,32}$")
_COMPANION_LANG_SUFFIX_RE = re.compile(
    r"(?i)(?:\.(?:zh-hans|zh-hant|zh-cn|zh-tw|zh|chs|cht|chi|eng|en|sc|tc|jpn|ja|kor|ko|default|forced|sdh|hi))+$"
)
_PERIOD_CN_RE = re.compile(r"第\s*(\d{1,4})\s*期")
_EPISODE_CN_RE = re.compile(r"第\s*(\d{1,4})\s*[集话話]")
_STORY_WORD_BEFORE_PART_RE = re.compile(
    r"(?i)S\d{1,2}[._\s-]?E\d{1,4}[._\s-]+([A-Za-z]{3,}(?:[._\s-]+[A-Za-z]{2,})*)[._\s-]+Part[._\s-]*(?:\d{1,2}|[A-D])(?=$|[^A-Za-z0-9])"
)
_TECH_WORDS = frozenset({
    "web", "dl", "webdl", "webrip", "bluray", "bdrip", "hdrip", "hdtv", "remux",
    "hevc", "avc", "hdr", "sdr", "aac", "ddp", "dts", "atmos", "truehd", "flac",
    "mkv", "mp4", "avi", "mov", "vip", "svip", "cut", "extended", "uncut", "part",
})
_HDR_DV_RE = re.compile(r"(?i)(?:Dolby[.\s_-]*Vision|(?<![A-Za-z])DV(?![A-Za-z]))")
_HDR_ANY_RE = re.compile(r"(?i)(?:HDR10\+?|HDR|HLG)")
_RES_TIER_RE = re.compile(r"(?i)(2160p|4K|1080[pi]|720p|576p|480p)")


def _fmt_utc(dt: datetime | None = None) -> str:
    val = dt or datetime.now(timezone.utc)
    if val.tzinfo is None:
        val = val.replace(tzinfo=timezone.utc)
    return val.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry_size_state(entry: dict[str, Any]) -> tuple[str, int | None]:
    """区分已知字节数与未知大小（size_known=False 或 size=None 不得升级为 0 字节损坏）。"""
    if entry.get("isDirectory"):
        return "known", 0
    if entry.get("size_known") is False:
        return "unknown", None
    raw_sz = entry.get("size")
    if raw_sz is None or isinstance(raw_sz, bool):
        return "unknown", None
    try:
        iv = int(raw_sz)
    except (TypeError, ValueError):
        return "unknown", None
    if iv < 0:
        return "unknown", None
    return "known", iv


def _is_show_tree_video(name: str) -> bool:
    ext = posixpath.splitext(str(name or ""))[1].lower()
    return ext in SHOW_TREE_VIDEO_EXTS


def _is_strm_file(name: str) -> bool:
    return str(name or "").lower().endswith(".strm")


def _extract_tmdb_tags(name: str) -> tuple[list[int], list[str]]:
    """提取目录/文件名中所有 TMDB 标签，返回 (有效正整数列表, 非法原值列表)。"""
    valid: list[int] = []
    invalid: list[str] = []
    for m in _TMDB_ANY_TAG_RE.finditer(str(name or "")):
        raw = (m.group(1) or m.group(2) or "").strip()
        if raw.isdigit() and int(raw) > 0:
            valid.append(int(raw))
        else:
            invalid.append(raw)
    return valid, invalid


def _parse_episode_enhanced(filename: str, filepath: str, file_size: int) -> ParsedEpisode:
    """复用 MediaFlow 主解析器，并补齐无连字符多集 S01E01E02 语法与剧情词 Part 豁免。"""
    ep = parse_episode(filename, filepath, file_size)
    # 补齐 S01E01E02 / S01E01E02E03
    hm = _HYPHENLESS_MULTI_EP_RE.search(filename or "")
    if hm:
        sn = int(hm.group(1))
        nums = [int(n) for n in re.findall(r"(?i)[Ee](\d{1,4})", hm.group(2))]
        if len(nums) >= 2:
            ep.season_number = sn
            ep.episode_numbers = sorted(set(nums))
    # R-28 剧情词豁免：S16E18.Finale.Part.2.mkv 等官方篇章名不当作单集物理切分
    if ep.segment_part is not None:
        sm = _STORY_WORD_BEFORE_PART_RE.search(filename or "")
        if sm:
            words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", sm.group(1))]
            if any(w not in _TECH_WORDS for w in words):
                ep.segment_part = None
                ep.segment_label = ""
    return ep


def _classify_root_subdir(name: str) -> tuple[str, int | None]:
    """分类剧根直接子目录。携带 TMDB 标签的子目录严禁识别为季。"""
    s = str(name or "").strip()
    valid_tids, invalid_tids = _extract_tmdb_tags(s)
    if valid_tids or invalid_tids:
        return "nested_tmdb", None
    if s.casefold() == "specials":
        return "specials_std", 0
    m_std = _STD_SEASON_RE.match(s)
    if m_std:
        return "season_std", int(m_std.group(1))
    m_nonstd = _NONSTD_SEASON_RE.match(s)
    if m_nonstd:
        num = m_nonstd.group(1) or m_nonstd.group(2)
        return "season_nonstd", int(num) if num is not None else None
    if is_scrape_artwork_subdir(s):
        return "aux_artwork", None
    if is_emby_extra_subdir(s):
        return "aux_extras", None
    return "illegal", None


def _classify_season_subdir(name: str) -> tuple[str, int | None]:
    """分类季目录内直接子目录（季内 specials 属辅助花絮目录，非季目录）。"""
    s = str(name or "").strip()
    if is_emby_extra_subdir(s):
        return "aux_extras", None
    if is_scrape_artwork_subdir(s):
        return "aux_artwork", None
    return "illegal", None


def _is_cloud_conflict_copy(
    name: str,
    *,
    is_video: bool,
    all_names_cf: set[str],
) -> bool:
    """按 R-21 分级检测网盘重名冲突副本（严格避免误伤 4 位年份、声道或前导零集号）。"""
    s = str(name or "").strip()
    if not s:
        return False
    if _DUPLICATE_SCRAPE_COPY_RE.match(s):
        return True
    stem, ext = posixpath.splitext(s)
    ext_l = ext.lower()
    if ext_l not in SHOW_TREE_VIDEO_EXTS and ext_l not in SHOW_TREE_IMAGE_EXTS and ext_l not in {".nfo", ".xml"}:
        return False
    clean_stem = re.sub(r"(?i)-(?:poster|fanart|thumb|banner|clearlogo|landscape|backdrop)$", "", stem)
    if _EXPLICIT_COPY_RE.search(clean_stem):
        return True
    m = _NUM_COPY_SUFFIX_RE.search(clean_stem)
    if not m:
        return False
    num_str = m.group(1) or m.group(2) or ""
    if not num_str or len(num_str) >= 4:
        return False
    # 剥离尾缀后检查同目录是否存在基准原件
    base_stem = clean_stem[: m.start()].rstrip(" ._-")
    if base_stem:
        suffix_part = stem[len(clean_stem):]
        candidate = (base_stem + suffix_part + ext).casefold()
        if candidate in all_names_cf and candidate != s.casefold():
            return True
    # 仅在位于标准季集号或技术标签之后且不含前导零时无原件也可判定
    if is_video and not num_str.startswith("0") and _SE_OR_TECH_TAG_RE.search(base_stem):
        # 仅括号形式 (1) 才在无原件时高置信命中，避免误杀 _1 / - 1 命名
        if m.group(1) is not None:
            return True
    return False


def _is_r33_scraper_temp_residue(name: str, video_stems_cf: set[str]) -> bool:
    """按 R-33 V1.2 检查无点前缀的 3 类高置信刮削器残留临时文件。"""
    s = str(name or "").strip()
    if not s or s.startswith("."):
        return False
    if _UUID_TEMP_RE.match(s):
        return True
    if _EXT_TEMP_SUFFIX_RE.search(s):
        return True
    stem, ext = posixpath.splitext(s)
    if ext.lower() in ({".nfo"} | SHOW_TREE_IMAGE_EXTS):
        if _HEX_TEMP_STEM_RE.match(stem):
            has_digit = any(c.isdigit() for c in stem)
            has_hex_alpha = any(c.lower() in "abcdef" for c in stem)
            if has_digit and has_hex_alpha and stem.casefold() not in video_stems_cf:
                return True
    return False


def _is_orphan_companion(name: str, video_stems_cf: set[str]) -> bool:
    """按 R-23 V1.2 检测孤儿伴生文件（排除标准公共刮削资产与非伴生类型）。"""
    s = str(name or "").strip()
    if not s or s.casefold() in _IGNORABLE_JUNK_NAMES:
        return False
    if is_standard_scrape_asset(s):
        return False
    stem, ext = posixpath.splitext(s)
    ext_l = ext.lower()
    is_thumb = ext_l in SHOW_TREE_IMAGE_EXTS and stem.lower().endswith("-thumb")
    is_nfo = ext_l == ".nfo"
    is_sub = ext_l in SHOW_TREE_SUBTITLE_EXTS
    if not (is_nfo or is_thumb or is_sub):
        return False
    base = stem
    if is_thumb:
        base = base[:-6]
    if is_sub:
        base = _COMPANION_LANG_SUFFIX_RE.sub("", base)
    return base.casefold() not in video_stems_cf


def _tech_spec_signature(filename: str) -> str | None:
    """提取 R-22 B1 对称多规格豁免所需的技术规格标签（分辨率 + 动态范围）。"""
    m_res = _RES_TIER_RE.search(filename or "")
    if not m_res:
        return None
    res = m_res.group(1).lower()
    if res == "4k":
        res = "2160p"
    elif res == "1080i":
        res = "1080p"
    if _HDR_DV_RE.search(filename or ""):
        dr = "DV"
    elif _HDR_ANY_RE.search(filename or ""):
        dr = "HDR"
    else:
        dr = "SDR"
    return f"{res}+{dr}"


def _strip_cliff_outliers(
    sorted_eps: list[int],
    official_total: int | None = None,
) -> tuple[list[int], list[int]]:
    """按 R-30 V1.2 剥离断崖式孤立异常集号（集号>=50、间隔>=15且尾部剩余<=2集）。"""
    if len(sorted_eps) < 2:
        if official_total and sorted_eps and sorted_eps[0] >= 50 and sorted_eps[0] - official_total >= 15:
            return [], list(sorted_eps)
        return list(sorted_eps), []
    for idx in range(1, len(sorted_eps)):
        ep = sorted_eps[idx]
        prev = sorted_eps[idx - 1]
        remaining = len(sorted_eps) - idx
        if ep >= 50 and (ep - prev) >= 15 and remaining <= 2:
            return sorted_eps[:idx], sorted_eps[idx:]
    return list(sorted_eps), []


def _is_not_found_exc(exc: BaseException) -> bool:
    return isinstance(exc, FileNotFoundError) or getattr(exc, "status", None) == 5


def _entries_hash(entries: list[dict[str, Any]]) -> str:
    sig = sorted(
        (
            str(f.get("name") or ""),
            bool(f.get("isDirectory")),
            str(f.get("id") or ""),
            None if f.get("isDirectory") else _entry_size_state(f)[1],
            str(f.get("modified") or ""),
        )
        for f in entries
    )
    return hashlib.sha256(json.dumps(sig, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]


def _video_and_sidecar_snapshot(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """动作前/后严格比对快照：涵盖视频、字幕与所有已有配套文件。"""
    items = []
    for f in entries:
        if f.get("isDirectory"):
            continue
        state, sz = _entry_size_state(f)
        items.append({
            "name": str(f.get("name") or ""),
            "id": str(f.get("id") or ""),
            "size_state": state,
            "size": sz,
            "modified": str(f.get("modified") or ""),
        })
    items.sort(key=lambda x: x["name"].casefold())
    return {
        "files": items,
        "hash": hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()[:24],
    }


def _map_cd2_to_mp_path(cd2_path: str, policy: OpenIssuePolicy) -> str | None:
    """按显式验证过的前缀映射将 CD2 逻辑路径转换为 MP 路径。"""
    if not policy.mp_path_mapping_verified:
        return None
    norm = normalize_dir_path(cd2_path)
    if not policy.mp_path_prefix_map:
        return norm
    for cd2_pref, mp_pref in policy.mp_path_prefix_map:
        if norm == cd2_pref:
            return mp_pref
        if norm.startswith(cd2_pref + "/"):
            return mp_pref.rstrip("/") + norm[len(cd2_pref):]
    return None


@dataclass
class FindingDraft:
    scope_type: str  # root | season | specials | aux | illegal | container
    season_number: int | None
    relative_path: str
    target_path: str
    rule_code: str
    problem_code: str
    object_key: str
    finding_status: str = "confirmed"
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def cd2spect_code(self) -> str:
        return RULE_TO_CD2SPECT.get(self.rule_code, "")


@dataclass
class ShowTreeInspectionReport:
    show_path: str
    storage_zone: str
    target_not_found: bool = False
    invalid_target_reason: str = ""
    fatal_read_error: str = ""
    observed_directory_id: str | None = None
    observed_tmdb_id: int | None = None
    root_entries_hash: str = ""
    findings: list[FindingDraft] = field(default_factory=list)
    season_reports: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    linked_source_path: str = ""
    linked_archive_path: str = ""
    source_refresh_candidates: list[dict[str, Any]] = field(default_factory=list)
    scrape_candidates: list[dict[str, Any]] = field(default_factory=list)
    inspected_at: str = field(default_factory=_fmt_utc)


def _check_policy_path_allowed(show_path: str, storage_zone: str, policy: OpenIssuePolicy) -> tuple[bool, str]:
    if not policy.is_show_tree_enabled:
        return False, "当前开放 API Key 未启用整剧核查或未绑定受管前缀与存储域"
    if storage_zone not in policy.allowed_zones:
        return False, f"当前开放 API Key 未授权核查存储域 ({storage_zone})"
    norm = normalize_dir_path(show_path)
    for pref in policy.allowed_prefixes:
        if norm == pref:
            return False, f"目标路径 ({norm}) 是受管范围根目录本身，不能作为单部剧提单"
        if norm.startswith(pref + "/"):
            return True, ""
    return False, f"目标路径 ({norm}) 不在该开放 API Key 允许的 TV 路径前缀内"


def _is_within_managed_or_allowed(path: str, storage_zone: str, policy: OpenIssuePolicy, settings: Any) -> bool:
    norm = normalize_dir_path(path)
    if not norm or norm == "/":
        return False
    for pref in policy.allowed_prefixes:
        if norm == pref or norm.startswith(pref + "/"):
            return True
    zone_root = normalize_dir_path(
        settings.source_root if storage_zone == "source_root" else settings.archive_root
    )
    return bool(zone_root and zone_root != "/" and (norm == zone_root or norm.startswith(zone_root + "/")))


async def _inspect_aux_or_illegal_subtree(
    cd2: Any,
    *,
    dir_path: str,
    rel_path: str,
    kind: str,  # aux_artwork | aux_extras | illegal
    parent_season_num: int | None,
    findings: list[FindingDraft],
    uncovered: list[dict[str, Any]],
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    """强读核验官方辅助/花絮目录（R-11）或非法子目录（R-08/R-10 及其下 R-31/R-32）。"""
    scope_type = "aux" if kind.startswith("aux_") else "illegal"
    dir_name = posixpath.basename(dir_path)
    allowed_exts = (
        allowed_extensions_for_scrape_subdir(dir_name)
        if kind == "aux_artwork"
        else (_EMBY_EXTRA_ALLOWED_EXTS if kind == "aux_extras" else set())
    )
    visited_items = 0
    truncated = False

    async def visit(cur_path: str, cur_rel: str, depth: int) -> None:
        nonlocal visited_items, truncated
        if depth > MAX_ILLEGAL_SCAN_DEPTH:
            truncated = True
            uncovered.append({"relative_path": cur_rel, "reason": "depth_limit_exceeded"})
            return
        try:
            async with sem:
                entries = checked_listing(await cd2.list_files(cur_path, force_refresh=True), cur_path)
        except Exception as exc:
            uncovered.append({
                "relative_path": cur_rel,
                "reason": "read_failed",
                "error": scrub_sensitive_text(type(exc).__name__),
            })
            findings.append(FindingDraft(
                scope_type=scope_type,
                season_number=parent_season_num,
                relative_path=cur_rel,
                target_path=cur_path,
                rule_code="R-35",
                problem_code="metadata_unreadable",
                object_key=cur_rel,
                finding_status="insufficient_evidence",
                evidence={"detail": f"子目录读取失败 ({type(exc).__name__})"},
            ))
            return

        if kind.startswith("aux_") and depth == 0 and len(entries) > MAX_AUX_DIR_ITEMS:
            findings.append(FindingDraft(
                scope_type="aux",
                season_number=parent_season_num,
                relative_path=cur_rel,
                target_path=cur_path,
                rule_code="R-11",
                problem_code="aux_subdir_invalid",
                object_key=cur_rel,
                evidence={"detail": f"辅助/花絮目录项目数 {len(entries)} 超过上限 {MAX_AUX_DIR_ITEMS}"},
            ))
            truncated = True
            uncovered.append({"relative_path": cur_rel, "reason": "aux_item_limit_exceeded", "count": len(entries)})
            return

        for item in entries:
            visited_items += 1
            if visited_items > MAX_ILLEGAL_SCAN_ITEMS:
                truncated = True
                uncovered.append({"relative_path": cur_rel, "reason": "scan_budget_exceeded"})
                return
            name = item["name"]
            child_path = item["path"]
            child_rel = f"{cur_rel}/{name}"
            if item["isDirectory"]:
                if kind.startswith("aux_"):
                    findings.append(FindingDraft(
                        scope_type="aux",
                        season_number=parent_season_num,
                        relative_path=child_rel,
                        target_path=child_path,
                        rule_code="R-11",
                        problem_code="aux_subdir_invalid",
                        object_key=child_rel,
                        evidence={"detail": f"辅助/花絮目录内存在不允许的嵌套子目录: {name}"},
                    ))
                await visit(child_path, child_rel, depth + 1)
                continue

            if _is_strm_file(name):
                findings.append(FindingDraft(
                    scope_type=scope_type,
                    season_number=parent_season_num,
                    relative_path=cur_rel,
                    target_path=child_path,
                    rule_code="R-32",
                    problem_code="strm_file_present",
                    object_key=child_rel,
                    evidence={"filename": name, "detail": "辅助或子目录内检出违规 .strm 虚拟流文件"},
                ))
                continue

            sz_state, sz_val = _entry_size_state(item)
            if sz_state == "unknown":
                findings.append(FindingDraft(
                    scope_type=scope_type,
                    season_number=parent_season_num,
                    relative_path=cur_rel,
                    target_path=child_path,
                    rule_code="R-35",
                    problem_code="metadata_unreadable",
                    object_key=child_rel,
                    finding_status="insufficient_evidence",
                    evidence={"filename": name, "detail": "文件大小未知，无法判定是否损坏"},
                ))
                continue
            if sz_val == 0 and name.casefold() not in _IGNORABLE_JUNK_NAMES:
                findings.append(FindingDraft(
                    scope_type=scope_type,
                    season_number=parent_season_num,
                    relative_path=cur_rel,
                    target_path=child_path,
                    rule_code="R-31",
                    problem_code="zero_byte_corrupted_video",
                    object_key=child_rel,
                    evidence={"filename": name, "size": 0, "detail": "文件大小为 0 字节"},
                ))

            if kind.startswith("aux_") and name.casefold() not in _IGNORABLE_JUNK_NAMES:
                ext_l = posixpath.splitext(name)[1].lower()
                if ext_l not in allowed_exts:
                    findings.append(FindingDraft(
                        scope_type="aux",
                        season_number=parent_season_num,
                        relative_path=cur_rel,
                        target_path=child_path,
                        rule_code="R-11",
                        problem_code="aux_subdir_invalid",
                        object_key=child_rel,
                        evidence={"filename": name, "ext": ext_l, "detail": f"辅助目录内存在不允许的文件类型: {name}"},
                    ))

    await visit(dir_path, rel_path, 0)
    return {"relative_path": rel_path, "kind": kind, "items_scanned": visited_items, "truncated": truncated}


async def inspect_show_tree(
    *,
    show_path: str,
    storage_zone: str,
    caller_tmdb_id: int | None,
    expected_directory_id: str | None,
    policy: OpenIssuePolicy,
    cd2: Any,
    mp: Any,
    tmdb: Any,
    settings: Any,
    run_source_inspection: Any,
    lookup_db: Any,
    existing_source_records: dict[str, SeasonRecord] | None = None,
    archive_linked_source_records: dict[str, SeasonRecord] | None = None,
    pending_dir_groups: list[DirectoryGroup] | None = None,
) -> ShowTreeInspectionReport:
    """只读执行完整整剧目录树核查，零数据库写入、零 MP 调用、零网盘写操作。"""
    norm_show = normalize_dir_path(show_path)
    report = ShowTreeInspectionReport(show_path=norm_show, storage_zone=storage_zone)
    sem = asyncio.Semaphore(SHOW_READ_CONCURRENCY)
    uncovered: list[dict[str, Any]] = []
    aux_checked = 0
    illegal_checked = 0

    # 1. 目标角色基础校验：季目录不能冒充剧根
    show_base = posixpath.basename(norm_show)
    if _STD_SEASON_RE.match(show_base) or _NONSTD_SEASON_RE.match(show_base) or show_base.casefold() == "specials":
        report.invalid_target_reason = f"目标路径 ({show_base}) 为季目录而非剧集根目录"
        return report

    # 2. 检查剧根 TMDB 标签（R-01 / R-04）
    root_tids, invalid_root_tids = _extract_tmdb_tags(show_base)
    root_tmdb_id: int | None = None
    if invalid_root_tids or len(set(root_tids)) > 1:
        report.findings.append(FindingDraft(
            scope_type="root",
            season_number=None,
            relative_path=".",
            target_path=norm_show,
            rule_code="R-01",
            problem_code="missing_root_tmdb",
            object_key=".",
            evidence={"raw_name": show_base, "valid_tags": root_tids, "invalid_tags": invalid_root_tids},
        ))
    elif not root_tids:
        report.findings.append(FindingDraft(
            scope_type="root",
            season_number=None,
            relative_path=".",
            target_path=norm_show,
            rule_code="R-01",
            problem_code="missing_root_tmdb",
            object_key=".",
            evidence={"raw_name": show_base, "detail": "剧根目录缺少 [tmdbid=...] 标识（疑似剧根，仅只读核查）"},
        ))
    else:
        root_tmdb_id = root_tids[0]
        report.observed_tmdb_id = root_tmdb_id

    if caller_tmdb_id and root_tmdb_id and caller_tmdb_id != root_tmdb_id:
        report.findings.append(FindingDraft(
            scope_type="root",
            season_number=None,
            relative_path=".",
            target_path=norm_show,
            rule_code="R-04",
            problem_code="identity_or_season_mismatch",
            object_key=".",
            evidence={
                "caller_tmdb_id": caller_tmdb_id,
                "directory_tmdb_id": root_tmdb_id,
                "detail": f"上报 tmdb_id={caller_tmdb_id} 与目录标注 tmdbid={root_tmdb_id} 冲突",
            },
        ))

    # 3. 有限父容器检查（仅直接子目录名称：获取稳定目录 ID + R-02 同容器重复 TMDB）
    sibling_dup_checked = False
    parent_dir = posixpath.dirname(norm_show)
    if _is_within_managed_or_allowed(parent_dir, storage_zone, policy, settings):
        try:
            async with sem:
                parent_entries = checked_listing(await cd2.list_files(parent_dir, force_refresh=True), parent_dir)
            self_entry = next((e for e in parent_entries if normalize_dir_path(e["path"]) == norm_show), None)
            if self_entry is not None:
                if not self_entry["isDirectory"]:
                    report.invalid_target_reason = "目标路径是文件而非剧集目录"
                    return report
                obs_id = str(self_entry.get("id") or "").strip() or None
                report.observed_directory_id = obs_id
                if expected_directory_id and obs_id and obs_id != expected_directory_id.strip():
                    report.findings.append(FindingDraft(
                        scope_type="root",
                        season_number=None,
                        relative_path=".",
                        target_path=norm_show,
                        rule_code="R-04",
                        problem_code="directory_id_mismatch",
                        object_key=".",
                        evidence={
                            "expected_directory_id": expected_directory_id.strip(),
                            "observed_directory_id": obs_id,
                            "detail": "剧根稳定目录 ID 与调用方断言不一致，已禁止任何自动写入",
                        },
                    ))
            if root_tmdb_id is not None:
                sibling_dup_checked = True
                dup_siblings = []
                for sib in parent_entries:
                    if not sib["isDirectory"]:
                        continue
                    sib_norm = normalize_dir_path(sib["path"])
                    if sib_norm == norm_show:
                        continue
                    sib_tids, _ = _extract_tmdb_tags(sib["name"])
                    if root_tmdb_id in sib_tids:
                        dup_siblings.append(sib["name"])
                if dup_siblings:
                    report.findings.append(FindingDraft(
                        scope_type="container",
                        season_number=None,
                        relative_path=".",
                        target_path=norm_show,
                        rule_code="R-02",
                        problem_code="duplicate_tmdb_in_container",
                        object_key=f"tmdb:{root_tmdb_id}",
                        evidence={
                            "tmdb_id": root_tmdb_id,
                            "siblings": sorted(dup_siblings),
                            "detail": f"同容器下存在同 TMDB ({root_tmdb_id}) 兄弟目录: {'、'.join(sorted(dup_siblings)[:5])}",
                        },
                    ))
        except Exception:
            sibling_dup_checked = False

    # 4. 强读剧根直接成员
    try:
        async with sem:
            root_entries = checked_listing(await cd2.list_files(norm_show, force_refresh=True), norm_show)
    except Exception as exc:
        if _is_not_found_exc(exc):
            report.target_not_found = True
            report.invalid_target_reason = "目标剧集根目录在网盘中不存在"
            return report
        report.fatal_read_error = f"读取剧根目录失败 ({type(exc).__name__})"
        return report

    report.root_entries_hash = _entries_hash(root_entries)

    root_files = [e for e in root_entries if not e["isDirectory"]]
    root_dirs = [e for e in root_entries if e["isDirectory"]]
    root_all_names_cf = {f["name"].casefold() for f in root_files}
    root_video_stems_cf = {
        posixpath.splitext(f["name"])[0].casefold()
        for f in root_files
        if _is_show_tree_video(f["name"])
    }

    # 5. 分类剧根直接子目录并先拦截“分类容器误当剧根”
    season_candidates: list[dict[str, Any]] = []
    aux_subdirs: list[tuple[dict[str, Any], str]] = []
    illegal_subdirs: list[dict[str, Any]] = []
    nested_tmdb_subdirs: list[tuple[dict[str, Any], list[int]]] = []

    for d in root_dirs:
        kind, sn = _classify_root_subdir(d["name"])
        if kind in ("season_std", "specials_std", "season_nonstd"):
            season_candidates.append({
                "entry": d,
                "kind": kind,
                "season_number": int(sn or 0),
                "path": normalize_dir_path(d["path"]),
                "rel": d["name"],
            })
        elif kind in ("aux_artwork", "aux_extras"):
            aux_subdirs.append((d, kind))
        elif kind == "nested_tmdb":
            tids, _ = _extract_tmdb_tags(d["name"])
            nested_tmdb_subdirs.append((d, tids))
        else:
            illegal_subdirs.append(d)

    distinct_nested_tids = {tid for _, tids in nested_tmdb_subdirs for tid in tids}
    root_direct_videos = [f for f in root_files if _is_show_tree_video(f["name"])]
    if len(distinct_nested_tids) >= 2 and not season_candidates and not root_direct_videos:
        report.findings.append(FindingDraft(
            scope_type="container",
            season_number=None,
            relative_path=".",
            target_path=norm_show,
            rule_code="R-08",
            problem_code="container_not_show_root",
            object_key=".",
            evidence={
                "sample_children": [d["name"] for d, _ in nested_tmdb_subdirs[:6]],
                "distinct_tmdb_count": len(distinct_nested_tids),
                "detail": "目录包含多个不同作品 TMDB 子目录，疑似分类容器而非单部剧根，已停止下钻",
            },
        ))
        uncovered.append({"relative_path": ".", "reason": "suspected_multi_work_container"})
        report.coverage = {
            "root_status": "container_suspected",
            "seasons_discovered": 0,
            "seasons_checked": 0,
            "aux_dirs_checked": 0,
            "illegal_dirs_checked": 0,
            "uncovered_branches": uncovered,
            "sibling_dup_checked": sibling_dup_checked,
        }
        return report

    # 6. 核查剧根直接文件（R-17 / R-18 / R-09 / R-21 / R-31 / R-32 / R-33 / R-35）
    root_key_file_unknown = False
    has_root_nfo = False
    has_root_poster = False
    root_nfo_present_zero = False
    root_poster_present_zero = False

    for f in root_files:
        fname = f["name"]
        fpath = f["path"]
        fl = fname.casefold()
        if _is_strm_file(fname):
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-32",
                problem_code="strm_file_present",
                object_key=fname,
                evidence={"filename": fname, "detail": "剧根目录检出违规 .strm 文件"},
            ))
            continue

        sz_state, sz_val = _entry_size_state(f)
        is_key_root_file = (
            fl == "tvshow.nfo"
            or bool(_ROOT_POSTER_RE.match(fname))
            or _is_show_tree_video(fname)
        )
        if sz_state == "unknown":
            if is_key_root_file:
                root_key_file_unknown = True
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-35",
                problem_code="metadata_unreadable",
                object_key=fname,
                finding_status="insufficient_evidence",
                evidence={"filename": fname, "detail": "剧根文件大小未知，无法判定完整性"},
            ))
            continue

        if sz_val == 0 and fl not in _IGNORABLE_JUNK_NAMES:
            if fl == "tvshow.nfo":
                root_nfo_present_zero = True
            if _ROOT_POSTER_RE.match(fname):
                root_poster_present_zero = True
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-31",
                problem_code="zero_byte_corrupted_video",
                object_key=fname,
                evidence={"filename": fname, "size": 0, "detail": "剧根存在 0 字节文件"},
            ))
        else:
            if fl == "tvshow.nfo":
                has_root_nfo = True
            if _ROOT_POSTER_RE.match(fname):
                has_root_poster = True

        if _is_show_tree_video(fname) and sz_val and sz_val > 0:
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-09",
                problem_code="direct_media_in_show_root",
                object_key=fname,
                evidence={"filename": fname, "detail": "剧根目录直接散落视频文件，未放入季子目录"},
            ))
        if _is_cloud_conflict_copy(fname, is_video=_is_show_tree_video(fname), all_names_cf=root_all_names_cf):
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-21",
                problem_code="cloud_conflict_copy",
                object_key=fname,
                evidence={"filename": fname, "detail": "剧根检出网盘重名冲突副本"},
            ))
        if _is_r33_scraper_temp_residue(fname, root_video_stems_cf):
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=fpath,
                rule_code="R-33",
                problem_code="scraper_temp_residue",
                object_key=fname,
                evidence={"filename": fname, "detail": "剧根检出刮削器临时残留文件"},
            ))

    if not root_key_file_unknown:
        if not has_root_nfo and not root_nfo_present_zero:
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=f"{norm_show}/tvshow.nfo",
                rule_code="R-17",
                problem_code="missing_root_nfo",
                object_key="tvshow.nfo",
                evidence={"expected_file": "tvshow.nfo", "detail": "剧根缺少 tvshow.nfo"},
            ))
            report.scrape_candidates.append({
                "asset_kind": "root_nfo",
                "rule_code": "R-17",
                "dir_path": norm_show,
                "target_path": norm_show,
                "item_type": "dir",
                "expected_files": ["tvshow.nfo"],
                "relative_path": ".",
            })
        if not has_root_poster and not root_poster_present_zero:
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=norm_show,
                rule_code="R-18",
                problem_code="missing_root_poster",
                object_key="poster.jpg",
                evidence={"expected_pattern": "poster/folder.(jpg|jpeg|png|webp)", "detail": "剧根缺少海报图片"},
            ))
            report.scrape_candidates.append({
                "asset_kind": "root_poster",
                "rule_code": "R-18",
                "dir_path": norm_show,
                "target_path": norm_show,
                "item_type": "dir",
                "expected_files": ["poster.jpg"],
                "relative_path": ".",
            })

    # 7. 检查剧根子目录结构异常（R-07 / R-08 / 同号多季 / 嵌套 TMDB / 辅助与非法子树）
    if not season_candidates:
        if not root_entries:
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=None,
                relative_path=".",
                target_path=norm_show,
                rule_code="R-13",
                problem_code="empty_shell_directory",
                object_key=".",
                evidence={"detail": "剧根目录为空目录"},
            ))
        report.findings.append(FindingDraft(
            scope_type="root",
            season_number=None,
            relative_path=".",
            target_path=norm_show,
            rule_code="R-07",
            problem_code="missing_season_dir",
            object_key=".",
            evidence={"detail": "剧根缺少合法季子目录（Season N / Specials）"},
        ))

    season_num_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for sc in season_candidates:
        season_num_groups[sc["season_number"]].append(sc)
        if sc["kind"] == "season_nonstd":
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=sc["season_number"],
                relative_path=sc["rel"],
                target_path=sc["path"],
                rule_code="R-08",
                problem_code="illegal_show_subdir",
                object_key=sc["rel"],
                evidence={"dirname": sc["rel"], "detail": f"非标准季目录命名 ({sc['rel']})，仍已纳入逐季核查"},
            ))
    for sn, grp in sorted(season_num_groups.items()):
        if len(grp) > 1:
            names = [g["rel"] for g in grp]
            report.findings.append(FindingDraft(
                scope_type="root",
                season_number=sn,
                relative_path=".",
                target_path=norm_show,
                rule_code="R-08",
                problem_code="duplicate_season_number_dir",
                object_key=f"season_dup:{sn}",
                evidence={"season_number": sn, "dirs": names, "detail": f"第 {sn} 季存在多个物理目录: {'、'.join(names)}"},
            ))

    for d, tids in nested_tmdb_subdirs:
        report.findings.append(FindingDraft(
            scope_type="illegal",
            season_number=None,
            relative_path=d["name"],
            target_path=d["path"],
            rule_code="R-08",
            problem_code="illegal_show_subdir",
            object_key=d["name"],
            evidence={"dirname": d["name"], "nested_tmdb_ids": tids, "detail": "剧根内嵌套含独立 TMDB 标识的子目录，禁止当季处理"},
        ))
        uncovered.append({"relative_path": d["name"], "reason": "nested_tmdb_subdir_not_drilled"})

    for d, kind in aux_subdirs:
        aux_checked += 1
        await _inspect_aux_or_illegal_subtree(
            cd2,
            dir_path=d["path"],
            rel_path=d["name"],
            kind=kind,
            parent_season_num=None,
            findings=report.findings,
            uncovered=uncovered,
            sem=sem,
        )

    for d in illegal_subdirs:
        illegal_checked += 1
        report.findings.append(FindingDraft(
            scope_type="illegal",
            season_number=None,
            relative_path=d["name"],
            target_path=d["path"],
            rule_code="R-08",
            problem_code="illegal_show_subdir",
            object_key=d["name"],
            evidence={"dirname": d["name"], "detail": f"剧根存在非法子目录: {d['name']}"},
        ))
        await _inspect_aux_or_illegal_subtree(
            cd2,
            dir_path=d["path"],
            rel_path=d["name"],
            kind="illegal",
            parent_season_num=None,
            findings=report.findings,
            uncovered=uncovered,
            sem=sem,
        )

    # 8. 源端多目录冲突检查（如有）
    if storage_zone == "source_root" and pending_dir_groups:
        eff_tid_str = str(root_tmdb_id or caller_tmdb_id or "")
        for grp in pending_dir_groups:
            if eff_tid_str and str(grp.tmdb_id or "") != eff_tid_str:
                continue
            try:
                paths_list = json.loads(grp.paths_json or "[]")
            except Exception:
                paths_list = []
            if any(isinstance(ent, dict) and normalize_dir_path(ent.get("norm_path")) == norm_show for ent in paths_list):
                report.findings.append(FindingDraft(
                    scope_type="root",
                    season_number=None,
                    relative_path=".",
                    target_path=norm_show,
                    rule_code="R-02",
                    problem_code="multi_directory_conflict",
                    object_key=f"dir_group:{grp.id}",
                    evidence={"group_id": grp.id, "tmdb_id": grp.tmdb_id, "detail": "源端存在待确认的同作品多目录组"},
                ))
                break

    # 9. 逐季深度核查（覆盖全部实盘季，绝不受旧台账单季记录收窄）
    season_candidates.sort(key=lambda x: (x["season_number"], x["rel"].casefold()))
    if len(season_candidates) > MAX_SEASONS_PER_SHOW:
        uncovered.append({
            "relative_path": ".",
            "reason": "season_count_limit_exceeded",
            "discovered": len(season_candidates),
            "limit": MAX_SEASONS_PER_SHOW,
        })
        season_candidates = season_candidates[:MAX_SEASONS_PER_SHOW]

    seasons_checked = 0
    existing_src_map = existing_source_records or {}
    arc_linked_map = archive_linked_source_records or {}

    for sc in season_candidates:
        s_path = sc["path"]
        s_rel = sc["rel"]
        s_num = sc["season_number"]
        s_scope = "specials" if s_num == 0 else "season"
        s_findings_start = len(report.findings)

        try:
            async with sem:
                s_entries = checked_listing(await cd2.list_files(s_path, force_refresh=True), s_path)
        except Exception as exc:
            uncovered.append({
                "relative_path": s_rel,
                "reason": "season_read_failed",
                "error": scrub_sensitive_text(type(exc).__name__),
            })
            report.findings.append(FindingDraft(
                scope_type=s_scope,
                season_number=s_num,
                relative_path=s_rel,
                target_path=s_path,
                rule_code="R-35",
                problem_code="metadata_unreadable",
                object_key=s_rel,
                finding_status="insufficient_evidence",
                evidence={"detail": f"季目录读取失败 ({type(exc).__name__})"},
            ))
            report.season_reports.append({
                "season_number": s_num,
                "relative_path": s_rel,
                "target_path": s_path,
                "status": "read_failed",
                "video_count": 0,
                "missing_episodes": [],
                "duplicate_episodes": [],
                "missing_nfos": [],
                "problem_codes": ["metadata_unreadable"],
            })
            continue

        seasons_checked += 1
        s_files = [e for e in s_entries if not e["isDirectory"]]
        s_dirs = [e for e in s_entries if e["isDirectory"]]

        # 9.1 季内子目录检查（R-11 辅助花絮 / R-10 非法子目录）
        has_illegal_season_subdir = False
        for sd in s_dirs:
            skind, _ = _classify_season_subdir(sd["name"])
            sd_rel = f"{s_rel}/{sd['name']}"
            if skind in ("aux_extras", "aux_artwork"):
                aux_checked += 1
                await _inspect_aux_or_illegal_subtree(
                    cd2,
                    dir_path=sd["path"],
                    rel_path=sd_rel,
                    kind=skind,
                    parent_season_num=s_num,
                    findings=report.findings,
                    uncovered=uncovered,
                    sem=sem,
                )
            else:
                illegal_checked += 1
                has_illegal_season_subdir = True
                report.findings.append(FindingDraft(
                    scope_type="illegal",
                    season_number=s_num,
                    relative_path=sd_rel,
                    target_path=sd["path"],
                    rule_code="R-10",
                    problem_code="illegal_season_subdir",
                    object_key=sd_rel,
                    evidence={"dirname": sd["name"], "detail": f"季目录内存在非法子目录: {sd['name']}"},
                ))
                await _inspect_aux_or_illegal_subtree(
                    cd2,
                    dir_path=sd["path"],
                    rel_path=sd_rel,
                    kind="illegal",
                    parent_season_num=s_num,
                    findings=report.findings,
                    uncovered=uncovered,
                    sem=sem,
                )

        # 9.2 季内直接文件清单扫描
        s_all_names_cf = {f["name"].casefold() for f in s_files}
        s_file_by_cf: dict[str, dict[str, Any]] = {f["name"].casefold(): f for f in s_files}
        s_key_file_unknown = False
        s_strm_files: list[str] = []
        s_zero_videos: list[str] = []
        valid_video_items: list[tuple[dict[str, Any], ParsedEpisode, int]] = []
        all_video_stems_cf: set[str] = set()
        file_tmdb_ids_seen: set[int] = set()

        for f in s_files:
            fname = f["name"]
            fpath = f["path"]
            fl = fname.casefold()
            f_rel = f"{s_rel}/{fname}"
            if _is_strm_file(fname):
                s_strm_files.append(fname)
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-32",
                    problem_code="strm_file_present",
                    object_key=f_rel,
                    evidence={"filename": fname, "detail": "季目录内检出违规 .strm 文件"},
                ))
                continue

            is_vid = _is_show_tree_video(fname)
            if is_vid:
                all_video_stems_cf.add(posixpath.splitext(fname)[0].casefold())

            sz_state, sz_val = _entry_size_state(f)
            is_key_s_file = is_vid or fl.endswith(".nfo") or posixpath.splitext(fl)[1] in SHOW_TREE_POSTER_EXTS
            if sz_state == "unknown":
                if is_key_s_file:
                    s_key_file_unknown = True
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-35",
                    problem_code="metadata_unreadable",
                    object_key=f_rel,
                    finding_status="insufficient_evidence",
                    evidence={"filename": fname, "detail": "关键文件大小未知，短路衍生缺项判定"},
                ))
                continue

            if sz_val == 0 and fl not in _IGNORABLE_JUNK_NAMES:
                if is_vid:
                    s_zero_videos.append(fname)
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-31",
                    problem_code="zero_byte_corrupted_video",
                    object_key=f_rel,
                    evidence={"filename": fname, "size": 0, "is_video": is_vid, "detail": "文件大小为 0 字节"},
                ))
                continue

            # R-21 网盘冲突副本
            if _is_cloud_conflict_copy(fname, is_video=is_vid, all_names_cf=s_all_names_cf):
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-21",
                    problem_code="cloud_conflict_copy",
                    object_key=f_rel,
                    evidence={"filename": fname, "detail": "检出网盘重名冲突副本"},
                ))

            # R-03 / R-04 文件级 TMDB 标识
            ftids, _ = _extract_tmdb_tags(fname)
            for ftid in ftids:
                file_tmdb_ids_seen.add(ftid)
                if root_tmdb_id is not None and ftid != root_tmdb_id:
                    report.findings.append(FindingDraft(
                        scope_type=s_scope,
                        season_number=s_num,
                        relative_path=s_rel,
                        target_path=fpath,
                        rule_code="R-04",
                        problem_code="identity_or_season_mismatch",
                        object_key=f_rel,
                        evidence={
                            "filename": fname,
                            "file_tmdb_id": ftid,
                            "root_tmdb_id": root_tmdb_id,
                            "detail": f"文件 TMDB 标识 ({ftid}) 与剧根 ({root_tmdb_id}) 不一致",
                        },
                    ))

            if is_vid and sz_val and sz_val > 0:
                ep = _parse_episode_enhanced(fname, fpath, sz_val)
                valid_video_items.append((f, ep, sz_val))

        if len(file_tmdb_ids_seen) > 1:
            report.findings.append(FindingDraft(
                scope_type=s_scope,
                season_number=s_num,
                relative_path=s_rel,
                target_path=s_path,
                rule_code="R-03",
                problem_code="file_tmdb_mixed",
                object_key=s_rel,
                evidence={"tmdb_ids": sorted(file_tmdb_ids_seen), "detail": "同季内文件混杂多个不同 TMDB 标识"},
            ))

        # R-33 残留临时文件 & R-23 孤儿伴生文件 & R-34 疑似空壳单集 NFO
        for f in s_files:
            fname = f["name"]
            fpath = f["path"]
            f_rel = f"{s_rel}/{fname}"
            if _is_strm_file(fname) or _is_show_tree_video(fname):
                continue
            if _is_r33_scraper_temp_residue(fname, all_video_stems_cf):
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-33",
                    problem_code="scraper_temp_residue",
                    object_key=f_rel,
                    evidence={"filename": fname, "detail": "检出刮削器临时残留文件"},
                ))
                continue
            if _is_orphan_companion(fname, all_video_stems_cf):
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=fpath,
                    rule_code="R-23",
                    problem_code="orphan_companion_file",
                    object_key=f_rel,
                    evidence={"filename": fname, "detail": "伴生文件无法匹配同季现存实体视频"},
                ))
                continue
            # R-34：已配对非零且 <1024B 且无单集缩略图的 NFO 仅作疑似（不自动覆写）
            stem, ext = posixpath.splitext(fname)
            if ext.lower() == ".nfo" and not is_standard_scrape_asset(fname):
                sz_state, sz_val = _entry_size_state(f)
                if sz_state == "known" and sz_val is not None and 0 < sz_val < 1024:
                    has_thumb = any(
                        f"{stem}-thumb{iext}".casefold() in s_file_by_cf
                        for iext in SHOW_TREE_IMAGE_EXTS
                    )
                    if not has_thumb:
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=fpath,
                            rule_code="R-34",
                            problem_code="suspected_empty_shell_nfo",
                            object_key=f_rel,
                            evidence={
                                "filename": fname,
                                "size": sz_val,
                                "detail": f"单集 NFO 体积仅 {sz_val}B 且无缩略图，疑似空壳占位（需人工核实，不自动覆盖）",
                            },
                        ))

        # 9.3 逐视频文件检查 R-20 / R-24 / R-25 / R-28 / R-29 / R-30 / R-26 / R-27 / R-22
        missing_nfos: list[str] = []
        missing_eps_out: list[int] = []
        dup_eps_out: list[int] = []
        season_status = "healthy"

        if not s_key_file_unknown:
            # 区分有效剧集视频（排除非标准季集号的纯附属短片，保留 E00）
            parsed_regular_items: list[tuple[dict[str, Any], ParsedEpisode]] = []
            has_r24_unparsed = False
            has_r25_wrong_season = False
            for f, ep, _ in valid_video_items:
                fname = f["name"]
                fpath = f["path"]
                f_rel = f"{s_rel}/{fname}"
                is_aux_short_without_se = (
                    (ep.is_extra or ep.is_special)
                    and not ep.episode_numbers
                    and ep.season_number is None
                )
                if is_aux_short_without_se:
                    continue

                # R-20：每个有效实体视频必须有同名非空 .nfo
                expected_nfo = f"{posixpath.splitext(fname)[0]}.nfo"
                nfo_entry = s_file_by_cf.get(expected_nfo.casefold())
                nfo_ok = False
                if nfo_entry is not None:
                    n_state, n_sz = _entry_size_state(nfo_entry)
                    nfo_ok = n_state == "known" and n_sz is not None and n_sz > 0
                if not nfo_ok:
                    missing_nfos.append(expected_nfo)
                    report.findings.append(FindingDraft(
                        scope_type=s_scope,
                        season_number=s_num,
                        relative_path=s_rel,
                        target_path=fpath,
                        rule_code="R-20",
                        problem_code="missing_episode_nfo",
                        object_key=f_rel,
                        evidence={
                            "video_file": fname,
                            "expected_nfo": expected_nfo,
                            "episodes": list(ep.episode_numbers),
                            "detail": f"视频 {fname} 缺少同名非空 NFO ({expected_nfo})",
                        },
                    ))
                    if nfo_entry is None:
                        report.scrape_candidates.append({
                            "asset_kind": "episode_nfo",
                            "rule_code": "R-20",
                            "dir_path": s_path,
                            "target_path": fpath,
                            "item_type": "file",
                            "expected_files": [expected_nfo],
                            "relative_path": s_rel,
                            "object_key": f_rel,
                        })

                if not ep.episode_numbers:
                    has_r24_unparsed = True
                    report.findings.append(FindingDraft(
                        scope_type=s_scope,
                        season_number=s_num,
                        relative_path=s_rel,
                        target_path=fpath,
                        rule_code="R-24",
                        problem_code="unrecognized_video",
                        object_key=f_rel,
                        evidence={"filename": fname, "detail": f"无法解析集号: {fname}"},
                    ))
                    continue

                if ep.season_number is not None and ep.season_number != s_num:
                    has_r25_wrong_season = True
                    report.findings.append(FindingDraft(
                        scope_type=s_scope,
                        season_number=s_num,
                        relative_path=s_rel,
                        target_path=fpath,
                        rule_code="R-25",
                        problem_code="identity_or_season_mismatch",
                        object_key=f_rel,
                        evidence={
                            "filename": fname,
                            "parsed_season": ep.season_number,
                            "dir_season": s_num,
                            "detail": f"文件季号 S{ep.season_number:02d} 与目录 S{s_num:02d} 不符",
                        },
                    ))
                    continue

                parsed_regular_items.append((f, ep))

            # R-28 分段完整性检查（仅对本季匹配视频执行）
            seg_files_input = [
                f for f, ep in parsed_regular_items
                if not (s_num > 0 and (ep.is_extra or ep.is_special))
            ]
            seg_info = analyze_regular_segment_integrity(seg_files_input, s_num, None, require_positive_size=True)
            incomplete_seg_eps: set[int] = set(seg_info.get("incomplete_episodes") or [])
            if incomplete_seg_eps:
                for inc_ep in sorted(incomplete_seg_eps):
                    report.findings.append(FindingDraft(
                        scope_type=s_scope,
                        season_number=s_num,
                        relative_path=s_rel,
                        target_path=s_path,
                        rule_code="R-28",
                        problem_code="incomplete_segments",
                        object_key=f"{s_rel}/E{inc_ep:02d}",
                        evidence={
                            "episode": inc_ep,
                            "detail": f"第 {inc_ep} 集存在孤立残缺分段，不能计作完整集",
                        },
                    ))

            # 有效正片项（剔除孤立残缺分段）
            effective_items = [
                (f, ep) for f, ep in parsed_regular_items
                if not (
                    ep.segment_part is not None
                    and any(n in incomplete_seg_eps for n in ep.episode_numbers)
                )
            ]

            # R-19 无有效剧集媒体文件
            if not effective_items:
                reason_bits = []
                if not s_files:
                    reason_bits.append("空季目录")
                if s_zero_videos:
                    reason_bits.append(f"含 {len(s_zero_videos)} 个 0 字节视频")
                if s_strm_files:
                    reason_bits.append(f"仅见 {len(s_strm_files)} 个 .strm")
                if has_r25_wrong_season:
                    reason_bits.append("视频跨季错放")
                if incomplete_seg_eps:
                    reason_bits.append("仅有孤立残缺分段")
                report.findings.append(FindingDraft(
                    scope_type=s_scope,
                    season_number=s_num,
                    relative_path=s_rel,
                    target_path=s_path,
                    rule_code="R-19",
                    problem_code="empty_shell_directory",
                    object_key=s_rel,
                    evidence={"reasons": reason_bits, "detail": "季目录内无有效实体剧集视频" + (f"（{'、'.join(reason_bits)}）" if reason_bits else "")},
                ))

            # R-22 同集同内容重复视频副本（支持口径 B1 整季对称多规格豁免）
            dim_groups: dict[tuple[Any, ...], dict[tuple[int, ...], list[tuple[dict[str, Any], ParsedEpisode]]]] = defaultdict(
                lambda: defaultdict(list)
            )
            for f, ep in effective_items:
                dim_key = (ep.segment_part, ep.content_kind, ep.edit_version)
                dim_groups[dim_key][tuple(ep.episode_numbers)].append((f, ep))

            for dim_key, ep_map in dim_groups.items():
                # 判定口径 B1 整季对称多规格豁免
                symmetric_exempt = False
                if len(ep_map) >= 2:
                    counts = {len(v) for v in ep_map.values()}
                    if len(counts) == 1 and next(iter(counts)) >= 2:
                        expected_cnt = next(iter(counts))
                        spec_sets = []
                        all_distinct_and_known = True
                        for items_in_ep in ep_map.values():
                            sigs = [_tech_spec_signature(f["name"]) for f, _ in items_in_ep]
                            if any(sg is None for sg in sigs) or len(set(sigs)) != expected_cnt:
                                all_distinct_and_known = False
                                break
                            spec_sets.append(frozenset(sigs))
                        if all_distinct_and_known and len(set(spec_sets)) == 1:
                            symmetric_exempt = True

                if symmetric_exempt:
                    continue
                for ep_tuple, items_in_ep in sorted(ep_map.items()):
                    if len(items_in_ep) > 1:
                        dup_eps_out.extend(ep_tuple)
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-22",
                            problem_code="duplicate_episode_versions",
                            object_key=f"{s_rel}/E{'-'.join(f'{n:02d}' for n in ep_tuple)}",
                            evidence={
                                "episodes": list(ep_tuple),
                                "content_label": items_in_ep[0][1].content_label,
                                "files": [f["name"] for f, _ in items_in_ep],
                                "detail": f"第 {'/'.join(str(n) for n in ep_tuple)} 集存在 {len(items_in_ep)} 个同内容重复副本",
                            },
                        ))
            dup_eps_out = sorted(set(dup_eps_out))

            # R-29 / R-30 / R-26 / R-27（仅非特别篇 s_num > 0）
            if s_num > 0 and effective_items:
                regular_only = [
                    (f, ep) for f, ep in effective_items
                    if not (ep.is_extra or ep.is_special) and ep.content_kind == "regular"
                ]
                has_cn_period = any(_PERIOD_CN_RE.search(f["name"]) for f, _ in regular_only)
                has_cn_ep = any(_EPISODE_CN_RE.search(f["name"]) for f, _ in regular_only)
                seg_ep_nums = {
                    n for _, ep in regular_only
                    if ep.segment_part is not None
                    for n in ep.episode_numbers
                    if n > 0
                }
                seg_file_cnt = sum(1 for _, ep in regular_only if ep.segment_part is not None)
                r29_active = bool(
                    has_cn_period
                    or (not has_cn_ep and len(seg_ep_nums) >= 2 and regular_only and (seg_file_cnt / len(regular_only)) >= 0.5)
                )

                if r29_active:
                    if has_illegal_season_subdir or has_r24_unparsed:
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-29",
                            problem_code="variety_period_integrity",
                            object_key=s_rel,
                            evidence={"detail": "按期分段综艺目录含非法子目录或无法解析集号的视频，阻断期段口径核验"},
                        ))
                    else:
                        # 双口径比较：按期号 vs 按分段展开流水号
                        period_nums = sorted({
                            int(_PERIOD_CN_RE.search(f["name"]).group(1))
                            if _PERIOD_CN_RE.search(f["name"])
                            else n
                            for f, ep in regular_only
                            for n in ep.episode_numbers
                            if n > 0
                        })
                        raw_ep_nums = sorted({n for _, ep in regular_only for n in ep.episode_numbers if n > 0})
                        miss_period = sorted(set(range(1, max(period_nums, default=0) + 1)) - set(period_nums))
                        miss_serial = sorted(set(range(1, max(raw_ep_nums, default=0) + 1)) - set(raw_ep_nums))
                        common_miss = sorted(set(miss_period) & set(miss_serial))
                        if common_miss:
                            missing_eps_out.extend(common_miss)
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-29",
                                problem_code="missing_aired_episodes",
                                object_key=s_rel,
                                evidence={"missing_periods": common_miss, "detail": f"按期分段综艺双口径均缺失第 {common_miss} 期"},
                            ))
                        elif bool(miss_period) != bool(miss_serial):
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-29",
                                problem_code="variety_period_integrity",
                                object_key=s_rel,
                                evidence={
                                    "period_missing": miss_period,
                                    "serial_missing": miss_serial,
                                    "detail": "按期号与按流水号两种解释不一致，综艺期段口径待人工核实",
                                },
                            ))
                else:
                    raw_pos_eps = sorted({
                        n for _, ep in regular_only for n in ep.episode_numbers if n > 0
                    })
                    clean_eps, outlier_eps = _strip_cliff_outliers(raw_pos_eps)
                    if outlier_eps:
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-30",
                            problem_code="tail_special_overflow",
                            object_key=f"{s_rel}/outliers",
                            evidence={"outlier_episodes": outlier_eps, "detail": f"检测到断崖式异常集号 {outlier_eps}，已从连续性序列剥离"},
                        ))
                    if clean_eps:
                        if clean_eps[0] > 1:
                            leading_miss = list(range(1, clean_eps[0]))
                            missing_eps_out.extend(leading_miss)
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-26",
                                problem_code="missing_leading_episodes",
                                object_key=f"{s_rel}/leading",
                                evidence={
                                    "missing_episodes": leading_miss,
                                    "first_episode": clean_eps[0],
                                    "detail": f"正片从第 {clean_eps[0]} 集开始，缺少开头第 {leading_miss} 集",
                                },
                            ))
                        internal_miss = sorted(set(range(clean_eps[0], clean_eps[-1] + 1)) - set(clean_eps))
                        if internal_miss:
                            missing_eps_out.extend(internal_miss)
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-27",
                                problem_code="missing_aired_episodes",
                                object_key=f"{s_rel}/continuity",
                                evidence={
                                    "missing_episodes": internal_miss,
                                    "observed_range": [clean_eps[0], clean_eps[-1]],
                                    "detail": f"正片集号断档，缺少第 {internal_miss} 集",
                                },
                            ))
            missing_eps_out = sorted(set(missing_eps_out))

        # 9.4 跨源只读富化与台账/双端路径关联（绝不写入 SeasonRecord）
        season_linked_source = ""
        season_linked_archive = ""
        if storage_zone == "source_root":
            season_linked_source = s_path
            existing_rec = existing_src_map.get(s_path)
            if existing_rec and existing_rec.archive_target_path:
                season_linked_archive = normalize_dir_path(existing_rec.archive_target_path)
                if not report.linked_archive_path:
                    report.linked_archive_path = posixpath.dirname(season_linked_archive)
            if not report.linked_source_path:
                report.linked_source_path = norm_show

            # 源端且有有效视频、无身份争议时，只读调用精确单季初检以核验播期/已播缺集/跨源覆盖
            has_id_issue = any(
                f.problem_code in ("identity_or_season_mismatch", "directory_id_mismatch", "file_tmdb_mixed")
                for f in report.findings[s_findings_start:]
            ) or any(f.problem_code in ("identity_or_season_mismatch", "directory_id_mismatch") for f in report.findings[:s_findings_start])
            if valid_video_items and not s_key_file_unknown and not has_id_issue and run_source_inspection is not None:
                try:
                    insp_res = await run_source_inspection(
                        task_id=(existing_rec.task_id if existing_rec else "open_api_show_tree_probe"),
                        source_path=s_path,
                        cd2_client=cd2,
                        mp_client=mp,
                        tmdb_client=tmdb,
                        archive_root=settings.archive_root,
                        global_source_root=settings.source_root,
                        only_season_path=s_path,
                        db=lookup_db,
                        persist_metadata=False,
                        sync_directory_groups=False,
                    )
                    diag = next(
                        (
                            s for s in insp_res.seasons
                            if normalize_dir_path(s.season_path) == s_path and s.season_number == s_num
                        ),
                        None,
                    )
                except Exception as exc:
                    diag = None
                    log.debug("整剧源端单季跨源富化跳过 [%s]: %s", s_path, type(exc).__name__)

                if diag is not None:
                    if diag.archive_target_path and not season_linked_archive:
                        season_linked_archive = normalize_dir_path(diag.archive_target_path)
                        if not report.linked_archive_path:
                            report.linked_archive_path = posixpath.dirname(season_linked_archive)
                    if diag.tmdb_id and caller_tmdb_id and str(diag.tmdb_id) != str(caller_tmdb_id):
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-04",
                            problem_code="identity_or_season_mismatch",
                            object_key=s_rel,
                            evidence={"diag_tmdb_id": diag.tmdb_id, "caller_tmdb_id": caller_tmdb_id},
                        ))
                    if (diag.conflict or {}).get("blocking") or diag.status == "identity_review":
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-04",
                            problem_code="identity_or_season_mismatch",
                            object_key=s_rel,
                            evidence={"status": diag.status, "detail": diag.status_detail or "作品或季号冲突待核实"},
                        ))
                    if diag.status in ("download_needed", "period_missing") and diag.missing_episodes:
                        extra_miss = sorted(set(diag.missing_episodes) - set(missing_eps_out))
                        if extra_miss:
                            missing_eps_out = sorted(set(missing_eps_out) | set(extra_miss))
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-27",
                                problem_code="missing_aired_episodes",
                                object_key=f"{s_rel}/aired_gap",
                                evidence={
                                    "missing_episodes": extra_miss,
                                    "total_episodes": diag.total_episodes,
                                    "detail": f"跨源播期核验缺少已播第 {extra_miss} 集",
                                },
                            ))
                    if diag.status in ("already_archived", "archive_check"):
                        report.findings.append(FindingDraft(
                            scope_type=s_scope,
                            season_number=s_num,
                            relative_path=s_rel,
                            target_path=s_path,
                            rule_code="R-22",
                            problem_code="redundant_source_covered_by_archive",
                            object_key=s_rel,
                            evidence={"status": diag.status, "detail": diag.status_detail or "源端与归档库覆盖关系待核对"},
                        ))
                    elif diag.status not in ("archive_ready", "airing"):
                        if not any(f.target_path == s_path or f.relative_path == s_rel for f in report.findings[s_findings_start:]):
                            report.findings.append(FindingDraft(
                                scope_type=s_scope,
                                season_number=s_num,
                                relative_path=s_rel,
                                target_path=s_path,
                                rule_code="R-27",
                                problem_code="total_or_broadcast_dispute",
                                object_key=s_rel,
                                evidence={"status": diag.status, "detail": diag.status_detail or "集数、播期或识别结果待核实"},
                            ))

                    # 候选源端季记录刷新（仅记录元数据，是否执行完全由受控动作门禁决定）
                    if diag.status in ("archive_ready", "airing"):
                        report.source_refresh_candidates.append({
                            "season_path": s_path,
                            "season_number": s_num,
                            "existing_record_id": existing_rec.id if existing_rec else None,
                            "existing_status": existing_rec.status if existing_rec else None,
                            "diag": diag,
                            "video_snapshot": _video_and_sidecar_snapshot(s_entries),
                        })
        else:
            season_linked_archive = s_path
            if not report.linked_archive_path:
                report.linked_archive_path = norm_show
            linked_rec = arc_linked_map.get(s_path)
            if linked_rec and linked_rec.show_path:
                season_linked_source = normalize_dir_path(linked_rec.season_path)
                if not report.linked_source_path:
                    report.linked_source_path = normalize_dir_path(linked_rec.show_path)

        season_new_findings = report.findings[s_findings_start:]
        s_problem_codes = sorted({f.problem_code for f in season_new_findings})
        if s_key_file_unknown:
            season_status = "incomplete"
        elif s_problem_codes:
            season_status = "issues_found"
        else:
            season_status = "healthy"

        report.season_reports.append({
            "season_number": s_num,
            "relative_path": s_rel,
            "target_path": s_path,
            "status": season_status,
            "video_count": len(valid_video_items),
            "missing_episodes": missing_eps_out,
            "duplicate_episodes": dup_eps_out,
            "missing_nfos": sorted(missing_nfos),
            "problem_codes": s_problem_codes,
            "linked_source_path": season_linked_source,
            "linked_archive_path": season_linked_archive,
            "entries_hash": _entries_hash(s_entries),
        })

    report.coverage = {
        "root_status": "checked",
        "seasons_discovered": len(season_candidates),
        "seasons_checked": seasons_checked,
        "aux_dirs_checked": aux_checked,
        "illegal_dirs_checked": illegal_checked,
        "uncovered_branches": uncovered,
        "sibling_dup_checked": sibling_dup_checked,
        "rules_version": policy.rules_version,
    }
    return report


async def execute_controlled_show_tree_actions(
    *,
    issue_id: str,
    storage_zone: str,
    policy: OpenIssuePolicy,
    report: ShowTreeInspectionReport,
    cd2: Any,
    mp: Any,
    db_session_factory: Any,
    ensure_managed_season_fn: Any,
    refresh_task_summary_fn: Any,
    initial_source_snapshots: dict[str, Any],
    record_snapshot_fn: Any,
    find_latest_season_fn: Any,
    verify_delays: tuple[float, ...] = DEFAULT_MP_VERIFY_DELAYS,
) -> dict[str, Any]:
    """按 §8.2 / §8.3 门禁执行受控自动动作（默认全关直接返回零动作）。

    所有写动作均先持久化唯一 ExternalIssueAction 记录，再执行并做只读后验；
    出现任何非预期文件变化或并发修改立即停写并转人工。
    """
    summary: dict[str, Any] = {
        "refreshed_seasons": 0,
        "scraped_files": [],
        "actions_executed": [],
        "blocked_reasons": [],
        "has_unverified_write": False,
        "unexpected_mutation": False,
    }

    # 检查是否已有未确认写动作（如进程重启恢复前）
    async with db_session_factory() as db_chk:
        inflight = (await db_chk.scalars(
            select(ExternalIssueAction).where(
                ExternalIssueAction.issue_id == issue_id,
                ExternalIssueAction.status.in_(("dispatching", "pending_verify", "uncertain")),
            )
        )).all()
        if inflight:
            summary["has_unverified_write"] = True
            summary["blocked_reasons"].append("存在未核验的在途写动作，已禁止发起新写操作")
            return summary

    if policy.is_read_only:
        return summary

    uncovered = (report.coverage or {}).get("uncovered_branches") or []
    if uncovered:
        summary["blocked_reasons"].append("存在未覆盖分支，禁止自动写入")
        return summary

    # 1. 受控源端健康季记录刷新（§8.2）
    if (
        storage_zone == "source_root"
        and policy.allow_source_refresh
        and not report.findings
        and report.source_refresh_candidates
    ):
        from app.core.season_classifier import TERMINAL_STATUSES

        # 写入前重读剧根核对成员未变（T23）
        try:
            fresh_root = checked_listing(await cd2.list_files(report.show_path, force_refresh=True), report.show_path)
            if _entries_hash(fresh_root) != report.root_entries_hash:
                report.findings.append(FindingDraft(
                    scope_type="root",
                    season_number=None,
                    relative_path=".",
                    target_path=report.show_path,
                    rule_code="R-08",
                    problem_code="files_changed",
                    object_key=".",
                    evidence={"detail": "写前复查发现剧根成员发生变化，已作废自动刷新计划"},
                ))
                summary["blocked_reasons"].append("剧根成员在核查期间发生变化")
                return summary
        except Exception:
            summary["blocked_reasons"].append("写前复查剧根失败")
            return summary

        for cand in report.source_refresh_candidates:
            s_path = cand["season_path"]
            diag = cand["diag"]
            act_key = hashlib.sha256(
                f"{issue_id}|source_record_refresh|{s_path}|{cand['video_snapshot']['hash']}".encode("utf-8")
            ).hexdigest()[:48]
            async with db_session_factory() as db_w:
                existing_act = await db_w.scalar(
                    select(ExternalIssueAction).where(ExternalIssueAction.action_key == act_key)
                )
                if existing_act is not None:
                    continue
                latest = await find_latest_season_fn(db_w, season_path=s_path)
                if record_snapshot_fn(latest) != initial_source_snapshots.get(s_path):
                    report.findings.append(FindingDraft(
                        scope_type="season",
                        season_number=cand["season_number"],
                        relative_path=posixpath.basename(s_path),
                        target_path=s_path,
                        rule_code="R-27",
                        problem_code="record_locked",
                        object_key=s_path,
                        evidence={"detail": "核查期间源端季记录已被工作台修改，已保留内部结果"},
                    ))
                    continue
                if latest is not None and latest.status in (set(TERMINAL_STATUSES) | {"manually_handled"}):
                    report.findings.append(FindingDraft(
                        scope_type="season",
                        season_number=cand["season_number"],
                        relative_path=posixpath.basename(s_path),
                        target_path=s_path,
                        rule_code="R-27",
                        problem_code="record_locked",
                        object_key=s_path,
                        evidence={"status": latest.status, "detail": "源端季记录已终结或人工处理，禁止覆盖"},
                    ))
                    continue
                if latest is None:
                    # §8.2 默认不自动为无档剧新建业务任务
                    summary["blocked_reasons"].append(f"{s_path} 尚无源端台账记录，跳过自动建档")
                    continue

                act = ExternalIssueAction(
                    id=new_issue_action_id(),
                    issue_id=issue_id,
                    action_key=act_key,
                    action_type="source_record_refresh",
                    target_path=s_path,
                    status="dispatching",
                    pre_snapshot_json=json.dumps({"before_status": latest.status}, ensure_ascii=False),
                )
                db_w.add(act)
                await db_w.flush()

                tid_int = int(str(diag.tmdb_id)) if (diag.tmdb_id and str(diag.tmdb_id).isdigit()) else report.observed_tmdb_id
                rec, tid = await ensure_managed_season_fn(
                    db_w,
                    show_path=report.show_path,
                    season_path=s_path,
                    tmdb_id=tid_int,
                    season_number=cand["season_number"],
                    status=diag.status,
                    status_detail=diag.status_detail or "",
                    total_episodes=diag.total_episodes,
                    local_episode_count=diag.local_episode_count,
                    recognized_episodes=list(diag.recognized_episodes or []),
                    missing_episodes=list(diag.missing_episodes or []),
                    duplicate_episodes=list(diag.duplicate_episodes or []),
                    season_finished=bool(diag.season_finished),
                    archive_target_path=diag.archive_target_path,
                    evidence=diag.evidence or {},
                    conflict=diag.conflict or {},
                    mapping=diag.mapping or {},
                )
                if tid:
                    await refresh_task_summary_fn(tid, db_w)
                await db_w.flush()
                verify_rec = await db_w.get(SeasonRecord, rec.id)
                if verify_rec is not None and verify_rec.status == diag.status:
                    act.status = "verified"
                    act.post_snapshot_json = json.dumps({"after_status": verify_rec.status}, ensure_ascii=False)
                    act.verified_at = datetime.now(timezone.utc)
                    summary["refreshed_seasons"] += 1
                    summary["actions_executed"].append({
                        "action_id": act.id,
                        "action_type": act.action_type,
                        "target_path": s_path,
                        "status": "verified",
                    })
                else:
                    act.status = "failed"
                    act.error_message = "刷新后回读状态不一致"
                await db_w.commit()

    # 2. 受控元数据安全补齐（§8.3 七重门禁）
    zone_scrape_allowed = (
        policy.allow_source_scrape if storage_zone == "source_root" else policy.allow_archive_scrape
    )
    if not zone_scrape_allowed or not report.scrape_candidates:
        return summary

    # 门禁 2：只有除纯缺配套（R-17/R-18/R-20）外零其他问题时才允许补齐
    pure_missing_codes = {"missing_root_nfo", "missing_root_poster", "missing_episode_nfo"}
    blocking_other = [f for f in report.findings if f.problem_code not in pure_missing_codes]
    if blocking_other:
        summary["blocked_reasons"].append("存在非缺配套问题（如缺集/结构/冲突/疑似小NFO），暂缓自动补齐")
        return summary

    # 门禁 3 & 4：必须配置 MP 且已验证路径映射与非覆盖能力
    if mp is None:
        summary["blocked_reasons"].append("MoviePilot 未配置，无法执行元数据补齐")
        return summary
    if not policy.mp_path_mapping_verified or not policy.mp_non_overwrite_verified:
        summary["blocked_reasons"].append("尚未完成 MP 路径映射验证与不覆盖既有资产确认，保持只读转工作台")
        return summary

    # 筛选按资产类别获授权的候选
    asset_flags = {
        "root_nfo": policy.allow_root_nfo_scrape,
        "root_poster": policy.allow_root_poster_scrape,
        "episode_nfo": policy.allow_episode_nfo_scrape,
    }
    eligible_cands = [c for c in report.scrape_candidates if asset_flags.get(c["asset_kind"], False)]
    if not eligible_cands:
        summary["blocked_reasons"].append("对应资产类别（剧根NFO/海报/单集NFO）未单独开启补齐授权")
        return summary

    # 逐项执行并做写前快照 + 写后只读复验（永不重复调用 MP）
    for cand in eligible_cands:
        dir_path = cand["dir_path"]
        target_path = cand["target_path"]
        mapped_mp_path = _map_cd2_to_mp_path(target_path, policy)
        if not mapped_mp_path:
            summary["blocked_reasons"].append(f"无法映射到已验证的 MP 路径: {target_path}")
            continue

        # 写前重读目录与剧根快照
        try:
            fresh_root = checked_listing(await cd2.list_files(report.show_path, force_refresh=True), report.show_path)
            if _entries_hash(fresh_root) != report.root_entries_hash:
                summary["blocked_reasons"].append("剧根成员已变化，中止补齐")
                break
            pre_entries = checked_listing(await cd2.list_files(dir_path, force_refresh=True), dir_path)
        except Exception:
            summary["blocked_reasons"].append(f"写前重读目录失败: {dir_path}")
            break

        pre_snap = _video_and_sidecar_snapshot(pre_entries)
        expected_files: list[str] = list(cand["expected_files"])
        act_type = f"mp_scrape_{cand['asset_kind']}"
        act_key = hashlib.sha256(
            f"{issue_id}|{act_type}|{target_path}|{pre_snap['hash']}".encode("utf-8")
        ).hexdigest()[:48]

        async with db_session_factory() as db_a:
            existing_act = await db_a.scalar(
                select(ExternalIssueAction).where(ExternalIssueAction.action_key == act_key)
            )
            if existing_act is not None:
                if existing_act.status in ("dispatching", "pending_verify", "uncertain"):
                    summary["has_unverified_write"] = True
                continue
            act = ExternalIssueAction(
                id=new_issue_action_id(),
                issue_id=issue_id,
                action_key=act_key,
                action_type=act_type,
                target_path=target_path,
                status="dispatching",
                expected_files_json=json.dumps(expected_files, ensure_ascii=False),
                pre_snapshot_json=json.dumps(pre_snap, ensure_ascii=False),
            )
            db_a.add(act)
            await db_a.commit()
            act_id = act.id

        # 仅调用 MP 一次；即使回包丢失或异常，仍进入只读复验而不重复调用 MP（T31）
        mp_receipt: dict[str, Any] = {}
        dispatch_err = ""
        try:
            res = await mp.scrape_media_path(
                mapped_mp_path,
                storage=policy.mp_storage,
                item_type=cand["item_type"],
            )
            mp_receipt = res if isinstance(res, dict) else {"raw_type": type(res).__name__}
        except Exception as exc:
            dispatch_err = f"{type(exc).__name__}"

        async with db_session_factory() as db_u:
            act_u = await db_u.get(ExternalIssueAction, act_id)
            if act_u is not None:
                act_u.status = "pending_verify"
                act_u.receipt_json = json.dumps(mp_receipt, ensure_ascii=False)
                if dispatch_err:
                    act_u.error_message = f"MP 回包异常 ({dispatch_err})，已转实盘只读复验"
                await db_u.commit()

        # 只读复验：按计划间隔仅重读目录，校验预期新文件到位且既有文件 0 变更
        verified_ok = False
        mutation_detected = False
        post_snap: dict[str, Any] = {}
        delays_to_use = verify_delays if verify_delays else (0.0,)
        pre_map = {it["name"].casefold(): it for it in pre_snap["files"]}
        expected_cf = {fn.casefold() for fn in expected_files}

        for idx, wait_s in enumerate(delays_to_use):
            if idx > 0 and wait_s > 0:
                await asyncio.sleep(wait_s)
            try:
                post_entries = checked_listing(await cd2.list_files(dir_path, force_refresh=True), dir_path)
            except Exception:
                continue
            post_snap = _video_and_sidecar_snapshot(post_entries)
            post_map = {it["name"].casefold(): it for it in post_snap["files"]}

            # 严查既有视频、字幕和已有配套是否出现任何非预期篡改或删除（T31）
            for orig_cf, orig_item in pre_map.items():
                cur_item = post_map.get(orig_cf)
                if cur_item is None:
                    mutation_detected = True
                    break
                if (
                    cur_item["size_state"] != orig_item["size_state"]
                    or cur_item["size"] != orig_item["size"]
                    or cur_item["modified"] != orig_item["modified"]
                    or (orig_item["id"] and cur_item["id"] and cur_item["id"] != orig_item["id"])
                ):
                    mutation_detected = True
                    break
            if mutation_detected:
                break

            # 检查预期缺失配套是否已全部真实出现且非零
            if cand["asset_kind"] == "root_poster":
                new_posters = [
                    it for cf, it in post_map.items()
                    if cf not in pre_map and _ROOT_POSTER_RE.match(it["name"])
                    and it["size_state"] == "known" and (it["size"] or 0) > 0
                ]
                all_expected_ready = bool(new_posters)
            else:
                all_expected_ready = all(
                    (it := post_map.get(cf)) is not None
                    and it["size_state"] == "known"
                    and (it["size"] or 0) > 0
                    for cf in expected_cf
                )
            if all_expected_ready:
                if cand["asset_kind"] == "episode_nfo":
                    # 复算 R-34：若补齐产物为空壳小 NFO (<1024B 且无缩略图)，不得判自动补齐成功
                    r34_suspect = False
                    for cf in expected_cf:
                        new_nfo = post_map.get(cf)
                        if new_nfo and (new_nfo["size"] or 0) < 1024:
                            nstem = posixpath.splitext(new_nfo["name"])[0]
                            has_thumb = any(
                                f"{nstem}-thumb{iext}".casefold() in post_map
                                for iext in SHOW_TREE_IMAGE_EXTS
                            )
                            if not has_thumb:
                                r34_suspect = True
                                break
                    if r34_suspect:
                        continue
                verified_ok = True
                break

        async with db_session_factory() as db_f:
            act_f = await db_f.get(ExternalIssueAction, act_id)
            if act_f is not None:
                act_f.post_snapshot_json = json.dumps(post_snap, ensure_ascii=False)
                if mutation_detected:
                    act_f.status = "uncertain"
                    act_f.error_message = "补齐后检测到既有视频或配套文件发生非预期变化，已停写并保留证据"
                elif verified_ok:
                    act_f.status = "verified"
                    act_f.verified_at = datetime.now(timezone.utc)
                else:
                    act_f.status = "failed"
                    act_f.error_message = "实盘复验未观察到预期缺失配套到位，未判成功"
                await db_f.commit()

        if mutation_detected:
            summary["unexpected_mutation"] = True
            summary["has_unverified_write"] = True
            report.findings.append(FindingDraft(
                scope_type="root" if cand["relative_path"] == "." else "season",
                season_number=None,
                relative_path=cand["relative_path"],
                target_path=dir_path,
                rule_code="R-31",
                problem_code="unexpected_asset_mutation",
                object_key=cand.get("object_key") or cand["relative_path"],
                evidence={"action_id": act_id, "detail": "补刮后既有视频或已有配套发生变化，已停写并转人工核查"},
            ))
            summary["actions_executed"].append({
                "action_id": act_id,
                "action_type": act_type,
                "target_path": target_path,
                "status": "uncertain",
            })
            break

        if verified_ok:
            summary["scraped_files"].extend(expected_files)
            summary["actions_executed"].append({
                "action_id": act_id,
                "action_type": act_type,
                "target_path": target_path,
                "status": "verified",
                "files": expected_files,
            })
            # 对应缺失明细标记为已验证解决
            for fd in report.findings:
                if (
                    fd.rule_code == cand["rule_code"]
                    and fd.relative_path == cand["relative_path"]
                    and (
                        cand["asset_kind"] != "episode_nfo"
                        or fd.object_key == cand.get("object_key")
                    )
                ):
                    fd.finding_status = "verified_resolved"
        else:
            summary["blocked_reasons"].append(f"复验未见预期文件到位: {', '.join(expected_files)}")
            summary["actions_executed"].append({
                "action_id": act_id,
                "action_type": act_type,
                "target_path": target_path,
                "status": "failed",
            })

    return summary


def build_show_tree_summary_payload(
    *,
    report: ShowTreeInspectionReport,
    policy: OpenIssuePolicy,
    action_summary: dict[str, Any],
    existing_findings_rows: list[ExternalIssueFinding] | None = None,
) -> dict[str, Any]:
    """生成持久化给内部工作台阅读的结构化整剧摘要（不泄露密钥或内部配置秘密）。"""
    findings = report.findings
    open_findings = [f for f in findings if f.finding_status in OPEN_FINDING_STATUSES]
    resolved_findings = [f for f in findings if f.finding_status in CLOSED_FINDING_STATUSES]
    uncovered = (report.coverage or {}).get("uncovered_branches") or []

    # 按目录/季分组组织展示
    grouped: dict[str, dict[str, Any]] = {}
    for sr in report.season_reports:
        rel = sr["relative_path"]
        grouped[rel] = {
            "relative_path": rel,
            "target_path": sr["target_path"],
            "season_number": sr["season_number"],
            "season_label": "特别篇 (S00)" if sr["season_number"] == 0 else f"第 {sr['season_number']} 季 (S{sr['season_number']:02d})",
            "status": sr["status"],
            "video_count": sr["video_count"],
            "missing_episodes": sr["missing_episodes"],
            "duplicate_episodes": sr["duplicate_episodes"],
            "missing_nfos": sr["missing_nfos"],
            "linked_source_path": sr.get("linked_source_path") or "",
            "linked_archive_path": sr.get("linked_archive_path") or "",
            "findings": [],
        }

    for f in findings:
        key = f.relative_path or "."
        if key not in grouped:
            label = "剧根目录" if key == "." else (
                f"辅助/花絮 ({key})" if f.scope_type == "aux" else f"子目录 ({key})"
            )
            grouped[key] = {
                "relative_path": key,
                "target_path": f.target_path,
                "season_number": f.season_number,
                "season_label": label,
                "status": "issues_found" if f.finding_status in OPEN_FINDING_STATUSES else "healthy",
                "video_count": None,
                "missing_episodes": [],
                "duplicate_episodes": [],
                "missing_nfos": [],
                "linked_source_path": report.linked_source_path if key == "." else "",
                "linked_archive_path": report.linked_archive_path if key == "." else "",
                "findings": [],
            }
        grouped[key]["findings"].append({
            "rule_code": f.rule_code,
            "cd2spect_code": f.cd2spect_code,
            "problem_code": f.problem_code,
            "label": SHOW_TREE_PROBLEM_LABELS.get(f.problem_code, f.problem_code),
            "object_key": f.object_key,
            "finding_status": f.finding_status,
            "detail": scrub_sensitive_text(str(f.evidence.get("detail") or "")),
            "evidence": f.evidence,
        })

    # 生成首屏简明中文结论
    cov = report.coverage or {}
    s_checked = int(cov.get("seasons_checked") or 0)
    s_disc = int(cov.get("seasons_discovered") or 0)
    parts: list[str] = [f"已核查剧根和 {s_checked}/{s_disc} 季。"]
    if uncovered:
        parts.append(f"另有 {len(uncovered)} 处分支未完成核查。")
    if open_findings:
        by_prob = Counter(f.problem_code for f in open_findings)
        highlights = [
            f"{SHOW_TREE_PROBLEM_LABELS.get(code, code)}（{cnt} 项）"
            for code, cnt in by_prob.most_common(4)
        ]
        parts.append("待处理：" + "；".join(highlights) + "。")
    elif not uncovered:
        parts.append("核查范围内未发现剩余异常。")

    # 推荐下一步低风险主操作提示（§10.2）
    open_codes = {f.problem_code for f in open_findings}
    if "metadata_unreadable" in open_codes or uncovered:
        next_action = "recheck"
    elif "duplicate_episode_versions" in open_codes:
        next_action = "compare_versions"
    elif open_findings:
        next_action = "inspect_files"
    else:
        next_action = "close"

    return {
        "mode": policy.mode,
        "rules_version": policy.rules_version,
        "read_only": policy.is_read_only,
        "coverage": cov,
        "root_entries_hash": report.root_entries_hash,
        "observed_directory_id": report.observed_directory_id,
        "observed_tmdb_id": report.observed_tmdb_id,
        "linked_source_path": report.linked_source_path,
        "linked_archive_path": report.linked_archive_path,
        "finding_counts": {
            "total": len(findings),
            "open": len(open_findings),
            "resolved": len(resolved_findings),
        },
        "season_groups": sorted(
            grouped.values(),
            key=lambda g: (
                0 if g["relative_path"] == "." else (1 if g["season_number"] is not None else 2),
                g["season_number"] if g["season_number"] is not None else 9999,
                g["relative_path"].casefold(),
            ),
        ),
        "remaining_text": "".join(parts),
        "action_receipts": list(action_summary.get("actions_executed") or []),
        "blocked_reasons": list(action_summary.get("blocked_reasons") or []),
        "has_unverified_write": bool(action_summary.get("has_unverified_write")),
        "last_inspected_at": report.inspected_at,
        "recommended_next_action": next_action,
    }


def build_external_show_tree_summary(
    *,
    report: ShowTreeInspectionReport,
    resolution_code: str,
    action_summary: dict[str, Any],
    admin_note: str = "",
) -> str:
    """生成对外展示的整剧结案摘要（明确覆盖范围、季数与边界，不含内部秘密）。"""
    cov = report.coverage or {}
    s_checked = int(cov.get("seasons_checked") or 0)
    s_disc = int(cov.get("seasons_discovered") or 0)
    sib_note = "" if cov.get("sibling_dup_checked") else "，未查同容器重复 ID"
    if resolution_code == "INVALID_TARGET":
        return scrub_sensitive_text(report.invalid_target_reason or "目标剧根目录无效或在网盘中不存在")
    if resolution_code == "EXECUTION_ERROR":
        return scrub_sensitive_text(report.fatal_read_error or "整剧目录核查失败，请核对服务状态后重试")
    if resolution_code == "AUTO_SCRAPED":
        scraped = action_summary.get("scraped_files") or []
        refreshed = int(action_summary.get("refreshed_seasons") or 0)
        extra = f"，同步刷新源端记录 {refreshed} 季" if refreshed else ""
        return (
            f"已核查整剧（剧根与 {s_checked}/{s_disc} 季），安全补齐并复验 {len(scraped)} 个缺失配套文件"
            f"{extra}，既有视频与资产保持一致"
        )
    if resolution_code == "AUTO_REFRESHED":
        refreshed = int(action_summary.get("refreshed_seasons") or 0)
        return f"已核查整剧（剧根与 {s_checked}/{s_disc} 季），刷新源端健康季记录 {refreshed} 季并回读一致"
    if resolution_code == "INTERNAL_HANDLED":
        base = f"已核查整剧（剧根与 {s_checked}/{s_disc} 季）并完成内部处置"
        return f"{base}：{scrub_sensitive_text(admin_note)}" if admin_note else base
    if resolution_code == "NO_ISSUE_FOUND":
        return f"已核查整剧（剧根与 {s_checked}/{s_disc} 季），核查范围内未发现异常{sib_note}"
    return scrub_sensitive_text(admin_note or f"已核查整剧（剧根与 {s_checked}/{s_disc} 季）")
