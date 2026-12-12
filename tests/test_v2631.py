"""v2.6.31 跨模块回归。只操作内存库、模拟网盘和临时目录。"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
import test_directory_ledger_audit_upgrade as ledger_test
import test_transfer_repair_resolved_auto_scrape_and_cleanup as repair_test
import test_pt_signin_health as pt_test
from app.api import inspection, moviepilot
from app.clients.moviepilot import checked_transfer_queue
from app.core import media_plans
from app.models.task import Task
from app.models.season import SeasonRecord
from app.models.transfer_repair import DismissedRepairHistory
from app.services import directory_ledger_service as ledger
from app.services import gap_fill_tracker as tracker
from app.services import subscription_service as sub
from app.services import subscription_governance_service as governance
from app.services import transfer_repair_service as repair
from app.services.pt_signin_service import evaluate_autosignin_pt_health
from scripts import recovery

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "/115/Library_incs/nas/电视剧"
SHOW = SCOPE + "/样例 [tmdbid=28]"


class Regression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        os.environ.update(MF_SOURCE_ROOT="/115/Library_incs/nas", MF_ARCHIVE_ROOT="/115/Library_incs/nas.finish")
        ledger.get_settings.cache_clear()
        self.fixture = ledger_test.TestDirectoryLedgerAuditUpgrade()
        await self.fixture.asyncSetUp()
        self.db = self.fixture.Session()
        self.disk = ledger_test.FakeCD2Tree()

    async def asyncTearDown(self):
        await self.db.close()
        await self.fixture.asyncTearDown()

    async def test_season_zero_and_unknown_never_delete_one(self):
        path = SHOW + "/Season 1"
        self.disk.add_file(path + "/Demo.S01E01.mkv")
        snap = {"tv_by_key": {"28:1": {"paths": [path]}}, "tv_scanned_ok": True}
        for number in (0, "0", None, "", "未知", False):
            entry = dict(name="样例", tmdbid=28, season=number, type="tv")
            result = await sub.cleanup_subscription_source_season(
                self.db, self.disk, entry, cd2_snapshot=snap, persist_cd2_snapshot=False)
            self.assertNotEqual(result["status"], "cleaned")
        self.assertEqual(self.disk.delete_calls, [])
        self.assertEqual(sub.identity({"season": 0})[1], 0)
        self.assertEqual(sub.identity({"season": 1})[1], 1)

    async def test_nested_queue_and_title(self):
        queue = [{"media": {"title": "样例", "tmdb_id": 28}, "season": 1,
                  "tasks": [{"state": "running", "download_hash": "abc"}]}]
        with self.assertRaisesRegex(sub.HTTPException, "整理"):
            await sub.check_queues(None, dict(name="样例", tmdbid=28, season=1), prefetched_queues=([], queue))
        await sub.check_queues(None, dict(name="样例", tmdbid=28, season=0), prefetched_queues=([], queue))
        row = tracker.GapFillEpisode(torrent_hash="abc")
        self.assertTrue(tracker._match_torrent_in_items(row, checked_transfer_queue(queue)))
        with self.assertRaises(ValueError):
            checked_transfer_queue([{"tasks": None}])
        for title, eps in [("Demo.S01.2026.1080p", []), ("Demo.S01E02.1080p", []),
                           ("Demo.S01E03-E04.2160p", [3, 4]), ("Demo - 03 [WebRip]", [3])]:
            self.assertEqual(governance._extract_payload_covered_episodes(
                {"torrent_info": {"title": title}}, 0, {"missing_episodes": [3, 4]}), eps)

    async def test_partial_mp_state(self):
        mp = AsyncMock()
        mp.update_subscription_status.side_effect = [{"success": True}, TimeoutError(), {"success": False}]
        mp.list_subscriptions.return_value = []
        with (patch.object(moviepilot, "MoviePilotClient", return_value=mp),
              patch.object(moviepilot, "_check_mp_configured"),
              patch.object(governance, "mutate_unified_snapshot_on_state_change", new_callable=AsyncMock) as update):
            res = await moviepilot.batch_update_subscription_status(
                moviepilot.BatchUpdateStatusRequest(sub_ids=[1, 2, 3], state="S"), self.db)
            self.assertFalse(res.ok)
            update.assert_awaited_once_with(self.db, [1], "S")

    async def test_no_resume_without_worker(self):
        task = Task(id="test", name="test", source_path=SCOPE, status="completed")
        self.db.add(task)
        await self.db.commit()
        self.assertFalse((await inspection.resume_inspection("test", self.db)).ok)
        self.assertEqual(task.status, "completed")

    async def test_scope_pending_and_summary(self):
        for category in ("A_B", "AXB"):
            await ledger_test.record_directory_cleanup_audit(self.db, source_scope_root="/src/"+category,
                source_show_path="/src/"+category+"/demo", root_state="root_cleaned")
        await self.db.commit()
        self.assertEqual((await ledger.clear_completed_cleanup_audits(self.db, scope_root="/src/A_B"))["deleted_count"], 1)
        for i in range(201):
            row = await ledger_test.record_directory_cleanup_audit(self.db, source_show_path=f"/tv/{i}",
                root_state="root_cleaned" if i else "root_cleanup_pending")
            if not i:
                row.updated_at = datetime(2020, 1, 1)
        await self.db.commit()
        summary = await ledger.query_directory_ledger_and_audits(self.db, summary_only=True)
        self.assertEqual(summary["pending_root_audit_count"], 1)
        self.assertNotIn("items", summary)
        page = await ledger.query_directory_ledger_and_audits(self.db, scope_root="/tv")
        self.assertEqual(page["audit_total"], 201)
        self.assertEqual(page["audits"][0]["root_state"], "root_cleanup_pending")
        page2 = await ledger.query_directory_ledger_and_audits(self.db, scope_root="/tv", audit_offset=200)
        self.assertEqual(len(page2["audits"]), 1)

    async def test_timeout_preserves_old_data(self):
        await ledger.sync_source_directory_ledger(self.db, scope_root=SCOPE,
            ledger_payload={"items": [{"path": SHOW, "ledger_status": "managed"}]})
        await self.db.commit()
        self.disk.list_files = AsyncMock(side_effect=TimeoutError())
        result = await ledger.refresh_all_known_directory_ledgers(self.db, cd2_client=self.disk)
        self.disk.list_files.assert_awaited_once_with(SCOPE, force_refresh=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["refreshed_scopes"][0]["root_read_failed"])
        self.assertEqual(result["counts"]["top_level_dir_count"], 1)

    async def test_empty_selection_drift_and_claim(self):
        self.disk.mkdirs(SHOW)
        plan = await ledger.build_empty_shell_cleanup_preview(self.db, paths=[SHOW], cd2_client=self.disk)
        async def execute(selection):
            return await ledger.execute_empty_shell_cleanup_plan(
                self.db, plan_id=plan["plan_id"], selected_paths=selection, cd2_client=self.disk)
        self.assertFalse((await execute([]))["ok"])
        self.disk.add_file(SHOW + "/poster.jpg")
        self.assertFalse((await execute([SHOW]))["ok"])
        self.assertFalse((await execute([SHOW]))["ok"])
        self.assertEqual(self.disk.delete_calls, [])
        plan = await ledger.build_empty_shell_cleanup_preview(self.db, paths=[SHOW], cd2_client=self.disk)
        self.assertTrue(await media_plans.claim_cleanup(self.db, plan["plan_id"], "empty_shell_cleanup"))
        async with self.fixture.Session() as other:
            self.assertFalse(await media_plans.claim_cleanup(other, plan["plan_id"], "empty_shell_cleanup"))

    async def test_episode_age_and_unknown_queue(self):
        r = SeasonRecord(id="r", task_id="t", show_name="Demo", show_path=SHOW,
            season_path=SHOW+"/Season 1", archive_target_path="/dst/Demo/Season 1",
            tmdb_id="2001", season_number=1, total_episodes=5, local_episode_count=3,
            recognized_episodes_json="[1,2,3]", missing_episodes_json="[4,5]",
            status="download_needed", season_finished=True)
        self.db.add_all([Task(id="t", name="demo", source_path=SCOPE, status="completed"), r])
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=210)
        rows = [tracker.GapFillEpisode(task_id="t", season_record_id="r", season_number=1, season_path=r.season_path,
            episode_number=n, identity_key=tracker.build_identity_key("Demo","2001",1,None),
            state=state, created_at=old, updated_at=old) for n,state in [(4,"transfer_pending"),(5,"submitted_unverified")]]
        self.db.add_all(rows)
        await self.db.commit()
        mp = AsyncMock()
        mp.get_transfer_queue.side_effect = TimeoutError()
        mp.get_active_downloads.return_value = mp.get_download_history.return_value = mp.get_transfer_history.return_value = []
        self.disk.list_files = AsyncMock(return_value=[])
        for i in range(4):
            if i == 2:
                mp.get_transfer_queue.side_effect = None
                mp.get_transfer_queue.return_value = []
            result = await tracker.reconcile_gap_fill_records("t", self.db, mp_client=mp, cd2_client=self.disk)
            self.assertEqual(result["released_to_todo"], int(i == 3))
            if i < 2:
                self.assertTrue(result["warnings"])
        self.assertEqual(rows[1].submitted_at, old)
        self.assertEqual(rows[1].state, "submitted_unverified")

    async def test_retry_after_thirty_and_dismissal(self):
        baseline = await repair_test.TestResolvedAutoScrapeAndCleanup()._seed_baseline(self.db)
        for i in range(31):
            row = repair_test.TransferRepairItem(id=str(i), source_path=f"/src/{i}.mkv", src_storage="local",
                target_storage="local", target_path=f"/video/demo{i}/Season 1/demo.S01E01.mkv",
                latest_history_id=2030+i, title="demo", media_type="tv", season_number=1,
                status="resolved", resolution_code="repaired",
                resolved_at=datetime.now(timezone.utc)-timedelta(minutes=i),
                verification_json=json.dumps({"auto_scrape_status":"completed" if i<30 else "failed",
                                              "auto_scrape_attempts":1}))
            self.db.add(row)
        await self.db.commit()
        self.assertEqual((await repair.run_transfer_repair_tick(self.db, repair_test.FakeMPForResolvedAutoScrape()))["auto_scraped"], 1)
        row.mp_history_ids_json = json.dumps(list(range(2001,4003)))
        await self.db.commit()
        await repair.delete_repair_items_batch(self.db, item_ids=["30"], scope="resolved_selected")
        self.assertIsNotNone(await self.db.get(DismissedRepairHistory, (baseline.mp_origin, 2001)))

    def test_signin_calendar(self):
        with patch("app.services.pt_signin_service._site_now", return_value=datetime(2027,1,1,16)):
            for dates, enabled, status in [(["1/1","12/31","12/30"], True, "all_green"),
                                           (["1/1","12/30","12/29"], True, "has_red"),
                                           (["1/1"]*3, True, "has_red"),
                                           (["1/1","12/31","12/30"], False, "plugin_disabled")]:
                data = {"page":[pt_test._make_section("签到状态", dates, [
                    pt_test._make_row("样例","success","成功",[("success","成功")]*3)])]}
                result = evaluate_autosignin_pt_health({"enabled":enabled, "sign_sites":[1]},
                    data, [{"id":1,"name":"样例","public":False}])
                self.assertEqual(result["status"], status)

    def test_backup_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            data = root / "原始数据"
            data.mkdir()
            db = sqlite3.connect(data / "mediaflow.db")
            db.executescript("CREATE TABLE tasks(name TEXT); CREATE TABLE season_records(id INTEGER); INSERT INTO tasks VALUES('测试');")
            db.close()
            (data / "记录.json").write_text("{}", encoding="utf-8")
            recovery.backup(data, root / "快照", ROOT)
            recovery.restore(root / "快照", root / "恢复", ROOT)
            with self.assertRaises(ValueError):
                recovery.restore(root / "快照", data, ROOT)
            (root / "快照/data/记录.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                recovery.verify(root / "快照")


if __name__ == "__main__":
    unittest.main()
