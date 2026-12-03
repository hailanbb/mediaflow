"""v2.6.5 回归测试：
1. 归档端按期号拆段（PartA+PartB / Part1+Part2，如 TMDB 136503《一年一度喜剧大赛》S01 24集=12期×2段、TMDB 298626《灿烂的市集》16集）的全季覆盖核验对齐，及清理剧根空壳后同剧其余无源虚拟季记录自动联动结案。
2. 安全红线：归档分段不完整或总段数不足时仍严格阻断清源。
3. 异名归档目录原地改名（如 TMDB 104716《乘风》）源端无归并动作时不采集源季快照；多源合并时目标规范目录后台无碰撞 .nfo / 刮削刷新自动放行，而媒体文件变动、目标重名碰撞及旧源目录快照漂移严格拦截。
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
from app.core import directory_merge as merge
from app.core.directory_governance import build_physical_dir_entry
from app.models.directory_group import DirectoryGroup


class _FakeCD2WithRename(Cloud):
    def __init__(self):
        super().__init__()
        self.rename_calls: list[tuple[str, str]] = []

    async def rename_file(self, old_path: str, new_name: str):
        import posixpath

        self.rename_calls.append((old_path, new_name))
        parent = posixpath.dirname(old_path)
        new_path = f"{parent}/{new_name}"
        if old_path in self.tree:
            children = self.tree.pop(old_path)
            updated_children = []
            for ch in children:
                c2 = dict(ch)
                if str(c2.get("path", "")).startswith(old_path + "/"):
                    c2["path"] = new_path + c2["path"][len(old_path) :]
                updated_children.append(c2)
            self.tree[new_path] = updated_children
        if parent in self.tree:
            for ent in self.tree[parent]:
                if ent.get("path") == old_path:
                    ent["name"] = new_name
                    ent["path"] = new_path
        return {"success": True}


class TestV265SegmentedCleanAndMergeNfoDrift(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown
    season = f.DatabaseRegression.season

    def test_segmented_split_edition_cleanup_and_sibling_shell_closure(self):
        """复现 TMDB 136503《一年一度喜剧大赛》：归档库 12 期 PartA+PartB 共 24 段覆盖全 24 集，单清 S01 后剧根与 S02 一并收敛。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        src_show = f"{cat_src}/一年一度喜剧大赛 (2021) [tmdbid=136503]"
        src_s1 = f"{src_show}/Season 1"
        src_s2 = f"{src_show}/Season 2"
        arc_show = f"{cat_arc}/一年一度喜剧大赛 (2021) [tmdbid=136503]"
        arc_s1 = f"{arc_show}/Season 1"
        arc_s2 = f"{arc_show}/Season 2"

        disk = Cloud()
        disk.tree[cat_src] = [folder(src_show)]
        # 源端已无 Season 1 / Season 2，仅剩外层刮削外壳
        disk.tree[src_show] = [
            item(f"{src_show}/poster.jpg", 63066),
            item(f"{src_show}/season01-poster.jpg", 486359),
            item(f"{src_show}/season02-poster.jpg", 165726),
            item(f"{src_show}/tvshow.nfo", 2116),
        ]
        disk.tree[cat_arc] = [folder(arc_show)]
        disk.tree[arc_show] = [
            folder(arc_s1),
            folder(arc_s2),
            item(f"{arc_show}/tvshow.nfo", 6632),
        ]
        disk.tree[arc_s1] = []
        for p_no in range(1, 13):
            disk.tree[arc_s1].append(
                item(f"{arc_s1}/一年一度喜剧大赛 - S01E{p_no:02d}-PartA - Super.Sketch.Show.2021.S01E{p_no:02d}.PartA.1080p.mp4", 1000)
            )
            disk.tree[arc_s1].append(
                item(f"{arc_s1}/一年一度喜剧大赛 - S01E{p_no:02d}-PartB - Super.Sketch.Show.2021.S01E{p_no:02d}.PartB.1080p.mp4", 1000)
            )
        disk.tree[arc_s2] = [
            item(f"{arc_s2}/一年一度喜剧大赛 - S02E01 - PartA.mp4", 1000),
        ]

        rec_s1 = self.season(
            id="rec_136503_s1",
            show_name="一年一度喜剧大赛 (2021) [tmdbid=136503]",
            tmdb_id="136503",
            season_number=1,
            show_path=src_show,
            season_path=src_s1,
            archive_target_path=arc_s1,
            total_episodes=24,
            local_episode_count=0,
            recognized_episodes_json="[]",
            duplicate_episodes_json="[]",
            status="already_archived",
            evidence_json=json.dumps(
                {
                    "dual_archive_info": {"archived_episodes": list(range(1, 25))},
                    "source_fusion": {"tmdb_total": 24, "douban_total": 12, "is_split_edition": True},
                },
                ensure_ascii=False,
            ),
        )
        rec_s2 = self.season(
            id="rec_136503_s2",
            show_name="一年一度喜剧大赛 (2021) [tmdbid=136503]",
            tmdb_id="136503",
            season_number=2,
            show_path=src_show,
            season_path=src_s2,
            archive_target_path=arc_s2,
            total_episodes=23,
            local_episode_count=0,
            recognized_episodes_json="[]",
            duplicate_episodes_json="[]",
            status="already_archived",
            evidence_json=json.dumps(
                {
                    "dual_archive_info": {"archived_episodes": list(range(1, 24))},
                    "source_fusion": {"tmdb_total": 23, "douban_total": 12, "is_split_edition": True},
                },
                ensure_ascii=False,
            ),
        )

        async def no_group(*args, **kwargs):
            return None

        with patch.object(archive, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")), \
                patch.object(archive, "find_blocking_group_for_record", no_group):
            res = f.immediate(archive._clean_source_redundant_impl(
                archive._ArchiveRequest(season_record_ids=["rec_136503_s1"]),
                self.db,
                cd2_client=disk,
                skip_summary_refresh=True,
            ))

        self.assertTrue(res.ok, res.message)
        self.assertEqual(rec_s1.status, "cleaned_redundant")
        self.assertEqual(rec_s2.status, "cleaned_redundant")
        self.assertEqual(disk.tree[cat_src], [])
        arc_root_names = {x["name"] for x in disk.tree[arc_show] if not x["isDirectory"]}
        self.assertTrue({"poster.jpg", "season01-poster.jpg", "season02-poster.jpg"} <= arc_root_names)

    def test_incomplete_segmented_archive_still_blocks_cleanup(self):
        """安全红线：归档分段数量不足（如仅 11 期 22 段 < 24 集）时仍严格阻断删除。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        src_show = f"{cat_src}/IncompleteShow [tmdbid=888001]"
        src_s1 = f"{src_show}/Season 1"
        arc_show = f"{cat_arc}/IncompleteShow [tmdbid=888001]"
        arc_s1 = f"{arc_show}/Season 1"

        disk = Cloud()
        disk.tree[cat_src] = [folder(src_show)]
        # 场景 A：源端仅含空壳附件（无视频），归档仅 11 期 22 段 < 24 集 -> 阻断保留
        disk.tree[src_show] = [folder(src_s1), item(f"{src_show}/poster.jpg", 100)]
        disk.tree[src_s1] = [item(f"{src_s1}/season.nfo", 50)]
        disk.tree[cat_arc] = [folder(arc_show)]
        disk.tree[arc_show] = [folder(arc_s1)]
        disk.tree[arc_s1] = []
        for p_no in range(1, 12):
            disk.tree[arc_s1].append(item(f"{arc_s1}/Show - S01E{p_no:02d}-PartA.mp4", 1000))
            disk.tree[arc_s1].append(item(f"{arc_s1}/Show - S01E{p_no:02d}-PartB.mp4", 1000))

        rec = self.season(
            id="rec_inc_seg",
            show_name="IncompleteShow [tmdbid=888001]",
            tmdb_id="888001",
            season_number=1,
            show_path=src_show,
            season_path=src_s1,
            archive_target_path=arc_s1,
            total_episodes=24,
            local_episode_count=0,
            recognized_episodes_json="[]",
            duplicate_episodes_json="[]",
            status="already_archived",
            evidence_json="{}",
        )

        async def no_group(*args, **kwargs):
            return None

        with patch.object(archive, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")), \
                patch.object(archive, "find_blocking_group_for_record", no_group):
            res = f.immediate(archive._clean_source_redundant_impl(
                archive._ArchiveRequest(season_record_ids=["rec_inc_seg"]),
                self.db,
                cd2_client=disk,
                skip_summary_refresh=True,
            ))

        self.assertFalse(res.ok)
        self.assertIn(src_s1, disk.tree)
        self.assertEqual(rec.status, "already_archived")

        # 场景 B：源季已删、仅剩外层外壳，但归档分段仍不足（22 段 < 24 集，仅有 E01 整集供 target_video_eps 非空） -> 严格报无法核实全季覆盖
        disk.tree[src_show] = [item(f"{src_show}/poster.jpg", 100)]
        disk.tree.pop(src_s1, None)
        disk.tree[arc_s1].append(item(f"{arc_s1}/Show - S01E01.mp4", 1000))
        with patch.object(archive, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")), \
                patch.object(archive, "find_blocking_group_for_record", no_group):
            res_b = f.immediate(archive._clean_source_redundant_impl(
                archive._ArchiveRequest(season_record_ids=["rec_inc_seg"]),
                self.db,
                cd2_client=disk,
                skip_summary_refresh=True,
            ))
        self.assertFalse(res_b.ok)
        self.assertIn("归档目录已无法核实全季覆盖", res_b.message)
        self.assertIn(src_show, disk.tree)

    def test_alias_archive_rename_skips_source_season_snapshots(self):
        """复现 TMDB 104716《乘风》异名确认：源端仅 1 目录、仅重命名归档旧目录时，源季 .nfo 刷新不阻塞执行。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        src_show = f"{cat_src}/乘风 (2020) [tmdbid=104716]"
        src_s6 = f"{src_show}/Season 6"
        arc_old = f"{cat_arc}/乘风破浪的姐姐 (2020) [tmdbid=104716]"
        arc_s5 = f"{arc_old}/Season 5"

        disk = _FakeCD2WithRename()
        disk.tree[cat_src] = [folder(src_show)]
        disk.tree[src_show] = [folder(src_s6), item(f"{src_show}/tvshow.nfo", 500)]
        nfo_item = {
            "name": "乘风 - S06E01 - [乘风2025 第1期舞台纯享版].Sisters.Who.Make.Waves.2025.S06E01.Pure.2160p.nfo",
            "path": f"{src_s6}/乘风 - S06E01 - [乘风2025 第1期舞台纯享版].Sisters.Who.Make.Waves.2025.S06E01.Pure.2160p.nfo",
            "size": 1200,
            "id": "nfo-old-id",
            "modified": "2026-12-03T21:50:00",
            "isDirectory": False,
        }
        vid_item = item(f"{src_s6}/乘风 - S06E01 - [乘风2025 第1期舞台纯享版].Sisters.Who.Make.Waves.2025.S06E01.Pure.2160p.mkv", 99999)
        disk.tree[src_s6] = [vid_item, nfo_item]
        disk.tree[cat_arc] = [folder(arc_old)]
        disk.tree[arc_old] = [folder(arc_s5)]
        disk.tree[arc_s5] = [item(f"{arc_s5}/乘风 - S05E01.mkv", 88888)]

        entries = [
            build_physical_dir_entry(side="source", category="cat:电视剧/综艺", show_path=src_show, tmdb_id="104716", seasons=[6]),
            build_physical_dir_entry(side="archive", category="cat:电视剧/综艺", show_path=arc_old, tmdb_id="104716", seasons=[5]),
        ]
        grp = DirectoryGroup(
            id="grp_104716",
            task_id="t",
            tmdb_id="104716",
            category_key="cat:电视剧/综艺",
            group_kind="alias_dir_confirm",
            title="同 ID 异名目录",
            paths_signature="sig_104716",
            paths_json=json.dumps(entries, ensure_ascii=False),
            status="pending_confirm",
            evidence_json=json.dumps({"canonical_tmdb_title": "乘风", "canonical_tmdb_year": "2020"}, ensure_ascii=False),
        )
        self.session.add(grp)
        self.session.commit()

        with patch.object(merge, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")):
            plan = f.immediate(merge.build_directory_merge_plan(
                self.db,
                "t",
                "grp_104716",
                target_path=f"{cat_arc}/乘风 (2020) [tmdbid=104716]",
                all_seasons=True,
                cd2_client=disk,
            ))
            self.assertTrue(plan["can_execute"], plan)
            self.assertIsNotNone(plan["archive_dir_rename"])
            self.assertEqual(plan["inventory_snapshots"], {})

            # 模拟预览后 Emby 后台重写了 Season 6 的 .nfo（文件标识与修改时间变化）
            disk.tree[src_s6][1] = dict(nfo_item, id="nfo-new-id", modified="2026-12-03T21:51:10")

            exec_res = f.immediate(merge.execute_directory_merge(
                self.db,
                "t",
                "grp_104716",
                plan_id=plan["plan_id"],
                cd2_client=disk,
                skip_summary_refresh=True,
            ))

        self.assertTrue(exec_res["ok"], exec_res)
        self.assertEqual(len(disk.rename_calls), 1)
        self.assertIn(f"{cat_arc}/乘风 (2020) [tmdbid=104716]", disk.tree)

    def test_multi_source_merge_allows_target_nfo_refresh_but_blocks_media_and_old_dir_drift(self):
        """多源合并：目标规范目录无碰撞 .nfo 刷新自动放行；目标新增视频、重名碰撞或旧源目录变化仍严格阻断。"""
        cat_src = "/src/电视剧/综艺"
        cat_arc = "/arc/电视剧/综艺"
        tgt_show = f"{cat_src}/乘风 (2020) [tmdbid=104716]"
        tgt_s6 = f"{tgt_show}/Season 6"
        old_show = f"{cat_src}/乘风破浪的姐姐 (2020) [tmdbid=104716]"
        old_s6 = f"{old_show}/Season 6"

        disk = _FakeCD2WithRename()
        disk.tree[cat_src] = [folder(tgt_show), folder(old_show)]
        disk.tree[tgt_show] = [folder(tgt_s6)]
        tgt_nfo = {
            "name": "乘风 - S06E01 - Pure.nfo",
            "path": f"{tgt_s6}/乘风 - S06E01 - Pure.nfo",
            "size": 1200,
            "id": "tgt-nfo-1",
            "modified": "2026-12-03T21:50:00",
            "isDirectory": False,
        }
        tgt_vid = item(f"{tgt_s6}/乘风 - S06E01 - Pure.mkv", 50000)
        disk.tree[tgt_s6] = [tgt_vid, tgt_nfo]
        disk.tree[old_show] = [folder(old_s6)]
        old_vid = item(f"{old_s6}/乘风破浪的姐姐 - S06E02 - Show.S06E02.1080p.mkv", 60000)
        old_nfo = {
            "name": "乘风破浪的姐姐 - S06E02 - Show.S06E02.1080p.nfo",
            "path": f"{old_s6}/乘风破浪的姐姐 - S06E02 - Show.S06E02.1080p.nfo",
            "size": 900,
            "id": "old-nfo-1",
            "modified": "2026-12-03T21:50:00",
            "isDirectory": False,
        }
        disk.tree[old_s6] = [old_vid, old_nfo]
        disk.tree[cat_arc] = []

        entries = [
            build_physical_dir_entry(side="source", category="cat:电视剧/综艺", show_path=tgt_show, tmdb_id="104716", seasons=[6]),
            build_physical_dir_entry(side="source", category="cat:电视剧/综艺", show_path=old_show, tmdb_id="104716", seasons=[6]),
        ]
        grp = DirectoryGroup(
            id="grp_multi_104716",
            task_id="t",
            tmdb_id="104716",
            category_key="cat:电视剧/综艺",
            group_kind="multi_source_dirs",
            title="同 ID 多源目录",
            paths_signature="sig_multi_104716",
            paths_json=json.dumps(entries, ensure_ascii=False),
            status="pending_confirm",
            evidence_json=json.dumps({"canonical_tmdb_title": "乘风", "canonical_tmdb_year": "2020"}, ensure_ascii=False),
        )
        self.session.add(grp)
        self.session.commit()

        with patch.object(merge, "get_settings", return_value=SimpleNamespace(source_root="/src", archive_root="/arc")):
            plan = f.immediate(merge.build_directory_merge_plan(
                self.db,
                "t",
                "grp_multi_104716",
                target_path=f"{cat_arc}/乘风 (2020) [tmdbid=104716]",
                all_seasons=True,
                cd2_client=disk,
            ))
            self.assertTrue(plan["can_execute"], plan)

            # 1) 若目标目录新增视频文件 -> 严格拦截
            extra_vid = item(f"{tgt_s6}/乘风 - S06E99 - Extra.mkv", 70000)
            disk.tree[tgt_s6] = [tgt_vid, tgt_nfo, extra_vid]
            with self.assertRaisesRegex(RuntimeError, "目录文件已变化"):
                f.immediate(merge.execute_directory_merge(
                    self.db, "t", "grp_multi_104716", plan_id=plan["plan_id"], cd2_client=disk, skip_summary_refresh=True
                ))

            # 2) 若旧源目录 .nfo 发生变化 -> 严格拦截（坚守旧目录 100% 快照门禁）
            disk.tree[tgt_s6] = [tgt_vid, tgt_nfo]
            disk.tree[old_s6] = [old_vid, dict(old_nfo, id="old-nfo-changed")]
            with self.assertRaisesRegex(RuntimeError, "目录文件已变化"):
                f.immediate(merge.execute_directory_merge(
                    self.db, "t", "grp_multi_104716", plan_id=plan["plan_id"], cd2_client=disk, skip_summary_refresh=True
                ))
            disk.tree[old_s6] = [old_vid, old_nfo]

            # 3) 目标规范目录仅发生已有 E01.nfo 重写及 Emby UUID 临时刮削文件产生 -> 自动豁免放行并完成合并
            uuid_tmp = item(f"{tgt_s6}/3f96226d-c476-46a5-9763-d5def09b37a7.nfo", 1200)
            disk.tree[tgt_s6] = [tgt_vid, dict(tgt_nfo, id="tgt-nfo-refreshed", modified="2026-12-03T21:52:00"), uuid_tmp]

            async def fake_move(_cd2, src_path, target_dir, new_name, _prepared):
                import posixpath
                src_parent = posixpath.dirname(src_path)
                moved_obj = next(x for x in disk.tree[src_parent] if x["path"] == src_path)
                disk.tree[src_parent] = [x for x in disk.tree[src_parent] if x["path"] != src_path]
                new_obj = dict(moved_obj, name=new_name, path=f"{target_dir}/{new_name}")
                disk.tree[target_dir].append(new_obj)

            with patch.object(merge, "move_and_rename_file_robust", side_effect=fake_move):
                exec_res = f.immediate(merge.execute_directory_merge(
                    self.db, "t", "grp_multi_104716", plan_id=plan["plan_id"], cd2_client=disk, skip_summary_refresh=True
                ))

        self.assertTrue(exec_res["ok"], exec_res)
        self.assertEqual(exec_res["moved_count"], 2)


if __name__ == "__main__":
    unittest.main()
