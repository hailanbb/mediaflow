"""同一 TMDB ID 多目录索引、异名目录判定、组级确认与安全门禁模块。"""

from __future__ import annotations

import hashlib
import inspect as _inspect
import json
import posixpath
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.directory_group import DirectoryGroup
from app.models.metadata_cache import MetadataCache
from app.models.season import SeasonRecord

_TMDB_TAG_RE = re.compile(r"\[tmdbid[=:](\d+)\]", re.IGNORECASE)


def extract_dir_tmdb_id(name: str | None) -> str:
    """从剧集目录名提取显式标注的 TMDB ID。"""
    if not name:
        return ""
    m = _TMDB_TAG_RE.search(str(name))
    return m.group(1) if m else ""


def normalize_dir_path(path: str | None) -> str:
    """统一目录路径格式，消除尾斜杠、多余分隔符与 Unicode 组合字符差异。"""
    if not path:
        return ""
    raw = unicodedata.normalize("NFC", str(path).strip()).rstrip("/")
    if not raw:
        return "/"
    return posixpath.normpath(raw)


def normalize_dir_basename(name: str | None) -> str:
    """归一化目录 basename，忽略 [tmdbid=...]、年份、大小写、全半角、空格与标点。"""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", str(name).strip())
    s = re.sub(r"\[tmdbid[=:]\d+\]", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\{tmdb[-=:]\d+\}", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[)）]", " ", s)
    s = re.sub(r"[\W_]+", "", s)
    return s.casefold()


def is_substantive_alias_dir(name_a: str | None, name_b: str | None) -> bool:
    """判断两个目录名是否存在实质性别名差异（忽略大小写/全半角/空格/标点/年份/TMDB标签）。"""
    na = normalize_dir_basename(name_a)
    nb = normalize_dir_basename(name_b)
    if not na or not nb:
        return False
    return na != nb


def resolve_effective_top_show_path(
    show_path: str | None,
    source_root: str = "",
    archive_root: str = "",
) -> str:
    """若剧集目录嵌套在具有相同显式 [tmdbid=ID] 的外层祖父/父剧集目录内（如《死亡游戏》同 ID 多套一层），
    返回最外层同 ID 顶层剧根规范路径；仅限显式同 ID 证据，绝不凭片名相似自动折叠不同作品 (R4 / P1.2 / A08)。
    """
    norm_show = normalize_dir_path(show_path)
    if not norm_show or norm_show == "/":
        return norm_show
    leaf_tid = extract_dir_tmdb_id(posixpath.basename(norm_show))
    if not leaf_tid:
        return norm_show

    matched_root = ""
    for root in (source_root, archive_root):
        nr = normalize_dir_path(root)
        if nr and nr != "/" and norm_show.startswith(nr + "/"):
            matched_root = nr
            break

    # 自顶向下扫描受控根（或绝对路径第 2 层起）至父目录，寻找首个携带相同显式 TMDB ID 的外层目录
    parts = norm_show.strip("/").split("/")
    root_depth = len(matched_root.strip("/").split("/")) if matched_root else 1
    for idx in range(root_depth, len(parts) - 1):
        cand_name = parts[idx]
        if extract_dir_tmdb_id(cand_name) == leaf_tid:
            return "/" + "/".join(parts[: idx + 1])
    return norm_show


def resolve_category_key(show_path: str, source_root: str = "", archive_root: str = "") -> str:
    """计算剧集目录所属的相对分类键（自动对齐同 ID 嵌套目录的真实顶层归属，隔离不同分类）。"""
    eff_show = resolve_effective_top_show_path(show_path, source_root, archive_root)
    parent = posixpath.dirname(eff_show)
    for root in (source_root, archive_root):
        norm_root = normalize_dir_path(root)
        if norm_root and norm_root != "/" and (parent == norm_root or parent.startswith(norm_root + "/")):
            rel = parent[len(norm_root):].lstrip("/")
            return f"cat:{rel or '_root_'}"
    return f"parent:{posixpath.basename(parent) or parent}"


def build_physical_dir_entry(
    *,
    side: str,
    category: str,
    show_path: str,
    tmdb_id: str | int,
    stable_id: str = "",
    seasons: list[int] | None = None,
    episodes_by_season: dict[str, list[int]] | None = None,
) -> dict[str, Any]:
    """构建单条物理剧集目录索引记录。"""
    norm_path = normalize_dir_path(show_path)
    raw_name = posixpath.basename(norm_path)
    return {
        "side": side,
        "category": category,
        "norm_path": norm_path,
        "raw_name": raw_name,
        "stable_id": str(stable_id or "").strip(),
        "tmdb_id": str(tmdb_id),
        "seasons": sorted({int(s) for s in (seasons or [])}),
        "episodes_by_season": {
            str(k): sorted({int(e) for e in v})
            for k, v in (episodes_by_season or {}).items()
        },
    }


def merge_physical_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (side, norm_path) 与相同非空 stable_id 去重合并目录索引条目，合并季集覆盖。"""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    stable_seen: dict[tuple[str, str], tuple[str, str]] = {}

    for ent in entries:
        side = str(ent.get("side") or "source")
        norm_path = normalize_dir_path(ent.get("norm_path") or "")
        if not norm_path:
            continue
        sid = str(ent.get("stable_id") or "").strip()
        if sid and (side, sid) in stable_seen:
            key = stable_seen[(side, sid)]
        else:
            key = (side, norm_path)
            if sid:
                stable_seen[(side, sid)] = key

        existing = by_key.get(key)
        if existing is None:
            by_key[key] = {
                "side": side,
                "category": str(ent.get("category") or ""),
                "norm_path": norm_path,
                "raw_name": str(ent.get("raw_name") or posixpath.basename(norm_path)),
                "stable_id": sid,
                "tmdb_id": str(ent.get("tmdb_id") or ""),
                "seasons": sorted({int(s) for s in (ent.get("seasons") or [])}),
                "episodes_by_season": {
                    str(k): sorted({int(e) for e in v})
                    for k, v in (ent.get("episodes_by_season") or {}).items()
                },
            }
        else:
            existing["seasons"] = sorted(
                set(existing["seasons"]) | {int(s) for s in (ent.get("seasons") or [])}
            )
            ep_map = existing["episodes_by_season"]
            for k, vals in (ent.get("episodes_by_season") or {}).items():
                ep_map[str(k)] = sorted(set(ep_map.get(str(k), [])) | {int(e) for e in vals})
            if sid and not existing.get("stable_id"):
                existing["stable_id"] = sid
            # 若同一 stable_id 发生路径改名，保留最新路径
            if sid and norm_path != existing["norm_path"]:
                existing["norm_path"] = norm_path
                existing["raw_name"] = posixpath.basename(norm_path)
    return list(by_key.values())


_DIR_SEASON_PATTERNS = [
    re.compile(r"[Ss]eason\s*(\d+)", re.IGNORECASE),
    re.compile(r"[Ss](\d{1,2})(?:\s|$|[-_])"),
    re.compile(r"第\s*(\d+)\s*季"),
]


def _extract_dir_season_num(dirname: str) -> int | None:
    if not dirname or _TMDB_TAG_RE.search(dirname):
        return None
    label = re.sub(r"\s*[（(]\d{4}[)）]$", "", str(dirname).strip())
    if label != str(dirname).strip() and not any(p.fullmatch(label) for p in _DIR_SEASON_PATTERNS):
        return None
    for pat in _DIR_SEASON_PATTERNS:
        m = pat.search(label)
        if m:
            sn = int(m.group(1))
            return sn if sn > 0 else None
    return None


async def probe_archive_entry_seasons(
    cd2_client: Any,
    show_path: str,
) -> tuple[list[int], dict[str, list[int]]]:
    """轻量探测归档剧集目录下实际已存的季度子目录与正片集号（仅读一层季目录，异常静默降级）。"""
    norm_show = normalize_dir_path(show_path)
    if not cd2_client or not norm_show or norm_show == "/":
        return [], {}
    try:
        items = await cd2_client.list_files(norm_show)
    except Exception:
        return [], {}
    if not isinstance(items, list):
        return [], {}

    from app.core.episode_parser import is_video_file, parse_episode

    seasons_found: set[int] = set()
    ep_map: dict[str, list[int]] = {}
    season_dirs: list[tuple[int, str]] = []
    flat_eps: set[int] = set()

    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "")
        if it.get("isDirectory"):
            sn = _extract_dir_season_num(name)
            if sn is not None:
                seasons_found.add(sn)
                sp = normalize_dir_path(it.get("path") or f"{norm_show}/{name}")
                season_dirs.append((sn, sp))
        elif is_video_file(name):
            ep = parse_episode(name, str(it.get("path") or f"{norm_show}/{name}"), int(it.get("size") or 0))
            if ep and ep.episode_numbers:
                eff_sn = int(ep.season_number or 1)
                if eff_sn > 0:
                    seasons_found.add(eff_sn)
                    cur = set(ep_map.get(str(eff_sn), []))
                    cur.update(int(x) for x in ep.episode_numbers if int(x) > 0)
                    ep_map[str(eff_sn)] = sorted(cur)
                else:
                    flat_eps.update(int(x) for x in ep.episode_numbers if int(x) > 0)

    if flat_eps and not season_dirs and 1 not in seasons_found:
        seasons_found.add(1)
        ep_map["1"] = sorted(flat_eps)

    for sn, sp in season_dirs[:8]:
        try:
            sub_items = await cd2_client.list_files(sp)
        except Exception:
            continue
        if not isinstance(sub_items, list):
            continue
        eps: set[int] = set(ep_map.get(str(sn), []))
        for sit in sub_items:
            if not isinstance(sit, dict) or sit.get("isDirectory"):
                continue
            sname = str(sit.get("name") or "")
            if not is_video_file(sname):
                continue
            ep = parse_episode(sname, str(sit.get("path") or f"{sp}/{sname}"), int(sit.get("size") or 0))
            if ep and ep.episode_numbers:
                if ep.season_number is None or int(ep.season_number) in (0, sn):
                    eps.update(int(x) for x in ep.episode_numbers if int(x) > 0)
        if eps:
            ep_map[str(sn)] = sorted(eps)

    return sorted(seasons_found), ep_map


def compute_group_paths_signature(entries: list[dict[str, Any]]) -> str:
    """生成目录集合签名；若新增第 3 个目录、路径缺失或 stable_id 变化则签名立即失效。"""
    canonical = sorted(
        (
            str(e.get("side") or ""),
            normalize_dir_path(e.get("norm_path") or ""),
            str(e.get("stable_id") or ""),
        )
        for e in entries
    )
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _derive_archive_show_path(
    show_path: str,
    category: str = "",
    source_root: str = "",
    archive_root: str = "",
) -> str:
    """将源端剧集目录路径映射为归档库下的对应剧集目标目录（仅推导字符串，不触盘）。"""
    norm_show = normalize_dir_path(show_path)
    norm_src = normalize_dir_path(source_root) if source_root else ""
    norm_arc = normalize_dir_path(archive_root) if archive_root else ""
    if not norm_arc or norm_arc == "/":
        return norm_show
    if norm_src and norm_src != "/" and (norm_show == norm_src or norm_show.startswith(norm_src + "/")):
        rel = norm_show[len(norm_src):].lstrip("/")
        return normalize_dir_path(f"{norm_arc}/{rel}")
    base_name = posixpath.basename(norm_show)
    if category.startswith("cat:"):
        rel_cat = "" if category == "cat:_root_" else category[4:].strip("/")
        return normalize_dir_path(f"{norm_arc}/{rel_cat}/{base_name}" if rel_cat else f"{norm_arc}/{base_name}")
    return normalize_dir_path(f"{norm_arc}/{base_name}")


def build_directory_group_target_options(
    entries: list[dict[str, Any]],
    *,
    category: str = "",
    tmdb_id: str = "",
    tmdb_meta: dict[str, Any] | None = None,
    source_root: str = "",
    archive_root: str = "",
) -> dict[str, Any]:
    """构建可供前端单选勾选的归档目标候选列表，并自动识别与 TMDB 官网页面名称一致的默认推荐项。"""
    meta = tmdb_meta if isinstance(tmdb_meta, dict) else {}
    canonical_title = str(meta.get("name") or "").strip()
    canonical_original = str(meta.get("original_name") or "").strip()
    canonical_year = str(meta.get("first_air_date") or "")[:4].strip()
    canonical_norm = normalize_dir_basename(canonical_title)

    by_target: dict[str, dict[str, Any]] = {}

    def _matches_tmdb(raw_name: str) -> bool:
        if not canonical_title:
            return False
        base = str(raw_name or "").strip()
        if not base:
            return False
        clean_title = normalize_dir_basename(base)
        if canonical_norm and clean_title and clean_title == canonical_norm:
            return True
        return base.casefold() == canonical_title.casefold()

    for ent in entries:
        if ent.get("side") != "archive":
            continue
        tpath = normalize_dir_path(ent.get("norm_path") or "")
        if not tpath:
            continue
        rname = str(ent.get("raw_name") or posixpath.basename(tpath))
        by_target[tpath] = {
            "target_path": tpath,
            "raw_name": rname,
            "option_kind": "existing_archive",
            "option_label": "归档库现有目录",
            "exists_in_archive": True,
            "source_show_paths": [],
            "seasons": sorted({int(s) for s in (ent.get("seasons") or [])}),
            "matches_tmdb_page": _matches_tmdb(rname),
            "is_recommended": False,
        }

    for ent in entries:
        if ent.get("side") != "source":
            continue
        spath = normalize_dir_path(ent.get("norm_path") or "")
        if not spath:
            continue
        rname = str(ent.get("raw_name") or posixpath.basename(spath))
        derived = _derive_archive_show_path(
            spath,
            category=category or str(ent.get("category") or ""),
            source_root=source_root,
            archive_root=archive_root,
        )
        if not derived:
            continue
        existing = by_target.get(derived)
        if existing is not None:
            if spath not in existing["source_show_paths"]:
                existing["source_show_paths"].append(spath)
            existing["seasons"] = sorted(
                set(existing["seasons"]) | {int(s) for s in (ent.get("seasons") or [])}
            )
            if _matches_tmdb(rname):
                existing["matches_tmdb_page"] = True
        else:
            by_target[derived] = {
                "target_path": derived,
                "raw_name": rname,
                "option_kind": "from_source_name",
                "option_label": "按源端目录名归档",
                "exists_in_archive": False,
                "source_show_paths": [spath],
                "seasons": sorted({int(s) for s in (ent.get("seasons") or [])}),
                "matches_tmdb_page": _matches_tmdb(rname),
                "is_recommended": False,
            }

    candidates = list(by_target.values())
    if canonical_title and not any(c["matches_tmdb_page"] for c in candidates):
        parent_dir = posixpath.dirname(candidates[0]["target_path"]) if candidates else ""
        if parent_dir:
            yr_part = f" ({canonical_year})" if canonical_year.isdigit() else ""
            tid_part = f" [tmdbid={tmdb_id}]" if str(tmdb_id).isdigit() else ""
            synth_name = f"{canonical_title}{yr_part}{tid_part}"
            synth_path = normalize_dir_path(f"{parent_dir}/{synth_name}")
            if synth_path not in by_target:
                candidates.append(
                    {
                        "target_path": synth_path,
                        "raw_name": synth_name,
                        "option_kind": "tmdb_canonical_new",
                        "option_label": "TMDB 官网正名标准目录",
                        "exists_in_archive": False,
                        "source_show_paths": [],
                        "seasons": [],
                        "matches_tmdb_page": True,
                        "is_recommended": False,
                    }
                )

    existing_arc_count = sum(1 for c in candidates if c.get("exists_in_archive"))
    if existing_arc_count == 1:
        for c in candidates:
            if not c.get("exists_in_archive"):
                c["option_label"] = "按此名称统一（自动改名归档库旧异名目录）"

    def _pick_priority(c: dict[str, Any]) -> tuple[int, int, str]:
        # 优先：与 TMDB 官网当前页面名称一致（合并与归档执行会自动将唯一旧异名归档目录原地改名对齐，零分裂）；同匹配度下优先归档库现有目录
        return (
            0 if c["matches_tmdb_page"] else 1,
            0 if c["exists_in_archive"] else 1,
            c["target_path"],
        )

    candidates.sort(key=_pick_priority)
    suggested_target = candidates[0]["target_path"] if candidates else ""
    for c in candidates:
        c["is_recommended"] = bool(suggested_target and c["target_path"] == suggested_target)

    return {
        "canonical_tmdb_title": canonical_title,
        "canonical_tmdb_original_name": canonical_original,
        "canonical_tmdb_year": canonical_year,
        "candidate_targets": candidates,
        "suggested_target_path": suggested_target,
    }


def classify_tmdb_directory_group(
    entries: list[dict[str, Any]],
    *,
    tmdb_meta: dict[str, Any] | None = None,
    source_root: str = "",
    archive_root: str = "",
) -> dict[str, Any] | None:
    """根据同分类同 TMDB ID 下的物理目录集合判定是否需要生成组级复核/确认。"""
    merged = merge_physical_entries(entries)
    if not merged:
        return None
    tmdb_id = str(merged[0].get("tmdb_id") or "")
    category = str(merged[0].get("category") or "")
    if not tmdb_id:
        return None

    source_entries = sorted(
        [e for e in merged if e["side"] == "source"],
        key=lambda x: x["norm_path"],
    )
    archive_entries = sorted(
        [e for e in merged if e["side"] == "archive"],
        key=lambda x: x["norm_path"],
    )

    group_kind = ""
    title = ""

    if len(source_entries) >= 2:
        group_kind = "multi_source_dirs"
        title = "同一作品有多个目录"
    elif len(archive_entries) >= 2:
        group_kind = "multi_archive_dirs"
        title = "同一作品在归档库有多个目录"
    elif len(source_entries) == 1 and len(archive_entries) == 1:
        if is_substantive_alias_dir(source_entries[0]["raw_name"], archive_entries[0]["raw_name"]):
            group_kind = "alias_dir_confirm"
            title = "同 ID 异名目录"
        else:
            return None
    else:
        # 仅 1 个源端目录且无物理归档目录（只有计算出的预期目标路径）时，不报警
        return None

    all_entries = source_entries + archive_entries
    season_nums: set[int] = set()
    for e in all_entries:
        season_nums.update(int(s) for s in (e.get("seasons") or []))

    settings = get_settings()
    opts = build_directory_group_target_options(
        all_entries,
        category=category,
        tmdb_id=tmdb_id,
        tmdb_meta=tmdb_meta,
        source_root=source_root or settings.source_root or "",
        archive_root=archive_root or settings.archive_root or "",
    )

    return {
        "tmdb_id": tmdb_id,
        "category_key": category,
        "group_kind": group_kind,
        "title": title,
        "entries": all_entries,
        "source_count": len(source_entries),
        "archive_count": len(archive_entries),
        "paths_signature": compute_group_paths_signature(all_entries),
        "suggested_target_path": opts["suggested_target_path"],
        "canonical_tmdb_title": opts["canonical_tmdb_title"],
        "canonical_tmdb_original_name": opts["canonical_tmdb_original_name"],
        "canonical_tmdb_year": opts["canonical_tmdb_year"],
        "candidate_targets": opts["candidate_targets"],
        "season_count": len(season_nums),
    }


def _group_kind_label(kind: str) -> str:
    return {
        "multi_source_dirs": "同一作品多源端目录",
        "multi_archive_dirs": "同一作品多归档目录",
        "alias_dir_confirm": "同 ID 异名目录",
    }.get(kind, "多目录组")


def _safe_dt_iso(obj: Any, field_name: str) -> str | None:
    if hasattr(obj, "__dict__"):
        val = obj.__dict__.get(field_name)
    else:
        val = getattr(obj, field_name, None)
    if val is not None and hasattr(val, "isoformat"):
        return val.isoformat()
    return None


def format_episodes_range(episodes: list[int] | set[int]) -> str:
    """压缩展示连续集号（如 E01–E08，E10）。"""
    if not episodes:
        return "无"
    sorted_eps = sorted({int(x) for x in episodes if str(x).isdigit()})
    if not sorted_eps:
        return "无"
    ranges: list[str] = []
    start = sorted_eps[0]
    prev = sorted_eps[0]
    for ep in sorted_eps[1:]:
        if ep == prev + 1:
            prev = ep
        else:
            if start == prev:
                ranges.append(f"E{start:02d}")
            elif prev == start + 1:
                ranges.append(f"E{start:02d}, E{prev:02d}")
            else:
                ranges.append(f"E{start:02d}–E{prev:02d}")
            start = ep
            prev = ep
    if start == prev:
        ranges.append(f"E{start:02d}")
    elif prev == start + 1:
        ranges.append(f"E{start:02d}, E{prev:02d}")
    else:
        ranges.append(f"E{start:02d}–E{prev:02d}")
    return ", ".join(ranges)


def build_group_coverage_matrix(
    group_dict: dict[str, Any],
    season_records: list[Any],
) -> list[dict[str, Any]]:
    """为目录组生成按季度展开的逐路径、逐季覆盖与缺号对照矩阵。"""
    entries = group_dict.get("entries") if isinstance(group_dict.get("entries"), list) else []
    if not entries:
        return []

    status = str(group_dict.get("status") or "")
    confirmed_target = normalize_dir_path(group_dict.get("confirmed_target_path") or "")
    confirmation_mode = str(group_dict.get("confirmation_mode") or "")

    # 仅从与当前组匹配（同 TMDB ID 或路径属于本组）的记录中收集季度与总集数，防止全任务季号污染
    group_tmdb_id = str(group_dict.get("tmdb_id") or "").strip()
    group_show_paths = {
        normalize_dir_path(ent.get("norm_path") or "")
        for ent in entries
        if isinstance(ent, dict) and ent.get("norm_path")
    }

    matched_records: list[Any] = []
    for rec in season_records:
        r_tid = str(getattr(rec, "tmdb_id", "") or "").strip()
        r_sp = normalize_dir_path(getattr(rec, "show_path", "") or "")
        if (group_tmdb_id and r_tid == group_tmdb_id) or (r_sp and r_sp in group_show_paths):
            matched_records.append(rec)

    # 汇总本次任务源端涉及的季度（优先按源端目录与匹配记录，不因归档库历史季膨胀；源端全空时才兜底取归档季）
    seasons_set: set[int] = set()
    for ent in entries:
        if ent.get("side") == "source":
            for s in ent.get("seasons") or []:
                if str(s).isdigit():
                    seasons_set.add(int(s))
    for rec in matched_records:
        if getattr(rec, "season_number", None) is not None:
            seasons_set.add(int(rec.season_number))
    if not seasons_set:
        for ent in entries:
            for s in ent.get("seasons") or []:
                if str(s).isdigit():
                    seasons_set.add(int(s))

    if not seasons_set:
        seasons_set.add(1)

    rec_by_show_and_sn: dict[tuple[str, int], Any] = {}
    total_by_sn: dict[int, int] = {}
    for rec in matched_records:
        sp = normalize_dir_path(getattr(rec, "show_path", "") or "")
        sn = int(getattr(rec, "season_number", 1))
        rec_by_show_and_sn[(sp, sn)] = rec
        tot = int(getattr(rec, "total_episodes", 0) or 0)
        if tot > 0:
            total_by_sn[sn] = tot

    matrix: list[dict[str, Any]] = []
    for sn in sorted(seasons_set):
        tot_eps = total_by_sn.get(sn, 0)
        rows: list[dict[str, Any]] = []

        confirmed_arc_eps: set[int] = set()
        confirmed_target_found = False
        if status == "confirmed" and confirmed_target:
            for ent in entries:
                if ent.get("side") == "archive" and normalize_dir_path(ent.get("norm_path") or "") == confirmed_target:
                    confirmed_target_found = True
                    ep_map = ent.get("episodes_by_season") or {}
                    eps = ep_map.get(str(sn)) or ep_map.get(sn) or []
                    confirmed_arc_eps = {int(x) for x in eps if str(x).isdigit()}

        is_confirmed_target_full = bool(
            confirmed_target_found
            and tot_eps > 0
            and len(confirmed_arc_eps) >= tot_eps
            and set(range(1, tot_eps + 1)) <= confirmed_arc_eps
        )

        # 1. 源端行
        for ent in entries:
            if ent.get("side") != "source":
                continue
            src_path = normalize_dir_path(ent.get("norm_path") or "")
            rec = rec_by_show_and_sn.get((src_path, sn))
            ep_map = ent.get("episodes_by_season") or {}
            ent_seasons = {int(s) for s in (ent.get("seasons") or []) if str(s).isdigit()}
            ent_eps = set(int(x) for x in (ep_map.get(str(sn)) or ep_map.get(sn) or []) if str(x).isdigit())
            if rec and not ent_eps:
                try:
                    re_json = json.loads(getattr(rec, "recognized_episodes_json", "[]") or "[]")
                    ent_eps = {int(x) for x in re_json if str(x).isdigit()}
                except Exception:
                    pass

            # 该源端目录本身不含本季（无季记录且无本季集号），跳过，避免多季目录组产生笛卡尔积假行
            if rec is None and sn not in ent_seasons and not ent_eps:
                continue

            can_delete = False
            delete_reason = ""
            if status != "confirmed":
                delete_reason = "点击右侧「确认归档目标」"
            elif confirmation_mode == "intentional_coexist":
                delete_reason = "已标记有意共存，保留源端"
            elif not confirmed_target_found:
                delete_reason = "已确认的归档目标在归档库中尚未实际创建"
            elif not is_confirmed_target_full:
                delete_reason = f"已确认归档目标未全季齐全（现有 {len(confirmed_arc_eps)}/{tot_eps or '?'} 集）"
            elif ent_eps and not (ent_eps <= confirmed_arc_eps):
                diff = sorted(ent_eps - confirmed_arc_eps)
                delete_reason = f"源端含归档库未收录集数 {format_episodes_range(diff)}"
            else:
                can_delete = True
                delete_reason = "归档目标已单独全季齐全且覆盖本源季内容，可安全清理"

            cov_count = len(ent_eps)
            cov_str = f"{cov_count}/{tot_eps or '?'}集"
            if ent_eps:
                cov_str += f"，{format_episodes_range(list(ent_eps))}"

            missing_eps = [ep for ep in range(1, tot_eps + 1) if ep not in ent_eps] if tot_eps > 0 else []
            rows.append({
                "side": "source",
                "label": "源端",
                "path": src_path,
                "season_number": sn,
                "season_label": f"S{sn:02d}",
                "covered_count": cov_count,
                "total_episodes": tot_eps,
                "coverage_text": cov_str,
                "missing_text": format_episodes_range(missing_eps) if tot_eps > 0 else "未知",
                "can_delete": can_delete,
                "delete_block_reason": delete_reason,
                "season_record_id": getattr(rec, "id", "") if rec else "",
                "season_path": getattr(rec, "season_path", f"{src_path}/Season {sn}") if rec else f"{src_path}/Season {sn}",
            })

        # 2. 归档端行
        for ent in entries:
            if ent.get("side") != "archive":
                continue
            arc_path = normalize_dir_path(ent.get("norm_path") or "")
            is_confirmed = bool(confirmed_target and arc_path == confirmed_target)
            ep_map = ent.get("episodes_by_season") or {}
            arc_seasons = sorted({int(s) for s in (ent.get("seasons") or []) if str(s).isdigit()})
            arc_eps = set(int(x) for x in (ep_map.get(str(sn)) or ep_map.get(sn) or []) if str(x).isdigit())

            cov_count = len(arc_eps)
            if cov_count > 0:
                cov_str = f"{cov_count}/{tot_eps or '?'}集，{format_episodes_range(list(arc_eps))}"
                missing_eps = [ep for ep in range(1, tot_eps + 1) if ep not in arc_eps] if tot_eps > 0 else []
                missing_str = format_episodes_range(missing_eps) if tot_eps > 0 else "未知"
            else:
                other_seasons = [s for s in arc_seasons if s != sn]
                if other_seasons:
                    other_lbl = "、".join(f"S{s:02d}" for s in other_seasons[:4])
                    if len(other_seasons) > 4:
                        other_lbl += " 等"
                    cov_str = f"本季未归档（已存 {other_lbl}）"
                else:
                    cov_str = "本季未归档"
                missing_str = "—"

            rows.append({
                "side": "archive",
                "label": "已确认归档目标" if is_confirmed else "归档库实存目录",
                "path": arc_path,
                "season_number": sn,
                "season_label": f"S{sn:02d}",
                "covered_count": cov_count,
                "total_episodes": tot_eps,
                "coverage_text": cov_str,
                "missing_text": missing_str,
                "is_confirmed_target": is_confirmed,
                "can_delete": False,
                "delete_block_reason": "已确认归档库实存目标" if is_confirmed else "归档库候补目录",
                "season_record_id": "",
                "season_path": "",
            })

        if status == "confirmed" and confirmed_target and not confirmed_target_found:
            rows.append({
                "side": "archive",
                "label": "已确认归档目标（尚未实存）",
                "path": confirmed_target,
                "season_number": sn,
                "season_label": f"S{sn:02d}",
                "covered_count": 0,
                "total_episodes": tot_eps,
                "coverage_text": "尚未创建",
                "missing_text": "未核实",
                "is_confirmed_target": True,
                "can_delete": False,
                "delete_block_reason": "归档目标尚未在网盘物理创建，不提供删除依据",
                "season_record_id": "",
                "season_path": "",
            })

        matrix.append({
            "season_number": sn,
            "season_label": f"S{sn:02d}",
            "total_episodes": tot_eps,
            "rows": rows,
        })

    return matrix


def serialize_directory_group(group: DirectoryGroup) -> dict[str, Any]:
    """序列化 DirectoryGroup ORM 对象供 API 与前端渲染使用。"""
    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        entries = []
    try:
        ev = json.loads(group.evidence_json or "{}")
    except Exception:
        ev = {}
    if not isinstance(ev, dict):
        ev = {}
    candidates = ev.get("candidate_targets") if isinstance(ev.get("candidate_targets"), list) else []
    return {
        "id": group.id,
        "task_id": group.task_id,
        "tmdb_id": group.tmdb_id,
        "category_key": group.category_key,
        "group_kind": group.group_kind,
        "group_label": _group_kind_label(group.group_kind),
        "title": group.title or _group_kind_label(group.group_kind),
        "paths_signature": group.paths_signature,
        "entries": entries if isinstance(entries, list) else [],
        "suggested_target_path": group.suggested_target_path or "",
        "confirmed_target_path": group.confirmed_target_path or "",
        "confirmation_mode": group.confirmation_mode or "",
        "status": group.status,
        "requires_confirm": group.status == "pending_confirm",
        "invalidated_reason": group.invalidated_reason or "",
        "evidence": ev,
        "canonical_tmdb_title": str(ev.get("canonical_tmdb_title") or ""),
        "canonical_tmdb_original_name": str(ev.get("canonical_tmdb_original_name") or ""),
        "canonical_tmdb_year": str(ev.get("canonical_tmdb_year") or ""),
        "candidate_targets": candidates,
        "season_count": group.season_count or 0,
        "confirmed_at": _safe_dt_iso(group, "confirmed_at"),
        "updated_at": _safe_dt_iso(group, "updated_at"),
    }


def enrich_directory_group_dict(
    group_dict: dict[str, Any],
    *,
    tmdb_meta: dict[str, Any] | None = None,
    source_root: str = "",
    archive_root: str = "",
) -> dict[str, Any]:
    """用最新 TMDB 元数据与源/归档根路径实时补全多目录组的候选项列表与默认推荐项。"""
    entries = group_dict.get("entries") if isinstance(group_dict.get("entries"), list) else []
    tmdb_id = str(group_dict.get("tmdb_id") or "")
    category = str(group_dict.get("category_key") or "")
    meta = dict(tmdb_meta) if isinstance(tmdb_meta, dict) else {}
    if not meta.get("name") and group_dict.get("canonical_tmdb_title"):
        meta["name"] = group_dict["canonical_tmdb_title"]
    if not meta.get("original_name") and group_dict.get("canonical_tmdb_original_name"):
        meta["original_name"] = group_dict["canonical_tmdb_original_name"]
    if not meta.get("first_air_date") and group_dict.get("canonical_tmdb_year"):
        meta["first_air_date"] = f"{group_dict['canonical_tmdb_year']}-01-01"

    opts = build_directory_group_target_options(
        entries,
        category=category,
        tmdb_id=tmdb_id,
        tmdb_meta=meta if meta else None,
        source_root=source_root,
        archive_root=archive_root,
    )
    ev = dict(group_dict.get("evidence") or {})
    if opts["canonical_tmdb_title"]:
        ev["canonical_tmdb_title"] = opts["canonical_tmdb_title"]
    if opts["canonical_tmdb_original_name"]:
        ev["canonical_tmdb_original_name"] = opts["canonical_tmdb_original_name"]
    if opts["canonical_tmdb_year"]:
        ev["canonical_tmdb_year"] = opts["canonical_tmdb_year"]
    if opts["candidate_targets"]:
        ev["candidate_targets"] = opts["candidate_targets"]

    suggested = str(group_dict.get("suggested_target_path") or "")
    if opts["suggested_target_path"] and (
        not suggested
        or not archive_root
        or suggested != opts["suggested_target_path"]
    ):
        suggested = opts["suggested_target_path"]

    return {
        **group_dict,
        "suggested_target_path": suggested,
        "canonical_tmdb_title": str(ev.get("canonical_tmdb_title") or ""),
        "canonical_tmdb_original_name": str(ev.get("canonical_tmdb_original_name") or ""),
        "canonical_tmdb_year": str(ev.get("canonical_tmdb_year") or ""),
        "candidate_targets": opts["candidate_targets"] or group_dict.get("candidate_targets") or [],
        "evidence": ev,
    }


async def enrich_directory_groups_from_db(
    db: AsyncSession,
    task_id: str,
    group_dicts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """结合 DB 中的 MetadataCache（tmdb_tv:<id>）与 SeasonRecord，补全历史任务多目录组的候选列表。"""
    if not group_dicts:
        return group_dicts

    import inspect as _inspect

    settings = get_settings()
    tids = sorted(
        {
            str(g.get("tmdb_id") or "").strip()
            for g in group_dicts
            if str(g.get("tmdb_id") or "").strip().isdigit()
        }
    )
    meta_by_tid: dict[str, dict[str, Any]] = {}
    scalars_fn = getattr(db, "scalars", None)

    if tids and callable(scalars_fn):
        keys = [f"tmdb_tv:{tid}" for tid in tids]
        q = scalars_fn(select(MetadataCache).where(MetadataCache.cache_key.in_(keys)))
        if _inspect.isawaitable(q):
            for mc in (await q).all():
                try:
                    payload = json.loads(mc.payload_json or "{}")
                except Exception:
                    payload = {}
                if isinstance(payload, dict) and payload.get("name"):
                    tid_str = str(mc.media_id or mc.cache_key.split(":", 1)[-1]).strip()
                    meta_by_tid[tid_str] = payload

    missing_tids = {t for t in tids if not meta_by_tid.get(t, {}).get("name")}
    task_season_records: list[Any] = []
    arc_parent_by_show: dict[str, str] = {}
    if callable(scalars_fn):
        q_all_recs = scalars_fn(select(SeasonRecord).where(SeasonRecord.task_id == task_id))
        if _inspect.isawaitable(q_all_recs):
            task_season_records = list((await q_all_recs).all())
            for rec in task_season_records:
                rtid = str(rec.tmdb_id or "").strip()
                if rtid in missing_tids and rec.evidence_json:
                    try:
                        ev = json.loads(rec.evidence_json or "{}")
                    except Exception:
                        ev = {}
                    mw = (ev or {}).get("matched_work") or {}
                    if isinstance(mw, dict) and mw.get("name"):
                        meta_by_tid[rtid] = {
                            "name": mw.get("name") or "",
                            "original_name": mw.get("original_name") or "",
                            "first_air_date": mw.get("first_air_date") or "",
                        }
                        missing_tids.discard(rtid)
                if not settings.archive_root and rec.show_path and rec.archive_target_path:
                    n_show = normalize_dir_path(rec.show_path)
                    n_arc_t = normalize_dir_path(rec.archive_target_path)
                    if normalize_dir_path(rec.season_path) != n_show:
                        n_arc_show = posixpath.dirname(n_arc_t)
                    else:
                        n_arc_show = n_arc_t
                    if n_arc_show and "/" in n_arc_show:
                        arc_parent_by_show[n_show] = posixpath.dirname(n_arc_show)

    enriched: list[dict[str, Any]] = []
    for g in group_dicts:
        from app.services.source_presence import group_sources_absent
        if group_sources_absent(g.get('entries') or [], task_season_records):
            continue
        tid = str(g.get("tmdb_id") or "").strip()
        src_root = settings.source_root or ""
        arc_root = settings.archive_root or ""
        if not arc_root:
            for ent in g.get("entries") or []:
                if isinstance(ent, dict) and ent.get("side") == "source":
                    n_show = normalize_dir_path(ent.get("norm_path") or "")
                    if n_show in arc_parent_by_show:
                        arc_root = arc_parent_by_show[n_show]
                        src_root = posixpath.dirname(n_show)
                        break
        eg = enrich_directory_group_dict(
            g,
            tmdb_meta=meta_by_tid.get(tid),
            source_root=src_root,
            archive_root=arc_root,
        )
        eg["coverage_matrix"] = build_group_coverage_matrix(eg, task_season_records)
        enriched.append(eg)
    return enriched


async def sync_directory_groups_for_task(
    db: AsyncSession,
    task_id: str,
    detected_groups: list[dict[str, Any]],
    *,
    partial_keys: set[tuple[str, str]] | None = None,
) -> list[DirectoryGroup]:
    """同步任务下检测到的同 TMDB 多目录/异名目录组，自动保留有效确认并在路径变化时自动失效。"""
    settings = get_settings()
    existing_rows = list(
        (
            await db.scalars(
                select(DirectoryGroup).where(DirectoryGroup.task_id == task_id)
            )
        ).all()
    )
    if not settings.enable_multi_dir_governance:
        for old in existing_rows:
            await db.delete(old)
        await db.flush()
        return []

    existing_by_key: dict[tuple[str, str], DirectoryGroup] = {
        (row.category_key, row.tmdb_id): row for row in existing_rows
    }
    kept_keys: set[tuple[str, str]] = set()
    active_groups: list[DirectoryGroup] = []

    for g in detected_groups:
        key = (str(g["category_key"]), str(g["tmdb_id"]))
        kept_keys.add(key)
        entries = g.get("entries") or []
        new_sig = str(g.get("paths_signature") or compute_group_paths_signature(entries))
        encoded_entries = json.dumps(entries, ensure_ascii=False)
        archive_paths = {
            normalize_dir_path(e.get("norm_path") or "")
            for e in entries
            if e.get("side") == "archive"
        }

        ev_payload = {
            "source_count": g.get("source_count", 0),
            "archive_count": g.get("archive_count", 0),
            "canonical_tmdb_title": str(g.get("canonical_tmdb_title") or ""),
            "canonical_tmdb_original_name": str(g.get("canonical_tmdb_original_name") or ""),
            "canonical_tmdb_year": str(g.get("canonical_tmdb_year") or ""),
            "candidate_targets": g.get("candidate_targets") if isinstance(g.get("candidate_targets"), list) else [],
        }
        encoded_ev = json.dumps(ev_payload, ensure_ascii=False)

        row = existing_by_key.get(key)
        if row is None:
            row = DirectoryGroup(
                task_id=task_id,
                tmdb_id=str(g["tmdb_id"]),
                category_key=str(g["category_key"]),
                group_kind=str(g["group_kind"]),
                title=str(g.get("title") or _group_kind_label(str(g["group_kind"]))),
                paths_signature=new_sig,
                paths_json=encoded_entries,
                suggested_target_path=str(g.get("suggested_target_path") or ""),
                confirmed_target_path="",
                confirmation_mode="",
                status="pending_confirm",
                invalidated_reason="",
                evidence_json=encoded_ev,
                season_count=int(g.get("season_count") or 0),
            )
            db.add(row)
        else:
            try:
                old_entries = json.loads(row.paths_json or "[]")
            except Exception:
                old_entries = []
            if not isinstance(old_entries, list):
                old_entries = []

            old_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            old_archive_paths: set[str] = set()
            for oe in old_entries:
                if not isinstance(oe, dict):
                    continue
                oside = str(oe.get("side") or "")
                opath = normalize_dir_path(oe.get("norm_path") or "")
                if opath:
                    old_by_key[(oside, opath)] = oe
                    if oside == "archive":
                        old_archive_paths.add(opath)

            new_keys = {
                (str(e.get("side") or ""), normalize_dir_path(e.get("norm_path") or ""))
                for e in entries
                if isinstance(e, dict) and e.get("norm_path")
            }
            entries_mutated = False
            if new_keys and new_keys == set(old_by_key.keys()):
                for ent in entries:
                    if not isinstance(ent, dict):
                        continue
                    ek = (str(ent.get("side") or ""), normalize_dir_path(ent.get("norm_path") or ""))
                    oe = old_by_key.get(ek)
                    if not oe:
                        continue
                    # 离线重算或无 ID 扫描通道未携带 stable_id 时沿用已知物理 ID（若采集到不同非空 ID 仍照常触发替换失效）
                    old_sid = str(oe.get("stable_id") or "").strip()
                    cur_sid = str(ent.get("stable_id") or "").strip()
                    if old_sid and not cur_sid:
                        ent["stable_id"] = old_sid
                        entries_mutated = True
                    # 保留已探测出的归档库既有季度与集数摘要，防止局部同步冲成空列表
                    if ek[0] == "archive" and not ent.get("seasons") and oe.get("seasons"):
                        ent["seasons"] = sorted({int(s) for s in (oe.get("seasons") or []) if str(s).isdigit()})
                        if not ent.get("episodes_by_season") and isinstance(oe.get("episodes_by_season"), dict):
                            ent["episodes_by_season"] = {
                                str(k): sorted({int(v) for v in vals if str(v).isdigit()})
                                for k, vals in oe["episodes_by_season"].items()
                                if isinstance(vals, list)
                            }
                        entries_mutated = True

            if entries_mutated:
                new_sig = compute_group_paths_signature(entries)
                encoded_entries = json.dumps(entries, ensure_ascii=False)
                all_sns: set[int] = set()
                for e in entries:
                    if isinstance(e, dict):
                        all_sns.update(int(s) for s in (e.get("seasons") or []) if str(s).isdigit())
                if all_sns:
                    g["season_count"] = max(int(g.get("season_count") or 0), len(all_sns))

            was_confirmed = row.status in ("confirmed", "coexist")
            invalidated_reason = ""
            if was_confirmed:
                norm_conf_target = normalize_dir_path(row.confirmed_target_path) if row.confirmed_target_path else ""
                if row.paths_signature != new_sig:
                    invalidated_reason = "同 TMDB ID 下的物理目录集合发生变化（新增、移除或改名），原确认已自动失效，请重新确认"
                elif (
                    row.confirmation_mode == "use_archive_target"
                    and norm_conf_target
                    and norm_conf_target in old_archive_paths
                    and norm_conf_target not in archive_paths
                ):
                    invalidated_reason = "已确认的归档目标目录在归档库中已变更或消失，原确认已自动失效，请重新确认"

            row.group_kind = str(g["group_kind"])
            row.title = str(g.get("title") or _group_kind_label(str(g["group_kind"])))
            row.paths_signature = new_sig
            row.paths_json = encoded_entries
            row.suggested_target_path = str(g.get("suggested_target_path") or "")
            row.season_count = int(g.get("season_count") or 0)
            row.evidence_json = encoded_ev
            if invalidated_reason:
                row.status = "pending_confirm"
                row.confirmation_mode = ""
                row.confirmed_target_path = ""
                row.confirmed_at = None
                row.invalidated_reason = invalidated_reason

        active_groups.append(row)

    for key, old in existing_by_key.items():
        if key not in kept_keys:
            if partial_keys is not None and key not in partial_keys:
                active_groups.append(old)
                continue
            await db.delete(old)

    await db.flush()
    # 显式重查当前任务下全部 DirectoryGroup，使所有 server_default 字段就绪并消除 MissingGreenlet
    scalars_fn = getattr(db, "scalars", None)
    if callable(scalars_fn):
        q = scalars_fn(
            select(DirectoryGroup)
            .where(DirectoryGroup.task_id == task_id)
            .execution_options(populate_existing=True)
        )
        if _inspect.isawaitable(q):
            reloaded = list((await q).all())
            if reloaded:
                return reloaded
    return active_groups


async def find_blocking_group_for_record(
    db: AsyncSession,
    rec: SeasonRecord,
    *,
    cd2_client=None,
    operation: str = "",
) -> DirectoryGroup | None:
    """检查单季记录是否受未确认或已失效的同 TMDB 多目录/异名目录组阻塞。"""
    settings = get_settings()
    if not settings.enable_multi_dir_governance:
        return None

    import inspect as _inspect

    scalars_fn = getattr(db, "scalars", None)
    if not callable(scalars_fn):
        return None
    scalars_call = scalars_fn(
        select(DirectoryGroup).where(DirectoryGroup.task_id == rec.task_id)
    )
    if not _inspect.isawaitable(scalars_call):
        return None
    groups = list((await scalars_call).all())
    if not groups:
        return None

    norm_show = normalize_dir_path(rec.show_path)
    rec_tid = str(rec.tmdb_id or "").strip()

    matched_group: DirectoryGroup | None = None
    for g in groups:
        try:
            entries = json.loads(g.paths_json or "[]")
        except Exception:
            entries = []
        paths_in_group = {normalize_dir_path(e.get("norm_path") or "") for e in entries if isinstance(e, dict)}
        if norm_show in paths_in_group or (rec_tid and str(g.tmdb_id) == rec_tid and any(
            resolve_category_key(norm_show, settings.source_root, settings.archive_root) == g.category_key
            for _ in (1,)
        )):
            matched_group = g
            break

    if matched_group is None:
        return None

    # 同一季内的内容等价副本清理与只读差异核对均不跨目录、不依赖归档目标选择。
    # 身份冲突仍由清理执行器单独拦截；目录归并与清源继续使用组级门禁。
    if operation in ("clean_duplicates", "clean_check"):
        return None

    # 若提供 cd2_client 且此前已确认，执行实时网盘快速复核：一旦目标消失或新目录出现，立即自动失效
    if cd2_client is not None and matched_group.status in ("confirmed", "coexist"):
        drifted = await _check_live_group_drift(cd2_client, matched_group, settings,
            allow_source_removals=operation == "clean_source_redundant")
        if drifted:
            matched_group.status = "pending_confirm"
            matched_group.confirmation_mode = ""
            matched_group.confirmed_target_path = ""
            matched_group.confirmed_at = None
            matched_group.invalidated_reason = drifted
            await db.flush()
            return matched_group

    if matched_group.status == "pending_confirm":
        # 旧版本因源目录减少而清空组级确认时，只为本季清源恢复既有目标依据。
        # 不改写组确认、不从建议目标推定授权；新增源目录或任何归档范围变化仍拦截。
        old = json.loads(rec.evidence_json or "{}").get("directory_group") or {}
        entries = json.loads(matched_group.paths_json or "[]")
        target = old.get("confirmed_target_path")
        if (operation == "clean_source_redundant" and cd2_client is not None
                and old.get("id") == matched_group.id and old.get("status") == "confirmed"
                and old.get("confirmation_mode") == "use_archive_target"
                and target and posixpath.dirname(rec.archive_target_path or "") == target
                and any(e.get("side") == "archive" and e.get("norm_path") == target for e in entries)
                and str(matched_group.invalidated_reason or "").startswith("网盘中的同 TMDB 目录数量或路径已变化")
                and not await _check_live_group_drift(cd2_client, matched_group, settings,
                    allow_source_removals=True)):
            return None
        return matched_group

    # 对同 ID 异名目录标记"有意共存"时，允许常规查看但禁止把源端并入或当作相同目录误删冗余
    if (
        matched_group.status == "coexist"
        and matched_group.group_kind == "alias_dir_confirm"
        and operation == "clean_source_redundant"
    ):
        return matched_group

    return None


async def _check_live_group_drift(cd2_client, group: DirectoryGroup, settings, *, allow_source_removals=False) -> str:
    """在执行写入/删除前复核已确认目录组在网盘上是否仍与确认快照一致。"""
    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        return ""
    if not isinstance(entries, list) or not entries:
        return ""

    target_tid = str(group.tmdb_id or "").strip()
    source_parents = {
        posixpath.dirname(normalize_dir_path(e.get("norm_path") or ""))
        for e in entries
        if isinstance(e, dict) and e.get("side") == "source" and e.get("norm_path")
    }
    archive_parents = {
        posixpath.dirname(normalize_dir_path(e.get("norm_path") or ""))
        for e in entries
        if isinstance(e, dict) and e.get("side") == "archive" and e.get("norm_path")
    }

    live_source_paths: set[str] = set()
    for pdir in source_parents:
        try:
            from app.core.source_cleanup_assets import checked_listing
            items = checked_listing(await cd2_client.list_files(pdir, force_refresh=True), pdir)
        except Exception:
            return "目录读取失败，无法核验原确认，请恢复连接后重试"
        for it in items:
            if it.get("isDirectory") and target_tid and extract_dir_tmdb_id(it.get("name")) == target_tid:
                live_source_paths.add(normalize_dir_path(it.get("path") or f"{pdir}/{it.get('name')}"))

    live_archive_paths: set[str] = set()
    for pdir in archive_parents:
        try:
            from app.core.source_cleanup_assets import checked_listing
            items = checked_listing(await cd2_client.list_files(pdir, force_refresh=True), pdir)
        except Exception:
            return "目录读取失败，无法核验原确认，请恢复连接后重试"
        for it in items:
            if it.get("isDirectory") and target_tid and extract_dir_tmdb_id(it.get("name")) == target_tid:
                live_archive_paths.add(normalize_dir_path(it.get("path") or f"{pdir}/{it.get('name')}"))

    expected_src = {
        normalize_dir_path(e.get("norm_path") or "")
        for e in entries
        if isinstance(e, dict) and e.get("side") == "source"
    }
    expected_arc = {
        normalize_dir_path(e.get("norm_path") or "")
        for e in entries
        if isinstance(e, dict) and e.get("side") == "archive"
    }

    source_changed = not live_source_paths <= expected_src if allow_source_removals else live_source_paths != expected_src
    if (source_parents and source_changed) or (
        archive_parents and live_archive_paths != expected_arc
    ):
        return "网盘中的同 TMDB 目录数量或路径已变化（新增第 3 个目录或目录被移动），原确认已自动失效，请重新确认"

    if (
        group.confirmation_mode == "use_archive_target"
        and group.confirmed_target_path
        and normalize_dir_path(group.confirmed_target_path) in expected_arc
        and normalize_dir_path(group.confirmed_target_path) not in live_archive_paths
    ):
        return "已确认的归档目标目录已不存在，原确认已自动失效，请重新确认"

    return ""


async def confirm_directory_group(
    db: AsyncSession,
    group: DirectoryGroup,
    *,
    mode: str,
    target_path: str = "",
) -> DirectoryGroup:
    """持久化用户对同 TMDB 多目录/异名目录组的确认选择（绝不触发自动删移）。"""
    clean_mode = str(mode or "").strip()
    if clean_mode not in ("use_archive_target", "intentional_coexist"):
        raise ValueError(f"不支持的确认模式: {clean_mode}")

    norm_target = normalize_dir_path(target_path) if target_path else ""
    if clean_mode == "use_archive_target":
        if not norm_target:
            norm_target = normalize_dir_path(group.suggested_target_path or "")
        if not norm_target:
            raise ValueError("选择确认归档目标时必须指定有效的归档目标目录路径")
        group.status = "confirmed"
        group.confirmation_mode = "use_archive_target"
        group.confirmed_target_path = norm_target
    else:
        group.status = "coexist"
        group.confirmation_mode = "intentional_coexist"
        group.confirmed_target_path = ""

    group.invalidated_reason = ""
    group.confirmed_at = datetime.now(timezone.utc)
    await db.flush()

    # 若确认了目标归档剧集目录，同步更新关联源季记录的 archive_target_path 与 evidence 标记（仅改计划指向，不移动文件）
    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        entries = []
    source_paths = {
        normalize_dir_path(e.get("norm_path") or "")
        for e in entries
        if isinstance(e, dict) and e.get("side") == "source"
    }
    archive_paths = {
        normalize_dir_path(e.get("norm_path") or "")
        for e in entries
        if isinstance(e, dict) and e.get("side") == "archive" and e.get("norm_path")
    }
    recs = list(
        (
            await db.scalars(
                select(SeasonRecord).where(SeasonRecord.task_id == group.task_id)
            )
        ).all()
    )
    for rec in recs:
        in_src_paths = normalize_dir_path(rec.show_path) in source_paths
        same_tid = bool(group.tmdb_id and str(rec.tmdb_id or "").strip() == str(group.tmdb_id).strip())
        if not in_src_paths and not same_tid:
            continue
        try:
            ev = json.loads(rec.evidence_json or "{}")
        except Exception:
            ev = {}
        if clean_mode == "use_archive_target" and norm_target:
            dual_primary = ""
            if isinstance(ev, dict) and isinstance(ev.get("dual_archive_info"), dict):
                dual_primary = normalize_dir_path(ev["dual_archive_info"].get("primary_path") or "")
            # 若本季处于已归档待清源状态，且用户确认的是尚未创建的未来归档名，保留真实已核实的归档季路径以免清源报 not found
            if (
                rec.status == "already_archived"
                and archive_paths
                and norm_target not in archive_paths
                and dual_primary
                and any(dual_primary == ap or dual_primary.startswith(ap + "/") for ap in archive_paths)
            ):
                rec.archive_target_path = dual_primary
            elif normalize_dir_path(rec.season_path) == normalize_dir_path(rec.show_path):
                rec.archive_target_path = norm_target
            else:
                season_dir = posixpath.basename(normalize_dir_path(rec.season_path))
                rec.archive_target_path = f"{norm_target}/{season_dir}"
        if isinstance(ev, dict):
            old_dg = ev.get("directory_group") if isinstance(ev.get("directory_group"), dict) else {}
            ev["directory_group"] = {
                **old_dg,
                "id": group.id,
                "status": group.status,
                "requires_confirm": False,
                "confirmation_mode": group.confirmation_mode,
                "confirmed_target_path": group.confirmed_target_path,
                "invalidated_reason": "",
            }
            rec.evidence_json = json.dumps(ev, ensure_ascii=False)

    await db.flush()
    return group
