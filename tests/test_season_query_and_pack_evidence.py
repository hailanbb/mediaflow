"""作品季清单的 SQL 批次、分流与整季播期证据回归（隔离 SQLite 和模拟资源）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_data = tempfile.TemporaryDirectory(prefix="mf-season-query-")
os.environ["MF_DATA_DIR"] = _data.name

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import tasks
from app.core.inspector import _parse_mp_season_pack_torrents
from app.database import Base, get_db
from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.download_service import save_gap_fill_work_preference
from app.services.gap_fill_tracker import build_identity_key


def pack(title, *, tid=None, site="A", meta=None):
    return {
        "torrent_info": {"title": title, "site_name": site},
        "media_info": {"tmdb_id": tid} if tid else {},
        "meta_info": meta or {},
    }


class SeasonPackEvidenceTest(unittest.TestCase):
    def test_unbound_title_year_and_season_must_match(self):
        def parse(item):
            return _parse_mp_season_pack_torrents(
                [item], "目标作品", 123, 1, "2025", trusted_aliases=("Example Series",)
            )

        for reference in [
            pack("其他作品 S01 全12集"),
            pack("目标作品续集 S01 全12集"),
            pack("目标作品 2015 S01 全12集"),
            pack("目标作品 S02 全12集"),
            pack("目标作品 S01 全12集", tid=456),
            pack("目标作品 S01 全12集", meta={"season_list": [2]}),
            pack("目标作品 全12集"),
        ]:
            with self.subTest(reference=reference):
                self.assertIsNone(parse(reference))
        for reference in [
            pack("Example.Series.S01.2025 全12集"),
            pack("目标作品 第一季 全12集"),
            pack("官方英文名 S01 全12集", tid=123),
        ]:
            self.assertEqual(parse(reference)["count"], 12)

    def test_competing_totals_and_independent_sources(self):
        conflict = {}
        self.assertIsNone(_parse_mp_season_pack_torrents(
            [pack("目标作品 S01 全12集"), pack("目标作品 S01 全10集", site="B")],
            "目标作品", 123, 1, conflict=conflict,
        ))
        self.assertEqual([r["count"] for r in conflict["candidates"]], [10, 12])
        one = pack("目标作品 S01 Complete")
        self.assertIsNone(_parse_mp_season_pack_torrents([one, one], "目标作品", 123, 1, existing_total=12))
        other = pack("目标作品 S01 Complete", site="B")
        self.assertEqual(_parse_mp_season_pack_torrents(
            [one, other], "目标作品", 123, 1, existing_total=12
        )["count"], 12)


class SeasonListTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            db.add(Task(id="t", name="任务", media_type="tv", source_path="/src", status="completed"))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    def season(self, idx, status="download_needed"):
        name = f"作品{idx}"
        return SeasonRecord(
            id=f"r{idx}", task_id="t", show_name=name, show_path=f"/src/{name}",
            season_path=f"/src/{name}/Season 1", tmdb_id=str(100 + idx), season_number=1,
            status=status, total_episodes=2, season_finished=status != "airing",
            local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[2]",
            duplicate_episodes_json="[]", evidence_json="{}",
        )

    async def test_query_count_does_not_grow_per_season(self):
        selects = []
        def observe(conn, cursor, statement, parameters, context, many):
            if statement.startswith("SELECT"):
                selects.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", observe)
        previous = 0
        totals = []
        for size in (1, 25, 100):
            async with self.sessions() as db:
                db.add_all([self.season(i) for i in range(previous, size)])
                await db.commit()
            async with self.sessions() as db:
                selects.clear()
                records = await tasks.get_task_seasons("t", db=db)
                self.assertEqual(len(records), size)
                totals.append(len(selects))
            previous = size
        self.assertEqual(totals, [totals[0]] * 3)
        self.assertLessEqual(totals[0], 8)

    async def test_three_buckets_exclude_airing_and_keep_old_receipts(self):
        async with self.sessions() as db:
            todo, empty, queued, old, airing = [self.season(i) for i in range(5)]
            airing.status = "airing"
            airing.season_finished = False
            db.add_all([todo, empty, queued, old, airing])
            db.add(GapFillSeasonRun(
                task_id="t", season_path=empty.season_path, season_record_id=empty.id,
                season_number=1, show_name=empty.show_name,
                identity_key=build_identity_key(empty.show_name, empty.tmdb_id, 1),
                outcome_status="zero_hits", target_episodes_json="[2]",
            ))
            db.add(GapFillEpisode(
                task_id="previous", season_path=queued.season_path, season_record_id="prior-record",
                identity_key=build_identity_key(queued.show_name, queued.tmdb_id, 1),
                season_number=1, episode_number=2, state="queued", outcome_code="accepted",
            ))
            db.add(OperationLog(
                task_id="t", season_record_id="old-id", action="download_gap_fill", status="completed",
                detail_json=json.dumps({"show": old.show_name, "season": 1, "covered": [2]}),
            ))
            await save_gap_fill_work_preference(db, todo.tmdb_id, todo.show_name, "anime")
            await save_gap_fill_work_preference(db, todo.tmdb_id, todo.show_name, "non_anime", instance_key="other")
            views = {}
            for bucket in ("todo", "no_resource", "pushed_pending"):
                views[bucket] = await tasks.get_task_seasons("t", db=db, gap_view=bucket)
            self.assertEqual([r["id"] for r in views["todo"]], [todo.id])
            self.assertEqual((views["todo"][0]["gap_category"], views["todo"][0]["gap_category_source"]), ("anime", "manual"))
            self.assertEqual([r["id"] for r in views["no_resource"]], [empty.id])
            self.assertEqual({r["id"] for r in views["pushed_pending"]}, {queued.id, old.id})
            self.assertEqual(len(await tasks.get_task_seasons("t", db=db)), 5)

    async def test_invalid_bucket_returns_422_before_query(self):
        app = FastAPI()
        app.include_router(tasks.router, prefix="/tasks")
        async def override_session():
            async with self.sessions() as db:
                yield db
        app.dependency_overrides[get_db] = override_session
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/tasks/t/seasons", params={"gap_view": "missing"})
        self.assertEqual(response.status_code, 422)

    def test_unwritable_snapshot_reports_failure_without_losing_job_state(self):
        job = {"job_id": "jobabc", "status": "completed", "message": "完成"}
        with patch.object(tasks, "_reconcile_job_path", side_effect=OSError("模拟写入失败")):
            with self.assertLogs(tasks.log, level="ERROR"):
                tasks._persist_reconcile_job(job)
        self.assertFalse(job["snapshot_saved"])
        self.assertEqual(job["status"], "completed")


if __name__ == "__main__":
    unittest.main()
