"""MoviePilot 智能订阅运维双轨分离治理单元测试用例.

覆盖场景：
1. 电视剧订阅安全判定：
   - 全剧完结且全部入库 (total == current) -> 允许清理 (clean_eligible=True, confidence=high)
   - 活跃追更连载中 (近7天有更新，current < total) -> 绝对保护 (clean_eligible=False, confidence=low)
2. 电影订阅安全判定：
   - 完结已暂停且历史完成 -> 允许清理 (clean_eligible=True, confidence=high)
   - 活跃连载中/待映 -> 绝对拦截 (clean_eligible=False, confidence=low)
3. 媒体类型双轨过滤与统计 (media_type='tv' vs 'movie')。
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

if not os.environ.get("MF_DATA_DIR"):
    _tmp_data_dir = tempfile.mkdtemp(prefix="mf-test-mp-")
    os.environ["MF_DATA_DIR"] = _tmp_data_dir
    atexit.register(shutil.rmtree, _tmp_data_dir, True)

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding='utf-8')

from app.core.subscription_cleaner import diagnose_subscription, evaluate_subscriptions


class TestMoviePilotCleaner(unittest.TestCase):

    def test_01_tv_completed_safe_clean(self):
        """测试电视剧：全剧完结且集数已齐，允许安全清理."""
        sub = {
            "id": 101,
            "name": "漫长的季节",
            "type": "电视剧",
            "season": 1,
            "total_episode": 12,
            "completed_episode": 12,
            "state": "P",  # Paused (已完结)
            "date": "2024-01-01 00:00:00",
            "last_update": "2024-02-01 00:00:00",
        }
        item = diagnose_subscription(sub)
        self.assertTrue(item.clean_eligible)
        self.assertEqual(item.media_type, "tv")
        self.assertEqual(item.clean_confidence, "high")
        self.assertIn("完结", item.clean_rule_name)

    def test_02_tv_airing_protected(self):
        """测试电视剧：活跃连载追更中 (近3天有新集活动，8/24集)，坚决保护不清理."""
        now = datetime.now()
        recent_date = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        sub = {
            "id": 102,
            "name": "连载大剧",
            "type": "电视剧",
            "season": 1,
            "total_episode": 24,
            "completed_episode": 8,
            "state": "R",  # Running
            "date": recent_date,
            "last_update": recent_date,
        }
        item = diagnose_subscription(sub, now=now)
        self.assertFalse(item.clean_eligible)
        self.assertEqual(item.clean_confidence, "low")
        self.assertIn("连载", item.clean_reason)

    def test_03_movie_completed_safe_clean(self):
        """测试电影：已完结已暂停且历史完成，允许安全清理."""
        sub = {
            "id": 201,
            "name": "沙丘2 (Dune: Part Two)",
            "type": "电影",
            "state": "P",
            "date": "2024-03-01 00:00:00",
            "last_update": "2024-04-01 00:00:00",
        }
        item = diagnose_subscription(sub)
        self.assertTrue(item.clean_eligible)
        self.assertEqual(item.media_type, "movie")
        self.assertEqual(item.clean_confidence, "high")

    def test_04_movie_downloading_protected(self):
        """测试电影：新创建仍在下载中 (状态 R)，坚决拦截不清理."""
        now = datetime.now()
        recent_date = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        sub = {
            "id": 202,
            "name": "阿凡达3",
            "type": "电影",
            "state": "R",
            "date": recent_date,
            "last_update": recent_date,
        }
        item = diagnose_subscription(sub, now=now)
        self.assertFalse(item.clean_eligible)
        self.assertEqual(item.clean_confidence, "low")

    def test_05_evaluate_subscriptions_dual_track(self):
        """测试批量评估与双轨分离统计."""
        subs = [
            {"id": 1, "name": "剧A (完结)", "type": "电视剧", "season": 1, "total_episode": 10, "completed_episode": 10, "state": "P", "last_update": "2024-01-01 00:00:00"},
            {"id": 2, "name": "剧B (连载)", "type": "电视剧", "season": 1, "total_episode": 20, "completed_episode": 5, "state": "R", "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            {"id": 3, "name": "影C (完结)", "type": "电影", "state": "P", "last_update": "2024-01-01 00:00:00"},
            {"id": 4, "name": "影D (下载中)", "type": "电影", "state": "R", "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
        ]
        res = evaluate_subscriptions(subs)
        self.assertEqual(res["overall"]["total"], 4)
        self.assertEqual(res["overall"]["clean_eligible"], 2)  # 剧A 和 影C
        self.assertEqual(res["tv"]["total"], 2)
        self.assertEqual(res["movie"]["total"], 2)




from unittest.mock import AsyncMock, MagicMock, patch
from app.clients.moviepilot import (
    MoviePilotClient,
    has_recognized_media_info,
    parse_episode_str,
    parse_season_str,
)


class TestMoviePilotTransferHistory(unittest.TestCase):
    """MoviePilot 媒体整理（转移历史）解析与安全清理单元测试。"""

    def test_01_parse_season_str(self):
        self.assertEqual(parse_season_str("S01"), {1})
        self.assertEqual(parse_season_str("S01,S02"), {1, 2})
        self.assertEqual(parse_season_str("1"), {1})
        self.assertEqual(parse_season_str(""), set())
        self.assertEqual(parse_season_str(None), set())

    def test_02_parse_episode_str(self):
        self.assertEqual(parse_episode_str("E15"), {15})
        self.assertEqual(parse_episode_str("E01-E04"), {1, 2, 3, 4})
        self.assertEqual(parse_episode_str("第1-3集"), {1, 2, 3})
        self.assertEqual(parse_episode_str("14"), {14})
        self.assertEqual(parse_episode_str(""), set())
        self.assertEqual(parse_episode_str(None), set())

    def test_03_find_matching_transfer_history_season_pack(self):
        """测试整季补缺：应匹配出该季所有的历史转移记录以防跳过整理。"""
        import asyncio

        mock_records = [
            {"id": 1, "title": "香港探秘地图", "seasons": "S01", "episodes": "E01"},
            {"id": 2, "title": "香港探秘地图", "seasons": "S01", "episodes": "E02"},
            {"id": 3, "title": "香港探秘地图", "seasons": "S02", "episodes": "E01"},
        ]

        async def run():
            mp = MoviePilotClient()
            mp.get_all_transfer_history_for_title = AsyncMock(return_value=mock_records)
            # 整季匹配 (episodes=None)
            matched = await mp.find_transfer_history("香港探秘地图", season=1, episodes=None)
            self.assertEqual(len(matched), 2)
            self.assertEqual([m["id"] for m in matched], [1, 2])
            await mp.close()

        asyncio.run(run())

    def test_04_find_matching_transfer_history_single_episode(self):
        """测试部分集补缺：仅匹配重叠集号的历史记录，无关集数不匹配。"""
        import asyncio

        mock_records = [
            {"id": 1, "title": "香港探秘地图", "seasons": "S01", "episodes": "E14"},
            {"id": 2, "title": "香港探秘地图", "seasons": "S01", "episodes": "E15"},
            {"id": 3, "title": "香港探秘地图", "seasons": "S01", "episodes": "E01-E10"},
        ]

        async def run():
            mp = MoviePilotClient()
            mp.get_all_transfer_history_for_title = AsyncMock(return_value=mock_records)
            # 仅补 E14
            matched = await mp.find_transfer_history("香港探秘地图", season=1, episodes={14})
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["id"], 1)

            # 补 E05 和 E15
            matched2 = await mp.find_transfer_history("香港探秘地图", season=1, episodes={5, 15})
            self.assertEqual(len(matched2), 2)
            self.assertEqual([m["id"] for m in matched2], [2, 3])
            await mp.close()

        asyncio.run(run())

    def test_05_delete_transfer_history_strict_safety_invariants(self):
        """测试仅删除转移记录的安全红线：deletesrc 和 deletedest 必须绝对为 False！"""
        import asyncio

        async def run():
            mp = MoviePilotClient()
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"success": True}
            mock_resp.raise_for_status = MagicMock()

            captured_params = {}

            async def mock_request(method, url, params=None, json=None, headers=None):
                nonlocal captured_params
                captured_params = params
                return mock_resp

            mp._client.request = AsyncMock(side_effect=mock_request)

            ok = await mp.delete_transfer_history(8888, delete_src=False, delete_dest=False)
            self.assertTrue(ok)
            self.assertIn("deletesrc", captured_params)
            self.assertIn("deletedest", captured_params)
            # 绝对安全不变量验证：绝不能为 True
            self.assertFalse(captured_params["deletesrc"], "安全红线违背：deletesrc 必须为 False！")
            self.assertFalse(captured_params["deletedest"], "安全红线违背：deletedest 必须为 False！")

            await mp.close()

        asyncio.run(run())


class TestMoviePilotManualDownload(unittest.TestCase):
    """MoviePilot 资源站搜索与手动推送下载回归测试（修复关键词搜索空 media_info 触发 MP 500）。"""

    def test_01_has_recognized_media_info_guard(self):
        self.assertFalse(has_recognized_media_info(None))
        self.assertFalse(has_recognized_media_info({}))
        self.assertFalse(has_recognized_media_info({"title": "Girls Like Girls 2026 2160p ..."}))
        self.assertFalse(has_recognized_media_info({"title": "Girls Like Girls", "type": "未知"}))
        self.assertFalse(has_recognized_media_info({"title": "Girls Like Girls", "tmdb_id": 1397485}))
        self.assertTrue(has_recognized_media_info({"title": "互爱女孩", "type": "电影", "tmdb_id": 1397485}))
        self.assertTrue(has_recognized_media_info({"title": "无职转生", "type": "电视剧", "tmdb_id": 94664}))

    def test_02_client_recognize_and_download_without_media(self):
        import asyncio

        async def run():
            mp = MoviePilotClient()
            try:
                mp._get = AsyncMock(return_value={
                    "media_info": {"title": "互爱女孩", "type": "电影", "year": "2026", "tmdb_id": 1397485}
                })
                rec = await mp.recognize_media(
                    "Girls Like Girls 2026 2160p Peacock WEB-DL DDP 5.1 Atmos HDR10 H 265-CHDWEB",
                    subtitle="互爱女孩 /女孩喜欢女孩",
                )
                self.assertIsNotNone(rec)
                self.assertEqual(rec["tmdb_id"], 1397485)
                mp._get.assert_awaited_once_with(
                    "/api/v1/media/recognize",
                    title="Girls Like Girls 2026 2160p Peacock WEB-DL DDP 5.1 Atmos HDR10 H 265-CHDWEB",
                    subtitle="互爱女孩 /女孩喜欢女孩",
                )

                mp._get = AsyncMock(return_value={"media_info": None})
                self.assertIsNone(await mp.recognize_media("Unknown FLAC Album"))

                mp._post = AsyncMock(return_value={"success": True, "data": {"download_id": "abc"}})
                mp.require_preservation = AsyncMock()
                res = await mp.submit_download_without_media(
                    {"title": "Girls Like Girls 2026", "enclosure": "https://pt.test/dl/1"},
                    tmdb_id=1397485,
                    media_source="themoviedb",
                )
                self.assertTrue(res["success"])
                mp._post.assert_awaited_once_with(
                    "/api/v1/download/add",
                    json={
                        "torrent_in": {"title": "Girls Like Girls 2026", "enclosure": "https://pt.test/dl/1"},
                        "downloader": None,
                        "save_path": None,
                        "tmdbid": 1397485,
                        "media_source": "themoviedb",
                    },
                )
            finally:
                await mp.close()

        asyncio.run(run())

    def test_03_download_route_keyword_search_auto_recognizes_instead_of_fake_title(self):
        """复现场景：关键词搜索返回空 media_info，应自动 recognize 后带完整 media_info 提交，不再伪造 {"title": ...}。"""
        import asyncio
        from app.api.moviepilot import _DownloadRequest, download_resource

        async def run():
            recognized_media = {
                "type": "电影",
                "title": "互爱女孩",
                "en_title": "Girls Like Girls",
                "year": "2026",
                "tmdb_id": 1397485,
            }
            torrent_in = {
                "site": 4,
                "site_name": "彩虹岛",
                "title": "Girls Like Girls 2026 2160p Peacock WEB-DL DDP 5.1 Atmos HDR10 H 265-CHDWEB",
                "description": "互爱女孩 /女孩喜欢女孩 | 类型:剧情/爱情/同性 | 4K HDR10 | 英字",
                "enclosure": "https://pt.test/download?id=999",
            }
            fake_mp = AsyncMock()
            fake_mp.recognize_media = AsyncMock(return_value=recognized_media)
            fake_mp.submit_download = AsyncMock(return_value={"success": True, "data": {"download_id": "ok-1"}})
            fake_mp.submit_download_without_media = AsyncMock()
            fake_mp.close = AsyncMock()

            with patch("app.api.moviepilot._check_mp_configured"), patch(
                "app.api.moviepilot.MoviePilotClient", return_value=fake_mp
            ):
                resp = await download_resource(
                    _DownloadRequest(
                        title=torrent_in["title"],
                        subtitle=torrent_in["description"],
                        download_url=torrent_in["enclosure"],
                        media_info={},
                        torrent_info=torrent_in,
                        clean_transfer_history=False,
                    )
                )

            self.assertTrue(resp.ok)
            self.assertIn("互爱女孩 (2026)", resp.message)
            fake_mp.recognize_media.assert_awaited_once_with(
                torrent_in["title"], subtitle=torrent_in["description"]
            )
            fake_mp.submit_download.assert_awaited_once_with(recognized_media, torrent_in)
            fake_mp.submit_download_without_media.assert_not_awaited()

        asyncio.run(run())

    def test_04_download_route_falls_back_to_download_add_when_unrecognized(self):
        """若 recognize_media 无法识别，应降级调用 /api/v1/download/add，并在 MP 拒收时返回清晰引导文案。"""
        import asyncio
        from app.api.moviepilot import _DownloadRequest, download_resource

        async def run():
            torrent_in = {
                "title": "Girls Like Girls 2026 1080p BluRay",
                "enclosure": "https://pt.test/download?id=1001",
            }
            fake_mp = AsyncMock()
            fake_mp.recognize_media = AsyncMock(return_value=None)
            fake_mp.submit_download = AsyncMock()
            fake_mp.submit_download_without_media = AsyncMock(
                return_value={"success": True, "data": {"download_id": "ok-add"}}
            )
            fake_mp.close = AsyncMock()

            with patch("app.api.moviepilot._check_mp_configured"), patch(
                "app.api.moviepilot.MoviePilotClient", return_value=fake_mp
            ):
                resp = await download_resource(
                    _DownloadRequest(
                        title=torrent_in["title"],
                        download_url=torrent_in["enclosure"],
                        media_info=None,
                        torrent_info=torrent_in,
                    )
                )

            self.assertTrue(resp.ok)
            fake_mp.submit_download.assert_not_awaited()
            fake_mp.submit_download_without_media.assert_awaited_once_with(torrent_in)

            # 若 MP /download/add 也返回无法识别媒体信息，则提示改用 TMDB ID 搜索
            fake_mp2 = AsyncMock()
            fake_mp2.recognize_media = AsyncMock(return_value=None)
            fake_mp2.submit_download_without_media = AsyncMock(side_effect=RuntimeError("无法识别媒体信息"))
            fake_mp2.close = AsyncMock()
            with patch("app.api.moviepilot._check_mp_configured"), patch(
                "app.api.moviepilot.MoviePilotClient", return_value=fake_mp2
            ):
                resp2 = await download_resource(
                    _DownloadRequest(
                        title="Unknown FLAC Album",
                        download_url="https://pt.test/download?id=1002",
                        media_info={},
                        torrent_info={"title": "Unknown FLAC Album", "enclosure": "https://pt.test/download?id=1002"},
                    )
                )
            self.assertFalse(resp2.ok)
            self.assertIn("无法识别媒体信息", resp2.message)
            self.assertIn("TMDB ID", resp2.message)

        asyncio.run(run())

    def test_05_download_route_preserves_complete_media_and_explicit_id(self):
        """自带完整 media_info 直接提交 /download/；仅带 tmdb_id 缺 type 时走 /download/add 精准透传 ID。"""
        import asyncio
        from app.api.moviepilot import _DownloadRequest, download_resource

        async def run():
            complete_media = {"type": "电影", "title": "互爱女孩", "tmdb_id": 1397485}
            torrent_in = {"title": "Girls Like Girls 2026", "enclosure": "https://pt.test/dl/2"}
            fake_mp = AsyncMock()
            fake_mp.recognize_media = AsyncMock()
            fake_mp.submit_download = AsyncMock(return_value={"success": True})
            fake_mp.submit_download_without_media = AsyncMock()
            fake_mp.close = AsyncMock()

            with patch("app.api.moviepilot._check_mp_configured"), patch(
                "app.api.moviepilot.MoviePilotClient", return_value=fake_mp
            ):
                resp = await download_resource(
                    _DownloadRequest(
                        title=torrent_in["title"],
                        download_url=torrent_in["enclosure"],
                        media_info=complete_media,
                        torrent_info=torrent_in,
                    )
                )
            self.assertTrue(resp.ok)
            fake_mp.recognize_media.assert_not_awaited()
            fake_mp.submit_download.assert_awaited_once_with(complete_media, torrent_in)

            # 仅带 tmdb_id 缺 type
            fake_mp_id = AsyncMock()
            fake_mp_id.recognize_media = AsyncMock()
            fake_mp_id.submit_download = AsyncMock()
            fake_mp_id.submit_download_without_media = AsyncMock(return_value={"success": True})
            fake_mp_id.close = AsyncMock()
            with patch("app.api.moviepilot._check_mp_configured"), patch(
                "app.api.moviepilot.MoviePilotClient", return_value=fake_mp_id
            ):
                resp_id = await download_resource(
                    _DownloadRequest(
                        title=torrent_in["title"],
                        download_url=torrent_in["enclosure"],
                        media_info={"tmdb_id": 1397485},
                        torrent_info=torrent_in,
                    )
                )
            self.assertTrue(resp_id.ok)
            fake_mp_id.recognize_media.assert_not_awaited()
            fake_mp_id.submit_download.assert_not_awaited()
            fake_mp_id.submit_download_without_media.assert_awaited_once_with(
                torrent_in,
                tmdb_id=1397485,
                douban_id=None,
                media_source=None,
                media_id=None,
            )

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
