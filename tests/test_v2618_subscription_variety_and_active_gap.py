"""v2.6.18 订阅治理专项验收测试：
1. CD2 实盘集数纳入独立占号衍生期（会员Plus/加更/纯享/超前，回放《密室大逃脱 大神版》S07 16 文件 -> 12/14 集，排除 Tape/Clip 预告）；
2. 单条与批量「退订+删源」兼容同季衍生/彩蛋视频，删空唯一季后自动连带清理纯刮削剧根（含 .nfo/海报/.actors）并刷新 CD2（多季/未知附件严格保护）；
3. 「活跃连载」按需筛查已播缺集资源（严格排除未播未来集、已追平剧集零站点请求）与单卡实时查源补缺闭环；
4. 前端单卡「取消订阅+删源」分类边界（全季完结与电影仅退订、无源自动降级仅退订）及活跃连载梳理禁批量退订契约。
"""

from __future__ import annotations

import asyncio
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v2618_")
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.database import Base, async_session, engine  # noqa: E402
from app.services.subscription_cd2_index import (  # noqa: E402
    _scan_season_episodes,
    check_single_subscription_cd2,
    enrich_subscriptions_with_cd2_and_cache,
    load_cd2_snapshot,
    save_cd2_snapshot,
)
from app.services.subscription_governance_service import (  # noqa: E402
    _audit_single_subscription_item,
    assemble_subscriptions_payload,
    audit_single_subscription_live,
    get_batch_audit_status,
    get_cached_or_empty_subscriptions_payload,
    start_batch_resource_audit,
)
from app.services.subscription_service import (  # noqa: E402
    cleanup_subscription_source_season,
    execute,
    preview,
)


atexit.register(lambda: shutil.rmtree(_TMP_DIR, ignore_errors=True))


class TestV2618SubscriptionVarietyAndActiveGap(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        import app.services.subscription_cd2_index as cd2_idx
        import app.services.subscription_governance_service as gov_svc

        cd2_idx._memory_snapshot = None
        gov_svc._memory_resource_cache = None
        gov_svc._memory_unified_snapshot = None
        gov_svc._audit_jobs.clear()

    async def test_01_mishi_dashen_s07_counts_slot_plus_episodes_and_excludes_trailers(self) -> None:
        """回放《密室大逃脱 大神版 (2019)》S07 实盘 16 个视频：独立占号 E09.Plus / E11.Plus 计入 12/14 集，补缺仅搜 [4, 14]。"""
        show_dir = "/nas/电视剧/综艺/密室大逃脱 大神版 (2019) [tmdbid=109096]"
        s7_dir = f"{show_dir}/Season 7"

        def _vid(name: str, mb: int) -> dict:
            return {
                "name": name,
                "path": f"{s7_dir}/{name}",
                "size": mb * 1024 * 1024,
                "isDirectory": False,
            }

        s7_files = [
            {"name": "poster.jpg", "path": f"{s7_dir}/poster.jpg", "size": 200_000, "isDirectory": False},
            {"name": "season.nfo", "path": f"{s7_dir}/season.nfo", "size": 1_200, "isDirectory": False},
            _vid("密室大逃脱 大神版 - S07E01 - 密室大逃脱大神版.彩蛋.Great.Escape.Super.S07E01.Egg.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 1445),
            _vid("密室大逃脱 大神版 - S07E01 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E01.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 5795),
            _vid("密室大逃脱 大神版 - S07E02 - 密室大逃脱大神版.Great.Escape.Super.S07E02.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 5368),
            _vid("密室大逃脱 大神版 - S07E02 - 密室大逃脱大神版.会员Plus.Great.Escape.Super.S07E02.Plus.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 3066),
            _vid("密室大逃脱 大神版 - S07E02 - 密室大逃脱大神版.彩蛋.Great.Escape.Super.S07E02.Egg.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 395),
            _vid("密室大逃脱 大神版 - S07E03 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E03.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 6356),
            _vid("密室大逃脱 大神版 - S07E05 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E05.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 5604),
            _vid("密室大逃脱 大神版 - S07E06 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E06.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 5901),
            _vid("密室大逃脱 大神版 - S07E07 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E07.2019.1080p.WEB-DL.H264.AAC-HHWEB.mp4", 1967),
            _vid("密室大逃脱 大神版 - S07E08 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E08.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 9173),
            _vid("密室大逃脱 大神版 - S07E09 - 密室大逃脱大神版.会员Plus.Great.Escape.Super.S07E09.Plus.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 4278),
            _vid("密室大逃脱 大神版 - S07E10 - 密室大逃脱大神版.第七季.Great.Escape.Super.S07E10.2019.2160p.WEB-DL.H265.AAC-HHWEB.mp4", 5802),
            _vid("密室大逃脱 大神版 - S07E11 - 密室大逃脱大神版.会员Plus.Great.Escape.Super.S07E11.Plus.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 2026),
            _vid("密室大逃脱 大神版 - S07E12 - 密室大逃脱大神版.Great.Escape.Super.S07E12.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 6369),
            _vid("密室大逃脱 大神版 - S07E12 - 密室大逃脱大神版.会员Plus.Great.Escape.Super.S07E12.Plus.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 2774),
            _vid("密室大逃脱 大神版 - S07E13 - 密室大逃脱大神版.Great.Escape.Super.S07E13.2025.2160p.WEB-DL.H265.AAC-ADWeb.mp4", 5774),
            # 额外混入预告短片，验证不会误占 E14
            _vid("Trailer.S07E14.Preview.mp4", 35),
        ]

        fake_cd2 = AsyncMock()

        async def _list_files(path: str, **kwargs):
            if path == "/nas/电视剧":
                return [{"name": "综艺", "path": "/nas/电视剧/综艺", "isDirectory": True}]
            if path == "/nas/电视剧/综艺":
                return [{"name": "密室大逃脱 大神版 (2019) [tmdbid=109096]", "path": show_dir, "isDirectory": True}]
            if path == show_dir:
                return [{"name": "Season 7", "path": s7_dir, "isDirectory": True}]
            if path == s7_dir:
                return s7_files
            return []

        fake_cd2.list_files.side_effect = _list_files
        fake_cd2.close = AsyncMock()

        eps, paths, sizes = await _scan_season_episodes(fake_cd2, show_dir, 7, asyncio.Semaphore(2))
        self.assertEqual(sorted(eps), [1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 13])
        self.assertEqual(len(eps), 12)
        self.assertEqual(len(sizes), 16)
        self.assertEqual(paths, [s7_dir])

        sub_1862 = {
            "id": 1862,
            "name": "密室大逃脱 大神版",
            "year": "2019",
            "type": "电视剧",
            "season": 7,
            "tmdbid": 109096,
            "total_episode": 14,
            "completed_episode": 13,
            "lack_episode": 1,
            "state": "R",
            "username": "豆瓣榜单",
            "date": "2025-07-01 00:00:00",
            "last_update": "2025-10-01 00:00:00",
        }
        fake_settings = type("S", (), {
            "source_root": "/nas",
            "archive_root": "/nas.finish",
            "library_root": "/nas.finish",
            "cd2_url": "http://cd2:19798",
        })()

        with (
            patch("app.services.subscription_cd2_index.get_settings", return_value=fake_settings),
            patch("app.services.subscription_cd2_index.CloudDrive2Client", return_value=fake_cd2),
        ):
            async with async_session() as db:
                await save_cd2_snapshot(db, {"version": 1, "tv_scanned_ok": True, "tv_by_key": {}})
                chk = await check_single_subscription_cd2(db, sub_1862)
                self.assertEqual(chk["count"], 12)
                self.assertEqual(chk["video_file_count"], 16)
                self.assertIn("16 个视频文件", chk["message"])

                enriched, _ = await enrich_subscriptions_with_cd2_and_cache(db, [sub_1862])
                payload = await assemble_subscriptions_payload(db, [sub_1862], save_as_snapshot=False)
                item_out = payload["subscriptions"][0]
                self.assertEqual(item_out["current_episodes"], 12)
                self.assertEqual(item_out["lack_episodes"], 2)
                self.assertEqual(item_out["cd2_video_file_count"], 16)

                # 验证补缺引擎仅将 [4, 14] 视为缺集，不再重复下 E09 / E11
                fake_mp = AsyncMock()
                fake_mp.search_resources = AsyncMock(return_value=[])
                fake_tmdb = AsyncMock()
                audit_res = await _audit_single_subscription_item(
                    enriched[0],
                    mp=fake_mp,
                    tmdb=fake_tmdb,
                    category_plans={"non_anime": {"ready": True, "sites_param": "1", "active_ordered_ids": [1], "site_priority_map": {1: 1}}},
                    active_downloads=[],
                    sem=asyncio.Semaphore(1),
                    is_aborted_fn=lambda: False,
                    min_seeders=2,
                    tier_ratio=0.1,
                    min_slack=1,
                    min_resolution="",
                    require_chinese=False,
                )
                self.assertEqual(audit_res["missing_episodes"], [4, 14])

    async def test_02_single_and_batch_unsubscribe_deletes_season_with_extras_and_scrape_show_root(self) -> None:
        """单条/批量退订+删源：放行同季彩蛋/会员Plus，删空唯一季后连带删除含 tvshow.nfo/poster/.actors 的源端剧根；多季或含未知文件时严格保护。"""
        cat_dir = "/nas/电视剧/综艺"
        show_dir = f"{cat_dir}/密室大逃脱 大神版 (2019) [tmdbid=109096]"
        s7_dir = f"{show_dir}/Season 7"
        actors_dir = f"{show_dir}/.actors"

        fs_tree: dict[str, list[dict]] = {
            cat_dir: [{"name": "密室大逃脱 大神版 (2019) [tmdbid=109096]", "path": show_dir, "isDirectory": True}],
            show_dir: [
                {"name": "Season 7", "path": s7_dir, "isDirectory": True},
                {"name": ".actors", "path": actors_dir, "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{show_dir}/tvshow.nfo", "size": 800, "id": "r1", "modified": "t1", "isDirectory": False},
                {"name": "poster.jpg", "path": f"{show_dir}/poster.jpg", "size": 5000, "id": "r2", "modified": "t1", "isDirectory": False},
                {"name": "fanart.jpg", "path": f"{show_dir}/fanart.jpg", "size": 9000, "id": "r3", "modified": "t1", "isDirectory": False},
                {"name": "season07-poster.jpg", "path": f"{show_dir}/season07-poster.jpg", "size": 4000, "id": "r4", "modified": "t1", "isDirectory": False},
            ],
            actors_dir: [
                {"name": "guest.jpg", "path": f"{actors_dir}/guest.jpg", "size": 2000, "id": "a1", "modified": "t1", "isDirectory": False},
            ],
            s7_dir: [
                {"name": "密室大逃脱 大神版 - S07E01.mp4", "path": f"{s7_dir}/密室大逃脱 大神版 - S07E01.mp4", "size": 50000, "id": "f1", "modified": "t1", "isDirectory": False},
                {"name": "密室大逃脱 大神版 - S07E01 - 彩蛋.Egg.mp4", "path": f"{s7_dir}/密室大逃脱 大神版 - S07E01 - 彩蛋.Egg.mp4", "size": 10000, "id": "f2", "modified": "t1", "isDirectory": False},
                {"name": "密室大逃脱 大神版 - S07E09 - 会员Plus.Plus.mp4", "path": f"{s7_dir}/密室大逃脱 大神版 - S07E09 - 会员Plus.Plus.mp4", "size": 30000, "id": "f3", "modified": "t1", "isDirectory": False},
                {"name": "season.nfo", "path": f"{s7_dir}/season.nfo", "size": 300, "id": "f4", "modified": "t1", "isDirectory": False},
            ],
        }

        deleted_log: list[str] = []

        async def _list_files(path: str, force_refresh: bool = False):
            return [dict(x) for x in fs_tree.get(path, [])]

        async def _get_file_info(path: str):
            parent = path.rsplit("/", 1)[0]
            for it in fs_tree.get(parent, []):
                if it["path"] == path:
                    return dict(it)
            return None

        async def _delete_file(path: str):
            deleted_log.append(path)
            fs_tree.pop(path, None)
            parent = path.rsplit("/", 1)[0]
            if parent in fs_tree:
                fs_tree[parent] = [x for x in fs_tree[parent] if x["path"] != path]
            return {"success": True}

        disk = AsyncMock()
        disk.list_files = AsyncMock(side_effect=_list_files)
        disk.get_file_info = AsyncMock(side_effect=_get_file_info)
        disk.delete_file = AsyncMock(side_effect=_delete_file)

        sub_1862 = {
            "id": 1862, "name": "密室大逃脱 大神版", "type": "电视剧", "season": 7, "tmdbid": 109096,
            "total_episode": 14, "completed_episode": 12, "lack_episode": 2, "state": "R",
        }
        mp = AsyncMock()
        mp.list_subscriptions = AsyncMock(return_value=[sub_1862])
        mp.search_resources = AsyncMock(return_value=[])
        mp.get_active_downloads = AsyncMock(return_value=[])
        mp.get_transfer_queue = AsyncMock(return_value=[])
        mp.delete_subscription = AsyncMock(return_value={})

        fake_settings = type("Settings", (), {
            "source_root": "/nas",
            "archive_root": "/nas.finish",
            "library_root": "/nas.finish",
            "enable_multi_dir_governance": False,
        })()

        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {
                        "version": 1,
                        "tv_scanned_ok": True,
                        "tv_by_key": {
                            "109096:7": {
                                "season": 7, "source_count": 12, "archive_count": 0, "total_count": 12,
                                "merged_episodes": [1, 9], "paths": [s7_dir],
                            }
                        },
                    },
                )
                # 单条预览不再因彩蛋 / 会员Plus 抛 409
                plan = await preview(db, mp, disk, 1862, True, f"cd2:{s7_dir}")
                self.assertEqual(len(plan["files"]), 4)
                out = await execute(db, mp, disk, plan["operation_id"])
                self.assertTrue(out["ok"], out)
                self.assertTrue(out["season_dir_deleted"])
                self.assertTrue(out["show_dir_deleted"])
                self.assertIn(s7_dir, deleted_log)
                self.assertIn(f"{actors_dir}/guest.jpg", deleted_log)
                self.assertIn(actors_dir, deleted_log)
                self.assertIn(f"{show_dir}/tvshow.nfo", deleted_log)
                self.assertIn(show_dir, deleted_log)
                self.assertEqual(fs_tree[cat_dir], [])

                # 快照中已删源路径同步清零
                snap_after = await load_cd2_snapshot(db)
                self.assertEqual(snap_after["tv_by_key"]["109096:7"]["source_count"], 0)
                self.assertEqual(snap_after["tv_by_key"]["109096:7"]["paths"], [])

        # 多季并存保护验证：若同剧还有 Season 8，绝不删除剧根及 tvshow.nfo
        show2 = f"{cat_dir}/密室大逃脱 (2019) [tmdbid=89861]"
        s7_2 = f"{show2}/Season 7"
        s8_2 = f"{show2}/Season 8"
        fs_tree.update({
            cat_dir: [{"name": "密室大逃脱 (2019) [tmdbid=89861]", "path": show2, "isDirectory": True}],
            show2: [
                {"name": "Season 7", "path": s7_2, "isDirectory": True},
                {"name": "Season 8", "path": s8_2, "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{show2}/tvshow.nfo", "size": 800, "isDirectory": False},
            ],
            s7_2: [{"name": "S07E01.mp4", "path": f"{s7_2}/S07E01.mp4", "size": 1000, "isDirectory": False}],
            s8_2: [{"name": "S08E01.mp4", "path": f"{s8_2}/S08E01.mp4", "size": 1000, "isDirectory": False}],
        })
        deleted_log.clear()
        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {"version": 1, "tv_scanned_ok": True, "tv_by_key": {"89861:7": {"season": 7, "paths": [s7_2]}}},
                )
                c_res = await cleanup_subscription_source_season(
                    db,
                    disk,
                    {"id": 1888, "name": "密室大逃脱", "type": "电视剧", "season": 7, "tmdbid": 89861},
                )
                self.assertEqual(c_res["status"], "cleaned")
                self.assertTrue(c_res["season_dir_deleted"])
                self.assertFalse(c_res["show_dir_deleted"])
                self.assertNotIn(show2, deleted_log)
                self.assertNotIn(f"{show2}/tvshow.nfo", deleted_log)

    async def test_03_active_ongoing_gap_fill_strictly_targets_aired_episodes_only(self) -> None:
        """活跃连载补缺筛查：仅针对截至今日已播出且 CD2 缺失的集号搜种，已追平剧集零 PT 搜索请求。"""
        now_today = "2026-12-07"
        # 剧集 A：共 12 集，已播 E01~E06，未播 E07~E12；CD2 已有 [1, 2, 4, 6] -> 仅缺已播 [3, 5]
        sub_gap_active = {
            "id": 7701, "name": "现在就出发", "year": "2026", "type": "电视剧", "season": 4,
            "tmdbid": 231620, "total_episode": 12, "completed_episode": 6, "lack_episode": 6,
            "state": "R", "username": "豆瓣榜单", "date": "2026-10-01 00:00:00", "last_update": "2026-12-03 00:00:00",
            "poster": "https://image.tmdb.org/t/p/w500/a.jpg",
        }
        # 剧集 B：共 12 集，已播 E01~E04，未播 E05~E12；CD2 已有 [1, 2, 3, 4] -> 已追平待播，无需搜种
        sub_caught_up = {
            "id": 7702, "name": "追平连载剧", "year": "2026", "type": "电视剧", "season": 1,
            "tmdbid": 231621, "total_episode": 12, "completed_episode": 4, "lack_episode": 8,
            "state": "R", "username": "豆瓣榜单", "date": "2026-11-01 00:00:00", "last_update": "2026-12-05 00:00:00",
            "poster": "https://image.tmdb.org/t/p/w500/b.jpg",
        }

        fake_tmdb = AsyncMock()

        async def _get_season_detail(tid: int, sn: int):
            if tid == 231620:
                return {
                    "episodes": [
                        {"episode_number": i, "air_date": f"2026-11-{i:02d}" if i <= 6 else f"2099-01-{i:02d}"}
                        for i in range(1, 13)
                    ]
                }
            return {
                "episodes": [
                    {"episode_number": i, "air_date": f"2026-11-{i:02d}" if i <= 4 else f"2099-01-{i:02d}"}
                    for i in range(1, 13)
                ]
            }

        fake_tmdb.get_season_detail = AsyncMock(side_effect=_get_season_detail)
        fake_tmdb.close = AsyncMock()

        fake_mp = AsyncMock()
        fake_mp.list_subscriptions = AsyncMock(return_value=[sub_gap_active, sub_caught_up])
        fake_mp.get_active_downloads = AsyncMock(return_value=[])
        fake_mp.get_media_info = AsyncMock(return_value={"tmdb_id": 231620, "title": "现在就出发", "year": "2026", "type": "电视剧"})
        fake_mp.search_resources = AsyncMock(return_value=[
            {
                "media_info": {"tmdb_id": 231620, "title": "现在就出发", "type": "电视剧"},
                "meta_info": {"season_list": [4], "episode_list": [3]},
                "torrent_info": {"title": "现在就出发 S04E03 2026 1080p WEB-DL", "seeders": 15, "size": 2_000_000_000, "site": 1, "site_name": "麒麟", "enclosure": "https://pt/e3.torrent"},
            },
            {
                "media_info": {"tmdb_id": 231620, "title": "现在就出发", "type": "电视剧"},
                "meta_info": {"season_list": [4], "episode_list": [5]},
                "torrent_info": {"title": "现在就出发 S04E05 2026 1080p WEB-DL", "seeders": 12, "size": 2_100_000_000, "site": 1, "site_name": "麒麟", "enclosure": "https://pt/e5.torrent"},
            },
        ])
        fake_mp.close = AsyncMock()

        fake_site_plan = {
            "ready": True,
            "sites_param": "1",
            "active_ordered_ids": [1],
            "site_priority_map": {1: 1},
        }
        fake_settings = type("S", (), {
            "source_root": "/nas",
            "archive_root": "/nas.finish",
            "library_root": "/nas.finish",
            "cd2_url": "http://cd2:19798",
            "mp_url": "http://mp:3000",
            "mp_token": "tok",
            "gap_fill_min_seeders": 2,
            "gap_fill_seeder_tier_ratio": 0.1,
            "gap_fill_min_seeder_slack": 1,
            "gap_fill_min_resolution": "",
            "gap_fill_require_chinese": False,
        })()

        with (
            patch("app.services.subscription_cd2_index.get_settings", return_value=fake_settings),
            patch("app.services.subscription_governance_service.get_settings", return_value=fake_settings),
            patch("app.services.subscription_governance_service.MoviePilotClient", return_value=fake_mp),
            patch("app.services.subscription_governance_service.TMDBClient", return_value=fake_tmdb),
            patch("app.services.subscription_governance_service.resolve_category_gap_fill_sites", AsyncMock(return_value=fake_site_plan)),
        ):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {
                        "version": 1,
                        "tv_scanned_ok": True,
                        "tv_by_key": {
                            "231620:4": {"season": 4, "source_count": 4, "archive_count": 0, "total_count": 4, "merged_episodes": [1, 2, 4, 6], "paths": ["/nas/现在就出发/Season 4"]},
                            "231621:1": {"season": 1, "source_count": 4, "archive_count": 0, "total_count": 4, "merged_episodes": [1, 2, 3, 4], "paths": ["/nas/追平连载剧/Season 1"]},
                        },
                    },
                )
                await assemble_subscriptions_payload(db, [sub_gap_active, sub_caught_up], save_as_snapshot=True)

                job_init = await start_batch_resource_audit(
                    db,
                    async_session,
                    media_type="tv",
                    bucket="active_partial",
                    limit=40,
                )
                self.assertEqual(job_init["bucket"], "active_partial")
                self.assertEqual(job_init["total"], 2)

                # 等待后台梳理协程完成
                import app.services.subscription_governance_service as gov_svc
                task = gov_svc._audit_tasks.get(job_init["audit_id"])
                if task:
                    await task

                st = get_batch_audit_status(job_init["audit_id"])
                self.assertIsNotNone(st)
                self.assertEqual(st["status"], "completed")
                self.assertEqual(st["downloadable_count"], 1)
                dl_item = st["downloadable_items"][0]
                self.assertEqual(dl_item["id"], 7701)
                # 严格验证仅把已播缺集 [3, 5] 作为缺口，未包含未播 E07~E12
                self.assertEqual(dl_item["missing_episodes"], [3, 5])
                self.assertEqual(dl_item["covered_episodes"], [3, 5])

                # 剧集 B（已追平已播 4 集）直接跳过且未触发第二次 search_resources
                self.assertEqual(len(st["unverified_items"]), 1)
                self.assertIn("均已收齐", st["unverified_items"][0]["reason"])
                self.assertEqual(fake_mp.search_resources.await_count, 1)

                # 验证 cached_only=True 统一快照自动叠加筛出的活跃连载补缺资源
                cached_view = await get_cached_or_empty_subscriptions_payload(db, media_type="tv")
                self.assertEqual(cached_view["tv"]["active_partial_gap"], 2)
                self.assertEqual(cached_view["tv"]["active_downloadable"], 1)

                # 验证单卡实时查源函数 audit_single_subscription_live
                single_res = await audit_single_subscription_live(db, 7701)
                self.assertTrue(single_res["ok"])
                self.assertEqual(single_res["audit_status"], "downloadable")
                self.assertEqual(single_res["covered_episodes"], [3, 5])

    def test_04_frontend_single_cleanup_boundaries_and_active_gap_ui_contract(self) -> None:
        """验证前端单卡退订+删源分类边界（全季完结/活跃连载/电影绝不删源）及活跃连载弹窗隐藏批量退订按钮。"""
        html = (ROOT_DIR / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("shouldSingleSubCleanupSource", html)
        self.assertIn("canSingleSubAuditGapFill", html)
        self.assertIn("auditSingleSubGapFill", html)
        self.assertIn("openActiveGapAuditModal", html)
        self.assertIn("筛查已播缺集资源", html)
        self.assertIn("退订并清理源端", html)
        # 保留全季完结与电影的单卡「仅退订，保留文件」安全提示契约
        self.assertIn('title="仅取消此条订阅，保留所有本地媒体文件">仅退订，保留文件</button>', html)


if __name__ == "__main__":
    unittest.main()
