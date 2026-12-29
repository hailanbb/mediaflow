"""初检引擎触发端点 — 驱动真实初检流程、多子任务并发加速与实时生命周期控制。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.task import Task
from app.schemas.common import StatusResponse
from app.services.task_service import (
    TASK_PROGRESS,
    TASK_CANCELLED,
    execute_inspection,
    get_task_progress,
    pause_task,
    resume_task,
    start_background_inspection,
    stop_task,
)

from app.core.runtime_locks import TASK_CONFIG_CRITICAL_LOCK

router = APIRouter()
_RUN_TASK_LOCK = TASK_CONFIG_CRITICAL_LOCK


@router.post("/{task_id}/run", response_model=StatusResponse)
async def run_inspection(task_id: str, db: AsyncSession = Depends(get_db), inspect_only: bool = False) -> StatusResponse:
    """提交初检任务到后台执行（多子任务并发加速，实时反馈进度）。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    from app.services.task_service import TASK_RUNNING_WORKERS
    async with _RUN_TASK_LOCK:
        await db.refresh(task)
        existing_worker = TASK_RUNNING_WORKERS.get(task_id)
        if existing_worker and not existing_worker.done():
            if task.status == "paused":
                return StatusResponse(ok=False, message="任务已处于暂停状态，请点击【恢复】继续执行或【停止】终止")
            if task.status == "stopping":
                return StatusResponse(ok=False, message="任务正在停止并保存进度，请等待保存完成")
            return StatusResponse(ok=False, message="任务正在后台执行中，请勿重复拉起")

        prog = get_task_progress(task_id)
        if task.status in ("running", "stopping") or prog.get("status") in ("running", "stopping"):
            return StatusResponse(ok=False, message="任务正在执行或保存中，请等待完成")

        from app.services.automation_queue import disable_task
        await disable_task(db, task_id)
        task.status = "running"
        await db.commit()
        TASK_CANCELLED.discard(task_id)
        # 1. 立即重置内存中的进度状态为初始 running
        TASK_PROGRESS[task_id] = {
            "task_id": task_id,
            "status": "running",
            "current": 0,
            "total": 0,
            "current_show": "",
            "percent": 1,
            "message": "正在初始化初检引擎，准备并发探测目录与剧集...",
            "error": None,
        }

        TASK_RUNNING_WORKERS[task_id] = asyncio.create_task(start_background_inspection(task_id, inspect_only=True) if inspect_only else start_background_inspection(task_id))
    return StatusResponse(
        ok=True,
        message="初检任务已在后台启动，多协程并发加速分析中..."
    )


async def _change_inspection(task_id: str, db: AsyncSession, action: str) -> StatusResponse:
    from app.services.task_service import TASK_RUNNING_WORKERS
    async with _RUN_TASK_LOCK:
        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if action == "stop":
            return await _stop_inspection(task_id, task, db)
        worker = TASK_RUNNING_WORKERS.get(task_id)
        if not worker or worker.done():
            if task.status in ("running", "paused", "stopping"):
                task.status = "stopped"
                await db.commit()
            TASK_PROGRESS.pop(task_id, None)
            return StatusResponse(ok=False, message="没有可操作的初检任务，请重新初检")
        expected, target = ("running", "paused") if action == "pause" else ("paused", "running")
        if task.status != expected or task_id in TASK_CANCELLED:
            return StatusResponse(ok=False, message="任务状态已变化，请刷新")
        task.status = target
        await db.commit()
        if worker.done():
            await db.refresh(task)
            if task.status == target:
                task.status = "stopped"
                await db.commit()
            return StatusResponse(ok=False, message="初检已结束，请刷新")
        if action == "pause":
            await pause_task(task_id)
            return StatusResponse(ok=True, message="初检任务已暂停")
        await resume_task(task_id)
        return StatusResponse(ok=True, message="初检任务已恢复执行")


@router.post("/{task_id}/pause", response_model=StatusResponse)
async def pause_inspection(task_id: str, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    return await _change_inspection(task_id, db, "pause")


@router.post("/{task_id}/resume", response_model=StatusResponse)
async def resume_inspection(task_id: str, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    return await _change_inspection(task_id, db, "resume")


@router.post("/{task_id}/stop", response_model=StatusResponse)
async def stop_inspection(task_id: str, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    return await _change_inspection(task_id, db, "stop")


async def _stop_inspection(task_id, task, db):
    from app.services.task_service import TASK_RUNNING_WORKERS, TASK_PROGRESS, TASK_CANCELLED
    worker = TASK_RUNNING_WORKERS.get(task_id)
    # 若无活跃协程 worker，直接将持久化状态更新为 stopped，防止孤儿任务卡在 running
    if not worker or worker.done():
        if task.status in ("running", "paused", "stopping"):
            task.status = "stopped"
            await db.commit()
            await db.refresh(task)
        TASK_CANCELLED.discard(task_id)
        if task_id in TASK_PROGRESS:
            TASK_PROGRESS[task_id]["status"] = "stopped"
            TASK_PROGRESS[task_id]["message"] = "初检已手动停止"
        return StatusResponse(ok=True, message="初检任务已结束并保存")

    # 存在活跃扫描 worker 时下发停止事件
    await stop_task(task_id)
    return StatusResponse(ok=True, message="已收到停止请求，正在结束扫描")


@router.get("/{task_id}/progress")
async def get_inspection_progress(task_id: str) -> dict:
    """获取指定任务的实时初检进度状态。"""
    return get_task_progress(task_id)
