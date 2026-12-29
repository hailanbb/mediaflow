"""v2.6.50 实际路由、临时媒体树、在途恢复与保护契约。"""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import test_v2647_show_tree_issues as fixture

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.moviepilot import MoviePilotClient
from app.core.inspector import SeasonDiagnosis, InspectionResult
from app.core.open_api_auth import OpenIssuePolicy
from app.core.video_guard import VideoProtected, move_no_replace
from app.models.task import Task
from app.services import automation_queue as queue
from app.services.automation_flow import confirmed_gaps
from app.services.automation_media import copy_verified, mount_path
from app.services.show_tree_inspector import compare_assets, _video_and_sidecar_snapshot
from app.services.open_issue_service import _merge_restrictive_policy
from app.database import async_session

entries = fixture._mk_entries
admin = fixture.ADMIN_HDR


class AutomationTests(IsolatedAsyncioTestCase):
    setUpClass = fixture.ShowTreeIssuesTests.setUpClass
    tearDownClass = fixture.ShowTreeIssuesTests.tearDownClass
    asyncSetUp = fixture.ShowTreeIssuesTests.asyncSetUp
    _list_files = fixture.ShowTreeIssuesTests._list_files
    _configure_keys = fixture.ShowTreeIssuesTests._configure_keys
    _configure_default_keys = fixture.ShowTreeIssuesTests._configure_default_keys

    def prepare(self, number, zone="arc"):
        base = f"/{zone}/TV"
        name = f"Demo (2025) [tmdbid={number}]"
        show = base + "/" + name
        self.tree[base] = entries(base, name + "/")
        self.tree[show] = entries(show, "Season 1/", "tvshow.nfo", "poster.jpg")
        path = show + "/Season 1"
        self.tree[path] = entries(path, "Demo.S01E01.mkv", "Demo.S01E01.nfo")
        self._configure_default_keys(extra_keys=[fixture._key_cfg("managed", ["issue:submit"], issue_policy={
            "mode": "show_tree_compat", "allowed_prefixes": [base], "auto_preserve_video": True,
            "allow_archive_scrape": True, "allow_source_refresh": True,
            "allow_root_nfo_scrape": True, "allow_root_poster_scrape": True,
            "allow_episode_nfo_scrape": True, "mp_path_mapping_verified": True,
            "mp_non_overwrite_verified": True})])
        return show, path

    async def submit(self, show, **kw):
        result = await self.http.post(fixture.BASE+"/issues", headers={"X-API-Key": "managed"},
                                      json={"target": dict(show_path=show, **kw), "wait_seconds": 10,
                                            "notify_webhook": False})
        self.assertIn(result.status_code, (200, 202), result.text)
        return result.json()["data"]

    async def test_no_rpc_or_local_clobber(self):
        cd = CloudDrive2Client()
        self.addAsyncCleanup(cd.close)
        with patch.object(cd, "_call_rpc", new_callable=AsyncMock) as rpc:
            for name in ("a.mkv", "a.mkv.nfo", "image.iso", "empty", "Season 1", "a.strm", "a.tmp"):
                with self.assertRaises(VideoProtected):
                    await cd.delete_file("/src/" + name)
            with self.assertRaises(VideoProtected):
                await cd.move_file("/src/a", "/arc")
            with self.assertRaises(VideoProtected):
                await cd.rename_file("/src/a", "b")
            rpc.assert_not_awaited()
        with self.assertRaises(VideoProtected):
            await cd._call_rpc("DeleteFile", b"")
        mp = MoviePilotClient()
        self.addAsyncCleanup(mp.close)
        for args in [(True, False), (False, True), ("false", False)]:
            with self.assertRaises(VideoProtected):
                await mp.delete_transfer_history(7, *args)
        with self.assertRaises(VideoProtected):
            await mp.manual_transfer_v2({"preview": False, "transfer_type": "move"})
        with TemporaryDirectory() as d:
            src, dst = Path(d)/"原件.mkv", Path(d)/"归档.mkv"
            src.write_bytes(b"abc")
            copy_verified(src, dst, 3, "x", 0)
            copy_verified(src, dst, 3, "x", 0)
            self.assertEqual(src.read_bytes(), dst.read_bytes())
            other = Path(d)/"其他.mkv"
            other.write_bytes(b"def")
            with self.assertRaises(ValueError):
                copy_verified(other, dst, 3, "y", 0)
            with self.assertRaises(OSError):
                move_no_replace(str(other), str(dst))
            self.assertEqual((other.read_bytes(), dst.read_bytes()), (b"def", b"abc"))
            with self.assertRaises(ValueError):
                mount_path("/src", "/src/../escape", d)

    async def test_parent_and_directory_identity(self):
        show, path = self.prepare(1001)
        self.read_errors["/arc/TV"] = TimeoutError()
        self.assertEqual((await self.submit(show))["status"], "pending_internal")
        self.read_errors.clear()
        show, path = self.prepare(1002)
        self.tree["/arc/TV"][0]["id"] = ""
        self.assertEqual((await self.submit(show, expected_directory_id="A"))["status"], "pending_internal")
        show, path = self.prepare(1003, "src")
        with patch.object(fixture.service, "run_inspection", side_effect=TimeoutError()):
            self.assertEqual((await self.submit(show))["status"], "pending_internal")
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_root_group_and_single_episode(self):
        show, path = self.prepare(1011)
        self.tree[show] = entries(show, "Season 1/")
        self.tree[path].pop()
        async def scrape(target, **kw):
            if target == show:
                self.tree[show] += entries(show, "tvshow.nfo", "poster.png")
            else:
                self.assertEqual(target, path + "/Demo.S01E01.mkv")
                self.tree[path] += entries(path, "Demo.S01E01.nfo")
            raise TimeoutError()
        self.mp.scrape_media_path.side_effect = scrape
        item = await self.submit(show)
        self.assertEqual(item["status"], "resolved", item)
        self.assertEqual(item["result"]["resolution_code"], "AUTO_SCRAPED")
        self.assertEqual(self.mp.scrape_media_path.await_count, 2)

    async def test_addition_rechecks_replacement_freezes(self):
        for number in (1021, 1022):
            show, path = self.prepare(number)
            self.tree[path].pop()
            async def scrape(target, **kw):
                self.tree[path] += entries(path, "Demo.S01E01.nfo")
                if number == 1021:
                    self.tree[path] += entries(path, "Demo.S01E03.mkv")
                else:
                    self.tree[path][0]["id"] = "changed"
            self.mp.scrape_media_path.side_effect = scrape
            data = await self.submit(show)
            self.assertEqual(data["status"], "pending_internal")
            async with async_session() as db:
                row = await db.get(queue.Work, data["issue_id"])
                self.assertEqual(row.status, "waiting" if number == 1021 else "alert")
                if number == 1021:
                    self.assertIn("Demo.S01E03.mkv", (await db.get(fixture.ExternalDirectoryIssue, row.id)).inspection_summary_json)

    async def test_shared_manual_worker_and_api(self):
        from app.services.task_service import execute_inspection
        show, path = self.prepare(1031, "src")
        self.tree[path].pop()
        cfg = fixture.get_settings()
        cfg.automation_mp_source = "/src"
        diag = SeasonDiagnosis("Demo", show, 1, path, tmdb_id="1031", total_episodes=1,
                               recognized_episodes=[1], local_episode_count=1, season_finished=True,
                               status="archive_ready", archive_target_path=path.replace("/src/", "/arc/"))
        result = InspectionResult(task_id="manual", source_path="/src/TV", seasons=[diag])
        result.scanned_show_paths = [show]
        async with async_session() as db:
            db.add(Task(id="manual", name="TV", source_path="/src/TV"))
            await db.commit()
            with patch("app.services.task_service.run_inspection", return_value=result):
                await execute_inspection("manual", db, cd2_client=self.cd2, mp_client=self.mp)
            work = await db.get(queue.Work, queue.local_id("manual", show))
            self.assertIsNotNone(work)
        async def scrape(*args, **kwargs):
            self.tree[path] += entries(path, "Demo.S01E01.nfo")
        self.mp.scrape_media_path.side_effect = scrape
        with patch.object(fixture.service, "run_inspection", return_value=result):
            await queue.manual(work)
            self.mp.scrape_media_path.assert_awaited_once()
            data = await self.submit(show)
            self.assertIn(data["status"], ("pending_internal", "resolved"))
            self.mp.scrape_media_path.assert_awaited_once()
        response = await self.http.get("/api/automation", headers=admin)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(w["source"] == "手动初检" for w in response.json()["items"]))
        self.assertEqual((await self.http.post("/api/automation/automation/pause",
                                             headers={"X-API-Key": "managed"})).status_code, 401)
        for action in ("pause", "resume"):
            r = await self.http.post("/api/automation/automation/"+action, headers=admin)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["paused"], action == "pause")

    async def test_claim_generation_and_scope(self):
        a = OpenIssuePolicy(mode="show_tree_compat", allowed_prefixes=("/src",),
                            allowed_zones=("source_root",), auto_preserve_video=True)
        b = OpenIssuePolicy(mode="show_tree_compat", allowed_prefixes=("/arc",),
                            allowed_zones=("archive_root",), auto_preserve_video=True)
        self.assertTrue(_merge_restrictive_policy(a, b).is_read_only)
        async with async_session() as db:
            await queue.enqueue(db, "claim", "/src/TV/独立")
            await db.commit()
            old = await db.get(queue.Work, queue.local_id("claim", "/src/TV/独立"))
        async with async_session() as db:
            await queue.enqueue(db, "claim", old.show, wake=True)
            await queue.finish(db, old, "done", "旧回执")
            await db.commit()
            self.assertEqual((await db.get(queue.Work, old.id)).status, "queued")

    async def test_episode_grace_and_asset_recovery(self):
        diag = SeasonDiagnosis("Test", "/TV", 1, "/TV/S01", status="airing", tmdb_id="1",
            evidence={"broadcast_evidence": {"schedule_verified": True, "aired_episodes": [4,5,6],
                        "uncollected_aired_episodes": [4,5,6], "upcoming_episodes": [5], "undated_episodes": [6],
                        "aired_date_by_ep": {"4":"2020-01-01", "5":"2099-01-01"}}})
        self.assertEqual(confirmed_gaps(diag), [4])
        for size, good in ((0,False), (10,False), (1024,True)):
            before = entries("/TV", "a.mkv")
            after = before + entries("/TV", {"name":"a.nfo","size":size})
            mutated, _, files = compare_assets(_video_and_sidecar_snapshot(before),
                                               _video_and_sidecar_snapshot(after), ["a.nfo"])
            self.assertFalse(mutated)
            self.assertEqual(bool(files), good)

    async def test_managed_automatic_archive_and_restore(self):
        from app.services.automation_media import archive_preserving, restore_companions
        from app.services.automation_flow import local_policy
        from app.services.show_tree_inspector import ShowTreeInspectionReport
        from types import SimpleNamespace
        with TemporaryDirectory() as d:
            roots = {key: Path(d)/key for key in ("src", "arc")}
            for root in roots.values():
                root.mkdir()
            show = "/src/TV/剧集 [tmdbid=11]"
            path = show + "/Season 1"
            folder = Path(d + path)
            folder.mkdir(parents=True)
            movie = folder / "A.S01E01.mkv"
            movie.write_bytes(b"video")
            (folder / "A.S01E01.srt").write_bytes(b"subtitle")
            (folder.parent / "poster.jpg").write_bytes(b"poster")
            cfg = SimpleNamespace(source_root="/src", archive_root="/arc", automation_mp_source="/src",
                                  automation_source_mount=str(roots["src"]), automation_archive_mount=str(roots["arc"]),
                                  automation_reserve_gib=0)
            rec = SimpleNamespace(season_path=path, archive_target_path=path.replace("/src/", "/arc/"))
            work = SimpleNamespace(id="archive_test")
            async def listing(name, **kw):
                return entries(name, *[dict(name=f.name, size=f.stat().st_size if f.is_file() else 0,
                                              isDirectory=f.is_dir(), id=str(f.stat().st_ino))
                                       for f in Path(d + name).iterdir()])
            cd = SimpleNamespace(list_files=listing)
            rep = ShowTreeInspectionReport(show_path=show, storage_zone="source_root",
                observed_tmdb_id=11, observed_directory_id="11",
                inventories={show:await listing(show), path:await listing(path)})
            allow = AsyncMock(return_value=True)
            for _ in range(2):
                ok, message = await archive_preserving(work, rec, rep, cd, cfg, allow)
                self.assertTrue(ok, message)
            self.assertEqual(movie.read_bytes(), b"video")
            twin = Path(d + rec.archive_target_path) / movie.name
            self.assertEqual(twin.read_bytes(), b"video")
            self.assertNotEqual(movie.stat().st_ino, twin.stat().st_ino)
            twin.with_suffix(".nfo").write_bytes(b"x"*2048)
            got = await restore_companions(work, rep, local_policy(cfg), cd, cfg, allow)
            self.assertEqual(got, ["A.S01E01.nfo"])
            self.assertEqual(movie.with_suffix(".nfo").read_bytes(), b"x"*2048)
            self.assertTrue(movie.with_suffix(".srt").exists())

    async def test_budget_and_transient_failure_recovery(self):
        from app.services.automation_media import reserve_download
        from types import SimpleNamespace
        with TemporaryDirectory() as d:
            cfg = SimpleNamespace(automation_daily_items=1, automation_daily_gib=1, automation_download_root=d,
                                  automation_reserve_gib=0)
            rec = SimpleNamespace(season_path="/src/Show/Season 1")
            async with async_session() as db:
                self.assertFalse(await reserve_download(db, "a", rec, [1], 2**31, cfg))
                self.assertTrue(await reserve_download(db, "a", rec, [1], 2048, cfg))
                await db.commit()
                self.assertFalse(await reserve_download(db, "b", rec, [2], 1024, cfg))
        show, path = self.prepare(1041)
        self.read_errors["/arc/TV"] = TimeoutError()
        initial = await self.submit(show)
        self.assertEqual(initial["status"], "pending_internal")
        self.read_errors.clear()
        await fixture.service._process_show_tree_issue(initial["issue_id"])
        async with async_session() as db:
            row = await db.get(fixture.ExternalDirectoryIssue, initial["issue_id"])
            self.assertEqual(row.resolution_code, "INTERNAL_HANDLED")
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_no_replay_after_timeout(self):
        show, path = self.prepare(1042)
        self.tree[path].pop()
        self.mp.scrape_media_path.side_effect = TimeoutError()
        data = await self.submit(show)
        self.assertEqual(data["status"], "pending_internal")
        await fixture.service._process_show_tree_issue(data["issue_id"])
        self.mp.scrape_media_path.assert_awaited_once()
        self.tree[path] += entries(path, "Demo.S01E01.nfo")
        await fixture.service._process_show_tree_issue(data["issue_id"])
        async with async_session() as db:
            issue = await db.get(fixture.ExternalDirectoryIssue, data["issue_id"])
            self.assertEqual(issue.status, "resolved")
        self.mp.scrape_media_path.assert_awaited_once()

    async def test_data_plane_rejects_legacy_delete(self):
        for name in ("clean", "delete-source-show", "clean-source-redundant",
                     "discard-source-season", "discard-source-batch/execute", "delete-source-season"):
            r = await self.http.post("/api/archive/" + name, headers=admin, json={})
            self.assertEqual((r.status_code, r.json()["code"]), (409, "VIDEO_PROTECTED"))
        self.assertFalse(self.called)

    async def test_paused_scope_and_revoked_policy(self):
        show, path = self.prepare(1043)
        self.tree[path].pop()
        await self.http.post("/api/automation/automation/pause", headers=admin)
        try:
            initial = await self.submit(show)
            self.assertEqual(initial["status"], "pending_internal")
        finally:
            await self.http.post("/api/automation/automation/resume", headers=admin)
        self._configure_default_keys()
        await fixture.service._process_show_tree_issue(initial["issue_id"])
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_subscription_pause_is_exact_and_reversible(self):
        from types import SimpleNamespace
        from app.services.automation_media import pause_duplicate_subscriptions
        active = dict(id=3, type="电视剧", tmdbid=91, season=1, name="A", state="R",
                      save_path="/m/TV/A/Season 1")
        rows = [active, dict(active, id=4), dict(active, id=5, custom_words="DV")]
        mp = AsyncMock()
        mp.list_subscriptions.side_effect = lambda: [dict(r) for r in rows]
        mp.get_transfer_queue.return_value = mp.get_active_downloads.return_value = []
        async def set_state(key, value):
            next(r for r in rows if r["id"] == key)["state"] = value
        mp.update_subscription_status.side_effect = set_state
        cfg = SimpleNamespace(automation_preserve_subscriptions=True, automation_mp_source="/m", source_root="/src")
        rec = SimpleNamespace(tmdb_id="91", season_number=1, season_path="/src/TV/A/Season 1")
        work = SimpleNamespace(id="test_subscription")
        self.assertEqual(await pause_duplicate_subscriptions(work, rec, mp, cfg, AsyncMock(return_value=True)), 1)
        mp.update_subscription_status.assert_awaited_once_with(4, "S")
        mp.delete_subscription.assert_not_awaited()
        self.assertEqual([r["state"] for r in rows], ["R", "S", "R"])

    async def test_atomic_claim_and_inspect_only(self):
        from app.services.task_service import execute_inspection
        show, path = self.prepare(1051, "src")
        diag = SeasonDiagnosis("Demo", show, 1, path, tmdb_id="1051", status="archive_ready")
        result = InspectionResult(task_id="read", source_path="/src/TV", seasons=[diag])
        async with async_session() as db:
            db.add(Task(id="read", name="只检查", source_path="/src/TV"))
            await db.commit()
            with patch("app.services.task_service.run_inspection", return_value=result):
                await execute_inspection("read", db, inspect_only=True, cd2_client=self.cd2, mp_client=self.mp)
            self.assertIsNone(await db.get(queue.Work, queue.local_id("read", show)))
            await queue.enqueue(db, "read", show)
            await db.commit()
        claimed = await asyncio.gather(queue.claim(), queue.claim())
        self.assertEqual(len([w for w in claimed if w and w.show == show]), 1)
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_transfer_policy_enforcement(self):
        mp = MoviePilotClient()
        self.addAsyncCleanup(mp.close)
        cfg = fixture.get_settings()
        mp._post = AsyncMock(return_value={"success":True})
        mp._get = AsyncMock(return_value={"data": {"value": [
            {"media_type":"TV", "overwrite_mode":"always", "transfer_type":"copy"}]}})
        with patch.object(cfg, "automation_preserve_downloads", True):
            with self.assertRaises(VideoProtected):
                await mp.submit_download_without_media({"title":"S01E01","enclosure":"https://invalid.example/t"})
            mp._post.assert_not_awaited()
            mp._get.return_value["data"]["value"][0].update(overwrite_mode="never", transfer_type="move")
            with self.assertRaises(VideoProtected):
                await mp.require_preservation()
            mp._get.return_value["data"]["value"][0]["transfer_type"] = "copy"
            await mp.require_preservation()

    async def test_partial_nfo_there_is_still_a_gap(self):
        show, path = self.prepare(1054)
        self.tree[path] = entries(path, "A.S01E01.mkv", "A.S01E03.mkv", "A.S01E03.nfo")
        async def scrape(*args, **kwargs):
            self.tree[path] += entries(path, "A.S01E01.nfo")
        self.mp.scrape_media_path.side_effect = scrape
        result = await self.submit(show)
        self.mp.scrape_media_path.assert_awaited_once_with(path+"/A.S01E01.mkv",storage="local", item_type="file")
        self.assertEqual(result["status"], "pending_internal")
        async with async_session() as db:
            row = await db.get(fixture.ExternalDirectoryIssue, result["issue_id"])
            self.assertIn("missing_aired_episodes", row.detected_problems_json)
            self.assertNotIn("missing_episode_nfo", row.detected_problems_json)
