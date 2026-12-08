"""
MediaFlow 复核清理核心引擎
移植参考于 tv-workflow-win (tv-workflow-Python/lib/stages/review.py) 的工业级成熟算法：

1. 【版本模板与分组】提取 S01E{集} 占位符模板，归类统计每个版本的全集完整性；
2. 【完整版本优先】
   - 若存在多个完整版本：按 score_group（4K 3000分 > 1080p 2000分 > 720p 500分 + 平均体积）优选保留最高画质版本，清理淘汰其余劣质完整版和残缺散版；
   - 若存在单一完整版本：坚决保留该完整版本，严禁散集残版鸠占鹊巢，将其他零散不完整版本（如只有1~2集的残版）全部淘汰清理；
   - 若无单一完整版本：当且仅当所有集号齐全时才执行“混版拼齐”，按单集 rank_copy 优选各集最佳画质；若有缺集坚决不删；
3. 【梯级副本仲裁 rank_copy】分辨率规格 > 标准命名规整度（排除(1)、copy等副本标记） > 文件体积 > 修改时间；
4. 【安全门禁】0 字节损坏/传输中文件安全熔断；临时下载文件（.tmp/.download/!qb）暂缓清理；
5. 【伴生级联清理】淘汰某版本视频时，专属同名外挂字幕与单集刮削（.nfo/.jpg/-thumb.jpg）级联清理；全局元数据（poster/season/tvshow/fanart/banner）绝对保护；
6. 【删除后强制刷新】删除后调用 cd2.list_files(path, force_refresh=True) 刷新网盘底层。
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4

from app.core.episode_parser import (
    companion_matches_video,
    classify_content_unit,
    detect_segment_part,
    parse_episode,
)

REVIEW_RULES_VERSION = "v2.6.25"

# 视频与伴生正则
MEDIA_REGEX = re.compile(
    r"\.(?:mp4|mkv|avi|mov|m4v|ts|m2ts|wmv|flv|webm|mpg|mpeg|strm|rmvb|vob|iso)$",
    re.IGNORECASE,
)
SUBTITLE_REGEX = re.compile(
    r"\.(?:srt|ass|ssa|vtt|sub|idx|sup)$",
    re.IGNORECASE,
)
SCRAPE_REGEX = re.compile(
    r"\.(?:nfo|jpg|jpeg|png|webp|avif|bmp|gif|tbn)$",
    re.IGNORECASE,
)
SHARED_SCRAPE = re.compile(
    r"^(?:tvshow|season(?:\d+)?|movie|poster|fanart|folder|banner|logo|clearlogo|clearart|landscape|disc|season(?:\d+)?[-_.](?:poster|fanart|banner|landscape))$",
    re.IGNORECASE,
)
EXTRA_REGEX = re.compile(
    r"(?:^|[\s._\-\(\[])(?:日记|Diary|花活儿|Extra|花絮|彩蛋|纯享|采访|访谈|先行片|先导(?:片)?|超前(?:企划)?|预告|Preview|Behind[._\s-]the[._\s-]Scenes|Making[._\s-]of|SP\d*)(?:$|[\s._\-\)\]])",
    re.IGNORECASE,
)
SPECIAL_E00_REGEX = re.compile(
    r"(?:^|[^a-z0-9])[Ss]0*\d+[Ee]00(?!\d)|(?:^|[^a-z0-9])[Ee]00(?!\d)|(?:^|[^a-z0-9])SP0*1(?!\d)",
    re.IGNORECASE,
)
TMP_DOWNLOAD_REGEX = re.compile(r"\.(?:part|tmp|temp|download|downloading|crdownload|!qb|aria2|xltd)$", re.IGNORECASE)


_DUP_PAREN_RE = re.compile(r"[\(（]\s*(?!19\d\d|20\d\d)[1-9]\d{0,2}\s*[\)）]")
_DUP_WORD_RE = re.compile(
    r"(?:^|[\s._\-\(\[（])(?:副本|复本)(?:\s*\d{1,2})?(?:$|[\s._\-\)\]）])"
    r"|(?:^|[\s._\-\(\[])copy(?:\s*\d{1,2})?(?:$|[\s._\-\)\]])",
    re.IGNORECASE,
)
_DUP_TRAILING_NUM_RE = re.compile(r"(?:_|\s-\s)(?:1|2)$")

_NON_GROUP_TOKENS = {
    "1080p", "1080i", "2160p", "4k", "uhd", "720p", "480p", "576p", "fhd", "hd", "sd",
    "web", "dl", "webdl", "web-dl", "webrip", "bdrip", "bluray", "blu-ray", "remux",
    "hdtv", "dvd", "dvdrip", "brrip", "x264", "x265", "h264", "h265", "h.264", "h.265",
    "hevc", "avc", "av1", "vp9", "aac", "ac3", "eac3", "ddp", "dd", "dts", "dtshd",
    "truehd", "atmos", "flac", "opus", "mp3", "pcm", "lpcm", "hdr", "hdr10", "hdr10+",
    "dv", "dovi", "dolby", "vision", "sdr", "10bit", "8bit", "60fps", "30fps", "mkv",
    "mp4", "avi", "mov", "ts", "m2ts", "chs", "cht", "chi", "eng", "jpn", "sc", "tc",
    "gb", "big5", "bilingual", "dual", "multi", "sub", "subs", "raw", "raws", "uncensored",
    "extended", "proper", "repack", "internal", "nf", "amzn", "dsnp", "atvp", "baha", "b-global",
}


def has_duplicate_copy_marker(filename: str) -> bool:
    """判定文件名是否含明确副本后缀（排除 DDP5.1 / AAC2.0 / Atmos 7.1 等声道数字写法）。"""
    if not filename:
        return False
    stem = re.sub(r"\.[^./\\]+$", "", str(filename)).strip()
    if not stem:
        return False
    if _DUP_PAREN_RE.search(stem):
        return True
    if _DUP_WORD_RE.search(stem):
        return True
    if _DUP_TRAILING_NUM_RE.search(stem):
        return True
    return False


def extract_release_profile(filename: str, season_number: Optional[int] = None) -> Dict[str, Any]:
    """剥离季集号与单集标题，提取视频发行版本画像（分辨率/来源/编码/动态范围/发布组/容器）。"""
    f_name = str(filename or "").strip()
    m_ext = re.search(r"\.[^./\\]+$", f_name)
    ext = m_ext.group(0).lower() if m_ext else ""
    stem = f_name[:-len(ext)] if ext else f_name
    clean_stem = _DUP_PAREN_RE.sub("", stem)
    clean_stem = _DUP_WORD_RE.sub(" ", clean_stem).strip()

    # 1. 分辨率
    resolution = ""
    if re.search(r"(?:^|[^a-z0-9])(?:2160p|4k|uhd)(?:$|[^a-z0-9])", clean_stem, re.I):
        resolution = "2160p"
    elif re.search(r"(?:^|[^a-z0-9])(?:1080p|1080i|fhd)(?:$|[^a-z0-9])", clean_stem, re.I):
        resolution = "1080p"
    elif re.search(r"(?:^|[^a-z0-9])(?:720p|hd(?![a-z0-9]))(?:$|[^a-z0-9])", clean_stem, re.I):
        resolution = "720p"
    elif re.search(r"(?:^|[^a-z0-9])(?:480p|576p|sd)(?:$|[^a-z0-9])", clean_stem, re.I):
        resolution = "sd"

    # 2. 来源
    source = ""
    if re.search(r"(?:^|[^a-z0-9])remux(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "remux"
    elif re.search(r"(?:^|[^a-z0-9])bdrip(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "bdrip"
    elif re.search(r"(?:^|[^a-z0-9])blu[-.\s]?ray(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "bluray"
    elif re.search(r"(?:^|[^a-z0-9])web[-.\s]?dl(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "web-dl"
    elif re.search(r"(?:^|[^a-z0-9])web[-.\s]?rip(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "webrip"
    elif re.search(r"(?:^|[^a-z0-9])hdtv(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "hdtv"
    elif re.search(r"(?:^|[^a-z0-9])dvd(?:rip)?(?:$|[^a-z0-9])", clean_stem, re.I):
        source = "dvd"

    # 3. 视频编码
    codec = ""
    if re.search(r"(?:^|[^a-z0-9])(?:hevc|h\.?265|x265)(?:$|[^a-z0-9])", clean_stem, re.I):
        codec = "hevc"
    elif re.search(r"(?:^|[^a-z0-9])(?:avc|h\.?264|x264)(?:$|[^a-z0-9])", clean_stem, re.I):
        codec = "avc"
    elif re.search(r"(?:^|[^a-z0-9])av1(?:$|[^a-z0-9])", clean_stem, re.I):
        codec = "av1"
    elif re.search(r"(?:^|[^a-z0-9])vp9(?:$|[^a-z0-9])", clean_stem, re.I):
        codec = "vp9"

    # 4. 动态范围
    dynamic_range = ""
    if re.search(r"(?:^|[^a-z0-9])(?:dv|dovi|dolby[.\s_-]?vision)(?:$|[^a-z0-9])", clean_stem, re.I):
        dynamic_range = "dv"
    elif re.search(r"(?:^|[^a-z0-9])hdr10\+", clean_stem, re.I):
        dynamic_range = "hdr10+"
    elif re.search(r"(?:^|[^a-z0-9])hdr(?:10)?(?:$|[^a-z0-9])", clean_stem, re.I):
        dynamic_range = "hdr"

    # 5. 语言/字幕标签
    lang_tags: List[str] = []
    for tag, pat in (
        ("CHS", r"(?:^|[^a-z0-9])(?:chs|sc|gb|简中|简日|简体)(?:$|[^a-z0-9])"),
        ("CHT", r"(?:^|[^a-z0-9])(?:cht|tc|big5|繁中|繁日|繁体)(?:$|[^a-z0-9])"),
        ("Bilingual", r"(?:双语|中英|中日|bilingual)"),
    ):
        if re.search(pat, clean_stem, re.I):
            lang_tags.append(tag)

    # 6. 发布组 / 字幕组标签（剥离季集号段后识别）
    release_group = ""
    release_group_display = ""

    def _is_valid_group_token(tok: str) -> bool:
        t = tok.strip()
        if not t or len(t) < 2 or len(t) > 32:
            return False
        tl = t.lower()
        if tl in _NON_GROUP_TOKENS:
            return False
        if re.fullmatch(r"\d+(?:\.\d+)?", tl):
            return False
        if re.fullmatch(r"s\d{1,3}e\d{1,4}(?:-e?\d{1,4})?", tl):
            return False
        if re.search(r"tmdbid|imdbid", tl):
            return False
        # 排除纯复合技术块如 x265.FLAC / 1080p.WEB-DL
        parts = [p for p in re.split(r"[\s._+&-]+", tl) if p]
        if parts and all((p in _NON_GROUP_TOKENS or re.fullmatch(r"\d+(?:\.\d+)?(?:ch|bit|fps|p|k)?", p)) for p in parts):
            return False
        return True

    # 6A. 末尾连字符发布组：...-ADWeb / ... - SubA / ...-HDSWeb
    m_dash = re.search(r"(?:-|\s-\s)([A-Za-z][A-Za-z0-9@_.]{1,28})$", clean_stem)
    if m_dash and _is_valid_group_token(m_dash.group(1)):
        release_group_display = m_dash.group(1).strip()
        release_group = release_group_display.lower()

    # 6B. 方括号/中文书名方括号字幕组：[LoliHouse] / 【幻樱字幕组】 / [SubA]
    if not release_group:
        for m_br in re.finditer(r"[\[\【]([^\]\】]{2,32})[\]\】]", clean_stem):
            cand = m_br.group(1).strip()
            if _is_valid_group_token(cand) and not re.search(r"[Ss]\d{1,2}[Ee]\d+", cand):
                release_group_display = cand
                release_group = cand.lower()
                break

    # 6C. 点分发行风格中位于集号之后的纯英文发布组词（如 Show.S01E01.GroupA.mkv）
    if not release_group:
        after_ep = re.split(r"[Ss]\d{1,3}[Ee]\d{1,4}(?:-[Ee]?\d{1,4})?", clean_stem, maxsplit=1)
        tail_seg = after_ep[1] if len(after_ep) > 1 else ""
        if tail_seg and not re.search(r"[\u4e00-\u9fff]", tail_seg):
            for tok in reversed([p for p in re.split(r"[\s._\-]+", tail_seg) if p]):
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,24}", tok) and _is_valid_group_token(tok):
                    release_group_display = tok
                    release_group = tok.lower()
                    break

    spec_parts = [p for p in (resolution, source, codec, dynamic_range) if p]
    spec_key = "|".join([resolution, source, codec, dynamic_range, ext]) if spec_parts else ""
    has_profile_signal = bool(spec_parts or release_group)
    exact_key = "|".join([release_group, resolution, source, codec, dynamic_range, ext]) if has_profile_signal else ""

    source_display_map = {
        "remux": "REMUX", "bluray": "BluRay", "bdrip": "BDRip",
        "web-dl": "WEB-DL", "webrip": "WEBRip", "hdtv": "HDTV", "dvd": "DVD",
    }
    codec_display_map = {"hevc": "HEVC", "avc": "AVC", "av1": "AV1", "vp9": "VP9"}
    dr_display_map = {"dv": "DV", "hdr10+": "HDR10+", "hdr": "HDR"}
    summary_parts = [
        resolution,
        source_display_map.get(source, source),
        codec_display_map.get(codec, codec),
        dr_display_map.get(dynamic_range, dynamic_range),
        release_group_display,
    ]
    profile_summary = " · ".join(p for p in summary_parts if p) or (ext.lstrip(".").upper() if ext else "默认版本")

    return {
        "resolution": resolution,
        "source": source,
        "codec": codec,
        "dynamic_range": dynamic_range,
        "release_group": release_group,
        "release_group_display": release_group_display,
        "ext": ext,
        "language_tags": tuple(lang_tags),
        "spec_key": spec_key,
        "exact_key": exact_key,
        "has_profile_signal": has_profile_signal,
        "spec_signal_count": len(spec_parts),
        "profile_summary": profile_summary,
    }


def rank_copy(f: Dict[str, Any]) -> Tuple[int, int, int, int, str]:
    """同内容等价组重复副本梯级打分（分辨率规格 > 标准命名规整度 > 文件体积 > 编码偏好 > 修改时间戳）。"""
    f_name = f.get("name", "")
    size = int(f.get("size") or 0)
    # 规整命名优先（避免带 (1)、copy、副本 等拷贝后缀，绝不误伤 DDP5.1 / AAC2.0 / 7.1 音轨）
    clean_score = 0 if has_duplicate_copy_marker(f_name) else 1

    # 画质规格偏好
    res_score = 0
    if re.search(r"2160p|4k|uhd", f_name, re.I):
        res_score = 3
    elif re.search(r"1080p|1080i|fhd", f_name, re.I):
        res_score = 2
    elif re.search(r"720p|hd(?![a-z0-9])", f_name, re.I):
        res_score = 1

    # 编码偏好（同体积/同分辨率平局决胜：HEVC/H.265 > H.264/AVC）
    codec_score = 0
    if re.search(r"HEVC|H\.?265|x265", f_name, re.I):
        codec_score = 2
    elif re.search(r"H\.?264|x264|AVC", f_name, re.I):
        codec_score = 1

    mod_str = str(f.get("modified") or "")
    return (res_score, clean_score, size, codec_score, mod_str)


def _strip_cd2_dup_suffix(path: str) -> str:
    """剥离 CloudDrive2/网盘同名冲突自动附加的 (N) 后缀，用于识别纯展示序号交换。"""
    parent, name = posixpath.split(str(path or ""))
    clean_name = re.sub(r"\(\d+\)(?=\.[^./\\]+$|$)", "", name)
    return posixpath.join(parent, clean_name) if parent else clean_name


def build_file_fingerprints(files: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """构建文件稳定指纹映射（路径 -> 大小/修改时间/文件ID），用于执行前局部复核防扩大删除范围 (G24)。"""
    fps: Dict[str, Dict[str, Any]] = {}
    for f in files or []:
        if f.get("isDirectory"):
            continue
        p = str(f.get("path") or f.get("name") or "")
        if not p:
            continue
        fps[p] = {
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or ""),
            "size": int(f.get("size") or 0),
            "modified": str(f.get("modified") or ""),
        }
    return fps


def compare_plan_fingerprints(
    plan_fingerprints: Dict[str, Dict[str, Any]],
    current_files: List[Dict[str, Any]],
    planned_delete_paths: Set[str],
) -> Dict[str, Any]:
    """执行前局部复核文件变化（G24）：检测新增/变化文件是否会导致删除范围扩大或预览失效。

    兼容 CloudDrive2 对 115 同名文件动态分配 `(1)` 后缀时发生的顺序交换：
    若同一基础文件名簇内文件数量不变且 `(id, size, modified)`（或无 id 时的 `(size, modified)` 多重集）完全一致，
    说明物理文件未发生任何增删改，不触发误报重预览。
    """
    from collections import Counter

    curr_fps = build_file_fingerprints(current_files)

    plan_groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for p, meta in (plan_fingerprints or {}).items():
        plan_groups.setdefault(_strip_cd2_dup_suffix(p), []).append((p, meta))

    curr_groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for p, meta in curr_fps.items():
        curr_groups.setdefault(_strip_cd2_dup_suffix(p), []).append((p, meta))

    stable_swapped_paths: Set[str] = set()
    for base_key in set(plan_groups) & set(curr_groups):
        pg = plan_groups[base_key]
        cg = curr_groups[base_key]
        if len(pg) <= 1 or len(pg) != len(cg):
            continue
        p_ids = [str(m.get("id") or "") for _, m in pg]
        c_ids = [str(m.get("id") or "") for _, m in cg]
        matched = False
        if all(p_ids) and all(c_ids):
            p_by_id = {str(m.get("id")): (int(m.get("size") or 0), str(m.get("modified") or "")) for _, m in pg}
            c_by_id = {str(m.get("id")): (int(m.get("size") or 0), str(m.get("modified") or "")) for _, m in cg}
            matched = p_by_id == c_by_id
        else:
            p_multi = Counter((int(m.get("size") or 0), str(m.get("modified") or "")) for _, m in pg)
            c_multi = Counter((int(m.get("size") or 0), str(m.get("modified") or "")) for _, m in cg)
            matched = p_multi == c_multi
        if matched:
            stable_swapped_paths.update(p for p, _ in pg)
            stable_swapped_paths.update(p for p, _ in cg)

    added = sorted(p for p in (set(curr_fps) - set(plan_fingerprints)) if p not in stable_swapped_paths)
    removed = sorted(p for p in (set(plan_fingerprints) - set(curr_fps)) if p not in stable_swapped_paths)
    modified = sorted(
        p for p in (set(curr_fps) & set(plan_fingerprints))
        if p not in stable_swapped_paths
        and (
            curr_fps[p]["size"] != plan_fingerprints[p]["size"]
            or (curr_fps[p]["id"] and plan_fingerprints[p].get("id") and curr_fps[p]["id"] != plan_fingerprints[p]["id"])
            or (curr_fps[p]["modified"] and plan_fingerprints[p]["modified"] and curr_fps[p]["modified"] != plan_fingerprints[p]["modified"])
        )
    )
    modified_details = {
        p: [field for field in ("size", "id", "modified")
            if curr_fps[p].get(field) != plan_fingerprints[p].get(field)
            and (field == "size" or (curr_fps[p].get(field) and plan_fingerprints[p].get(field)))]
        for p in modified
    }
    # 仅新增视频或修改了关键视频/待删文件才触发重新预览
    added_videos = [p for p in added if MEDIA_REGEX.search(curr_fps[p]["name"])]
    modified_videos = [p for p in modified if MEDIA_REGEX.search(curr_fps[p]["name"])]
    missing_delete_targets = [p for p in removed if p in planned_delete_paths]
    changed_delete_targets = [p for p in added + modified if p in planned_delete_paths]
    needs_repreview = bool(added_videos or modified_videos or changed_delete_targets)
    return {
        "changed": bool(added or removed or modified),
        "needs_repreview": needs_repreview,
        "added_files": added,
        "added_videos": added_videos,
        "removed_files": removed,
        "modified_files": modified,
        "modified_details": modified_details,
        "modified_videos": modified_videos,
        "missing_delete_targets": missing_delete_targets,
        "changed_delete_targets": changed_delete_targets,
    }


def score_group(g: Dict[str, Any]) -> float:
    """计算完整版本的综合画质得分，用于多完整版本优选"""
    files = g.get("files") or []
    if not files:
        return 0.0
    total_size = sum(int(f.get("size") or 0) for f in files)
    avg_size_mb = (total_size / len(files)) / (1024 * 1024)
    res_score = 0.0
    k = str(g.get("key") or "").lower()
    if re.search(r"2160p|4k|uhd", k):
        res_score = 3000.0
    elif re.search(r"1080p|1080i|fhd", k):
        res_score = 2000.0
    elif re.search(r"720p|hd(?![a-z0-9])", k):
        res_score = 500.0
    return res_score + avg_size_mb


def episode_from_any_name(filename: str, season: Optional[int] = None) -> Optional[int]:
    """从任意文件名（包括视频、图片、nfo等）提取集号。"""
    if not filename:
        return None
    name = re.sub(r"\.[^.]+$", "", filename)
    if season is not None:
        se_pattern = re.compile(rf"(?:^|[^a-z0-9])S0*{season}\s*E(\d{{1,4}})(?!\d)", re.IGNORECASE)
        m = se_pattern.search(name)
        if m:
            return int(m.group(1))
    m = re.search(r"(?:^|[^a-z0-9])S\d{1,4}\s*E(\d{1,4})(?!\d)", name, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*(\d{1,4})\s*[集话話期]", name)
    if m:
        return int(m.group(1))
    return None


def episodes_from_name(filename: str, season: Optional[int] = None) -> List[int]:
    """从文件名中提取所有集号（支持范围集如 S01E01-E02、EP01-03、第01-02集 等多集格式）。"""
    if not filename or not MEDIA_REGEX.search(filename):
        return []

    name = re.sub(r"\.[^.]+$", "", filename)

    # 1. 优先提取明确的季集号与分集编号
    extracted: List[int] = []
    if season is not None:
        se_pattern = re.compile(rf"(?:^|[^a-z0-9])S0*{season}\s*E(\d{{1,4}})(?:-[Ee]?(\d{{1,4}}))?(?!\d)", re.IGNORECASE)
        m = se_pattern.search(name)
        if m:
            s_ep = int(m.group(1))
            e_ep = int(m.group(2)) if m.group(2) else s_ep
            extracted = list(range(s_ep, e_ep + 1))

    if not extracted:
        m = re.search(r"(?:^|[^a-z0-9])S\d{1,4}\s*E(\d{1,4})(?:-[Ee]?(\d{1,4}))?(?!\d)", name, re.IGNORECASE)
        if m:
            s_ep = int(m.group(1))
            e_ep = int(m.group(2)) if m.group(2) else s_ep
            extracted = list(range(s_ep, e_ep + 1))

    if not extracted:
        m = re.search(r"第\s*(\d{1,4})(?:\s*[-~至到]\s*(\d{1,4}))?\s*[集话話回章]", name)
        if m:
            s_ep = int(m.group(1))
            e_ep = int(m.group(2)) if m.group(2) else s_ep
            extracted = list(range(s_ep, e_ep + 1))

    if not extracted:
        m = re.search(r"(?:^|[\s._\-[\]])(?:EP|E)\s*(\d{1,4})(?:-[Ee]?[Pp]?(\d{1,4}))?(?!\d)", name, re.IGNORECASE)
        if m:
            s_ep = int(m.group(1))
            e_ep = int(m.group(2)) if m.group(2) else s_ep
            extracted = list(range(s_ep, e_ep + 1))

    if not extracted:
        m = re.search(r"[\s._-](\d{2,4})(?:v\d+)?[\s._\-\]]", name)
        if m:
            ep_val = int(m.group(1))
            if 0 < ep_val < 1000:
                extracted = [ep_val]

    # 2. 特典文件安全识别：严格词边界，严防误伤 CMCTV、CMCT、PreviewX 等发布组标签
    # 且若文件名已携带标准 SxxExx 明确正片集号（>=1），具有绝对正片优先级，禁止视作纯特典抛弃
    has_explicit_episode = bool(extracted and any(e > 0 for e in extracted) and re.search(r"[Ss]\d{1,2}[Ee]\d+", name))
    if not has_explicit_episode:
        is_pure_special = bool(re.search(
            r"(?:^|[\s._\-[\]])(?:NCOP|NCED|PV|CM|Menu|Creditless|Textless|CleanOP|CleanED)\d*(?:$|[\s._\-[\]])",
            name,
            re.IGNORECASE,
        ))
        if is_pure_special:
            return []

    return extracted


def episode_from_name(filename: str, season: Optional[int] = None) -> Optional[int]:
    """单集兼容接口。"""
    eps = episodes_from_name(filename, season)
    return eps[0] if eps else None


def format_missing_episodes_text(missing_eps: List[int]) -> str:
    """人性化格式化缺失集数，避免 '缺 14 集' 被误读为缺失 14 集数量。"""
    if not missing_eps:
        return ""
    if len(missing_eps) == 1:
        return f"缺失第 {missing_eps[0]} 集"
    elif len(missing_eps) <= 5:
        eps_str = "、".join(str(e) for e in missing_eps)
        return f"缺失第 {eps_str} 集 (共 {len(missing_eps)} 集)"
    else:
        sample_str = "、".join(str(e) for e in missing_eps[:3])
        return f"缺失第 {sample_str} 等共 {len(missing_eps)} 集"


def _make_decision_group_id(
    eps: List[int],
    seg_part: Optional[str],
    content_kind: str,
    edit_version: str,
) -> str:
    ep_str = ",".join(str(e) for e in sorted(set(eps))) if eps else "none"
    return f"ep:{ep_str}|seg:{seg_part or 'none'}|kind:{content_kind or 'regular'}|ver:{edit_version or 'standard'}"


def _normalize_manual_keep_overrides(
    raw: Optional[Dict[str, List[str]]],
) -> Dict[str, List[str]]:
    if not raw or not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for k, vals in raw.items():
        gk = str(k or "").strip()
        if not gk:
            continue
        if isinstance(vals, (list, tuple, set)):
            cleaned = [str(v).strip() for v in vals if str(v or "").strip()]
        elif isinstance(vals, str) and vals.strip():
            cleaned = [vals.strip()]
        else:
            cleaned = []
        out[gk] = cleaned
    return out


def generate_review_clean_plan(
    files: List[Dict[str, Any]],
    season_number: int,
    total_episodes: int,
    force_clean: bool = False,
    active_download_paths: Optional[Set[str]] = None,
    verified_deleted_video_names: Optional[Set[str]] = None,
    strategy: str = "consistency_first",
    manual_keep_overrides: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """
    v2.6.25 统一内容等价组复核清理计划生成器（预览与执行共用同一计划与证据版本）。

    核心约束：
    1. 统一内容单元：(集号元组, 分段, 内容类别, 剪辑版本)。
       - 普通版与加长版（edit_version="extended"）绝不互相淘汰 (G04)；
       - 正片与 Vlog/加更/纯享/先导/彩蛋等衍生内容（content_kind != "regular"）绝不互相淘汰 (G03)；
       - 上/中/下段与整期版（segment_part）在无完整包含证据前绝不互相淘汰，且单个分段/子目录不阻塞其他已证实重复副本的清理 (G05)；
    2. 双策略优选（默认 consistency_first 与他集一致优先，可切换 quality_first 最高画质优先），仅在同内容等价组内进行；
    3. 支持 manual_keep_overrides 按等价组手工指定保留项，强制每组至少保留 1 个有效视频，伴生刮削随人工选择重算；
    4. 临时下载中或活动下载路径依赖的组仅局部延后，不阻塞其他已稳定副本 (G02)；
    5. 保留列表覆盖目录内全部保留视频（含超出总集数的集号，标注超范围另行处置）；
    6. 最终单调性校验按内容等价键校验，且产出 plan_id、rules_version、file_fingerprints 及 all_distinct_retained (G24, G26)。
    """
    from collections import Counter
    import hashlib

    norm_strategy = "quality_first" if str(strategy or "").strip().lower() == "quality_first" else "consistency_first"
    norm_overrides = _normalize_manual_keep_overrides(manual_keep_overrides)
    override_sig = json.dumps(
        {k: sorted(v) for k, v in sorted(norm_overrides.items())},
        ensure_ascii=False,
        separators=(",", ":"),
    ) if norm_overrides else ""

    file_fingerprints = build_file_fingerprints(files)
    fp_sig = "|".join(
        f"{k}:{v.get('size', 0)}:{v.get('modified', '')}"
        for k, v in sorted(file_fingerprints.items())
    )
    plan_hash = hashlib.sha1(
        f"{REVIEW_RULES_VERSION}:{norm_strategy}:{override_sig}:{season_number}:{total_episodes}:{fp_sig}".encode("utf-8")
    ).hexdigest()[:12]
    plan_id = f"plan_clean_{plan_hash}"
    active_paths_norm = {
        str(p).strip().rstrip("/").lower()
        for p in (active_download_paths or set())
        if p
    }

    from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp

    preserved_subdirs = [f for f in files if f.get("isDirectory") and not f.get("verified_auxiliary_only")]
    tmp_files = [
        f for f in files
        if not f.get("isDirectory")
        and TMP_DOWNLOAD_REGEX.search(f.get("name", ""))
        and not is_ignorable_junk_or_scrape_temp(f.get("name", ""))
    ]
    videos = [f for f in files if not f.get("isDirectory") and MEDIA_REGEX.search(f.get("name", ""))]

    # 1. 安全门禁：0 字节视频安全熔断
    zero_byte = [f for f in videos if int(f.get("size") or 0) <= 0]
    if zero_byte:
        names = "、".join(f.get("name", "") for f in zero_byte[:2])
        return {
            "plan_id": plan_id,
            "rules_version": REVIEW_RULES_VERSION,
            "strategy": norm_strategy,
            "season_consensus_summary": "",
            "decision_groups": [],
            "manual_override_groups": [],
            "manual_kept_all": False,
            "file_fingerprints": file_fingerprints,
            "can_clean": False,
            "reason": f"发现 {len(zero_byte)} 个 0 字节损坏视频 ({names})，熔断保护",
            "version_note": "发现损坏视频，熔断保护",
            "status": "skip",
            "to_keep": [],
            "to_delete": [],
            "deferred_files": [],
            "preserved_subdirs": [d.get("name", "") for d in preserved_subdirs],
            "unparsed_videos": [],
            "all_distinct_retained": False,
            "distinct_retention_note": "",
        }

    # 识别活动下载/临时文件影响的集号，仅延后相关集，不盲目整季熔断（若无其他可清副本则提示等待完成）
    tmp_affected_eps: Set[int] = set()
    deferred_files: List[Dict[str, Any]] = []
    for tf in tmp_files:
        t_ep = episode_from_any_name(tf.get("name", ""), season_number)
        if t_ep is not None:
            tmp_affected_eps.add(t_ep)
        deferred_files.append({
            "name": tf.get("name", ""),
            "path": tf.get("path", ""),
            "reason": "临时下载写入中，已局部延后",
        })

    # 2. 统一内容单元分类解析
    regular_standard_parsed: List[Dict[str, Any]] = []
    other_content_groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    unparsed_videos: List[Dict[str, Any]] = []
    raw_ep_counter: Counter[int] = Counter()

    for f in videos:
        f_name = f.get("name", "")
        f_path = f.get("path") or ""
        f_path_norm = str(f_path).strip().rstrip("/").lower()

        unit = classify_content_unit(f_name, season_number=season_number, filepath=f_path, file_size=int(f.get("size") or 0))
        eps = unit["episode_numbers"] or episodes_from_name(f_name, season_number)
        seg_part = unit["segment_part"]
        c_kind = unit["content_kind"]
        e_ver = unit["edit_version"]
        c_label = unit["content_label"]

        # 兼容 EXTRA_REGEX（仅当未识别为正片加长版等明确剪辑版本时）
        if c_kind == "regular" and e_ver == "standard" and EXTRA_REGEX.search(f_name):
            c_kind = "special"
            c_label = "衍生花絮/特别篇"

        # E00 先导特辑保护
        if eps and ((eps == [0] or (len(eps) == 1 and eps[0] == 0)) or (bool(SPECIAL_E00_REGEX.search(f_name)) and not any(e > 0 for e in eps))):
            c_kind = "pilot"
            c_label = "先导/特辑(E00)"

        # 检查是否受活动下载路径依赖或临时下载文件影响（仅局部延后）
        is_active_dep = bool(
            (f_path_norm and any(f_path_norm == ap or ap in f_path_norm or f_path_norm in ap for ap in active_paths_norm))
            or (eps and any(ep in tmp_affected_eps for ep in eps))
        )
        if is_active_dep:
            deferred_files.append({
                "name": f_name,
                "path": f_path,
                "episodes": eps,
                "content_label": c_label,
                "reason": "关联活动下载/写入路径，已局部延后不清理",
            })
            # 延后文件记入保留，防止被当成孤儿误删伴生
            unparsed_videos.append({
                "episode": eps[0] if eps else None,
                "episodes": eps,
                "key": "deferred_active",
                "name": f_name,
                "path": f_path,
                "modified": f.get("modified"),
                "size": f.get("size", 0),
                "content_kind": c_kind,
                "edit_version": e_ver,
                "segment_part": seg_part,
                "content_label": c_label,
                "content_unit_key": (tuple(eps), seg_part, c_kind, e_ver),
                "reason": "活动下载写入中，保留暂缓清理",
            })
            continue

        if not eps and c_kind == "regular":
            # 无法解析集号的视频：安全保留，绝不删其伴生 NFO/图片
            unparsed_videos.append({
                "episode": None,
                "episodes": [],
                "key": "unparsed",
                "name": f_name,
                "path": f_path,
                "modified": f.get("modified"),
                "size": f.get("size", 0),
                "content_kind": "unknown",
                "edit_version": e_ver,
                "segment_part": seg_part,
                "content_label": "未识别视频(安全保留)",
                "content_unit_key": ("unparsed", f_path or f_name),
                "reason": "未识别内容单元，安全保留",
            })
            continue

        for e_num in eps:
            if isinstance(e_num, int) and e_num > 0:
                raw_ep_counter[e_num] += 1

        stem = re.sub(r"\.[^.]+$", "", f_name)
        se_re = re.compile(rf"S0*{season_number}\s*E\d+(?:-[Ee]?\d+)?", re.IGNORECASE)
        template = se_re.sub(f"S{season_number}E{{集}}", stem)
        if template == stem:
            template = re.sub(r"第\s*\d+(?:\s*[-~至到]\s*\d+)?\s*集", "第{集}集", template)
        m_ext = re.search(r"\.[^.]+$", f_name)
        ext = m_ext.group(0) if m_ext else ""
        key = re.sub(r"\s+", " ", template).strip().lower() + ext

        content_unit_key = (tuple(eps), seg_part, c_kind, e_ver)
        rel_profile = extract_release_profile(f_name, season_number=season_number)
        group_id_for_item = _make_decision_group_id(eps, seg_part, c_kind, e_ver)
        item_dict = {
            "file_id": str(f.get("id") or ""),
            "episode": eps[0] if eps else None,
            "episodes": eps,
            "key": key,
            "name": f_name,
            "path": f_path,
            "modified": f.get("modified"),
            "size": int(f.get("size") or 0),
            "content_kind": c_kind,
            "edit_version": e_ver,
            "segment_part": seg_part,
            "content_label": c_label,
            "content_unit_key": content_unit_key,
            "group_id": group_id_for_item,
            "profile": rel_profile,
            "profile_summary": rel_profile["profile_summary"],
        }

        if c_kind == "regular" and e_ver == "standard" and seg_part is None and eps and all(e > 0 for e in eps):
            regular_standard_parsed.append(item_dict)
        else:
            # 非普通正片整期流（加长版、Vlog、加更、纯享、先导、上下段等）：严格按独立内容等价键分组
            group_key = (tuple(eps), seg_part, c_kind, e_ver) if eps else ("non_ep", c_kind, e_ver, seg_part, re.sub(r"[\s._-]+", " ", stem).strip().lower())
            other_content_groups.setdefault(group_key, []).append(item_dict)

    all_found_eps: Set[int] = set()
    for p in regular_standard_parsed:
        all_found_eps.update(p.get("episodes", []))
    for grp_items in other_content_groups.values():
        for p in grp_items:
            if p.get("content_kind") == "regular":
                all_found_eps.update(e for e in (p.get("episodes") or []) if e > 0)
    found_episodes = sorted(all_found_eps)
    expected_range = list(range(1, max(int(total_episodes or 0), 0) + 1))
    expected_set = set(expected_range)

    to_keep: List[Dict[str, Any]] = []
    to_delete: List[Dict[str, Any]] = []
    version_notes: List[str] = []

    # 3. 计算全季多数版本基准（以仅存在单版本的锚点集为主，严格要求占优，避免随机混版误导）
    ep_to_std_items: Dict[int, List[Dict[str, Any]]] = {}
    for p in regular_standard_parsed:
        for e_num in p.get("episodes", []):
            ep_to_std_items.setdefault(e_num, []).append(p)

    anchor_eps: Set[int] = {ep for ep, items in ep_to_std_items.items() if len(items) == 1}
    total_std_eps_count = len(ep_to_std_items)

    exact_anchor_eps: Dict[str, Set[int]] = {}
    exact_total_eps: Dict[str, Set[int]] = {}
    group_anchor_eps: Dict[str, Set[int]] = {}
    group_total_eps: Dict[str, Set[int]] = {}
    spec_anchor_eps: Dict[str, Set[int]] = {}
    spec_total_eps: Dict[str, Set[int]] = {}
    res_anchor_eps: Dict[str, Set[int]] = {}
    res_total_eps: Dict[str, Set[int]] = {}
    profile_summary_by_exact: Dict[str, str] = {}
    profile_summary_by_spec: Dict[str, str] = {}
    group_display_by_key: Dict[str, str] = {}

    for ep, items in ep_to_std_items.items():
        is_anchor = ep in anchor_eps
        for it in items:
            prof = it["profile"]
            ek = prof["exact_key"]
            gk = prof["release_group"]
            sk = prof["spec_key"]
            rk = prof["resolution"]
            if ek:
                exact_total_eps.setdefault(ek, set()).add(ep)
                profile_summary_by_exact.setdefault(ek, prof["profile_summary"])
                if is_anchor:
                    exact_anchor_eps.setdefault(ek, set()).add(ep)
            if gk:
                group_total_eps.setdefault(gk, set()).add(ep)
                group_display_by_key.setdefault(gk, prof["release_group_display"] or gk)
                if is_anchor:
                    group_anchor_eps.setdefault(gk, set()).add(ep)
            if sk:
                spec_total_eps.setdefault(sk, set()).add(ep)
                profile_summary_by_spec.setdefault(sk, prof["profile_summary"])
                if is_anchor:
                    spec_anchor_eps.setdefault(sk, set()).add(ep)
            if rk:
                res_total_eps.setdefault(rk, set()).add(ep)
                if is_anchor:
                    res_anchor_eps.setdefault(rk, set()).add(ep)

    def _pick_dominant(anchor_map: Dict[str, Set[int]], total_map: Dict[str, Set[int]]) -> Tuple[str, int, int]:
        """仅当存在明确多数（占锚点集 >= 50%，且锚点 >= 2 或唯一锚点全匹配）时确立全季基准。"""
        if not anchor_eps:
            return "", 0, 0
        scored = [
            (len(eps_set), len(total_map.get(k, set())), k)
            for k, eps_set in anchor_map.items()
            if k and eps_set
        ]
        if not scored:
            return "", 0, 0
        scored.sort(reverse=True)
        top_anchor, top_total, top_key = scored[0]
        if len(scored) > 1 and scored[1][0] == top_anchor:
            # 平局无明确多数基准
            return "", 0, 0
        share = top_anchor / max(len(anchor_eps), 1)
        if share < 0.5:
            return "", 0, 0
        if len(anchor_eps) >= 2 and top_anchor < 2:
            return "", 0, 0
        return top_key, top_anchor, top_total

    dom_exact, dom_exact_anchor, dom_exact_total = _pick_dominant(exact_anchor_eps, exact_total_eps)
    dom_group, dom_group_anchor, dom_group_total = _pick_dominant(group_anchor_eps, group_total_eps)
    dom_spec, dom_spec_anchor, dom_spec_total = _pick_dominant(spec_anchor_eps, spec_total_eps)
    dom_res, dom_res_anchor, dom_res_total = _pick_dominant(res_anchor_eps, res_total_eps)

    season_consensus_summary = ""
    if dom_exact:
        season_consensus_summary = f"本季基准：{profile_summary_by_exact.get(dom_exact, dom_exact)}（其余 {dom_exact_anchor} 集一致）"
    elif dom_group:
        season_consensus_summary = f"本季基准：{group_display_by_key.get(dom_group, dom_group)}（其余 {dom_group_anchor} 集一致）"
    elif dom_spec:
        season_consensus_summary = f"本季基准：{profile_summary_by_spec.get(dom_spec, dom_spec)}（其余 {dom_spec_anchor} 集一致）"
    elif dom_res:
        season_consensus_summary = f"本季基准：{dom_res}（其余 {dom_res_anchor} 集一致）"

    def _consistency_metrics(item: Dict[str, Any]) -> Tuple[int, int, int, bool]:
        prof = item["profile"]
        ek = prof["exact_key"]
        gk = prof["release_group"]
        sk = prof["spec_key"]
        rk = prof["resolution"]
        tier = 0
        if dom_exact and ek == dom_exact:
            tier = 4
        elif dom_group and gk == dom_group:
            tier = 3
        elif dom_spec and sk == dom_spec and prof.get("spec_signal_count", 0) >= 2:
            tier = 2
        elif dom_res and rk == dom_res:
            tier = 1
        a_cnt = len(exact_anchor_eps.get(ek, set())) if ek else 0
        t_cnt = len(exact_total_eps.get(ek, set())) if ek else 0
        if a_cnt == 0 and gk:
            a_cnt = len(group_anchor_eps.get(gk, set()))
            t_cnt = max(t_cnt, len(group_total_eps.get(gk, set())))
        if a_cnt == 0 and sk:
            a_cnt = len(spec_anchor_eps.get(sk, set()))
            t_cnt = max(t_cnt, len(spec_total_eps.get(sk, set())))
        return tier, a_cnt, t_cnt, tier > 0

    def _copy_sort_key(item: Dict[str, Any]) -> Tuple[Any, ...]:
        if norm_strategy == "consistency_first":
            tier, a_cnt, t_cnt, matched = _consistency_metrics(item)
            if matched:
                return (tier, a_cnt, t_cnt, rank_copy(item))
        return (0, 0, 0, rank_copy(item))

    # 3B. 普通正片整期流 (regular + standard + segment_part=None) 版本族聚合（兼容单集标题差异）
    groups: Dict[str, Dict[str, Any]] = {}
    for p in regular_standard_parsed:
        prof = p["profile"]
        # 当文件名具备有效技术/发布组特征时，按 exact_key 聚合版本族，防止单集标题打散整季版本
        g_key = f"profile:{prof['exact_key']}" if prof["has_profile_signal"] else f"tpl:{p['key']}"
        if g_key not in groups:
            groups[g_key] = {
                "key": g_key,
                "display_key": prof["profile_summary"] if prof["has_profile_signal"] else p["key"],
                "files": [],
                "episodes": [],
            }
        groups[g_key]["files"].append(p)
        groups[g_key]["episodes"].extend(p.get("episodes", []))

    for g in groups.values():
        g_eps = sorted(set(g["episodes"]))
        g["episodes"] = g_eps
        g["missing"] = [n for n in expected_range if n not in g_eps]
        g["complete"] = (len(expected_range) > 0 and len(g["missing"]) == 0)

    complete_groups = [g for g in groups.values() if g["complete"]]

    # 追踪所有可仲裁（>=2 候选）的内容等价组，支撑预览展示与人工覆盖
    arbitrable_groups: Dict[str, Dict[str, Any]] = {}

    def _register_decision_group(
        copies: List[Dict[str, Any]],
        recommended_paths: Set[str],
        *,
        is_out_of_range: bool = False,
    ) -> None:
        if len(copies) < 2:
            return
        first = copies[0]
        gid = first["group_id"]
        if gid in arbitrable_groups:
            return
        eps_list = sorted(set(first.get("episodes") or []))
        if len(eps_list) == 1:
            ep_label = f"第 {eps_list[0]:02d} 集"
        elif eps_list:
            ep_label = f"第 {eps_list[0]:02d}-{eps_list[-1]:02d} 集"
        else:
            ep_label = "未编号"
        arbitrable_groups[gid] = {
            "group_id": gid,
            "episodes": eps_list,
            "episode_label": ep_label,
            "content_label": first.get("content_label") or "正片·普通版",
            "is_out_of_range": is_out_of_range,
            "candidates": [dict(c) for c in copies],
            "recommended_keys": set(recommended_paths),
        }

    def _item_unique_key(item: Dict[str, Any]) -> str:
        return str(item.get("path") or item.get("name") or "")

    def _pick_best_for_ep(
        copies: List[Dict[str, Any]],
        dup_reason: str,
        *,
        is_out_of_range: bool = False,
    ) -> Dict[str, Any]:
        copies_sorted = sorted(copies, key=_copy_sort_key, reverse=True)
        chosen = dict(copies_sorted[0])
        tier, a_cnt, t_cnt, matched_cons = _consistency_metrics(chosen)
        chosen["matches_season_consensus"] = matched_cons
        chosen["consensus_match_count"] = a_cnt
        if is_out_of_range:
            chosen["is_out_of_range"] = True
            chosen["keep_reason"] = (
                f"超范围集号，默认保留（另行处置）"
                if len(copies_sorted) == 1
                else f"超范围集号优选保留（{chosen.get('profile_summary') or '正片'}，另行处置）"
            )
        elif len(copies_sorted) > 1 and norm_strategy == "consistency_first" and matched_cons and a_cnt > 0:
            chosen["keep_reason"] = f"与本季其余 {a_cnt} 集一致（{chosen.get('profile_summary') or '同版本'}）"
        else:
            chosen.setdefault("keep_reason", f"{chosen.get('content_label', '正片·普通版')}优选保留")
        chosen_key = _item_unique_key(chosen)
        if not any(_item_unique_key(k) == chosen_key for k in to_keep):
            to_keep.append(chosen)
        _register_decision_group(copies_sorted, {chosen_key}, is_out_of_range=is_out_of_range)
        for dup in copies_sorted[1:]:
            d_item = dict(dup)
            _, dup_a_cnt, _, dup_matched = _consistency_metrics(dup)
            d_item["matches_season_consensus"] = dup_matched
            d_item["consensus_match_count"] = dup_a_cnt
            if norm_strategy == "consistency_first" and matched_cons and a_cnt > 0 and not dup_matched:
                d_item["reason"] = f"与本季其余 {a_cnt} 集版本不一致（保留一致版本）"
            else:
                d_item["reason"] = dup_reason
            d_item["replaced_by"] = chosen["name"]
            d_item["replaced_by_path"] = chosen["path"]
            d_item["equivalence_basis"] = f"同内容等价组（{chosen.get('content_label', '正片·普通版')}），由 [{chosen['name']}] 替代"
            d_key = _item_unique_key(d_item)
            if not any(_item_unique_key(d) == d_key for d in to_delete) and not any(_item_unique_key(k) == d_key for k in to_keep):
                to_delete.append(d_item)
        return chosen

    def _complete_group_sort_key(g: Dict[str, Any]) -> Tuple[Any, ...]:
        if norm_strategy == "consistency_first" and anchor_eps:
            g_anchor_hits = sum(
                1 for ep in anchor_eps
                if any(ep in f.get("episodes", []) for f in g["files"])
            )
            return (g_anchor_hits, score_group(g))
        return (0, score_group(g))

    # 对每个普通正片集号按统一策略仲裁（同时保证超范围集号全部纳入保留列表 V17）
    all_std_eps = sorted(ep_to_std_items.keys())
    in_range_std_eps = [e for e in all_std_eps if not expected_set or e in expected_set]
    out_of_range_std_eps = [e for e in all_std_eps if expected_set and e not in expected_set]

    if len(complete_groups) > 1:
        complete_groups.sort(key=_complete_group_sort_key, reverse=True)
        best = complete_groups[0]
        strat_label = "优先保留一致完整版本" if norm_strategy == "consistency_first" else "优选保留最高画质完整版本"
        version_notes.append(f"正片普通版存在 {len(complete_groups)} 个完整版本，{strat_label} [{best['display_key']}]")
        best_file_keys = {_item_unique_key(f) for f in best["files"]}
        for ep in in_range_std_eps:
            all_ep_copies = ep_to_std_items.get(ep) or []
            best_copies = [f for f in best["files"] if ep in f.get("episodes", [])]
            if not best_copies:
                continue
            best_copies_sorted = sorted(best_copies, key=rank_copy, reverse=True)
            chosen = dict(best_copies_sorted[0])
            _, a_cnt, _, matched_cons = _consistency_metrics(chosen)
            chosen["matches_season_consensus"] = matched_cons
            chosen["consensus_match_count"] = a_cnt
            chosen["keep_reason"] = f"完整版本保留（{best['display_key']}）"
            chosen_key = _item_unique_key(chosen)
            if not any(_item_unique_key(k) == chosen_key for k in to_keep):
                to_keep.append(chosen)
            _register_decision_group(all_ep_copies, {chosen_key})
            for dup in all_ep_copies:
                d_key = _item_unique_key(dup)
                if d_key == chosen_key:
                    continue
                d_item = dict(dup)
                if d_key in best_file_keys:
                    d_item["reason"] = "同版本较旧或冗余副本"
                else:
                    d_item["reason"] = f"淘汰其他完整或残卷版本（保留 {best['display_key']}）"
                d_item["replaced_by"] = chosen["name"]
                d_item["replaced_by_path"] = chosen["path"]
                d_item["equivalence_basis"] = f"同正片普通版等价组，由 [{chosen['name']}] 覆盖"
                if not any(_item_unique_key(d) == d_key for d in to_delete) and not any(_item_unique_key(k) == d_key for k in to_keep):
                    to_delete.append(d_item)
        for ep in out_of_range_std_eps:
            _pick_best_for_ep(ep_to_std_items[ep], "超范围集号重复副本", is_out_of_range=True)
    elif len(complete_groups) == 1:
        best = complete_groups[0]
        if norm_strategy == "quality_first":
            version_notes.append(f"按最高画质优先策略核对各集副本（完整参考版本：{best['display_key']}）")
            for ep in in_range_std_eps:
                _pick_best_for_ep(ep_to_std_items[ep], "同集较低画质或冗余副本")
        else:
            version_notes.append(f"保留正片普通版完整一致版本：{best['display_key']}")
            best_file_keys = {_item_unique_key(f) for f in best["files"]}
            for ep in in_range_std_eps:
                all_ep_copies = ep_to_std_items.get(ep) or []
                best_copies = [f for f in best["files"] if ep in f.get("episodes", [])]
                if not best_copies:
                    continue
                best_copies_sorted = sorted(best_copies, key=rank_copy, reverse=True)
                chosen = dict(best_copies_sorted[0])
                _, a_cnt, _, matched_cons = _consistency_metrics(chosen)
                chosen["matches_season_consensus"] = True
                chosen["consensus_match_count"] = max(a_cnt, len(best["episodes"]) - 1)
                chosen["keep_reason"] = f"与本季完整版本一致（{best['display_key']}）"
                chosen_key = _item_unique_key(chosen)
                if not any(_item_unique_key(k) == chosen_key for k in to_keep):
                    to_keep.append(chosen)
                _register_decision_group(all_ep_copies, {chosen_key})
                for dup in all_ep_copies:
                    d_key = _item_unique_key(dup)
                    if d_key == chosen_key:
                        continue
                    d_item = dict(dup)
                    d_item["reason"] = "同版本较旧或冗余副本" if d_key in best_file_keys else "零散不完整残卷版本"
                    d_item["replaced_by"] = chosen["name"]
                    d_item["replaced_by_path"] = chosen["path"]
                    d_item["equivalence_basis"] = f"同正片普通版等价组，由完整一致版 [{chosen['name']}] 覆盖"
                    if not any(_item_unique_key(d) == d_key for d in to_delete) and not any(_item_unique_key(k) == d_key for k in to_keep):
                        to_delete.append(d_item)
        for ep in out_of_range_std_eps:
            _pick_best_for_ep(ep_to_std_items[ep], "超范围集号重复副本", is_out_of_range=True)
    elif regular_standard_parsed:
        all_missing = [n for n in expected_range if n not in found_episodes]
        missing_desc = format_missing_episodes_text(all_missing) if all_missing else ""
        if norm_strategy == "consistency_first" and season_consensus_summary:
            prefix = f"{missing_desc}，" if missing_desc else ""
            version_notes.append(f"{prefix}按与本季其他集一致优先清理冗余副本（{season_consensus_summary}）")
        elif all_missing:
            version_notes.append(f"{missing_desc}，按同内容组优选最佳画质并清理冗余副本")
        else:
            version_notes.append(f"按同内容组优选各集版本并清理冗余副本（共 {len(all_std_eps)} 集）")
        for ep in in_range_std_eps:
            _pick_best_for_ep(ep_to_std_items[ep], "同集较低画质或冗余副本")
        for ep in out_of_range_std_eps:
            _pick_best_for_ep(ep_to_std_items[ep], "超范围集号重复副本", is_out_of_range=True)

    # 4. 其他内容等价组（加长版、Vlog、加更、纯享、先导、上下段等）：各自独立成组，绝不跨组淘汰！
    retained_distinct_labels: List[str] = []
    for grp_key, grp_items in other_content_groups.items():
        if not grp_items:
            continue
        label = grp_items[0].get("content_label") or "独立内容版本"
        if label not in retained_distinct_labels:
            retained_distinct_labels.append(label)
        eps_tuple, seg_p, c_kind, e_ver = grp_key
        # E00 / 特辑 / 先导 / 非正片衍生内容（Vlog/加更/纯享/彩蛋/访谈）不同条目绝不互相淘汰！
        is_protected_special_or_derivative = (
            (not eps_tuple)
            or (0 in eps_tuple)
            or (c_kind != "regular")
        )
        if len(grp_items) == 1 or is_protected_special_or_derivative:
            for item_keep in grp_items:
                kept_one = dict(item_keep)
                kept_one["keep_reason"] = f"{label}独立保留（不与普通正片或其他特辑互删）"
                to_keep.append(kept_one)
        else:
            # 同一正片剪辑版/分段等价组（如加长版 1080p vs 2160p）内存在多个技术副本时，仅在组内优选清理真副本 (G04)
            grp_sorted = sorted(grp_items, key=_copy_sort_key, reverse=True)
            chosen = dict(grp_sorted[0])
            chosen["keep_reason"] = f"{label}组内优选保留"
            chosen_key = _item_unique_key(chosen)
            to_keep.append(chosen)
            _register_decision_group(grp_sorted, {chosen_key})
            for dup in grp_sorted[1:]:
                d_item = dict(dup)
                d_item["reason"] = f"同【{label}】内容组内的低画质或冗余技术副本"
                d_item["replaced_by"] = chosen["name"]
                d_item["replaced_by_path"] = chosen["path"]
                d_item["equivalence_basis"] = f"同内容等价组（{label}），由 [{chosen['name']}] 替代"
                to_delete.append(d_item)

    if retained_distinct_labels:
        version_notes.append(f"已独立保留内容版本：{'、'.join(retained_distinct_labels[:6])}")

    # 4B. 应用人工按组覆盖选择（manual_keep_overrides）：严格校验证明组内至少保留 1 份有效视频
    manual_override_groups: List[str] = []
    if norm_overrides:
        for gid, kept_tokens in norm_overrides.items():
            if gid not in arbitrable_groups:
                raise ValueError(f"无法人工修改受保护或不存在的版本组: {gid}")
            grp_info = arbitrable_groups[gid]
            cands = grp_info["candidates"]
            token_set = set(kept_tokens)
            selected_cands: List[Dict[str, Any]] = []
            for c in cands:
                fid = str(c.get("file_id") or "")
                cpath = str(c.get("path") or "")
                cname = str(c.get("name") or "")
                if (fid and fid in token_set) or (cpath and cpath in token_set) or (cname and cname in token_set):
                    selected_cands.append(c)
            valid_selected = [c for c in selected_cands if int(c.get("size") or 0) > 0]
            if not valid_selected:
                raise ValueError(f"{grp_info['episode_label']} 至少须保留 1 个有效视频，不能全部删除")

            selected_keys = {_item_unique_key(c) for c in valid_selected}
            cand_keys = {_item_unique_key(c) for c in cands}

            # 从自动结果中移除该组全部旧条目，再按人工选择重新写入
            to_keep = [k for k in to_keep if _item_unique_key(k) not in cand_keys]
            to_delete = [d for d in to_delete if _item_unique_key(d) not in cand_keys]

            kept_names_joined = "、".join(c["name"] for c in valid_selected[:2])
            for c in cands:
                ckey = _item_unique_key(c)
                if ckey in selected_keys:
                    k_item = dict(c)
                    k_item["keep_reason"] = (
                        "人工指定保留（本组全部保留）"
                        if len(selected_keys) == len(cands)
                        else "人工指定保留"
                    )
                    k_item["manual_override"] = True
                    to_keep.append(k_item)
                else:
                    d_item = dict(c)
                    d_item["reason"] = f"人工选择淘汰（保留 {kept_names_joined}）"
                    d_item["replaced_by"] = valid_selected[0]["name"]
                    d_item["replaced_by_path"] = valid_selected[0]["path"]
                    d_item["equivalence_basis"] = f"同内容等价组（{grp_info['content_label']}），由人工指定保留项替代"
                    d_item["manual_override"] = True
                    to_delete.append(d_item)
            manual_override_groups.append(gid)

        if manual_override_groups:
            version_notes.append(f"已应用人工调整（{len(manual_override_groups)} 组）")

    # 未识别视频 / 活动延后视频保留，防止其伴生文件被误删
    for uv in unparsed_videos:
        to_keep.append(uv)

    # ── 终道收敛与绝对安全不变量校验 (P0-2 按内容等价键单调不减) ──
    kept_keys = {(f.get("path") or f.get("name") or "") for f in to_keep if (f.get("path") or f.get("name"))}
    dedup_to_delete: List[Dict[str, Any]] = []
    seen_del_keys: Set[str] = set()

    for d in to_delete:
        d_key = d.get("path") or d.get("name") or ""
        if not d_key or d_key in kept_keys or d_key in seen_del_keys:
            continue
        seen_del_keys.add(d_key)
        dedup_to_delete.append(d)

    # 单调不减性：删除任何视频文件绝对不得导致任何内容等价键 (episodes, segment_part, content_kind, edit_version) 覆盖减少！
    final_to_delete: List[Dict[str, Any]] = []
    current_kept_content_keys: Set[Any] = {
        k.get("content_unit_key") for k in to_keep if k.get("content_unit_key") is not None
    }
    current_kept_eps: Set[int] = set()
    for k in to_keep:
        if k.get("content_kind", "regular") == "regular":
            for e in (k.get("episodes") or ([k.get("episode")] if k.get("episode") else [])):
                if isinstance(e, int):
                    current_kept_eps.add(e)

    for d in dedup_to_delete:
        is_vid_del = bool(MEDIA_REGEX.search(d.get("name", "")))
        if is_vid_del:
            d_ckey = d.get("content_unit_key")
            d_eps = {e for e in (d.get("episodes") or []) if isinstance(e, int)}
            must_protect = False
            if d_ckey is not None and d_ckey not in current_kept_content_keys:
                must_protect = True
            elif d.get("content_kind", "regular") == "regular" and d_eps and not d_eps.issubset(current_kept_eps):
                must_protect = True
            if must_protect:
                d["keep_reason"] = "内容等价覆盖保护，禁止删除独有内容"
                to_keep.append(d)
                kept_keys.add(d.get("path") or d.get("name") or "")
                if d_ckey is not None:
                    current_kept_content_keys.add(d_ckey)
                if d.get("content_kind", "regular") == "regular":
                    current_kept_eps.update(d_eps)
                continue
        final_to_delete.append(d)

    to_delete = final_to_delete

    # 5. 最终视频保留/删除集合确定后，才计算附件依赖；被保护视频的附件同步保留。
    # 外挂字幕绝对保护 + 伴生刮削级联清理（无关联依据的 NFO/图片保留）
    kept_video_eps: Set[int] = set()
    for kv in to_keep:
        for e in (kv.get("episodes") or []):
            if isinstance(e, int) and e > 0:
                kept_video_eps.add(e)

    historical_regular_names = sorted(
        name for name in (verified_deleted_video_names or ()) if parse_episode(name).content_kind == "regular"
    )
    for f in files:
        if f.get("isDirectory"):
            continue
        f_name = f.get("name", "")
        is_sub = bool(SUBTITLE_REGEX.search(f_name))
        is_scrape = bool(SCRAPE_REGEX.search(f_name))
        if not is_sub and not is_scrape:
            continue

        stem = re.sub(r"\.[^.]+$", "", f_name)
        if is_scrape and SHARED_SCRAPE.search(stem):
            continue

        clean_stem = re.sub(r"\.(?:zh|chs|cht|chi|eng|sc|tc|jpn|default|forced)$", "", stem, flags=re.IGNORECASE)

        matched_deleted = [v for v in to_delete if MEDIA_REGEX.search(v.get("name", "")) and companion_matches_video(f_name, v.get("name", ""))]
        matched_kept = [v for v in to_keep if companion_matches_video(f_name, v.get("name", ""))]
        historical_parent = next((v for v in historical_regular_names if companion_matches_video(f_name, v)), "")

        if is_scrape:
            if matched_kept:
                continue
            ep_in_scrape = episode_from_any_name(f_name, season_number)
            # 仅清理属于已淘汰视频的伴生刮削，或明确带集号且该集已有保留视频覆盖的孤儿单集刮削；无关联依据的一律保留
            if matched_deleted or historical_parent:
                reason = "对应已淘汰视频的单集刮削文件" if matched_deleted else "无对应视频文件的孤儿残留刮削文件"
                to_delete.append({
                    "episode": ep_in_scrape,
                    "name": f_name,
                    "path": f.get("path"),
                    "modified": f.get("modified"),
                    "size": f.get("size", 0),
                    "reason": reason,
                    "replaced_by": matched_deleted[0].get("replaced_by", "") if matched_deleted else "",
                    "equivalence_basis": "关联本次待删视频或已核验删除的视频回执",
                    "parent_video_path": matched_deleted[0].get("path", "") if matched_deleted else "",
                    "historical_parent": historical_parent,
                })
        elif is_sub:
            # 外挂字幕绝对保护不删
            continue

    can_clean = len(to_delete) > 0
    all_missing = [n for n in expected_range if n not in found_episodes]
    missing_desc = format_missing_episodes_text(all_missing) if all_missing else ""

    raw_dup_eps = sorted(ep for ep, cnt in raw_ep_counter.items() if cnt > 1)
    manual_kept_all = bool(manual_override_groups and not can_clean and arbitrable_groups)
    all_distinct_retained = bool(raw_dup_eps and not can_clean and not deferred_files and not manual_kept_all)
    distinct_retention_note = (
        f"多内容版本均已保留（第 {','.join(map(str, raw_dup_eps[:8]))} 集共存不同版本/衍生/分段，无可淘汰重复副本）"
        if all_distinct_retained
        else ""
    )

    # 兼容无其它可删文件但存在临时下载文件/子目录/手工全保留时的明确提示
    if can_clean:
        reason = "OK"
    elif manual_kept_all:
        reason = "已手工选择保留全部版本，无需删除任何文件"
    elif tmp_files:
        reason = "发现临时下载文件，等待完成"
    elif preserved_subdirs and not regular_standard_parsed and not other_content_groups:
        reason = "季内存在子目录，需人工确认"
    elif all_distinct_retained:
        reason = distinct_retention_note
    elif all_missing:
        reason = f"现有各集无多余冗余副本 ({missing_desc})"
    elif not videos:
        reason = "目录内未检测到视频文件"
    else:
        reason = "全剧已就绪，无需清理任何文件"

    # 构建前端可交互的 decision_groups（含伴生清单与最终保留/删除状态）
    final_kept_keys = {_item_unique_key(k) for k in to_keep}
    scrape_files_all = [
        f for f in files
        if not f.get("isDirectory")
        and SCRAPE_REGEX.search(f.get("name", ""))
        and not SHARED_SCRAPE.search(re.sub(r"\.[^.]+$", "", f.get("name", "")))
    ]
    decision_groups: List[Dict[str, Any]] = []
    for gid, ginfo in sorted(
        arbitrable_groups.items(),
        key=lambda kv: (kv[1]["episodes"][0] if kv[1]["episodes"] else 99999, kv[0]),
    ):
        cand_rows: List[Dict[str, Any]] = []
        for c in ginfo["candidates"]:
            ckey = _item_unique_key(c)
            _, a_cnt, _, matched_cons = _consistency_metrics(c)
            comp_names = [
                sf.get("name", "")
                for sf in scrape_files_all
                if companion_matches_video(sf.get("name", ""), c.get("name", ""))
            ]
            cand_rows.append({
                "file_id": str(c.get("file_id") or ""),
                "select_token": str(c.get("file_id") or c.get("path") or c.get("name") or ""),
                "path": str(c.get("path") or ""),
                "name": str(c.get("name") or ""),
                "size": int(c.get("size") or 0),
                "profile_summary": str(c.get("profile_summary") or ""),
                "matches_season_consensus": bool(matched_cons),
                "consensus_match_count": int(a_cnt),
                "recommended_keep": ckey in ginfo["recommended_keys"],
                "selected_action": "keep" if ckey in final_kept_keys else "delete",
                "companions": comp_names,
            })
        decision_groups.append({
            "group_id": gid,
            "episodes": list(ginfo["episodes"]),
            "episode_label": ginfo["episode_label"],
            "content_label": ginfo["content_label"],
            "is_out_of_range": bool(ginfo.get("is_out_of_range")),
            "strategy_used": norm_strategy,
            "is_manual_override": gid in manual_override_groups,
            "season_consensus_hint": season_consensus_summary,
            "candidates": cand_rows,
        })

    # 序列化时将 tuple 类型的 content_unit_key / profile 清理以便 JSON 持久化
    for coll in (to_keep, to_delete):
        for item in coll:
            if isinstance(item.get("content_unit_key"), tuple):
                item["content_unit_key"] = list(item["content_unit_key"])
            if "profile" in item:
                item.pop("profile", None)

    reclaimable_bytes = sum(int(d.get("size") or 0) for d in to_delete)
    version_note = "；".join(version_notes) if version_notes else (distinct_retention_note or reason)

    return {
        "plan_id": plan_id,
        "rules_version": REVIEW_RULES_VERSION,
        "strategy": norm_strategy,
        "season_consensus_summary": season_consensus_summary,
        "decision_groups": decision_groups,
        "manual_override_groups": manual_override_groups,
        "manual_kept_all": manual_kept_all,
        "file_fingerprints": file_fingerprints,
        "can_clean": can_clean,
        "reason": reason,
        "version_note": version_note,
        "to_keep": to_keep,
        "to_delete": to_delete,
        "reclaimable_bytes": reclaimable_bytes,
        "deferred_files": deferred_files,
        "preserved_subdirs": [d.get("name", "") for d in preserved_subdirs],
        "unparsed_videos": [u.get("name", "") for u in unparsed_videos if u.get("key") == "unparsed"],
        "all_distinct_retained": all_distinct_retained,
        "distinct_retention_note": distinct_retention_note,
        "status": "ready" if can_clean else ("skip" if (tmp_files or not videos or manual_kept_all) else "clean_done"),
    }
