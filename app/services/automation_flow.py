"""智能处理与整剧工单共用的决策、执行和复验。"""
from __future__ import annotations

import json
import posixpath
from datetime import date, timedelta
from dataclasses import replace

from sqlalchemy import select, delete, update
from sqlalchemy.dialects.sqlite import insert
from uuid import uuid4
from app.models.automation import AutomationLease
from app.core.open_api_auth import OpenIssuePolicy
from app.core.season_classifier import _extract_last_aired_on
from app.database import async_session
from app.models.external_issue import ExternalIssueAction
from app.services.automation_queue import event, finish, frozen, now
from app.services.show_tree_inspector import (
    _video_and_sidecar_snapshot, _is_show_tree_video, OPEN_FINDING_STATUSES, SHOW_TREE_PROBLEM_LABELS,
)

INDEPENDENT = {"missing_episode_nfo", "missing_root_nfo", "missing_root_poster",
               "missing_aired_episodes", "missing_leading_episodes", "duplicate_episode_versions",
               "redundant_source_covered_by_archive"}


def local_policy(cfg):
    mp_path = cfg.automation_mp_source.rstrip("/")
    if not mp_path.startswith("/") or ".." in mp_path.split("/") or "\\" in mp_path:
        mp_path = ""
    return OpenIssuePolicy(
        mode="show_tree_strict", auto_preserve_video=True,
        allowed_prefixes=tuple(p.rstrip("/") for p in (cfg.source_root, cfg.archive_root) if p.rstrip("/")), allow_source_refresh=True,
        allow_source_scrape=True, allow_root_nfo_scrape=True, allow_root_poster_scrape=True,
        allow_episode_nfo_scrape=True, mp_path_mapping_verified=bool(mp_path),
        mp_non_overwrite_verified=bool(mp_path), mp_path_prefix_map=((cfg.source_root.rstrip("/"), mp_path),))


def confirmed_gaps(diag):
    ev = diag.evidence or {}
    b = ev.get("broadcast_evidence") or {}
    if ((diag.conflict or {}).get("blocking") or not diag.tmdb_id or diag.season_number <= 0
            or b.get("last_check_incomplete") or b.get("status") == "evidence_pending"
            or ev.get("meta_status") in ("fetch_failed", "metadata_unverified")):
        return []
    if diag.status == "airing" and b.get("schedule_verified") is True:
        _, dates = _extract_last_aired_on(b, ev)
        # 仅有日期时，以该日结束再过 24h 为准。
        ready = {n for n in b.get("uncollected_aired_episodes", []) if n in b.get("aired_episodes", [])
                 and dates.get(str(n)) and date.fromisoformat(dates[str(n)]) <= date.today()-timedelta(days=2)}
    elif diag.status in ("download_needed", "period_missing"):
        if not diag.total_episodes or ev.get("stale_cache_reused") or b.get("partial_listing"):
            return []
        ready = set(diag.missing_episodes or [])
        if not diag.season_finished:
            ready.intersection_update(b.get("aired_episodes", []))
        _, dates = _extract_last_aired_on(b, ev)
        ready = {n for n in ready if (not dates.get(str(n)) and diag.season_finished)
                 or dates.get(str(n)) and date.fromisoformat(dates[str(n)]) <= date.today()-timedelta(days=2)}
    else:
        return []
    for k in ("upcoming_episodes", "today_scheduled_episodes", "undated_episodes", "source_episodes",
              "archived_episodes", "covered_episodes", "emby_episodes"):
        ready.difference_update(b.get(k) or [])
    return sorted(n for n in ready if 0 < n <= (diag.total_episodes or 9999))


def inventory(report):
    return {"directory_id": report.observed_directory_id, "tmdb": report.observed_tmdb_id,
            "files": {posixpath.join(path, item["name"]): item
                      for path, entries in report.inventories.items()
                      for item in _video_and_sidecar_snapshot(entries)["files"]}}


def changed(before, after, *, all_files=False):
    if any(before.get(k) and before[k] != after.get(k) for k in ("directory_id", "tmdb")):
        return True
    for path, item in before.get("files", {}).items():
        cur = after["files"].get(path)
        if item["directory"]:
            if not cur or cur["id"] != item["id"] or not cur["directory"]:
                return True
        elif (all_files or _is_show_tree_video(item["name"])) and cur != item:
            return True
    return False


async def run_flow(work, can_write, delays, **kwargs):
    # 数据库租约控制不同进程。过期只解锁读取，未确认动作另由持久写入回执阻止重发。
    show, owner = work.show, uuid4().hex
    async with async_session() as db:
        statement = insert(AutomationLease).values(show=show, owner=owner, expires=now()+900)
        acquired = await db.execute(statement.on_conflict_do_update(
            index_elements=["show"], set_={"owner": owner, "expires": now()+900},
            where=AutomationLease.expires < now()))
        await db.commit()
    lease = (AutomationLease.show == show, AutomationLease.owner == owner)

    async def authorize():
        if not acquired.rowcount or not await can_write():
            return False
        async with async_session() as db:
            res = await db.execute(update(AutomationLease).where(*lease, AutomationLease.expires >= now())
                                   .values(expires=now()+900))
            await db.commit()
            return bool(res.rowcount)

    try:
        return await _inspect_and_act(work, authorize, delays, **kwargs)
    finally:
        if acquired.rowcount:
            async with async_session() as db:
                await db.execute(delete(AutomationLease).where(*lease))
                await db.commit()


async def _inspect_and_act(work, can_write, delays, **kwargs):
    from app.services import open_issue_service as svc
    cfg, policy, zone = kwargs["settings"], kwargs["policy"], kwargs["storage_zone"]
    show, cd2 = kwargs["show_path"], kwargs["cd2"]
    records = kwargs["existing_source_records"]
    snapshots = {k: svc._record_snapshot(r) for k, r in records.items()}
    kwargs.update(run_source_inspection=svc.run_inspection, lookup_db=svc._InspectionLookup())
    uncertain = await svc._verify_inflight_actions_readonly(work.id, cd2)
    report = await svc.inspect_show_tree(**kwargs)
    baseline = inventory(report)
    summary = dict(refreshed_seasons=0, scraped_files=[], actions_executed=[], blocked_reasons=[],
                   has_unverified_write=uncertain, unexpected_mutation=False)
    restored = []
    notes = []
    missing = report.coverage.get("uncovered_branches", [])
    bad = report.target_not_found or report.invalid_target_reason or report.fatal_read_error or missing
    async with async_session() as db:
        # 在新工单、手动重扫和历史回执之间共享未决写锁。
        pending = await db.scalar(select(ExternalIssueAction).where(
            (ExternalIssueAction.target_path == show) | ExternalIssueAction.target_path.startswith(show + "/", autoescape=True),
            ExternalIssueAction.status.in_(("dispatching", "pending_verify", "uncertain"))))
        if pending:
            summary["has_unverified_write"] = True
            summary["unexpected_mutation"] = pending.status == "uncertain"
        if not bad and changed(json.loads(work.manifest), baseline):
            summary.update(unexpected_mutation=True, has_unverified_write=True)
        if not bad and not summary["has_unverified_write"]:
            if work.manifest != json.dumps(baseline, sort_keys=True, ensure_ascii=False):
                event(db, work.id, "before", json.dumps(baseline, ensure_ascii=False))
                await db.commit()
    if not bad and any(not item["id"] for item in baseline["files"].values()
                       if item["directory"] or _is_show_tree_video(item["name"])):
        report.coverage.setdefault("uncovered_branches", []).append(
            {"relative_path": ".", "reason": "object_identity_unknown"})
        bad = True
    if not bad and report.observed_tmdb_id and not report.observed_directory_id:
        report.coverage.setdefault("uncovered_branches", []).append(
            {"relative_path": ".", "reason": "directory_identity_unknown"})
        bad = True
    writable = (not bad and not summary["has_unverified_write"] and not policy.is_read_only
                and await can_write())
    if writable and policy.auto_preserve_video:
        from app.services.automation_media import restore_companions
        try:
            restored = await restore_companions(work, report, policy, cd2, cfg, can_write,
                                               scope=set(records) if work.origin != "cd2spect" else None)
            if restored:
                notes.append(f"从同版视频恢复 {len(restored)} 份配套")
                report = await svc.inspect_show_tree(**kwargs)
                new = inventory(report)
                bad = report.target_not_found or report.invalid_target_reason or report.fatal_read_error or report.coverage.get("uncovered_branches")
                if bad or changed(baseline, new, all_files=True):
                    writable = False
                    summary.update(has_unverified_write=True, unexpected_mutation=not bad)
                else:
                    baseline = new
        except (OSError, ValueError, RuntimeError) as exc:
            notes.append(f"配套恢复待复核 ({type(exc).__name__})")
            summary["has_unverified_write"] = True
            writable = False
    if writable:
        if work.origin != "cd2spect":
            # 仅处理本轮确实扫描过的季，不能用整剧复查扩大用户指定范围。
            report.scrape_candidates = [c for c in report.scrape_candidates if c["dir_path"] in records
                                        or c["dir_path"] == show and set(report.diagnoses) <= records.keys()]
        summary = await svc.execute_controlled_show_tree_actions(
            issue_id=work.id, storage_zone=zone, policy=policy, report=report, cd2=cd2, mp=kwargs["mp"],
            db_session_factory=async_session, ensure_managed_season_fn=svc._ensure_managed_season_record,
            refresh_task_summary_fn=svc.refresh_task_summary, initial_source_snapshots=snapshots,
            record_snapshot_fn=svc._record_snapshot, find_latest_season_fn=svc._find_latest_season_record_by_path,
            verify_delays=delays, can_write=can_write)
        if summary["actions_executed"] and not summary["has_unverified_write"] and summary["scraped_files"]:
            old = report
            report = await svc.inspect_show_tree(**kwargs)
            after = inventory(report)
            bad = report.target_not_found or report.invalid_target_reason or report.fatal_read_error or report.coverage.get("uncovered_branches")
            if bad:
                summary["has_unverified_write"] = True
            elif changed(baseline, after, all_files=True):
                summary.update(has_unverified_write=True, unexpected_mutation=True)
            elif summary.get("extra") or after != inventory(old):
                report.coverage["uncovered_branches"].append({"relative_path": ".", "reason": "members_changed"})
                bad = True
            else:
                baseline = after
        notes.extend(summary["blocked_reasons"])
        if summary["scraped_files"]:
            notes.append(f"补齐并复验 {len(summary['scraped_files'])} 份配套")
    if not bad and not summary["has_unverified_write"] and writable and policy.auto_preserve_video:
        if not report.observed_directory_id or not report.observed_tmdb_id:
            notes.append("目录或作品身份未核实")
            summary["retry"] = True
        else:
            try:
                summary["retry"] = await advance(work, report, kwargs, notes, can_write)
            except Exception as exc:
                summary["retry"] = True
                notes.append(f"依赖暂不可用，等待复核 ({type(exc).__name__})")
    if restored:
        summary["restored"] = True
    if summary["unexpected_mutation"]:
        summary["blocked_reasons"].append("原件发生变化，请对照写前清单检查，不继续派发")
    open_items = [f for f in report.findings if f.finding_status in OPEN_FINDING_STATUSES]
    if open_items:
        notes.extend(dict.fromkeys(SHOW_TREE_PROBLEM_LABELS.get(f.problem_code, f.problem_code) for f in open_items))
    if bad:
        reasons = {"parent_unverified": "无法读取上级目录", "source_probe_incomplete": "单季初检未完成",
                   "directory_id_unverified": "目录身份不明", "directory_identity_unknown": "目录身份不明",
                   "object_identity_unknown": "文件或子目录缺少稳定 ID", "members_changed": "目录内容变化",
                   "season_read_failed": "季目录未读全"}
        notes.append("、".join(dict.fromkeys(reasons.get(x.get("reason"), "目录未完整覆盖")
                                              for x in report.coverage.get("uncovered_branches", [])))
                     or "目标异常或服务不可用，保留原件")
    if summary["has_unverified_write"]:
        notes.append("写入结果待复验，不重复派发")
    if summary["unexpected_mutation"]:
        notes.append("原件身份或内容变化，已冻结此剧并保存变更证据")
    if policy.is_read_only:
        notes.append("本次只检查")
    elif not writable and not bad:
        notes.append("暂停或写入条件不满足")
        summary["retry"] = True
    season_watch = any(d.status == "airing" for d in report.diagnoses.values())
    retry = bad or open_items or summary["has_unverified_write"] or season_watch or summary.get("retry")
    state = "alert" if summary["unexpected_mutation"] else "waiting" if retry else "done"
    if summary.get("retry") and not open_items and not report.coverage.get("uncovered_branches"):
        report.coverage.setdefault("uncovered_branches", []).append(
            {"relative_path": ".", "reason": "pending_verification"})
    delay = min(21600, 300 * 2**min(6, work.attempts)) if retry else 0
    async with async_session() as db:
        if state == "alert":
            event(db, work.id, "unexpected", json.dumps(inventory(report), ensure_ascii=False))
        if work.status == "alert":
            summary["has_unverified_write"] = True
            return report, summary
        await finish(db, work, state, " · ".join(notes) or "核查完成，全部视频保留", delay,
                     baseline if not bad and state != "alert" else None)
        await db.commit()
    return report, summary

async def advance(work, report, kwargs, notes, can_write):
    """对每一季独立重验。只有已确认的诊断才允许驱动补缺或归档。"""
    from app.services import open_issue_service as svc
    from app.services.automation_media import archive_preserving, fill, reconcile, pause_duplicate_subscriptions
    from app.services.show_tree_inspector import _entries_hash, _check_policy_path_allowed
    from app.core.source_cleanup_assets import checked_listing
    policy, cfg = kwargs["policy"], kwargs["settings"]
    if any(f.problem_code not in INDEPENDENT and f.scope_type in ("root", "container")
           for f in report.findings):
        return False
    retry = False
    for finding in report.findings:
        if finding.problem_code != "duplicate_episode_versions":
            continue
        names = finding.evidence.get("files") or []
        files = [it for it in report.inventories.get(finding.target_path, []) if it["name"] in names]
        if len(files) == len(names) and len(files) > 1 and all(it.get("id") for it in files):
            finding.evidence["retained"] = sorted(it["id"] for it in files)
            finding.evidence["detail"] = "同集多版均保留，不执行物理去重"
            finding.finding_status = "verified_resolved"
            notes.append(f"{finding.object_key} 保留 {len(files)} 版")
    for path, diag in report.diagnoses.items():
        old = kwargs["existing_source_records"].get(path)
        if work.origin != "cd2spect" and old is None:
            continue
        if ((old and frozen(old)) or not policy.allow_source_refresh or not await can_write()
                or str(diag.tmdb_id) != str(report.observed_tmdb_id) or (diag.conflict or {}).get("blocking")):
            continue
        if any(f.problem_code not in INDEPENDENT and f.season_number == diag.season_number for f in report.findings):
            notes.append(f"S{diag.season_number:02d} 需核对作品、播期或分段")
            continue
        current = checked_listing(await kwargs["cd2"].list_files(path, force_refresh=True), path)
        if _entries_hash(current) != _entries_hash(report.inventories[path]):
            report.coverage["uncovered_branches"].append({"relative_path": posixpath.basename(path),
                                                           "reason": "members_changed"})
            retry = True
            continue
        async with async_session() as db:
            latest = await svc._find_latest_season_record_by_path(db, season_path=path)
            if (svc._record_snapshot(latest) != svc._record_snapshot(old)
                    or latest and (frozen(latest) or latest.tmdb_id and str(latest.tmdb_id) != str(diag.tmdb_id))):
                notes.append("台账已改变，等待下次核对")
                retry = True
                continue
            if latest and await reconcile(db, latest, kwargs["cd2"], kwargs["mp"]):
                notes.append("已对账在途资源，等待复核")
                retry = True
                continue
            if diag.status == "review_needed" and diag.duplicate_episodes:
                diag = retain_versions(diag, current)
                if diag.status == "review_needed":
                    retry = True
                    notes.append("版本归属待核实，全部原件已保留")
            rec, tid = await svc._ensure_managed_season_record(
                db, show_path=report.show_path, season_path=path, tmdb_id=int(diag.tmdb_id),
                season_number=diag.season_number, status=diag.status, status_detail=diag.status_detail or "",
                total_episodes=diag.total_episodes, local_episode_count=diag.local_episode_count,
                recognized_episodes=list(diag.recognized_episodes or []), missing_episodes=list(diag.missing_episodes or []),
                duplicate_episodes=list(diag.duplicate_episodes or []), season_finished=bool(diag.season_finished),
                archive_target_path=diag.archive_target_path, evidence=diag.evidence or {},
                conflict=diag.conflict or {}, mapping=diag.mapping or {})
            await svc.refresh_task_summary(tid, db)
            await db.commit()
            if kwargs["mp"] and cfg.automation_preserve_subscriptions:
                try:
                    paused = await pause_duplicate_subscriptions(work, rec, kwargs["mp"], cfg, can_write)
                    if paused:
                        notes.append(f"已暂停 {paused} 份重复订阅")
                except Exception as exc:
                    notes.append(f"订阅状态待核实 ({type(exc).__name__})")
                    retry = True
            gaps = confirmed_gaps(diag)
            if gaps:
                notes.append(await fill(db, work, rec, gaps, cfg, can_write))
                retry = True
            elif diag.status in ("archive_ready", "period_ready") and diag.season_finished and rec.archive_target_path:
                if any(f.finding_status in OPEN_FINDING_STATUSES and f.season_number == diag.season_number
                       and f.problem_code not in ("missing_episode_nfo",) for f in report.findings):
                    notes.append("季内仍有未核实异常，暂不归档")
                    continue
                destination = posixpath.dirname(rec.archive_target_path)
                if not _check_policy_path_allowed(destination, "archive_root", policy)[0]:
                    notes.append("未授权关联归档库，保留源端")
                    continue
                verified, detail = await archive_preserving(work, rec, report, kwargs["cd2"], cfg, can_write)
                notes.append(detail)
                retry |= not verified
                if verified and not any(f.finding_status in OPEN_FINDING_STATUSES for f in report.findings):
                    await record_retention(db, rec, detail)
                    await svc.refresh_task_summary(tid, db)
                    await db.commit()
            elif diag.status == "already_archived":
                for f in report.findings:
                    if f.target_path == path and f.problem_code == "redundant_source_covered_by_archive":
                        f.finding_status = "verified_resolved"
                        f.evidence["detail"] = "归档已覆盖，源端视频全部保留"
                        notes.append(f.evidence["detail"])
                        if not any(other.finding_status in OPEN_FINDING_STATUSES for other in report.findings):
                            await record_retention(db, rec, f.evidence["detail"])
                            await svc.refresh_task_summary(tid, db)
                            await db.commit()
    return retry

async def record_retention(db, rec, reason):
    """核对后端身份及分流快照仍然有效，才能记录留源结果。"""
    expected = (rec.status, rec.updated_at, rec.evidence_json)
    await db.refresh(rec)
    if (rec.status, rec.updated_at, rec.evidence_json) != expected or frozen(rec):
        raise ValueError("stale_record")
    ev = json.loads(rec.evidence_json or "{}")
    ev["automation_retention"] = {"source_preserved": True, "detail": reason}
    rec.evidence_json = json.dumps(ev, ensure_ascii=False)
    rec.status, rec.status_detail = "verified_complete", reason
    await db.flush()


def retain_versions(diag, entries):
    """沿用复核引擎的内容等价、分段、剪辑与版本一致性判断，只记录主副版。"""
    from app.core.review_engine import generate_review_clean_plan
    if (not diag.total_episodes or not diag.season_finished or diag.missing_episodes
            or set(diag.recognized_episodes) != set(range(1, diag.total_episodes+1))
            or (diag.conflict or {}).get("blocking")):
        return diag
    plan = generate_review_clean_plan(entries, diag.season_number, diag.total_episodes)
    if not plan.get("can_clean") or not plan.get("to_keep") or not plan.get("to_delete"):
        return diag
    ev = dict(diag.evidence or {})
    ev["retained_versions"] = {
        "primary": [f["name"] for f in plan["to_keep"] if _is_show_tree_video(f["name"])],
        "also_kept": [f["name"] for f in plan["to_delete"] if _is_show_tree_video(f["name"])],
        "episodes": diag.duplicate_episodes,
    }
    ev["review_plan_preview"] = {"can_clean": False, "all_distinct_retained": True,
                                 "version_note": "已选主版，保留全部副版和独有配套"}
    return replace(diag, evidence=ev, status="archive_ready", duplicate_episodes=[],
                   status_detail="已齐全，保留全部视频版本")
