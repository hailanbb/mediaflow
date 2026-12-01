"""v2.5.32 重点功能自动化回归测试:
1. 缺集数量大于 3 集优先整季包下载，<= 3 集优先省容量散集；
2. 删除源端（本季）时，无其他有效季直接删除 show_path 并在初检目录强制刷新，有其他有效季仅删除 season_path。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("MF_DATA_DIR", tempfile.mkdtemp(prefix="gap-fill-v2532-"))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.download_service import select_best_candidates
from app.api import source_discard
from test_v2586_discard_show_dir import FakeCD2, _file, _folder


def _cand(
    title: str,
    *,
    seeders: int,
    size: int,
    eps: list[int] | None = None,
    season: int = 1,
    site: int = 1,
    site_name: str = "TestSite",
    files: list[str] | None = None,
):
    torrent = {
        "title": title,
        "seeders": seeders,
        "size": size,
        "site": site,
        "site_name": site_name,
    }
    if files:
        torrent["files"] = [{"name": f, "size": size // len(files)} for f in files]
    media = {
        "tmdb_id": 303491,
        "type": "tv",
    }
    meta = {
        "title": title,
        "season": season,
        "episodes": eps or [],
        "episode_list": eps or [],
    }
    return {
        "torrent_info": torrent,
        "media_info": media,
        "meta_info": meta,
    }


class TestGapFillV2532(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False, class_=AsyncSession)

    async def asyncTearDown(self):
        await self.engine.dispose()

    def test_candidate_selection_prioritizes_season_pack_when_missing_greater_than_3(self):
        """缺集数量 > 3 集时，优先选择整季包；<= 3 集时优先散集省容量方案。"""
        # 散集候选 E01-E05
        standalone_candidates = [
            _cand("Show.S01E01.1080p", seeders=10, size=1_000_000_000, eps=[1]),
            _cand("Show.S01E02.1080p", seeders=10, size=1_000_000_000, eps=[2]),
            _cand("Show.S01E03.1080p", seeders=10, size=1_000_000_000, eps=[3]),
            _cand("Show.S01E04.1080p", seeders=10, size=1_000_000_000, eps=[4]),
            _cand("Show.S01E05.1080p", seeders=10, size=1_000_000_000, eps=[5]),
        ]
        # 整季包候选（覆盖全 10 集，带文件清单）
        season_pack_candidate = _cand(
            "Show.S01.Complete.1080p",
            seeders=15,
            size=8_000_000_000,
            eps=list(range(1, 11)),
            files=[f"Show.S01E{i:02d}.1080p.mkv" for i in range(1, 11)],
        )

        all_candidates = standalone_candidates + [season_pack_candidate]

        # 场景 1: 缺 4 集 (缺集数 > 3) -> 必须优先整季包
        missing_4_eps = [1, 2, 3, 4]
        plan_4 = select_best_candidates(
            all_candidates,
            needed=missing_4_eps,
            total=10,
            season=1,
            allow_season_pack=True,
        )
        self.assertEqual(len(plan_4), 1)
        cand, eps, is_pack = plan_4[0]
        self.assertTrue(is_pack, "缺 4 集 (>3集) 时应优先返回整季包")
        self.assertEqual(cand["torrent_info"]["title"], "Show.S01.Complete.1080p")

        # 场景 2: 缺 2 集 (缺集数 <= 3) -> 必须优先散集组合
        missing_2_eps = [1, 2]
        plan_2 = select_best_candidates(
            all_candidates,
            needed=missing_2_eps,
            total=10,
            season=1,
            allow_season_pack=True,
        )
        self.assertEqual(len(plan_2), 2)
        for _, _, is_pack in plan_2:
            self.assertFalse(is_pack, "缺 2 集 (<=3集) 时应优先返回省容量散集")

        # 场景 3: 缺 4 集但无整季包候选 -> 回退散集组合
        plan_fallback = select_best_candidates(
            standalone_candidates,
            needed=missing_4_eps,
            total=10,
            season=1,
            allow_season_pack=True,
        )
        self.assertEqual(len(plan_fallback), 4)
        for _, _, is_pack in plan_fallback:
            self.assertFalse(is_pack, "无整季包时应平滑回退至散集组合")

    async def _verify_delete_scope(self, has_second_season):
        settings = SimpleNamespace(source_root="/115/Library_incs/nas/电视剧", archive_root="/115/Media/电视剧",
                                   mp_url="", mp_token="")
        task_path = settings.source_root + "/香港剧集"
        show_path = task_path + "/大剧 (2025) [tmdbid=12345]"
        season = show_path + "/Season 1"
        second = show_path + "/Season 2"
        tree = {task_path: [_folder(show_path)], show_path: [_folder(season)],
                season: [_file(season + "/Show.S01E01.mkv")]}
        if has_second_season:
            tree[show_path].append(_folder(second))
            tree[second] = [_file(second + "/Show.S02E01.mkv")]
        disk = FakeCD2(tree)
        async with self.session_factory() as db:
            task = Task(id="t", name="香港剧集", source_path=task_path, status="completed")
            db.add(task)
            for n in ([1, 2] if has_second_season else [1]):
                db.add(SeasonRecord(id=f"s{n}", task_id="t", show_name="大剧", show_path=show_path,
                                    tmdb_id="12345", season_path=show_path+f"/Season {n}", season_number=n,
                                    status="download_needed", season_finished=True, total_episodes=2,
                                    local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[2]"))
            await db.commit()
            with (patch.object(source_discard, "CloudDrive2Client", return_value=disk),
                  patch.object(source_discard, "get_settings", return_value=settings)):
                preview = await source_discard.preview(source_discard.PreviewRequest(season_record_id="s1"), db)
                self.assertTrue(preview["ok"])
                data = preview["data"]
                self.assertEqual(data["will_delete_show_dir"], not has_second_season)
                self.assertEqual(data["target_delete_path"], season if has_second_season else show_path)
                self.assertEqual(data["task_source_path"], task_path)
                self.assertEqual(disk.deleted, [])
                before = len(disk.refreshed)
                result = await source_discard.execute(source_discard.ExecuteRequest(
                    season_record_id="s1", preview_token=data["preview_token"], confirm_abandon=True), db)
                self.assertTrue(result["ok"])
                self.assertEqual(disk.deleted, [season] if has_second_season else [season, show_path])
                self.assertIn(task_path, disk.refreshed[before:])
                self.assertEqual((await db.get(SeasonRecord, "s1")).status, "source_absent")
                if has_second_season:
                    self.assertIn(second, disk.tree)
                    self.assertEqual((await db.get(SeasonRecord, "s2")).status, "download_needed")

    async def test_delete_source_season_cascades_to_show_dir_when_no_other_seasons(self):
        await self._verify_delete_scope(False)

    async def test_delete_source_season_keeps_show_dir_when_other_active_seasons_exist(self):
        await self._verify_delete_scope(True)


if __name__ == "__main__":
    unittest.main()
