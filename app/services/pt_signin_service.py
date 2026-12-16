"""MoviePilot「站点自动签到」(AutoSignIn) PT 站点连续 3 日健康分析服务。

核心职责：
1. 从 MoviePilot 读取 AutoSignIn 插件配置、Vuetify 状态矩阵页面及脱敏站点目录；
2. 自动过滤排除公开 BT 站点（public=True，如 Nyaa、动漫花园），仅保留私有 PT 站点；
3. 对每个纳管 PT 站点的「签到状态」与「登录状态」双轨近 3 个已执行连续周期逐日核验：
   - 仅当连续 3 日均处于异常状态（失败 error、签到未确认 warning 或无记录 none）时判定为异常红灯 (lamp="red") 并对外展示；
   - 正常站点及单日/双日偶发波动站点判定为绿灯 (lamp="green") 并自动隐藏，避免刷屏干扰；
   - 若当日定时任务尚未触发（如排在晚间 23:14 执行，首列今日全站为 none 且昨日已有执行记录），全天自动顺延取最近已执行的连续 3 日窗口，避免午后至晚间定时执行前误报全红。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
import re
from typing import Any

log = logging.getLogger("mediaflow.pt_signin")

AUTOSIGNIN_PLUGIN_ID = "AutoSignIn"


def _normalize_site_key(name: Any) -> str:
    return str(name or "").strip().lower()


def _normalize_pt_web_url(url: str, domain: str = "") -> str:
    u = str(url or "").strip().rstrip("/")
    dom = str(domain or "").strip().lower()
    if "api.m-team.cc" in u.lower() or dom == "m-team.cc":
        return "https://kp.m-team.cc"
    if u.startswith(("http://", "https://")):
        return u
    if dom and "." in dom:
        return f"https://{dom}"
    return ""


def _collect_text(node: Any) -> str:
    if isinstance(node, dict):
        own = str(node.get("text") or "").strip()
        children = node.get("content")
        if isinstance(children, list):
            parts = [own] if own else []
            for ch in children:
                ct = _collect_text(ch)
                if ct:
                    parts.append(ct)
            return " ".join(parts).strip()
        return own
    if isinstance(node, list):
        return " ".join(filter(None, (_collect_text(x) for x in node))).strip()
    return ""


def _find_nodes(node: Any, predicate) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if predicate(node):
            found.append(node)
        content = node.get("content")
        if isinstance(content, list):
            for child in content:
                found.extend(_find_nodes(child, predicate))
    elif isinstance(node, list):
        for item in node:
            found.extend(_find_nodes(item, predicate))
    return found


def _classify_dot_state(dot_class: str, dot_title: str) -> str:
    cls = str(dot_class or "").lower()
    title = str(dot_title or "").strip()
    if "autosignin-dot--success" in cls:
        return "success"
    if "autosignin-dot--warning" in cls:
        return "warning"
    if "autosignin-dot--error" in cls:
        return "error"
    if "autosignin-dot--none" in cls:
        return "none"
    if "未记录" in title:
        return "none"
    if any(k in title for k in ("失败", "错误", "失效", "异常", "超时")):
        return "error"
    if any(k in title for k in ("未确认", "警告", "待确认")):
        return "warning"
    if any(k in title for k in ("成功", "已签到", "完成")):
        return "success"
    return "none"


def _strip_date_prefix(detail: str) -> str:
    s = str(detail or "").strip()
    return re.sub(r"^\d{1,2}月\d{1,2}日\s*", "", s).strip() or s


def _extract_autosignin_tables(page_payload: Any) -> dict[str, Any]:
    """解析 AutoSignIn 插件 /api/v1/plugin/page/AutoSignIn 的 Vuetify 节点树。"""
    tree = page_payload.get("page") if isinstance(page_payload, dict) else page_payload
    if not isinstance(tree, (list, dict)):
        return {"dates": [], "sign": {}, "login": {}}

    sections = _find_nodes(
        tree,
        lambda n: "autosignin-section" in str((n.get("props") or {}).get("class") or "").split(),
    )

    all_dates: list[str] = []
    tracks: dict[str, dict[str, dict[str, Any]]] = {"sign": {}, "login": {}}

    for sec in sections:
        head_nodes = _find_nodes(
            sec,
            lambda n: "autosignin-section-title" in str((n.get("props") or {}).get("class") or ""),
        )
        sec_title = _collect_text(head_nodes[0]) if head_nodes else _collect_text(sec.get("content", [])[:1])
        if "签到" in sec_title:
            track_key = "sign"
        elif "登录" in sec_title:
            track_key = "login"
        else:
            continue

        tables = _find_nodes(
            sec,
            lambda n: str(n.get("component") or "").lower() in ("vtable", "table"),
        )
        if not tables:
            continue
        table = tables[0]

        theads = _find_nodes(table, lambda n: str(n.get("component") or "").lower() == "thead")
        tbodies = _find_nodes(table, lambda n: str(n.get("component") or "").lower() == "tbody")
        if not theads or not tbodies:
            continue

        th_nodes = _find_nodes(theads[0], lambda n: str(n.get("component") or "").lower() == "th")
        headers = [_collect_text(th) for th in th_nodes]
        date_headers = [h for h in headers[2:] if h]
        if len(date_headers) > len(all_dates):
            all_dates = date_headers

        tr_nodes = [
            ch for ch in (tbodies[0].get("content") or [])
            if isinstance(ch, dict) and str(ch.get("component") or "").lower() == "tr"
        ]
        for tr in tr_nodes:
            tds = [
                ch for ch in (tr.get("content") or [])
                if isinstance(ch, dict) and str(ch.get("component") or "").lower() == "td"
            ]
            if len(tds) < 2:
                continue

            name_nodes = _find_nodes(
                tds[0],
                lambda n: "autosignin-site-name" in str((n.get("props") or {}).get("class") or ""),
            )
            meta_nodes = _find_nodes(
                tds[0],
                lambda n: "autosignin-site-meta" in str((n.get("props") or {}).get("class") or ""),
            )
            site_name = (
                _collect_text(name_nodes[0])
                if name_nodes
                else str(((tds[0].get("props") or {}).get("title")) or _collect_text(tds[0])).strip()
            )
            if not site_name:
                continue
            record_meta = _collect_text(meta_nodes[0]) if meta_nodes else ""

            chip_nodes = _find_nodes(
                tds[1],
                lambda n: str(n.get("component") or "").lower() == "vchip",
            )
            if chip_nodes:
                today_text = _collect_text(chip_nodes[0])
                today_color = str((chip_nodes[0].get("props") or {}).get("color") or "").lower()
            else:
                today_text = _collect_text(tds[1])
                today_color = ""

            day_map: dict[str, dict[str, str]] = {}
            for idx, d_label in enumerate(date_headers):
                td_idx = 2 + idx
                if td_idx >= len(tds):
                    day_map[d_label] = {"date": d_label, "state": "none", "detail": f"{d_label} 未记录"}
                    continue
                dot_nodes = _find_nodes(
                    tds[td_idx],
                    lambda n: "autosignin-dot" in str((n.get("props") or {}).get("class") or "").split(),
                )
                if dot_nodes:
                    d_props = dot_nodes[0].get("props") or {}
                    d_cls = str(d_props.get("class") or "")
                    d_title = str(d_props.get("title") or "").strip()
                else:
                    d_cls = ""
                    d_title = _collect_text(tds[td_idx])
                day_map[d_label] = {
                    "date": d_label,
                    "state": _classify_dot_state(d_cls, d_title),
                    "detail": d_title or f"{d_label} 未记录",
                }

            tracks[track_key][site_name] = {
                "name": site_name,
                "record_meta": record_meta,
                "today_text": today_text,
                "today_color": today_color,
                "days": day_map,
            }

    return {"dates": all_dates, "sign": tracks["sign"], "login": tracks["login"]}


def _site_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _matrix_day(label: str, today: date) -> date | None:
    m = re.fullmatch(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})日?", label.strip())
    if not m:
        return None
    for year in ([int(m[1])] if m[1] else [today.year, today.year - 1]):
        try:
            day = date(year, int(m[2]), int(m[3]))
        except ValueError:
            continue
        if day <= today:
            return day
    return None


def evaluate_autosignin_pt_health(
    plugin_config: dict[str, Any] | None,
    page_payload: Any,
    sanitized_sites: list[dict[str, Any]] | None,
    *,
    required_days: int = 3,
) -> dict[str, Any]:
    """根据 AutoSignIn 配置、状态页矩阵及站点目录评估各 PT 站点连续 3 日登录签到红绿灯。"""
    now_iso = datetime.now(timezone.utc).isoformat()
    cfg = plugin_config if isinstance(plugin_config, dict) else {}
    plugin_enabled = bool(cfg.get("enabled", True)) if cfg else False

    site_by_id: dict[int, dict[str, Any]] = {}
    site_by_key: dict[str, dict[str, Any]] = {}
    for s in sanitized_sites or []:
        if not isinstance(s, dict):
            continue
        sid = s.get("id")
        if isinstance(sid, int) or (isinstance(sid, str) and sid.isdigit()):
            site_by_id[int(sid)] = s
        skey = _normalize_site_key(s.get("name"))
        if skey:
            site_by_key[skey] = s

    def _parse_id_set(raw_ids: Any) -> set[int]:
        out: set[int] = set()
        if isinstance(raw_ids, list):
            for x in raw_ids:
                if isinstance(x, int) or (isinstance(x, str) and x.strip().isdigit()):
                    out.add(int(x))
        return out

    cfg_sign_ids = _parse_id_set(cfg.get("sign_sites"))
    cfg_login_ids = _parse_id_set(cfg.get("login_sites"))

    parsed = _extract_autosignin_tables(page_payload)
    all_dates: list[str] = list(parsed.get("dates") or [])
    clock = _site_now()
    dates = [_matrix_day(label, clock.date()) for label in all_dates]
    valid_headers = None not in dates and len(set(dates)) == len(dates)
    if valid_headers and dates:
        all_dates.sort(key=lambda label: _matrix_day(label, clock.date()), reverse=True)
    sign_rows: dict[str, dict[str, Any]] = parsed.get("sign") or {}
    login_rows: dict[str, dict[str, Any]] = parsed.get("login") or {}

    # 汇总候选站点（保持稳定名称，合并配置 ID 与页面行）
    candidate_names: list[str] = []
    seen_keys: set[str] = set()

    for sname in list(sign_rows.keys()) + list(login_rows.keys()):
        k = _normalize_site_key(sname)
        if k and k not in seen_keys:
            seen_keys.add(k)
            candidate_names.append(sname)

    for sid in sorted(cfg_sign_ids | cfg_login_ids):
        meta = site_by_id.get(sid)
        if meta:
            sname = str(meta.get("name") or f"站点#{sid}").strip()
            k = _normalize_site_key(sname)
            if k and k not in seen_keys:
                seen_keys.add(k)
                candidate_names.append(sname)

    # 过滤掉公开 BT 站（public=True，如 Nyaa、动漫花园），仅保留私有 PT 站点
    pt_candidates: list[tuple[str, dict[str, Any] | None]] = []
    filtered_public_count = 0
    for sname in candidate_names:
        k = _normalize_site_key(sname)
        meta = site_by_key.get(k)
        if meta and bool(meta.get("public")):
            filtered_public_count += 1
            continue
        if meta and not bool(meta.get("is_active", True)) and sname not in sign_rows and sname not in login_rows:
            continue
        pt_candidates.append((sname, meta))

    # 判断首列（今日）是否所有 PT 站点均尚未执行（全为 none）：
    # MoviePilot AutoSignIn 默认随机定时可落在全天任意时刻（如 23:14），只要首列对应今日且全站未记录，
    # 同时次列（昨日）已有实际执行记录（或当前处于午前），即说明今日定时批次尚未触发，自动顺延取最近已执行的连续 3 日窗口。
    today_pending = False
    window_start = 0
    if all_dates and pt_candidates:
        first_date = all_dates[0]
        first_day = _matrix_day(first_date, clock.date())
        any_recorded_today = False
        for sname, _ in pt_candidates:
            sr = sign_rows.get(sname)
            lr = login_rows.get(sname)
            if sr and (sr["days"].get(first_date) or {}).get("state", "none") != "none":
                any_recorded_today = True
                break
            if lr and (lr["days"].get(first_date) or {}).get("state", "none") != "none":
                any_recorded_today = True
                break
        if not any_recorded_today and first_day == clock.date() and len(all_dates) >= required_days + 1:
            second_date = all_dates[1]
            second_day = _matrix_day(second_date, clock.date())
            any_recorded_yesterday = False
            if second_day == clock.date() - timedelta(days=1):
                for sname, _ in pt_candidates:
                    sr = sign_rows.get(sname)
                    lr = login_rows.get(sname)
                    if sr and (sr["days"].get(second_date) or {}).get("state", "none") != "none":
                        any_recorded_yesterday = True
                        break
                    if lr and (lr["days"].get(second_date) or {}).get("state", "none") != "none":
                        any_recorded_yesterday = True
                        break
            if any_recorded_yesterday or clock.hour < 12:
                today_pending = True
                window_start = 1

    window_dates = all_dates[window_start : window_start + required_days]
    window_day_objs = [_matrix_day(label, clock.date()) for label in window_dates]
    latest_window_day = window_day_objs[0] if window_day_objs else None
    dates_ok = (
        valid_headers
        and len(window_day_objs) >= required_days
        and latest_window_day in (clock.date(), clock.date() - timedelta(days=1))
        and all(
            d_obj == latest_window_day - timedelta(days=i)
            for i, d_obj in enumerate(window_day_objs)
        )
    )
    evaluated_sites: list[dict[str, Any]] = []
    for sname, meta in pt_candidates:
        sid = int(meta["id"]) if meta and meta.get("id") is not None else None
        sr = sign_rows.get(sname)
        lr = login_rows.get(sname)
        has_sign = bool(sr) or (sid is not None and sid in cfg_sign_ids)
        has_login = bool(lr) or (sid is not None and sid in cfg_login_ids)

        merged_days: list[dict[str, Any]] = []
        for idx, d_label in enumerate(all_dates):
            s_cell = (sr["days"].get(d_label) if sr else None) if has_sign else None
            l_cell = (lr["days"].get(d_label) if lr else None) if has_login else None
            s_state = s_cell["state"] if s_cell else ("none" if has_sign else None)
            l_state = l_cell["state"] if l_cell else ("none" if has_login else None)

            sign_ok = (not has_sign) or (s_state == "success")
            login_ok = (not has_login) or (l_state == "success")
            day_ok = bool((has_sign or has_login) and sign_ok and login_ok)

            merged_days.append(
                {
                    "date": d_label,
                    "in_window": window_start <= idx < window_start + required_days,
                    "sign_state": s_state,
                    "sign_detail": s_cell["detail"] if s_cell else (f"{d_label} 未记录" if has_sign else ""),
                    "login_state": l_state,
                    "login_detail": l_cell["detail"] if l_cell else (f"{d_label} 未记录" if has_login else ""),
                    "day_ok": day_ok,
                }
            )

        window_slice = [d for d in merged_days if d["in_window"]]
        consecutive_ok = (
            plugin_enabled and dates_ok and len(window_slice) >= required_days
            and (has_sign or has_login)
            and all(d["day_ok"] for d in window_slice)
        )

        streak_days = 0
        for d in merged_days[window_start:]:
            if d["day_ok"]:
                streak_days += 1
            else:
                break

        abnormal_streak_days = 0
        for d in merged_days[window_start:]:
            if not d["day_ok"]:
                abnormal_streak_days += 1
            else:
                break

        if not plugin_enabled or not dates_ok:
            consecutive_abnormal = True
        elif len(window_slice) >= required_days and (
            not (has_sign or has_login) or all(not d["day_ok"] for d in window_slice)
        ):
            consecutive_abnormal = True
        else:
            consecutive_abnormal = False

        today_sign_text = str((sr or {}).get("today_text") or "").strip()
        today_login_text = str((lr or {}).get("today_text") or "").strip()

        if not consecutive_abnormal:
            lamp = "green"
            track_desc = (
                "登录与签到"
                if (has_sign and has_login)
                else ("签到" if has_sign else "模拟登录")
            )
            if consecutive_ok:
                reason = f"连续 {streak_days} 日{track_desc}正常（核验窗口：{'、'.join(window_dates)}）"
            else:
                reason = f"近 {required_days} 日未达连续 {required_days} 日异常（核验窗口：{'、'.join(window_dates)}）"
        else:
            lamp = "red"
            reason = ""
            if not plugin_enabled:
                reason = "插件已停用"
            elif not dates_ok:
                reason = "日期不连续、重复或未更新，无法核实"
            else:
                streak_tag = f"连续 {max(abnormal_streak_days, required_days)} 日状态异常"
                # 优先提取核验窗口内明确报错/未确认提示，避免被未记录覆盖
                detail_msg = ""
                for wd in window_slice:
                    if has_login and wd["login_state"] in ("error", "warning"):
                        detail_msg = f"{wd['date']} 登录异常：{_strip_date_prefix(wd['login_detail'])}"
                        break
                    if has_sign and wd["sign_state"] in ("error", "warning"):
                        tag = "签到未确认" if wd["sign_state"] == "warning" else "签到失败"
                        detail_msg = f"{wd['date']} {tag}：{_strip_date_prefix(wd['sign_detail'])}"
                        break
                if not detail_msg:
                    for wd in window_slice:
                        if (has_login and wd["login_state"] == "none") or (has_sign and wd["sign_state"] == "none"):
                            detail_msg = f"核验窗口（{'、'.join(window_dates)}）连续 {required_days} 日未记录"
                            break
                if not detail_msg:
                    detail_msg = today_sign_text or today_login_text or f"连续 {required_days} 日登录或签到异常"
                reason = f"{streak_tag} · {detail_msg}"

        pri_val = meta.get("pri") if meta else None
        pri_sort = int(pri_val) if isinstance(pri_val, int) or (isinstance(pri_val, str) and str(pri_val).isdigit()) else 999

        evaluated_sites.append(
            {
                "id": sid,
                "name": sname,
                "domain": str((meta or {}).get("domain") or ""),
                "web_url": _normalize_pt_web_url(
                    str((meta or {}).get("url") or ""),
                    str((meta or {}).get("domain") or ""),
                ),
                "pri": pri_sort,
                "lamp": lamp,
                "consecutive_ok": consecutive_ok,
                "consecutive_abnormal": consecutive_abnormal,
                "streak_days": streak_days,
                "abnormal_streak_days": abnormal_streak_days,
                "has_sign": has_sign,
                "has_login": has_login,
                "today_sign_text": today_sign_text,
                "today_login_text": today_login_text,
                "record_meta": str((sr or lr or {}).get("record_meta") or ""),
                "reason": reason,
                "days": merged_days,
            }
        )

    # 仅保留连续 3 日状态异常的站点对外展示，按站点优先级与名称稳定排序
    green_count = sum(1 for s in evaluated_sites if s["lamp"] == "green")
    abnormal_sites = [s for s in evaluated_sites if s["lamp"] == "red"]
    abnormal_sites.sort(key=lambda x: (x["pri"], x["name"]))
    red_count = len(abnormal_sites)
    total_pt = len(evaluated_sites)

    if not plugin_enabled:
        overall_status = "plugin_disabled"
    elif total_pt == 0:
        overall_status = "empty"
    elif red_count > 0:
        overall_status = "has_red"
    else:
        overall_status = "all_green"

    return {
        "ok": True,
        "status": overall_status,
        "plugin_installed": True,
        "plugin_enabled": plugin_enabled,
        "required_days": required_days,
        "window_dates": window_dates,
        "all_dates": all_dates,
        "today_pending": today_pending,
        "total_pt_sites": total_pt,
        "green_count": green_count,
        "red_count": red_count,
        "filtered_public_count": filtered_public_count,
        "checked_at": now_iso,
        "sites": abnormal_sites,
    }


async def check_pt_signin_health(
    mp_client: Any,
    *,
    mp_online: bool = True,
    required_days: int = 3,
) -> dict[str, Any]:
    """通过 MoviePilotClient 并发采集并评估 PT 站点自动签到连续 3 日健康状态。"""
    now_iso = datetime.now(timezone.utc).isoformat()
    if mp_client is None or not mp_online:
        return {
            "ok": False,
            "status": "mp_offline",
            "plugin_installed": False,
            "plugin_enabled": False,
            "required_days": required_days,
            "window_dates": [],
            "all_dates": [],
            "today_pending": False,
            "total_pt_sites": 0,
            "green_count": 0,
            "red_count": 0,
            "filtered_public_count": 0,
            "checked_at": now_iso,
            "sites": [],
            "error": "MoviePilot 未在线或未配置",
        }

    try:
        async def _fetch_once() -> tuple[Any, Any, Any]:
            return await asyncio.gather(
                mp_client.get_plugin_config(AUTOSIGNIN_PLUGIN_ID),
                mp_client.get_plugin_page(AUTOSIGNIN_PLUGIN_ID),
                mp_client.get_sites(sanitize=True),
                return_exceptions=True,
            )

        cfg_res, page_res, sites_res = await _fetch_once()
        if any(isinstance(r, Exception) and "404" not in str(r) for r in (cfg_res, page_res, sites_res)):
            await asyncio.sleep(0.35)
            r_cfg, r_page, r_sites = await _fetch_once()
            if isinstance(cfg_res, Exception):
                cfg_res = r_cfg
            if isinstance(page_res, Exception):
                page_res = r_page
            if isinstance(sites_res, Exception):
                sites_res = r_sites

        if isinstance(cfg_res, Exception) and isinstance(page_res, Exception):
            err_msg = str(page_res or cfg_res)[:160]
            not_installed = "404" in err_msg
            return {
                "ok": False,
                "status": "not_installed" if not_installed else "error",
                "plugin_installed": not not_installed,
                "plugin_enabled": False,
                "required_days": required_days,
                "window_dates": [],
                "all_dates": [],
                "today_pending": False,
                "total_pt_sites": 0,
                "green_count": 0,
                "red_count": 0,
                "filtered_public_count": 0,
                "checked_at": now_iso,
                "sites": [],
                "error": "未安装「站点自动签到」插件" if not_installed else f"读取签到插件失败: {err_msg}",
            }

        cfg_dict = cfg_res if isinstance(cfg_res, dict) else {}
        page_obj = None if isinstance(page_res, Exception) else page_res
        sites_list = sites_res if isinstance(sites_res, list) else []

        if isinstance(cfg_res, Exception) or not isinstance(cfg_res, dict) or not isinstance(page_obj, (list, dict)) or not isinstance(sites_res, list):
            return {"ok": False, "status": "partial", "sites": [], "checked_at": now_iso,
                    "error": "插件配置、状态页或站点目录不完整，无法核实签到"}
        return evaluate_autosignin_pt_health(
            cfg_dict,
            page_obj,
            sites_list,
            required_days=required_days,
        )
    except Exception as exc:
        log.warning("check_pt_signin_health异常: %s", exc)
        return {
            "ok": False,
            "status": "error",
            "plugin_installed": False,
            "plugin_enabled": False,
            "required_days": required_days,
            "window_dates": [],
            "all_dates": [],
            "today_pending": False,
            "total_pt_sites": 0,
            "green_count": 0,
            "red_count": 0,
            "filtered_public_count": 0,
            "checked_at": now_iso,
            "sites": [],
            "error": str(exc)[:160],
        }
