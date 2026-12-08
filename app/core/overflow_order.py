"""TMDB 替代剧集分组（Episode Groups）取证、本地编号口径判定与超范围番外可控处置服务 (v2.6.25)."""

from __future__ import annotations

import json
import posixpath
import re
from datetime import datetime, timezone
from typing import Any

from app.core.episode_parser import companion_matches_video, is_video_file, parse_episode
from app.core.review_engine import (
    MEDIA_REGEX,
    SCRAPE_REGEX,
    SUBTITLE_REGEX,
    build_file_fingerprints,
    compare_plan_fingerprints,
    episode_from_any_name,
)

OVERFLOW_SPECIAL_RULES_VERSION = "v2.6.25"

# 严格仅剔除无争议预告/片花/宣传/幕后制作（用于具有正式播出日期的标准剧集）
STRICT_PROMO_PATTERN = re.compile(
    r"(?:预告|片花|宣传|制作特辑|幕后花絮|花絮篇|Trailer|Teaser|Preview|Making\s*of)",
    re.IGNORECASE,
)


def is_non_regular_tmdb_episode(ep: dict[str, Any], legacy_pattern: re.Pattern[str]) -> bool:
    """判定 TMDB 分集条目是否属于应剔除的非正片（如预告/片花/宣传片）。

    对明确标记为 `episode_type == "standard"` 且具备有效播出日期的正式分集，
    不再因标题含“番外/Special/Extra”而误剔除；仍剔除明确预告/片花/宣传/幕后。
    """
    ep_name = str(ep.get("name") or "").strip()
    if not ep_name:
        return False
    ep_type = str(ep.get("episode_type") or "").strip().lower()
    air_date = str(ep.get("air_date") or "").strip()
    if ep_type == "standard" and air_date:
        return bool(STRICT_PROMO_PATTERN.search(ep_name))
    return bool(legacy_pattern.search(ep_name))


def has_unresolved_tmdb_order_issue(evidence: dict[str, Any] | None) -> bool:
    """判断本季是否存在尚未人工处置/确认的 TMDB 排序口径或番外归属问题。"""
    if not isinstance(evidence, dict):
        return False
    order_ev = evidence.get("tmdb_order_evidence")
    if not isinstance(order_ev, dict) or not order_ev:
        return False
    groups = order_ev.get("groups") or []
    verdict = str(order_ev.get("local_order_verdict") or "")
    has_mid_shift = bool(order_ev.get("has_mid_shift"))
    if not groups and not has_mid_shift:
        return False
    # 若用户已通过人工确认明确确认了涵盖超范围集数的总集数，则不再阻断
    m_conf = evidence.get("manual_confirmation") or {}
    if isinstance(m_conf, dict) and m_conf.get("confirmed_total_episodes"):
        conf_tot = int(m_conf.get("confirmed_total_episodes") or 0)
        local_max = int(order_ev.get("local_max_episode") or 0)
        if conf_tot > 0 and local_max > 0 and conf_tot >= local_max and not has_mid_shift:
            return False
    if has_mid_shift or verdict in ("dvd", "unknown", "tail_special"):
        return True
    return bool(groups)


def _normalize_title_for_match(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"[\s·•・:：\-—_~～「」『』《》【】\[\]\(\)（）,，.。!！?？'\"`]+", "", str(text)).lower()
    return s


def _extract_local_episode_title_hint(filename: str, show_name: str, season_num: int) -> str:
    """从本地视频文件名中提取单集标题片段（尽量剥离剧名、季集号与技术标签）。"""
    stem = re.sub(r"\.[^./\\]+$", "", str(filename or ""))
    # 剥离开头剧名
    clean_show = re.sub(r"\s*[\(\[（].*?[\)\]）]\s*", " ", str(show_name or "")).strip()
    if clean_show and stem.lower().startswith(clean_show.lower()):
        stem = stem[len(clean_show):].lstrip(" -._")
    # 提取 SxxExx 之后的内容
    m = re.search(rf"[Ss]0*{season_num}\s*[Ee]\d{{1,4}}(?:-[Ee]?\d{{1,4}})?(.*)$", stem)
    tail = m.group(1) if m else stem
    tail = tail.lstrip(" -._")
    # 去掉常见技术块和尾随发布组
    tail = re.sub(r"[\[\【][^\]\】]{1,40}[\]\】]", " ", tail)
    tail = re.sub(
        r"(?:^|[\s._\-])(?:2160p|1080p|1080i|720p|4k|uhd|bdrip|bluray|blu-ray|web-dl|webrip|hdtv|remux|"
        r"x265|x264|h\.?265|h\.?264|hevc|avc|av1|flac|aac|ddp\d\.\d|ac3|atmos|hdr10\+?|hdr|dv|10bit|8bit).*$",
        "",
        tail,
        flags=re.IGNORECASE,
    )
    tail = re.sub(r"[Ss]\d{1,2}[Ee]\d{1,4}", " ", tail)
    # 若剩余与英文/拼音剧名重复或只剩年份，返回精简结果
    return tail.strip(" -._")


def _title_hit_score(local_hint: str, ref_title: str) -> int:
    lh = _normalize_title_for_match(local_hint)
    rt = _normalize_title_for_match(ref_title)
    if not lh or not rt or len(rt) < 2:
        return 0
    if lh == rt:
        return 3
    if len(rt) >= 2 and rt in lh:
        return 2
    if len(lh) >= 4 and lh in rt:
        return 1
    return 0


def _analyze_scrape_placeholder_signal(
    season_files: list[dict[str, Any]],
    season_num: int,
    aired_total: int,
    overflow_eps: list[int],
) -> dict[str, Any]:
    """检测刮削占位特征：1..aired_total 普遍有正常 NFO (>=1KB) 与缩略图，唯独超范围尾集仅占位 NFO/无缩略图。"""
    if not season_files or aired_total <= 0 or not overflow_eps:
        return {"detected": False}
    nfo_sizes_by_ep: dict[int, int] = {}
    has_thumb_by_ep: dict[int, bool] = {}
    for f in season_files:
        if f.get("isDirectory"):
            continue
        name = str(f.get("name") or "")
        ep = episode_from_any_name(name, season_num)
        if ep is None or ep <= 0:
            continue
        low = name.lower()
        size = int(f.get("size") or 0)
        if low.endswith(".nfo"):
            nfo_sizes_by_ep[ep] = max(nfo_sizes_by_ep.get(ep, 0), size)
        elif re.search(r"\.(?:jpg|jpeg|png|webp)$", low):
            has_thumb_by_ep[ep] = True

    in_range_rich = sum(
        1 for e in range(1, aired_total + 1)
        if has_thumb_by_ep.get(e) or nfo_sizes_by_ep.get(e, 0) >= 1024
    )
    in_range_ratio = in_range_rich / max(aired_total, 1)
    overflow_unmatched = [
        e for e in overflow_eps
        if (not has_thumb_by_ep.get(e)) and nfo_sizes_by_ep.get(e, 0) < 1024
    ]
    detected = bool(in_range_ratio >= 0.8 and len(overflow_unmatched) == len(overflow_eps))
    return {
        "detected": detected,
        "in_range_scraped_count": in_range_rich,
        "in_range_total": aired_total,
        "overflow_unmatched_episodes": overflow_unmatched,
        "overflow_nfo_sizes": {str(e): nfo_sizes_by_ep.get(e, 0) for e in overflow_eps},
    }


def _match_season_subgroups(
    group_detail: dict[str, Any],
    season_num: int,
    aired_total: int,
    local_max: int,
) -> list[dict[str, Any]]:
    """从 TMDB episode_group 详情中定位对应目标季且条数 >= local_max 的子组。"""
    matched: list[dict[str, Any]] = []
    for sub in (group_detail.get("groups") or []):
        if not isinstance(sub, dict):
            continue
        eps = sorted(
            [e for e in (sub.get("episodes") or []) if isinstance(e, dict)],
            key=lambda x: int(x.get("order") or 0),
        )
        if len(eps) < local_max:
            continue
        same_season_cnt = sum(1 for e in eps if int(e.get("season_number") or -1) == season_num)
        if same_season_cnt < max(1, min(aired_total, int(aired_total * 0.6))):
            continue
        matched.append({"sub": sub, "episodes": eps})
    return matched


async def investigate_overflow_episode_order(
    *,
    tmdb_id: int,
    season_num: int,
    show_name: str,
    recognized: list[int],
    current_total: int,
    season_files: list[dict[str, Any]],
    tmdb_client: Any,
    episodes_from_mp: bool = False,
    aired_episodes_info: list[dict[str, Any]] | None = None,
    legacy_non_regular_pattern: re.Pattern[str] | None = None,
) -> dict[str, Any]:
    """当本地最大集号超出当前官方总集数时，按需执行：
    1. 直连 TMDB 复核默认季表（纠偏 MoviePilot 陈旧缓存）；
    2. 读取 Season 0 特别篇与 TMDB episode_groups，提取番外位置与 shift_from_position；
    3. 结合文件名标题与刮削占位特征判定本地编号口径（tail_special / dvd / unknown）。
    """
    result: dict[str, Any] = {
        "direct_upgrade": None,
        "tmdb_order_evidence": None,
    }
    if not tmdb_client or not tmdb_id or not recognized or current_total <= 0:
        return result

    local_max = max(recognized)
    if local_max <= current_total:
        return result
    overflow_eps = sorted(e for e in set(recognized) if e > current_total)

    # ── 步骤 1：直连 TMDB 复核默认季表，纠偏可能滞后的 MoviePilot 缓存 ──
    direct_episodes: list[dict[str, Any]] = list(aired_episodes_info or [])
    direct_verified = False
    if callable(getattr(type(tmdb_client), "fetch_season_detail", None)):
        try:
            sd_zh, st_zh, _ = await tmdb_client.fetch_season_detail(int(tmdb_id), int(season_num))
            if st_zh == "ok" and isinstance(sd_zh, dict) and sd_zh.get("episodes"):
                direct_episodes = list(sd_zh["episodes"])
                direct_verified = True
                if legacy_non_regular_pattern is not None:
                    reg_direct = [
                        e for e in direct_episodes
                        if not is_non_regular_tmdb_episode(e, legacy_non_regular_pattern)
                    ]
                else:
                    reg_direct = list(direct_episodes)
                if len(reg_direct) > current_total:
                    # 直连 TMDB 实测总集数高于当前缓存（例如 MP 缓存落后）
                    today_date = datetime.now().date()
                    all_aired = True
                    ep_titles: dict[int, str] = {}
                    aired_nums: list[int] = []
                    for idx_e, ep in enumerate(reg_direct, start=1):
                        en = int(ep.get("episode_number") or idx_e)
                        if ep.get("name"):
                            ep_titles[en] = str(ep["name"])
                        ad = str(ep.get("air_date") or "").strip()
                        if not ad:
                            all_aired = False
                        else:
                            try:
                                if datetime.strptime(ad[:10], "%Y-%m-%d").date() < today_date:
                                    aired_nums.append(en)
                                else:
                                    all_aired = False
                            except Exception:
                                all_aired = False
                    result["direct_upgrade"] = {
                        "total": len(reg_direct),
                        "raw_tmdb_total": len(direct_episodes),
                        "finished": bool(all_aired and len(aired_nums) == len(reg_direct)),
                        "episode_titles": ep_titles,
                        "aired_episodes": sorted(set(aired_nums)),
                        "source": "tmdb_direct_recheck",
                        "upgraded_from": current_total,
                    }
                    # 若升级后已覆盖全部本地集号，不再存在超范围问题
                    if len(reg_direct) >= local_max:
                        return result
                    current_total = len(reg_direct)
                    overflow_eps = sorted(e for e in set(recognized) if e > current_total)
        except Exception:
            pass

    aired_total = current_total
    aired_last: dict[str, Any] = {}
    aired_titles_by_pos: dict[int, str] = {}
    for idx_e, ep in enumerate(direct_episodes, start=1):
        en = int(ep.get("episode_number") or idx_e)
        aired_titles_by_pos[en] = str(ep.get("name") or "")
        if en == aired_total:
            aired_last = {
                "episode": en,
                "name": str(ep.get("name") or ""),
                "air_date": str(ep.get("air_date") or ""),
            }

    # ── 步骤 2：读取 Season 0 与 TMDB 剧集分组（最多展开 2 个匹配分组） ──
    season0_candidates: list[dict[str, Any]] = []
    if callable(getattr(type(tmdb_client), "fetch_season_detail", None)):
        try:
            s0_data, s0_st, _ = await tmdb_client.fetch_season_detail(int(tmdb_id), 0)
            if s0_st == "ok" and isinstance(s0_data, dict):
                for ep in (s0_data.get("episodes") or [])[:12]:
                    season0_candidates.append({
                        "episode": int(ep.get("episode_number") or 0),
                        "name": str(ep.get("name") or ""),
                        "air_date": str(ep.get("air_date") or ""),
                    })
        except Exception:
            pass

    matched_groups: list[dict[str, Any]] = []
    if (
        callable(getattr(type(tmdb_client), "fetch_tv_episode_groups", None))
        and callable(getattr(type(tmdb_client), "fetch_episode_group_detail", None))
    ):
        try:
            raw_groups, g_st, _ = await tmdb_client.fetch_tv_episode_groups(int(tmdb_id))
            if g_st == "ok" and raw_groups:
                # 优先检查 Digital (type=4, 如 Crunchyroll) 与 DVD Order (type=3)
                type_prio = {4: 0, 3: 1, 7: 2, 1: 3, 2: 4, 5: 5, 6: 6}
                sorted_groups = sorted(
                    [g for g in raw_groups if isinstance(g, dict) and g.get("id")],
                    key=lambda g: (type_prio.get(int(g.get("type") or 99), 99), str(g.get("name") or "")),
                )
                for g in sorted_groups[:6]:
                    if len(matched_groups) >= 2:
                        break
                    gid = str(g.get("id") or "")
                    detail, d_st, _ = await tmdb_client.fetch_episode_group_detail(gid)
                    if d_st != "ok" or not isinstance(detail, dict):
                        continue
                    sub_hits = _match_season_subgroups(detail, season_num, aired_total, local_max)
                    if not sub_hits:
                        continue
                    eps = sub_hits[0]["episodes"]
                    inserted: list[dict[str, Any]] = []
                    pos_titles: dict[int, str] = {}
                    for pos, e in enumerate(eps, start=1):
                        sn_e = int(e.get("season_number") if e.get("season_number") is not None else season_num)
                        en_e = int(e.get("episode_number") or 0)
                        nm_e = str(e.get("name") or "")
                        pos_titles[pos] = nm_e
                        if sn_e != season_num:
                            inserted.append({
                                "position": pos,
                                "ref": f"S{sn_e:02d}E{en_e:02d}",
                                "special_season": sn_e,
                                "special_episode": en_e,
                                "name": nm_e,
                                "air_date": str(e.get("air_date") or ""),
                            })
                    mid_positions = [ins["position"] for ins in inserted if ins["position"] <= aired_total]
                    shift_from = min(mid_positions) if mid_positions else None
                    matched_groups.append({
                        "id": gid,
                        "name": str(g.get("name") or detail.get("name") or gid),
                        "type": int(g.get("type") or 0),
                        "season_count": len(eps),
                        "inserted": inserted,
                        "shift_from_position": shift_from,
                        "_pos_titles": pos_titles,
                    })
        except Exception:
            pass

    if not matched_groups:
        return result

    # ── 步骤 3：结合文件名标题与刮削占位特征判定本地编号口径 ──
    local_video_hints: dict[int, str] = {}
    for f in season_files:
        if f.get("isDirectory") or not is_video_file(f.get("name", "")):
            continue
        pe = parse_episode(f["name"], f.get("path", ""), int(f.get("size") or 0))
        if pe.season_number not in (None, season_num) or not pe.episode_numbers:
            continue
        ep_no = pe.episode_numbers[0]
        if ep_no not in local_video_hints:
            local_video_hints[ep_no] = _extract_local_episode_title_hint(f["name"], show_name, season_num)

    tail_groups = [g for g in matched_groups if g["shift_from_position"] is None]
    shift_groups = [g for g in matched_groups if g["shift_from_position"] is not None]

    # 对每个关键位置（偏移起始位..local_max）计算标题重合分
    check_positions: set[int] = set(overflow_eps)
    for sg in shift_groups:
        sf = int(sg["shift_from_position"])
        check_positions.update(range(sf, min(local_max + 1, sf + 12)))

    best_tail_score = 0
    best_shift_score = 0
    best_shift_group: dict[str, Any] | None = None
    best_tail_group: dict[str, Any] | None = tail_groups[0] if tail_groups else None

    for tg in tail_groups:
        sc = sum(
            _title_hit_score(local_video_hints.get(p, ""), tg["_pos_titles"].get(p, ""))
            for p in check_positions
        )
        if sc > best_tail_score:
            best_tail_score = sc
            best_tail_group = tg

    for sg in shift_groups:
        sc = sum(
            _title_hit_score(local_video_hints.get(p, ""), sg["_pos_titles"].get(p, ""))
            for p in check_positions
        )
        if sc > best_shift_score:
            best_shift_score = sc
            best_shift_group = sg

    scrape_sig = _analyze_scrape_placeholder_signal(season_files, season_num, aired_total, overflow_eps)

    verdict = "unknown"
    verdict_basis = ""
    has_mid_shift = bool(shift_groups)
    recommended_action = "manual_verify"
    active_group = best_tail_group or (shift_groups[0] if shift_groups else matched_groups[0])

    if best_shift_score > best_tail_score and best_shift_score >= 2 and best_shift_group is not None:
        verdict = "dvd"
        has_mid_shift = True
        active_group = best_shift_group
        recommended_action = "renumber_dvd_to_aired"
        verdict_basis = (
            f"本地分集标题命中 TMDB「{best_shift_group['name']}」分组"
            f"（第 {best_shift_group['shift_from_position']} 位插入番外，后续集号整体顺延 1 位）"
        )
    elif best_tail_score > best_shift_score and best_tail_score >= 2 and best_tail_group is not None:
        verdict = "tail_special"
        has_mid_shift = False
        active_group = best_tail_group
        recommended_action = "move_tail_to_season0"
        verdict_basis = f"本地分集标题命中 TMDB「{best_tail_group['name']}」尾部追加口径（正片 1–{aired_total} 与默认季表对齐）"
    elif tail_groups and scrape_sig.get("detected"):
        verdict = "tail_special"
        has_mid_shift = False
        active_group = best_tail_group or tail_groups[0]
        recommended_action = "move_tail_to_season0"
        verdict_basis = (
            f"1–{aired_total} 集已正常刮削（{scrape_sig['in_range_scraped_count']}/{aired_total} 集含缩略图或完整 NFO），"
            f"仅超范围集 {overflow_eps} 缺少缩略图/仅占位 NFO，且与 TMDB「{active_group['name']}」尾部追加番外一致"
        )
    elif tail_groups and not shift_groups:
        verdict = "tail_special"
        has_mid_shift = False
        active_group = best_tail_group or tail_groups[0]
        recommended_action = "move_tail_to_season0"
        verdict_basis = f"TMDB 仅匹配无偏移的尾部追加分组「{active_group['name']}」"
    else:
        verdict = "unknown"
        has_mid_shift = bool(shift_groups)
        recommended_action = "manual_verify"
        sf_desc = (
            f"「{shift_groups[0]['name']}」在第 {shift_groups[0]['shift_from_position']} 位插入番外会导致后续集号偏移"
            if shift_groups
            else "本地文件名无单集标题区分依据"
        )
        verdict_basis = f"文件名缺少单集标题且存在多种 TMDB 分组口径（{sf_desc}），请先人工核对对应剧集内容"

    # 清理内部临时字段后构造结构化证据
    clean_groups: list[dict[str, Any]] = []
    for g in matched_groups:
        clean_groups.append({
            "id": g["id"],
            "name": g["name"],
            "type": g["type"],
            "season_count": g["season_count"],
            "inserted": g["inserted"],
            "shift_from_position": g["shift_from_position"],
        })

    # 生成通俗清晰的说明文案
    active_inserted = active_group.get("inserted") or []
    first_ins = active_inserted[0] if active_inserted else None
    if verdict == "tail_special" and first_ins:
        explanation = (
            f"TMDB 默认季表（Aired Order）收录 {aired_total} 集；"
            f"本地 E{overflow_eps[0]:02d} 对应「{active_group['name']}」分组中的 "
            f"{first_ins['ref']} 番外（{first_ins['name']}），建议移入 Season 0 命名归档。"
        )
    elif verdict == "dvd" and first_ins:
        explanation = (
            f"TMDB 默认季表收录 {aired_total} 集；本地编号命中「{active_group['name']}」分组"
            f"（第 {active_group['shift_from_position']} 位插入 {first_ins['ref']}，后续集号整体顺延），"
            f"请先核对重编号后再归档。"
        )
    else:
        grp_names = " / ".join(g["name"] for g in clean_groups)
        explanation = (
            f"TMDB 默认季表收录 {aired_total} 集，替代分组（{grp_names}）收录 {local_max} 集；"
            f"暂无法自动确认本地编号是否发生偏移，请核对文件内容后处置。"
        )

    result["tmdb_order_evidence"] = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tmdb_direct_verified": direct_verified,
        "aired_total": aired_total,
        "aired_last": aired_last,
        "local_max_episode": local_max,
        "overflow_episodes": overflow_eps,
        "groups": clean_groups,
        "season0_candidates": season0_candidates[:6],
        "local_order_verdict": verdict,
        "verdict_basis": verdict_basis,
        "has_mid_shift": has_mid_shift,
        "recommended_action": recommended_action,
        "recommended_group_name": active_group.get("name") or "",
        "recommended_special_ref": first_ins["ref"] if first_ins else "",
        "recommended_special_episode": int(first_ins["special_episode"]) if first_ins else 1,
        "recommended_shift_from": active_group.get("shift_from_position"),
        "scrape_placeholder_signal": scrape_sig,
        "explanation": explanation,
    }
    return result


def _replace_episode_token(filename: str, src_season: int, src_ep: int, dst_season: int, dst_ep: int) -> str:
    """将文件名中所有匹配源季集号（如 S01E24）的标记安全替换为目标季集号（如 S00E01）。"""
    pat = re.compile(rf"([Ss])0*{src_season}([Ee])0*{src_ep}(?!\d)")
    dst_tag = f"S{dst_season:02d}E{dst_ep:02d}"
    if pat.search(filename):
        return pat.sub(dst_tag, filename)
    # 兜底：无标准 SxxExx 时附加前缀
    stem, ext = posixpath.splitext(filename)
    return f"{stem} - {dst_tag}{ext}"


async def build_overflow_special_preview(
    cd2: Any,
    rec: Any,
    *,
    mode: str = "move_tail_to_season0",
    target_special_episode: int | None = None,
    shift_from_position: int | None = None,
) -> dict[str, Any]:
    """生成超范围尾集移入 Season 0 或 DVD 偏移重编号的只读预览计划（严格零覆盖）。"""
    season_path = str(rec.season_path or "").rstrip("/")
    show_path = str(rec.show_path or "").rstrip("/")
    season_num = int(rec.season_number or 1)
    total_eps = int(rec.total_episodes or 0)
    if not season_path or not show_path or total_eps <= 0:
        return {"ok": False, "can_execute": False, "message": "缺少季目录路径或官方总集数，无法生成处置预览"}

    try:
        ev = json.loads(rec.evidence_json or "{}") if getattr(rec, "evidence_json", None) else {}
    except Exception:
        ev = {}
    order_ev = (ev.get("tmdb_order_evidence") or {}) if isinstance(ev, dict) else {}

    all_files = await cd2.list_files(season_path, force_refresh=True)
    fps = build_file_fingerprints(all_files)

    season0_path = f"{show_path}/Season 0"
    try:
        s0_existing = await cd2.list_files(season0_path, force_refresh=True)
        s0_exists = True
    except Exception:
        s0_existing = []
        s0_exists = False
    s0_names = {str(f.get("name") or "").lower() for f in s0_existing}
    src_names = {str(f.get("name") or "").lower() for f in all_files}

    spec_ep_num = int(target_special_episode or order_ev.get("recommended_special_episode") or 1)
    if spec_ep_num <= 0:
        spec_ep_num = 1

    actions: list[dict[str, Any]] = []
    drop_placeholders: list[dict[str, Any]] = []
    block_reasons: list[str] = []

    videos_by_ep: dict[int, list[dict[str, Any]]] = {}
    for f in all_files:
        if f.get("isDirectory") or not MEDIA_REGEX.search(f.get("name", "")):
            continue
        pe = parse_episode(f["name"], f.get("path", ""), int(f.get("size") or 0))
        if pe.season_number not in (None, season_num) or len(pe.episode_numbers) != 1:
            continue
        ep_n = pe.episode_numbers[0]
        if ep_n > 0:
            videos_by_ep.setdefault(ep_n, []).append(f)

    if mode == "move_tail_to_season0":
        overflow_eps = sorted(e for e in videos_by_ep if e > total_eps)
        if not overflow_eps:
            return {"ok": False, "can_execute": False, "message": "当前目录未检测到超出官方总集数的视频文件"}
        for idx_o, ep_n in enumerate(overflow_eps):
            vlist = videos_by_ep[ep_n]
            if len(vlist) > 1:
                block_reasons.append(f"第 {ep_n:02d} 集存在 {len(vlist)} 个版本，请先清理重复副本后再迁入 Season 0")
                continue
            vf = vlist[0]
            if int(vf.get("size") or 0) <= 0:
                block_reasons.append(f"文件 {vf['name']} 为 0 字节，已熔断保护")
                continue
            dst_sp = spec_ep_num + idx_o
            new_vname = _replace_episode_token(vf["name"], season_num, ep_n, 0, dst_sp)
            if new_vname.lower() in s0_names:
                block_reasons.append(f"Season 0 已存在同名文件 {new_vname}，严格零覆盖拦截")
                continue
            actions.append({
                "kind": "move_to_season0",
                "file_role": "video",
                "episode": ep_n,
                "target_special_episode": dst_sp,
                "source_path": vf["path"],
                "source_name": vf["name"],
                "target_dir": season0_path,
                "target_name": new_vname,
                "target_path": f"{season0_path}/{new_vname}",
                "size": int(vf.get("size") or 0),
            })
            # 伴生字幕一并迁移；占位小 NFO (<1024B) 标记清理，较大 NFO/缩略图一并迁移或略过
            for cf in all_files:
                if cf.get("isDirectory") or cf.get("path") == vf.get("path"):
                    continue
                cname = str(cf.get("name") or "")
                if not companion_matches_video(cname, vf["name"]):
                    continue
                if SUBTITLE_REGEX.search(cname):
                    new_cname = _replace_episode_token(cname, season_num, ep_n, 0, dst_sp)
                    if new_cname.lower() in s0_names:
                        block_reasons.append(f"Season 0 已存在同名字幕 {new_cname}，严格零覆盖拦截")
                    else:
                        actions.append({
                            "kind": "move_to_season0",
                            "file_role": "subtitle",
                            "episode": ep_n,
                            "target_special_episode": dst_sp,
                            "source_path": cf["path"],
                            "source_name": cname,
                            "target_dir": season0_path,
                            "target_name": new_cname,
                            "target_path": f"{season0_path}/{new_cname}",
                            "size": int(cf.get("size") or 0),
                        })
                elif SCRAPE_REGEX.search(cname):
                    csize = int(cf.get("size") or 0)
                    if cname.lower().endswith(".nfo") and csize < 1024:
                        drop_placeholders.append({
                            "source_path": cf["path"],
                            "source_name": cname,
                            "size": csize,
                            "reason": f"未匹配 TMDB 的占位 .nfo（{csize} B），视频迁入 Season 0 后清理以便重新刮削",
                        })
                    else:
                        new_cname = _replace_episode_token(cname, season_num, ep_n, 0, dst_sp)
                        if new_cname.lower() not in s0_names:
                            actions.append({
                                "kind": "move_to_season0",
                                "file_role": "scrape",
                                "episode": ep_n,
                                "target_special_episode": dst_sp,
                                "source_path": cf["path"],
                                "source_name": cname,
                                "target_dir": season0_path,
                                "target_name": new_cname,
                                "target_path": f"{season0_path}/{new_cname}",
                                "size": csize,
                            })
    elif mode == "renumber_dvd_to_aired":
        sf = int(shift_from_position or order_ev.get("recommended_shift_from") or 0)
        if sf <= 0 or sf > total_eps:
            return {"ok": False, "can_execute": False, "message": "缺少有效的 DVD 插入位置（shift_from_position）"}
        if sf not in videos_by_ep:
            return {"ok": False, "can_execute": False, "message": f"目录中未找到第 {sf:02d} 集视频文件"}
        # 1) 插入位视频移入 Season 0
        ins_list = videos_by_ep[sf]
        if len(ins_list) > 1:
            block_reasons.append(f"第 {sf:02d} 集存在多个版本，请先清理重复副本")
        else:
            iv = ins_list[0]
            new_iv = _replace_episode_token(iv["name"], season_num, sf, 0, spec_ep_num)
            if new_iv.lower() in s0_names:
                block_reasons.append(f"Season 0 已存在同名文件 {new_iv}，严格零覆盖拦截")
            else:
                actions.append({
                    "kind": "move_to_season0",
                    "file_role": "video",
                    "episode": sf,
                    "target_special_episode": spec_ep_num,
                    "source_path": iv["path"],
                    "source_name": iv["name"],
                    "target_dir": season0_path,
                    "target_name": new_iv,
                    "target_path": f"{season0_path}/{new_iv}",
                    "size": int(iv.get("size") or 0),
                })
        # 2) sf+1 .. max_ep 顺次减 1 重命名
        shift_eps = sorted(e for e in videos_by_ep if e > sf)
        planned_src_paths = {a["source_path"] for a in actions}
        for ep_n in shift_eps:
            vlist = videos_by_ep[ep_n]
            if len(vlist) > 1:
                block_reasons.append(f"第 {ep_n:02d} 集存在多个版本，请先清理重复副本")
                continue
            vf = vlist[0]
            new_ep = ep_n - 1
            new_vname = _replace_episode_token(vf["name"], season_num, ep_n, season_num, new_ep)
            planned_src_paths.add(vf["path"])
            actions.append({
                "kind": "renumber_in_season",
                "file_role": "video",
                "episode": ep_n,
                "target_episode": new_ep,
                "source_path": vf["path"],
                "source_name": vf["name"],
                "target_dir": season_path,
                "target_name": new_vname,
                "target_path": f"{season_path}/{new_vname}",
                "size": int(vf.get("size") or 0),
            })
            for cf in all_files:
                if cf.get("isDirectory") or cf.get("path") == vf.get("path"):
                    continue
                cname = str(cf.get("name") or "")
                if companion_matches_video(cname, vf["name"]) and SUBTITLE_REGEX.search(cname):
                    new_cname = _replace_episode_token(cname, season_num, ep_n, season_num, new_ep)
                    planned_src_paths.add(cf["path"])
                    actions.append({
                        "kind": "renumber_in_season",
                        "file_role": "subtitle",
                        "episode": ep_n,
                        "target_episode": new_ep,
                        "source_path": cf["path"],
                        "source_name": cname,
                        "target_dir": season_path,
                        "target_name": new_cname,
                        "target_path": f"{season_path}/{new_cname}",
                        "size": int(cf.get("size") or 0),
                    })
        # 检查目标重命名不会撞到非本次参与移动的现存文件
        moving_src_names = {posixpath.basename(p).lower() for p in planned_src_paths}
        for act in actions:
            if act["kind"] == "renumber_in_season":
                tn = act["target_name"].lower()
                if tn in src_names and tn not in moving_src_names:
                    block_reasons.append(f"目标文件名 {act['target_name']} 与目录现有文件重名，已拦截")
    else:
        return {"ok": False, "can_execute": False, "message": f"不支持的处置模式: {mode}"}

    can_execute = bool(actions) and not block_reasons
    summary_text = (
        f"拟迁入 Season 0 共 {sum(1 for a in actions if a['kind'] == 'move_to_season0')} 个文件"
        + (f"、顺次重编号 {sum(1 for a in actions if a['kind'] == 'renumber_in_season')} 个文件" if any(a["kind"] == "renumber_in_season" for a in actions) else "")
        + (f"、清理占位 .nfo {len(drop_placeholders)} 个" if drop_placeholders else "")
    )
    return {
        "ok": True,
        "can_execute": can_execute,
        "rules_version": OVERFLOW_SPECIAL_RULES_VERSION,
        "mode": mode,
        "season_record_id": rec.id,
        "task_id": rec.task_id,
        "show_name": rec.show_name,
        "season_number": season_num,
        "season_path": season_path,
        "show_path": show_path,
        "season0_path": season0_path,
        "season0_exists": s0_exists,
        "actions": actions,
        "drop_placeholders": drop_placeholders,
        "block_reasons": block_reasons,
        "file_fingerprints": fps,
        "message": summary_text if can_execute else ("；".join(block_reasons) or "暂无可执行操作"),
    }


async def execute_overflow_special_plan(
    cd2: Any,
    plan: dict[str, Any],
) -> dict[str, Any]:
    """按已确认预览计划安全执行 Season 0 迁入 / 两阶段重编号（含执行前指纹漂移复核与零覆盖检查）。"""
    season_path = str(plan.get("season_path") or "").rstrip("/")
    season0_path = str(plan.get("season0_path") or "").rstrip("/")
    actions = list(plan.get("actions") or [])
    drop_placeholders = list(plan.get("drop_placeholders") or [])
    expected_fps = plan.get("file_fingerprints") or {}

    if not season_path or not actions:
        return {"ok": False, "message": "处置计划为空或已失效，请重新预览"}

    current_files = await cd2.list_files(season_path, force_refresh=True)
    fp_diff = compare_plan_fingerprints(expected_fps, current_files, set())
    if fp_diff.get("needs_repreview"):
        return {
            "ok": False,
            "message": "预览后检测到源目录视频文件发生变化，已拦截执行，请重新预览确认",
        }

    # 确保 Season 0 目录存在
    need_s0 = any(a.get("kind") == "move_to_season0" for a in actions)
    if need_s0:
        try:
            s0_cur = await cd2.list_files(season0_path, force_refresh=True)
        except Exception:
            await cd2.mkdir(season0_path)
            s0_cur = []
        s0_names = {str(f.get("name") or "").lower() for f in s0_cur}
        for act in actions:
            if act.get("kind") == "move_to_season0" and str(act.get("target_name") or "").lower() in s0_names:
                return {"ok": False, "message": f"目标 Season 0 已存在同名文件 {act['target_name']}，已中止"}

    moved_records: list[dict[str, Any]] = []
    renamed_records: list[dict[str, Any]] = []
    dropped_records: list[str] = []
    errors: list[str] = []

    # 1. 先执行移入 Season 0（先移动到 Season 0，若需改名再在目标目录改名，零覆盖）
    for act in actions:
        if act.get("kind") != "move_to_season0":
            continue
        src_p = act["source_path"]
        src_name = act["source_name"]
        dst_name = act["target_name"]
        try:
            mv = await cd2.move_file(src_p, season0_path, skip_existing=True)
            if not isinstance(mv, dict) or not mv.get("success", True):
                raise RuntimeError(f"移动 {src_name} 失败")
            moved_path = f"{season0_path}/{src_name}"
            if dst_name != src_name:
                rn = await cd2.rename_file(moved_path, dst_name)
                if not isinstance(rn, dict) or not rn.get("success", True):
                    raise RuntimeError(f"在 Season 0 重命名 {src_name} -> {dst_name} 失败")
            moved_records.append({"from": src_p, "to": f"{season0_path}/{dst_name}"})
        except Exception as exc:
            errors.append(f"{src_name}: {exc}")

    # 2. 两阶段安全重命名（针对 DVD 顺延重编号，避免 E17->E16 撞到原 E16）
    renum_actions = [a for a in actions if a.get("kind") == "renumber_in_season"]
    if renum_actions and not errors:
        staged: list[tuple[dict[str, Any], str]] = []
        for idx, act in enumerate(renum_actions):
            tmp_name = f".mf_renum_{idx:03d}_{act['target_name']}"
            try:
                rn1 = await cd2.rename_file(act["source_path"], tmp_name)
                if not isinstance(rn1, dict) or not rn1.get("success", True):
                    raise RuntimeError("第一阶段临时重命名失败")
                staged.append((act, f"{season_path}/{tmp_name}"))
            except Exception as exc:
                errors.append(f"{act['source_name']}: {exc}")
                break
        if not errors:
            for act, tmp_path in staged:
                try:
                    rn2 = await cd2.rename_file(tmp_path, act["target_name"])
                    if not isinstance(rn2, dict) or not rn2.get("success", True):
                        raise RuntimeError("第二阶段目标重命名失败")
                    renamed_records.append({"from": act["source_path"], "to": act["target_path"]})
                except Exception as exc:
                    errors.append(f"{act['target_name']}: {exc}")

    # 3. 仅在视频移动零错误后，清理占位 .nfo
    if not errors and drop_placeholders:
        for ph in drop_placeholders:
            try:
                dl = await cd2.delete_file(ph["source_path"])
                if isinstance(dl, dict) and dl.get("success"):
                    dropped_records.append(ph["source_name"])
            except Exception as exc:
                errors.append(f"清理占位文件 {ph['source_name']} 失败: {exc}")

    return {
        "ok": len(errors) == 0,
        "moved": moved_records,
        "renamed": renamed_records,
        "dropped_placeholders": dropped_records,
        "errors": errors,
        "message": (
            f"处置完成：移入 Season 0 {len(moved_records)} 项"
            + (f"，重编号 {len(renamed_records)} 项" if renamed_records else "")
            + (f"，清理占位 .nfo {len(dropped_records)} 项" if dropped_records else "")
            if not errors
            else f"处置遇到 {len(errors)} 项错误：{'；'.join(errors[:2])}"
        ),
    }
