"""按期号和上下段保留文件覆盖证据（v2.5.45 统一内容单元与无视频/附件分类诊断，v2.5.98 升级流媒体衍生占号并存与期号多段对齐）。"""
import re
from collections import defaultdict
from app.core.episode_parser import (
    detect_segment_part,
    is_slot_eligible_derivative,
    is_video_file,
    parse_episode,
)

DERIVATIVE_PATTERN = re.compile(
    r"(?:"
    r"加码|Plus|投递|Deliver|日记|Diary|Vlog|纯享|Pure|陪看|Watch|"
    r"加更|出发前|Before|EX\d+|AI档案|超前|先导|前瞻|预热|"
    r"会员|VIP|专享|饭局|请吃饭|衍生|彩蛋|幕后|Behind"
    r")",
    re.I
)

ATTACHMENT_EXTENSIONS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".gif", ".tbn", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}


def segment_number(name: str) -> int | None:
    part, _ = detect_segment_part(name)
    return part


def episode_segments(episodes: list[dict]) -> dict[int, list[int]]:
    groups = defaultdict(list)
    for e in episodes:
        m = re.search(r"第\s*(\d+)\s*期", e.get("name", ""))
        if not m:
            return {}
        groups[int(m[1])].append(e)
    if not groups or set(groups) != set(range(1, max(groups) + 1)):
        return {}
    result = {}
    for number, items in groups.items():
        parts = [3 if len(items) == 3 and re.search(r"第\s*\d+\s*期下", e.get("name", "")) else segment_number(e.get("name", "")) for e in items]
        if len(items) > 1 and (None in parts or len(set(parts)) != len(parts)):
            return {}
        result[number] = [p or 0 for p in parts]
    return result


def segment_report(files: list[dict], season: int, mapping: dict[int, list[int]]) -> str:
    found = defaultdict(set)
    unsegmented = set()
    for f in files:
        if f.get("isDirectory") or not is_video_file(f["name"]):
            continue
        p = parse_episode(f["name"], f.get("path", ""), f.get("size", 0))
        if p.is_extra or p.is_special or p.season_number not in (None, season) or p.file_size_bytes <= 0:
            continue
        for n in p.episode_numbers:
            part = segment_number(f["name"])
            if 3 in mapping.get(n, []) and re.search(r"第\s*\d+\s*[期集]下", f["name"]):
                part = 3
            if part is None:
                unsegmented.add(n)
            found[n].add(part or 0)
    missing = [(n, part) for n, parts in mapping.items() for part in parts if part not in found[n]]
    extras = sorted((set(found) | unsegmented) - set(mapping))
    text = f"本季资料按 {len(mapping)} 期、{sum(map(len, mapping.values()))} 段收录。"
    if missing:
        if unsegmented:
            text += "本地还有未标上下段的文件，可能采用整期编号或资料单集编号，暂无法从文件名确认分段覆盖。"
        else:
            text += "待核对分段 " + "、".join(f"第{n}期第{p}段" if p else f"第{n}期" for n, p in missing[:6]) + (f"等 {len(missing)} 段" if len(missing) > 6 else "") + "。"
    else:
        text += "按文件名已覆盖全部正片分段，无需按条目数补集。"
    if unsegmented:
        text += f"未标分段文件涉及 {len(unsegmented)} 个期号，可查看是否为整期版或按资料单集编号。"
    if extras:
        text += f"另有资料未列的期号 {extras}，需核对内容。"
    return text


def _is_attachment_file(name: str) -> bool:
    dot_idx = (name or "").rfind(".")
    if dot_idx <= 0:
        return False
    return name[dot_idx:].lower() in ATTACHMENT_EXTENSIONS


def diagnose_periods_structured(
    files,
    season,
    mapping,
    ordinals,
    total,
    finished,
    archive_present,
    archive_files=None,
    douban_total=None,
    whole_period_verified: bool = False,
) -> dict:
    """结构化分段/期号诊断：明确区分读取结果、无视频/仅附件、子目录、未识别视频与覆盖成功。"""
    numbered = set()
    slot_derivative_numbers = set()
    explicit = set()
    versions = defaultdict(set)
    part_files = set()
    samples = []
    derivative_files = []
    derivative_periods = set()
    regular_files = []
    regular_episode_files = defaultdict(list)
    explicit_parts_by_period = defaultdict(set)
    pending_segmented_entries: list[tuple[str, int, int]] = []
    raw_parts_by_ep_num: dict[int, set[int]] = defaultdict(set)
    subdirs = []
    unrecognized_videos = []
    strm_files = []
    attachment_files = []

    norm_ordinals = {int(k): int(v) for k, v in (ordinals or {}).items() if str(k).isdigit() and str(v).isdigit()}
    norm_mapping = {int(k): [int(p) for p in v] for k, v in (mapping or {}).items() if str(k).isdigit()}

    for item in (files or []):
        fname = str(item.get("name") or "")
        if item.get("isDirectory"):
            if item.get("verified_auxiliary_only"):
                continue
            subdirs.append(fname)
            continue
        if fname.lower().endswith(".strm"):
            strm_files.append(fname)
            continue
        if not is_video_file(fname):
            if _is_attachment_file(fname):
                attachment_files.append(fname)
            continue
        ep = parse_episode(fname, item.get("path", ""), item.get("size", 0))
        if ep.is_extra or ep.is_special or ep.content_kind != "regular" or ep.episode_numbers == [0]:
            derivative_files.append(item)
            eligible_slot = (
                ep.season_number in (None, season)
                and is_slot_eligible_derivative(ep)
            )
            for num in ep.episode_numbers:
                if num > 0:
                    derivative_periods.add(num)
                    if num in norm_ordinals:
                        derivative_periods.add(norm_ordinals[num])
                    if eligible_slot:
                        slot_derivative_numbers.add(num)
            continue
        if not ep.episode_numbers or ep.season_number not in (None, season) or ep.file_size_bytes <= 0:
            unrecognized_videos.append(fname)
            continue

        regular_files.append(item)
        for number in ep.episode_numbers:
            if len(samples) < 2 and fname not in samples:
                samples.append(fname)
            part = segment_number(fname)
            if part is None:
                numbered.add(number)
                # 模板归一化：剥离分辨率、编码、发布组标签，支持跨 1080p/2160p 正片序列
                norm_name = re.sub(
                    r"(?i)[ ._]?(2160p|1080p|720p|4k|h\.?26[45]|hevc|x26[45]|aac[\d.]*|ddp[\d.]*|web-dl|web-rip|mkv|mp4)[ ._]?",
                    " ",
                    fname,
                )
                norm_name = re.sub(r"(S\d+[._\s-]?E|第\s*)\d+", r"\1#", norm_name, flags=re.I)
                norm_name = re.sub(r"\s+", " ", norm_name).strip()
                versions[norm_name.casefold()].add(number)
                part_files.add((number, 0))
                regular_episode_files[number].append(fname)
            else:
                raw_parts_by_ep_num[number].add(part)
                pending_segmented_entries.append((fname, number, part))

    # 判断显式分段文件（如 S01E01-PartA / S01E01-PartB）中的 E 编号本身是否已是期号而非流水集号
    ep_num_is_direct_period = bool(
        pending_segmented_entries
        and (
            any(len(pts) >= 2 for pts in raw_parts_by_ep_num.values())
            or (total and total > 0 and max(raw_parts_by_ep_num.keys(), default=0) <= total)
        )
    )
    for fname, number, part in pending_segmented_entries:
        m_per = re.search(r"第\s*(\d+)\s*期", fname)
        if m_per:
            p_num = int(m_per[1])
        elif ep_num_is_direct_period:
            p_num = number
        else:
            p_num = norm_ordinals.get(number, number)
        explicit.add(p_num)
        eff_part = part
        if 3 in norm_mapping.get(p_num, []) and re.search(r"第\s*\d+\s*[期集]下", fname):
            eff_part = 3
        part_files.add((p_num, eff_part))
        explicit_parts_by_period[p_num].add(eff_part)
        regular_episode_files[p_num].append(fname)

    # 明确区分：存在子目录 / 未识别视频 / STRM / 仅附件 / 空目录（G15, G16）
    if subdirs or unrecognized_videos or strm_files:
        reasons = []
        if subdirs:
            reasons.append(f"含未核实子目录 ({'、'.join(subdirs[:3])})")
        if unrecognized_videos:
            reasons.append(f"含未识别正片视频 ({'、'.join(unrecognized_videos[:3])})")
        if strm_files:
            reasons.append(f"含可用性待核实的 STRM 文件 ({'、'.join(strm_files[:3])})")
        return {
            "outcome_kind": "unrecognized_content",
            "result": None,
            "subdirs": subdirs,
            "unrecognized_videos": unrecognized_videos,
            "strm_files": strm_files,
            "attachment_files": attachment_files,
            "derivative_files": derivative_files,
            "detail": "文件内容待识别：" + "；".join(reasons) + "。请定位具体文件核实后再处理。",
        }

    expected = set(range(1, total + 1)) if total and total > 0 else set()
    detail = f"本季共 {total} 期。"
    effective_numbered = numbered | slot_derivative_numbers

    # 仅见附件或完全无正片视频（非读取失败，G15）
    if not (effective_numbered or explicit) and not derivative_files:
        outcome_kind = "attachments_only" if attachment_files else "empty_dir"
        if not finished:
            msg = (
                f"{detail}源端目前仅见附件文件（共 {len(attachment_files)} 个），本季尚在连载或待播，保留附件在源目录。"
                if attachment_files
                else f"{detail}源端目前暂无正片视频，本季尚在连载或待播。"
            )
            return {
                "outcome_kind": outcome_kind,
                "result": ("airing", msg, [], []),
                "subdirs": [],
                "unrecognized_videos": [],
                "strm_files": [],
                "attachment_files": attachment_files,
                "derivative_files": [],
                "detail": msg,
            }
        if not archive_present and expected:
            all_missing = sorted(expected)
            msg = (
                f"{detail}本季已播毕，源端仅见附件（{len(attachment_files)} 个）且归档/媒体库均无正片，"
                f"按确认的 {total} 期生成全季补缺目标（附件随季保留）。"
                if attachment_files
                else f"{detail}本季已播毕，源端与归档均无正片，按确认的 {total} 期生成全季补缺目标。"
            )
            return {
                "outcome_kind": outcome_kind,
                "result": ("period_missing", msg, all_missing, []),
                "subdirs": [],
                "unrecognized_videos": [],
                "strm_files": [],
                "attachment_files": attachment_files,
                "derivative_files": [],
                "detail": msg,
            }
        return {
            "outcome_kind": outcome_kind,
            "result": None,
            "subdirs": [],
            "unrecognized_videos": [],
            "strm_files": [],
            "attachment_files": attachment_files,
            "derivative_files": [],
            "detail": f"{detail}源端仅见附件（{len(attachment_files)} 个），待核实归档正片覆盖。",
        }

    if not finished:
        partial_period_nums: set[int] = set()
        partial_notes: list[str] = []
        for p_no in sorted(explicit_parts_by_period):
            got_p = explicit_parts_by_period[p_no]
            if 1 in got_p and 2 not in got_p and p_no not in numbered:
                partial_period_nums.add(p_no)
                partial_notes.append(f"第 {p_no} 期上段已收，下段播期待确认")
        linear_rec_periods = {
            norm_ordinals[k] for k in effective_numbered if k in norm_ordinals
        }
        complete_recognized = sorted((((effective_numbered | explicit | linear_rec_periods) & expected)) - partial_period_nums)
        airing_detail = detail + f"当前分段资料列出 {len(norm_mapping)} 期，本季仍在连载中，源端文件继续保留。"
        if partial_notes:
            airing_detail += " " + "；".join(partial_notes) + "。"
        if derivative_files:
            airing_detail += f" 纯享/先导等 {len(derivative_files)} 个衍生版本随季保留。"
        return {
            "outcome_kind": "ok",
            "result": ("airing", airing_detail, [], complete_recognized),
            "subdirs": [],
            "unrecognized_videos": [],
            "strm_files": [],
            "attachment_files": attachment_files,
            "derivative_files": derivative_files,
            "detail": airing_detail,
        }

    partial_explicit_only = {
        p_no
        for p_no, got_p in explicit_parts_by_period.items()
        if 1 in got_p and 2 not in got_p and p_no not in numbered
    }

    # 1. 整期编号解释覆盖（认可纯享/加更/陪看/彩蛋等正片级衍生版本并存或单独覆盖期号，但半期残段不冒充整期）
    complete_explicit_periods = {
        number for number in expected
        if norm_mapping.get(number)
        and set(norm_mapping[number]) <= explicit_parts_by_period[number]
    }
    # 同一期的全部明确分段可与其他期整期文件互补，按资料要求核对每段。
    direct_covered = ((effective_numbered - partial_explicit_only) | complete_explicit_periods) & expected
    direct_missing = expected - direct_covered

    # 2. 分段流水号解释覆盖（兼容纯享/加更等在流媒体统一流水号中独立占号）
    linear_covered = set()
    for p in expected:
        req_parts = norm_mapping.get(p, [])
        if req_parts and set(req_parts) <= explicit_parts_by_period[p]:
            linear_covered.add(p)
        else:
            req_linear_eps = [k for k, v in norm_ordinals.items() if v == p]
            if req_linear_eps and all(k in effective_numbered for k in req_linear_eps):
                linear_covered.add(p)
    linear_missing = expected - linear_covered

    all_parts = {(n, p) for n, parts in norm_mapping.items() for p in parts}
    explicit_complete = set(norm_mapping) == expected and all_parts <= part_files
    linear_complete = (
        set(norm_ordinals.values()) == expected
        and len(norm_ordinals) > total
        and (
            any(numbers == set(norm_ordinals) for numbers in versions.values())
            or set(norm_ordinals) <= effective_numbered
        )
    )
    direct_confirmed = direct_covered == expected and (
        douban_total == total
        or whole_period_verified
        or all(v in ([0], [1]) for v in norm_mapping.values())
    )

    if not archive_present and (explicit_complete or linear_complete or direct_confirmed) and all(v != [1] for v in norm_mapping.values()):
        if explicit_complete:
            evidence = "逐期核实了全部上下段"
        elif direct_confirmed:
            if complete_explicit_periods - effective_numbered:
                evidence = "整期文件与完整分段合计覆盖全季（分段齐全的期号：" + "、".join(map(str, sorted(complete_explicit_periods))) + "）"
            else:
                evidence = "整期发行版编号齐全"
        else:
            evidence = "流媒体分集流水号齐全（含纯享/加更等并存或独立占号期）" if (slot_derivative_numbers - numbered) else "同一版本的分段编号齐全"
        res_tuple = ("period_ready", detail + evidence + "，可将整季连同其他版本一起归档。", [], sorted(expected))
        return {
            "outcome_kind": "ok",
            "period_complete": True,
            "result": res_tuple,
            "subdirs": [],
            "unrecognized_videos": [],
            "strm_files": [],
            "attachment_files": attachment_files,
            "derivative_files": derivative_files,
            "detail": res_tuple[1],
        }

    # 3. 双重解释均确认缺失 -> period_missing
    both_missing = sorted(direct_missing & linear_missing)
    if both_missing and norm_ordinals:
        missing_str = ", ".join(map(str, both_missing))
        covered_periods = sorted((direct_covered | linear_covered | explicit) & expected)
        res_tuple = (
            "period_missing",
            detail + f"按期号和分段集号分别核对，两种编号下都缺第 {missing_str} 期。补缺时请按期号选择资源。",
            both_missing,
            covered_periods,
        )
        return {
            "outcome_kind": "ok",
            "result": res_tuple,
            "subdirs": [],
            "unrecognized_videos": [],
            "strm_files": [],
            "attachment_files": attachment_files,
            "derivative_files": derivative_files,
            "detail": res_tuple[1],
        }

    if explicit_complete or linear_complete or direct_confirmed:
        detail += "两库合计已覆盖全季。请比较源端与归档中同号文件的版本。"
        period_complete_flag = True
    else:
        period_complete_flag = False
        direct_gaps = sorted(direct_missing)
        flat_gaps = sorted(set(norm_ordinals) - effective_numbered)
        if direct_covered == expected:
            detail += f"集数口径待核对：已识别第 1–{total} 期编号，暂缺能确认整期版的发行资料（文件已保留，可补充整期/豆瓣条目核对）。"
        else:
            detail += (
                f"集数口径待核对：按期号尚未确认完整覆盖第 {direct_gaps or '无'} 期；"
                f"按分段编号未标段文件中尚缺编号 {flat_gaps[:10] or '无'}。"
            )
        if derivative_files:
            detail += f" 已保留 {len(derivative_files)} 个纯享/加更等衍生版本文件。"

    if samples:
        detail += " 可查看：" + "、".join(samples) + "。"
    res_tuple = ("period_review", detail, [], sorted((effective_numbered | explicit | linear_covered) & expected))
    return {
        "outcome_kind": "ok",
        "period_complete": period_complete_flag,
        "result": res_tuple,
        "subdirs": [],
        "unrecognized_videos": [],
        "strm_files": [],
        "attachment_files": attachment_files,
        "derivative_files": derivative_files,
        "detail": res_tuple[1],
    }


def diagnose_periods(
    files,
    season,
    mapping,
    ordinals,
    total,
    finished,
    archive_present,
    archive_files=None,
    douban_total=None,
    whole_period_verified: bool = False,
):
    """分别按期号和 TMDB 原集号核对，两个解释都覆盖不到的期才可报缺。"""
    structured = diagnose_periods_structured(
        files=files,
        season=season,
        mapping=mapping,
        ordinals=ordinals,
        total=total,
        finished=finished,
        archive_present=archive_present,
        archive_files=archive_files,
        douban_total=douban_total,
        whole_period_verified=whole_period_verified,
    )
    return structured.get("result")


def count_effective_segmented_units(files: list[dict], season_number: int) -> dict:
    """统计目录中按期号 + PartA/PartB（或 Part1/Part2）命名的等效集数单元总数。

    适用于 TMDB 按拆分集数给出 total_episodes（如 24 集或 16 集），
    而本地/归档库按期号命名（如 E01-PartA + E01-PartB ... E12-PartA + E12-PartB 共 24 段，
    或部分期拆 Part1+Part2、部分期单集累计正好等于 16 段）的场景。
    """
    whole_eps: set[int] = set()
    parts_by_ep: dict[int, set[int]] = defaultdict(set)
    slot_deriv_eps: set[int] = set()

    for f in (files or []):
        if f.get("isDirectory"):
            continue
        fname = str(f.get("name") or "")
        if not fname or not is_video_file(fname):
            continue
        raw_size = int(f.get("size") or 0)
        ep_obj = parse_episode(fname, f.get("path", ""), raw_size)
        if ep_obj.file_size_bytes <= 0 or ep_obj.season_number not in (None, season_number):
            continue
        pos_eps = [int(n) for n in (ep_obj.episode_numbers or []) if isinstance(n, int) and n > 0]
        if not pos_eps:
            continue
        if ep_obj.is_extra or ep_obj.is_special or ep_obj.content_kind != "regular":
            if is_slot_eligible_derivative(ep_obj):
                slot_deriv_eps.update(pos_eps)
            continue
        seg = segment_number(fname)
        if seg is None or is_story_arc_episode_title_part(fname):
            whole_eps.update(pos_eps)
        else:
            for ep_n in pos_eps:
                parts_by_ep[ep_n].add(seg)

    all_ep_keys = sorted(whole_eps | set(parts_by_ep.keys()) | slot_deriv_eps)
    if not all_ep_keys:
        return {"unit_count": 0, "max_period": 0, "contiguous": False, "has_paired_parts": False, "has_incomplete": False}

    max_p = max(all_ep_keys)
    contiguous = set(all_ep_keys) == set(range(1, max_p + 1))
    has_paired = False
    has_incomplete = False
    unit_total = 0

    for ep_n in all_ep_keys:
        pts = parts_by_ep.get(ep_n, set())
        if len(pts) >= 2 and pts == set(range(1, max(pts) + 1)):
            has_paired = True
            unit_total += len(pts)
        elif pts and ep_n not in whole_eps:
            has_incomplete = True
            unit_total += 1
        else:
            unit_total += 1

    return {
        "unit_count": unit_total,
        "max_period": max_p,
        "contiguous": contiguous,
        "has_paired_parts": has_paired,
        "has_incomplete": has_incomplete,
    }


_NON_STORY_TITLE_TOKENS = {
    "part", "ep", "episode", "vol", "volume", "chapter", "ver", "version", "edition",
    "complete", "vip", "svip", "extended", "uncut", "cut", "plus", "extra", "pure",
    "special", "live", "web", "dl", "webrip", "bluray", "bdrip", "hdtv", "remux",
    "dsnp", "nf", "amzn", "atvp", "hmax", "iqiyi", "youku", "wetv", "mangotv", "baha",
    "friday", "pterweb", "mweb", "adweb", "chdweb", "tjupt", "ntb", "aac", "ddp",
    "ac", "dts", "atmos", "hevc", "avc", "hdr", "dv", "chs", "cht", "eng", "mp", "mkv",
}


def is_story_arc_episode_title_part(filename: str) -> bool:
    """识别欧美剧/真人秀分集英文副标题自带的跨集 Part 编号（如 S16E18.Finale.Part.2 / S03E08.Elevation.Part.1）。

    此类文件在最后一个 SxxEyy 标记与 Part N 之间包含明确的英文分集标题词（而非直接紧接 SxxEyy.part4），
    代表独立成集的分集副标题，而非单集被切成两半的残缺分段。
    """
    _, seg_label = detect_segment_part(filename or "")
    if not seg_label or seg_label in ("上段", "中段", "下段"):
        return False

    stem = re.sub(r"\.[^.]+$", "", filename or "")
    se_matches = list(re.finditer(r"[Ss]\d{1,2}[._\s-]?[Ee]\d{1,4}(?:-[Ee]?\d{1,4})?", stem))
    if not se_matches:
        return False

    tail = stem[se_matches[-1].end():]
    part_m = re.search(
        r"(?<![a-zA-Z])Part[ ._-]*(?:\d{1,2}|[A-D])(?=[^a-zA-Z0-9]|$)",
        tail,
        re.IGNORECASE,
    )
    if not part_m:
        return False

    between = tail[:part_m.start()]
    words = [
        w.lower()
        for w in re.findall(r"[A-Za-z]{3,}", between)
        if w.lower() not in _NON_STORY_TITLE_TOKENS
    ]
    return len(words) >= 1


def format_incomplete_segments_brief(incomplete_episodes: dict[int, list[int]], max_items: int = 3) -> str:
    """格式化残缺分段简要描述，如 'E01(仅Part4)'。"""
    chunks: list[str] = []
    for ep in sorted(incomplete_episodes.keys())[:max_items]:
        parts = incomplete_episodes[ep]
        part_str = "+".join(f"Part{p}" for p in parts) if parts else "未知段"
        chunks.append(f"E{int(ep):02d}(仅{part_str})")
    if len(incomplete_episodes) > max_items:
        chunks.append(f"等 {len(incomplete_episodes)} 集")
    return "、".join(chunks)


def analyze_regular_segment_integrity(
    files: list[dict],
    season_number: int,
    total_episodes: int | None = None,
    *,
    require_positive_size: bool = False,
) -> dict:
    """统一核验季内正片视频的分段完整性（全自动免人工干预引擎 · v2.5.97）。"""
    has_any_segment_tag = False
    whole_eps: set[int] = set()
    story_arc_eps: set[int] = set()
    split_parts_by_ep: dict[int, set[int]] = defaultdict(set)
    split_files_by_ep: dict[int, list[str]] = defaultdict(list)
    derivative_seg_files: list[str] = []
    unnumbered_seg_files: list[str] = []

    for f in (files or []):
        if f.get("isDirectory"):
            continue
        fname = str(f.get("name") or "")
        if not fname:
            continue
        seg = segment_number(fname)
        if seg is not None:
            has_any_segment_tag = True
        if not is_video_file(fname):
            continue

        raw_size = int(f.get("size") or 0)
        eff_size = raw_size if require_positive_size else (raw_size or 1024)
        ep_obj = parse_episode(fname, f.get("path", ""), eff_size)
        if require_positive_size and ep_obj.file_size_bytes <= 0:
            continue
        if ep_obj.season_number not in (None, season_number):
            continue

        pos_eps = [int(n) for n in (ep_obj.episode_numbers or []) if isinstance(n, int) and n > 0]
        is_non_regular = bool(
            ep_obj.is_special
            or ep_obj.is_extra
            or ep_obj.content_kind != "regular"
            or (ep_obj.episode_numbers and all(n == 0 for n in ep_obj.episode_numbers))
        )
        if is_non_regular:
            if seg is not None:
                derivative_seg_files.append(fname)
            continue

        if not pos_eps:
            if seg is not None:
                unnumbered_seg_files.append(fname)
            continue

        if seg is None:
            whole_eps.update(pos_eps)
        else:
            for ep_n in pos_eps:
                split_parts_by_ep[ep_n].add(seg)
                split_files_by_ep[ep_n].append(fname)

    # 先识别同集内只有单段、但属于英文分集篇章副标题（如 Finale.Part.2）的独立正片集
    for ep_n, parts in list(split_parts_by_ep.items()):
        if ep_n in whole_eps:
            continue
        if len(parts) == 1:
            ep_fnames = split_files_by_ep.get(ep_n, [])
            if ep_fnames and all(is_story_arc_episode_title_part(fn) for fn in ep_fnames):
                story_arc_eps.add(ep_n)

    # 同集内从 Part1 开始连续配齐（如 {1, 2} 或 {1, 2, 3}）
    paired_split_eps: set[int] = set()
    for ep_n, parts in split_parts_by_ep.items():
        if ep_n in whole_eps or ep_n in story_arc_eps:
            continue
        if len(parts) >= 2 and parts == set(range(1, max(parts) + 1)):
            paired_split_eps.add(ep_n)

    # 跨相邻集从 Part1 开始连续配齐（如 E01->Part1, E02->Part2）
    single_seg_candidates: dict[int, int] = {
        ep_n: next(iter(parts))
        for ep_n, parts in split_parts_by_ep.items()
        if len(parts) == 1
        and ep_n not in whole_eps
        and ep_n not in story_arc_eps
        and ep_n not in paired_split_eps
    }
    seq_paired_eps: set[int] = set()
    cand_sorted = sorted(single_seg_candidates.keys())
    idx = 0
    while idx < len(cand_sorted):
        start_ep = cand_sorted[idx]
        if single_seg_candidates[start_ep] != 1:
            idx += 1
            continue
        run_len = 1
        while (
            (start_ep + run_len) in single_seg_candidates
            and single_seg_candidates[start_ep + run_len] == run_len + 1
        ):
            run_len += 1
        if run_len >= 2:
            for offset in range(run_len):
                seq_paired_eps.add(start_ep + offset)
            idx += run_len
        else:
            idx += 1

    # 剩余既无整集、又未成套配齐、也非篇章副标题的正片分段集 -> 真残缺孤立分段
    incomplete_eps: dict[int, list[int]] = {}
    incomplete_files: list[str] = []
    for ep_n, parts in sorted(split_parts_by_ep.items()):
        if (
            ep_n in whole_eps
            or ep_n in paired_split_eps
            or ep_n in seq_paired_eps
            or ep_n in story_arc_eps
        ):
            continue
        incomplete_eps[ep_n] = sorted(parts)
        incomplete_files.extend(split_files_by_ep.get(ep_n, []))

    is_complete = (not incomplete_eps) and (not unnumbered_seg_files)

    note_parts: list[str] = []
    coexist_eps = sorted(set(split_parts_by_ep.keys()) & whole_eps)
    if coexist_eps:
        note_parts.append(f"第 {coexist_eps[:5]} 集整期正片已齐（同集分段版本一并保留）")
    if paired_split_eps or seq_paired_eps:
        p_all = sorted(paired_split_eps | seq_paired_eps)
        note_parts.append(f"共 {len(p_all)} 集上下段已成套配齐")
    if story_arc_eps:
        note_parts.append(f"第 {sorted(story_arc_eps)[:4]} 集篇章标题 Part 已核认为独立正片")
    if derivative_seg_files and not (coexist_eps or paired_split_eps or seq_paired_eps or story_arc_eps):
        note_parts.append(f"正片均为完整单集（{len(derivative_seg_files)} 个衍生/加更分段随季保留）")
    elif derivative_seg_files:
        note_parts.append(f"另含 {len(derivative_seg_files)} 个衍生分段随季保留")

    summary_note = "；".join(note_parts) if note_parts else (
        "正片与附件分段核验完整，随本季一并归档" if has_any_segment_tag and is_complete else ""
    )

    return {
        "is_complete": is_complete,
        "has_any_segment_tag": has_any_segment_tag,
        "whole_episodes": sorted(whole_eps),
        "paired_split_episodes": sorted(paired_split_eps),
        "sequential_paired_episodes": sorted(seq_paired_eps),
        "story_arc_episodes": sorted(story_arc_eps),
        "derivative_segmented_files": derivative_seg_files,
        "incomplete_episodes": incomplete_eps,
        "incomplete_files": incomplete_files,
        "unnumbered_segment_files": unnumbered_seg_files,
        "summary_note": summary_note,
    }
