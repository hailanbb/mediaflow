"""v2.6.46 工单精确寻址、体检与内部处置回归。只用临时数据库与进程内模拟服务。"""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TMP = tempfile.TemporaryDirectory(prefix="mf-open-issues-")
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1", MF_DATA_DIR=_TMP.name, MF_SOURCE_ROOT="/src",
    MF_ARCHIVE_ROOT="/src/dst", MF_MP_URL="http://mp.invalid", MF_MP_TOKEN="offline",
    MF_AUTH_TOKEN="offline-admin", MF_TMDB_API_KEY="", MF_OPEN_API_KEYS="",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import select

from app.api.archive import (
    ShowRootCleanupExecuteRequest,
    _close_verified_archive_issues,
    execute_show_root_cleanup,
)
from app.core.inspector import InspectionResult, SeasonDiagnosis
from app.core.open_api_auth import OpenApiError, OpenApiKeyPrincipal
from app.database import async_session, engine, init_db
from app.main import app, file_handler, root_logger
from app.models.external_issue import ExternalDirectoryIssue
from app.models.season import SeasonRecord
from app.models.task import Task
from app.schemas.open_v1 import IssueCreateRequest
from app.services import open_issue_service as service

PRINCIPAL = OpenApiKeyPrincipal(key_id="local", key_sha256="", scopes=frozenset(["issue:submit"]))


def entries(path, *names):
    return [
        {"name": n.rstrip("/"), "path": path + "/" + n.rstrip("/"), "size": 200_000_000,
         "isDirectory": n.endswith("/")}
        for n in names
    ]


class OpenIssuesTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(init_db())

    async def asyncSetUp(self):
        self.tree = {}
        self.called = []
        self.cd = SimpleNamespace(close=AsyncMock(), list_files=self.list_files)
        self.mp = SimpleNamespace(close=AsyncMock(), scrape_media_path=AsyncMock(return_value={"success": True}))
        for cls, obj in (("CloudDrive2Client", self.cd), ("MoviePilotClient", self.mp)):
            mock = patch.object(service, cls, return_value=obj)
            mock.start()
            self.addCleanup(mock.stop)

    @classmethod
    def tearDownClass(cls):
        asyncio.run(engine.dispose())
        root_logger.removeHandler(file_handler)
        file_handler.close()
        _TMP.cleanup()

    async def asyncTearDown(self):
        for task in [*service._BATCH_RUNNERS, *service._ISSUE_BG_TASKS.values()]:
            await task
        await engine.dispose()

    async def list_files(self, path, force_refresh=False):
        self.called.append((path, force_refresh))
        if path not in self.tree:
            raise FileNotFoundError(path)
        return self.tree[path]

    async def submit(self, path, **extra):
        req = IssueCreateRequest(target={"season_path": path, **extra}, wait_seconds=10, notify_webhook=False)
        return await service.create_external_issue(req, PRINCIPAL)

    async def test_nested_roots_and_season_consistency(self):
        for p in ("/src", "/src/dst", "/src/dst/../other", "/src\\test/S01", "/src2/other"):
            with self.assertRaises(OpenApiError):
                await self.submit(p)
        with self.assertRaises(OpenApiError):
            await self.submit("/src/Foo/Season 1", season_number=2)
        self.assertFalse(self.called)
        code, out, _ = await self.submit("/src/dst/Missing/S00")
        self.assertEqual((code, out.status, out.target.season_number), (200, "rejected", 0))
        self.assertEqual(out.storage_zone, "archive_root")

    async def test_legacy_no_implicit_directory_scrape(self):
        path = "/src/dst/Scrape/Season 1"
        self.tree[path] = entries(path, "Show.S01E01.mkv", "season.nfo")
        code, out, headers = await self.submit(path)
        self.assertEqual(code, 202)
        self.assertEqual(headers["Location"], "/api/open/v1/issues/" + out.issue_id)
        self.assertEqual(out.status, "pending_internal")
        self.mp.scrape_media_path.assert_not_awaited()
        self.assertEqual(self.called.count((path, True)), 1)
        async with async_session() as db:
            self.assertIsNone(await db.scalar(select(SeasonRecord).where(SeasonRecord.season_path == path)))
            self.assertEqual(await service.resolve_linked_external_issues(db, season_paths=[path]), 0)
        await service._process_single_issue(out.issue_id)
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_archive_gap_and_show_scope_do_not_scrape(self):
        path = "/src/dst/Partial/S01"
        self.tree[path] = entries(path, "Show.S01E01.mkv", "Show.S01E03.mkv")
        code, out, _ = await self.submit(path)
        self.assertEqual((code, out.status), (202, "pending_internal"))
        show = "/src/dst/Several"
        self.tree[show] = entries(show, "Season 1/", "Season 2/")
        req = IssueCreateRequest(target={"show_path": show}, wait_seconds=10, notify_webhook=False)
        _, multiple, _ = await service.create_external_issue(req, PRINCIPAL)
        async with async_session() as db:
            for iid, problem in [(out.issue_id, "missing_aired_episodes"), (multiple.issue_id, "show_scope_review")]:
                row = await db.get(ExternalDirectoryIssue, iid)
                self.assertIn(problem, json.loads(row.detected_problems_json))
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_internal_decision_exact_id_replay_conflict_and_no_files(self):
        show = "/src/dst/Desk"
        path = show + "/Season 1"
        self.tree[path] = entries(path, "Wrong.S02E01.mkv")
        _, out, _ = await self.submit(path)
        initial = list(self.called)
        base = "/api/tasks/external-issues"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            self.assertIn((await client.get(base + "/pending")).status_code, {401, 403})
            client.headers["Authorization"] = "Bearer offline-admin"
            pending = await client.get(base + "/pending")
            self.assertEqual(pending.status_code, 200)
            item = next(i for i in pending.json()["items"] if i["issue_id"] == out.issue_id)
            self.assertIn("作品或季号存在冲突", item["diagnosis"])
            self.assertNotIn("api_key_id", item)
            url = base + "/" + out.issue_id + "/close"
            self.assertEqual((await client.post(url, json={"decision": "resolved", "summary": " "})).status_code, 400)
            reason = {"decision": "rejected", "summary": "已核实，无须处理 token=private"}
            self.assertEqual((await client.post(url, json=reason)).status_code, 200)
            self.assertEqual((await client.post(url, json=reason)).status_code, 409)
        self.assertEqual(self.called, initial)
        async with async_session() as db:
            row = await db.get(ExternalDirectoryIssue, out.issue_id)
            self.assertEqual((row.status, row.resolution_code), ("rejected", "REJECTED_INTERNAL"))
            self.assertNotIn("private", row.result_json)
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_source_exact_refresh_short_transactions(self):
        show = "/src/Fresh [tmdbid=302]"
        path = show + "/Season 1"
        self.tree[path] = entries(path, "Fresh.S01E01.mkv", "Fresh.S01E01.nfo", "season.nfo", "poster.jpg")
        diag = SeasonDiagnosis(
            "Fresh", show, 1, path, tmdb_id="302", local_episode_count=1, recognized_episodes=[1],
            total_episodes=1, season_finished=True, status="archive_ready",
        )

        async def inspect(**kw):
            self.assertFalse(kw["persist_metadata"])
            self.assertFalse(kw["sync_directory_groups"])
            self.assertEqual(kw["only_season_path"], path)
            self.assertIsNotNone((await kw["db"].execute(select(Task))).scalars().all())
            # 另一连接可正常写，不与远程核验持有同一事务。
            async with async_session() as db:
                db.add(Task(name="并发测试", source_path="/src/test"))
                await db.commit()
            return InspectionResult(task_id="test", source_path=path, seasons=[diag])

        with patch.object(service, "run_inspection", side_effect=inspect):
            code, out, _ = await self.submit(path)
            self.assertEqual((code, out.status, out.result.resolution_code), (200, "resolved", "AUTO_REFRESHED"))
            _, fresh, _ = await self.submit(path)
            self.assertEqual(fresh.result.resolution_code, "NO_ISSUE_FOUND")
        async with async_session() as db:
            rec = await db.scalar(select(SeasonRecord).where(SeasonRecord.season_path == path))
            self.assertEqual(rec.status, "archive_ready")
            self.assertEqual((await db.get(Task, rec.task_id)).name, service.MANAGED_OPEN_TASK_NAME)
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_workbench_change_during_probe_preserves_internal_result(self):
        path = "/src/Protected/Season 1"
        self.tree[path] = entries(path, "Show.S01E01.mkv", "season.nfo", "poster.jpg")
        async with async_session() as db:
            task = Task(name="保护", source_path="/src")
            db.add(task)
            await db.flush()
            rec = SeasonRecord(task_id=task.id, show_name="Protected", show_path="/src/Protected",
                               season_number=1, season_path=path, status="unknown", local_episode_count=1)
            db.add(rec)
            await db.commit()

        async def inspect(**kw):
            async with async_session() as db:
                latest = await db.get(SeasonRecord, rec.id)
                latest.status = "manually_handled"
                await db.commit()
            diag = SeasonDiagnosis("Protected", "/src/Protected", 1, path, total_episodes=1, status="archive_ready")
            return InspectionResult(task_id="test", source_path=path, seasons=[diag])

        with patch.object(service, "run_inspection", side_effect=inspect):
            code, out, _ = await self.submit(path)
            self.assertEqual((code, out.status), (202, "pending_internal"))
        async with async_session() as db:
            self.assertEqual((await db.get(SeasonRecord, rec.id)).status, "manually_handled")

    async def test_only_verified_shell_and_matching_problem_can_close(self):
        good, failed = "/src/Shell", "/src/Retained"
        async with async_session() as db:
            for iid, root, problem in [
                ("iss_shell", good, "empty_shell_directory"), ("iss_failed", failed, "empty_shell_directory"),
                ("iss_other", good, "duplicate_episode_versions"), ("iss_idle", good, "redundant_source_covered_by_archive"),
            ]:
                db.add(ExternalDirectoryIssue(
                    id=iid, status="pending_internal", storage_zone="source_root", show_path=root,
                    season_path=root + "/S01", detected_problems_json=json.dumps([problem]), notify_webhook=False,
                ))
            await db.commit()
            response = {"results": [
                {"source_show_path": good, "cleaned": True, "root_state": "root_cleaned"},
                {"source_show_path": failed, "cleaned": False, "root_state": "root_cleanup_pending"},
            ]}
            with patch("app.services.show_root_cleanup_service.execute_show_root_cleanup_plan", return_value=response):
                await execute_show_root_cleanup(ShowRootCleanupExecuteRequest(plan_id="p"), db)
            rec = SimpleNamespace(id="r", show_path=good, season_path=good + "/S01")
            await _close_verified_archive_issues(db, [
                {"season_record_id": "r", "outcome": "archived", "already_done": True},
                {"season_record_id": "r", "outcome": "archived_pending_cleanup"},
            ], [rec])
            for iid in ["iss_failed", "iss_other", "iss_idle"]:
                self.assertEqual((await db.get(ExternalDirectoryIssue, iid)).status, "pending_internal")
            self.assertEqual((await db.get(ExternalDirectoryIssue, "iss_shell")).status, "resolved")


if __name__ == "__main__":
    unittest.main()
