"""v2.6.22 回归测试：二级快速筛选工具栏、退订删源并发提速与实时进度、补缺推送假失败队列对账。"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v2622_")
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
atexit.register(lambda: shutil.rmtree(_TMP_DIR, ignore_errors=True))

from app.database import async_session, init_db  # noqa: E402
from app.services import subscription_governance_service as sgs  # noqa: E402
from app.services.subscription_cd2_index import load_cd2_snapshot, save_cd2_snapshot  # noqa: E402
from app.services.subscription_service import (  # noqa: E402
    cleanup_subscription_source_season,
    execute,
    get_single_operation_progress,
    preview,
)


class V2622SubscriptionGovernanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        sgs._memory_resource_cache = None

    async def test_01_fast_preview_skips_live_pt_search_and_auto_degrades_zero_source(self) -> None:
        """单条退订快速预览：直接复用本地站点核验缓存（0 次全网 PT 搜种），源端无文件时自动安全降级为仅退订。"""
        sub_stalled = {
            "id": 2851,
            "name": "我在天庭收废品",
            "type": "电视剧",
            "season": 1,
            "tmdbid": 281599,
            "total_episode": 60,
            "completed_episode": 40,
            "lack_episode": 20,
            "state": "R",
        }
        mp = AsyncMock()
        mp.list_subscriptions = AsyncMock(return_value=[sub_stalled])
        mp.search_resources = AsyncMock(side_effect=AssertionError("快速退订预览严禁触发全网 PT 搜种"))
        mp.get_active_downloads = AsyncMock(return_value=[])
        mp.get_transfer_queue = AsyncMock(return_value=[])

        disk = AsyncMock()
        disk.list_files = AsyncMock(return_value=[])

        fake_settings = type(
            "Settings",
            (),
            {
                "source_root": "/nas",
                "archive_root": "/nas.finish",
                "library_root": "/nas.finish",
                "enable_multi_dir_governance": False,
            },
        )()

        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {
                        "version": 1,
                        "tv_scanned_ok": True,
                        "tv_by_key": {},
                    },
                )
                res_cache: dict = {}
                sgs._store_item_in_resource_cache(
                    res_cache,
                    {
                        "id": 2851,
                        "media_type": "tv",
                        "tmdb_id": "281599",
                        "season": 1,
                        "audit_status": "no_resource",
                        "reason": "缺 20 集，所选站点无合格方案",
                        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    },
                )
                await sgs.save_resource_audit_cache(db, res_cache)
                await db.commit()

                plan = await preview(
                    db,
                    mp,
                    disk,
                    2851,
                    True,
                    skip_live_resource_check=True,
                    auto_degrade_no_source=True,
                )
                mp.search_resources.assert_not_awaited()
                self.assertFalse(plan["cleanup"])
                self.assertTrue(plan.get("_no_source_fallback"))
                self.assertEqual(plan["evidence"]["site_coverage"], "cached")
                self.assertIn("无合格方案", plan["evidence"]["message"])

    async def test_02_concurrent_season_cleanup_and_live_operation_progress(self) -> None:
        """大季目录（30 个文件）删源：首文件探针 + 8 并发批量删除，零冗余 get_file_info，并实时更新操作进度。"""
        cat_dir = "/nas/电视剧/国产剧"
        show_dir = f"{cat_dir}/测试长剧 (2025) [tmdbid=600123]"
        s1_dir = f"{show_dir}/Season 1"

        season_files = []
        for ep in range(1, 11):
            season_files.append({"name": f"S01E{ep:02d}.mp4", "path": f"{s1_dir}/S01E{ep:02d}.mp4", "size": 1000 + ep, "isDirectory": False})
            season_files.append({"name": f"S01E{ep:02d}.nfo", "path": f"{s1_dir}/S01E{ep:02d}.nfo", "size": 120, "isDirectory": False})
            season_files.append({"name": f"S01E{ep:02d}.jpg", "path": f"{s1_dir}/S01E{ep:02d}.jpg", "size": 240, "isDirectory": False})

        fs_tree = {
            cat_dir: [{"name": "测试长剧 (2025) [tmdbid=600123]", "path": show_dir, "isDirectory": True}],
            show_dir: [
                {"name": "Season 1", "path": s1_dir, "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{show_dir}/tvshow.nfo", "size": 500, "isDirectory": False},
            ],
            s1_dir: list(season_files),
        }
        deleted_log: list[str] = []

        async def _list_files(path: str, force_refresh: bool = False):
            return list(fs_tree.get(path, []))

        async def _delete_file(path: str):
            deleted_log.append(path)
            fs_tree.pop(path, None)
            parent = "/".join(path.split("/")[:-1])
            if parent in fs_tree:
                fs_tree[parent] = [x for x in fs_tree[parent] if x["path"] != path]
            return {"success": True}

        disk = AsyncMock()
        disk.list_files = AsyncMock(side_effect=_list_files)
        disk.delete_file = AsyncMock(side_effect=_delete_file)
        disk.get_file_info = AsyncMock(side_effect=AssertionError("并发删源不应再逐文件调用冗余 get_file_info"))

        sub_obj = {
            "id": 6001,
            "name": "测试长剧",
            "type": "电视剧",
            "season": 1,
            "tmdbid": 600123,
            "total_episode": 20,
            "completed_episode": 10,
            "lack_episode": 10,
            "state": "R",
        }
        mp = AsyncMock()
        mp.list_subscriptions = AsyncMock(return_value=[sub_obj])
        mp.get_active_downloads = AsyncMock(return_value=[])
        mp.get_transfer_queue = AsyncMock(return_value=[])
        mp.delete_subscription = AsyncMock(return_value={})

        fake_settings = type(
            "Settings",
            (),
            {
                "source_root": "/nas",
                "archive_root": "/nas.finish",
                "library_root": "/nas.finish",
                "enable_multi_dir_governance": False,
            },
        )()

        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {
                        "version": 1,
                        "tv_scanned_ok": True,
                        "tv_by_key": {
                            "600123:1": {
                                "season": 1,
                                "source_count": 10,
                                "archive_count": 0,
                                "total_count": 10,
                                "merged_episodes": list(range(1, 11)),
                                "paths": [s1_dir],
                            }
                        },
                    },
                )
                plan = await preview(
                    db,
                    mp,
                    disk,
                    6001,
                    True,
                    skip_live_resource_check=True,
                    auto_degrade_no_source=True,
                )
                self.assertEqual(len(plan["files"]), 30)
                prog_pending = get_single_operation_progress(plan["operation_id"])
                self.assertIsNotNone(prog_pending)
                self.assertEqual(prog_pending["status"], "pending")
                self.assertEqual(prog_pending["total_files"], 30)

                out = await execute(db, mp, disk, plan["operation_id"])
                self.assertTrue(out["ok"], out)
                self.assertTrue(out["season_dir_deleted"])
                self.assertTrue(out["show_dir_deleted"])
                disk.get_file_info.assert_not_awaited()

                prog_done = get_single_operation_progress(plan["operation_id"])
                self.assertIsNotNone(prog_done)
                self.assertEqual(prog_done["status"], "completed")
                self.assertEqual(prog_done["progress_pct"], 100)
                self.assertEqual(prog_done["deleted_files"], 30)

        # 验证批量删源共享快照与子进度回调
        fs_tree[cat_dir] = [{"name": "测试长剧 (2025) [tmdbid=600123]", "path": show_dir, "isDirectory": True}]
        fs_tree[show_dir] = [{"name": "Season 1", "path": s1_dir, "isDirectory": True}]
        fs_tree[s1_dir] = list(season_files[:12])
        shared_snap = {
            "version": 1,
            "tv_scanned_ok": True,
            "tv_by_key": {"600123:1": {"season": 1, "source_count": 4, "archive_count": 0, "total_count": 4, "paths": [s1_dir]}},
        }
        step_events: list[tuple[int, int, str]] = []
        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                c_res = await cleanup_subscription_source_season(
                    db,
                    disk,
                    sub_obj,
                    cd2_snapshot=shared_snap,
                    persist_cd2_snapshot=False,
                    progress_cb=lambda d, t, st: step_events.append((d, t, st)),
                )
                self.assertEqual(c_res["status"], "cleaned")
                self.assertEqual(c_res["deleted_files"], 12)
                self.assertTrue(c_res["snapshot_mutated"])
                self.assertEqual(shared_snap["tv_by_key"]["600123:1"]["paths"], [])
                self.assertTrue(any(st == "deleting_files" for _, _, st in step_events))
                self.assertTrue(any(st == "finishing_dirs" for _, _, st in step_events))

    async def test_03_gap_fill_push_rescues_false_failure_and_matches_btih_and_aliases(self) -> None:
        """补缺推送：识别双语标题/磁力 btih 已入队任务，且在 MP 误报『任务添加失败』但队列新增同词干 Hash 时自动订正为接收成功。"""
        # 1. 验证磁力 Base32 btih 与双语无 media 标签任务在队列对账中精准命中
        active_q = [
            {
                "title": "[LoliHouse] Tempal - Item no Chikara - 10 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv",
                "state": "downloading",
                "hash": "1111111111111111111111111111111111111111",
                "media": None,
                "season": None,
                "episodes": None,
            },
            {
                "title": "d8e340eeebe5c76e059d5b75e85ac9647f9b6cd4",
                "state": "downloading",
                "hash": "d8e340eeebe5c76e059d5b75e85ac9647f9b6cd4",
                "media": None,
                "season": None,
                "episodes": None,
            },
        ]
        pl_alias = {
            "torrent_info": {
                "title": "[LoliHouse] 装备我最强 / 装备仔 / Tempal: Item no Chikara / Overgeared - 10 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]",
                "enclosure": "https://nyaa.si/download/2191920.torrent",
                "site_name": "Nyaa",
            },
            "covered_episodes": [10],
        }
        pl_magnet = {
            "torrent_info": {
                "title": "[ANi] Tensei Goblin dakedo Shitsumon Aru / 轉生哥布林有問題嗎？ - 10 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]",
                "enclosure": "magnet:?xt=urn:btih:3DRUB3XL4XDW4BM5LN26QWWJMR7ZW3GU&dn=test",
                "site_name": "动漫花园",
            },
            "covered_episodes": [10],
        }
        self.assertTrue(
            sgs._is_payload_in_mp_queue_or_history(
                pl_alias,
                active_q,
                item_is_movie=False,
                item_tid="324502",
                item_name="装备我最强",
                item_season=1,
                covered_eps=[10],
            )
        )
        self.assertTrue(
            sgs._is_payload_in_mp_queue_or_history(
                pl_magnet,
                active_q,
                item_is_movie=False,
                item_tid="316694",
                item_name="转生哥布林有问题吗？",
                item_season=1,
                covered_eps=[10],
            )
        )

        # 2. 验证 MP 返回「任务添加失败」但下载器实际已新增同压制词干新 Hash 时，自动订正为 accepted 并清理该集冲突整理记录
        live_queue: list[dict] = []

        async def _get_active():
            return list(live_queue)

        async def _submit_dl(m_info: dict, t_info: dict):
            # 模拟 qBittorrent 实际已入队（目录名剥离了 E03 且 media=None），但 MP 内部回执超时抛出任务添加失败
            live_queue.append(
                {
                    "title": "Red.Light.Elegy.S01.1080p.DSNP.WEB-DL.AAC2.0.H.264-MWeb",
                    "state": "downloading",
                    "hash": "abcdef1234567890abcdef1234567890abcdef12",
                    "media": None,
                    "season": None,
                    "episodes": None,
                }
            )
            raise RuntimeError("任务添加失败")

        mp = AsyncMock()
        mp.get_active_downloads = AsyncMock(side_effect=_get_active)
        mp.get_download_history = AsyncMock(return_value=[])
        mp.submit_download = AsyncMock(side_effect=_submit_dl)
        mp.clear_transfer_history_for_episodes = AsyncMock(return_value={"cleared_count": 1})
        mp.close = AsyncMock()

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        audit_id = "sa-v2620-test"
        sgs._audit_jobs[audit_id] = {
            "audit_id": audit_id,
            "media_type": "tv",
            "status": "completed",
            "aborted": False,
            "total": 1,
            "processed": 1,
            "created_at": now_str,
            "items": [
                {
                    "id": 7831,
                    "sub_id": 7831,
                    "name": "工地恋歌",
                    "year": "2026",
                    "media_type": "tv",
                    "season": 1,
                    "tmdb_id": 332635,
                    "total_episodes": 10,
                    "missing_episodes": [3],
                    "covered_episodes": [3],
                    "audit_status": "downloadable",
                    "checked_at": now_str,
                    "selected_torrents": [
                        {
                            "title": "Red Light Elegy S01E03 1080p DSNP WEB-DL AAC2.0 H.264-MWeb",
                            "site_name": "馒头",
                            "covered_episodes": [3],
                        }
                    ],
                    "_selected_payloads": [
                        {
                            "media_info": {"tmdb_id": 332635, "title": "工地恋歌", "type": "电视剧"},
                            "torrent_info": {
                                "title": "Red Light Elegy S01E03 1080p DSNP WEB-DL AAC2.0 H.264-MWeb",
                                "enclosure": "https://pt/red_e03.torrent",
                                "site_name": "馒头",
                            },
                            "covered_episodes": [3],
                            "is_season_pack": False,
                        }
                    ],
                }
            ],
        }

        try:
            async with async_session() as db:
                with (
                    patch.object(sgs, "MoviePilotClient", return_value=mp),
                    patch.object(sgs, "_audit_single_subscription_item", side_effect=AssertionError("已复核入队成功，严禁触发多余重搜")),
                ):
                    res = await sgs.execute_batch_subscription_gap_fill(db, audit_id=audit_id, sub_ids=[7831])

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["pushed_count"], 1)
            self.assertEqual(res["failed_count"], 0)
            self.assertEqual(res["cleared_transfer_count"], 1)
            self.assertEqual(res["details"][0]["accepted_episodes"], [3])
            self.assertTrue(res["details"][0]["torrent_receipts"][0].get("confirmed_after_reject"))
        finally:
            sgs._audit_jobs.pop(audit_id, None)

    def test_04_frontend_secondary_filter_toolbar_and_single_op_dialog_contracts(self) -> None:
        """前端契约：独立二级快速筛选栏（toolbar + aria-pressed）与原生单条退订进度弹窗（dialog + 实时进度轮询）。"""
        html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="subSecondaryFilterBar" role="toolbar"', html)
        self.assertIn('class="sub-quick-btn"', html)
        self.assertIn('.sub-quick-btn[aria-pressed="true"]', html)
        self.assertIn('id="subSingleOpDialog" aria-labelledby="subSingleOpDialogTitle"', html)
        self.assertNotIn('id="subSingleOpDialog" role="dialog"', html)
        self.assertIn("/subscription-operations/' + r.operation_id + '/progress", html)
        self.assertIn("reconcileAuditQueueWithMp", html)

    async def test_05_batch_delete_handles_already_gone_incremental_flush_and_details(self) -> None:
        """v2.6.23 批量退订+删源：增量落盘快照、MP已不存在项自动核销不报失败、失败与删源跳过明细直接透出。"""
        from app.api.moviepilot import BatchDeleteSubscriptionsRequest, batch_delete_subscriptions

        subs_live = [
            {"id": 9901, "name": "剧集A", "type": "电视剧", "season": 1, "tmdbid": 990101, "total_episode": 10, "completed_episode": 4, "lack_episode": 6, "state": "P"},
            {"id": 9902, "name": "剧集B", "type": "电视剧", "season": 1, "tmdbid": 990102, "total_episode": 10, "completed_episode": 4, "lack_episode": 6, "state": "P"},
            {"id": 9903, "name": "剧集C", "type": "电视剧", "season": 1, "tmdbid": 990103, "total_episode": 10, "completed_episode": 4, "lack_episode": 6, "state": "P"},
            {"id": 9904, "name": "剧集D", "type": "电视剧", "season": 1, "tmdbid": 990104, "total_episode": 10, "completed_episode": 4, "lack_episode": 6, "state": "P"},
            {"id": 9905, "name": "多目录剧集", "type": "电视剧", "season": 4, "tmdbid": 990105, "total_episode": 12, "completed_episode": 8, "lack_episode": 4, "state": "P"},
            {"id": 9907, "name": "队列中剧集", "type": "电视剧", "season": 2, "tmdbid": 990107, "total_episode": 12, "completed_episode": 6, "lack_episode": 6, "state": "P"},
        ]
        # 9906 不在 MP 实时列表中（模拟上轮中断后残留的快照幽灵项）
        mp = AsyncMock()
        mp.list_subscriptions = AsyncMock(return_value=subs_live)
        mp.get_active_downloads = AsyncMock(return_value=[
            {"title": "队列中剧集 S02E07", "tmdbid": 990107, "season": 2, "state": "downloading"}
        ])
        mp.get_transfer_queue = AsyncMock(return_value=[])
        mp.delete_subscription = AsyncMock(return_value={})
        mp.close = AsyncMock()

        disk = AsyncMock()
        disk.close = AsyncMock()

        async def _fake_cleanup(db, disk_arg, sub_arg, **kwargs):
            if int(sub_arg["id"]) == 9905:
                return {"status": "skipped", "reason": "定位到 2 个源季候选目录，为安全起见跳过自动删源"}
            return {"status": "no_source", "deleted_files": 0, "season_dir_deleted": False, "show_dir_deleted": False}

        snap_subs = [
            {"id": sid, "name": f"剧集{sid}", "media_type": "tv", "clean_rule": "stalled", "clean_confidence": "medium", "clean_eligible": True}
            for sid in (9901, 9902, 9903, 9904, 9905, 9906, 9907)
        ]
        flush_calls: list[list[int]] = []
        orig_mutate = sgs.mutate_unified_snapshot_on_delete

        async def _spy_mutate(db, deleted_ids):
            flush_calls.append(list(deleted_ids))
            return await orig_mutate(db, deleted_ids)

        async with async_session() as db:
            await sgs.save_unified_snapshot(
                db,
                {
                    "has_snapshot": True,
                    "queried_at": "2026-12-08 10:00:00",
                    "overall": {"total": 7, "high": 0, "medium": 7, "protected": 0, "clean_eligible": 7},
                    "tv": {"total": 7, "high": 0, "medium": 7, "protected": 0, "clean_eligible": 7},
                    "movie": {"total": 0, "high": 0, "medium": 0, "protected": 0, "clean_eligible": 0},
                    "subscriptions": snap_subs,
                },
            )
            body = BatchDeleteSubscriptionsRequest(
                sub_ids=[9901, 9902, 9903, 9904, 9905, 9906, 9907],
                titles=["剧集A", "剧集B", "剧集C", "剧集D", "多目录剧集", "幽灵剧集", "队列中剧集"],
                force=False,
                cleanup_source=True,
            )
            with (
                patch("app.api.moviepilot._check_mp_configured"),
                patch("app.api.moviepilot.MoviePilotClient", return_value=mp),
                patch("app.clients.clouddrive2.CloudDrive2Client", return_value=disk),
                patch("app.services.subscription_service.cleanup_subscription_source_season", side_effect=_fake_cleanup),
                patch("app.services.subscription_governance_service.mutate_unified_snapshot_on_delete", side_effect=_spy_mutate),
            ):
                resp = await batch_delete_subscriptions(body, db)

            self.assertTrue(resp.ok)
            self.assertIn("成功退订 5 项", resp.message)
            self.assertIn("另有 1 项已在 MoviePilot 中不存在，已同步移出本地列表", resp.message)
            self.assertIn("退订失败 1 项", resp.message)
            self.assertIn("退订失败明细：", resp.message)
            self.assertIn("《队列中剧集》：本剧该季尚在下载队列中处理，请先处理队列", resp.message)
            self.assertIn("删源跳过明细（已成功退订）：", resp.message)
            self.assertIn("《多目录剧集》：定位到 2 个源季候选目录", resp.message)
            # 验证 6 条可核销项触发了分批增量落盘（>=2 次调用：第 5 项触发一次 + 末尾一次）
            self.assertGreaterEqual(len(flush_calls), 2)
            snap_after = await sgs.load_unified_snapshot(db)
            remaining_ids = [int(x["id"]) for x in (snap_after or {}).get("subscriptions", [])]
            self.assertEqual(remaining_ids, [9907])


if __name__ == "__main__":
    unittest.main()
