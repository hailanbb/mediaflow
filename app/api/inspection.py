"""初检引擎触发端点 — 驱动真实初检流程。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.task import Task
from app.schemas.common import StatusResponse
from app.services.task_service import execute_inspection

router = APIRouter()


@router.post("/{task_id}/run", response_model=StatusResponse)
async def run_inspection(task_id: str, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    """提交初检任务到后台执行。

    当前为同步执行（桩引擎很快），后续改为 BackgroundTask。
    """
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.status == "running":
        return StatusResponse(ok=False, message="任务正在执行中，请等待完成")

    try:
        result = await execute_inspection(task_id, db)
        return StatusResponse(
            ok=True,
            message=f"初检完成：{len(result.seasons)} 季已分析"
        )
    except Exception as e:
        return StatusResponse(ok=False, message=f"初检失败: {str(e)[:200]}")
