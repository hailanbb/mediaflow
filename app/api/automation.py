"""内部管理员智能处理看板。没有外部写入、任意目录输入或解除删片保护的入口。"""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services.automation_queue import Work, AutomationEvent, GLOBAL, event, now

router = APIRouter()


@router.get("")
async def overview(offset: int = 0, db: AsyncSession = Depends(get_db)):
    control = await db.get(Work, GLOBAL)
    rows = (await db.scalars(select(Work).where(Work.id != GLOBAL)
            .order_by(Work.updated.desc(), Work.id).offset(max(0, offset)).limit(51))).all()
    counts = await db.execute(select(Work.status, func.count()).where(Work.id != GLOBAL).group_by(Work.status))
    return {"mode": "auto_preserve_video", "paused": bool(control and control.paused),
            "counts": dict(counts.all()), "has_more": len(rows) > 50,
            "items": [dict(id=w.id, source="cd2spect" if w.origin == "cd2spect" else "手动初检",
                           path=w.show, status=w.status, reason=w.reason, paused=w.paused,
                           updated=w.updated, due=w.due, revision=w.revision) for w in rows[:50]]}


@router.post("/reinspect")
async def reinspect(record_ids: list[str], db: AsyncSession = Depends(get_db)):
    """只唤醒已有的本地任务，不接收路径，不把外部只读工单转为手动来源。"""
    from app.models.season import SeasonRecord
    from app.services.automation_queue import local_id, enqueue, frozen
    if not record_ids or len(record_ids) > 200:
        raise HTTPException(400, "请选择 1 至 200 条季记录")
    records = await db.scalars(select(SeasonRecord).where(SeasonRecord.id.in_(record_ids)))
    touched = set()
    for record in records:
        key = local_id(record.task_id, record.show_path)
        row = await db.get(Work, key)
        if (row and not frozen(record) and not row.paused and row.status in ("waiting", "done", "protected")
                and key not in touched):
            await enqueue(db, record.task_id, record.show_path, wake=True)
            touched.add(key)
    await db.commit()
    return {"ok": True, "scheduled": len(touched)}


@router.get("/{key}")
async def detail(key: str, db: AsyncSession = Depends(get_db)):
    import json
    row = await db.get(Work, key)
    if not row:
        raise HTTPException(404, "未找到智能任务")
    items = await db.scalars(select(AutomationEvent).where(AutomationEvent.work_id == key)
                             .order_by(AutomationEvent.id.desc()).limit(50))
    return {"inventory": json.loads(row.manifest),
            "events": [{"time": i.created, "type": i.event, "detail": i.detail} for i in items]}


@router.post("/{key}/{action}")
async def change(key: str, action: Literal["pause", "resume", "retry"], db: AsyncSession = Depends(get_db)):
    row = await db.get(Work, key)
    if key == GLOBAL and not row:
        row = Work(id=GLOBAL, origin="system", show="", status="control")
        db.add(row)
        await db.flush()
    if not row:
        raise HTTPException(404, "未找到智能任务")
    if (key == GLOBAL and action == "retry") or (row.status in ("alert", "stopped", "done") and action != "pause"):
        raise HTTPException(409, "原件变化或任务停止，请先核对实盘与原任务")
    if row.paused and action == "retry":
        raise HTTPException(409, "已暂停，需先恢复")
    row.paused = action == "pause"
    row.revision += 1
    row.updated = now()
    if key == GLOBAL and not row.paused:
        await db.execute(update(Work).where(Work.status.in_(("waiting", "protected")), Work.paused.is_(False))
                         .values(due=0))
    elif key != GLOBAL and not row.paused:
        row.status, row.due = "queued", 0
    event(db, key, action)
    await db.commit()
    return {"ok": True, "paused": row.paused}
