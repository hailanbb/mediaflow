"""v2.5.91 回归测试：
1. 归档库异名物理目录自动探测已存季度与集数（复现 TMDB 253797 幸福伽菜子 vs 幸福加奈子 已存 S01）。
2. 离线重建与无 stable_id 通道同步保留已知 stable_id 与归档季集快照，杜绝假触发 invalidated_reason；真实 ID 替换仍严格失效（守护 R10）。
3. 异名组确认按源端名称新建目标（尚未在归档库创建）时，后续同步不误判“归档目标已消失”。
4. 源端全部季已归档/清源移除外层后自动收敛隐藏僵尸目录组（复现 TMDB 323005），含活跃季或外层保留组继续保留（复现 TMDB 308277）。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_v2551_review_closure as f
from test_v2552_recommended import Tree, folder
from test_v2559_source_cleanup import item
from app.api import tasks
from app.core.directory_governance import (
    build_physical_dir_entry,
    classify_tmdb_directory_group,
    confirm_directory_group,
    probe_archive_entry_seasons,
    sync_directory_groups_for_task,
)
from app.models.directory_group import DirectoryGroup
from app.services.gap_fill_tracker import refresh_task_summary
from app.services.source_presence import group_sources_absent


class TestV2591DirGroupCardClarity(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown

    def test_probe_archive_entry_seasons_and_lazy_backfill_for_253797(self):
        """复现 TMDB 253797：归档库异名目录含已归档 Season 1 时，自动探测出 S01 (6集) 并在目录组接口懒补全落库。"""
        arc_show = "/arc/电视剧/日本剧集/幸福加奈子的快乐杀手生活 (2025) [tmdbid=253797]"
        src_show = "/src/电视剧/日本剧集/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
        disk = Tree({
            arc_show: [
                folder(f"{arc_show}/Season 1"),
                item(f"{arc_show}/tvshow.nfo", 2681),
                item(f"{arc_show}/poster.jpg", 501990),
            ],
            f"{arc_show}/Season 1": [
                item(f"{arc_show}/Season 1/幸福加奈子的快乐杀手生活 - S01E0{ep}.mp4", 800000)
                for ep in range(1, 7)
            ],
        })

        sns, eps_map = f.immediate(probe_archive_entry_seasons(disk, arc_show))
        self.assertEqual(sns, [1])
        self.assertEqual(eps_map, {"1": [1, 2, 3, 4, 5, 6]})

        # 验证历史存量 DirectoryGroup (seasons=[]) 在请求 list_task_directory_groups 时自动懒补齐
        rec_s2 = f.SeasonRecord(
            id="rec_253797_s2",
            task_id="t",
            show_name="幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]",
            show_path=src_show,
            season_path=f"{src_show}/Season 2",
            tmdb_id="253797",
            season_number=2,
            total_episodes=5,
            local_episode_count=5,
            recognized_episodes_json="[1,2,3,4,5]",
            status="archive_ready",
            archive_target_path=f"{arc_show}/Season 2",
            season_finished=True,
        )
        legacy_entries = [
            build_physical_dir_entry(
                side="source",
                category="cat:电视剧/日本剧集",
                show_path=src_show,
                tmdb_id="253797",
                stable_id="sid_src_253797",
                seasons=[2],
                episodes_by_season={"2": [1, 2, 3, 4, 5]},
            ),
            build_physical_dir_entry(
                side="archive",
                category="cat:电视剧/日本剧集",
                show_path=arc_show,
                tmdb_id="253797",
                stable_id="sid_arc_253797",
                seasons=[],
                episodes_by_season={},
            ),
        ]
        grp = DirectoryGroup(
            id="grp_253797",
            task_id="t",
            tmdb_id="253797",
            category_key="cat:电视剧/日本剧集",
            group_kind="alias_dir_confirm",
            title="同 ID 异名目录",
            status="pending_confirm",
            paths_json=json.dumps(legacy_entries, ensure_ascii=False),
        )
        self.session.add_all([rec_s2, grp])
        self.session.commit()

        tasks._LAZY_PROBED_ARCHIVE_GROUP_PATHS.discard(("grp_253797", arc_show))
        fake_settings = type("S", (), {
            "source_root": "/src",
            "archive_root": "/arc",
            "cd2_url": "http://mock-cd2:19798",
            "cd2_token": "mock-token",
            "enable_multi_dir_governance": True,
        })()
        async def _noop_close():
            return None

        disk.close = _noop_close
        with patch("app.api.tasks.get_settings", return_value=fake_settings), \
             patch("app.core.directory_governance.get_settings", return_value=fake_settings), \
             patch("app.clients.clouddrive2.CloudDrive2Client", return_value=disk):
            res = f.immediate(tasks.list_task_directory_groups("t", self.db))

        self.assertEqual(len(res["groups"]), 1)
        g_out = res["groups"][0]
        arc_out = next(e for e in g_out["entries"] if e["side"] == "archive")
        self.assertEqual(arc_out["seasons"], [1])
        self.assertEqual(arc_out["episodes_by_season"], {"1": [1, 2, 3, 4, 5, 6]})
        # 对照矩阵也同步呈现「本季未归档（已存 S01）」
        s2_rows = g_out["coverage_matrix"][0]["rows"]
        arc_row = next(r for r in s2_rows if r["side"] == "archive")
        self.assertEqual(arc_row["coverage_text"], "本季未归档（已存 S01）")

    def test_offline_rebuild_preserves_stable_id_without_false_invalidation_while_real_replace_invalidates(self):
        """验证离线重建保留已知 stable_id 避免幽灵失效，且当真实目录替换产生新 stable_id 时仍严格失效。"""
        src_show = "/src/电视剧/日本剧集/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
        arc_show = "/arc/电视剧/日本剧集/幸福加奈子的快乐杀手生活 (2025) [tmdbid=253797]"
        fake_settings = type("S", (), {
            "source_root": "/src",
            "archive_root": "/arc",
            "enable_multi_dir_governance": True,
        })()

        initial_entries = [
            build_physical_dir_entry(
                side="source",
                category="cat:电视剧/日本剧集",
                show_path=src_show,
                tmdb_id="253797",
                stable_id="3526746402199700929",
                seasons=[2],
                episodes_by_season={"2": [1, 2, 3, 4, 5]},
            ),
            build_physical_dir_entry(
                side="archive",
                category="cat:电视剧/日本剧集",
                show_path=arc_show,
                tmdb_id="253797",
                stable_id="3111586325999122138",
                seasons=[1],
                episodes_by_season={"1": [1, 2, 3, 4, 5, 6]},
            ),
        ]
        rec_s2 = f.SeasonRecord(
            id="rec_253797_s2",
            task_id="t",
            show_name="幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]",
            show_path=src_show,
            season_path=f"{src_show}/Season 2",
            tmdb_id="253797",
            season_number=2,
            total_episodes=5,
            local_episode_count=5,
            recognized_episodes_json="[1,2,3,4,5]",
            status="archive_ready",
            archive_target_path=f"{arc_show}/Season 2",
            season_finished=True,
        )
        self.session.add(rec_s2)
        self.session.commit()

        with patch("app.core.directory_governance.get_settings", return_value=fake_settings), \
             patch("app.api.tasks.get_settings", return_value=fake_settings):
            detected = [classify_tmdb_directory_group(initial_entries, source_root="/src", archive_root="/arc")]
            synced = f.immediate(sync_directory_groups_for_task(self.db, "t", detected))
            grp = synced[0]
            # 用户确认选择按源端新剧名归档（尚未在归档库创建）
            uncreated_target = "/arc/电视剧/日本剧集/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
            f.immediate(confirm_directory_group(self.db, grp, mode="use_archive_target", target_path=uncreated_target))
            self.session.commit()

            # 执行离线重建 _rebuild_offline_directory_groups：不应丢失 stable_id 或归档季集，更不应误判失效！
            rebuilt = f.immediate(tasks._rebuild_offline_directory_groups(self.db, "t", [rec_s2]))
            self.assertEqual(len(rebuilt), 1)
            self.assertEqual(rebuilt[0]["status"], "confirmed")
            self.assertEqual(rebuilt[0]["invalidated_reason"], "")
            arc_after = next(e for e in rebuilt[0]["entries"] if e["side"] == "archive")
            self.assertEqual(arc_after["seasons"], [1])

            # R10 边界：当网盘目录被删后重建同名目录（携带了新的非空 stable_id），必须严格触发失效！
            replaced_entries = [
                {**initial_entries[0], "stable_id": "9999999999999999999"},
                initial_entries[1],
            ]
            detected_replaced = [classify_tmdb_directory_group(replaced_entries, source_root="/src", archive_root="/arc")]
            synced_replaced = f.immediate(sync_directory_groups_for_task(self.db, "t", detected_replaced))
            self.assertEqual(synced_replaced[0].status, "pending_confirm")
            self.assertIn("物理目录集合发生变化", synced_replaced[0].invalidated_reason)

    def test_archived_or_cleaned_source_hides_stale_group_while_active_shell_keeps_group(self):
        """复现 TMDB 323005 与 308277：源剧根已完整归档/清源移除后隐藏僵尸组；仍含未结案季或外层保留时继续展示。"""
        src_323005 = "/src/电视剧/日本剧集/换座位后，坐在我后面的男生好像喜欢我 (2026) [tmdbid=323005]"
        arc_323005 = "/arc/电视剧/日本剧集/换座位后，后面的男生好像喜欢我 (2026) [tmdbid=323005]"
        entries_323005 = [
            {"side": "source", "norm_path": src_323005},
            {"side": "archive", "norm_path": arc_323005},
        ]
        rec_archived = f.SeasonRecord(
            id="rec_323005",
            task_id="t",
            show_name="换座位后，坐在我后面的男生好像喜欢我 (2026) [tmdbid=323005]",
            show_path=src_323005,
            season_path=f"{src_323005}/Season 1",
            tmdb_id="323005",
            season_number=1,
            local_episode_count=8,
            status="archived",
            status_detail=f"已成功归档至 {arc_323005}/Season 1",
            season_finished=True,
        )
        self.assertTrue(group_sources_absent(entries_323005, [rec_archived]))

        # 若清源后因其他季存在而「剧集外层保留」，源剧根仍在网盘，不得提前隐藏
        rec_root_kept = f.SeasonRecord(
            id="rec_kept",
            task_id="t",
            show_name="多季剧",
            show_path=src_323005,
            season_path=f"{src_323005}/Season 1",
            tmdb_id="323005",
            season_number=1,
            local_episode_count=0,
            status="cleaned_redundant",
            status_detail="本季已清理，剧集外层保留（仍含其他季度）",
            season_finished=True,
        )
        self.assertFalse(group_sources_absent(entries_323005, [rec_root_kept]))

        # 若彻底清源移除外层，则自动隐藏并同步归零 pending_directory_groups 计数
        rec_root_removed = f.SeasonRecord(
            id="rec_removed",
            task_id="t",
            show_name="单季剧",
            show_path=src_323005,
            season_path=f"{src_323005}/Season 1",
            tmdb_id="323005",
            season_number=1,
            local_episode_count=0,
            status="cleaned_redundant",
            status_detail="本季已清理，剧集外层已移除",
            season_finished=True,
        )
        self.assertTrue(group_sources_absent(entries_323005, [rec_root_removed]))

        grp = DirectoryGroup(
            id="grp_stale_323005",
            task_id="t",
            tmdb_id="323005",
            category_key="cat:电视剧/日本剧集",
            group_kind="alias_dir_confirm",
            status="pending_confirm",
            paths_json=json.dumps(entries_323005, ensure_ascii=False),
        )
        self.session.add_all([rec_archived, grp])
        self.session.commit()
        summary = f.immediate(refresh_task_summary("t", self.db))
        self.assertEqual(summary["pending_directory_groups"], 0)


if __name__ == "__main__":
    unittest.main()
