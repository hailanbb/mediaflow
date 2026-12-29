"""v2.5.89 归档源端剧根 SVG 矢量刮削资产补齐收尾与未知附件待处理留痕专项回归测试。"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath("."))

_TMP_DIR = tempfile.mkdtemp(prefix="mf-v2589-")
atexit.register(shutil.rmtree, _TMP_DIR, True)
os.environ.update(
    MF_DATA_DIR=_TMP_DIR,
    MF_SOURCE_ROOT="/115/Library_incs/nas",
    MF_ARCHIVE_ROOT="/115/Library_incs/nas.finish",
    MF_LIBRARY_ROOT="/115/Library_incs/nas.finish",
    MF_AUTH_TOKEN="fixture",
)

import httpx
from app.core.auxiliary_inventory import is_disposable_legacy_aux_file, is_standard_scrape_asset
from app.core.season_classifier import classify_single_record


class _FakeCD2:
    def __init__(self, tree: dict[str, list[dict]]) -> None:
        self.entries = {k.rstrip("/"): [dict(x) for x in v] for k, v in tree.items()}
        self.deleted: list[str] = []

    async def mkdir(self, path: str) -> dict:
        p = path.rstrip("/")
        self.entries.setdefault(p, [])
        parent, bname = p.rsplit("/", 1)
        if parent in self.entries and not any(x["name"] == bname for x in self.entries[parent]):
            self.entries[parent].append({"name": bname, "path": p, "isDirectory": True, "size": 0})
        return {"success": True}

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        p = path.rstrip("/")
        if p not in self.entries:
            return []
        return [dict(x) for x in self.entries[p]]

    async def move_file(self, src: str, dst_parent: str, *, skip_existing: bool = False) -> dict:
        s = src.rstrip("/")
        dp = dst_parent.rstrip("/")
        await self.mkdir(dp)
        s_parent, s_name = s.rsplit("/", 1)
        if s in self.entries:
            new_dir = f"{dp}/{s_name}"
            self.entries[new_dir] = [
                {**c, "path": f"{new_dir}/{c['name']}"} for c in self.entries.pop(s, [])
            ]
            if s_parent in self.entries:
                self.entries[s_parent] = [x for x in self.entries[s_parent] if x["path"] != s]
            if not any(x["name"] == s_name for x in self.entries[dp]):
                self.entries[dp].append({"name": s_name, "path": new_dir, "isDirectory": True, "size": 0})
            return {"success": True, "resultFilePaths": [new_dir]}

        if s_parent in self.entries:
            found = next((x for x in self.entries[s_parent] if x["path"] == s), None)
            if found:
                exists = any(x["name"].casefold() == s_name.casefold() for x in self.entries[dp])
                if exists and skip_existing:
                    return {"success": True, "resultFilePaths": []}
                self.entries[s_parent] = [x for x in self.entries[s_parent] if x["path"] != s]
                self.entries[dp].append({**found, "path": f"{dp}/{s_name}"})
        return {"success": True, "resultFilePaths": [f"{dp}/{s_name}"]}

    async def delete_file(self, path: str) -> dict:
        p = path.rstrip("/")
        self.deleted.append(p)
        self.entries.pop(p, None)
        parent = p.rsplit("/", 1)[0]
        if parent in self.entries:
            self.entries[parent] = [x for x in self.entries[parent] if x["path"] != p]
        return {"success": True}

    async def close(self) -> None:
        pass


class TestV2589SvgScrapeAndShellFollowup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from app.config import get_settings
        get_settings.cache_clear()
        from app.database import Base, engine, init_db
        from app.main import app

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await init_db()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture",
            headers={"Authorization": "Bearer fixture"},
        )

    async def asyncTearDown(self) -> None:
        from app.database import engine
        await self.http.aclose()
        await engine.dispose()

    def test_01_svg_and_extended_scrape_assets_recognized(self) -> None:
        for name in (
            "logo.svg",
            "clearlogo.svg",
            "banner.svg",
            "characterart.png",
            "keyart.jpg",
            "season01-poster.jpg",
            "season-specials-poster.png",
            "tvshow-logo.svg",
            "series.xml",
        ):
            self.assertTrue(is_standard_scrape_asset(name), name)
            self.assertTrue(is_disposable_legacy_aux_file(name), name)
        # 分集缩略图不属于剧根/季级公共刮削，严禁误判
        self.assertFalse(is_standard_scrape_asset("S01E01-thumb.jpg"))
        self.assertFalse(is_standard_scrape_asset("Show - S01E02-poster.jpg"))

    async def test_02_mackerel_can_tmdbid_315209_archives_logo_svg_and_cleans_source_root(self) -> None:
        """真实场景复现：鲭鱼罐头，飞向宇宙 [tmdbid=315209] 含 logo.svg 时正常补齐至归档剧根并彻底清理源剧根。"""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        dst_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        src_show = f"{src_cat}/鲭鱼罐头，飞向宇宙 (2026) [tmdbid=315209]"
        dst_show = f"{dst_cat}/鲭鱼罐头，飞向宇宙 (2026) [tmdbid=315209]"
        src_s1 = f"{src_show}/Season 1"
        dst_s1 = f"{dst_show}/Season 1"

        async with async_session() as db:
            db.add(Task(id="t_jp", name="日本剧集", source_path=src_cat, status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_315209",
                    task_id="t_jp",
                    show_name="鲭鱼罐头，飞向宇宙 (2026) [tmdbid=315209]",
                    show_path=src_show,
                    tmdb_id="315209",
                    season_number=1,
                    season_path=src_s1,
                    archive_target_path=dst_s1,
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    missing_episodes_json="[]",
                    duplicate_episodes_json="[]",
                    status="archive_ready",
                    season_finished=True,
                )
            )
            await db.commit()

        disk = _FakeCD2({
            src_cat: [{"name": "鲭鱼罐头，飞向宇宙 (2026) [tmdbid=315209]", "path": src_show, "isDirectory": True, "size": 0}],
            src_show: [
                {"name": "Season 1", "path": src_s1, "isDirectory": True, "size": 0},
                {"name": "logo.svg", "path": f"{src_show}/logo.svg", "isDirectory": False, "size": 24069},
                {"name": "poster.jpg", "path": f"{src_show}/poster.jpg", "isDirectory": False, "size": 390539},
                {"name": "season01-poster.jpg", "path": f"{src_show}/season01-poster.jpg", "isDirectory": False, "size": 729930},
                {"name": "tvshow.nfo", "path": f"{src_show}/tvshow.nfo", "isDirectory": False, "size": 3308},
            ],
            src_s1: [
                {"name": "Saba.S01E01.mkv", "path": f"{src_s1}/Saba.S01E01.mkv", "isDirectory": False, "size": 500_000},
                {"name": "Saba.S01E02.mkv", "path": f"{src_s1}/Saba.S01E02.mkv", "isDirectory": False, "size": 500_000},
            ],
            dst_cat: [{"name": "鲭鱼罐头，飞向宇宙 (2026) [tmdbid=315209]", "path": dst_show, "isDirectory": True, "size": 0}],
            dst_show: [
                {"name": "backdrop.jpg", "path": f"{dst_show}/backdrop.jpg", "isDirectory": False, "size": 388532},
                {"name": "fanart.jpg", "path": f"{dst_show}/fanart.jpg", "isDirectory": False, "size": 1522543},
            ],
        })

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            ids = {"season_record_ids": ["rec_315209"]}
            prev = (await self.http.post("/api/archive/preview", json=ids)).json()
            self.assertTrue(prev["ok"], prev)
            exe = (await self.http.post("/api/archive/execute", json={**ids, "plan_id": prev["plan_id"]})).json()
            self.assertTrue(exe["ok"])
            self.assertEqual(exe["results"][0]["outcome"], "archived")
            self.assertNotIn(src_show, disk.entries)
            dst_root_names = {x["name"] for x in disk.entries[dst_show]}
            self.assertTrue({"Season 1", "logo.svg", "poster.jpg", "season01-poster.jpg", "tvshow.nfo", "backdrop.jpg", "fanart.jpg"} <= dst_root_names)

    async def test_03_genuine_unknown_attachment_stays_recoverable_in_review(self) -> None:
        """若源剧根确有非刮削未知文件（如 booklet.pdf），归档正片后记录转入待复核清理保留「继续清理剧集外层」入口而非消失。"""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        dst_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        src_show = f"{src_cat}/带设定集剧 [tmdbid=315210]"
        dst_show = f"{dst_cat}/带设定集剧 [tmdbid=315210]"
        src_s1 = f"{src_show}/Season 1"
        dst_s1 = f"{dst_show}/Season 1"

        async with async_session() as db:
            db.add(Task(id="t_unk", name="日本剧集", source_path=src_cat, status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_unk",
                    task_id="t_unk",
                    show_name="带设定集剧 [tmdbid=315210]",
                    show_path=src_show,
                    tmdb_id="315210",
                    season_number=1,
                    season_path=src_s1,
                    archive_target_path=dst_s1,
                    total_episodes=1,
                    local_episode_count=1,
                    recognized_episodes_json="[1]",
                    missing_episodes_json="[]",
                    duplicate_episodes_json="[]",
                    status="archive_ready",
                    season_finished=True,
                )
            )
            await db.commit()

        disk = _FakeCD2({
            src_cat: [{"name": "带设定集剧 [tmdbid=315210]", "path": src_show, "isDirectory": True, "size": 0}],
            src_show: [
                {"name": "Season 1", "path": src_s1, "isDirectory": True, "size": 0},
                {"name": "booklet.pdf", "path": f"{src_show}/booklet.pdf", "isDirectory": False, "size": 99999},
            ],
            src_s1: [
                {"name": "Show.S01E01.mkv", "path": f"{src_s1}/Show.S01E01.mkv", "isDirectory": False, "size": 500_000},
            ],
            dst_cat: [],
        })

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            ids = {"season_record_ids": ["rec_unk"]}
            prev = (await self.http.post("/api/archive/preview", json=ids)).json()
            self.assertTrue(prev["ok"], prev)
            exe = (await self.http.post("/api/archive/execute", json={**ids, "plan_id": prev["plan_id"]})).json()
            self.assertTrue(exe["ok"])
            self.assertEqual(exe["results"][0]["outcome"], "archived_pending_cleanup")
            self.assertIn(src_show, disk.entries)

        async with async_session() as db:
            rec = await db.get(SeasonRecord, "rec_unk")
            self.assertEqual(rec.status, "already_archived")
            ev = json.loads(rec.evidence_json or "{}")
            self.assertTrue(ev["source_season_cleanup"]["verified"])
            cat, act = classify_single_record(rec)
            self.assertEqual(cat, "review")
            self.assertEqual(act, "clean_redundant")

        # 模拟用户人工移走 booklet.pdf 后点击「继续清理剧集外层」完成闭环
        disk.entries[src_show] = [
            {"name": "logo.svg", "path": f"{src_show}/logo.svg", "isDirectory": False, "size": 12000},
        ]
        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            clean_res = (
                await self.http.post(
                    "/api/archive/clean-source-redundant",
                    json={"season_record_ids": ["rec_unk"]},
                )
            ).json()
            self.assertFalse(clean_res["ok"])
            self.assertEqual(clean_res["code"], "VIDEO_PROTECTED")
            self.assertIn(src_show, disk.entries)
            self.assertIn("logo.svg", {x["name"] for x in disk.entries[src_show]})


if __name__ == "__main__":
    unittest.main()
