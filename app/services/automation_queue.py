"""两个入口都持久记录。只消费可信任务 ID，不解析外部备注和命令。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import timezone
from contextlib import AsyncExitStack

from sqlalchemy import select, update, or_
from sqlalchemy.dialects.sqlite import insert

from app.config import get_settings
from app.database import async_session
from app.models.automation import AutomationWork as Work, AutomationEvent
from app.models.external_issue import ExternalDirectoryIssue as Issue
from app.models.season import SeasonRecord
from app.models.task import Task
from app.core.season_classifier import TERMINAL_STATUSES

log = logging.getLogger("mediaflow.automation")
GLOBAL = "automation"
READY = ("queued", "waiting", "running", "protected")


def now():
    return int(time.time())


def event(db, ident, kind, detail="", size=0):
    db.add(AutomationEvent(work_id=ident, event=kind, created=now(), detail=detail, size=size))


def local_id(task_id, show):
    return "mf_" + hashlib.sha256(f"{task_id}:{show}".encode()).hexdigest()[:32]


def frozen(rec):
    try:
        ev = json.loads(rec.evidence_json or "{}")
        return rec.status in TERMINAL_STATUSES or bool((ev.get("hold_for_task") or {}).get("active"))
    except (ValueError, AttributeError, TypeError):
        return True


async def enqueue(db, origin, show, *, issue_id=None, wake=False):
    key = issue_id or local_id(origin, show)
    if not show or show == "/":
        return
    stmt = insert(Work).values(id=key, origin=origin, show=show, updated=now(),
                               due=now()+900 if issue_id else 0)
    if wake:
        stmt = stmt.on_conflict_do_update(index_elements=["id"], set_={
            "status": "queued", "revision": Work.revision + 1, "due": 0, "updated": now(), "attempts": 0,
        }, where=Work.status != "alert")
    else:
        stmt = stmt.on_conflict_do_nothing()
    if (await db.execute(stmt)).rowcount:
        event(db, key, "wake" if wake else "accepted", origin)


async def disable_task(db, task_id):
    await db.execute(update(Work).where(Work.origin == task_id, Work.status != "alert").values(
        revision=Work.revision + 1, status="stopped", updated=now(), reason="本轮只检查或已停止"))


async def backfill():
    from app.services.open_issue_service import MANAGED_OPEN_TASK_NAME
    async with async_session() as db:
        for row in (await db.scalars(select(Issue).where(
                Issue.requested_scope == "show_tree", Issue.status == "pending_internal"))).all():
            await enqueue(db, "cd2spect", row.requested_show_path, issue_id=row.id)
        # 不把旧的开放 API 托管记录冒充用户主动初检。
        if not await db.scalar(select(AutomationEvent.id).where(AutomationEvent.event == "migration_2650")):
            await db.execute(insert(Work).values(id=GLOBAL, origin="system", show="", status="control", updated=now()).on_conflict_do_nothing())
            event(db, GLOBAL, "migration_2650")
            rows = (await db.scalars(select(SeasonRecord).join(Task).where(
                Task.status.in_(("completed", "partial")), Task.name != MANAGED_OPEN_TASK_NAME,
                SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES))))).all()
            for rec in rows:
                if not frozen(rec) and rec.show_path:
                    await enqueue(db, rec.task_id, rec.show_path)
        await db.commit()


async def allowed(work, check_policy=None):
    async with async_session() as db:
        row = await db.get(Work, work.id)
        control = await db.get(Work, GLOBAL)
        if (not row or row.revision != work.revision or row.paused or row.status in ("alert", "stopped")
                or (control and control.paused)):
            return False
        if await db.scalar(select(Work.id).where(Work.show == work.show, or_(Work.paused, Work.status == "alert"))):
            return False
        if work.origin != "cd2spect":
            task = await db.get(Task, work.origin)
            if not task or task.status not in ("completed", "partial"):
                return False
        all_records = (await db.scalars(select(SeasonRecord).where(SeasonRecord.show_path == work.show))).all()
        if await db.scalar(select(Task.id).join(SeasonRecord).where(SeasonRecord.show_path == work.show,
                               Task.status.in_(("running", "paused", "stopping")))):
            return False
        if any(r.status == "manually_handled" or (r.status not in TERMINAL_STATUSES and frozen(r))
               for r in all_records):
            return False
        if check_policy and not await check_policy(db):
            return False
        return True


async def finish(db, work, status, reason, delay=0, manifest=None):
    values = dict(status=status, reason=reason[:1600], updated=now(), due=now()+delay)
    if manifest is not None:
        values["manifest"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    res = await db.execute(update(Work).where(Work.id == work.id, Work.revision == work.revision)
                           .values(**values).execution_options(synchronize_session=False))
    if res.rowcount:
        event(db, work.id, status, reason[:1600])
        if manifest is not None and values["manifest"] != work.manifest:
            event(db, work.id, "inventory", values["manifest"])


async def claim():
    async with async_session() as db:
        t = now()
        key = select(Work.id).where(Work.status.in_(READY), Work.due <= t, Work.paused.is_(False)).order_by(
            Work.due, Work.updated, Work.id).limit(1).scalar_subquery()
        work = await db.scalar(update(Work).where(Work.id == key).values(
            status="running", updated=t, revision=Work.revision+1, attempts=Work.attempts+1,
            due=t+900).returning(Work))
        await db.commit()
        return work


async def manual(work):
    from app.api.archive import _acquire_show_locks, _release_show_locks
    from app.services import open_issue_service as issues
    from app.services.automation_flow import run_flow, local_policy
    settings = get_settings()
    show, zone = issues.validate_and_classify_sandbox_path(work.show)
    if zone != "source_root":
        raise ValueError("source_root")
    async with AsyncExitStack() as stack:
        locks = await _acquire_show_locks([show])
        stack.callback(_release_show_locks, locks)
        async with async_session() as db:
            records = (await db.scalars(select(SeasonRecord).where(
                SeasonRecord.task_id == work.origin, SeasonRecord.show_path == show))).all()
            records = {r.season_path: r for r in records if not frozen(r)}
            if not records:
                await finish(db, work, "stopped", "任务已停止、跳过或原始范围已变化")
                await db.commit()
                return
            from app.models.directory_group import DirectoryGroup
            groups = (await db.scalars(select(DirectoryGroup).where(DirectoryGroup.status == "pending_confirm"))).all()
        cd2 = issues.CloudDrive2Client()
        stack.push_async_callback(cd2.close)
        mp = tmdb = None
        if settings.mp_url and settings.mp_token:
            mp = issues.MoviePilotClient()
            stack.push_async_callback(mp.close)
        if settings.tmdb_api_key:
            tmdb = issues.TMDBClient()
            stack.push_async_callback(tmdb.close)
        ids = {int(r.tmdb_id) for r in records.values() if str(r.tmdb_id).isdigit()}
        if len(ids) > 1:
            raise ValueError("ambiguous_tmdb")
        async def can_write():
            return await allowed(work)
        await run_flow(work, can_write, (0, 2), show_path=show, storage_zone=zone,
                       caller_tmdb_id=next(iter(ids), None), expected_directory_id=None,
                       policy=local_policy(settings), cd2=cd2, mp=mp, tmdb=tmdb,
                       settings=settings, existing_source_records=records,
                       archive_linked_source_records={}, pending_dir_groups=groups)


async def run_one():
    work = await claim()
    if not work:
        return False
    try:
        if work.origin == "cd2spect":
            from app.services.open_issue_service import _process_show_tree_issue
            async with async_session() as db:
                issue = await db.get(Issue, work.id)
                if issue and issue.status in ("queued", "processing"):
                    if issue.worker_lease_until and issue.worker_lease_until.replace(tzinfo=timezone.utc).timestamp() > now():
                        await finish(db, work, "waiting", "等待工单执行租约结束", 300)
                        await db.commit()
                        return True
                elif not issue or issue.status != "pending_internal":
                    await finish(db, work, "done" if issue and issue.status == "resolved" else "stopped",
                                 "工单已结束或仍在初次核查")
                    await db.commit()
                    return True
            await _process_show_tree_issue(work.id, verify_delays=(0, 2))
        else:
            await manual(work)
    except Exception as exc:
        log.warning("任务 %s 等待复查 (%s)", work.id, type(exc).__name__)
        async with async_session() as db:
            await finish(db, work, "waiting", f"未完成核查，保留上次结果 ({type(exc).__name__})",
                         min(21600, 60 * 2**min(8, work.attempts)))
            await db.commit()
    return True


async def worker():
    started = False
    while True:
        try:
            if not started:
                await backfill()
                started = True
            busy = await run_one()
        except Exception:
            log.exception("智能处理调度等待恢复")
            busy = False
        await asyncio.sleep(0.15 if busy else 5)
