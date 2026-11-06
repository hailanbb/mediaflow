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

import json
import re
from dataclasses import dataclass, field

from app.core.episode_parser import ParsedEpisode, is_video_file, parse_episode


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

    def compute_summary(self) -> None:
        """根据 seasons 计算汇总统计。"""
        self.archive_ready_count = sum(1 for s in self.seasons if s.status == "archive_ready")
        self.review_needed_count = sum(1 for s in self.seasons if s.status == "review_needed")
        self.download_needed_count = sum(1 for s in self.seasons if s.status == "download_needed")
        self.airing_count = sum(1 for s in self.seasons if s.status == "airing")


def diagnose_season(
    recognized: list[int],
    total_episodes: int | None,
    season_finished: bool,
    has_duplicates: bool,
) -> tuple[str, str]:
    """根据本地集号与官方数据做诊断。

    Args:
        recognized: 已识别的集号列表（去重后）
        total_episodes: 官方总集数（None 表示无法获取）
        season_finished: 该季是否已完结
        has_duplicates: 是否有重复集

    Returns:
        (status, detail) 元组
    """
    if total_episodes is None:
        return "unknown", "无法获取该季的官方集数信息"

    recognized_set = set(recognized)
    expected_set = set(range(1, total_episodes + 1))
    missing = sorted(expected_set - recognized_set)

    # 有重复 → 需复核
    if has_duplicates:
        return "review_needed", f"存在重复集，需人工确认保留版本"

    # 该季未完结 → 连载中
    if not season_finished:
        return "airing", f"该季尚在连载中，当前 {len(recognized_set)}/{total_episodes} 集"

    # 已完结但有缺集
    if missing:
        return "download_needed", f"缺少已播出集：{missing}"

    # 齐全 → 可归档
    return "archive_ready", f"全 {total_episodes} 集齐全，可归档"


async def run_inspection(
    task_id: str,
    source_path: str,
    cd2_client=None,
    mp_client=None,
    tmdb_client=None,
    archive_root: str = "",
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
    import logging
    from collections import Counter

    log = logging.getLogger("mediaflow.inspector")
    result = InspectionResult(task_id=task_id, source_path=source_path)

    if not cd2_client:
        log.warning("未提供 CD2 客户端，返回空结果")
        return result

    # ── 1. 递归发现剧集目录 ──────────────────────────────
    # 目录结构可能是多级分类：源根/电视剧/国产剧/XXX (2024)/Season 1/
    # 需要递归直到找到含 Season 子目录或视频文件的目录
    show_list: list[dict] = []  # [{"name": ..., "path": ...}]
    await _discover_shows(cd2_client, source_path, show_list, max_depth=4, log=log)

    log.info("源目录 %s 下递归发现 %d 个剧集目录", source_path, len(show_list))

    for show_item in show_list:
        show_name = show_item["name"]
        show_path = show_item["path"]

        # ── 2. 扫描 Season 子目录 ────────────────────────
        try:
            all_items = await cd2_client.list_files(show_path)
        except Exception as e:
            result.errors.append(f"扫描 {show_name} 失败: {e}")
            log.error("扫描 %s 失败: %s", show_path, e)
            continue

        # 识别 Season 目录：匹配 "Season X"、"S01"、"第X季" 等
        season_dirs: list[tuple[int, dict]] = []
        loose_files: list[dict] = []  # 直接在剧集根目录的视频文件

        for item in all_items:
            name = item["name"]
            if item["isDirectory"]:
                sn = _parse_season_number(name)
                if sn is not None:
                    season_dirs.append((sn, item))
            else:
                if is_video_file(name):
                    loose_files.append(item)

        # 如果没有 Season 子目录但有视频文件 → 视为单季(S01)
        if not season_dirs and loose_files:
            season_dirs = [(1, {"name": show_name, "path": show_path, "isDirectory": True})]

        if not season_dirs:
            log.info("剧集 %s 下未发现 Season 目录或视频文件，跳过", show_name)
            continue

        # ── 通过目录名或 MoviePilot 获取 TMDB 信息 ────────
        tmdb_id_num: int | None = None
        tmdb_seasons_data: dict[int, dict] = {}  # season_num → {"total": N, "finished": bool}

        # 优先从目录名提取 tmdbid（如 "XXX (2024) [tmdbid=263311]"）
        tmdb_match = re.search(r"\[tmdbid[=:](\d+)\]", show_name, re.IGNORECASE)
        if tmdb_match:
            tmdb_id_num = int(tmdb_match.group(1))
            log.info("从目录名提取 tmdb_id=%d: %s", tmdb_id_num, show_name)

        # 通过 MoviePilot 获取季度详情
        if mp_client:
            if tmdb_id_num:
                # 已有 tmdb_id，直接获取季度信息
                tmdb_seasons_data = await _fetch_seasons_by_tmdb_id(
                    mp_client, tmdb_id_num, log
                )
            else:
                # 搜索匹配
                tmdb_id_num, tmdb_seasons_data = await _fetch_tmdb_via_mp(
                    mp_client, show_name, log
                )

        # ── 3. 对每个 Season 解析视频文件 ────────────────
        for season_num, season_item in sorted(season_dirs, key=lambda x: x[0]):
            season_path = season_item["path"]

            # 获取该 Season 目录下所有文件
            try:
                if season_path == show_path:
                    # 无 Season 子目录，使用 loose_files
                    video_items = loose_files
                else:
                    season_files = await cd2_client.list_files(season_path)
                    video_items = [f for f in season_files if not f["isDirectory"] and is_video_file(f["name"])]
            except Exception as e:
                result.errors.append(f"扫描 {show_name}/S{season_num:02d} 失败: {e}")
                log.error("扫描 %s 失败: %s", season_path, e)
                continue

            # 解析每个视频文件
            parsed_episodes: list[ParsedEpisode] = []
            for vf in video_items:
                ep = parse_episode(vf["name"], vf["path"], vf.get("size", 0))
                parsed_episodes.append(ep)

            # 汇总集号
            all_ep_nums: list[int] = []
            for ep in parsed_episodes:
                all_ep_nums.extend(ep.episode_numbers)

            recognized = sorted(set(all_ep_nums))
            ep_counter = Counter(all_ep_nums)
            duplicates = sorted([n for n, cnt in ep_counter.items() if cnt > 1])

            # ── 4. 获取该季的 TMDB 信息 ──────────────────
            total_eps: int | None = None
            season_finished = False

            if season_num in tmdb_seasons_data:
                info = tmdb_seasons_data[season_num]
                total_eps = info.get("total")
                season_finished = info.get("finished", False)

            # ── 5. 诊断 ─────────────────────────────────
            status, detail = diagnose_season(
                recognized=recognized,
                total_episodes=total_eps,
                season_finished=season_finished,
                has_duplicates=bool(duplicates),
            )

            # 计算缺失集
            missing: list[int] = []
            if total_eps is not None:
                expected = set(range(1, total_eps + 1))
                missing = sorted(expected - set(recognized))

            # 计算归档目标路径
            archive_target: str | None = None
            if archive_root and source_path:
                # 将 source 路径替换为 archive 路径
                # 例：/115/Library_incs/nas/XXX → /115/Library_incs/nas.finish/XXX
                relative = show_path[len(source_path):].lstrip("/")
                archive_target = f"{archive_root.rstrip('/')}/{relative}"

            diag = SeasonDiagnosis(
                show_name=show_name,
                show_path=show_path,
                season_number=season_num,
                season_path=season_path,
                local_files=parsed_episodes,
                local_episode_count=len(parsed_episodes),
                recognized_episodes=recognized,
                duplicate_episodes=duplicates,
                tmdb_id=str(tmdb_id_num) if tmdb_id_num else None,
                total_episodes=total_eps,
                season_finished=season_finished,
                missing_episodes=missing,
                status=status,
                status_detail=detail,
                archive_target_path=archive_target,
            )
            result.seasons.append(diag)
            log.info(
                "  %s S%02d → %s (%d集, 识别%s, 缺%s, 重复%s)",
                show_name, season_num, status,
                len(parsed_episodes), recognized, missing, duplicates,
            )

    result.compute_summary()
    log.info(
        "初检完成: %d季 (归档=%d, 复核=%d, 补集=%d, 连载=%d)",
        len(result.seasons),
        result.archive_ready_count,
        result.review_needed_count,
        result.download_needed_count,
        result.airing_count,
    )
    return result


# ──────────────────────────────────────────────────────────────────
# 辅助函数
# ──────────────────────────────────────────────────────────────────

_SEASON_PATTERNS = [
    re.compile(r"[Ss]eason\s*(\d+)", re.IGNORECASE),
    re.compile(r"[Ss](\d{1,2})(?:\s|$|[-_])"),
    re.compile(r"第\s*(\d+)\s*季"),
    re.compile(r"Specials?", re.IGNORECASE),  # Season 0
]

# 不应被视为剧集目录的目录名
_SKIP_DIRS = {"mount-check", ".recycle", "@eaDir", "#recycle", ".trash"}


async def _discover_shows(
    cd2_client, dir_path: str, results: list[dict], max_depth: int = 4, log=None
) -> None:
    """递归发现剧集目录。

    判断标准：如果目录下包含 Season 子目录或视频文件，则视为剧集目录。
    否则继续递归其子目录（如分类目录 电视剧/国产剧 等）。

    Args:
        cd2_client: CD2 客户端
        dir_path: 当前扫描路径
        results: 累积的剧集目录列表
        max_depth: 最大递归深度
        log: 日志记录器
    """
    if max_depth <= 0:
        return

    try:
        items = await cd2_client.list_files(dir_path)
    except Exception as e:
        if log:
            log.warning("递归扫描 %s 失败: %s", dir_path, e)
        return

    has_season_dir = False
    has_video = False
    subdirs: list[dict] = []

    for item in items:
        name = item["name"]
        if item["isDirectory"]:
            if name in _SKIP_DIRS:
                continue
            sn = _parse_season_number(name)
            if sn is not None:
                has_season_dir = True
            subdirs.append(item)
        else:
            if is_video_file(name):
                has_video = True

    if has_season_dir or has_video:
        # 这是一个剧集目录
        dir_name = dir_path.rstrip("/").rsplit("/", 1)[-1] if "/" in dir_path else dir_path
        results.append({"name": dir_name, "path": dir_path})
    else:
        # 这是分类目录，继续递归
        for sub in subdirs:
            await _discover_shows(cd2_client, sub["path"], results, max_depth - 1, log)



def _parse_season_number(dirname: str) -> int | None:
    """从目录名提取季号。返回 None 表示不是 Season 目录。"""
    for i, pat in enumerate(_SEASON_PATTERNS):
        m = pat.search(dirname)
        if m:
            if i == 3:  # Specials
                return 0
            return int(m.group(1))
    return None


async def _fetch_seasons_by_tmdb_id(
    mp_client, tmdb_id: int, log
) -> dict[int, dict]:
    """已知 tmdb_id，直接通过 MoviePilot 获取季度信息。

    Returns:
        {season_num: {"total": N, "finished": bool}}
    """
    from datetime import datetime as _dt

    seasons_data: dict[int, dict] = {}
    try:
        seasons_raw = await mp_client.get_tmdb_seasons(tmdb_id)
        if isinstance(seasons_raw, list):
            today = _dt.now()
            for s in seasons_raw:
                sn = s.get("season_number")
                if sn is None:
                    continue
                sn = int(sn)
                ep_count = s.get("episode_count") or 0
                finished = False

                if ep_count > 0:
                    try:
                        episodes_info = await mp_client.get_tmdb_episodes(tmdb_id, sn)
                        if isinstance(episodes_info, list) and episodes_info:
                            last_ep = episodes_info[-1]
                            last_air = last_ep.get("air_date", "")
                            if last_air:
                                last_date = _dt.strptime(last_air, "%Y-%m-%d")
                                finished = last_date < today
                        else:
                            finished = True
                    except Exception:
                        finished = True

                seasons_data[sn] = {
                    "total": ep_count if ep_count > 0 else None,
                    "finished": finished,
                }
            log.info("TMDB tmdb_id=%d: 获取到 %d 季信息", tmdb_id, len(seasons_data))
    except Exception as e:
        log.warning("获取 tmdb_id=%d 的季度信息失败: %s", tmdb_id, e)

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
        # 先用豆瓣源搜索（国产剧命中率更高）
        results = await mp_client.search_media(clean_name, source="douban")

        if not results:
            results = await mp_client.search_media(clean_name, source="tmdb")

        if results and isinstance(results, list):
            first = results[0] if results else None
            if first and isinstance(first, dict):
                tmdb_id = (
                    first.get("tmdb_id")
                    or first.get("tmdbid")
                    or first.get("id")
                )
                if tmdb_id is not None:
                    tmdb_id = int(tmdb_id) if tmdb_id else None

        if tmdb_id:
            seasons_data = await _fetch_seasons_by_tmdb_id(mp_client, tmdb_id, log)
            log.info("TMDB 搜索匹配: %s → tmdb_id=%s", show_name, tmdb_id)

    except Exception as e:
        log.warning("搜索 %s 的 TMDB 信息失败: %s", show_name, e)

    return tmdb_id, seasons_data
