"""v2.6.4 媒体整理修复刮削与目录策略自动透传、目标季目录免重拷补刮削及目录安全边界验收测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v264_scrape_")
os.environ["MF_DATA_DIR"] = _TMP_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.clients.moviepilot import MoviePilotClient
from app.config import VERSION
from app.database import Base
from app.models.transfer_repair import TransferRepairItem
from app.services.transfer_repair_service import (
    execute_repair_plans,
    get_or_create_baseline,
    preview_repair_item,
    scrape_repair_target,
)


class ScrapeAwareMockMP:
    def __init__(self, *, scrape_cfg: bool = True):
        self.origin = "http://mock-mp:3000"
        self.version = "v2.15.6"
        self.scrape_cfg = scrape_cfg
        self.manual_calls: list[dict] = []
        self.scrape_calls: list[dict] = []
        self.storage_dirs: dict[tuple[str, str], list[dict]] = {
            (
                "local",
                "/video/downloads/电视剧/Show",
            ): [
                {
                    "name": "Show.S07E01.mp4",
                    "path": "/video/downloads/电视剧/Show/Show.S07E01.mp4",
                    "type": "file",
                    "size": 2 * 1024 * 1024 * 1024,
                    "storage": "local",
                }
            ],
            (
                "local",
                "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7",
            ): [
                {"name": "season.nfo", "type": "file", "size": 1024},
                {"name": "poster.jpg", "type": "file", "size": 204800},
                {"name": "密室大逃脱 - S07E01.mp4", "type": "file", "size": 2 * 1024 * 1024 * 1024},
                {"name": "密室大逃脱 - S07E01.nfo", "type": "file", "size": 1500},
                {"name": "密室大逃脱 - S07E01.jpg", "type": "file", "size": 180000},
            ],
            (
                "local",
                "/video/link/电影/科幻",
            ): [
                {"name": "星际孤影 (2024).mkv", "type": "file", "size": 8 * 1024 * 1024 * 1024},
                {"name": "星际孤影 (2024).nfo", "type": "file", "size": 1800},
            ],
        }

    async def get_system_version(self) -> str:
        return self.version

    async def get_transfer_queue(self) -> list[dict]:
        return []

    async def get_transfer_history_paginated(self, status=None, title=None, page=1, count=50):
        return {"total": 0, "list": []}

    async def list_storage_dir(self, storage: str, dir_path: str):
        norm = posixpath.normpath(str(dir_path).replace("\\", "/"))
        return True, list(self.storage_dirs.get((storage or "local", norm), [])), ""

    async def get_manual_target_path(self, fileitem, storage="local"):
        return {
            "success": True,
            "data": {
                "target_storage": "local",
                "target_path": "/video/link/电视剧",
                "transfer_type": "copy",
                "scrape": self.scrape_cfg,
                "library_type_folder": False,
                "library_category_folder": True,
            },
        }

    async def manual_transfer_v2(self, payload: dict):
        self.manual_calls.append(dict(payload))
        if payload.get("preview"):
            return {
                "success": True,
                "data": {
                    "items": [
                        {
                            "source": payload["fileitem"]["path"],
                            "target": "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/密室大逃脱 - S07E01.mp4",
                            "success": True,
                        }
                    ]
                },
            }
        return {"success": True, "data": {}}

    async def scrape_media_path(self, path: str, *, storage: str = "local", item_type: str = "dir"):
        self.scrape_calls.append({"path": path, "storage": storage, "item_type": item_type})
        return {"success": True, "message": f"{path} 刮削完成"}


class TestV264TransferRepairScrape(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = self.session_factory()

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def test_scrape_and_folder_flags_forwarded_from_target_path(self):
        """验证 preview 与 execute 均从 MP target-path 自动提取并透传 scrape / library_*_folder（覆盖上游默认 False）。"""
        self.assertGreaterEqual(tuple(int(x) for x in VERSION.split(".")), (2, 6, 4))
        for expected_scrape in (True, False):
            mp = ScrapeAwareMockMP(scrape_cfg=expected_scrape)
            # 本测试验证尚未落盘文件的预览与执行透传 scrape，先移除预置已落盘季目录避免触发 v2.6.24 防重拷短路结案
            mp.storage_dirs.pop(
                ("local", "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7"),
                None,
            )
            await get_or_create_baseline(self.db, mp)
            iid = f"item-scrape-{expected_scrape}"
            self.db.add(
                TransferRepairItem(
                    id=iid,
                    source_path="/video/downloads/电视剧/Show/Show.S07E01.mp4",
                    file_basename="Show.S07E01.mp4",
                    file_size=2 * 1024 * 1024 * 1024,
                    src_storage="local",
                    latest_history_id=108200,
                    title="密室大逃脱",
                    media_type="tv",
                    tmdb_id=89861,
                    season_number=7,
                    episode_numbers_json="[1]",
                    status="ready",
                    plan_json=json.dumps({"safe_to_execute": True, "episode_detail": "1"}),
                    plan_hash="h1",
                )
            )
            await self.db.commit()

            pv = await preview_repair_item(self.db, mp, iid)
            self.assertTrue(pv["ok"])
            self.assertIs(mp.manual_calls[-1]["scrape"], expected_scrape)
            self.assertIs(mp.manual_calls[-1]["library_type_folder"], False)
            self.assertIs(mp.manual_calls[-1]["library_category_folder"], True)

            mp.manual_calls.clear()
            ex = await execute_repair_plans(self.db, mp, [iid])
            self.assertTrue(ex["results"][0]["ok"])
            self.assertEqual(len(mp.manual_calls), 2)
            for call in mp.manual_calls:
                self.assertIs(call["scrape"], expected_scrape)
                self.assertIs(call["library_type_folder"], False)
                self.assertIs(call["library_category_folder"], True)

    async def test_scrape_repair_target_season_dir_vs_flat_category_safety(self):
        """季专属目录按 dir 补刮削并清点 NFO/图片；平铺分类目录严格退化为 file 单文件刮削防误扫整库。"""
        mp = ScrapeAwareMockMP(scrape_cfg=True)
        tv_item = TransferRepairItem(
            id="tv-landed",
            source_path="/src/a.mp4",
            target_path="/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/密室大逃脱 - S07E01.mp4",
            target_storage="local",
            title="密室大逃脱",
            media_type="tv",
            season_number=7,
            status="resolved",
            resolution_code="repaired",
        )
        flat_movie = TransferRepairItem(
            id="mv-flat",
            source_path="/src/m.mkv",
            target_path="/video/link/电影/科幻/星际孤影 (2024).mkv",
            target_storage="local",
            title="星际孤影",
            media_type="movie",
            status="resolved",
            resolution_code="repaired",
        )
        self.db.add_all([tv_item, flat_movie])
        await self.db.commit()

        res_tv = await scrape_repair_target(self.db, mp, "tv-landed")
        self.assertTrue(res_tv["ok"])
        self.assertEqual(res_tv["scrape_type"], "dir")
        self.assertEqual(res_tv["scrape_path"], "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7")
        self.assertEqual((res_tv["nfo_count"], res_tv["image_count"]), (2, 2))

        res_mv = await scrape_repair_target(self.db, mp, "mv-flat")
        self.assertTrue(res_mv["ok"])
        self.assertEqual(res_mv["scrape_type"], "file", "平铺分类目录严禁按 dir 整目录刮削！")
        self.assertEqual(res_mv["scrape_path"], "/video/link/电影/科幻/星际孤影 (2024).mkv")

    async def test_client_scrape_media_path_contract_and_ui_button(self):
        """验证 MoviePilotClient.scrape_media_path 原生 FileItem 请求体及前端补刮削按钮契约。"""
        client = MoviePilotClient()
        try:
            mock_resp = MagicMock()
            mock_resp.is_error = False
            mock_resp.json.return_value = {"success": True, "message": "ok"}
            client._client.post = AsyncMock(return_value=mock_resp)
            out = await client.scrape_media_path(
                "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7",
                storage="local",
                item_type="dir",
            )
            self.assertTrue(out["success"])
            call_args = client._client.post.await_args
            self.assertTrue(call_args.args[0].endswith("/api/v1/media/scrape/local"))
            self.assertEqual(
                call_args.kwargs["json"],
                {
                    "storage": "local",
                    "type": "dir",
                    "path": "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/",
                    "name": "Season 7",
                },
            )
        finally:
            await client.close()

        html = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("补刮削本组目录", html)
        self.assertIn("/api/moviepilot/transfer-repair/items/${itemId}/scrape", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
