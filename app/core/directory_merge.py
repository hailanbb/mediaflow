"""同 TMDB 多目录源端合并与前缀统一引擎 (Directory Merge & Prefix Alignment Engine).

严格遵循《MediaFlow异常剧集模块需求与交互方案-v2.5.39.md》第 6.5 节与 M01–M14 验收标准：
- M01: 《谎言》完整操作闭环：旧目录 E01–E02 移入目标 S01，与 E03–E05 共存；附件保全后删除旧空目录并自动刷新。
- M02: 本次位置与未来归档位置分离：源端保留在 source_root (nas)，未来归档仅保存指向 archive_root (nas.finish)；连载状态继续留源。
- M03: 命名边界及后缀保留：代表本季的有效 S 标记为边界；S 之后的文本 100% 逐字保留；连集不重编号，目标已有文件不改名。
- M04: 目标样本选择：取目标同季已有视频的前缀 P_target；无样本时建议基于清洗剧名的前缀，不擅自拼接年份或 TMDB ID。
- M05: 伴生文件同步：外挂字幕、分集 NFO 等随对应视频采用相同基名，保留语言标签 (.zh-Hans.srt) 与扩展名。
- M06: 非标准及季号冲突：错季文件、无有效 S 标记或歧义标记列入待确认/冲突；特别篇保持非正片。
- M07: 最终路径冲突拦截：重名或批量改名冲突前置拦截，不覆盖、不静默跳过后删源。
- M08: 同集多版本：文件名不同的不同版本完整保留合并，重复版本标识保留。
- M09: 公共刮削资产与历史遗留目录治理（v2.5.85）：目标缺失的标准刮削资产直接迁入补齐，目标已存在的冗余同名刮削资产及遗留「合并保留」纯刮削目录经指纹核验后直接清理回收，严禁生成任何「合并保留」子目录；未知非刮削文件显式阻断待人工核实。
- M10: 多季与组范围：旧目录仍有其他季度（如 S02）则保留旧剧根，仅清理旧季目录。
- M11: 实物后验与并发保护：写入前后验目标文件存在、源文件离开；仅在确认为空时清理旧目录。
- M12: 幂等与失败恢复：已完成文件不重复移动，清理失败只重试收尾，刷新失败只重试刷新。
- M13: 分类与统计回流：合并后正片 5 集，全季 12 集，已播 6 集，无其他异常自动回流「连载留源」。
- M14: 旧接口兼容：仅保存目标与有意共存保持 0 文件写入；合并必须经明确预览与一次执行确认。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
import shutil
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.clouddrive2 import CloudDrive2Client
from app.config import get_settings
from app.core.directory_governance import (
    build_directory_group_target_options,
    compute_group_paths_signature,
    normalize_dir_basename,
    normalize_dir_path,
)
from app.core.review_engine import build_file_fingerprints
from app.core.episode_parser import is_subtitle_file, is_video_file, parse_episode
from app.models.directory_group import DirectoryGroup
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import refresh_task_summary

log = logging.getLogger("mediaflow.directory_merge")

from app.core.auxiliary_inventory import (
    is_disposable_legacy_aux_file,
    is_ignorable_junk_or_scrape_temp,
    is_standard_scrape_asset,
)

_SPECIAL_SEASON_DIR_RE = re.compile(r"(?i)^(?:Season\s*0+|S0+|Specials)$")


def _is_ignorable_junk_file(name: str | None) -> bool:
    """判断是否为操作系统隐藏垃圾或刮削器原子写临时残留文件（如 .DS_Store / .tvshow.nfo.6TlXQz）。"""
    return is_ignorable_junk_or_scrape_temp(name)


def _make_flat_noncolliding_name(filename: str, tag: str, existing_cf: set[str]) -> str:
    """在同一扁平目录内生成不重名的区分文件名，绝不创建「合并保留」子目录。"""
    stem, ext = posixpath.splitext(filename)
    clean_tag = re.sub(r'[\\/:*?"<>|\[\]]+', "_", str(tag or "alt")).strip(" ._")[:28] or "alt"
    cand = f"{stem} [源-{clean_tag}]{ext}"
    idx = 2
    while cand.casefold() in existing_cf:
        cand = f"{stem} [源-{clean_tag}-{idx}]{ext}"
        idx += 1
    return cand


def split_season_episode_boundary(filename: str, season_number: int = 1) -> tuple[str, str] | None:
    """根据本季有效季集标记中的 S 拆分 (prefix, suffix)。
    
    边界必须满足：
    1. 前导字符不能是字母或数字（防止匹配到 Some、Show、Season 等普通单词）；
    2. S 后的季号必须与本次处理的 season_number 相符（支持 1 或 01）；
    3. 紧随其后必须是有效集号标记 E (如 S01E01, S1E02, S01E01-E02, S01E01-03)。
    
    返回 (prefix, suffix)，若无法唯一确认或不符合本季则返回 None。
    """
    clean_name = str(filename or "").strip()
    if not clean_name:
        return None

    s_num_str = f"{season_number:02d}"
    s_num_single = f"{season_number:d}"
    # 严格匹配本季的 S 标记: (?<![a-zA-Z0-9])([Ss](?:01|1))[Ee]\d{1,4}
    pattern = re.compile(
        rf"(?i)(?<![a-zA-Z0-9])([Ss](?:{s_num_str}|{s_num_single}))([Ee]\d{{1,4}}(?:-[Ee]?\d{{1,4}})?)(.*)"
    )
    matches = list(pattern.finditer(clean_name))
    if not matches:
        return None
    if len(matches) > 1:
        # 存在重复标记歧义，不盲猜
        return None

    m = matches[0]
    start_pos = m.start()
    prefix = clean_name[:start_pos]
    suffix = clean_name[start_pos:]
    return prefix, suffix


def is_mismatched_season_file(filename: str, season_number: int = 1) -> bool:
    """检查文件是否包含其他非本季的有效季集标记（如处理 S01 时出现 S02E01）。"""
    clean_name = str(filename or "").strip()
    m = re.search(r"(?i)(?<![a-zA-Z0-9])[Ss](\d{1,2})[Ee]\d{1,4}", clean_name)
    if not m:
        return False
    detected_season = int(m.group(1))
    return detected_season != season_number


def extract_target_prefix_samples(
    target_filenames: list[str],
    season_number: int = 1,
    fallback_title: str = "",
) -> list[str]:
    """从目标目录已有本季视频中提取命名前缀样本 P_target，按出现频率倒序排列。"""
    counts: dict[str, int] = {}
    for fn in target_filenames:
        if not is_video_file(fn) and not is_subtitle_file(fn):
            continue
        boundary = split_season_episode_boundary(fn, season_number)
        if boundary:
            prefix = boundary[0]
            counts[prefix] = counts.get(prefix, 0) + 1

    if counts:
        # 按频率降序
        sorted_samples = sorted(counts.keys(), key=lambda k: counts[k], reverse=True)
        return sorted_samples

    # 目标目录无可用样本时，基于清洗剧名给出建议前缀
    base_title = normalize_dir_basename(fallback_title) if fallback_title else ""
    if not base_title:
        base_title = "Show"
    return [f"{base_title} - ", f"{base_title}."]


def sanitize_fs_name(name: str) -> str:
    """文件系统非法字符规范化（保留空格、中文与括号，剔除 Windows/Linux 非法路径字符）。"""
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned


def build_canonical_show_dir_name(
    *,
    canonical_title: str = "",
    first_air_year: str = "",
    tmdb_id: str | int | None = None,
    aliases: list[str] | None = None,
    original_title: str = "",
    existing_name: str = "",
) -> tuple[str, str]:
    """按“规范剧名 (作品首播年) [tmdbid=ID]”生成同 ID 规范目录名及本轮采用依据 (G06)。"""
    chosen_title = ""
    basis = ""
    if sanitize_fs_name(canonical_title):
        chosen_title = sanitize_fs_name(canonical_title)
        basis = "TMDB 简体中文规范剧名"
    else:
        cn_alias = next(
            (sanitize_fs_name(a) for a in (aliases or []) if re.search(r"[\u4e00-\u9fff]", str(a or ""))),
            "",
        )
        if cn_alias:
            chosen_title = cn_alias
            basis = "有效中文别名"
        elif sanitize_fs_name(original_title):
            chosen_title = sanitize_fs_name(original_title)
            basis = "作品原名"
        else:
            fallback = re.sub(r"\s*\[tmdbid=\d+\]\s*", " ", str(existing_name or ""), flags=re.I)
            fallback = re.sub(r"\s*\(\d{4}\)\s*", " ", fallback).strip()
            chosen_title = sanitize_fs_name(fallback) or "Unknown"
            basis = "现有目录名称"

    # 若 chosen_title 自身已含年份/ID，先剥离避免重复拼接
    chosen_title = re.sub(r"\s*\[tmdbid=\d+\]\s*", "", chosen_title, flags=re.I).strip()
    m_yr = re.search(r"\((\d{4})\)$", chosen_title)
    yr = str(first_air_year or "").strip()[:4]
    if not yr.isdigit() and m_yr:
        yr = m_yr.group(1)
    if m_yr:
        chosen_title = chosen_title[:m_yr.start()].strip()

    parts = [chosen_title]
    if yr and yr.isdigit() and len(yr) == 4:
        parts.append(f"({yr})")
    tid_str = str(tmdb_id or "").strip()
    if tid_str.isdigit():
        parts.append(f"[tmdbid={tid_str}]")
    return " ".join(parts), basis


def _path_basename(p: str | None) -> str:
    s = str(p or "").rstrip("/\\")
    if not s:
        return ""
    if "\\" in s and "/" not in s:
        import ntpath
        return ntpath.basename(s)
    return posixpath.basename(s.replace("\\", "/"))


def _path_dirname(p: str | None) -> str:
    s = str(p or "").rstrip("/\\")
    if not s:
        return ""
    if "\\" in s and "/" not in s:
        import ntpath
        return ntpath.dirname(s)
    return posixpath.dirname(s.replace("\\", "/"))


def detect_explicit_file_tmdb_id(filename: str) -> str | None:
    """提取文件名中显式标注的 TMDB ID（仅显式异 ID 才判异作品冲突，英文译名/压制组差异不算 · G07）。"""
    m = re.search(r"\[?tmdbid[=:](\d+)\]?", str(filename or ""), re.IGNORECASE)
    return m.group(1) if m else None


def select_prefix_with_basis(
    target_filenames: list[str],
    season_number: int = 1,
    canonical_title: str = "",
    selected_prefix: str = "",
) -> tuple[str, list[str], str]:
    """按 4.2 节优先级自动选择前缀模板并给出可解释依据：
    1. 用户明确指定且合法 -> 使用指定值；
    2. 目标存在唯一前缀 -> 沿用目标前缀；
    3. 目标存在多种前缀 -> 优先与规范名称一致的模板 -> 票数最多模板 -> 确定项目格式 `规范剧名 - `。
    """
    counts: dict[str, int] = {}
    for fn in target_filenames:
        if not is_video_file(fn) and not is_subtitle_file(fn):
            continue
        boundary = split_season_episode_boundary(fn, season_number)
        if boundary:
            p = boundary[0]
            counts[p] = counts.get(p, 0) + 1

    clean_canon = sanitize_fs_name(canonical_title)
    default_fmt = f"{clean_canon} - " if clean_canon else "Show - "
    alt_fmt = f"{clean_canon}." if clean_canon else "Show."

    if not counts:
        samples = [default_fmt, alt_fmt]
        if selected_prefix and selected_prefix in samples:
            return selected_prefix, samples, "用户指定前缀"
        return default_fmt, samples, f"目标同季无已有样本，按规范剧名生成标准前缀「{default_fmt}」"

    sorted_by_votes = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    existing_samples = [k for k, _ in sorted_by_votes]
    samples = list(existing_samples)
    if clean_canon:
        for cand_fmt in (default_fmt, alt_fmt):
            if cand_fmt and cand_fmt not in samples:
                samples.append(cand_fmt)

    if selected_prefix and selected_prefix in samples:
        return selected_prefix, samples, "用户指定前缀"
    if selected_prefix and selected_prefix.strip():
        return selected_prefix, [selected_prefix, *samples], "用户指定前缀"

    if len(existing_samples) == 1:
        only_p = existing_samples[0]
        if clean_canon and normalize_dir_basename(only_p) != normalize_dir_basename(clean_canon):
            # 若目标同季仅有旧前缀且与选定规范目录剧名不同，仍提供标准规范前缀供下拉切换，默认沿用已有或切为规范模板
            return only_p, samples, f"沿用目标同季一致前缀「{only_p}」({counts[only_p]} 个文件)"
        return only_p, samples, f"沿用目标同季一致前缀「{only_p}」({counts[only_p]} 个文件)"

    # 多种前缀：优先匹配规范名称
    if clean_canon:
        norm_canon = normalize_dir_basename(clean_canon)
        for cand_p, cnt in sorted_by_votes:
            if normalize_dir_basename(cand_p) == norm_canon:
                return cand_p, samples, f"目标存在多种前缀，自动优先采用与规范名称一致的模板「{cand_p}」({cnt} 个文件)"

    # 次选数量最多的模板；同票采用确定项目格式
    top_votes = sorted_by_votes[0][1]
    top_cands = [k for k, v in sorted_by_votes if v == top_votes]
    if len(top_cands) == 1:
        return top_cands[0], samples, f"目标存在多种前缀，自动采用出现次数最多的模板「{top_cands[0]}」({top_votes} 个文件)"
    return default_fmt, [default_fmt, *[s for s in samples if s != default_fmt]], f"目标多模板同票，采用项目标准格式「{default_fmt}」"


def _directory_inventory_snapshot(files):
    return sorted(({"path": normalize_dir_path(f.get("path", "")), "name": f.get("name", ""),
                    "id": str(f.get("id") or ""), "size": int(f.get("size") or 0),
                    "modified": str(f.get("modified") or ""), "isDirectory": bool(f.get("isDirectory"))}
                   for f in files), key=lambda f: (f["path"], f["id"]))


def _is_benign_target_scrape_drift(
    inventory_path: str,
    expected: list[dict[str, Any]],
    current: list[dict[str, Any]],
    plan: dict[str, Any],
) -> bool:
    """判断目标规范目录的快照差异是否100%源于媒体服务器后台刮削刷新（如 .nfo / 海报重写或 UUID 临时文件消长）。

    严格安全边界：
    1. 仅适用于保留不删的目标主目录树（source_target_show_path 及其子目录），旧源目录（merge_from_show_paths / directories_to_clean）保持 100% 严格校验；
    2. 任何视频、字幕、压缩包、STRM、子目录的新增/缺失/属性变化一律返回 False（严格阻断）；
    3. 任何与本次计划迁入目标路径（target_path）或去重参照路径（replaced_by_path）发生路径重合的变更一律返回 False。
    """
    inv_norm = normalize_dir_path(inventory_path)
    target_show_norm = normalize_dir_path(plan.get("source_target_show_path") or "")
    if not inv_norm or not target_show_norm:
        return False
    if not (inv_norm == target_show_norm or inv_norm.startswith(target_show_norm + "/")):
        return False
    old_norms = {normalize_dir_path(x) for x in (plan.get("merge_from_show_paths") or []) if x}
    clean_dir_norms = {normalize_dir_path(x) for x in (plan.get("directories_to_clean") or []) if x}
    if any(inv_norm == o or inv_norm.startswith(o + "/") for o in old_norms):
        return False
    if inv_norm in clean_dir_norms:
        return False

    before = {f["path"]: f for f in expected}
    after = {f["path"]: f for f in current}
    if len(before) != len(expected) or len(after) != len(current):
        return False

    protected_cf = (
        {normalize_dir_path(m.get("target_path") or "").casefold() for m in (plan.get("files_to_move") or []) if m.get("target_path")}
        | {normalize_dir_path(a.get("target_path") or "").casefold() for a in (plan.get("assets_to_preserve") or []) if a.get("target_path")}
        | {normalize_dir_path(c.get("replaced_by_path") or "").casefold() for c in (plan.get("collision_dedup_items") or []) if c.get("replaced_by_path")}
        | {
            normalize_dir_path(x.get("source_path") or "").casefold()
            for x in [*(plan.get("junk_files_to_clean") or []), *(plan.get("redundant_scrape_to_clean") or [])]
            if x.get("source_path")
        }
    )

    def _is_target_scrape_sidecar(entry: dict[str, Any]) -> bool:
        if entry.get("isDirectory"):
            return False
        fname = str(entry.get("name") or "").strip()
        if not fname or is_video_file(fname) or is_subtitle_file(fname):
            return False
        ext = posixpath.splitext(fname)[1].lower()
        if ext in {".strm", ".zip", ".rar", ".7z", ".tar", ".gz"}:
            return False
        return bool(
            _is_ignorable_junk_file(fname)
            or is_standard_scrape_asset(fname)
            or ext in {".nfo", ".xml", ".jpg", ".jpeg", ".png", ".webp", ".tbn", ".svg"}
        )

    added = set(after) - set(before)
    removed = set(before) - set(after)
    changed = {p for p in (set(before) & set(after)) if before[p] != after[p]}
    if not (added or removed or changed):
        return True
    if any(p.casefold() in protected_cf for p in (added | removed | changed)):
        return False
    if any(not _is_target_scrape_sidecar(after[p]) for p in added):
        return False
    if any(not _is_target_scrape_sidecar(before[p]) for p in removed):
        return False
    if any(not (_is_target_scrape_sidecar(before[p]) and _is_target_scrape_sidecar(after[p])) for p in changed):
        return False
    return True


def _directory_inventory_difference(expected, current):
    """仅解释严格快照差异，不以数量相同或同名后缀交换放宽核验。"""
    before = {f["path"]: f for f in expected}
    after = {f["path"]: f for f in current}
    if len(before) != len(expected) or len(after) != len(current):
        return f"存在重复路径，无法逐项唯一对应（原 {len(expected)} 项、现 {len(current)} 项）"
    added = set(after) - set(before)
    removed = set(before) - set(after)
    changed = []
    labels = {"name": "名称", "id": "文件标识", "size": "大小",
              "modified": "修改时间", "isDirectory": "文件/目录类型"}
    for path in sorted(set(before) & set(after)):
        fields = [label for key, label in labels.items() if before[path].get(key) != after[path].get(key)]
        if fields:
            changed.append(f"{_path_basename(path)}（{'、'.join(fields)}）")
    summary = f"新增 {len(added)} 项、缺失 {len(removed)} 项、信息变化 {len(changed)} 项"
    details = [f"新增：{_path_basename(p)}" for p in sorted(added)]
    details += [f"缺失：{_path_basename(p)}" for p in sorted(removed)]
    details += changed
    if details:
        summary += "；" + "；".join(details[:5])
        if len(details) > 5:
            summary += f"；另有 {len(details) - 5} 项"
    return summary


async def list_files_robust(
    cd2: CloudDrive2Client | None,
    dir_path: str,
    *,
    force_refresh: bool = True,
) -> list[dict[str, Any]]:
    """读取目录文件清单（兼容本地文件系统与 CloudDrive2）。"""
    norm_dir = normalize_dir_path(dir_path)
    # 优先检查本地文件系统（测试/本地环境）
    if os.path.isdir(norm_dir):
        results = []
        try:
            with os.scandir(norm_dir) as it:
                for entry in it:
                    is_dir = entry.is_dir()
                    stat = entry.stat()
                    results.append({
                        "name": entry.name,
                        "path": normalize_dir_path(entry.path.replace("\\", "/")),
                        "isDirectory": is_dir,
                        "size": stat.st_size if not is_dir else 0,
                        "modified": "" if is_dir else str(stat.st_mtime_ns),
                        "id": f"{stat.st_dev}:{stat.st_ino}",
                    })
            return sorted(results, key=lambda x: x["name"])
        except Exception as e:
            raise RuntimeError(f"本地读取目录失败: {norm_dir}") from e

    # 尝试 CloudDrive2
    if cd2 is not None:
        try:
            files = await cd2.list_files(norm_dir, force_refresh=force_refresh)
            if not isinstance(files, list):
                raise RuntimeError("目录读取未返回完整清单")
            return files
        except Exception as e:
            raise RuntimeError(f"CD2 读取目录失败: {norm_dir}") from e
    raise RuntimeError(f"目录不存在或未提供云盘读取客户端: {norm_dir}")


async def move_and_rename_file_robust(
    cd2: CloudDrive2Client | None,
    src_file_path: str,
    target_dir_path: str,
    new_filename: str,
    prepared_dirs: dict[str, set[str]] | None = None,
) -> str:
    """执行单个文件的移动与改名（兼容本地与 CloudDrive2，返回最终路径）。"""
    norm_src = normalize_dir_path(src_file_path)
    norm_target_dir = normalize_dir_path(target_dir_path)
    final_target_path = f"{norm_target_dir}/{new_filename}"
    old_filename = _path_basename(norm_src)
    if normalize_dir_path(final_target_path) == norm_src:
        return final_target_path

    # 检查本地文件系统
    if os.path.exists(norm_src):
        os.makedirs(norm_target_dir, exist_ok=True)
        if os.path.exists(final_target_path) and os.path.normcase(norm_src) != os.path.normcase(final_target_path):
            raise FileExistsError(f"目标已存在，禁止覆盖: {final_target_path}")
        shutil.move(norm_src, final_target_path)
        return final_target_path

    # CloudDrive2 客户端调用
    if cd2 is not None:
        prepared_dirs = prepared_dirs if prepared_dirs is not None else {}
        if norm_target_dir not in prepared_dirs:
            try:
                await cd2.mkdir(norm_target_dir)
            except Exception:
                pass  # 仅由随后成功列举确认目标已存在；读取失败继续抛出
            listed = await cd2.list_files(norm_target_dir, force_refresh=True)
            prepared_dirs[norm_target_dir] = {f.get("name", "").casefold() for f in listed}
        existing_names = prepared_dirs[norm_target_dir]
        same_directory = normalize_dir_path(_path_dirname(norm_src)) == norm_target_dir
        if new_filename.casefold() in existing_names or (not same_directory and old_filename.casefold() in existing_names):
            raise FileExistsError(f"目标目录存在同名文件，禁止覆盖: {final_target_path}")

        if not same_directory:
            mv_res = await cd2.move_file(norm_src, norm_target_dir, skip_existing=True)
            if not mv_res.get("success", False):
                raise RuntimeError(f"CD2 移动文件失败: {mv_res.get('errorMessage') or '未知错误'}")
        if old_filename != new_filename:
            temp_path = f"{norm_target_dir}/{old_filename}"
            rn_res = await cd2.rename_file(temp_path, new_filename)
            if not rn_res.get("success", False):
                raise RuntimeError(f"CD2 重命名文件失败: {rn_res.get('errorMessage') or '未知错误'}")
            existing_names.discard(old_filename.casefold())
        existing_names.add(new_filename.casefold())
        return final_target_path

    raise RuntimeError(f"无法定位文件或缺少有效存储驱动: {norm_src}")


async def delete_dir_robust_detailed(
    cd2: CloudDrive2Client | None,
    dir_path: str,
    *,
    recently_deleted_children: set[str] | None = None,
    max_retries: int = 3,
) -> tuple[bool, list[str]]:
    """安全清理空目录并返回 (是否成功, 残留条目列表)，支持 115/CD2 刚删子目录后的短退避核验。"""
    norm_dir = normalize_dir_path(dir_path)
    if os.path.isdir(norm_dir):
        try:
            entries = os.listdir(norm_dir)
            if not entries:
                os.rmdir(norm_dir)
                return True, []
            return False, sorted(entries)[:10]
        except Exception as e:
            log.warning("本地清理目录 %s 失败: %s", norm_dir, e)
            return False, [f"本地删除异常: {e}"]

    if cd2 is not None:
        recent_cf = {str(x).strip().casefold() for x in (recently_deleted_children or set()) if x}
        delays = (0.4, 0.8, 1.5)
        try:
            remaining = await list_files_robust(cd2, norm_dir, force_refresh=True)
            attempt = 0
            while remaining and recent_cf and attempt < max_retries:
                rem_names = [str(f.get("name") or _path_basename(f.get("path", ""))) for f in remaining]
                if not all(n.casefold() in recent_cf for n in rem_names if n):
                    break
                await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
                attempt += 1
                remaining = await list_files_robust(cd2, norm_dir, force_refresh=True)
            if remaining:
                leftover_labels = [
                    str(f.get("name") or _path_basename(f.get("path", "")) or "未知项")
                    for f in remaining[:10]
                ]
                return False, leftover_labels
            res = await cd2.delete_file(norm_dir)
            if isinstance(res, dict) and res.get("success") is True:
                return True, []
            err_msg = (res.get("errorMessage") if isinstance(res, dict) else "") or "云盘删除回执未确认成功"
            return False, [str(err_msg)]
        except Exception as e:
            log.warning("CD2 清理目录 %s 失败: %s", norm_dir, e)
            return False, [f"目录读取或删除异常: {e}"]
    return False, ["缺少有效存储驱动"]


async def delete_dir_robust(cd2: CloudDrive2Client | None, dir_path: str) -> bool:
    """清理空目录（兼容本地与 CloudDrive2）。"""
    ok, _ = await delete_dir_robust_detailed(cd2, dir_path, recently_deleted_children=None, max_retries=0)
    return ok


async def rename_dir_robust(
    cd2: CloudDrive2Client | None,
    old_dir_path: str,
    new_dir_name: str,
) -> tuple[str, str]:
    """原地重命名剧集目录（兼容本地文件系统与 CloudDrive2，强读父目录双端后验，返回 (新路径, 新stable_id)）。"""
    norm_old = normalize_dir_path(old_dir_path)
    clean_new_name = str(new_dir_name or "").strip().strip("/\\")
    if not norm_old or norm_old == "/" or not clean_new_name:
        raise ValueError(f"无效的目录重命名参数: {old_dir_path} -> {new_dir_name}")
    parent_dir = normalize_dir_path(_path_dirname(norm_old))
    final_new = normalize_dir_path(f"{parent_dir}/{clean_new_name}")
    if final_new == norm_old:
        return final_new, ""

    if os.path.isdir(norm_old) or (os.path.isdir(final_new) and not os.path.exists(norm_old) and cd2 is None):
        if os.path.isdir(final_new) and not os.path.exists(norm_old):
            stat = os.stat(final_new)
            return final_new, f"{stat.st_dev}:{stat.st_ino}"
        if os.path.exists(final_new) and os.path.normcase(norm_old) != os.path.normcase(final_new):
            raise FileExistsError(f"目标目录已存在，禁止覆盖: {final_new}")
        os.rename(norm_old, final_new)
        if not os.path.isdir(final_new):
            raise RuntimeError(f"本地目录重命名后未核验到目标目录: {final_new}")
        stat = os.stat(final_new)
        return final_new, f"{stat.st_dev}:{stat.st_ino}"

    if cd2 is not None:
        parent_items = await list_files_robust(cd2, parent_dir, force_refresh=True)
        old_hit = next(
            (it for it in parent_items if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{parent_dir}/{it.get('name')}") == norm_old),
            None,
        )
        new_hit = next(
            (it for it in parent_items if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{parent_dir}/{it.get('name')}") == final_new),
            None,
        )
        if old_hit is None and new_hit is not None:
            return final_new, str(new_hit.get("id") or new_hit.get("fileId") or "")
        if old_hit is None:
            raise FileNotFoundError(f"待改名的原目录已不存在，请重新生成预览: {norm_old}")
        if new_hit is not None and norm_old.casefold() != final_new.casefold():
            raise FileExistsError(f"归档库已同时存在目标同名目录，禁止覆盖: {final_new}")

        rn_res = await cd2.rename_file(norm_old, clean_new_name)
        if isinstance(rn_res, dict) and rn_res.get("success") is False:
            raise RuntimeError(f"CD2 目录重命名失败: {rn_res.get('errorMessage') or '未知错误'}")

        delays = (0.3, 0.7, 1.2)
        for attempt in range(len(delays) + 1):
            after_items = await list_files_robust(cd2, parent_dir, force_refresh=True)
            after_new = next(
                (it for it in after_items if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{parent_dir}/{it.get('name')}") == final_new),
                None,
            )
            after_old = next(
                (it for it in after_items if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{parent_dir}/{it.get('name')}") == norm_old),
                None,
            )
            if after_new is not None and after_old is None:
                return final_new, str(after_new.get("id") or after_new.get("fileId") or old_hit.get("id") or "")
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
        raise RuntimeError(f"云盘目录重命名后未通过父目录强读后验: {norm_old} -> {final_new}")

    raise RuntimeError(f"无法重命名目录，缺少有效存储驱动: {norm_old}")


async def build_directory_merge_plan(
    db: AsyncSession,
    task_id: str,
    group_id: str,
    *,
    target_path: str = "",
    source_target_path: str = "",
    season_number: int = 1,
    season_numbers: list[int] | None = None,
    all_seasons: bool = False,
    selected_prefix: str = "",
    canonical_title: str = "",
    first_air_year: str = "",
    auto_canonical_target: bool = False,
    smart_collision: bool = False,
    active_download_paths: set[str] | None = None,
    cd2_client: CloudDrive2Client | None = None,
    persist_plan: bool = True,
    force_refresh: bool = True,
    task_obj: Task | None = None,
    group_obj: DirectoryGroup | None = None,
    prefetched_season_records: list[SeasonRecord] | None = None,
) -> dict[str, Any]:
    """生成只读目录合并与前缀统一执行计划（M01–M14, G06–G09）。"""
    from app.core.episode_parser import classify_content_unit

    task = task_obj if task_obj is not None else await db.get(Task, task_id)
    group = group_obj if group_obj is not None else await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise ValueError("任务或多目录组不存在")

    settings = get_settings()
    entries = []
    try:
        entries = json.loads(group.paths_json or "[]")
    except Exception:
        entries = []

    src_entries = [e for e in entries if isinstance(e, dict) and e.get("side") == "source"]
    all_src_paths = [normalize_dir_path(e.get("norm_path")) for e in src_entries if e.get("norm_path")]

    # 1. 解析目标归档路径与源端主目标路径
    try:
        grp_ev_in = json.loads(group.evidence_json or "{}") if getattr(group, "evidence_json", None) else {}
    except Exception:
        grp_ev_in = {}
    if not isinstance(grp_ev_in, dict):
        grp_ev_in = {}

    tmdb_meta_from_ev = None
    if grp_ev_in.get("canonical_tmdb_title"):
        tmdb_year_ev = str(grp_ev_in.get("canonical_tmdb_year") or "").strip()[:4]
        tmdb_meta_from_ev = {
            "name": grp_ev_in.get("canonical_tmdb_title"),
            "original_name": grp_ev_in.get("canonical_tmdb_original_name") or "",
            "first_air_date": f"{tmdb_year_ev}-01-01" if tmdb_year_ev.isdigit() else "",
        }
    elif str(group.tmdb_id or "").strip().isdigit() and callable(getattr(db, "scalars", None)):
        import inspect as _inspect
        from app.models.metadata_cache import MetadataCache
        tid_lookup = str(group.tmdb_id).strip()
        mc_q = db.scalars(select(MetadataCache).where(MetadataCache.cache_key == f"tmdb_tv:{tid_lookup}"))
        if _inspect.isawaitable(mc_q):
            mc_obj = (await mc_q).first()
            if mc_obj and getattr(mc_obj, "payload_json", None):
                try:
                    mc_payload = json.loads(mc_obj.payload_json or "{}")
                except Exception:
                    mc_payload = {}
                if isinstance(mc_payload, dict) and mc_payload.get("name"):
                    tmdb_meta_from_ev = {
                        "name": str(mc_payload.get("name") or "").strip(),
                        "original_name": str(mc_payload.get("original_name") or "").strip(),
                        "first_air_date": str(mc_payload.get("first_air_date") or "").strip(),
                    }
                    grp_ev_in["canonical_tmdb_title"] = tmdb_meta_from_ev["name"]
                    grp_ev_in["canonical_tmdb_original_name"] = tmdb_meta_from_ev["original_name"]
                    grp_ev_in["canonical_tmdb_year"] = tmdb_meta_from_ev["first_air_date"][:4]

    target_options = build_directory_group_target_options(
        entries,
        category=group.category_key,
        tmdb_id=group.tmdb_id,
        tmdb_meta=tmdb_meta_from_ev,
        source_root=settings.source_root,
        archive_root=settings.archive_root,
    )
    candidates = target_options.get("candidate_targets") or target_options.get("candidates") or []

    norm_req_target = normalize_dir_path(target_path) if target_path else ""
    chosen_target_option = None
    if norm_req_target:
        for c in candidates:
            if normalize_dir_path(c.get("target_path")) == norm_req_target:
                chosen_target_option = c
                break

    if chosen_target_option is None and not norm_req_target and candidates:
        chosen_target_option = candidates[0]

    grp_title_clean = "" if (group.title or "").strip() in ("同一作品有多个目录", "同一作品在归档库有多个目录", "同 ID 异名目录") else (group.title or "")
    eff_canon_title = canonical_title or str(grp_ev_in.get("canonical_tmdb_title") or "").strip() or grp_title_clean
    eff_first_year = first_air_year or str(grp_ev_in.get("canonical_tmdb_year") or "").strip()

    # 计算规范目录名（G06: 规范剧名 (作品首播年) [tmdbid=ID]）
    canon_dir_name, naming_basis = build_canonical_show_dir_name(
        canonical_title=eff_canon_title,
        first_air_year=eff_first_year,
        tmdb_id=group.tmdb_id,
        existing_name=_path_basename(all_src_paths[0]) if all_src_paths else "",
    )

    archive_target_show = (
        norm_req_target
        or (normalize_dir_path(chosen_target_option.get("target_path")) if chosen_target_option else "")
        or normalize_dir_path(group.confirmed_target_path)
    )

    source_target_will_create = False
    # 确定本次源端主目录 (source_target_path)
    final_src_target = normalize_dir_path(source_target_path)
    if not final_src_target and norm_req_target and not auto_canonical_target:
        # 用户在弹窗显式勾选或自定义了目标归档目录：源端主目录与规范剧名严格与之对齐
        req_dir_name = _path_basename(norm_req_target)
        matched_src = None
        if chosen_target_option and chosen_target_option.get("source_show_paths"):
            opt_srcs = [normalize_dir_path(p) for p in chosen_target_option["source_show_paths"] if p]
            matched_src = next((p for p in opt_srcs if _path_basename(p).casefold() == req_dir_name.casefold()), None) or (opt_srcs[0] if opt_srcs else None)
        if not matched_src and req_dir_name:
            matched_src = next((p for p in all_src_paths if _path_basename(p).casefold() == req_dir_name.casefold()), None)
        if matched_src:
            final_src_target = matched_src
        elif all_src_paths and req_dir_name:
            parent_cat_dir = _path_dirname(all_src_paths[0]).rstrip("/\\")
            sep = "\\" if ("\\" in parent_cat_dir and "/" not in parent_cat_dir) else "/"
            final_src_target = normalize_dir_path(f"{parent_cat_dir}{sep}{req_dir_name}")
            source_target_will_create = True

    if not final_src_target and auto_canonical_target and all_src_paths and canon_dir_name:
        # 大小写等价检查：若已有源目录与规范目录名一致则直接复用，否则新建受控规范目录 (G06)
        matched_existing = next(
            (p for p in all_src_paths if _path_basename(p).casefold() == canon_dir_name.casefold()),
            None,
        )
        if matched_existing:
            final_src_target = matched_existing
        else:
            parent_cat_dir = _path_dirname(all_src_paths[0]).rstrip("/\\")
            sep = "\\" if ("\\" in parent_cat_dir and "/" not in parent_cat_dir) else "/"
            final_src_target = normalize_dir_path(f"{parent_cat_dir}{sep}{canon_dir_name}")
            source_target_will_create = True
            has_existing_archive = any(c.get("exists_in_archive") for c in candidates)
            if not has_existing_archive:
                if settings.archive_root and group.category_key.startswith("cat:"):
                    category_path = group.category_key.removeprefix("cat:").strip("/")
                    if category_path == "_root_":
                        category_path = ""
                    archive_target_show = normalize_dir_path(posixpath.join(settings.archive_root, category_path, canon_dir_name))
                elif archive_target_show:
                    archive_target_show = normalize_dir_path(
                        f"{_path_dirname(archive_target_show)}/{canon_dir_name}"
                    )

    if not final_src_target:
        if chosen_target_option and chosen_target_option.get("source_show_paths"):
            final_src_target = normalize_dir_path(chosen_target_option["source_show_paths"][0])
        elif all_src_paths:
            canonical_name = normalize_dir_basename(eff_canon_title or "")
            best_match = None
            for p in all_src_paths:
                bname = normalize_dir_basename(_path_basename(p))
                if canonical_name and bname == canonical_name:
                    best_match = p
                    break
            final_src_target = best_match or all_src_paths[0]

    # 待并入的其他源目录列表（大小写等价去重）
    merge_from_show_paths = [
        p for p in all_src_paths if p.casefold() != final_src_target.casefold()
    ]

    block_reasons: list[str] = []
    can_execute = True

    if not final_src_target:
        can_execute = False
        block_reasons.append("未能确定源端目标主目录")

    arc_entries = [e for e in entries if isinstance(e, dict) and e.get("side") == "archive" and e.get("norm_path")]
    archive_paths = {normalize_dir_path(e.get("norm_path")) for e in arc_entries if e.get("norm_path")}
    norm_arc_target = normalize_dir_path(archive_target_show) if archive_target_show else ""
    archive_dir_rename: dict[str, Any] | None = None

    if len(arc_entries) == 1 and norm_arc_target:
        only_arc_ent = arc_entries[0]
        only_arc_path = normalize_dir_path(only_arc_ent.get("norm_path") or "")
        if only_arc_path and only_arc_path != norm_arc_target:
            if normalize_dir_path(_path_dirname(only_arc_path)) == normalize_dir_path(_path_dirname(norm_arc_target)):
                arc_parent_dir = normalize_dir_path(_path_dirname(only_arc_path))
                arc_parent_listing: list[dict[str, Any]] | None = None
                if cd2_client is not None or os.path.isdir(arc_parent_dir):
                    try:
                        arc_parent_listing = await list_files_robust(cd2_client, arc_parent_dir, force_refresh=True)
                    except Exception as arc_err:
                        can_execute = False
                        block_reasons.append(f"读取归档库父目录失败，暂无法核实异名目录改名条件: {arc_err}")
                if arc_parent_listing is not None:
                    old_live = next(
                        (it for it in arc_parent_listing if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{arc_parent_dir}/{it.get('name')}") == only_arc_path),
                        None,
                    )
                    new_live = next(
                        (it for it in arc_parent_listing if it.get("isDirectory") and normalize_dir_path(it.get("path") or f"{arc_parent_dir}/{it.get('name')}") == norm_arc_target),
                        None,
                    )
                    if new_live is not None and old_live is not None and only_arc_path.casefold() != norm_arc_target.casefold():
                        can_execute = False
                        block_reasons.append(
                            f"归档库已同时存在「{_path_basename(only_arc_path)}」与「{_path_basename(norm_arc_target)}」两个目录，请先核查归档库重复目录"
                        )
                    elif old_live is not None:
                        archive_dir_rename = {
                            "old_path": only_arc_path,
                            "old_name": _path_basename(only_arc_path),
                            "new_path": norm_arc_target,
                            "new_name": _path_basename(norm_arc_target),
                            "old_id": str(old_live.get("id") or old_live.get("fileId") or only_arc_ent.get("stable_id") or ""),
                            "seasons": sorted({int(s) for s in (only_arc_ent.get("seasons") or []) if str(s).isdigit()}),
                        }

    align_only = bool(
        not merge_from_show_paths
        and len(all_src_paths) == 1
        and not source_target_will_create
        and archive_target_show
        and len(archive_paths) <= 1
        and archive_dir_rename is None
    )
    if not merge_from_show_paths and not align_only and archive_dir_rename is None:
        can_execute = False
        block_reasons.append("源端无需归并，但归档目标尚不能唯一确定")

    for p in merge_from_show_paths:
        if p == final_src_target or final_src_target.startswith(f"{p}/") or p.startswith(f"{final_src_target}/"):
            can_execute = False
            block_reasons.append(f"源目录与目标目录存在自指或嵌套包含关系: {p} <-> {final_src_target}")

    # 确定本次作用季列表（G08: 支持一次组级计划覆盖多个季）
    probe_cache: dict[str, list[dict[str, Any]]] = {}
    inventory_snapshots: dict[str, list[dict[str, Any]]] = {}

    async def read_inventory(path):
        # 归并决策不能使用云盘尚未加载的空缓存；每个目录本次只强读一次。
        if path not in probe_cache:
            listing = await list_files_robust(cd2_client, path, force_refresh=True)
            probe_cache[path] = listing
            inventory_snapshots[path] = _directory_inventory_snapshot(listing)
        return probe_cache[path]

    discovered_seasons: set[int] = set()
    if season_numbers:
        discovered_seasons.update(int(s) for s in season_numbers if int(s) > 0)
    elif all_seasons:
        for src_show in merge_from_show_paths:
            root_entries_probe = await read_inventory(src_show)
            probe_cache[src_show] = root_entries_probe
            for re_item in root_entries_probe:
                if re_item.get("isDirectory"):
                    m_s = re.match(r"(?i)^(?:Season\s*|S)(\d{1,2})$", re_item["name"])
                    if m_s and int(m_s.group(1)) > 0:
                        discovered_seasons.add(int(m_s.group(1)))
        # 已知季也纳入收尾，不能因空根回落为 S01 而遗留 S06/S07 的旧记录。
        for entry in entries:
            if entry.get("side") == "source":
                discovered_seasons.update(int(sn) for sn in entry.get("seasons", []) if int(sn) > 0)
        if not discovered_seasons:
            discovered_seasons.add(int(season_number))
    else:
        discovered_seasons.add(int(season_number))

    target_seasons = sorted(discovered_seasons)
    primary_season = target_seasons[0]

    raw_target_show_title = _path_basename(final_src_target) or _path_basename(archive_target_show)
    raw_target_show_title = re.sub(r"\s*\[tmdbid[=:]\d+\]\s*$", "", raw_target_show_title, flags=re.I).strip()
    raw_target_show_title = re.sub(r"\s*\(\d{4}\)\s*$", "", raw_target_show_title).strip()
    target_clean_name = (
        sanitize_fs_name(canonical_title)
        or sanitize_fs_name(raw_target_show_title)
        or eff_canon_title
    )

    active_dl_norm = {str(x).strip().rstrip("/").lower() for x in (active_download_paths or set()) if x}

    files_to_move: list[dict[str, Any]] = []
    collision_dedup_items: list[dict[str, Any]] = []
    isolated_conflicts: list[dict[str, Any]] = []
    deferred_active_downloads: list[dict[str, Any]] = []
    assets_to_preserve: list[dict[str, Any]] = []
    junk_files_to_clean: list[dict[str, Any]] = []
    redundant_scrape_to_clean: list[dict[str, Any]] = []
    remaining_seasons: list[str] = []
    directories_to_clean: list[str] = []
    per_season_prefixes: dict[int, dict[str, Any]] = {}

    async def inspect_empty_subtree(
        dir_path: str, *, depth: int = 0, max_depth: int = 3, allow_legacy_aux: bool = False
    ) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        """只读递归盘点子目录：
        - 普通子目录：仅当内部 0 有效文件（全空或仅系统/刮削临时垃圾）时返回可安全回收清单；
        - 历史遗留「合并保留」目录 (allow_legacy_aux=True)：若内部 100% 为刮削图/NFO/txt 或临时垃圾（0 视频/字幕/未知文件），一并纳入原地清理。
        """
        items = await read_inventory(dir_path)
        sub_junk: list[dict[str, Any]] = []
        sub_scrape: list[dict[str, Any]] = []
        sub_dirs: list[str] = []
        for it in items:
            it_name = str(it.get("name") or "")
            it_path = it.get("path") or f"{dir_path.rstrip('/')}/{it_name}"
            if it.get("isDirectory"):
                if depth >= max_depth:
                    return False, [], [], []
                child_aux = allow_legacy_aux or (it_name == "合并保留")
                ok_child, c_junk, c_scrape, c_dirs = await inspect_empty_subtree(
                    it_path, depth=depth + 1, max_depth=max_depth, allow_legacy_aux=child_aux
                )
                if not ok_child:
                    return False, [], [], []
                sub_junk.extend(c_junk)
                sub_scrape.extend(c_scrape)
                sub_dirs.extend(c_dirs)
            else:
                if _is_ignorable_junk_file(it_name):
                    sub_junk.append({
                        "source_path": it_path,
                        "file_name": it_name,
                        "source_snapshot": build_file_fingerprints([it]).get(it_path),
                    })
                elif allow_legacy_aux and is_disposable_legacy_aux_file(it_name):
                    sub_scrape.append({
                        "source_path": it_path,
                        "file_name": it_name,
                        "source_snapshot": build_file_fingerprints([it]).get(it_path),
                        "reason": "清理历史遗留「合并保留」冗余刮削文件",
                    })
                else:
                    return False, [], [], []
        sub_dirs.append(dir_path)
        return True, sub_junk, sub_scrape, sub_dirs

    # 预先读取目标根文件以处理剧根公共刮削资产 (M09 · v2.5.85 废除生成合并保留)
    target_root_files = [] if source_target_will_create else await read_inventory(final_src_target)
    target_root_names_lower = {tf["name"].lower() for tf in target_root_files if not tf.get("isDirectory")}
    # 若目标规范目录自身已残留旧版生成的「合并保留」纯刮削目录，顺带核验并纳入清理
    for tf in target_root_files:
        if tf.get("isDirectory") and tf.get("name") == "合并保留":
            t_hb_path = tf.get("path") or f"{final_src_target}/合并保留"
            ok_hb, hb_junk, hb_scrape, hb_dirs = await inspect_empty_subtree(t_hb_path, allow_legacy_aux=True)
            if ok_hb:
                junk_files_to_clean.extend(hb_junk)
                redundant_scrape_to_clean.extend(hb_scrape)
                directories_to_clean.extend(hb_dirs)
    target_s0_map_cf: dict[str, dict[str, Any]] | None = None

    # 检查旧剧根公共刮削资产、空壳子目录、Season 0 特辑与未纳入本次合并的其他季
    for old_src_show in merge_from_show_paths:
        root_entries = await read_inventory(old_src_show)
        old_remaining_for_show: list[str] = []
        show_has_isolated_or_deferred = False
        old_dir_tag = posixpath.basename(old_src_show)

        for re_item in root_entries:
            if re_item.get("isDirectory"):
                dir_name = re_item["name"]
                dir_path = re_item.get("path") or f"{old_src_show}/{dir_name}"
                m_s = re.match(r"(?i)^(?:Season\s*|S)(\d{1,2})$", dir_name)
                is_special_dir = bool(_SPECIAL_SEASON_DIR_RE.match(dir_name))

                if is_special_dir and all_seasons:
                    ok_empty, sp_junk, sp_scrape, sp_dirs = await inspect_empty_subtree(dir_path)
                    if ok_empty:
                        junk_files_to_clean.extend(sp_junk)
                        redundant_scrape_to_clean.extend(sp_scrape)
                        directories_to_clean.extend(sp_dirs)
                        continue
                    sp_entries = await read_inventory(dir_path)
                    if target_s0_map_cf is None:
                        t_s0_exists = any(
                            e.get("isDirectory") and _SPECIAL_SEASON_DIR_RE.match(e.get("name", ""))
                            for e in target_root_files
                        )
                        t_s0_files = await read_inventory(f"{final_src_target}/Season 0") if t_s0_exists else []
                        target_s0_map_cf = {str(x.get("name") or "").casefold(): x for x in t_s0_files if not x.get("isDirectory")}
                    sp_blocked = False
                    for sp_f in sp_entries:
                        sp_name = str(sp_f.get("name") or "")
                        sp_path = sp_f.get("path") or f"{dir_path}/{sp_name}"
                        if sp_f.get("isDirectory"):
                            ok_sub, sj, ss, sd = await inspect_empty_subtree(sp_path, allow_legacy_aux=(sp_name == "合并保留"))
                            if ok_sub:
                                junk_files_to_clean.extend(sj)
                                redundant_scrape_to_clean.extend(ss)
                                directories_to_clean.extend(sd)
                                continue
                            isolated_conflicts.append({
                                "season_number": 0,
                                "source_path": sp_path,
                                "filename": sp_name,
                                "reason": "特辑季内存在非空子目录，保留原目录",
                            })
                            sp_blocked = True
                            show_has_isolated_or_deferred = True
                            continue
                        if _is_ignorable_junk_file(sp_name):
                            junk_files_to_clean.append({
                                "source_path": sp_path,
                                "file_name": sp_name,
                                "source_snapshot": build_file_fingerprints([sp_f]).get(sp_path),
                            })
                            continue
                        if is_standard_scrape_asset(sp_name):
                            if sp_name.casefold() not in target_s0_map_cf:
                                dest_dir = f"{final_src_target}/Season 0"
                                target_s0_map_cf[sp_name.casefold()] = sp_f
                                assets_to_preserve.append({
                                    "source_path": sp_path,
                                    "file_name": sp_name,
                                    "target_dir": dest_dir,
                                    "target_path": f"{dest_dir}/{sp_name}",
                                    "source_snapshot": build_file_fingerprints([sp_f]).get(sp_path),
                                    "description": "补齐 Season 0 刮削元数据",
                                })
                            else:
                                redundant_scrape_to_clean.append({
                                    "source_path": sp_path,
                                    "file_name": sp_name,
                                    "source_snapshot": build_file_fingerprints([sp_f]).get(sp_path),
                                    "reason": "目标 Season 0 已存在同名刮削元数据，清理源端冗余副本",
                                })
                            continue
                        dest_dir = f"{final_src_target}/Season 0"
                        if sp_name.casefold() not in target_s0_map_cf:
                            final_sp_name = sp_name
                            dest_desc = "先导特辑/特别篇迁入目标 Season 0"
                        else:
                            existing_sp = target_s0_map_cf[sp_name.casefold()]
                            if int(sp_f.get("size") or 0) > 0 and int(sp_f.get("size") or 0) == int(existing_sp.get("size") or 0):
                                collision_dedup_items.append({
                                    "season_number": 0,
                                    "source_path": sp_path,
                                    "source_filename": sp_name,
                                    "source_snapshot": build_file_fingerprints([sp_f]).get(sp_path),
                                    "target_snapshot": build_file_fingerprints([existing_sp]).get(existing_sp.get("path")),
                                    "replaced_by": existing_sp["name"],
                                    "replaced_by_path": existing_sp.get("path", ""),
                                    "reason": f"目标 Season 0 已存在同大小同名特辑 [{existing_sp['name']}]，清理冗余副本",
                                })
                                continue
                            final_sp_name = _make_flat_noncolliding_name(sp_name, old_dir_tag, set(target_s0_map_cf.keys()))
                            dest_desc = f"特辑同名异文件，扁平保留于目标 Season 0 ({final_sp_name})"
                        target_s0_map_cf[final_sp_name.casefold()] = sp_f
                        assets_to_preserve.append({
                            "source_path": sp_path,
                            "file_name": final_sp_name,
                            "orig_file_name": sp_name,
                            "target_dir": dest_dir,
                            "target_path": f"{dest_dir}/{final_sp_name}",
                            "source_snapshot": build_file_fingerprints([sp_f]).get(sp_path),
                            "description": dest_desc,
                        })
                    if not sp_blocked:
                        directories_to_clean.append(dir_path)
                    continue

                if m_s and int(m_s.group(1)) not in target_seasons:
                    rem_label = f"{old_dir_tag}/{dir_name}"
                    remaining_seasons.append(rem_label)
                    old_remaining_for_show.append(rem_label)
                elif not m_s:
                    ok_empty, ex_junk, ex_scrape, ex_dirs = await inspect_empty_subtree(
                        dir_path, allow_legacy_aux=(dir_name == "合并保留")
                    )
                    if ok_empty:
                        junk_files_to_clean.extend(ex_junk)
                        redundant_scrape_to_clean.extend(ex_scrape)
                        directories_to_clean.extend(ex_dirs)
                        continue
                    rem_label = f"{old_dir_tag}/{dir_name}"
                    remaining_seasons.append(rem_label)
                    old_remaining_for_show.append(rem_label)
                    can_execute = False
                    block_reasons.append(f"季外子目录包含非刮削待核实内容: {rem_label}")
            else:
                fname = re_item["name"]
                fpath = re_item["path"]
                if _is_ignorable_junk_file(fname):
                    junk_files_to_clean.append({
                        "source_path": fpath,
                        "file_name": fname,
                        "source_snapshot": build_file_fingerprints([re_item]).get(fpath),
                    })
                    continue
                if is_standard_scrape_asset(fname):
                    if fname.lower() not in target_root_names_lower:
                        target_root_names_lower.add(fname.lower())
                        assets_to_preserve.append({
                            "source_path": fpath,
                            "file_name": fname,
                            "target_dir": final_src_target,
                            "target_path": f"{final_src_target}/{fname}",
                            "source_snapshot": build_file_fingerprints([re_item]).get(fpath),
                            "description": "迁入目标剧根补齐刮削元数据",
                        })
                    else:
                        redundant_scrape_to_clean.append({
                            "source_path": fpath,
                            "file_name": fname,
                            "source_snapshot": build_file_fingerprints([re_item]).get(fpath),
                            "reason": f"目标剧根已存在同名刮削元数据 [{fname}]，清理旧目录冗余副本",
                        })
                else:
                    # 非标准刮削、非媒体未知文件：不制造「合并保留」污染目录，直接标记冲突由人工确认
                    isolated_conflicts.append({
                        "season_number": 0,
                        "source_path": fpath,
                        "filename": fname,
                        "reason": f"旧剧根存在未知非刮削文件 [{fname}]，保留原目录待人工核实",
                    })
                    show_has_isolated_or_deferred = True
                    if not all_seasons:
                        can_execute = False
                        block_reasons.append(f"旧剧根存在未知非刮削文件: {fname}")

        # 逐季规划移动与改名 (G07, G08, G09)
        for cur_sn in target_seasons:
            season_entry = next((e for e in root_entries if e.get("isDirectory") and re.fullmatch(rf"(?:Season\s*|S)0*{cur_sn}", e.get("name", ""), re.I)), None)
            if not season_entry:
                continue
            old_season_dir = season_entry.get("path") or f"{old_src_show}/{season_entry['name']}"
            old_season_files = await read_inventory(old_season_dir)
            if not old_season_files:
                directories_to_clean.append(old_season_dir)
                continue

            target_season_dir = f"{final_src_target}/Season {cur_sn}"
            if cur_sn not in per_season_prefixes:
                target_exists = any(e.get("isDirectory") and e.get("name") == f"Season {cur_sn}" for e in target_root_files)
                t_files_raw = await read_inventory(target_season_dir) if target_exists else []
                t_file_map = {f["name"]: f for f in t_files_raw if not f.get("isDirectory")}
                chosen_p, p_samples, p_basis = select_prefix_with_basis(
                    list(t_file_map.keys()),
                    season_number=cur_sn,
                    canonical_title=target_clean_name,
                    selected_prefix=selected_prefix if cur_sn == primary_season else "",
                )
                per_season_prefixes[cur_sn] = {
                    "chosen_prefix": chosen_p,
                    "prefix_samples": p_samples,
                    "prefix_selection_basis": p_basis,
                    "target_file_map": t_file_map,
                    "planned_target_names": set(),
                }

            s_ctx = per_season_prefixes[cur_sn]
            s_chosen_prefix = s_ctx["chosen_prefix"]
            t_file_map = s_ctx["target_file_map"]
            planned_names = s_ctx["planned_target_names"]
            season_has_blocked = False

            for f in old_season_files:
                if f.get("isDirectory"):
                    sub_name = str(f.get("name") or "")
                    sub_dir_path = f.get("path") or f"{old_season_dir}/{sub_name}"
                    ok_sub, sj, ss, sd = await inspect_empty_subtree(
                        sub_dir_path, allow_legacy_aux=(sub_name == "合并保留")
                    )
                    if ok_sub:
                        junk_files_to_clean.extend(sj)
                        redundant_scrape_to_clean.extend(ss)
                        directories_to_clean.extend(sd)
                        continue
                    isolated_conflicts.append({"season_number": cur_sn, "source_path": f.get("path"),
                        "filename": f.get("name"), "reason": "季内子目录含非刮削待核对文件，保留原目录"})
                    season_has_blocked = True
                    show_has_isolated_or_deferred = True
                    continue
                fname = f["name"]
                fpath = f["path"]
                if _is_ignorable_junk_file(fname):
                    junk_files_to_clean.append({
                        "source_path": fpath,
                        "file_name": fname,
                        "source_snapshot": build_file_fingerprints([f]).get(fpath),
                    })
                    continue
                fpath_low = str(fpath).strip().rstrip("/").lower()

                # 检查活动下载器路径依赖：仅局部延后，不丢失下载器关联
                if active_dl_norm and any(fpath_low == ap or ap in fpath_low for ap in active_dl_norm):
                    deferred_active_downloads.append({
                        "season_number": cur_sn,
                        "source_path": fpath,
                        "filename": fname,
                        "reason": "下载器存在活动写入路径依赖，已局部延后",
                    })
                    season_has_blocked = True
                    show_has_isolated_or_deferred = True
                    continue

                # 检查显式异作品 TMDB ID 冲突（G07：局部隔离争议文件/季，不阻断其他干净季）
                explicit_fid = detect_explicit_file_tmdb_id(fname)
                if explicit_fid and group.tmdb_id and str(explicit_fid) != str(group.tmdb_id):
                    isolated_conflicts.append({
                        "season_number": cur_sn,
                        "source_path": fpath,
                        "filename": fname,
                        "file_tmdb_id": explicit_fid,
                        "group_tmdb_id": str(group.tmdb_id),
                        "reason": f"文件显式标注异作品 TMDB ID ({explicit_fid} != {group.tmdb_id})，已局部隔离",
                    })
                    season_has_blocked = True
                    show_has_isolated_or_deferred = True
                    continue

                # 错季校验 (M06)
                if is_mismatched_season_file(fname, cur_sn):
                    if all_seasons:
                        isolated_conflicts.append({
                            "season_number": cur_sn,
                            "source_path": fpath,
                            "filename": fname,
                            "reason": f"错季文件冲突：{fname} 包含非第 {cur_sn} 季标记，已局部隔离",
                        })
                        season_has_blocked = True
                        show_has_isolated_or_deferred = True
                    else:
                        can_execute = False
                        block_reasons.append(f"错季文件冲突：{fname} 包含非第 {cur_sn} 季集号标记，已拦截盲改")
                    continue

                # 拆分前缀与季集标记边界 (M03)
                boundary = split_season_episode_boundary(fname, cur_sn)
                if not boundary:
                    # season.nfo、海报等标准季级刮削文件：目标季缺失则补齐，已存在则作为冗余刮削安全清理，绝不生成「合并保留」子目录
                    if not is_video_file(fname) and not is_subtitle_file(fname):
                        t_names_cf = {k.casefold() for k in t_file_map} | {k.casefold() for k in planned_names}
                        if is_standard_scrape_asset(fname) or is_disposable_legacy_aux_file(fname):
                            if is_standard_scrape_asset(fname) and fname.casefold() not in t_names_cf:
                                planned_names.add(fname)
                                assets_to_preserve.append({
                                    "source_path": fpath,
                                    "file_name": fname,
                                    "target_dir": target_season_dir,
                                    "target_path": f"{target_season_dir}/{fname}",
                                    "source_snapshot": build_file_fingerprints([f]).get(fpath),
                                    "description": "迁入目标季补齐刮削元数据",
                                })
                            else:
                                redundant_scrape_to_clean.append({
                                    "source_path": fpath,
                                    "file_name": fname,
                                    "source_snapshot": build_file_fingerprints([f]).get(fpath),
                                    "reason": f"目标季已存在或无需重复保留刮削文件 [{fname}]，清理冗余副本",
                                })
                            continue
                        # 未知非刮削附件：显式隔离由人工确认，不建合并保留目录
                        isolated_conflicts.append({
                            "season_number": cur_sn,
                            "source_path": fpath,
                            "filename": fname,
                            "reason": f"季内存在未知非刮削附件 [{fname}]，已局部隔离",
                        })
                        season_has_blocked = True
                        show_has_isolated_or_deferred = True
                        if not all_seasons:
                            can_execute = False
                            block_reasons.append(f"季内存在未知非刮削附件: {fname}")
                        continue
                    if all_seasons:
                        isolated_conflicts.append({
                            "season_number": cur_sn,
                            "source_path": fpath,
                            "filename": fname,
                            "reason": f"命名标记冲突：{fname} 缺少有效季集标记，已局部隔离",
                        })
                        season_has_blocked = True
                        show_has_isolated_or_deferred = True
                    else:
                        can_execute = False
                        block_reasons.append(f"命名标记冲突：{fname} 缺少代表本季的有效季集标记，需人工核实")
                    continue

                orig_prefix, orig_suffix = boundary
                new_filename = f"{s_chosen_prefix}{orig_suffix}"
                dest_season_dir = target_season_dir

                # 冲突检测与智能防覆盖处置 (M07, G09 · 扁平共存零子目录)
                is_conflict = False
                conflict_reason = ""
                collision_resolution = ""

                if new_filename in t_file_map or new_filename in planned_names:
                    if smart_collision:
                        existing_f = t_file_map.get(new_filename)
                        src_unit = classify_content_unit(fname, season_number=cur_sn, filepath=fpath, file_size=int(f.get("size") or 0))
                        tgt_unit = (
                            classify_content_unit(existing_f["name"], season_number=cur_sn, filepath=existing_f.get("path", ""), file_size=int(existing_f.get("size") or 0))
                            if existing_f
                            else None
                        )
                        if (
                            existing_f
                            and is_video_file(fname)
                            and src_unit.get("content_kind") == "regular"
                            and bool(src_unit.get("episode_numbers"))
                            and src_unit["content_unit_key"] == tgt_unit["content_unit_key"]
                            and int(f.get("size") or 0) > 0
                            and int(existing_f.get("size") or 0) > 0
                            and int(f.get("size") or 0) <= int(existing_f.get("size") or 0)
                        ):
                            # 已证实等价副本且目标侧不劣于源侧 -> 归入副本清理，绝不覆盖
                            collision_dedup_items.append({
                                "season_number": cur_sn,
                                "source_path": fpath,
                                "source_filename": fname,
                                "source_snapshot": build_file_fingerprints([f]).get(fpath),
                                "target_snapshot": build_file_fingerprints([existing_f]).get(existing_f.get("path")),
                                "replaced_by": existing_f["name"],
                                "replaced_by_path": existing_f.get("path", ""),
                                "reason": f"与目标目录同名文件 [{existing_f['name']}] 为同内容等价副本，转入副本清理",
                            })
                            continue
                        # 不同内容或无法证明等价 -> 优先保留原区分前缀；若仍重名则在同季目录内附加安全区分标签扁平存放（供后续批量冗余清理识别选优，绝不创建合并保留子目录）
                        if fname not in t_file_map and fname not in planned_names:
                            new_filename = fname
                            collision_resolution = "keep_original_prefix"
                        else:
                            occupied_cf = {k.casefold() for k in t_file_map} | {k.casefold() for k in planned_names}
                            new_filename = _make_flat_noncolliding_name(fname, old_dir_tag, occupied_cf)
                            collision_resolution = "flat_disambiguated_name"
                    else:
                        is_conflict = True
                        conflict_reason = (
                            f"目标目录已存在同名文件: {new_filename}，禁止覆盖"
                            if new_filename in t_file_map
                            else f"待移入文件改名后同名冲突: {new_filename}"
                        )
                        can_execute = False
                        block_reasons.append(conflict_reason)

                planned_names.add(new_filename)

                pe = parse_episode(fname, fpath, f.get("size", 0))
                is_sub = is_subtitle_file(fname)
                is_vid = is_video_file(fname)

                files_to_move.append({
                    "season_number": cur_sn,
                    "source_path": fpath,
                    "source_filename": fname,
                    "new_filename": new_filename,
                    "target_dir": dest_season_dir,
                    "target_path": f"{dest_season_dir}/{new_filename}",
                    "kind": "video" if is_vid else ("subtitle" if is_sub else "other"),
                    "episode_numbers": pe.episode_numbers,
                    "is_special": pe.is_special,
                    "size_bytes": f.get("size", 0),
                    "source_snapshot": build_file_fingerprints([f]).get(fpath),
                    "is_conflict": is_conflict,
                    "conflict_reason": conflict_reason,
                    "collision_resolution": collision_resolution,
                })

            if not season_has_blocked:
                directories_to_clean.append(old_season_dir)

        if not old_remaining_for_show and not show_has_isolated_or_deferred:
            directories_to_clean.append(old_src_show)

    # 拟清理目录按路径深度倒序（最深子目录优先，旧剧根最后）
    directories_to_clean = sorted(
        list(dict.fromkeys(directories_to_clean)),
        key=lambda p: (-len(normalize_dir_path(p).split("/")), p),
    )

    if source_target_will_create and not (files_to_move or assets_to_preserve):
        can_execute = False
        block_reasons.append("源目录强制读取后未发现可迁入内容，不能创建空目标并迁移媒体记录")

    is_empty_shell_cleanup = bool(
        merge_from_show_paths
        and not files_to_move
        and not collision_dedup_items
        and not assets_to_preserve
        and bool(directories_to_clean or junk_files_to_clean or redundant_scrape_to_clean)
        and not remaining_seasons
        and not isolated_conflicts
        and not deferred_active_downloads
    )

    has_any_action = bool(
        files_to_move
        or collision_dedup_items
        or assets_to_preserve
        or directories_to_clean
        or junk_files_to_clean
        or redundant_scrape_to_clean
        or archive_dir_rename
        or align_only
    )
    if can_execute and not has_any_action:
        can_execute = False
        if remaining_seasons:
            block_reasons.append(
                f"旧目录仍包含未纳入本次合并的子目录（{'、'.join(remaining_seasons[:5])}），请切换全季合并或核查残留内容"
            )
        else:
            block_reasons.append("旧目录无可执行的迁移或空目录收尾动作，请核查残留文件后重试")

    # 若主季尚未填充前缀信息（例如无旧源季迁入本季，或仅执行归档库异名改名/仅保存指向）
    if primary_season not in per_season_prefixes:
        target_season_dir = f"{final_src_target}/Season {primary_season}"
        target_exists = any(e.get("isDirectory") and e.get("name") == f"Season {primary_season}" for e in target_root_files)
        # 仅轻量读取用于前缀样本展示，不将未发生任何文件迁入的目标季目录写入 inventory_snapshots
        t_files_raw = (
            await list_files_robust(cd2_client, target_season_dir, force_refresh=False)
            if (target_exists and merge_from_show_paths)
            else []
        )
        t_names = [f["name"] for f in t_files_raw if not f.get("isDirectory")]
        chosen_p, p_samples, p_basis = select_prefix_with_basis(
            t_names, season_number=primary_season, canonical_title=target_clean_name, selected_prefix=selected_prefix
        )
        per_season_prefixes[primary_season] = {
            "chosen_prefix": chosen_p,
            "prefix_samples": p_samples,
            "prefix_selection_basis": p_basis,
        }

    primary_p_ctx = per_season_prefixes[primary_season]
    prefix_samples = primary_p_ctx["prefix_samples"]
    chosen_prefix = primary_p_ctx["chosen_prefix"]
    prefix_selection_basis = primary_p_ctx["prefix_selection_basis"]

    # 检查是否连载中（用于前端提示）
    is_airing = False
    if prefetched_season_records is not None:
        target_recs = [
            r for r in prefetched_season_records
            if r.task_id == task_id and r.show_path == final_src_target and r.season_number in target_seasons
        ]
    else:
        target_recs = list((await db.scalars(
            select(SeasonRecord).where(
                SeasonRecord.task_id == task_id,
                SeasonRecord.show_path == final_src_target,
                SeasonRecord.season_number.in_(target_seasons),
            )
        )).all())
    if target_recs:
        rec0 = target_recs[0]
        ev = json.loads(rec0.evidence_json or "{}") if getattr(rec0, "evidence_json", None) else {}
        b_ev = ev.get("broadcast_evidence") or {}
        is_airing = bool(rec0.status == "airing" or b_ev.get("status") in ("airing", "upcoming"))

    # 若源端无任何待归并旧目录且无源端文件/空壳清理动作（如纯归档库异名改名或仅保存指向），无需持有源目标目录快照
    if (
        not merge_from_show_paths
        and not files_to_move
        and not collision_dedup_items
        and not assets_to_preserve
        and not directories_to_clean
        and not junk_files_to_clean
        and not redundant_scrape_to_clean
    ):
        inventory_snapshots = {}

    plan_id = f"plan_merge_{uuid4().hex[:12]}"
    plan = {
        "plan_id": plan_id,
        "rules_version": "v2.5.53",
        "task_id": task_id,
        "group_id": group_id,
        "canonical_dir_name": canon_dir_name,
        "naming_basis": naming_basis,
        "source_target_show_path": final_src_target,
        "source_target_will_create": source_target_will_create,
        "archive_target_show_path": archive_target_show,
        "season_number": primary_season,
        "affected_seasons": target_seasons,
        "is_airing": is_airing,
        "airing_notice": "合并后继续留源，不表示全季已归档" if is_airing else "",
        "prefix_samples": prefix_samples,
        "chosen_prefix": chosen_prefix,
        "prefix_selection_basis": prefix_selection_basis,
        "per_season_prefixes": {
            str(sn): {
                "chosen_prefix": ctx["chosen_prefix"],
                "prefix_selection_basis": ctx["prefix_selection_basis"],
            }
            for sn, ctx in per_season_prefixes.items()
        },
        "merge_from_show_paths": merge_from_show_paths,
        "files_to_move": files_to_move,
        "collision_dedup_items": collision_dedup_items,
        "isolated_conflicts": isolated_conflicts,
        "deferred_active_downloads": deferred_active_downloads,
        "assets_to_preserve": assets_to_preserve,
        "redundant_scrape_to_clean": redundant_scrape_to_clean,
        "junk_files_to_clean": junk_files_to_clean,
        "is_empty_shell_cleanup": is_empty_shell_cleanup,
        "directories_to_clean": directories_to_clean,
        "remaining_seasons": remaining_seasons,
        "archive_dir_rename": archive_dir_rename,
        "can_execute": can_execute,
        "align_only": align_only,
        "inventory_snapshots": inventory_snapshots,
        "block_reasons": list(dict.fromkeys(block_reasons)),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    # 持久化暂存至 group.evidence_json
    if persist_plan:
        try:
            grp_ev = json.loads(group.evidence_json or "{}")
        except Exception:
            grp_ev = {}
        for _mk in ("canonical_tmdb_title", "canonical_tmdb_original_name", "canonical_tmdb_year"):
            if grp_ev_in.get(_mk) and not grp_ev.get(_mk):
                grp_ev[_mk] = grp_ev_in[_mk]
        grp_ev["latest_merge_plan"] = plan
        group.evidence_json = json.dumps(grp_ev, ensure_ascii=False)
        await db.flush()

    return plan


async def execute_directory_merge(
    db: AsyncSession,
    task_id: str,
    group_id: str,
    *,
    plan_id: str = "",
    cd2_client: CloudDrive2Client | None = None,
    skip_summary_refresh: bool = False,
) -> dict[str, Any]:
    """执行已通过预检的同作品源端目录合并与前缀统一计划（M01–M14）。"""
    task = await db.get(Task, task_id)
    group = await db.get(DirectoryGroup, group_id)
    if not task or not group or group.task_id != task_id:
        raise ValueError("任务或多目录组不存在")

    grp_ev = json.loads(group.evidence_json or "{}") if getattr(group, "evidence_json", None) else {}
    plan = grp_ev.get("latest_merge_plan") or {}
    last_receipt = grp_ev.get("last_merge_receipt") or {}

    if not plan or (plan_id and plan.get("plan_id") != plan_id):
        raise ValueError("未找到匹配且有效的合并执行计划，请重新生成预览")

    # M12 幂等返回：同一 plan_id 已完整确认执行过时，直接返回已完成回执（若有待重试刷新则仅补刷目录）
    if getattr(group, "status", None) == "confirmed" and last_receipt.get("plan_id") and last_receipt.get("plan_id") == plan.get("plan_id"):
        cd2_idem = cd2_client or CloudDrive2Client()
        still_failed: list[str] = []
        for rf_item in last_receipt.get("refresh_failed") or []:
            rf_dir = str(rf_item).split(": ", 1)[0].strip()
            if rf_dir:
                try:
                    await cd2_idem.list_files(rf_dir, force_refresh=True)
                except Exception as e:
                    still_failed.append(f"{rf_dir}: {e}")
        return {
            "ok": True,
            "idempotent": True,
            "group_id": group.id,
            "plan_id": plan.get("plan_id"),
            "affected_seasons": last_receipt.get("affected_seasons") or [],
            "summary": {},
            "moved_count": len(last_receipt.get("moved_files") or []),
            "renamed_count": len(last_receipt.get("renamed_files") or []),
            "dedup_cleaned_count": len(last_receipt.get("dedup_cleaned_files") or []),
            "cleaned_dirs": last_receipt.get("cleaned_dirs") or [],
            "preserved_assets": last_receipt.get("preserved_assets") or [],
            "refresh_failed": still_failed,
            "message": "该合并计划已完成，幂等返回已完成回执",
        }

    if not plan.get("can_execute"):
        reasons = "; ".join(plan.get("block_reasons") or ["存在阻止合并的冲突"])
        raise ValueError(f"该合并计划存在冲突，禁止执行: {reasons}")

    cd2 = cd2_client or CloudDrive2Client()

    source_target_show = plan["source_target_show_path"]
    archive_target_show = plan["archive_target_show_path"]
    season_number = plan.get("season_number", 1)
    affected_seasons = [int(s) for s in (plan.get("affected_seasons") or [season_number]) if int(s) > 0]

    files_to_move = plan.get("files_to_move") or []
    collision_dedup_items = plan.get("collision_dedup_items") or []
    assets_to_preserve = plan.get("assets_to_preserve") or []
    redundant_scrape_to_clean = plan.get("redundant_scrape_to_clean") or []
    junk_files_to_clean = plan.get("junk_files_to_clean") or []
    archive_dir_rename = plan.get("archive_dir_rename") if isinstance(plan.get("archive_dir_rename"), dict) else None
    directories_to_clean = sorted(
        list(dict.fromkeys(plan.get("directories_to_clean") or [])),
        key=lambda p: (-len(normalize_dir_path(p).split("/")), p),
    )
    remaining_seasons = plan.get("remaining_seasons") or []
    merge_from_norm = {normalize_dir_path(p) for p in (plan.get("merge_from_show_paths") or [])}

    async def verify_snapshot(path, snapshot, cache=None):
        if not snapshot:
            return
        parent = _path_dirname(path)
        listing = cache.get(parent) if cache is not None else None
        if listing is None:
            listing = await list_files_robust(cd2, parent, force_refresh=True)
            if cache is not None:
                cache[parent] = listing
        current = next((f for f in listing if normalize_dir_path(f.get("path", "")) == normalize_dir_path(path)), None)
        if current is None or int(current.get("size") or 0) != int(snapshot.get("size") or 0):
            raise RuntimeError(f"文件已变化或不存在，请更新归并预览: {path}")
        if snapshot.get("id") and str(current.get("id") or "") != str(snapshot["id"]):
            raise RuntimeError(f"文件 ID 已变化，请更新归并预览: {path}")
        if snapshot.get("modified") and current.get("modified") and str(current["modified"]) != str(snapshot["modified"]):
            raise RuntimeError(f"文件修改时间已变化，请更新归并预览: {path}")

    # 包含目录条目，防止预览后的新增季/附件被遗漏后仍假报整组完成；目标规范目录豁免无碰撞的后台刮削刷新。
    for inventory_path, snapshot in (plan.get("inventory_snapshots") or {}).items():
        current = await list_files_robust(cd2, inventory_path, force_refresh=True)
        current_snapshot = _directory_inventory_snapshot(current)
        if current_snapshot != snapshot:
            if _is_benign_target_scrape_drift(inventory_path, snapshot, current_snapshot, plan):
                log.info("目标目录仅发生无碰撞刮削元数据刷新，放行继续归并: %s", inventory_path)
                continue
            difference = _directory_inventory_difference(snapshot, current_snapshot)
            raise RuntimeError(f"目录文件已变化，请更新归并预览: {inventory_path}；{difference}")
    if plan.get("align_only"):
        from app.core.directory_governance import _check_live_group_drift
        drift = await _check_live_group_drift(cd2, group, get_settings())
        if drift:
            raise RuntimeError(drift)

    source_check_cache = {}
    for item in files_to_move:
        await verify_snapshot(item["source_path"], item.get("source_snapshot"), source_check_cache)
    for asset in assets_to_preserve:
        if not asset.get("source_snapshot"):
            raise RuntimeError("附件计划缺少文件指纹，请更新归并预览")
        await verify_snapshot(asset["source_path"], asset["source_snapshot"], source_check_cache)
    for junk in junk_files_to_clean:
        if not _is_ignorable_junk_file(junk.get("file_name")):
            raise RuntimeError(f"安全拦截：禁止将非系统垃圾文件纳入清理: {junk.get('file_name')}")
        if not junk.get("source_snapshot"):
            raise RuntimeError("系统垃圾文件计划缺少文件指纹，请更新归并预览")
        await verify_snapshot(junk["source_path"], junk["source_snapshot"], source_check_cache)
    for sc in redundant_scrape_to_clean:
        sc_name = sc.get("file_name") or ""
        if not (is_standard_scrape_asset(sc_name) or is_disposable_legacy_aux_file(sc_name)):
            raise RuntimeError(f"安全拦截：禁止将非刮削元数据纳入冗余清理: {sc_name}")
        if not sc.get("source_snapshot"):
            raise RuntimeError("冗余刮削清理计划缺少文件指纹，请更新归并预览")
        await verify_snapshot(sc["source_path"], sc["source_snapshot"], source_check_cache)

    prepared_dirs: dict[str, set[str]] = {}
    moved_files: list[str] = []
    renamed_files: list[str] = []
    dedup_cleaned_files: list[str] = []
    preserved_assets: list[str] = []
    cleaned_dirs: list[str] = []
    refresh_failed: list[str] = []
    errors: list[str] = []

    # 1. 移动并重命名视频与伴生文件 (M01, M03, M05, M12 幂等, G06/G08)
    for item in files_to_move:
        src_path = item["source_path"]
        t_dir = item["target_dir"]
        new_name = item["new_filename"]
        old_name = item["source_filename"]

        try:
            final_path = f"{t_dir}/{new_name}"
            if os.path.exists(final_path) and not os.path.exists(src_path):
                moved_files.append(new_name)
                if old_name != new_name:
                    renamed_files.append(new_name)
                continue

            await move_and_rename_file_robust(cd2, src_path, t_dir, new_name, prepared_dirs)
            moved_files.append(new_name)
            if old_name != new_name:
                renamed_files.append(new_name)
        except Exception as e:
            err = f"移动文件失败 {src_path} -> {new_name}: {e}"
            log.error(err)
            errors.append(err)

    if errors:
        raise RuntimeError(f"文件合并中断，部分文件未就位: {'; '.join(errors)}")

    # 1B. 同名碰撞中的已证实等价副本清理（不覆盖目标，安全回收源端冗余 · G09）
    for c_item in collision_dedup_items:
        src_path = c_item["source_path"]
        try:
            await verify_snapshot(src_path, c_item.get("source_snapshot"))
            await verify_snapshot(c_item["replaced_by_path"], c_item.get("target_snapshot"))
            if os.path.exists(src_path):
                os.remove(src_path)
                dedup_cleaned_files.append(c_item["source_filename"])
            elif cd2 is not None:
                await cd2.delete_file(src_path)
                dedup_cleaned_files.append(c_item["source_filename"])
        except Exception as e:
            raise RuntimeError(f"同名副本尚未核实清理，已保留源端: {src_path}") from e

    # 2. 保全剧根公共资产与附件 (M09)
    for asset in assets_to_preserve:
        src_path = asset["source_path"]
        dest_dir = asset["target_dir"]
        dest_name = asset["file_name"]
        try:
            # 前置视频步骤可能耗时，附件移动前再次强读，不能只依赖批次开始时的快照。
            await verify_snapshot(src_path, asset["source_snapshot"])
            final_dest = f"{dest_dir}/{dest_name}"
            if os.path.exists(final_dest) and not os.path.exists(src_path):
                preserved_assets.append(dest_name)
                continue
            await move_and_rename_file_robust(cd2, src_path, dest_dir, dest_name, prepared_dirs)
            target_listing = await list_files_robust(cd2, dest_dir, force_refresh=True)
            target_file = next((f for f in target_listing if f.get("name") == dest_name and not f.get("isDirectory")), None)
            source_listing = await list_files_robust(cd2, _path_dirname(src_path), force_refresh=True)
            if target_file is None or any(normalize_dir_path(f.get("path", "")) == normalize_dir_path(src_path) for f in source_listing):
                raise RuntimeError("附件迁入后未通过双端核验")
            expected_size = (asset.get("source_snapshot") or {}).get("size")
            if expected_size is not None and int(target_file.get("size") or 0) != int(expected_size):
                raise RuntimeError("附件迁入后大小不一致")
            preserved_assets.append(dest_name)
        except Exception as e:
            raise RuntimeError(f"附件保全未完成，已停止收尾: {src_path}") from e

    # 3. 双端后验 (M11, G08 支持多季后验)
    checked_dirs_cache: dict[str, set[str]] = {}
    for item in files_to_move:
        t_dir = item["target_dir"]
        if t_dir not in checked_dirs_cache:
            t_files_after = await list_files_robust(cd2, t_dir)
            checked_dirs_cache[t_dir] = {f["name"] for f in t_files_after}
        if item["new_filename"] not in checked_dirs_cache[t_dir]:
            raise RuntimeError(f"双端后验失败：目标目录 {t_dir} 未见合并文件 {item['new_filename']}")

    # 3B. 安全清理已核验指纹的冗余同名刮削元数据与操作系统/刮削器隐藏垃圾文件（绝不创建合并保留）
    deleted_children_by_parent: dict[str, set[str]] = {}
    cleaned_junk_files: list[str] = []
    for sc in redundant_scrape_to_clean:
        sc_path = sc["source_path"]
        sc_name = sc["file_name"]
        try:
            await verify_snapshot(sc_path, sc["source_snapshot"])
            if os.path.exists(sc_path):
                os.remove(sc_path)
            elif cd2 is not None:
                res_sc = await cd2.delete_file(sc_path)
                if not (isinstance(res_sc, dict) and res_sc.get("success") is True):
                    raise RuntimeError("云盘删除冗余刮削元数据未确认成功")
            cleaned_junk_files.append(sc_name)
            parent_key = normalize_dir_path(_path_dirname(sc_path))
            deleted_children_by_parent.setdefault(parent_key, set()).add(sc_name.casefold())
        except Exception as e:
            raise RuntimeError(f"清理冗余刮削元数据失败，已暂停空目录收尾: {sc_path}") from e

    for junk in junk_files_to_clean:
        j_path = junk["source_path"]
        j_name = junk["file_name"]
        try:
            await verify_snapshot(j_path, junk["source_snapshot"])
            if os.path.exists(j_path):
                os.remove(j_path)
            elif cd2 is not None:
                res_j = await cd2.delete_file(j_path)
                if not (isinstance(res_j, dict) and res_j.get("success") is True):
                    raise RuntimeError("云盘删除垃圾文件未确认成功")
            cleaned_junk_files.append(j_name)
            parent_key = normalize_dir_path(_path_dirname(j_path))
            deleted_children_by_parent.setdefault(parent_key, set()).add(j_name.casefold())
        except Exception as e:
            raise RuntimeError(f"清理系统垃圾文件失败，已暂停空目录收尾: {j_path}") from e

    # 4. 自底向上回收旧目录空壳，附带 115/CD2 一致性短退避重试与残留精准诊断 (M01, M10, M11)
    leftover_details: dict[str, list[str]] = {}
    for dpath in directories_to_clean:
        if dpath in remaining_seasons:
            continue
        norm_dpath = normalize_dir_path(dpath)
        is_root = any(norm_dpath == p for p in merge_from_norm)
        if is_root and remaining_seasons:
            continue
        ok, leftovers = await delete_dir_robust_detailed(
            cd2,
            dpath,
            recently_deleted_children=deleted_children_by_parent.get(norm_dpath),
            max_retries=3,
        )
        if ok:
            cleaned_dirs.append(dpath)
            parent_key = normalize_dir_path(_path_dirname(norm_dpath))
            deleted_children_by_parent.setdefault(parent_key, set()).add(_path_basename(norm_dpath).casefold())
        else:
            leftover_details[norm_dpath] = leftovers

    def _format_leftovers(uncleaned_roots: set[str]) -> str:
        parts = []
        for p in sorted(uncleaned_roots):
            items = leftover_details.get(p) or []
            base = _path_basename(p)
            if items:
                parts.append(f"「{base}」仍残留：{'、'.join(items[:5])}{' 等' if len(items) > 5 else ''}")
            elif remaining_seasons:
                parts.append(f"「{base}」含未纳入本轮的子目录：{'、'.join(remaining_seasons[:5])}")
            else:
                parts.append(f"「{base}」尚未核验为空")
        return "；".join(parts)

    cleaned_norms_now = {normalize_dir_path(p) for p in cleaned_dirs}
    planned_roots = ({normalize_dir_path(p) for p in directories_to_clean} & merge_from_norm) if not remaining_seasons else set()
    uncleaned_planned = planned_roots - cleaned_norms_now
    if uncleaned_planned:
        detail = _format_leftovers(uncleaned_planned)
        raise RuntimeError(f"文件迁入后旧剧根尚未核验为空（{detail}），保留原记录并等待收尾")

    if not files_to_move and not collision_dedup_items and not assets_to_preserve and not plan.get("align_only") and not archive_dir_rename:
        uncleaned_roots = {p for p in merge_from_norm if p not in cleaned_norms_now}
        if uncleaned_roots:
            detail = _format_leftovers(uncleaned_roots)
            raise RuntimeError(f"旧目录仍有内容（{detail}），未完成空目录收尾，保留目录组待处理状态")

    # 4B. 同步将归档库唯一旧异名目录原地重命名为确认的目标目录（保留库内既有季度，防止后续归档拆出双目录）
    renamed_archive_info: dict[str, str] | None = None
    if archive_dir_rename:
        old_arc_path = normalize_dir_path(archive_dir_rename.get("old_path") or "")
        new_arc_name = str(archive_dir_rename.get("new_name") or _path_basename(archive_target_show)).strip()
        if old_arc_path and new_arc_name:
            final_arc_path, new_arc_sid = await rename_dir_robust(cd2, old_arc_path, new_arc_name)
            renamed_archive_info = {
                "old_path": old_arc_path,
                "old_name": _path_basename(old_arc_path),
                "new_path": final_arc_path,
                "new_name": new_arc_name,
                "new_stable_id": new_arc_sid,
            }
            archive_target_show = final_arc_path

    # 5. 局部云盘强制刷新 (M01, M14, 刷新失败单列不掩盖媒体合并成功)
    refresh_candidates = {
        task.source_path,
        source_target_show,
        posixpath.dirname(source_target_show),
    }
    if renamed_archive_info:
        refresh_candidates.add(posixpath.dirname(renamed_archive_info["new_path"]))
        refresh_candidates.add(renamed_archive_info["new_path"])
    for p in plan.get("merge_from_show_paths", []):
        refresh_candidates.add(posixpath.dirname(p))
    for sn in affected_seasons:
        refresh_candidates.add(f"{source_target_show}/Season {sn}")

    refreshed_entries = {}
    for r_dir in refresh_candidates:
        if r_dir:
            try:
                refreshed_entries[normalize_dir_path(r_dir)] = await cd2.list_files(r_dir, force_refresh=True)
            except Exception as e:
                log.warning("刷新云盘目录缓存异常 %s: %s", r_dir, e)
                refresh_failed.append(f"{r_dir}: {e}")

    # 6. 数据库记录按季独立更新与五模块分流重算 (M13, G06, G08 不串季)
    all_group_recs = list((await db.scalars(
        select(SeasonRecord).where(SeasonRecord.task_id == task_id)
    )).all())

    merged_eps_by_season: dict[int, set[int]] = {sn: set() for sn in affected_seasons}
    for item in files_to_move:
        sn_i = int(item.get("season_number") or season_number)
        for ep in item.get("episode_numbers") or []:
            if isinstance(ep, int) and ep > 0:
                merged_eps_by_season.setdefault(sn_i, set()).add(ep)

    target_show_basename = posixpath.basename(source_target_show)
    norm_source_target = normalize_dir_path(source_target_show)

    for sn in affected_seasons:
        t_recs = [
            r for r in all_group_recs
            if normalize_dir_path(r.show_path) == norm_source_target and int(r.season_number) == sn
        ]
        src_recs = [
            r for r in all_group_recs
            if normalize_dir_path(r.show_path) in merge_from_norm and int(r.season_number) == sn
        ]

        # G06: 若目标为新建规范目录，尚无对应 SeasonRecord，则将首个源季记录就地迁移为新规范目录的主记录
        target_rec = t_recs[0] if t_recs else None
        migrated_primary = None
        if target_rec is None and src_recs and any(int(f.get("season_number") or season_number) == sn for f in files_to_move):
            target_rec = src_recs[0]
            migrated_primary = target_rec
            target_rec.show_name = target_show_basename
            target_rec.show_path = source_target_show
            target_rec.season_path = f"{source_target_show}/Season {sn}"

        if target_rec is not None:
            try:
                curr_eps = set(json.loads(target_rec.recognized_episodes_json or "[]"))
            except Exception:
                curr_eps = set()
            union_eps = sorted(curr_eps | merged_eps_by_season.get(sn, set()))
            target_rec.recognized_episodes_json = json.dumps(union_eps)
            target_rec.local_episode_count = len(union_eps)

            try:
                t_ev = json.loads(target_rec.evidence_json or "{}")
            except Exception:
                t_ev = {}
            dual_primary = ""
            if isinstance(t_ev, dict) and isinstance(t_ev.get("dual_archive_info"), dict):
                dual_primary = normalize_dir_path(t_ev["dual_archive_info"].get("primary_path") or "")
            existing_arc_set = {
                normalize_dir_path(e.get("norm_path") or "")
                for e in (json.loads(group.paths_json or "[]") if getattr(group, "paths_json", None) else [])
                if isinstance(e, dict) and e.get("side") == "archive" and e.get("norm_path")
            }
            norm_arc_target_show = normalize_dir_path(archive_target_show)
            if (
                target_rec.status == "already_archived"
                and existing_arc_set
                and norm_arc_target_show not in existing_arc_set
                and dual_primary
                and any(dual_primary == ap or dual_primary.startswith(ap + "/") for ap in existing_arc_set)
            ):
                target_rec.archive_target_path = dual_primary
            else:
                target_rec.archive_target_path = f"{archive_target_show}/Season {sn}"

            old_dg = t_ev.get("directory_group") or {}
            t_ev["directory_group"] = {
                **old_dg,
                "id": group.id,
                "status": "confirmed",
                "requires_confirm": False,
                "confirmation_mode": "use_archive_target",
                "confirmed_target_path": archive_target_show,
                "invalidated_reason": "",
                "merged_from": plan.get("merge_from_show_paths", []),
            }

            # 合并分集后同步重算有效总集数、缺失集号与就绪状态，消除合并收齐后仍残留旧缺集列表
            try:
                curr_dups = [int(x) for x in json.loads(target_rec.duplicate_episodes_json or "[]") if str(x).isdigit() and int(x) > 0]
            except Exception:
                curr_dups = []
            try:
                t_conf = json.loads(getattr(target_rec, "conflict_json", None) or "{}")
            except Exception:
                t_conf = {}
            arc_eps_set = {
                int(x)
                for x in ((t_ev.get("dual_archive_info") or {}).get("archived_episodes") or [])
                if str(x).isdigit() and int(x) > 0
            }
            pos_union_eps = sorted({int(x) for x in union_eps if str(x).isdigit() and int(x) > 0})
            combined_cov = sorted(set(pos_union_eps) | arc_eps_set)

            sf_meta = (t_ev.get("source_fusion") or {}) if isinstance(t_ev.get("source_fusion"), dict) else {}
            b_ev_meta = dict(t_ev.get("broadcast_evidence") or {}) if isinstance(t_ev.get("broadcast_evidence"), dict) else {}
            sf_db_tot = int(sf_meta.get("douban_total") or 0)
            sf_tmdb_tot = int(sf_meta.get("tmdb_total") or target_rec.total_episodes or 0)
            eff_tot = int(target_rec.total_episodes or 0)
            if sf_db_tot > 0 and sf_tmdb_tot > sf_db_tot:
                tail_set = set(range(sf_db_tot + 1, sf_tmdb_tot + 1))
                undated_ign = {int(x) for x in (b_ev_meta.get("undated_extra_ignored") or []) if str(x).isdigit()}
                undated_eps = {int(x) for x in (b_ev_meta.get("undated_episodes") or []) if str(x).isdigit()}
                if (tail_set <= undated_ign or tail_set <= undated_eps) and max(combined_cov, default=0) <= sf_db_tot:
                    eff_tot = sf_db_tot
                    target_rec.total_episodes = eff_tot
                    if isinstance(t_ev.get("source_total_conflict"), dict):
                        t_ev["source_total_conflict"] = {
                            **t_ev["source_total_conflict"],
                            "effective_total": eff_tot,
                            "tail_deferred": True,
                            "tail_basis": f"尾集 {', '.join(f'E{e:02d}' for e in sorted(tail_set))} 因两来源总数冲突且缺少已核实排播日期暂缓补缺",
                        }

            if b_ev_meta:
                b_ev_meta["source_episodes"] = pos_union_eps
                b_ev_meta["covered_episodes"] = combined_cov
                aired_list = [int(x) for x in (b_ev_meta.get("aired_episodes") or []) if str(x).isdigit() and int(x) > 0]
                if aired_list:
                    b_ev_meta["uncollected_aired_episodes"] = sorted(set(aired_list) - set(combined_cov))
                t_ev["broadcast_evidence"] = b_ev_meta

            from app.core.season_classifier import is_airing_protected as _is_airing_protected_dm
            if eff_tot > 0 and target_rec.status in ("download_needed", "archive_ready", "review_needed") and not (isinstance(t_conf, dict) and t_conf.get("blocking")) and not _is_airing_protected_dm(target_rec):
                if target_rec.season_finished:
                    new_missing = [ep for ep in range(1, eff_tot + 1) if ep not in set(combined_cov)]
                    target_rec.missing_episodes_json = json.dumps(new_missing)
                    from app.core.inspector import diagnose_season
                    new_st, new_det = diagnose_season(
                        recognized=combined_cov,
                        total_episodes=eff_tot,
                        season_finished=True,
                        has_duplicates=bool(curr_dups),
                        duplicate_episodes=curr_dups,
                        allow_bonus_specials=True,
                    )
                    target_rec.status = new_st
                    target_rec.status_detail = new_det

            target_rec.evidence_json = json.dumps(t_ev, ensure_ascii=False)

        # 将其余已被并入的旧记录标为 source_absent
        for rec in src_recs:
            if rec is migrated_primary:
                continue
            rec.status = "source_absent"
            rec.status_detail = f"文件已全部合并至 {source_target_show} 并统一前缀"
            rec.recognized_episodes_json = "[]"
            rec.local_episode_count = 0

    # 若旧剧根已彻底核验回收，其名下所有残留的空壳/旧季记录统一收敛为 source_absent，防止假缺集污染
    cleaned_root_norms = {normalize_dir_path(p) for p in cleaned_dirs} & merge_from_norm
    if cleaned_root_norms:
        for rec in all_group_recs:
            if normalize_dir_path(rec.show_path) in cleaned_root_norms and rec.status != "source_absent":
                rec.status = "source_absent"
                rec.status_detail = (
                    f"旧目录空壳已安全回收，作品已归并至 {source_target_show}"
                    if plan.get("is_empty_shell_cleanup")
                    else f"文件已全部合并至 {source_target_show} 并统一前缀"
                )
                rec.recognized_episodes_json = "[]"
                rec.local_episode_count = 0

    # 更新 DirectoryGroup 状态
    group.status = "confirmed"
    group.confirmation_mode = "use_archive_target"
    group.confirmed_target_path = archive_target_show
    group.invalidated_reason = ""
    group.confirmed_at = datetime.now(timezone.utc)

    # 本次执行造成的目录变化更新快照；其他季同步确认，避免自身操作被误判为外部漂移。
    old_entries = json.loads(group.paths_json or "[]")
    cleaned_norms = {normalize_dir_path(p) for p in cleaned_dirs}
    entries = [e for e in old_entries if normalize_dir_path(e.get("norm_path") or "") not in cleaned_norms]
    if renamed_archive_info:
        old_ap = renamed_archive_info["old_path"]
        new_ap = renamed_archive_info["new_path"]
        new_aname = renamed_archive_info["new_name"]
        new_asid = renamed_archive_info["new_stable_id"]
        for ent in entries:
            if isinstance(ent, dict) and ent.get("side") == "archive" and normalize_dir_path(ent.get("norm_path") or "") == old_ap:
                ent["norm_path"] = new_ap
                ent["raw_name"] = new_aname
                if new_asid:
                    ent["stable_id"] = new_asid
    if not any(e.get("side") == "source" and normalize_dir_path(e.get("norm_path") or "") == norm_source_target for e in entries):
        target_entry = next((f for f in refreshed_entries.get(normalize_dir_path(posixpath.dirname(source_target_show)), []) if normalize_dir_path(f.get("path", "")) == norm_source_target), {})
        entries.append({"side": "source", "norm_path": norm_source_target, "raw_name": target_show_basename,
                        "stable_id": str(target_entry.get("id") or ""), "tmdb_id": str(group.tmdb_id),
                        "category": group.category_key, "seasons": affected_seasons})
    group.paths_json = json.dumps(entries, ensure_ascii=False)
    group.paths_signature = compute_group_paths_signature(entries)
    for rec in all_group_recs:
        if renamed_archive_info:
            old_ap = renamed_archive_info["old_path"]
            new_ap = renamed_archive_info["new_path"]
            if rec.archive_target_path:
                norm_at = normalize_dir_path(rec.archive_target_path)
                if norm_at == old_ap:
                    rec.archive_target_path = new_ap
                elif norm_at.startswith(old_ap + "/"):
                    rec.archive_target_path = new_ap + norm_at[len(old_ap):]
        ev = json.loads(rec.evidence_json or "{}")
        if renamed_archive_info and isinstance(ev.get("dual_archive_info"), dict):
            dp = normalize_dir_path(ev["dual_archive_info"].get("primary_path") or "")
            old_ap = renamed_archive_info["old_path"]
            new_ap = renamed_archive_info["new_path"]
            if dp == old_ap:
                ev["dual_archive_info"]["primary_path"] = new_ap
            elif dp.startswith(old_ap + "/"):
                ev["dual_archive_info"]["primary_path"] = new_ap + dp[len(old_ap):]
        dg = ev.get("directory_group") or {}
        if dg.get("id") == group.id:
            ev["directory_group"] = {**dg, "status": "confirmed", "requires_confirm": False,
                                     "invalidated_reason": "", "confirmed_target_path": archive_target_show,
                                     "entries": entries}
            rec.evidence_json = json.dumps(ev, ensure_ascii=False)
        elif renamed_archive_info:
            rec.evidence_json = json.dumps(ev, ensure_ascii=False)

    grp_ev["last_merge_receipt"] = {
        "plan_id": plan.get("plan_id"),
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "affected_seasons": affected_seasons,
        "moved_files": moved_files,
        "renamed_files": renamed_files,
        "dedup_cleaned_files": dedup_cleaned_files,
        "preserved_assets": preserved_assets,
        "cleaned_dirs": cleaned_dirs,
        "renamed_archive_dir": renamed_archive_info,
        "refresh_failed": refresh_failed,
    }
    group.evidence_json = json.dumps(grp_ev, ensure_ascii=False)

    summary = {} if skip_summary_refresh else await refresh_task_summary(task_id, db)
    await db.commit()
    await db.refresh(group)

    target_show_name = posixpath.basename(source_target_show).split(" [tmdbid=")[0]
    if renamed_archive_info and not moved_files and not cleaned_dirs:
        success_msg = (
            f"已将归档库目录由「{renamed_archive_info['old_name']}」重命名对齐为"
            f"「{renamed_archive_info['new_name']}」（库内既有季度完整保留），双端目录已刷新"
        )
    elif plan.get("is_empty_shell_cleanup"):
        success_msg = f"已安全回收 {len(cleaned_dirs)} 个旧空壳目录，主目录「{target_show_name}」记录已对齐并刷新"
        if renamed_archive_info:
            success_msg += f"；并已将归档库异名目录重命名对齐为「{renamed_archive_info['new_name']}」"
    else:
        success_msg = f"已合并到{target_show_name}目录，已统一 {len(renamed_files)} 个文件名，已清理 {len(cleaned_dirs)} 个实际空目录，目录已刷新"
        if renamed_archive_info:
            success_msg += f"；并已将归档库异名目录重命名对齐为「{renamed_archive_info['new_name']}」"
    if refresh_failed:
        success_msg += f"（{len(refresh_failed)} 个目录刷新待重试）"

    return {
        "ok": True,
        "group_id": group.id,
        "plan_id": plan.get("plan_id"),
        "affected_seasons": affected_seasons,
        "summary": summary,
        "moved_count": len(moved_files),
        "renamed_count": len(renamed_files),
        "dedup_cleaned_count": len(dedup_cleaned_files),
        "cleaned_dirs": cleaned_dirs,
        "preserved_assets": preserved_assets,
        "refresh_failed": refresh_failed,
        "message": success_msg,
    }
