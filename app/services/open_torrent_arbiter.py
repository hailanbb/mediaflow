"""开放 API PT 种子标题解析与剧集集数裁决器 (Stateless & Live Arbiter).

复用 MediaFlow 现有的整季包共识解析 (_parse_mp_season_pack_torrents)、
整季完整性核验 (verify_season_pack_candidate)、作品身份门禁 (verify_candidate_media_identity)
与单集解析器 (parse_episode)，提供：
1. 无状态去重指纹 torrent_fingerprint（零 passkey 驻留）
2. 单条种子脱敏投影、媒体规格提取（含 2025p/1012p 等非标分辨率）、分集覆盖范围判定（R01-R12）
3. 跨种子完结整季包共识 + 4 层防噪声最高观察正片集号 (max_observed_episode)
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from app.clients.moviepilot import has_valid_torrent_info
from app.core.episode_parser import is_trailer_or_preview_only, parse_episode
from app.core.inspector import _parse_mp_season_pack_torrents
from app.core.open_api_auth import sanitize_public_url, scrub_nested_mapping, scrub_sensitive_text
from app.core.review_engine import extract_release_profile
from app.schemas.open_v1 import (
    PtArbiterStatsOut,
    PtArbiterSummaryOut,
    PtCompletePackConsensusOut,
    PtEpisodeScopeOut,
    PtIdentityCheckOut,
    PtMediaTagsOut,
    PtPackConflictOut,
    PtPackConflictVariantOut,
    PtRecognizedMediaOut,
    PtResourceItemOut,
    PtTorrentAnalyzeRequest,
    PtTorrentMetaOut,
)
from app.services.download_service import (
    _candidate_has_chinese,
    _extract_standalone_episodes,
    _candidate_site_id,
    _candidate_site_name,
    _candidate_size_bytes,
    _format_bytes,
    verify_candidate_media_identity,
    verify_season_pack_candidate,
)

# ── 第 1 层与第 2 层噪声剥离正则 ─────────────────────────────

_NOISE_TECH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:"
    r"2160p|1080[pi]|720p|576p|480p|\d{3,4}p|4k|8k|uhd|fhd|"
    r"h\.?\s*26[45]|x26[45]|hevc|avc|av1|vp9|vc-?1|mpeg-?2|"
    r"10bit|8bit|12bit|hdr10\+|hdr10|hdr|dovi|dolby[\s._-]*vision|hlg|"
    r"(?:ddp|dd\+|eac3|ac3|aac|flac|truehd|dts(?:-hd)?(?:\s*ma)?|atmos|lpcm|opus)[\s._-]*(?:[1257]\.[01](?:\.[24])?)?|"
    r"[1257]\.[01](?:\.[24])?(?![0-9])|"
    r"(?:19|20)\d{2}(?![0-9])|"
    r"\d+(?:\.\d+)?\s*(?:gb|gib|mb|mib|kbps|mbps)"
    r")(?![A-Za-z0-9])"
)

_EXTRA_NOISE_RE = re.compile(
    r"(?i)(?:花絮|预告|先导|纯享|加更|特辑|彩蛋|幕后|访谈|演唱会|番外篇?|"
    r"(?<![A-Za-z0-9])(?:sp|ova|oad|pv|cm|ncop|nced|menu|teaser|trailer|extras?|specials?)(?![A-Za-z0-9]))"
)

_MULTI_SEASON_RE = re.compile(
    r"(?i)(?:\bS\d{1,2}\s*[-~～至到]\s*S?\d{1,2}\b(?![Ee])|"
    r"全\s*\d+\s*[-~～至到]\s*\d+\s*[季部辑]|"
    r"第?\s*\d+\s*[-~～至到]\s*\d+\s*[季部辑](?:合集|全)?)"
)

_CLAIMED_COUNT_RE = re.compile(
    r"(?:全\s*0*(\d{1,4})\s*([集期话])|共\s*0*(\d{1,4})\s*([集期话])\s*(?:全|完结)|(?<!\d)0*(\d{1,4})\s*([集期话])全)"
)

_COMPLETE_WORD_RE = re.compile(r"(?i)(?:\bComplete\b|全集|完整全?季|全季打包)")
_ONGOING_MARKER_RE = re.compile(r"(?i)(?:更新至|连载中|未完结|\bongoing\b|\bincomplete\b)")

_SE_RANGE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])S(\d{1,2})[._\s-]?E[P]?(\d{1,4})(?:\s*[-~～至到]\s*(?:S\d{1,2}[._\s-]?)?E?[P]?(\d{1,4}))?(?![A-Za-z0-9])"
)
_BARE_E_RANGE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])E[P]?(\d{1,4})(?:\s*[-~～至到]\s*E?[P]?(\d{1,4}))?(?![A-Za-z0-9])"
)
_CN_EP_RANGE_RE = re.compile(
    r"第\s*0*(\d{1,4})\s*(?:[-~～至到]\s*(?:第\s*)?0*(\d{1,4})\s*)?[集期话]"
)
_SEASON_ONLY_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])S(\d{1,2})(?=[._\s-]|$)|\bSeason\s*(\d{1,2})\b|第\s*([一二两三四五六七八九十\d]+)\s*[季部辑])"
)

_CN_NUM_MAP = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _cn_to_int(token: str) -> int | None:
    t = token.strip()
    if t.isdigit():
        return int(t)
    if t in _CN_NUM_MAP:
        return _CN_NUM_MAP[t]
    if t.startswith("十") and len(t) == 2 and t[1] in _CN_NUM_MAP:
        return 10 + _CN_NUM_MAP[t[1]]
    if len(t) == 2 and t[0] in _CN_NUM_MAP and t[1] == "十":
        return _CN_NUM_MAP[t[0]] * 10
    if len(t) == 3 and t[0] in _CN_NUM_MAP and t[1] == "十" and t[2] in _CN_NUM_MAP:
        return _CN_NUM_MAP[t[0]] * 10 + _CN_NUM_MAP[t[2]]
    return None


def compress_episode_ranges(episodes: list[int] | set[int]) -> str:
    """将正整数集号压缩为连续区间文本（如 [1,3,4,7] -> 'E01、E03–E04、E07'），绝不填补中间空洞。"""
    nums = sorted({int(x) for x in episodes if isinstance(x, int) and x > 0})
    if not nums:
        return ""
    ranges: list[tuple[int, int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append((start, prev))
            start = prev = n
    ranges.append((start, prev))
    parts = [
        f"E{s:02d}" if s == e else f"E{s:02d}–E{e:02d}"
        for s, e in ranges
    ]
    return "、".join(parts)


def build_torrent_fingerprint(site_id: int | None, torrent_info: dict[str, Any]) -> str:
    """计算无状态确定性种子指纹（不在内存保留原始带 passkey 的 torrent_info）。"""
    info_hash = str(
        torrent_info.get("hash")
        or torrent_info.get("info_hash")
        or torrent_info.get("torrent_hash")
        or ""
    ).strip().casefold()
    norm_title = re.sub(r"\s+", " ", str(torrent_info.get("title") or "")).strip().casefold()
    raw_size = torrent_info.get("size")
    try:
        size_val = max(0, int(float(raw_size))) if raw_size not in (None, "") else 0
    except (TypeError, ValueError, OverflowError):
        size_val = 0
    ident = info_hash or norm_title or "unknown"
    digest = hashlib.sha256(f"{site_id or 0}:{ident}:{size_val}".encode("utf-8")).hexdigest()[:16]
    return f"tfp_{digest}"


def extract_pt_media_tags(torrent_info: dict[str, Any], meta_info: dict[str, Any]) -> PtMediaTagsOut:
    """提取清晰度（保留 2025p/1012p 等真实非标分辨率，无证据返 None）、编码、音轨、HDR、中字与发布组。"""
    title = str(torrent_info.get("title") or "")
    pix_raw = str(meta_info.get("resource_pix") or "").strip()
    combined_for_tech = f"{pix_raw} {title}"

    resolution: str | None = None
    if pix_raw and re.fullmatch(r"(?i)(?:2160p|1080[pi]|720p|576p|480p|\d{3,4}p|4k|uhd)", pix_raw):
        resolution = "2160p" if pix_raw.lower() in ("4k", "uhd") else pix_raw.lower()
    else:
        m_std = re.search(r"(?i)(?<![A-Za-z0-9])(2160p|4k|uhd|1080p|1080i|720p|576p|480p)(?![A-Za-z0-9])", title)
        if m_std:
            tok = m_std.group(1).lower()
            resolution = "2160p" if tok in ("4k", "uhd") else tok
        else:
            m_custom_p = re.search(r"(?i)(?<![A-Za-z0-9])(\d{3,4}p)(?![A-Za-z0-9])", title)
            if m_custom_p:
                resolution = m_custom_p.group(1).lower()

    video_codec: str | None = None
    if re.search(r"(?i)(?<![A-Za-z0-9])(?:hevc|h\.?\s*265|x265)(?![A-Za-z0-9])", combined_for_tech):
        video_codec = "HEVC"
    elif re.search(r"(?i)(?<![A-Za-z0-9])(?:avc|h\.?\s*264|x264)(?![A-Za-z0-9])", combined_for_tech):
        video_codec = "AVC"
    elif re.search(r"(?i)(?<![A-Za-z0-9])av1(?![A-Za-z0-9])", combined_for_tech):
        video_codec = "AV1"
    elif re.search(r"(?i)(?<![A-Za-z0-9])vp9(?![A-Za-z0-9])", combined_for_tech):
        video_codec = "VP9"

    audio_codec: str | None = None
    if re.search(r"(?i)(?<![A-Za-z0-9])truehd(?![A-Za-z0-9])", title):
        audio_codec = "TrueHD Atmos" if re.search(r"(?i)\batmos\b", title) else "TrueHD"
    elif re.search(r"(?i)dts[\s._-]*hd(?:[\s._-]*ma)?", title):
        audio_codec = "DTS-HD MA"
    elif re.search(r"(?i)(?<![A-Za-z0-9])dts[\s._-]*x(?![A-Za-z0-9])", title):
        audio_codec = "DTS:X"
    elif re.search(r"(?i)(?<![A-Za-z0-9])(?:ddp|dd\+|eac3)(?=[\s._-]|\d|$)", title):
        audio_codec = "DDP Atmos" if re.search(r"(?i)\batmos\b", title) else "DDP"
    elif re.search(r"(?i)(?<![A-Za-z0-9])flac(?![A-Za-z0-9])", title):
        audio_codec = "FLAC"
    elif re.search(r"(?i)(?<![A-Za-z0-9])(?:ac3|dd)(?=[\s._-]*[1257]\.|\b)", title):
        audio_codec = "AC3"
    elif re.search(r"(?i)(?<![A-Za-z0-9])aac(?=[\s._-]|\d|$)", title):
        audio_codec = "AAC"
    elif re.search(r"(?i)(?<![A-Za-z0-9])dts(?![A-Za-z0-9])", title):
        audio_codec = "DTS"

    hdr_tags: list[str] = []
    if re.search(r"(?i)(?<![A-Za-z0-9])(?:dovi|dv|dolby[\s._-]*vision)(?![A-Za-z0-9])", title):
        hdr_tags.append("Dolby Vision")
    if re.search(r"(?i)(?<![A-Za-z0-9])hdr10\+", title):
        hdr_tags.append("HDR10+")
    elif re.search(r"(?i)(?<![A-Za-z0-9])hdr10(?![A-Za-z0-9+])", title):
        hdr_tags.append("HDR10")
    elif re.search(r"(?i)(?<![A-Za-z0-9])hdr(?![A-Za-z0-9])", title):
        hdr_tags.append("HDR")
    if re.search(r"(?i)(?<![A-Za-z0-9])hlg(?![A-Za-z0-9])", title):
        hdr_tags.append("HLG")

    release_group = str(meta_info.get("resource_team") or "").strip() or None
    if not release_group:
        prof = extract_release_profile(title)
        grp = str(prof.get("release_group") or prof.get("group") or "").strip()
        if grp:
            release_group = grp
        else:
            m_grp = re.search(r"-([A-Za-z0-9_@]{2,24})(?:\.[A-Za-z0-9]{2,4})?$", title.strip())
            if m_grp:
                release_group = m_grp.group(1)

    return PtMediaTagsOut(
        resolution=resolution,
        video_codec=video_codec,
        audio_codec=audio_codec,
        hdr=hdr_tags,
        has_chinese=_candidate_has_chinese(torrent_info, meta_info),
        release_group=release_group,
    )


def _extract_structured_episodes(meta_info: dict[str, Any]) -> list[int]:
    raw_list = meta_info.get("episode_list")
    if not raw_list and meta_info.get("begin_episode"):
        first = str(meta_info["begin_episode"])
        last = str(meta_info.get("end_episode") or first)
        if first.isdecimal() and last.isdecimal() and 1 <= int(first) <= int(last) <= 2000:
            return list(range(int(first), int(last) + 1))
    if not isinstance(raw_list, list):
        return []
    eps: set[int] = set()
    for val in raw_list:
        if isinstance(val, bool):
            continue
        s = str(val).strip()
        if s.isdigit():
            n = int(s)
            if 0 < n <= 2000:
                eps.add(n)
    return sorted(eps)


def _extract_season_number(
    title: str,
    subtitle: str,
    meta_info: dict[str, Any],
) -> int | None:
    for key in ("begin_season", "season"):
        val = meta_info.get(key)
        if val is not None and not isinstance(val, bool) and str(val).strip().isdigit():
            return int(str(val).strip())
    s_list = meta_info.get("season_list")
    if isinstance(s_list, list) and len(s_list) == 1 and str(s_list[0]).strip().isdigit():
        return int(str(s_list[0]).strip())

    m_se = _SE_RANGE_RE.search(title)
    if m_se:
        return int(m_se.group(1))
    for text in (title, subtitle):
        m_s = _SEASON_ONLY_RE.search(text)
        if m_s:
            if m_s.group(1) or m_s.group(2):
                return int(m_s.group(1) or m_s.group(2))
            if m_s.group(3):
                cn = _cn_to_int(m_s.group(3))
                if cn is not None:
                    return cn
    return None


def _extract_claimed_pack_count(combined: str) -> tuple[int | None, str | None]:
    for m in _CLAIMED_COUNT_RE.finditer(combined):
        num_s = m.group(1) or m.group(3) or m.group(5)
        unit_s = m.group(2) or m.group(4) or m.group(6)
        if num_s and num_s.isdigit():
            n = int(num_s)
            if 1 <= n <= 2000:
                return n, unit_s or "集"
    return None, None


def _extract_title_episodes(
    title: str,
    subtitle: str,
) -> tuple[list[int], str | None]:
    """从经噪声剥离后的标题提取显式集号或合法区间（差值 <= 200）；若存在倒序区间返回冲突警告。"""
    cleaned_title = _NOISE_TECH_RE.sub(" ", title)
    eps: set[int] = set()

    for m in _SE_RANGE_RE.finditer(title):
        s_ep = int(m.group(2))
        e_raw = m.group(3)
        if e_raw is not None:
            e_ep = int(e_raw)
            if e_ep < s_ep:
                return [], f"标题集号区间倒序 (E{s_ep:02d}-E{e_ep:02d})"
            if e_ep - s_ep <= 200 and s_ep > 0:
                eps.update(range(s_ep, e_ep + 1))
        elif s_ep > 0:
            eps.add(s_ep)
    if eps:
        return sorted(eps), None

    for m in _BARE_E_RANGE_RE.finditer(cleaned_title):
        s_ep = int(m.group(1))
        e_raw = m.group(2)
        if e_raw is not None:
            e_ep = int(e_raw)
            if e_ep < s_ep:
                return [], f"标题集号区间倒序 (E{s_ep:02d}-E{e_ep:02d})"
            if e_ep - s_ep <= 200 and s_ep > 0:
                eps.update(range(s_ep, e_ep + 1))
        elif s_ep > 0:
            eps.add(s_ep)
    if eps:
        return sorted(eps), None

    for text in (cleaned_title, subtitle):
        for m in _CN_EP_RANGE_RE.finditer(text):
            s_ep = int(m.group(1))
            e_raw = m.group(2)
            if e_raw is not None:
                e_ep = int(e_raw)
                if e_ep < s_ep:
                    return [], f"中文集号区间倒序 (第{s_ep}-{e_ep}集)"
                if e_ep - s_ep <= 200 and s_ep > 0:
                    eps.update(range(s_ep, e_ep + 1))
            elif s_ep > 0:
                eps.add(s_ep)
        if eps:
            return sorted(eps), None

    return [], None


def classify_candidate_episode_scope(
    cand: dict[str, Any],
    *,
    media_type: str = "tv",
    target_season: int | None = None,
    expected_total_episodes: int | None = None,
) -> PtEpisodeScopeOut:
    """按《资源下载需求与交互方案》R01-R12 + verify_season_pack_candidate 判定单条种子覆盖范围。"""
    t = cand.get("torrent_info") if isinstance(cand.get("torrent_info"), dict) else {}
    m = cand.get("media_info") if isinstance(cand.get("media_info"), dict) else {}
    p = cand.get("meta_info") if isinstance(cand.get("meta_info"), dict) else {}

    title = str(t.get("title") or "").strip()
    subtitle = str(p.get("subtitle") or t.get("description") or "").strip()
    combined = f"{title} {subtitle}".strip()

    struct_eps = _extract_structured_episodes(p)
    season_num = _extract_season_number(title, subtitle, p)
    title_eps, range_conflict = _extract_title_episodes(title, subtitle)
    claimed_cnt, claimed_unit = _extract_claimed_pack_count(combined)
    has_pack_claim = bool(
        (claimed_cnt is not None and claimed_cnt >= 2 and not _ONGOING_MARKER_RE.search(combined))
        or (_COMPLETE_WORD_RE.search(combined) and not _ONGOING_MARKER_RE.search(combined))
    )
    title_seasons = {int(n) for n in re.findall(r"(?i)(?<![A-Za-z0-9])S(\d{1,2})(?=E|[._\s-]|$)", combined)}
    seasons = p.get("season_list") if isinstance(p.get("season_list"), list) else []
    meta_seasons = {
        int(n) for n in [*seasons, p.get("begin_season"), p.get("end_season")]
        if n is not None and str(n).isdecimal()
    }
    is_multi_season = bool(_MULTI_SEASON_RE.search(combined) or len(title_seasons) > 1 or len(meta_seasons) > 1)
    if not is_multi_season and title_seasons and meta_seasons and title_seasons != meta_seasons:
        range_conflict = "标题季号与结构化季号不一致"
    for field in ("begin_episode", "end_episode"):
        value = str(p.get(field) or "0")
        if value.isdecimal() and (len(value) > 4 or int(value) > 2000):
            range_conflict = "结构化集号超出支持的范围"
    start, end = p.get("begin_episode"), p.get("end_episode")
    if start and end and str(start).isdecimal() and str(end).isdecimal() and int(start) > int(end) > 0:
        range_conflict = "结构化集号区间倒序"
    if struct_eps and title_eps and not set(title_eps).issubset(struct_eps):
        range_conflict = "标题集号与结构化明细不一致"

    explicit_movie = (
        media_type == "movie"
        or str(m.get("type") or p.get("type") or t.get("category") or "").strip().lower() in ("movie", "电影")
    )
    if (
        explicit_movie
        and not struct_eps
        and not title_eps
        and season_num is None
        and not has_pack_claim
        and not is_multi_season
    ):
        return PtEpisodeScopeOut(
            scope_kind="movie",
            season_number=None,
            episodes=[],
            episode_ranges_text="",
            evidence_source="structured_meta" if m.get("type") or p.get("type") else "title_inferred",
        )

    if range_conflict:
        return PtEpisodeScopeOut(
            scope_kind="conflict",
            season_number=season_num,
            episodes=[],
            episode_ranges_text="",
            evidence_source="title_inferred",
            conflict_warning=range_conflict,
        )

    if is_multi_season:
        return PtEpisodeScopeOut(
            scope_kind="multi_season",
            season_number=None,
            episodes=[],
            episode_ranges_text="",
            evidence_source="title_inferred",
            verify_note="多季合集包，不跨季混算单季覆盖",
        )

    # 冲突防线：标题声称整包，但结构化明细或标题集号仅为单集或明显残缺子集
    if len(struct_eps) == 1 and has_pack_claim:
        ep_only = struct_eps[0]
        return PtEpisodeScopeOut(
            scope_kind="conflict",
            season_number=season_num,
            episodes=struct_eps,
            episode_ranges_text=compress_episode_ranges(struct_eps),
            evidence_source="structured_meta",
            conflict_warning=f"标题声称整包，但结构化明细仅列 E{ep_only:02d}",
        )
    if struct_eps and claimed_cnt and claimed_cnt >= 2 and len(struct_eps) < claimed_cnt:
        return PtEpisodeScopeOut(
            scope_kind="conflict",
            season_number=season_num,
            episodes=struct_eps,
            episode_ranges_text=compress_episode_ranges(struct_eps),
            evidence_source="structured_meta",
            conflict_warning=f"标题声称全{claimed_cnt}{claimed_unit or '集'}，但结构化明细仅含 {len(struct_eps)} 集",
        )
    if not struct_eps and len(title_eps) == 1 and has_pack_claim:
        ep_only = title_eps[0]
        return PtEpisodeScopeOut(
            scope_kind="conflict",
            season_number=season_num,
            episodes=title_eps,
            episode_ranges_text=compress_episode_ranges(title_eps),
            evidence_source="title_inferred",
            conflict_warning=f"标题同时包含单集 E{ep_only:02d} 与整包声明",
        )

    # 若提供了本季预期总集数，调用严格整季包核验器
    eff_season = target_season if target_season is not None else season_num
    if (
        media_type == "tv"
        and expected_total_episodes
        and expected_total_episodes > 0
        and eff_season is not None
    ):
        pack_ok, covered_set, pack_reason = verify_season_pack_candidate(
            cand,
            season_num=eff_season,
            total_eps=expected_total_episodes,
        )
        if pack_ok and covered_set:
            cov_list = sorted(covered_set)
            has_files = bool(t.get("files") or t.get("file_list") or cand.get("files"))
            ev_src = "file_list" if has_files else ("structured_meta" if struct_eps else "title_claimed")
            return PtEpisodeScopeOut(
                scope_kind="verified_season_pack",
                season_number=eff_season,
                episodes=cov_list,
                episode_ranges_text=compress_episode_ranges(cov_list),
                evidence_source=ev_src,  # type: ignore[arg-type]
                verify_note=pack_reason,
            )

    if len(struct_eps) == 1:
        return PtEpisodeScopeOut(
            scope_kind="single_episode",
            season_number=season_num,
            episodes=struct_eps,
            episode_ranges_text=compress_episode_ranges(struct_eps),
            evidence_source="structured_meta",
        )
    if len(struct_eps) >= 2:
        return PtEpisodeScopeOut(
            scope_kind="multi_episode",
            season_number=season_num,
            episodes=struct_eps,
            episode_ranges_text=compress_episode_ranges(struct_eps),
            evidence_source="structured_meta",
        )

    if len(title_eps) == 1:
        return PtEpisodeScopeOut(
            scope_kind="single_episode",
            season_number=season_num,
            episodes=title_eps,
            episode_ranges_text=compress_episode_ranges(title_eps),
            evidence_source="title_inferred",
        )
    if len(title_eps) >= 2:
        return PtEpisodeScopeOut(
            scope_kind="multi_episode",
            season_number=season_num,
            episodes=title_eps,
            episode_ranges_text=compress_episode_ranges(title_eps),
            evidence_source="title_inferred",
        )

    if eff_season is not None and not has_pack_claim and (t.get("files") or t.get("file_list") or t.get("filelist")):
        # 明细兜底时不将不可信的起始/结束集号展开成任意长度的列表。
        files_only = {"torrent_info": t, "media_info": m, "meta_info": {}}
        episodes = [n for n in _extract_standalone_episodes(files_only, eff_season, []) if 1 <= n <= 2000]
        if episodes:
            return PtEpisodeScopeOut(
                scope_kind="single_episode" if len(episodes) == 1 else "multi_episode",
                season_number=eff_season,
                episodes=episodes,
                episode_ranges_text=compress_episode_ranges(episodes),
                evidence_source="file_list",
            )

    if has_pack_claim:
        note = (
            f"标题声称全{claimed_cnt}{claimed_unit or '集'}，未核实文件明细"
            if claimed_cnt
            else "标题声称全集/Complete，未核实文件明细"
        )
        return PtEpisodeScopeOut(
            scope_kind="claimed_pack",
            season_number=season_num,
            episodes=[],
            episode_ranges_text="",
            evidence_source="title_claimed",
            verify_note=note,
        )

    if season_num is not None:
        return PtEpisodeScopeOut(
            scope_kind="season_only",
            season_number=season_num,
            episodes=[],
            episode_ranges_text="",
            evidence_source="title_inferred",
            verify_note=f"仅标注 S{season_num:02d}，未列具体分集",
        )

    return PtEpisodeScopeOut(
        scope_kind="unknown",
        season_number=None,
        episodes=[],
        episode_ranges_text="",
        evidence_source="unknown",
    )


def normalize_pt_candidate(
    raw: dict[str, Any],
    *,
    media_type: str = "tv",
    search_tmdb_id: int | None = None,
    target_season: int | None = None,
    expected_year: str = "",
    expected_titles: list[str] | None = None,
    expected_total_episodes: int | None = None,
    verify_identity: bool = True,
    keyword_fallback: bool = False,
) -> PtResourceItemOut:
    """将单条 MP 搜索原始字典安全投影为白名单脱敏 PtResourceItemOut（单条容错不崩整批）。"""
    t = raw.get("torrent_info") if isinstance(raw.get("torrent_info"), dict) else (raw if isinstance(raw, dict) else {})
    m = raw.get("media_info") if isinstance(raw.get("media_info"), dict) else {}
    p = raw.get("meta_info") if isinstance(raw.get("meta_info"), dict) else {}
    # 只从预期的标量文本字段读取，禁止上游把嵌套私有配置作为“标题”等直接转成字符串。
    list_fields = ("files", "file_list", "filelist", "labels", "episode_table")
    t = {k: v for k, v in t.items() if not isinstance(v, (dict, list)) or k in list_fields}
    m = {k: v for k, v in m.items() if not isinstance(v, (dict, list))}
    p = {k: v for k, v in p.items() if not isinstance(v, (dict, list)) or k in ("season_list", "episode_list")}
    ids = {str(i).strip() for i in (m.get("tmdb_id"), t.get("tmdbid"), t.get("tmdb_id")) if i not in (None, "", 0, "0")}
    if len(ids) == 1:
        m["tmdb_id"] = next(iter(ids))
    wrapped = {"torrent_info": t, "media_info": m, "meta_info": p}

    raw_title = str(t.get("title") or (raw.get("title") if isinstance(raw.get("title"), str) else "") or "").strip()
    data_incomplete = not bool(raw_title) or any(k in raw and not isinstance(raw[k], dict) for k in ("torrent_info", "media_info", "meta_info"))
    title = scrub_sensitive_text(raw_title) or "未知种子"
    subtitle = scrub_sensitive_text(str(t.get("description") or p.get("subtitle") or "").strip())

    site_id = _candidate_site_id(wrapped)
    site_name = _candidate_site_name(wrapped) or "未标站点"
    size_bytes = _candidate_size_bytes(wrapped)
    size_display = _format_bytes(size_bytes) if size_bytes else None

    raw_seeders = t.get("seeders")
    seeders: int | None = None
    if raw_seeders is not None and not isinstance(raw_seeders, bool) and str(raw_seeders).strip() != "":
        try:
            sv = int(float(raw_seeders))
            if sv >= 0:
                seeders = sv
        except (TypeError, ValueError, OverflowError):
            seeders = None
        if seeders is None:
            data_incomplete = True

    def _opt_nonneg_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool) or str(val).strip() == "":
            return None
        try:
            iv = int(float(val))
            return iv if iv >= 0 else None
        except (TypeError, ValueError, OverflowError):
            return None

    peers = _opt_nonneg_int(t.get("peers"))
    grabs = _opt_nonneg_int(t.get("grabs"))
    pubdate = str(t.get("pubdate") or "").strip() or None
    raw_labels = t.get("labels") if isinstance(t.get("labels"), list) else []
    labels = [scrub_sensitive_text(x.strip()) for x in raw_labels if isinstance(x, str) and x.strip()]
    vol = str(
        t.get("downloadvolumefactor_desc")
        or t.get("volume_factor")
        or ("FREE" if t.get("downloadvolumefactor") == 0 else "")
    ).strip()
    safe_page_url = sanitize_public_url(str(t.get("page_url") or ""))
    if t.get("page_url") in (t.get("enclosure"), t.get("download_url")) or (
        safe_page_url and re.search(r"(?i)/(?:download(?:\.php)?|dl|rss)(?:[/?]|$)|\.torrent(?:[?]|$)", safe_page_url)
    ):
        safe_page_url = None
    has_enclosure = bool(
        str(t.get("enclosure") or t.get("download_url") or "").strip()
        or has_valid_torrent_info({"enclosure": t.get("enclosure")})
    )

    fingerprint = build_torrent_fingerprint(site_id, t)
    media_tags = extract_pt_media_tags(t, p)

    raw_mid_tmdb = m.get("tmdb_id") if m.get("tmdb_id") not in (None, "", 0, "0") else t.get("tmdbid")
    rec_tmdb = int(raw_mid_tmdb) if raw_mid_tmdb is not None and str(raw_mid_tmdb).strip().isdigit() else None
    raw_douban = str(m.get("douban_id") or "").strip() or None
    rec_title = str(m.get("title") or p.get("cn_name") or p.get("en_name") or "").strip()
    rec_en = str(m.get("en_title") or p.get("en_name") or "").strip()
    rec_year = str(m.get("year") or p.get("year") or "").strip() or None
    rec_type = str(m.get("type") or p.get("type") or ("电影" if media_type == "movie" else "电视剧")).strip()

    recognized_media = PtRecognizedMediaOut(
        media_type=rec_type,
        tmdb_id=rec_tmdb,
        douban_id=raw_douban,
        title=rec_title,
        en_title=rec_en,
        year=rec_year,
    )

    episode_scope = classify_candidate_episode_scope(
        wrapped,
        media_type=media_type,
        target_season=target_season,
        expected_total_episodes=expected_total_episodes,
    )

    id_verified = True
    id_reason = ""
    if verify_identity:
        if media_type == "movie":
            need_check = bool(search_tmdb_id or (expected_year and expected_titles))
            if need_check:
                id_verified, id_reason, _ = verify_candidate_media_identity(
                    wrapped,
                    media_type="movie",
                    search_tmdb_id=search_tmdb_id or 0,
                    expected_year=expected_year,
                    expected_titles=expected_titles,
                    keyword_fallback=keyword_fallback,
                )
        else:
            eff_s = target_season if target_season is not None else (episode_scope.season_number or 0)
            if search_tmdb_id or target_season is not None or expected_titles:
                id_verified, id_reason, _ = verify_candidate_media_identity(
                    wrapped,
                    media_type="tv",
                    search_tmdb_id=search_tmdb_id or 0,
                    search_season=eff_s,
                    source_tmdb_id=search_tmdb_id or 0,
                    source_season=eff_s,
                    expected_year=expected_year,
                    expected_titles=expected_titles,
                    keyword_fallback=keyword_fallback,
                )

        if len(ids) > 1 or (search_tmdb_id and ids and str(search_tmdb_id) not in ids):
            id_verified, id_reason = False, "TMDB ID 不符"
        elif (media_type == "tv" and rec_type.lower() in ("电影", "movie")) or (
            media_type == "movie" and rec_type.lower() in ("电视剧", "tv")
        ):
            id_verified, id_reason = False, "影视类型不符"
        elif media_type == "tv" and target_season is not None:
            if episode_scope.season_number not in (None, target_season) or episode_scope.scope_kind == "multi_season":
                id_verified, id_reason = False, "季号不符"
            elif episode_scope.conflict_warning == "标题季号与结构化季号不一致":
                id_verified, id_reason = False, episode_scope.conflict_warning

    item = PtResourceItemOut(
        torrent_fingerprint=fingerprint,
        data_incomplete=data_incomplete,
        torrent=PtTorrentMetaOut(
            title=title,
            subtitle=subtitle,
            site_id=site_id,
            site_name=site_name,
            site_sources=[site_name] if site_name and site_name != "未标站点" else [],
            size_bytes=size_bytes,
            size_display=size_display,
            seeders=seeders,
            peers=peers,
            grabs=grabs,
            pubdate=pubdate,
            labels=labels,
            volume_factor=vol,
            page_url=safe_page_url,
            has_download_enclosure=has_enclosure,
        ),
        media_tags=media_tags,
        recognized_media=recognized_media,
        episode_scope=episode_scope,
        identity_check=PtIdentityCheckOut(verified=id_verified, reason=id_reason),
    )
    return PtResourceItemOut.model_validate(scrub_nested_mapping(item.model_dump(mode="json")))


def _is_non_regular_extra_torrent(title: str, subtitle: str, target_season: int | None) -> bool:
    """第 2 层防噪声过滤：排除花絮、SP、预告、纯享、加更与非目标特别季。"""
    parsed = parse_episode(title)
    if parsed.is_extra or parsed.is_special or is_trailer_or_preview_only(title, parsed):
        if target_season != 0:
            return True
    combined = f"{title} {subtitle}"
    if target_season != 0 and _EXTRA_NOISE_RE.search(combined):
        # 若本身是明确的全季完结包（如描述提及“含花絮/特典”但主体为 Complete / 全N集），不误杀整包，但在单集提取中排除
        if not (_COMPLETE_WORD_RE.search(title) or _CLAIMED_COUNT_RE.search(title)):
            return True
    return False


def summarize_tv_torrents_arbiter(
    raw_candidates: list[dict[str, Any]],
    normalized_items: list[PtResourceItemOut],
    *,
    show_title: str = "",
    aliases: list[str] | None = None,
    tmdb_id: int | None = None,
    season_num: int | None = None,
    year: str = "",
    expected_total_episodes: int | None = None,
) -> PtArbiterSummaryOut:
    """聚合计算完结整季包共识 (complete_pack_consensus) 与 4 层防噪声最高观察正片集号 (max_observed_episode)。"""
    eff_season = season_num if season_num is not None else 1
    clean_title = show_title.strip()
    if not clean_title:
        for it in normalized_items:
            if it.recognized_media.title:
                clean_title = it.recognized_media.title
                break

    conflict_box: dict[str, Any] = {}
    pack_consensus_raw: dict[str, Any] | None = None
    # 先过滤再做整季包共识，避免已排除的错季、同名异片或冲突项通过总集数再次影响最高集号。
    pack_candidates = [
        raw for raw, item in zip(raw_candidates, normalized_items)
        if item.identity_check.verified and not item.data_incomplete
        and item.episode_scope.scope_kind not in ("movie", "multi_season", "conflict")
        and (season_num is None or item.episode_scope.season_number in (None, season_num))
        and not _is_non_regular_extra_torrent(item.torrent.title, item.torrent.subtitle, season_num)
    ]
    if pack_candidates and (clean_title or tmdb_id):
        pack_consensus_raw = _parse_mp_season_pack_torrents(
            pack_candidates,
            clean_title=clean_title or str(tmdb_id or ""),
            tmdb_id=tmdb_id,
            season_num=eff_season,
            season_year=year,
            existing_total=expected_total_episodes,
            trusted_aliases=tuple(aliases or ()),
            conflict=conflict_box,
        )

    conflict_out: PtPackConflictOut | None = None
    if conflict_box.get("candidates"):
        conflict_out = PtPackConflictOut(
            message=str(conflict_box.get("message") or ""),
            candidates=[
                PtPackConflictVariantOut(
                    count=int(c["count"]),
                    unit=str(c.get("unit") or "集"),
                    sites=list(c.get("sites") or []),
                )
                for c in conflict_box["candidates"]
                if isinstance(c, dict) and str(c.get("count") or "").isdigit()
            ],
        )

    if pack_consensus_raw:
        consensus_out = PtCompletePackConsensusOut(
            has_consensus=True,
            count=int(pack_consensus_raw["count"]),
            unit=str(pack_consensus_raw.get("unit") or "集"),
            sites=list(pack_consensus_raw.get("sites") or []),
            matched_torrents=int(pack_consensus_raw.get("matched_torrents") or 0),
            sample=scrub_sensitive_text(str(pack_consensus_raw.get("sample") or "")),
            conflict=None,
        )
    else:
        consensus_out = PtCompletePackConsensusOut(
            has_consensus=False,
            conflict=conflict_out,
        )

    covered_union: set[int] = set()
    observed_eps: set[int] = set()
    if consensus_out.has_consensus and consensus_out.count and 2 <= consensus_out.count <= 2000:
        observed_eps.add(consensus_out.count)

    verified_count = 0
    verified_pack_count = 0
    claimed_pack_count = 0
    single_or_multi_count = 0
    rejected_identity_count = 0
    returned_sites: list[str] = []

    for item in normalized_items:
        for s_name in (item.torrent.site_sources or [item.torrent.site_name]):
            if s_name and s_name != "未标站点" and s_name not in returned_sites:
                returned_sites.append(s_name)

        # 第 3 层防线：排除未通过作品/季号身份校验的候选与多季合集/冲突项
        if not item.identity_check.verified:
            rejected_identity_count += 1
            continue
        if (
            season_num is not None
            and item.episode_scope.season_number is not None
            and item.episode_scope.season_number != season_num
        ):
            rejected_identity_count += 1
            continue

        verified_count += 1
        sk = item.episode_scope.scope_kind
        if sk == "verified_season_pack":
            verified_pack_count += 1
        elif sk == "claimed_pack":
            claimed_pack_count += 1
        elif sk in ("single_episode", "multi_episode"):
            single_or_multi_count += 1

        if item.data_incomplete or sk in ("movie", "multi_season", "conflict"):
            continue

        # 第 2 层防线：排除花絮/SP/PV/预告/纯享加更
        if _is_non_regular_extra_torrent(item.torrent.title, item.torrent.subtitle, season_num):
            continue

        # 第 4 层防线：仅采信经结构化/标准季集模式提取的正片集号与同季完结全集数声明
        valid_item_eps = [ep for ep in item.episode_scope.episodes if 1 <= ep <= 2000]
        if valid_item_eps:
            covered_union.update(valid_item_eps)
            observed_eps.update(valid_item_eps)
        elif sk == "claimed_pack" and not conflict_out:
            combined = f"{item.torrent.title} {item.torrent.subtitle}"
            if not _ONGOING_MARKER_RE.search(combined):
                claimed_n, _ = _extract_claimed_pack_count(combined)
                if claimed_n and 2 <= claimed_n <= 200:
                    if season_num is None or item.episode_scope.season_number == season_num:
                        observed_eps.add(claimed_n)

    max_ep = max(observed_eps) if observed_eps else None
    summary = PtArbiterSummaryOut(
        complete_pack_consensus=consensus_out,
        max_observed_episode=max_ep,
        covered_episodes_union=sorted(covered_union),
        stats=PtArbiterStatsOut(
            total_verified=verified_count,
            verified_season_pack_count=verified_pack_count,
            claimed_pack_count=claimed_pack_count,
            single_or_multi_ep_count=single_or_multi_count,
            rejected_by_identity_count=rejected_identity_count,
            returned_sites=returned_sites,
        ),
    )
    return PtArbiterSummaryOut.model_validate(scrub_nested_mapping(summary.model_dump(mode="json")))


def analyze_offline_torrents(req: PtTorrentAnalyzeRequest) -> tuple[list[PtResourceItemOut], PtArbiterSummaryOut | None]:
    """纯离线无状态解析外部传入的种子标题列表（不发起任何网络请求）。"""
    raw_list: list[dict[str, Any]] = []
    for entry in req.torrents:
        raw_list.append(
            {
                "torrent_info": {
                    "title": entry.title,
                    "description": entry.subtitle,
                    "size": entry.size_bytes,
                    "seeders": entry.seeders,
                    "site_name": entry.site_name,
                    "tmdbid": entry.tmdb_id,
                },
                "media_info": {"tmdb_id": entry.tmdb_id} if entry.tmdb_id else {},
                "meta_info": {"subtitle": entry.subtitle} if entry.subtitle else {},
            }
        )

    expected_titles = [t for t in [req.show_title, *req.aliases] if t.strip()]
    need_verify = bool(req.tmdb_id or expected_titles or req.season is not None)

    items = [
        normalize_pt_candidate(
            raw,
            media_type=req.media_type,
            search_tmdb_id=req.tmdb_id,
            target_season=req.season if req.media_type == "tv" else None,
            expected_year=req.year or "",
            expected_titles=expected_titles or None,
            expected_total_episodes=req.expected_total_episodes,
            verify_identity=need_verify,
            keyword_fallback=not bool(req.tmdb_id),
        )
        for raw in raw_list
    ]

    arbiter: PtArbiterSummaryOut | None = None
    if req.media_type == "tv":
        arbiter = summarize_tv_torrents_arbiter(
            raw_list,
            items,
            show_title=req.show_title,
            aliases=req.aliases,
            tmdb_id=req.tmdb_id,
            season_num=req.season,
            year=req.year or "",
            expected_total_episodes=req.expected_total_episodes,
        )
    return items, arbiter
