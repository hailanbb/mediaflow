"""v2.5.96 回归测试：
1. Emby / Jellyfin 原子保存中断残留的 UUID 刮削临时文件（如 3e668123-df56-4c1b-b56a-feae20b569e7.jpg、cd9678ef-f469-4572-9d3b-98d3df90cf33.nfo）精准识别与安全边界验证。
2. 复现 TMDB 298620《新世代厨神》与 TMDB 322803《终极生还组：丛林篇》：本季目录已删、剧根残留 UUID 刮削临时文件时，继续执行清源可原地销毁 UUID 临时文件、补齐缺失标准刮削并彻底回收剧根，且绝不污染归档库。
3. 归档预检（preview_archive）剧根含 UUID 刮削临时文件时不误报未知附件留源。
4. 季内重复清理计划忽略刮削器 .tmp 临时文件（不误拦为下载中），以及批量冗余清理单季失败提示去重。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_v2551_review_closure as f
from test_v2559_source_cleanup import Cloud, folder, item
from app.api import archive
from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp, is_standard_scrape_asset
from app.core.review_engine import generate_review_clean_plan


class TestV2596UuidScrapeTempCleanup(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown
    season = f.DatabaseRegression.season

    def test_uuid_scrape_temp_precision_and_safety_boundaries(self):
        """验证实盘 Emby UUID 刮削临时文件精准命中，而媒体/字幕/文本/普通未知文件严格拦截。"""
        real_uuid_temps = [
            "3e668123-df56-4c1b-b56a-feae20b569e7.jpg",
            "9d24908f-b745-4ca1-be2a-ef7e44966532.jpg",
            "cd9678ef-f469-4572-9d3b-98d3df90cf33.nfo",
            "d08e3e92-ad9c-4cec-b0f0-d6d3e6216ec1.nfo",
            "5963840f-7362-4e30-971a-f1bf4d457181.jpg",
            "86ad1716-565a-4182-b04a-a4471f321308.jpg",
            "dfe54d34-65fe-4c82-9861-8889c8e88deb.jpg",
            ".3e668123-df56-4c1b-b56a-feae20b569e7.nfo.tmp",
            "{5963840f-7362-4e30-971a-f1bf4d457181}.png",
            "3E668123-DF56-4C1B-B56A-FEAE20B569E7.SVG",
            "3e668123-df56-4c1b-b56a-feae20b569e7.tmp",
        ]
        for fname in real_uuid_temps:
            self.assertTrue(is_ignorable_junk_or_scrape_temp(fname), f"应识别为刮削临时文件: {fname}")
            self.assertFalse(is_standard_scrape_asset(fname), f"UUID 临时文件不得归为标准公共刮削资产: {fname}")

        must_protect = [
            "3e668123-df56-4c1b-b56a-feae20b569e7.mkv",
            "3e668123-df56-4c1b-b56a-feae20b569e7.mp4",
            "3e668123-df56-4c1b-b56a-feae20b569e7.srt",
            "3e668123-df56-4c1b-b56a-feae20b569e7.ass",
            "3e668123-df56-4c1b-b56a-feae20b569e7.strm",
            "3e668123-df56-4c1b-b56a-feae20b569e7.zip",
            "3e668123-df56-4c1b-b56a-feae20b569e7.txt",
            "3e668123-df56-4c1b-b56a-feae20b569e7.pdf",
            "3e668123-df56-4c1b-b56a-feae20b569e7.bin",
            "photo.jpg",
            "family-notes.nfo",
            "unknown.bin",
            "poster.jpg",
            "tvshow.nfo",
        ]
        for fname in must_protect:
            self.assertFalse(is_ignorable_junk_or_scrape_temp(fname), f"不得误判受保护或标准文件: {fname}")

    def test_resume_outer_shell_cleanup_with_uuid_scrape_temps_deletes_in_place(self):
        """复现 298620/322803：本季目录已删、剧根含 Emby UUID 临时刮削文件时，再次清源原地清理剧根且不污染归档库。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        src_show = f"{cat_src}/新世代厨神 (2025) [tmdbid=298620]"
        src_s1 = f"{src_show}/Season 1"
        arc_show = f"{cat_arc}/新世代厨神 (2025) [tmdbid=298620]"
        arc_s1 = f"{arc_show}/Season 1"

        disk = Cloud()
        disk.tree[cat_src] = [folder(src_show)]
        disk.tree[src_show] = [
            item(f"{src_show}/3e668123-df56-4c1b-b56a-feae20b569e7.jpg", 60358),
            item(f"{src_show}/9d24908f-b745-4ca1-be2a-ef7e44966532.jpg", 60358),
            item(f"{src_show}/cd9678ef-f469-4572-9d3b-98d3df90cf33.nfo", 1710),
            item(f"{src_show}/d08e3e92-ad9c-4cec-b0f0-d6d3e6216ec1.nfo", 1710),
            item(f"{src_show}/poster.jpg", 60358),
            item(f"{src_show}/tvshow.nfo", 1710),
            item(f"{src_show}/clearlogo.png", 4950),
        ]
        disk.tree[cat_arc] = [folder(arc_show)]
        disk.tree[arc_show] = [
            folder(arc_s1),
            item(f"{arc_show}/poster.jpg", 60358),
            item(f"{arc_show}/tvshow.nfo", 1710),
        ]
        disk.tree[arc_s1] = [
            item(f"{arc_s1}/新世代厨神 - S01E{ep:02d} - Next.Gen.Chef.S01E{ep:02d}.1080p.mkv", 1000)
            for ep in range(1, 9)
        ]

        ev_init = {
            "source_season_cleanup": {
                "verified": True,
                "source_path": src_s1,
                "archive_target": arc_s1,
            },
            "source_root_cleanup": {
                "cleaned": False,
                "status": "retained_unknown_attachments",
                "reason": "源剧集目录存在未知附件 (3e668123-df56-4c1b-b56a-feae20b569e7.jpg)，已安全留源",
            },
        }
        rec = self.season(
            id="rec_298620",
            show_name="新世代厨神 (2025) [tmdbid=298620]",
            tmdb_id="298620",
            show_path=src_show,
            season_path=src_s1,
            archive_target_path=arc_s1,
            total_episodes=8,
            local_episode_count=0,
            recognized_episodes_json="[]",
            duplicate_episodes_json="[]",
            status="already_archived",
            status_detail="本季已清理，剧集外层待处理",
            evidence_json=json.dumps(ev_init, ensure_ascii=False),
        )

        async def no_group(*args, **kwargs):
            return None

        with patch.object(archive, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")), \
                patch.object(archive, "find_blocking_group_for_record", no_group):
            res = f.immediate(archive._clean_source_redundant_impl(
                archive._ArchiveRequest(season_record_ids=["rec_298620"]),
                self.db,
                cd2_client=disk,
                skip_summary_refresh=True,
            ))

        self.assertTrue(res.ok, res.message)
        self.assertEqual(rec.status, "cleaned_redundant")
        self.assertIn("剧集外层已移除", rec.status_detail)
        self.assertEqual(disk.tree[cat_src], [])
        self.assertNotIn(src_s1, disk.deleted)

        arc_names = {x["name"] for x in disk.tree[arc_show] if not x["isDirectory"]}
        self.assertIn("clearlogo.png", arc_names)
        self.assertFalse(any("3e668123" in n or "cd9678ef" in n for n in arc_names), f"UUID 临时文件不得迁入归档库: {arc_names}")

    def test_archive_preview_ignores_uuid_scrape_temps_in_show_root(self):
        """归档预检遇到源剧根含 Emby UUID 临时刮削文件时，应正常规划回收空剧根而非误报未知附件留源。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        src_show = f"{cat_src}/终极生还组：丛林篇 (2026) [tmdbid=322803]"
        src_s1 = f"{src_show}/Season 1"
        arc_show = f"{cat_arc}/终极生还组：丛林篇 (2026) [tmdbid=322803]"
        arc_s1 = f"{arc_show}/Season 1"

        disk = Cloud()
        disk.tree[cat_src] = [folder(src_show)]
        disk.tree[src_show] = [
            folder(src_s1),
            item(f"{src_show}/5963840f-7362-4e30-971a-f1bf4d457181.jpg", 144253),
            item(f"{src_show}/poster.jpg", 144253),
            item(f"{src_show}/tvshow.nfo", 1343),
        ]
        disk.tree[src_s1] = [
            item(f"{src_s1}/Outlast.S01E01.1080p.mkv", 2000),
            item(f"{src_s1}/Outlast.S01E02.1080p.mkv", 2000),
        ]
        disk.tree[cat_arc] = []

        self.season(
            id="rec_322803",
            show_name="终极生还组：丛林篇 (2026) [tmdbid=322803]",
            tmdb_id="322803",
            show_path=src_show,
            season_path=src_s1,
            archive_target_path=arc_s1,
            total_episodes=2,
            local_episode_count=2,
            recognized_episodes_json="[1, 2]",
            missing_episodes_json="[]",
            duplicate_episodes_json="[]",
            season_finished=True,
            status="archive_ready",
            status_detail="全 2 集齐全，可归档",
            evidence_json="{}",
        )

        async def no_group(*args, **kwargs):
            return None

        with patch.object(archive, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")), \
                patch.object(archive, "CloudDrive2Client", return_value=disk), \
                patch.object(archive, "find_blocking_group_for_record", no_group):
            prev = f.immediate(archive.preview_archive(
                archive.ArchivePreviewRequest(season_record_ids=["rec_322803"]),
                self.db,
            ))

        self.assertEqual(len(prev["items"]), 1)
        item_plan = prev["items"][0]
        self.assertTrue(item_plan["will_cleanup_show_root"])
        self.assertEqual(item_plan["expected_retained"], [])
        self.assertEqual(set(item_plan["public_assets_to_migrate"]), {"poster.jpg", "tvshow.nfo"})

    def test_review_clean_ignores_scrape_tmp_and_compact_error_strips_wrapper(self):
        """验证季内重复清理不将刮削 .tmp 误判为下载中，且单季清源失败提示剥离冗余包裹头。"""
        files = [
            {"name": "Show.S01E01.2160p.WEB-DL.mkv", "path": "/src/Show/Season 1/Show.S01E01.2160p.WEB-DL.mkv", "size": 4000, "isDirectory": False},
            {"name": "Show.S01E01.1080p.WEB-DL.mkv", "path": "/src/Show/Season 1/Show.S01E01.1080p.WEB-DL.mkv", "size": 1500, "isDirectory": False},
            {"name": "3e668123-df56-4c1b-b56a-feae20b569e7.nfo.tmp", "path": "/src/Show/Season 1/3e668123-df56-4c1b-b56a-feae20b569e7.nfo.tmp", "size": 500, "isDirectory": False},
            {"name": "poster.jpg.tmp", "path": "/src/Show/Season 1/poster.jpg.tmp", "size": 800, "isDirectory": False},
        ]
        plan = generate_review_clean_plan(files=files, season_number=1, total_episodes=1)
        self.assertTrue(plan["can_clean"])
        self.assertEqual(plan["deferred_files"], [])
        self.assertEqual(len(plan["to_delete"]), 1)

        # 真实视频下载临时文件（如 E02）仍须局部延后保护，且不影响 E01 正常清理
        files_downloading = files + [
            {"name": "Show.S01E02.2160p.Remux.mkv.!qb", "path": "/src/Show/Season 1/Show.S01E02.2160p.Remux.mkv.!qb", "size": 9000, "isDirectory": False},
        ]
        plan_dl = generate_review_clean_plan(files=files_downloading, season_number=1, total_episodes=2)
        self.assertEqual(len(plan_dl["deferred_files"]), 1)
        self.assertEqual(plan_dl["deferred_files"][0]["name"], "Show.S01E02.2160p.Remux.mkv.!qb")

        raw = (
            "清源结果：0/1 季完成，其余未确认完成，遇到 1 项提醒: "
            "新世代厨神 (2025) [tmdbid=298620] S01: 本季已清理，剧集外层待处理：源剧集目录存在未知附件 (manual.pdf)，已安全留源"
        )
        compacted = archive._compact_single_clean_source_error(raw, "新世代厨神 (2025) [tmdbid=298620] S01")
        self.assertEqual(compacted, "本季已清理，剧集外层待处理：源剧集目录存在未知附件 (manual.pdf)，已安全留源")


if __name__ == "__main__":
    unittest.main()
