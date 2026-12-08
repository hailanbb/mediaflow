"""Emby 官方命名规范全覆盖与 115/CD2/OS 重名刮削副本原地清理回归测试。

覆盖范围：
1. Emby 官方 TV/Movie Naming 全部标准公共刮削资产（poster/folder/cover/default/show/season/movie、
   backdrop/fanart/background/art 含连字符/下划线多图编号、clearlogo/logo/clearart/banner/landscape/thumb/
   disc/discart/cdart/box/boxrear/menu/square、seasonXX-*、4K 变体及 theme 主题音频）。
2. 115/CD2/Windows/macOS 重名冲突生成的标准刮削编号副本（如 fanart(1).jpg、fanart (1).jpg、fanart（1）.jpg、
   fanart-1(1).jpg、tvshow(1).nfo、poster - 副本.jpg、theme(1).mp3）精准归入可原地销毁垃圾且绝不迁入归档库。
3. 严格安全边界：视频、字幕、压缩包、STRM、剧集缩略图(SxxExx)、普通未知图片/文档、4 位年份及 .ignore 绝不误放行。
4. Emby 官方子目录扩展：deleted scenes 纳入花絮子目录；theme-music 纳入刮削附属目录并安全支持音频补齐/清理，
   而 backdrops 若含视频（如 theme.mp4）仍严格保护不误删。
5. 端到端回放 TMDB 258899《进化》剧根残留 fanart(1).jpg + 标准新规范资产（fanart-1.jpg、cdart.png、theme-music/theme.mp3）收尾闭环。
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
from app.core.auxiliary_inventory import (
    allowed_extensions_for_scrape_subdir,
    is_emby_extra_subdir,
    is_ignorable_junk_or_scrape_temp,
    is_scrape_artwork_subdir,
    is_standard_scrape_asset,
)
from app.core.source_cleanup_assets import sync_missing_root_assets_and_clean_shell


class TestEmbyNamingAndDuplicateScrapeCopies(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown
    season = f.DatabaseRegression.season

    def test_emby_official_standard_assets_recognized(self):
        standard_assets = [
            # Primary / Season / Movie posters
            "poster.jpg", "folder.jpg", "cover.png", "default.jpg", "show.jpg", "season.jpg", "movie.jpg",
            # Backdrops / Fanart / Background / Art (contiguous, hyphenated, underscored)
            "backdrop.jpg", "backdrop1.jpg", "backdrop-2.jpg", "backdrop_3.png",
            "fanart.jpg", "fanart1.jpg", "fanart-1.jpg", "fanart-12.webp",
            "background.jpg", "background-1.jpg", "art.png", "art-1.jpg",
            # Logos / ClearArt / Banners / Thumbs / Disc / Box / Menu / Square / 4K
            "clearlogo.png", "logo.svg", "clearart.png", "banner.jpg", "landscape.jpg", "thumb.jpg",
            "disc.png", "discart.png", "cdart.png", "box.jpg", "boxrear.jpg", "menu.jpg", "square.jpg",
            "characterart.png", "keyart.jpg", "show4kbackground.jpg", "show4kposter.jpg",
            "poster-4k.jpg", "fanart_4k.jpg", "clearlogo-4k.png",
            # Season-prefixed artwork in show root
            "season01-poster.jpg", "season01-fanart-1.jpg", "season01-art.png", "season01-cdart.png",
            "season-specials-poster.jpg", "season-specials-landscape.jpg", "season-all-banner.jpg",
            # Show-title-prefixed artwork (non-episode)
            "进化 (2026)-fanart.jpg", "进化 (2026)-clearlogo.png", "进化 (2026)-cdart.png",
            # Metadata & Theme audio
            "tvshow.nfo", "series.xml", "season.nfo", "season01.nfo", "season-specials.nfo", "season-all.nfo",
            "movie.nfo", "theme.mp3", "theme1.flac", "theme-2.ogg", "theme.opus", "theme.wma",
        ]
        for fname in standard_assets:
            self.assertTrue(is_standard_scrape_asset(fname), f"应识别为 Emby 标准刮削资产: {fname}")
            self.assertFalse(is_ignorable_junk_or_scrape_temp(fname), f"标准刮削资产不得误判为垃圾/临时副本: {fname}")

    def test_duplicate_scrape_copies_disposable_and_never_standard(self):
        duplicate_copies = [
            "fanart(1).jpg",
            "fanart (1).jpg",
            "fanart（1）.jpg",
            "fanart （2）.png",
            "fanart-1(1).jpg",
            "fanart(12).webp",
            "fanart - 副本.jpg",
            "fanart - 副本 (2).jpg",
            "fanart copy.jpg",
            "fanart copy 2.jpg",
            "poster(1).jpg",
            "backdrop1(1).jpg",
            "background-1(2).jpg",
            "clearlogo(1).png",
            "logo(1).svg",
            "art(1).png",
            "cdart(1).png",
            "show4kbackground(1).jpg",
            "tvshow(1).nfo",
            "tvshow (2).nfo",
            "tvshow - 副本.nfo",
            "season(1).nfo",
            "season01(1).nfo",
            "series(1).xml",
            "season01-poster(1).jpg",
            "season-specials-fanart (1).jpg",
            "season-all-landscape(2).jpg",
            "theme(1).mp3",
            "theme (2).flac",
            "进化 (2026)-fanart(1).jpg",
        ]
        for fname in duplicate_copies:
            self.assertTrue(is_ignorable_junk_or_scrape_temp(fname), f"应识别为可原地清理的重名刮削副本: {fname}")
            self.assertFalse(is_standard_scrape_asset(fname), f"重名刮削副本不得归为标准资产迁入归档库: {fname}")

    def test_safety_boundaries_never_classified_as_scrape_or_junk(self):
        protected = [
            # Media / Subtitles / STRM / Archives
            "fanart(1).mkv", "poster(1).mp4", "tvshow(1).srt", "fanart(1).ass",
            "poster(1).strm", "fanart(1).zip", "theme(1).mkv",
            # Episode files & episode thumbnails
            "进化 - S01E01 - poster.jpg", "进化 - S01E01-thumb(1).jpg", "Show.S01E02-fanart(1).jpg",
            # Arbitrary unknown files
            "photo(1).jpg", "bonus(1).png", "notes(1).txt", "manual(1).pdf", "unknown(1).nfo", "clip.jpg",
            # 4-digit year suffix must not be mistaken for copy index
            "fanart(2026).jpg", "poster(2025).png",
            # Emby explicit ignore markers remain protected
            ".ignore", ".embyignore",
        ]
        for fname in protected:
            self.assertFalse(is_ignorable_junk_or_scrape_temp(fname), f"受保护文件不得被判为可清理垃圾: {fname}")
            self.assertFalse(is_standard_scrape_asset(fname), f"受保护文件不得被判为标准剧根刮削资产: {fname}")

    def test_emby_official_subfolders_and_extension_isolation(self):
        for name in ("deleted scenes", "Deleted Scenes", "deleted-scenes", "behind-the-scenes", "extras", "featurettes"):
            self.assertTrue(is_emby_extra_subdir(name), f"应识别为 Emby 官方花絮目录: {name}")
        for name in (".actors", "actors", "extrafanart", "extrathumbs", "backdrops", "theme-music", "Theme-Music"):
            self.assertTrue(is_scrape_artwork_subdir(name), f"应识别为 Emby 刮削附属目录: {name}")
        self.assertIn(".mp3", allowed_extensions_for_scrape_subdir("theme-music"))
        self.assertIn(".opus", allowed_extensions_for_scrape_subdir("theme-music"))
        self.assertNotIn(".mp4", allowed_extensions_for_scrape_subdir("theme-music"))
        self.assertNotIn(".mp4", allowed_extensions_for_scrape_subdir("backdrops"))
        self.assertNotIn(".mp3", allowed_extensions_for_scrape_subdir("backdrops"))

    def test_evolution_258899_fanart_copy_cleaned_in_place_and_emby_assets_migrated(self):
        """复现 TMDB 258899《进化》：源剧根含 fanart(1).jpg 及 Emby 新规范资产时，副本原地销毁、缺失标准资产补齐并彻底移除源剧根。"""
        cat_src = "/src/电视剧/纪录片"
        cat_arc = "/arc/电视剧/纪录片"
        src_show = f"{cat_src}/进化 (2026) [tmdbid=258899]"
        src_s1 = f"{src_show}/Season 1"
        src_theme_dir = f"{src_show}/theme-music"
        arc_show = f"{cat_arc}/进化 (2026) [tmdbid=258899]"
        arc_s1 = f"{arc_show}/Season 1"

        disk = Cloud()
        disk.tree[cat_src] = [folder(src_show)]
        disk.tree[src_show] = [
            item(f"{src_show}/fanart(1).jpg", 88420),
            item(f"{src_show}/tvshow(1).nfo", 1500),
            item(f"{src_show}/fanart-1.jpg", 91000),
            item(f"{src_show}/cdart.png", 42000),
            item(f"{src_show}/poster.jpg", 65000),
            folder(src_theme_dir),
        ]
        disk.tree[src_theme_dir] = [
            item(f"{src_theme_dir}/theme.mp3", 320000),
        ]
        disk.tree[cat_arc] = [folder(arc_show)]
        disk.tree[arc_show] = [
            folder(arc_s1),
            item(f"{arc_show}/poster.jpg", 65000),
            item(f"{arc_show}/fanart.jpg", 88420),
            item(f"{arc_show}/tvshow.nfo", 1500),
        ]
        disk.tree[arc_s1] = [
            item(f"{arc_s1}/进化 - S01E{ep:02d}.1080p.mkv", 2000)
            for ep in range(1, 5)
        ]

        ev_init = {
            "source_season_cleanup": {
                "verified": True,
                "source_path": src_s1,
                "archive_target": arc_s1,
            },
            "source_root_followup": True,
        }
        rec = self.season(
            id="rec_258899",
            show_name="进化 (2026) [tmdbid=258899]",
            tmdb_id="258899",
            show_path=src_show,
            season_path=src_s1,
            archive_target_path=arc_s1,
            total_episodes=4,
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
                archive._ArchiveRequest(season_record_ids=["rec_258899"]),
                self.db,
                cd2_client=disk,
                skip_summary_refresh=True,
            ))

        self.assertTrue(res.ok, res.message)
        self.assertEqual(rec.status, "cleaned_redundant")
        self.assertEqual(disk.tree[cat_src], [], "源剧集目录应已彻底移除")

        arc_names = {x["name"] for x in disk.tree[arc_show]}
        self.assertIn("fanart-1.jpg", arc_names, "Emby 连字符编号背景图应补齐至归档库")
        self.assertIn("cdart.png", arc_names, "Emby 光盘图 cdart.png 应补齐至归档库")
        self.assertIn("theme-music", arc_names, "Emby 主题曲目录 theme-music 应补齐至归档库")
        self.assertNotIn("fanart(1).jpg", arc_names, "重名刮削副本 fanart(1).jpg 严禁迁入归档库")
        self.assertNotIn("tvshow(1).nfo", arc_names, "重名刮削副本 tvshow(1).nfo 严禁迁入归档库")

    def test_backdrops_with_theme_video_is_strictly_protected(self):
        """Emby backdrops/ 若包含背景视频 theme.mp4，严禁按纯图片目录直接清理，必须阻断保护。"""
        src_show = "/src/电视剧/纪录片/测试剧 (2026) [tmdbid=999999]"
        arc_show = "/arc/电视剧/纪录片/测试剧 (2026) [tmdbid=999999]"
        disk = Cloud()
        disk.tree["/src/电视剧/纪录片"] = [folder(src_show)]
        disk.tree[src_show] = [folder(f"{src_show}/backdrops")]
        disk.tree[f"{src_show}/backdrops"] = [item(f"{src_show}/backdrops/theme.mp4", 500000)]
        disk.tree["/arc/电视剧/纪录片"] = [folder(arc_show)]
        disk.tree[arc_show] = []

        with self.assertRaises(ValueError):
            f.immediate(sync_missing_root_assets_and_clean_shell(disk, src_show, arc_show))
        self.assertEqual(disk.deleted, [], "存在背景视频时必须零删除阻断")


if __name__ == "__main__":
    unittest.main()
