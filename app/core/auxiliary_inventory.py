"""Validate legacy auxiliary folders and Emby official extras folders by contents, never by directory name alone."""

from __future__ import annotations

import posixpath
import re

_AUX_EXTENSIONS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".svg", ".xml", ".txt"}

_IGNORABLE_JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

# Emby / Jellyfin 官方标准季级或剧级花絮子目录名称（内部存放合法花絮视频与伴生刮削文件，不占用正片集号）
EMBY_EXTRA_SUBDIR_NAMES = frozenset({
    "extras",
    "specials",
    "behind the scenes",
    "interviews",
    "featurettes",
    "trailers",
    "scenes",
    "shorts",
    "other",
    "花絮",
    "彩蛋",
})
_EMBY_EXTRA_ALLOWED_EXTS = frozenset({
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".webm",
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup",
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".svg", ".xml", ".txt",
})

# 剧根纯刮削图片附属子目录（如演员头像、附加剧照/背景图目录；内部须经强读核验 100% 为刮削图片/NFO/临时垃圾，绝不含视频或字幕）
SCRAPE_ARTWORK_SUBDIR_NAMES = frozenset({
    ".actors",
    "actors",
    "extrafanart",
    "extrathumbs",
    "backdrops",
})

_SCRAPE_IMAGE_EXT_PATTERN = r"(?:jpg|jpeg|png|webp|avif|bmp|gif|tbn|svg)"
_SCRAPE_AUDIO_EXT_PATTERN = r"(?:mp3|flac|m4a|aac|ogg|wav)"
_SCRAPE_ART_ROLE_PATTERN = (
    r"(?:poster\d*|backdrop\d*|background\d*|fanart\d*|banner\d*|clearlogo\d*|logo\d*|clearart\d*|"
    r"landscape\d*|thumb\d*|folder|cover\d*|default|show|disc\d*|discart\d*|characterart\d*|keyart\d*|theme\d*|"
    r"(?:show)?4k(?:background|backdrop|poster|fanart|banner|landscape|thumb|cover)\d*|"
    r"(?:poster|backdrop|background|fanart|banner|landscape|thumb|cover)[-_]4k)"
)

# 匹配 Emby/Jellyfin/MP/115 刮削原子写中断产生的临时文件（如 .tvshow.nfo.6TlXQz、poster.cpt54r、Emby Guid.NewGuid() 临时刮削 <uuid>.jpg/.nfo）及 AppleDouble (._*)
_SCRAPE_STEM_PATTERN = (
    rf"(?:tvshow|series|season(?:\d+|-specials|-all)?|movie|{_SCRAPE_ART_ROLE_PATTERN}|"
    r"season(?:\d+|-specials|-all)-(?:poster|fanart|backdrop|background|banner|clearlogo|logo|clearart|landscape|thumb|cover|disc|discart|characterart|keyart)\d*)"
)
_UUID_SCRAPE_TEMP_STEM_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_PROTECTED_MEDIA_OR_SUB_EXTS = frozenset({
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".webm", ".iso", ".strm",
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup",
    ".zip", ".rar", ".7z", ".tar", ".gz",
})
_SCRAPE_TEMP_FILE_RE = re.compile(
    rf"(?i)^(?:"
    rf"\._.+|"
    rf"\.{_SCRAPE_STEM_PATTERN}(?:\.[a-z0-9]{{2,6}})?\.[a-z0-9_-]{{4,24}}|"
    rf"{_SCRAPE_STEM_PATTERN}(?:\.(?:nfo|xml|{_SCRAPE_IMAGE_EXT_PATTERN}|{_SCRAPE_AUDIO_EXT_PATTERN}))?\.(?:tmp|temp|bak|(?=[a-z0-9_-]*\d)[a-z0-9_-]{{5,24}})|"
    rf"\.?[{{]?{_UUID_SCRAPE_TEMP_STEM_PATTERN}[}}]?\.(?:nfo|xml|tmp|temp|bak|{_SCRAPE_IMAGE_EXT_PATTERN})(?:\.(?:tmp|temp|bak))?"
    rf")$"
)

# 标准剧根及季级公共刮削元数据文件（含 background / show4kbackground / 4k 海报背景 / 主题音乐等）
_STANDARD_SCRAPE_ASSET_RE = re.compile(
    rf"(?i)^(?:"
    rf"(?:tvshow|series|season(?:\d+|-specials|-all)?|movie)\.(?:nfo|xml)|"
    rf"{_SCRAPE_ART_ROLE_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"season(?:\d+|-specials|-all)-(?:poster|backdrop|background|fanart|banner|clearlogo|logo|clearart|landscape|thumb|cover|disc|discart|characterart|keyart)\d*\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"(?!.*(?<![a-z0-9])s\d{{1,2}}e\d{{1,4}}).+-(?:poster|fanart|banner|logo|clearart|clearlogo|landscape|backdrop|background|thumb|cover|disc|discart|characterart|keyart)\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"theme\d*\.{_SCRAPE_AUDIO_EXT_PATTERN}"
    rf")$"
)


def is_scrape_artwork_subdir(name: str | None) -> bool:
    """判断子目录名是否为标准刮削图片附属子目录（如 .actors / extrafanart / backdrops）。"""
    s = str(name or "").strip().casefold()
    return bool(s and s in SCRAPE_ARTWORK_SUBDIR_NAMES)


def is_emby_extra_subdir(name: str | None) -> bool:
    """判断子目录名是否为 Emby 官方支持的花絮/彩蛋子目录（如 extras / interviews / behind the scenes）。"""
    s = str(name or "").strip().casefold()
    return bool(s and s in EMBY_EXTRA_SUBDIR_NAMES)


def is_ignorable_junk_or_scrape_temp(name: str | None) -> bool:
    """判断是否为操作系统隐藏垃圾或刮削器原子写临时残留文件（如 .DS_Store / Thumbs.db / .tvshow.nfo.6TlXQz / poster.cpt54r）。"""
    s = str(name or "").strip()
    if not s:
        return False
    if s.casefold() in _IGNORABLE_JUNK_NAMES:
        return True
    ext = posixpath.splitext(s)[1].lower()
    if ext in _PROTECTED_MEDIA_OR_SUB_EXTS:
        return False
    return bool(_SCRAPE_TEMP_FILE_RE.match(s))


def is_standard_scrape_asset(name: str | None) -> bool:
    """判断是否为标准剧根或季级公共刮削元数据文件（tvshow.nfo / season.nfo / poster / backdrop / fanart 等）。"""
    s = str(name or "").strip()
    if not s:
        return False
    return bool(_STANDARD_SCRAPE_ASSET_RE.match(s))


def is_disposable_legacy_aux_file(name: str | None) -> bool:
    """判断历史遗留「合并保留」目录内的文件是否属于可安全销毁的纯刮削/临时垃圾文件（严禁包含视频、字幕、STRM 或未知二进制）。"""
    s = str(name or "").strip()
    if not s:
        return False
    if is_ignorable_junk_or_scrape_temp(s):
        return True
    ext = posixpath.splitext(s)[1].lower()
    return ext in _AUX_EXTENSIONS


async def mark_verified_auxiliary_folders(files, client):
    result = [dict(f) for f in files]

    async def verify_legacy_aux(path, depth, budget):
        if depth > 3 or budget[0] <= 0:
            return False
        children = await client.list_files(path, force_refresh=True)
        if not isinstance(children, list):
            return False
        for child in children:
            budget[0] -= 1
            child_path = str(child.get("path") or "")
            if budget[0] < 0 or not child_path.startswith(path.rstrip("/") + "/"):
                return False
            if child.get("isDirectory"):
                if not await verify_legacy_aux(child_path, depth + 1, budget):
                    return False
            elif not is_disposable_legacy_aux_file(child.get("name", "")):
                return False
        return True

    async def verify_emby_extras(path, budget):
        if budget[0] <= 0:
            return False
        children = await client.list_files(path, force_refresh=True)
        if not isinstance(children, list):
            return False
        for child in children:
            budget[0] -= 1
            child_path = str(child.get("path") or "")
            if budget[0] < 0 or not child_path.startswith(path.rstrip("/") + "/"):
                return False
            if child.get("isDirectory"):
                return False
            cname = str(child.get("name") or "")
            if is_ignorable_junk_or_scrape_temp(cname):
                continue
            ext = posixpath.splitext(cname)[1].lower()
            if ext not in _EMBY_EXTRA_ALLOWED_EXTS:
                return False
        return True

    for item in result:
        item.pop("verified_auxiliary_only", None)
        item.pop("emby_extra_folder", None)
        if not item.get("isDirectory") or not item.get("path"):
            continue
        dname = str(item.get("name") or "")
        if dname == "合并保留":
            try:
                item["verified_auxiliary_only"] = await verify_legacy_aux(item["path"], 0, [500])
            except Exception:
                item["verified_auxiliary_only"] = False
        elif is_emby_extra_subdir(dname):
            try:
                ok_extra = await verify_emby_extras(item["path"], [500])
                item["verified_auxiliary_only"] = ok_extra
                item["emby_extra_folder"] = ok_extra
            except Exception:
                item["verified_auxiliary_only"] = False
    return result
