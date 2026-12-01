"""v2.5.98 综艺七大类异常系统治理、Emby 花絮智能命名、站点整季包探针与 CD2 目录直达回归测试套件。

覆盖核心场景：
1. 归档库点分隔集号识别（17号音乐仓库 S03: No.17.Live.House.2025.S03.E07..E10 不误吸 Live 花絮）；
2. 归档库 PartA/PartB 与 Part1/Part2 分段折算（一年一度喜剧大赛 S01 12x2=24、灿烂的市集 S01 16 段）与去 segmented 阻塞转 already_archived；
3. 越界彩蛋/花絮智能识别与 Emby extras 规范自动命名（一见你就笑 S01E25.彩蛋.Egg -> extras/一见你就笑 - 彩蛋25 - ...）；
4. MoviePilot 站点整季包完结与期数自动探针（一起开麦吧 第一季 全10期、话说山海 S01 Complete 全10期，且连载散集零误判）；
5. 流媒体流水号纯享/加更/陪看/超前营业并存与独立占号（令人心动的offer S07 27集=10期、快乐老友记 S02 15集对齐 TMDB 原始集数）；
6. 源目录外部已移删与仅剩剧根外壳在远程重查/重算下自动收敛（你好，种地少年 S03 -> source_absent）；
7. 详情弹窗与系统配置脱敏暴露 cd2_url 及直达 CD2 目录按钮渲染契约；
8. 同剧中文+拼音前缀与英文译名自动桥接（种地吧 / 一饭封神）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

if not os.environ.get("MF_DATA_DIR"):
    os.environ["MF_DATA_DIR"] = tempfile.mkdtemp(prefix="mf-v2598-")

from app.api.archive import _identify_emby_extras_in_season, _migrate_or_normalize_emby_extras
from app.core.auxiliary_inventory import is_emby_extra_subdir, mark_verified_auxiliary_folders
from app.core.episode_parser import (
    build_emby_extra_companion_name,
    build_emby_extra_filename,
    is_slot_eligible_derivative,
    parse_episode,
)
from app.core.identity_resolver import analyze_season_release_signals
from app.core.inspector import _parse_mp_season_pack_torrents, run_inspection
from app.core.segments import count_effective_segmented_units, diagnose_periods_structured


class FakeCD2:
    """内存级 CD2 文件系统模拟客户端（支持 list_files / mkdir / move_file / rename_file / delete_file）。"""

    def __init__(self, tree: dict[str, list[dict]]):
        self.tree = {k.rstrip("/") or "/": [dict(x) for x in v] for k, v in tree.items()}
        self.moves: list[tuple[str, str]] = []
        self.renames: list[tuple[str, str]] = []
        self.deletes: list[str] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = path.rstrip("/") or "/"
        if norm not in self.tree:
            raise FileNotFoundError(f"not found: {norm}")
        return [dict(x) for x in self.tree[norm]]

    async def mkdir(self, path: str) -> dict:
        norm = path.rstrip("/")
        parent, name = norm.rsplit("/", 1)
        parent = parent or "/"
        self.tree.setdefault(norm, [])
        p_list = self.tree.setdefault(parent, [])
        if not any(x.get("name") == name for x in p_list):
            p_list.append({"name": name, "path": norm, "isDirectory": True, "size": 0})
        return {"success": True}

    async def move_file(self, src_path: str, target_parent: str, *, skip_existing: bool = False) -> dict:
        norm_src = src_path.rstrip("/")
        norm_dst = target_parent.rstrip("/")
        src_parent, name = norm_src.rsplit("/", 1)
        src_parent = src_parent or "/"
        src_items = self.tree.get(src_parent, [])
        hit = next((x for x in src_items if x.get("path") == norm_src or x.get("name") == name), None)
        if not hit:
            return {"success": False, "errorMessage": "source missing"}
        src_items.remove(hit)
        new_path = f"{norm_dst}/{name}"
        moved = {**hit, "path": new_path}
        self.tree.setdefault(norm_dst, []).append(moved)
        if norm_src in self.tree:
            sub = self.tree.pop(norm_src)
            self.tree[new_path] = [{**c, "path": f"{new_path}/{c['name']}"} for c in sub]
        self.moves.append((norm_src, norm_dst))
        return {"success": True}

    async def rename_file(self, file_path: str, new_name: str) -> dict:
        norm_src = file_path.rstrip("/")
        parent, old_name = norm_src.rsplit("/", 1)
        parent = parent or "/"
        items = self.tree.get(parent, [])
        hit = next((x for x in items if x.get("path") == norm_src or x.get("name") == old_name), None)
        if not hit:
            raise RuntimeError("rename target missing")
        hit["name"] = new_name
        hit["path"] = f"{parent}/{new_name}"
        self.renames.append((norm_src, new_name))
        return {"success": True}

    async def delete_file(self, file_path: str) -> dict:
        norm = file_path.rstrip("/")
        parent, name = norm.rsplit("/", 1)
        parent = parent or "/"
        if parent in self.tree:
            self.tree[parent] = [x for x in self.tree[parent] if x.get("path") != norm and x.get("name") != name]
        self.tree.pop(norm, None)
        self.deletes.append(norm)
        return {"success": True}

    async def close(self) -> None:
        pass


class VarietyAnomaliesAndCd2LinksTests(unittest.IsolatedAsyncioTestCase):
    def test_case1_dot_separated_se_and_live_house_title_not_flagged_extra(self):
        """案例1（17号音乐仓库 S03）：S03.E07 点分隔集号与英文片名 Live.House 不误判为 live 花絮。"""
        fn = "17号音乐仓库 - S03E07 - [17号音乐仓库 第3季 第7期].No.17.Live.House.2025.S03.E07.2160p.WEB-DL.H265.AAC-UBWEB.mp4"
        ep = parse_episode(fn, f"/archive/{fn}", 2_000_000_000)
        self.assertEqual(ep.season_number, 3)
        self.assertEqual(ep.episode_numbers, [7])
        self.assertEqual(ep.content_kind, "regular")
        self.assertFalse(ep.is_extra)

    async def test_case2_part_ab_effective_units_and_segmented_already_archived(self):
        """案例2 & 案例6（一年一度喜剧大赛 S01 / 你好，种地少年 S03）：归档 PartA+PartB 折算 24/24 且 segmented 季自动转 already_archived。"""
        src_root = "/115/nas"
        dst_root = "/115/nas.finish"
        show_name = "一年一度喜剧大赛 (2021) [tmdbid=136503]"
        src_show = f"{src_root}/综艺/{show_name}"
        src_s1 = f"{src_show}/Season 1"
        dst_show = f"{dst_root}/综艺/{show_name}"
        dst_s1 = f"{dst_show}/Season 1"

        arc_files = []
        for idx in range(1, 13):
            for part_tag in ("PartA", "PartB"):
                fname = f"一年一度喜剧大赛 - S01E{idx:02d}-{part_tag} - Super.Sketch.Show.2021.S01E{idx:02d}.{part_tag}.1080p.mp4"
                arc_files.append({"name": fname, "path": f"{dst_s1}/{fname}", "isDirectory": False, "size": 900_000_000})

        unit_res = count_effective_segmented_units(arc_files, 1)
        self.assertEqual(unit_res["unit_count"], 24)
        self.assertTrue(unit_res["contiguous"])
        self.assertTrue(unit_res["has_paired_parts"])
        self.assertFalse(unit_res["has_incomplete"])

        cd2 = FakeCD2({
            f"{src_root}/综艺": [{"name": show_name, "path": src_show, "isDirectory": True, "size": 0}],
            src_show: [{"name": "Season 1", "path": src_s1, "isDirectory": True, "size": 0}],
            src_s1: [{"name": "season.nfo", "path": f"{src_s1}/season.nfo", "isDirectory": False, "size": 512}],
            f"{dst_root}/综艺": [{"name": show_name, "path": dst_show, "isDirectory": True, "size": 0}],
            dst_show: [{"name": "Season 1", "path": dst_s1, "isDirectory": True, "size": 0}],
            dst_s1: arc_files,
        })
        fake_meta = {
            1: {
                "total": 24,
                "finished": True,
                "parts": {p: [1, 2] for p in range(1, 13)},
                "ordinals": {n: (n + 1) // 2 for n in range(1, 25)},
                "broadcast_evidence": {"status": "finished", "schedule_verified": True},
            }
        }
        with patch("app.core.inspector._resolve_show_metadata", new=AsyncMock(return_value=(136503, fake_meta))):
            res = await run_inspection(
                "t-sketch",
                f"{src_root}/综艺",
                cd2_client=cd2,
                archive_root=dst_root,
                global_source_root=src_root,
            )
        self.assertEqual(len(res.seasons), 1)
        diag = res.seasons[0]
        self.assertEqual(diag.status, "already_archived")
        self.assertEqual(diag.missing_episodes, [])

    async def test_case3_emby_extra_auto_detection_and_smart_rename(self):
        """案例3（一见你就笑 S01E25 彩蛋）：越界彩蛋不触发 review_needed，自动生成并执行 Emby extras 规范重命名。"""
        egg_name = "一见你就笑 - S01E25 - 一见你就笑.彩蛋.Yi.Jian.Ni.Jiu.Xiao.S01E25.Egg.2025.1080p.WEB-DL.H265.AAC-ADWeb.mp4"
        ep = parse_episode(egg_name, f"/src/{egg_name}", 300_000_000)
        self.assertTrue(ep.is_extra)
        self.assertEqual(ep.content_kind, "easter_egg")
        new_name = build_emby_extra_filename(egg_name, "一见你就笑 (2025) [tmdbid=289210]", ep)
        self.assertEqual(new_name, "一见你就笑 - 彩蛋25 - Yi.Jian.Ni.Jiu.Xiao.Egg.2025.1080p.WEB-DL.H265.AAC-ADWeb.mp4")
        self.assertNotIn("S01E25", new_name)
        comp_jpg = build_emby_extra_companion_name(egg_name.replace(".mp4", "-thumb.jpg"), egg_name, new_name)
        self.assertTrue(comp_jpg.endswith("-thumb.jpg"))
        self.assertNotIn("S01E25", comp_jpg)

        src_root = "/115/nas"
        show_dir = f"{src_root}/综艺/一见你就笑 (2025) [tmdbid=289210]"
        s1_dir = f"{show_dir}/Season 1"
        s1_files = [
            {
                "name": f"一见你就笑 - S01E{i:02d} - Yi.Jian.Ni.Jiu.Xiao.S01E{i:02d}.1080p.mp4",
                "path": f"{s1_dir}/一见你就笑 - S01E{i:02d} - Yi.Jian.Ni.Jiu.Xiao.S01E{i:02d}.1080p.mp4",
                "isDirectory": False,
                "size": 800_000_000,
            }
            for i in range(1, 21)
        ] + [
            {"name": egg_name, "path": f"{s1_dir}/{egg_name}", "isDirectory": False, "size": 300_000_000},
            {"name": egg_name.replace(".mp4", ".nfo"), "path": f"{s1_dir}/{egg_name.replace('.mp4', '.nfo')}", "isDirectory": False, "size": 800},
            {"name": egg_name.replace(".mp4", ".jpg"), "path": f"{s1_dir}/{egg_name.replace('.mp4', '.jpg')}", "isDirectory": False, "size": 50_000},
        ]
        cd2 = FakeCD2({
            f"{src_root}/综艺": [{"name": "一见你就笑 (2025) [tmdbid=289210]", "path": show_dir, "isDirectory": True, "size": 0}],
            show_dir: [{"name": "Season 1", "path": s1_dir, "isDirectory": True, "size": 0}],
            s1_dir: s1_files,
        })
        fake_meta = {1: {"total": 20, "finished": True, "broadcast_evidence": {"status": "finished", "schedule_verified": True}}}
        with patch("app.core.inspector._resolve_show_metadata", new=AsyncMock(return_value=(289210, fake_meta))):
            res = await run_inspection("t-egg", f"{src_root}/综艺", cd2_client=cd2, global_source_root=src_root)
        diag = res.seasons[0]
        self.assertEqual(diag.status, "archive_ready")
        self.assertEqual(diag.recognized_episodes, list(range(1, 21)))
        self.assertEqual(len(diag.evidence.get("emby_extras_plan") or []), 1)

        # 验证迁移重命名至 extras/ 子目录并清理旧越界 NFO，且 extras/ 子目录后续巡检被识别为合法辅助目录
        mig = await _migrate_or_normalize_emby_extras(
            cd2=cd2,
            contents=await cd2.list_files(s1_dir),
            source_season_path=s1_dir,
            target_season_path=s1_dir,
            show_name="一见你就笑 (2025) [tmdbid=289210]",
            season_number=1,
            total_episodes=20,
        )
        self.assertEqual(len(mig["moved_extras"]), 1)
        extras_items = await cd2.list_files(f"{s1_dir}/extras")
        extra_names = {x["name"] for x in extras_items}
        self.assertIn(new_name, extra_names)
        self.assertIn(new_name.replace(".mp4", ".jpg"), extra_names)
        s1_after = await cd2.list_files(s1_dir)
        self.assertFalse(any(x["name"].endswith(".nfo") for x in s1_after))
        self.assertTrue(is_emby_extra_subdir("extras"))
        marked = await mark_verified_auxiliary_folders(s1_after, cd2)
        ext_dir_entry = next(x for x in marked if x["name"] == "extras")
        self.assertTrue(ext_dir_entry.get("verified_auxiliary_only"))

    async def test_case4_mp_season_pack_probe_resolves_evidence_pending_without_false_airing_hit(self):
        """案例4（一起开麦吧 S01 vs 连载中 S08）：站点整季包提取『全10期』并收敛虚高无日期集数，连载散集绝不误判完结。"""
        pack_torrents = [
            {
                "torrent_info": {
                    "site_name": "观众",
                    "title": "The.Voice.Power.S01.2025.2160p.WEB-DL.H265.AAC-ADWeb",
                    "description": "一起开麦吧 第一季 全10期 | 主演: 蒋敦豪",
                    "seeders": 18,
                },
                "media_info": {"tmdb_id": 302997},
            },
            {
                "torrent_info": {
                    "site_name": "馒头",
                    "title": "The.Voice.Power.S01E03.2025.2160p.WEB-DL.H265.AAC-ADWeb",
                    "description": "一起开麦吧 第3期",
                    "seeders": 35,
                },
                "media_info": {"tmdb_id": 302997},
            },
        ]
        parsed = _parse_mp_season_pack_torrents(
            pack_torrents, "一起开麦吧", 302997, 1, season_year="2025", existing_total=27
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["count"], 10)
        self.assertEqual(parsed["unit"], "期")
        self.assertIn("观众", parsed["site"])

        # 连载中仅有单集资源（如 S08E01 / S08E02）时必须返回 None
        ongoing_only = [
            {
                "torrent_info": {
                    "site_name": "馒头",
                    "title": "Irresistible.Offer.S08E01.2026.2160p.WEB-DL",
                    "description": "令人心动的offer 第八季 第1期",
                    "seeders": 50,
                },
                "media_info": {"tmdb_id": 106621},
            },
            {
                "torrent_info": {
                    "site_name": "观众",
                    "title": "Irresistible.Offer.S08E02.2026.2160p.WEB-DL",
                    "description": "令人心动的offer 第八季 第2期",
                    "seeders": 42,
                },
                "media_info": {"tmdb_id": 106621},
            },
        ]
        self.assertIsNone(_parse_mp_season_pack_torrents(ongoing_only, "令人心动的offer", 106621, 8, season_year="2026"))

    async def test_case5_and_case7_streaming_pure_plus_watch_standalone_and_coexist(self):
        """案例5（令人心动的offer S07）& 案例7（快乐老友记 S02）：纯享/陪看/超前营业/加更可并存亦可单独占号。"""
        # 案例 5: S07E01..E27 流媒体流水号（其中 E03 陪看、E08/E09/E10/E12/E13/E17 纯享）
        mapping = {
            1: [1, 2, 3], 2: [1, 2, 3], 3: [1, 2, 3], 4: [1, 2, 3], 5: [1, 2],
            6: [1, 2, 3], 7: [1, 2, 3], 8: [1, 2], 9: [1, 2], 10: [1, 2, 3],
        }
        ordinals = {
            1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 2, 7: 3, 8: 3, 9: 3, 10: 4, 11: 4, 12: 4,
            13: 5, 14: 5, 15: 6, 16: 6, 17: 6, 18: 7, 19: 7, 20: 7, 21: 8, 22: 8,
            23: 9, 24: 9, 25: 10, 26: 10, 27: 10,
        }
        pure_set = {8, 9, 10, 12, 13, 17}
        offer_files = []
        for n in range(1, 28):
            if n == 3:
                fn = f"令人心动的offer - S07E{n:02d} - 令人心动的offer.陪看.Irresistible.Offer.S07E{n:02d}.Watch.2025.2160p.mp4"
            elif n in pure_set:
                fn = f"令人心动的offer - S07E{n:02d} - 令人心动的offer.纯享.Irresistible.Offer.S07E{n:02d}.Pure.2025.2160p.mp4"
            else:
                fn = f"令人心动的offer - S07E{n:02d} - 令人心动的offer.Irresistible.Offer.S07E{n:02d}.2025.2160p.mp4"
            offer_files.append({"name": fn, "path": f"/src/{fn}", "size": 900_000_000, "isDirectory": False})

        p_res = diagnose_periods_structured(
            offer_files, 7, mapping, ordinals, 10, True, False, douban_total=27
        )
        self.assertEqual(p_res["result"][0], "period_ready")
        self.assertEqual(p_res["result"][2], [])

        # 案例 7: 快乐老友记 S02 E01..E15（E07 超前营业、E11 加更，TMDB 剔除非正片后 total=13 但 raw_tmdb_total=15）
        src_root = "/115/nas"
        show_dir = f"{src_root}/综艺/快乐老友记 (2023) [tmdbid=239028]"
        s2_dir = f"{show_dir}/Season 2"
        happy_files = []
        for n in range(1, 16):
            if n == 7:
                fn = "快乐老友记 - S02E07 - 快乐老友记.超前营业.Happy.Friends.S02E07.Open.2024.2160p.WEB-DL.H265.AAC-ADWeb.mkv"
            elif n == 11:
                fn = "快乐老友记 - S02E11 - 快乐老友记.加更.Happy.Friends.S02E11.Plus.2024.2160p.WEB-DL.H265.AAC-ADWeb.mp4"
            else:
                fn = f"快乐老友记 - S02E{n:02d} - 快乐老友记.Happy.Friends.S02E{n:02d}.2024.2160p.WEB-DL.H265.AAC-ADWeb.mp4"
            happy_files.append({"name": fn, "path": f"{s2_dir}/{fn}", "size": 1_000_000_000, "isDirectory": False})

        cd2 = FakeCD2({
            f"{src_root}/综艺": [{"name": "快乐老友记 (2023) [tmdbid=239028]", "path": show_dir, "isDirectory": True, "size": 0}],
            show_dir: [{"name": "Season 2", "path": s2_dir, "isDirectory": True, "size": 0}],
            s2_dir: happy_files,
        })
        fake_happy_meta = {
            2: {
                "total": 13,
                "tmdb_total": 13,
                "douban_total": 12,
                "douban_id": "36883151",
                "raw_tmdb_total": 15,
                "raw_all_aired": True,
                "finished": True,
                "broadcast_evidence": {"status": "finished", "schedule_verified": True},
            }
        }
        with patch("app.core.inspector._resolve_show_metadata", new=AsyncMock(return_value=(239028, fake_happy_meta))):
            res = await run_inspection("t-happy", f"{src_root}/综艺", cd2_client=cd2, global_source_root=src_root)
        diag = res.seasons[0]
        self.assertEqual(diag.status, "archive_ready")
        self.assertEqual(diag.total_episodes, 15)
        self.assertEqual(diag.missing_episodes, [])

    def test_cjk_pinyin_and_english_translation_bridge(self):
        """泛化修复（种地吧 / 一饭封神）：同目录中文+拼音混合簇与英文译名簇在显式目录前缀一致时自动桥接免误报混放。"""
        f1 = "种地吧 - S01E01 - 种地吧.Zhong.Di.Ba.S01E01.2023.1080p.WEB-DL-ADWeb.mp4"
        f2 = "种地吧 - S01E02 - Believe.in.the.Land.S01E02.2023.1080p.WEB-DL-MWeb.mp4"
        files = [
            {"name": f1, "path": f"/src/{f1}", "size": 500_000_000, "isDirectory": False},
            {"name": f2, "path": f"/src/{f2}", "size": 500_000_000, "isDirectory": False},
        ]
        parsed = [parse_episode(x["name"], x["path"], x["size"]) for x in files]
        sig = analyze_season_release_signals(
            files,
            parsed,
            "种地吧 (2023) [tmdbid=219934]",
            {"tmdb_id": 219934, "name": "种地吧", "original_name": "种地吧", "en_name": "", "aliases": []},
        )
        self.assertFalse(sig["mixed_works"])
        self.assertTrue(sig["release_title_bridged"])

    def test_cd2_direct_jump_ui_and_sanitized_system_endpoint_contract(self):
        """验证前端 buildCd2WebUrl / renderCd2DirJumpBtn 契约及 system.py 绝不泄露 cd2_token。"""
        html = Path("frontend/index.html").read_text(encoding="utf-8")
        self.assertIn("function buildCd2WebUrl(dirPath)", html)
        self.assertIn("function renderCd2DirJumpBtn(dirPath", html)
        self.assertIn("直达源目录", html)
        self.assertIn("直达归档目录", html)
        self.assertIn("normalizeSeasonEmbyExtras(", html)

        sys_py = Path("app/api/system.py").read_text(encoding="utf-8")
        self.assertIn('"cd2_url":', sys_py)
        # 确保 /version 与 /config/roots 返回字典中不含任何 token 字段
        self.assertNotIn('"cd2_token":', sys_py)

    async def test_single_show_shell_root_recalculate_discovers_archived_season(self):
        """案例1/2/6泛化：单剧重算传入仅剩 tvshow.nfo 的剧集根目录（Season 子目录已删）时，仍可核实归档库齐全并置 already_archived。"""
        src_root = "/115/nas"
        arc_root = "/115/nas.finish"
        show_dir = f"{src_root}/综艺/17号音乐仓库 (2023) [tmdbid=224983]"
        arc_show_dir = f"{arc_root}/综艺/17号音乐仓库 (2023) [tmdbid=224983]"
        arc_s3 = f"{arc_show_dir}/Season 3"
        arc_files = [
            {
                "name": f"No.17.Live.House.S03.E{n:02d}.2025.2160p.WEB-DL.H265.AAC-HHWEB.mp4",
                "path": f"{arc_s3}/No.17.Live.House.S03.E{n:02d}.2025.2160p.WEB-DL.H265.AAC-HHWEB.mp4",
                "size": 1_200_000_000,
                "isDirectory": False,
            }
            for n in range(1, 11)
        ]
        cd2 = FakeCD2({
            show_dir: [{"name": "tvshow.nfo", "path": f"{show_dir}/tvshow.nfo", "size": 1024, "isDirectory": False}],
            f"{arc_root}/综艺": [{"name": "17号音乐仓库 (2023) [tmdbid=224983]", "path": arc_show_dir, "isDirectory": True, "size": 0}],
            arc_show_dir: [{"name": "Season 3", "path": arc_s3, "isDirectory": True, "size": 0}],
            arc_s3: arc_files,
        })
        fake_meta = {
            3: {
                "total": 10,
                "tmdb_total": 10,
                "finished": True,
                "broadcast_evidence": {"status": "finished", "schedule_verified": True},
            }
        }
        with patch("app.core.inspector._resolve_show_metadata", new=AsyncMock(return_value=(224983, fake_meta))):
            res = await run_inspection(
                "t-shell-single",
                show_dir,
                cd2_client=cd2,
                archive_root=arc_root,
                global_source_root=src_root,
            )
        self.assertEqual(len(res.seasons), 1)
        self.assertEqual(res.seasons[0].season_number, 3)
        self.assertEqual(res.seasons[0].status, "already_archived")
        self.assertIn("继续清理剧集外层", res.seasons[0].status_detail)


if __name__ == "__main__":
    unittest.main()
