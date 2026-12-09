"""专项验收：媒体整理修复「已解决」自动补刮削闭环、近 3/7/30 天筛选与手动/全部清除防回灌。"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.transfer_repair import TransferRepairBaseline, TransferRepairItem
from app.services.transfer_repair_service import (
    delete_repair_items_batch,
    get_repair_items,
    get_repair_summary,
    run_transfer_repair_tick,
    scan_new_failures,
    verify_inflight_items,
    verify_repair_item,
)


class FakeMPForResolvedAutoScrape:
    """模拟 MoviePilot 存储、历史与补刮削接口，用于验收自动补刮削与防回灌清除。"""

    def __init__(self) -> None:
        self.origin = "https://mp.local.test"
        self.scrape_calls: list[dict] = []
        self.fail_next_scrape: bool = False
        self.history_records: list[dict] = []
        self.storage_dirs: dict[tuple[str, str], list[dict]] = {}

    async def close(self) -> None:
        return None

    async def get_system_version(self) -> str:
        return "v2.15.6"

    async def get_transfer_queue(self) -> list[dict]:
        return []

    async def get_transfer_history_paginated(self, page=1, count=50, status=None, title=None):
        rows = [
            r
            for r in self.history_records
            if (status is None or r.get("status") == status)
            and (not title or title in str(r.get("title") or ""))
        ]
        rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
        s = (page - 1) * count
        return {"total": len(rows), "list": rows[s : s + count]}

    async def list_storage_dir(self, storage: str, dir_path: str):
        norm = posixpath.normpath(str(dir_path).replace("\\", "/"))
        return True, list(self.storage_dirs.get((storage or "local", norm), [])), ""

    async def scrape_media_path(self, path: str, *, storage: str = "local", item_type: str = "dir"):
        self.scrape_calls.append({"path": path, "storage": storage, "item_type": item_type})
        if self.fail_next_scrape:
            self.fail_next_scrape = False
            return {"success": False, "message": "MP 暂时繁忙"}
        # 模拟补刮削后在对应目录生成 NFO 与图片
        if item_type == "dir":
            norm_dir = posixpath.normpath(str(path).replace("\\", "/"))
            entries = list(self.storage_dirs.get((storage or "local", norm_dir), []))
            names = {e["name"] for e in entries}
            for e in list(entries):
                stem, ext = posixpath.splitext(e["name"])
                if ext.lower() in (".mkv", ".mp4"):
                    if f"{stem}.nfo" not in names:
                        entries.append({"name": f"{stem}.nfo", "type": "file", "size": 1200})
                        names.add(f"{stem}.nfo")
                    if f"{stem}-thumb.jpg" not in names:
                        entries.append({"name": f"{stem}-thumb.jpg", "type": "file", "size": 64000})
                        names.add(f"{stem}-thumb.jpg")
            if "poster.jpg" not in names:
                entries.append({"name": "poster.jpg", "type": "file", "size": 120000})
            self.storage_dirs[(storage or "local", norm_dir)] = entries
        else:
            norm_dir = posixpath.dirname(posixpath.normpath(str(path).replace("\\", "/")))
            stem = posixpath.splitext(posixpath.basename(path))[0]
            entries = list(self.storage_dirs.get((storage or "local", norm_dir), []))
            entries.append({"name": f"{stem}.nfo", "type": "file", "size": 1500})
            entries.append({"name": f"{stem}-poster.jpg", "type": "file", "size": 88000})
            self.storage_dirs[(storage or "local", norm_dir)] = entries
        return {"success": True, "message": f"{path} 刮削完成"}


class TestResolvedAutoScrapeAndCleanup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _seed_baseline(self, db: AsyncSession, baseline_id: int = 2000, last_scanned: int = 2050) -> TransferRepairBaseline:
        b = TransferRepairBaseline(
            mp_origin="https://mp.local.test",
            baseline_history_id=baseline_id,
            baseline_status="active",
            last_scanned_history_id=last_scanned,
            last_scanned_at=datetime.now(timezone.utc),
            config_json=json.dumps(
                {
                    "scan_cursor": {
                        "latest_checked_id": last_scanned,
                        "pending_gaps": [],
                        "seen_history_ids": [],
                        "last_total": 0,
                        "last_head_only": False,
                    }
                },
                ensure_ascii=False,
            ),
        )
        db.add(b)
        await db.commit()
        return b

    async def test_01_verify_inflight_auto_scrapes_season_dir_once_and_flat_movie_as_file(self) -> None:
        """同季多集核验落地自动按季目录去重补刮削 1 次，平铺分类电影严格退化为单文件自动补刮削。"""
        mp = FakeMPForResolvedAutoScrape()
        season_dir = "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7"
        flat_movie_dir = "/video/link/电影/科幻"
        mp.storage_dirs[("local", season_dir)] = [
            {"name": "密室大逃脱 - S07E01.mp4", "type": "file", "size": 2_000_000_000},
            {"name": "密室大逃脱 - S07E02.mp4", "type": "file", "size": 2_100_000_000},
        ]
        mp.storage_dirs[("local", flat_movie_dir)] = [
            {"name": "星际孤影 (2026).mkv", "type": "file", "size": 8_000_000_000},
        ]

        async with self.session_factory() as db:
            await self._seed_baseline(db)
            db.add_all(
                [
                    TransferRepairItem(
                        id="ep-1",
                        source_path="/src/Show.S07E01.mp4",
                        file_basename="Show.S07E01.mp4",
                        src_storage="local",
                        target_storage="local",
                        target_path=f"{season_dir}/密室大逃脱 - S07E01.mp4",
                        latest_history_id=2010,
                        title="密室大逃脱",
                        media_type="tv",
                        season_number=7,
                        episode_numbers_json="[1]",
                        status="verifying",
                    ),
                    TransferRepairItem(
                        id="ep-2",
                        source_path="/src/Show.S07E02.mp4",
                        file_basename="Show.S07E02.mp4",
                        src_storage="local",
                        target_storage="local",
                        target_path=f"{season_dir}/密室大逃脱 - S07E02.mp4",
                        latest_history_id=2011,
                        title="密室大逃脱",
                        media_type="tv",
                        season_number=7,
                        episode_numbers_json="[2]",
                        status="verifying",
                    ),
                    TransferRepairItem(
                        id="mv-flat",
                        source_path="/src/Movie.2026.mkv",
                        file_basename="Movie.2026.mkv",
                        src_storage="local",
                        target_storage="local",
                        target_path=f"{flat_movie_dir}/星际孤影 (2026).mkv",
                        latest_history_id=2012,
                        title="星际孤影",
                        media_type="movie",
                        status="verifying",
                    ),
                ]
            )
            await db.commit()

            res = await verify_inflight_items(db, mp)
            self.assertEqual(res["resolved"], 3)
            self.assertEqual(res["auto_scraped"], 2)

            # 同季 2 集只刮 1 次 dir，平铺电影严格按 file 刮 1 次
            self.assertEqual(len(mp.scrape_calls), 2)
            by_type = {c["item_type"]: c for c in mp.scrape_calls}
            self.assertEqual(by_type["dir"]["path"], season_dir)
            self.assertEqual(by_type["file"]["path"], f"{flat_movie_dir}/星际孤影 (2026).mkv")

            for iid in ("ep-1", "ep-2"):
                it = await db.get(TransferRepairItem, iid)
                self.assertEqual(it.status, "resolved")
                ver = json.loads(it.verification_json)
                self.assertEqual(ver["auto_scrape_status"], "completed")
                self.assertTrue(ver["auto_scraped"])
                self.assertEqual(ver["nfo_count"], 2)
                self.assertEqual(ver["image_count"], 3)

            mv = await db.get(TransferRepairItem, "mv-flat")
            mv_ver = json.loads(mv.verification_json)
            self.assertEqual(mv_ver["auto_scrape_status"], "completed")
            self.assertEqual(mv_ver["scrape_type"], "file")
            self.assertGreaterEqual(mv_ver["nfo_count"], 1)

    async def test_02_auto_scrape_skips_complete_or_disabled_config(self) -> None:
        """元数据已齐全或目录显式 scrape=False 时不重复调用 MP 补刮削。"""
        mp = FakeMPForResolvedAutoScrape()
        done_dir = "/video/link/电视剧/剧集/好剧 (2026) [tmdbid=101]/Season 1"
        no_scrape_dir = "/video/link/电视剧/剧集/免刮剧 (2026) [tmdbid=102]/Season 1"
        mp.storage_dirs[("local", done_dir)] = [
            {"name": "好剧 - S01E01.mkv", "type": "file", "size": 2_000_000_000},
            {"name": "好剧 - S01E01.nfo", "type": "file", "size": 1200},
            {"name": "好剧 - S01E01-thumb.jpg", "type": "file", "size": 50000},
        ]
        mp.storage_dirs[("local", no_scrape_dir)] = [
            {"name": "免刮剧 - S01E01.mkv", "type": "file", "size": 2_000_000_000},
        ]

        async with self.session_factory() as db:
            await self._seed_baseline(db)
            db.add_all(
                [
                    TransferRepairItem(
                        id="already-meta",
                        source_path="/src/a.mkv",
                        src_storage="local",
                        target_storage="local",
                        target_path=f"{done_dir}/好剧 - S01E01.mkv",
                        latest_history_id=2020,
                        title="好剧",
                        media_type="tv",
                        season_number=1,
                        status="verifying",
                    ),
                    TransferRepairItem(
                        id="scrape-false",
                        source_path="/src/b.mkv",
                        src_storage="local",
                        target_storage="local",
                        target_path=f"{no_scrape_dir}/免刮剧 - S01E01.mkv",
                        latest_history_id=2021,
                        title="免刮剧",
                        media_type="tv",
                        season_number=1,
                        status="verifying",
                        plan_json=json.dumps({"scrape": False}),
                    ),
                ]
            )
            await db.commit()

            r1 = await verify_repair_item(db, mp, "already-meta")
            r2 = await verify_repair_item(db, mp, "scrape-false")
            self.assertEqual(r1["status"], "resolved")
            self.assertEqual(r2["status"], "resolved")
            self.assertEqual(len(mp.scrape_calls), 0)

            v1 = json.loads((await db.get(TransferRepairItem, "already-meta")).verification_json)
            v2 = json.loads((await db.get(TransferRepairItem, "scrape-false")).verification_json)
            self.assertEqual(v1["auto_scrape_status"], "already_complete")
            self.assertEqual(v2["auto_scrape_status"], "skipped_by_config")

    async def test_03_auto_scrape_failure_does_not_block_resolve_and_tick_retries(self) -> None:
        """补刮削瞬态失败不影响落地结案，后台调度心跳自动兜底补刮成功。"""
        mp = FakeMPForResolvedAutoScrape()
        mp.fail_next_scrape = True
        season_dir = "/video/link/电视剧/剧集/测试剧 (2026) [tmdbid=203]/Season 1"
        mp.storage_dirs[("local", season_dir)] = [
            {"name": "测试剧 - S01E01.mkv", "type": "file", "size": 1_800_000_000},
        ]

        async with self.session_factory() as db:
            await self._seed_baseline(db)
            db.add(
                TransferRepairItem(
                    id="retry-scrape",
                    source_path="/src/r.mkv",
                    src_storage="local",
                    target_storage="local",
                    target_path=f"{season_dir}/测试剧 - S01E01.mkv",
                    latest_history_id=2030,
                    title="测试剧",
                    media_type="tv",
                    season_number=1,
                    status="verifying",
                )
            )
            await db.commit()

            r1 = await verify_repair_item(db, mp, "retry-scrape")
            self.assertEqual(r1["status"], "resolved")
            it = await db.get(TransferRepairItem, "retry-scrape")
            v1 = json.loads(it.verification_json)
            self.assertEqual(v1["auto_scrape_status"], "failed")
            self.assertEqual(v1["auto_scrape_attempts"], 1)

            # 后台心跳自动重试补刮
            tick = await run_transfer_repair_tick(db, mp)
            self.assertEqual(tick["auto_scraped"], 1)
            await db.refresh(it)
            v2 = json.loads(it.verification_json)
            self.assertEqual(v2["auto_scrape_status"], "completed")
            self.assertIsNotNone(v2.get("scraped_at"))

    async def test_04_resolved_days_filter_and_summary_counts(self) -> None:
        """已解决标签精确支持近 3 天 / 7 天 / 30 天 / 全部筛选及汇总计数。"""
        now = datetime.now(timezone.utc)
        async with self.session_factory() as db:
            await self._seed_baseline(db)
            db.add_all(
                [
                    TransferRepairItem(
                        id="res-1d",
                        source_path="/src/1d.mkv",
                        file_basename="1d.mkv",
                        latest_history_id=2104,
                        title="昨天电影",
                        media_type="movie",
                        status="resolved",
                        resolution_code="repaired",
                        resolved_at=now - timedelta(days=1),
                    ),
                    TransferRepairItem(
                        id="res-5d",
                        source_path="/src/5d.mkv",
                        file_basename="5d.mkv",
                        latest_history_id=2103,
                        title="五天前电影",
                        media_type="movie",
                        status="resolved",
                        resolution_code="repaired",
                        resolved_at=now - timedelta(days=5),
                    ),
                    TransferRepairItem(
                        id="res-15d",
                        source_path="/src/15d.mkv",
                        file_basename="15d.mkv",
                        latest_history_id=2102,
                        title="半月前电影",
                        media_type="movie",
                        status="resolved",
                        resolution_code="already_present_verified",
                        resolved_at=now - timedelta(days=15),
                    ),
                    TransferRepairItem(
                        id="res-45d",
                        source_path="/src/45d.mkv",
                        file_basename="45d.mkv",
                        latest_history_id=2101,
                        title="老历史电影",
                        media_type="movie",
                        status="resolved",
                        resolution_code="already_archived_verified",
                        resolved_at=now - timedelta(days=45),
                    ),
                ]
            )
            await db.commit()

            summary = await get_repair_summary(db)
            c = summary["counts"]
            self.assertEqual(c["resolved_total"], 4)
            self.assertEqual(c["resolved_3d"], 1)
            self.assertEqual(c["resolved_7d"], 2)
            self.assertEqual(c["resolved_30d"], 3)

            r3 = await get_repair_items(db, tab="resolved", group_by="none", days=3)
            r7 = await get_repair_items(db, tab="resolved", group_by="none", days=7)
            r30 = await get_repair_items(db, tab="resolved", group_by="none", days=30)
            r_all = await get_repair_items(db, tab="resolved", group_by="none", days=None)

            self.assertEqual([x["id"] for x in r3["items"]], ["res-1d"])
            self.assertEqual([x["id"] for x in r7["items"]], ["res-1d", "res-5d"])
            self.assertEqual([x["id"] for x in r30["items"]], ["res-1d", "res-5d", "res-15d"])
            self.assertEqual([x["id"] for x in r_all["items"]], ["res-1d", "res-5d", "res-15d", "res-45d"])
            self.assertTrue(all(x.get("resolved_at") for x in r_all["items"]))

    async def test_05_delete_resolved_selected_filtered_all_and_no_reimport(self) -> None:
        """支持已解决勾选删除、按近 N 天清除与全部清除，且已删历史 ID 沉淀防回灌。"""
        now = datetime.now(timezone.utc)
        mp = FakeMPForResolvedAutoScrape()
        mp.history_records = [
            {
                "id": 2201,
                "status": False,
                "title": "旧已解决A",
                "type": "电影",
                "src": "/video/downloads/电影/OldResolvedA.mkv",
                "src_storage": "local",
                "errmsg": "copy 失败",
                "date": "2026-11-01 10:00:00",
            },
            {
                "id": 2202,
                "status": False,
                "title": "近三天已解决B",
                "type": "电影",
                "src": "/video/downloads/电影/RecentResolvedB.mkv",
                "src_storage": "local",
                "errmsg": "copy 失败",
                "date": "2026-12-08 10:00:00",
            },
        ]

        async with self.session_factory() as db:
            await self._seed_baseline(db, baseline_id=2200, last_scanned=2200)
            db.add_all(
                [
                    TransferRepairItem(
                        id="res-old",
                        source_path="/video/downloads/电影/OldResolvedA.mkv",
                        file_basename="OldResolvedA.mkv",
                        latest_history_id=2201,
                        mp_history_ids_json="[2201]",
                        title="旧已解决A",
                        media_type="movie",
                        status="resolved",
                        resolution_code="repaired",
                        resolved_at=now - timedelta(days=40),
                    ),
                    TransferRepairItem(
                        id="res-recent-1",
                        source_path="/video/downloads/电影/RecentResolvedB.mkv",
                        file_basename="RecentResolvedB.mkv",
                        latest_history_id=2202,
                        mp_history_ids_json="[2202]",
                        title="近三天已解决B",
                        media_type="movie",
                        status="resolved",
                        resolution_code="repaired",
                        resolved_at=now - timedelta(days=2),
                    ),
                    TransferRepairItem(
                        id="res-recent-2",
                        source_path="/video/downloads/电影/RecentResolvedC.mkv",
                        file_basename="RecentResolvedC.mkv",
                        latest_history_id=2203,
                        mp_history_ids_json="[2203]",
                        title="近七天已解决C",
                        media_type="movie",
                        status="resolved",
                        resolution_code="repaired",
                        resolved_at=now - timedelta(days=5),
                    ),
                    TransferRepairItem(
                        id="ready-keep",
                        source_path="/video/downloads/电影/KeepPending.mkv",
                        file_basename="KeepPending.mkv",
                        latest_history_id=2204,
                        mp_history_ids_json="[2204]",
                        title="待处理保留",
                        media_type="movie",
                        status="ready",
                    ),
                ]
            )
            await db.commit()

            # 1) 勾选删除：误传 ready-keep 自动忽略
            d_sel = await delete_repair_items_batch(
                db, scope="resolved_selected", item_ids=["res-recent-1", "ready-keep"]
            )
            self.assertTrue(d_sel["ok"])
            self.assertEqual(d_sel["deleted"], 1)
            self.assertEqual(d_sel["resolved_deleted"], 1)
            self.assertEqual(d_sel["ignored"], 1)

            # 2) 按近 7 天清除：只删 res-recent-2，保留 40 天前的 res-old
            d_7d = await delete_repair_items_batch(db, scope="resolved_all", days=7)
            self.assertEqual(d_7d["deleted"], 1)
            self.assertIsNotNone(await db.get(TransferRepairItem, "res-old"))

            # 3) 全部清除：清空剩余 res-old，保留 ready-keep
            d_all = await delete_repair_items_batch(db, scope="resolved_all")
            self.assertEqual(d_all["deleted"], 1)
            remaining = [x.id for x in (await db.execute(select(TransferRepairItem))).scalars().all()]
            self.assertEqual(remaining, ["ready-keep"])

            # 4) 再次扫描：已清除的历史 ID 绝不回灌
            scan_res = await scan_new_failures(db, mp, max_pages=2, page_size=50)
            self.assertEqual(scan_res["new_failures_found"], 0)


if __name__ == "__main__":
    unittest.main()
