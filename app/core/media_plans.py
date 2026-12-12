"""归档和副本清理的短期确认计划，随任务保存在同一 SQLite 库。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete, update

from app.models.operation import OperationLog


def new_plan_id() -> str:
    return uuid4().hex


async def save_plans(db, kind: str, plans: list[tuple[str, str, dict]]) -> None:
    if not plans:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(delete(OperationLog).where(
        OperationLog.action == kind, OperationLog.status.in_(("previewed", "completed")), OperationLog.created_at < now - timedelta(minutes=30)
    ))
    for key, task_id, payload in plans:
        db.add(OperationLog(
            id=key, task_id=task_id, action=kind, status="previewed", created_at=now,
            detail_json=json.dumps(payload, ensure_ascii=False),
        ))


async def load_plan(db, key: str | None, kind: str) -> dict | None:
    if not key:
        return None
    row = await db.get(OperationLog, key)
    if row is None or row.action != kind or row.status != "previewed":
        return None
    if row.created_at < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=30):
        return None
    return json.loads(row.detail_json)

async def claim_cleanup(db, key: str, kind: str) -> bool:
    """仅用于整批消费的收尾计划，事务在 CD2 写入前结束。"""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=30)
    result = await db.execute(update(OperationLog).where(
        OperationLog.id == key, OperationLog.action == kind,
        OperationLog.status == "previewed", OperationLog.created_at >= cutoff,
    ).values(status="executing").execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount == 1
