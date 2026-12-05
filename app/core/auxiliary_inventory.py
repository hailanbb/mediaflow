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

_SCRAPE_IMAGE_EXT_PATTERN = r"(?:jpg|jpeg|png|webp|avif|bmp|gif|tbn|svg)"

# 剧根与季外壳公共附件分类及保全规则版本（规则更新后旧预览令牌自动失效，须重新生成预览）
ROOT_ATTACHMENT_RULES_VERSION = "v2.6.13"

# 匹配 Emby/Jellyfin/MP/115 刮削原子写中断产生的临时文件（如 .tvshow.nfo.6TlXQz、poster.cpt54r、Emby Guid.NewGuid() 临时刮削 <uuid>.jpg/.nfo）及 AppleDouble (._*)
_SCRAPE_STEM_PATTERN = (
    r"(?:tvshow|series|season(?:\d+|-specials|-all)?|movie|poster|fanart\d*|backdrop\d*|background|show4kbackground|"
    r"banner|logo|clearlogo|clearart|landscape|thumb|folder|disc|characterart|keyart|theme|"
    r"season(?:\d+|-specials|-all)-(?:poster|fanart|backdrop|background|banner|clearlogo|logo|clearart|landscape|thumb))"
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
    rf"{_SCRAPE_STEM_PATTERN}(?:\.(?:nfo|xml|{_SCRAPE_IMAGE_EXT_PATTERN}))?\.(?:tmp|temp|bak|(?=[a-z0-9_-]*\d)[a-z0-9_-]{{5,24}})|"
    rf"\.?[{{]?{_UUID_SCRAPE_TEMP_STEM_PATTERN}[}}]?\.(?:nfo|xml|tmp|temp|bak|{_SCRAPE_IMAGE_EXT_PATTERN})(?:\.(?:tmp|temp|bak))?"
    rf")$"
)

# 标准剧根及季级公共刮削元数据文件（精确兼容 background / show4kbackground 图片，禁止泛化为任意 *background* 或非图片扩展名）
_STANDARD_SCRAPE_ASSET_RE = re.compile(
    rf"(?i)^(?:"
    rf"(?:tvshow|series|season(?:\d+|-specials|-all)?|movie)\.(?:nfo|xml)|"
    rf"(?:poster|backdrop\d*|background|show4kbackground|fanart\d*|banner|clearlogo|logo|clearart|landscape|thumb|folder|disc|characterart|keyart|theme)\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"season(?:\d+|-specials|-all)-(?:poster|backdrop|background|fanart|banner|clearlogo|logo|clearart|landscape|thumb)\.{_SCRAPE_IMAGE_EXT_PATTERN}|"
    rf"(?!.*(?<![a-z0-9])s\d{{1,2}}e\d{{1,4}}).+-(?:poster|fanart|banner|logo|clearart|clearlogo|landscape|backdrop)\.{_SCRAPE_IMAGE_EXT_PATTERN}"
    rf")$"
)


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
    """判断历史遗留「合并保留」专属子目录内的文件是否属于可安全销毁的纯刮削/临时垃圾文件（严禁用于源剧根顶层未知附件判断）。"""
    s = str(name or "").strip()
    if not s:
        return False
    if is_ignorable_junk_or_scrape_temp(s):
        return True
    ext = posixpath.splitext(s)[1].lower()
    return ext in _AUX_EXTENSIONS


def extract_item_content_hash(item: dict | None) -> str:
    """提取云盘目录项可能携带的内容摘要字段（无摘要时返回空串，绝不用文件 ID 或修改时间冒充内容哈希）。"""
    if not isinstance(item, dict):
        return ""
    for key in ("sha256", "sha1", "md5", "file_hash", "content_hash", "hash"):
        val = str(item.get(key) or "").strip().lower()
        if len(val) >= 16:
            return f"{key}:{val}"
    return ""


def classify_root_attachment_pair(
    src_item: dict,
    arc_item: dict | None = None,
    *,
    is_active_dl: bool = False,
    is_media_or_sub: bool = False,
) -> dict:
    """统一分类源剧根（或季外壳）附件及其与归档剧根同名文件的保全关系（v2.6.13 单一事实源）。

    返回 kind 枚举：
    - blocked_active_download: 活跃下载临时文件（如 .!qb / .aria2 / .part）
    - blocked_media_or_sub: 视频或外挂字幕文件
    - ignorable_temp: 系统隐藏垃圾或刮削器原子写临时残留文件
    - unknown_attachment: 未纳入公共刮削资产规则的未知文件（含未知 .jpg / .txt / .nfo / .pdf / .zip）
    - zero_byte_invalid: 0 字节损坏刮削文件
    - missing_migrate: 归档缺同名标准公共资产（size > 0），应原名迁移保全
    - same_content_verified: 同名同大小且具备双端一致内容哈希
    - same_size_unverified: 同名同大小但缺少内容哈希证据（不能单凭大小宣称内容相同）
    - same_name_conflict: 同名但大小不同或内容哈希不同（默认保留双方，严禁覆盖或默认删源）
    """
    fname = str((src_item or {}).get("name") or "").strip()
    src_size = int((src_item or {}).get("size") or 0)
    arc_size = int(arc_item.get("size") or 0) if isinstance(arc_item, dict) else None

    if is_active_dl:
        return {
            "kind": "blocked_active_download",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": False,
        }
    if is_media_or_sub:
        return {
            "kind": "blocked_media_or_sub",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": False,
        }
    if is_ignorable_junk_or_scrape_temp(fname):
        return {
            "kind": "ignorable_temp",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": True,
        }
    if not is_standard_scrape_asset(fname):
        return {
            "kind": "unknown_attachment",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": False,
        }
    if src_size <= 0:
        return {
            "kind": "zero_byte_invalid",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": False,
        }
    if arc_item is None:
        return {
            "kind": "missing_migrate",
            "name": fname,
            "source_size": src_size,
            "target_size": None,
            "content_verified": False,
        }

    src_hash = extract_item_content_hash(src_item)
    arc_hash = extract_item_content_hash(arc_item)
    if src_size != arc_size or (src_hash and arc_hash and src_hash != arc_hash):
        return {
            "kind": "same_name_conflict",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": False,
            "hash_mismatch": bool(src_hash and arc_hash and src_hash != arc_hash),
        }
    if src_hash and arc_hash and src_hash == arc_hash:
        return {
            "kind": "same_content_verified",
            "name": fname,
            "source_size": src_size,
            "target_size": arc_size,
            "content_verified": True,
        }
    return {
        "kind": "same_size_unverified",
        "name": fname,
        "source_size": src_size,
        "target_size": arc_size,
        "content_verified": False,
    }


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
