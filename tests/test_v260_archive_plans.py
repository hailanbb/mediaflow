"""归档计划、连载保护、清理决策与冷启动回执的隔离回归。"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_temp = tempfile.TemporaryDirectory(prefix="mf-confirmed-plans-")
os.environ.update(MF_DATA_DIR=_temp.name, MF_SOURCE_ROOT="/src", MF_ARCHIVE_ROOT="/dst",
                  MF_MP_URL="", MF_MP_TOKEN="", MF_CD2_URL="", MF_CD2_TOKEN="")

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from app.api import archive
from app.database import Base
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from test_archiver import _FakeCD2
from test_v2551_review_closure import ImmediateDB


class ConfirmedPlanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine, expire_on_commit=False)
        self.db = ImmediateDB(self.session)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)
        self.session.add(Task(id="t", name="任务", source_path="/src", status="completed"))
        self.rec = SeasonRecord(id="r", task_id="t", tmdb_id="123", show_name="示例", show_path="/src/A",
            season_number=1, season_path="/src/A/Season 1", archive_target_path="/dst/A/Season 1",
            status="archive_ready", total_episodes=1, season_finished=True, recognized_episodes_json="[1]",
            local_episode_count=1, duplicate_episodes_json="[]", missing_episodes_json="[]")
        self.session.add(self.rec)
        self.session.commit()
        self.src = self.rec.season_path
        self.disk = _FakeCD2({
            "/src/A": [{"path": self.src, "name": "Season 1", "isDirectory": True, "id": "season"}],
            self.src: [self.file("A.S01E01.1080p.mkv", "video")], "/dst": [],
        })
        self.disk.mkdir = AsyncMock(wraps=self.disk.mkdir)
        self.cd2_patch = patch.object(archive, "CloudDrive2Client", return_value=self.disk)
        self.cd2_patch.start()
        self.addCleanup(self.cd2_patch.stop)

    def file(self, name, ident, size=100):
        return {"path": self.src + "/" + name, "name": name, "size": size, "id": ident, "isDirectory": False}

    async def test_archive_rejects_stale_mode_identity_and_unselected_record_before_writes(self):
        preview = await archive.preview_archive(archive.ArchivePreviewRequest(season_record_ids=["r"]), self.db)
        self.assertTrue(preview["ok"], preview)
        for ids, token, force in [(["r"], "", False), (["new"], preview["plan_id"], False), (["r"], preview["plan_id"], True)]:
            res = await archive.execute_archive(archive._ArchiveRequest(season_record_ids=ids, plan_id=token, force_archive=force), self.db)
            self.assertFalse(res.ok)
        self.disk.entries[self.src][0]["id"] = "replacement"
        res = await archive.execute_archive(archive._ArchiveRequest(season_record_ids=["r"], plan_id=preview["plan_id"]), self.db)
        self.assertFalse(res.ok)
        self.assertIn("已变化", res.message)
        self.disk.mkdir.assert_not_awaited()
        self.assertFalse(self.disk.move_calls or self.disk.delete_calls)

    async def test_airing_blocks_force_and_extras(self):
        self.rec.status = "airing"
        self.rec.season_finished = False
        self.session.commit()
        preview = await archive.preview_archive(archive.ArchivePreviewRequest(season_record_ids=["r"], force_archive=True), self.db)
        self.assertFalse(preview["items"][0]["can_force_archive"])
        self.assertFalse(preview["ok"])
        with self.assertRaises(HTTPException) as err:
            await archive.normalize_season_emby_extras(archive.NormalizeSeasonExtrasRequest(season_record_id="r"), self.db)
        self.assertEqual(err.exception.status_code, 409)
        self.disk.mkdir.assert_not_awaited()
        self.assertFalse(self.disk.move_calls or self.disk.delete_calls)

    async def test_clean_plan_preserves_confirmed_keep_and_delete_sets(self):
        self.rec.status = "review_needed"
        self.rec.duplicate_episodes_json = "[1]"
        self.session.commit()
        self.disk.entries[self.src].append(self.file("A.S01E01.720p.mkv", "low", 75))
        req = archive._ArchiveRequest(season_record_ids=["r"])
        prev = (await archive.clean_duplicates_preview(req, self.db)).previews[0]
        self.assertTrue(prev.can_clean, prev)
        confirmed = await archive.media_plans.load_plan(self.db, prev.plan_id, "clean_preview")
        confirmed.pop("rules_version")
        with patch.object(archive.media_plans, "load_plan", return_value=confirmed):
            blocked = await archive.clean_duplicates(req.model_copy(update={"plan_id": prev.plan_id}), self.db)
        self.assertEqual(blocked.outcome, "skipped")
        self.assertFalse(self.disk.delete_calls)
        self.assertFalse((await archive.clean_duplicates(req, self.db)).ok)
        self.disk.entries[self.src].append(self.file("A.S01E01.2160p.mkv", "high", 200))
        res = await archive.clean_duplicates(req.model_copy(update={"plan_id": prev.plan_id}), self.db)
        self.assertFalse(res.ok)
        self.assertFalse(self.disk.delete_calls)

    async def test_last_batch_uses_time_and_complete_receipts(self):
        self.session.add(OperationLog(id="f"*32, task_id="t", action="archive", status="completed",
            created_at=datetime(2026, 12, 1), detail_json=json.dumps({"batch_id":"older"})))
        for i in range(61):
            self.session.add(OperationLog(id=f"{i:032x}", task_id="t", season_record_id=f"rec-{i}",
                action="archive", status="completed", created_at=datetime(2026, 12, 2),
                detail_json=json.dumps({"batch_id":"latest"})))
        self.session.commit()
        result = await archive.get_last_archive_batch("t", self.db)
        self.assertEqual(result["batch_id"], "latest")
        self.assertEqual(len(result["results"]), 61)

    async def test_batch_context_query_count(self):
        rows = [self.rec]
        for i in range(2, 26):
            row = SeasonRecord(id=f"r{i}", task_id="t", tmdb_id=str(i), season_number=1,
                show_name=f"作品{i}", show_path=f"/src/{i}", season_path=f"/src/{i}/Season 1",
                status="archive_ready", season_finished=True, total_episodes=1, local_episode_count=1,
                recognized_episodes_json="[1]")
            self.session.add(row)
            rows.append(row)
        self.session.commit()
        statements = []
        event.listen(self.engine, "before_cursor_execute", lambda c, cu, s, *a: statements.append(s))
        for sample in (rows[:1], rows):
            statements.clear()
            contexts = await archive._batch_work_contexts(self.db, sample)
            self.assertEqual(contexts["r"]["main_category"], "archive")
            self.assertEqual(len(statements), 2)


if __name__ == "__main__":
    unittest.main()
