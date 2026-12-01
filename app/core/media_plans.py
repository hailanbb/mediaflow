"""归档和副本清理的短期确认计划，随任务保存在同一 SQLite 库。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete

from app.models.operation import OperationLog


def new_plan_id() -> str:
    return uuid4().hex


async def save_plans(db, kind: str, plans: list[tuple[str, str, dict]]) -> None:
    if not plans:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(delete(OperationLog).where(
        OperationLog.action == kind, OperationLog.created_at < now - timedelta(minutes=30)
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
