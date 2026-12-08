"""Validate legacy auxiliary folders and Emby official extras folders by contents, never by directory name alone."""

from __future__ import annotations

import posixpath
import re

_AUX_EXTENSIONS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".svg", ".xml", ".txt"}
_SCRAPE_AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav", ".wma", ".opus"}
KNOWN_PUBLIC_ASSET_EXTS = (_AUX_EXTENSIONS - {".txt"}) | _SCRAPE_AUDIO_EXTENSIONS

_IGNORABLE_JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

# Emby / Jellyfin 官方标准季级或剧级花絮子目录名称（内部存放合法花絮视频与伴生刮削文件，不占用正片集号）
EMBY_EXTRA_SUBDIR_NAMES = frozenset({
    "extras",
    "specials",
    "behind the scenes",
    "behind-the-scenes",
    "deleted scenes",
    "deleted-scenes",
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

# 剧根纯刮削附属子目录（如演员头像、附加剧照/背景图、Emby 官方主题曲目录；内部须经强读核验 100% 为允许资产/临时垃圾，绝不含视频或字幕）
SCRAPE_ARTWORK_SUBDIR_NAMES = frozenset({
    ".actors",
    "actors",
    "extrafanart",
    "extrathumbs",
    "backdrops",
    "theme-music",
})
_SCRAPE_AUDIO_SUBDIR_NAMES = frozenset({"theme-music"})

_SCRAPE_IMAGE_EXT_PATTERN = r"(?:jpg|jpeg|png|webp|avif|bmp|gif|tbn|svg)"
_SCRAPE_AUDIO_EXT_PATTERN = r"(?:mp3|flac|m4a|aac|ogg|wav|wma|opus)"
_SCRAPE_MULTI_INDEX_PATTERN = r"(?:[-_]?\d{1,3})?"
_SCRAPE_SIMPLE_ROLE_WORDS = (
    r"poster|backdrop|background|fanart|art|banner|clearlogo|logo|clearart|"
    r"landscape|thumb|folder|cover|default|show|movie|season|disc|discart|cdart|"
    r"characterart|keyart|box|boxrear|menu|square"
)
_SCRAPE_ART_ROLE_PATTERN = (
    rf"(?:(?:{_SCRAPE_SIMPLE_ROLE_WORDS}){_SCRAPE_MULTI_INDEX_PATTERN}|"
    rf"(?:show)?4k(?:background|backdrop|poster|fanart|banner|landscape|thumb|cover|clearlogo|logo|clearart){_SCRAPE_MULTI_INDEX_PATTERN}|"
    rf"(?:poster|backdrop|background|fanart|banner|landscape|thumb|cover|clearlogo|logo|clearart)[-_]4k{_SCRAPE_MULTI_INDEX_PATTERN}|"
    rf"theme{_SCRAPE_MULTI_INDEX_PATTERN})"
)
_SCRAPE_SEASON_PREFIX_ROLE_PATTERN = (
    rf"season(?:\d+|-specials|-all)-(?:{_SCRAPE_SIMPLE_ROLE_WORDS}){_SCRAPE_MULTI_INDEX_PATTERN}"
)
_SCRAPE_META_STEM_PATTERN = r"(?:tvshow|series|season(?:\d+|-specials|-all)?|movie)"

# 匹配 Emby/Jellyfin/MP/115 刮削原子写中断产生的临时文件（如 .tvshow.nfo.6TlXQz、poster.cpt54r、Emby Guid.NewGuid() 临时刮削 <uuid>.jpg/.nfo）及 AppleDouble (._*)
_SCRAPE_STEM_PATTERN = rf"(?:{_SCRAPE_META_STEM_PATTERN}|{_SCRAPE_ART_ROLE_PATTERN}|{_SCRAPE_SEASON_PREFIX_ROLE_PATTERN})"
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

# 匹配 115 / CloudDrive2 / Windows / macOS / Emby 重名冲突自动生成的标准刮削资产编号/副本文件
# （如 fanart(1).jpg、fanart (1).jpg、fanart（1）.jpg、fanart-1(1).jpg、tvshow(1).nfo、poster - 副本.jpg、season01-poster(1).jpg）
# 严格限定仅命中标准刮削词干 + 1~3 位副本序号/副本标记，绝不归类为标准资产迁入归档库，亦绝不放行视频/字幕/非刮削图片或 4 位年份
_DUP_COPY_SUFFIX_PATTERN = r"(?:\s*[(\（]\d{1,3}[)\）]|\s*-\s*副本(?:\s*[(\（]\d{1,3}[)\）])?|\s+copy(?:\s+\d{1,3})?)"
_DUPLICATE_SCRAPE_COPY_RE = re.compile(
    rf"(?i)^(?:"
    rf"{_SCRAPE_META_STEM_PATTERN}{_DUP_COPY_SUFFIX_PATTERN}\.(?:nfo|xml)|"
    rf"{_SCRAPE_ART_ROLE_PATTERN}{_DUP_COPY_SUFFIX_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"{_SCRAPE_SEASON_PREFIX_ROLE_PATTERN}{_DUP_COPY_SUFFIX_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"(?!.*(?<![a-z0-9])s\d{{1,2}}e\d{{1,4}}).+-(?:{_SCRAPE_SIMPLE_ROLE_WORDS}){_SCRAPE_MULTI_INDEX_PATTERN}{_DUP_COPY_SUFFIX_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"theme{_SCRAPE_MULTI_INDEX_PATTERN}{_DUP_COPY_SUFFIX_PATTERN}\.{_SCRAPE_AUDIO_EXT_PATTERN}"
    rf")$"
)

# 标准剧根及季级公共刮削元数据文件（完整对齐 Emby 官方 TV/Movie Naming：poster/folder/cover/default/show/season/movie、
# backdrop/fanart/background/art 含连字符多图编号、clearlogo/logo/clearart/banner/landscape/thumb/disc/discart/cdart/box/menu/square、
# seasonXX-*、4K 变体及 theme 主题音频）
_STANDARD_SCRAPE_ASSET_RE = re.compile(
    rf"(?i)^(?:"
    rf"{_SCRAPE_META_STEM_PATTERN}\.(?:nfo|xml)|"
    rf"{_SCRAPE_ART_ROLE_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"{_SCRAPE_SEASON_PREFIX_ROLE_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"(?!.*(?<![a-z0-9])s\d{{1,2}}e\d{{1,4}}).+-(?:{_SCRAPE_SIMPLE_ROLE_WORDS}){_SCRAPE_MULTI_INDEX_PATTERN}\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"theme{_SCRAPE_MULTI_INDEX_PATTERN}\.{_SCRAPE_AUDIO_EXT_PATTERN}"
    rf")$"
)


def is_scrape_artwork_subdir(name: str | None) -> bool:
    """判断子目录名是否为标准刮削附属子目录（如 .actors / extrafanart / backdrops / theme-music）。"""
    s = str(name or "").strip().casefold()
    return bool(s and s in SCRAPE_ARTWORK_SUBDIR_NAMES)


def allowed_extensions_for_scrape_subdir(name: str | None) -> set[str]:
    """按 Emby 官方子目录用途返回安全扩展名白名单：theme-music 额外允许主题音频，其余图片目录严格仅允许图片/NFO/XML/TXT（绝不含视频或字幕）。"""
    s = str(name or "").strip().casefold()
    if s in _SCRAPE_AUDIO_SUBDIR_NAMES:
        return set(KNOWN_PUBLIC_ASSET_EXTS | {".txt"})
    return set(_AUX_EXTENSIONS)


def is_emby_extra_subdir(name: str | None) -> bool:
    """判断子目录名是否为 Emby 官方支持的花絮/彩蛋子目录（如 extras / deleted scenes / interviews / behind the scenes）。"""
    s = str(name or "").strip().casefold()
    return bool(s and s in EMBY_EXTRA_SUBDIR_NAMES)


def is_ignorable_junk_or_scrape_temp(name: str | None) -> bool:
    """判断是否为操作系统隐藏垃圾、刮削器原子写临时残留或重名冲突生成的标准刮削副本（如 .DS_Store / poster.cpt54r / <uuid>.jpg / fanart(1).jpg）。"""
    s = str(name or "").strip()
    if not s:
        return False
    if s.casefold() in _IGNORABLE_JUNK_NAMES:
        return True
    ext = posixpath.splitext(s)[1].lower()
    if ext in _PROTECTED_MEDIA_OR_SUB_EXTS:
        return False
    return bool(_SCRAPE_TEMP_FILE_RE.match(s) or _DUPLICATE_SCRAPE_COPY_RE.match(s))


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
