"""任务服务 — 编排初检任务的生命周期。

职责：
- 创建/查询/删除任务
- 驱动初检引擎
- 将初检结果写入 SeasonRecord
- 更新任务状态和汇总统计
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task
from app.models.season import SeasonRecord
from app.core.inspector import InspectionResult, SeasonDiagnosis, run_inspection


async def execute_inspection(task_id: str, db: AsyncSession) -> InspectionResult:
    """执行指定任务的初检流程。

    流程：
    1. 从数据库获取任务
    2. 将任务状态设为 running
    3. 调用初检引擎
    4. 将诊断结果写入 SeasonRecord
    5. 更新任务汇总和状态

    Args:
        task_id: 任务 ID
        db: 数据库会话

    Returns:
        InspectionResult
    """
    # 1. 获取任务
    task = await db.get(Task, task_id)
    if not task:
        raise ValueError(f"任务 {task_id} 不存在")

    # 2. 标记为执行中
    task.status = "running"  # type: ignore[assignment]
    await db.commit()

    try:
        # 3. 调用初检引擎 — 注入真实客户端
        from app.clients.clouddrive2 import CloudDrive2Client
        from app.clients.moviepilot import MoviePilotClient
        from app.config import get_settings

        settings = get_settings()
        cd2 = CloudDrive2Client()
        mp = MoviePilotClient()
        try:
            result = await run_inspection(
                task_id=task_id,
                source_path=task.source_path,
                cd2_client=cd2,
                mp_client=mp,
                archive_root=settings.archive_root,
            )
        finally:
            await cd2.close()
            await mp.close()

        # 4. 清除旧记录，写入新结果
        old_records = await db.execute(
            select(SeasonRecord).where(SeasonRecord.task_id == task_id)
        )
        for old in old_records.scalars().all():
            await db.delete(old)

        for diag in result.seasons:
            record = SeasonRecord(
                task_id=task_id,
                show_name=diag.show_name,
                show_path=diag.show_path,
                tmdb_id=diag.tmdb_id,
                season_number=diag.season_number,
                season_path=diag.season_path,
                total_episodes=diag.total_episodes,
                local_episode_count=diag.local_episode_count,
                recognized_episodes_json=json.dumps(diag.recognized_episodes),
                missing_episodes_json=json.dumps(diag.missing_episodes),
                duplicate_episodes_json=json.dumps(diag.duplicate_episodes),
                status=diag.status,
                status_detail=diag.status_detail,
                archive_target_path=diag.archive_target_path,
                season_finished=diag.season_finished,
            )
            db.add(record)

        # 5. 更新任务汇总
        task.status = "completed"  # type: ignore[assignment]
        task.summary_json = json.dumps({  # type: ignore[assignment]
            "archive_ready": result.archive_ready_count,
            "review_needed": result.review_needed_count,
            "download_needed": result.download_needed_count,
            "airing": result.airing_count,
            "total_seasons": len(result.seasons),
        })
        await db.commit()

        return result

    except Exception as exc:
        task.status = "failed"  # type: ignore[assignment]
        await db.commit()
        raise


async def get_task_seasons(
    task_id: str, status: str | None, db: AsyncSession
) -> list[SeasonRecord]:
    """获取任务关联的剧季记录，可按状态过滤。

    Args:
        task_id: 任务 ID
        status: 可选状态过滤（archive_ready / review_needed / download_needed / airing）
        db: 数据库会话

    Returns:
        SeasonRecord 列表
    """
    stmt = select(SeasonRecord).where(SeasonRecord.task_id == task_id)
    if status:
        stmt = stmt.where(SeasonRecord.status == status)
    stmt = stmt.order_by(SeasonRecord.show_name, SeasonRecord.season_number)
    result = await db.execute(stmt)
    return list(result.scalars().all())
