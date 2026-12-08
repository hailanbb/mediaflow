"""MediaFlow v2.6.25 GitHub Issues #1 & #2 全场景回归验收测试 (V01–V17).

覆盖场景：
- V01: 94664 S01 实盘样本（24 集 BDRip + E24 435B 占位 NFO），TMDB 默认 23 集 + Crunchyroll 24 集/DVD Order 24 集 -> 判 tail_special，未处置前不放行归档，移入 Season 0/S00E01 并清占位 NFO 后转 archive_ready
- V02: DVD Order 中间插入偏移（E16 番外、E17..E24 对应 E16..E23）-> 判 dvd，严禁判齐全，两阶段重编号安全归位
- V03: 无单集标题且无尾部占位信号且存在 DVD 偏移分组 -> 判 unknown，严禁放行归档
- V04: MoviePilot 缓存返回 23 集，直连 TMDB 已更新 24 集 -> 自动纠偏为 24 集
- V05 & V16 & V17: 94664 S01 实盘（E05 BDRip + ADWeb + E24）预览保留列表含全部 24 个视频（含 E24 标注超范围），清理 E05 ADWeb 后不直接变 archive_ready
- V06 & V07: 单集标题不同的 12 集剧集，默认 consistency_first 留一致 1080p，切换 quality_first 留 2160p
- V08: 连载中未集齐（E01..E05 单版，E06 双版），依锚点集保留一致版本
- V09: DDP5.1 / AAC2.0 / Atmos 7.1 不再被误判为副本标记，(1)/副本/copy/_1 正常识别
- V10 & V11 & V12 & V13: 预览手工改选保留项 + 伴生联动 + 执行校验 + 全部保留/试图全删拦截 + G24 防漂移 + 禁止跨组删特辑/加长版
- V14 & V15: 外部手动删副本后 clean-preview 返回 already_resolved_on_disk；外部误删唯一正片后 clean_done 分支实时重解析，准确识别缺集不假齐全
"""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TMP_DIR = tempfile.mkdtemp(prefix="mf_v2625_")
os.environ["MF_DATA_DIR"] = TMP_DIR
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_SOURCE_ROOT"] = "/115/src"
os.environ["MF_ARCHIVE_ROOT"] = "/115/archive"

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from app.api.archive import (
    OverflowSpecialExecuteRequest,
    OverflowSpecialPreviewRequest,
    _ArchiveRequest,
    _clean_duplicates_impl,
    clean_duplicates,
    clean_duplicates_preview,
    execute_overflow_special,
    preview_overflow_special,
)
from app.core.overflow_order import (
    has_unresolved_tmdb_order_issue,
    investigate_overflow_episode_order,
)
from app.core.review_engine import (
    extract_release_profile,
    generate_review_clean_plan,
    has_duplicate_copy_marker,
    rank_copy,
)
from app.core.season_classifier import classify_single_record, supplemental_coverage_preserved
from app.database import async_session as async_session_factory, init_db
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from sqlalchemy import select


class MockCD2:
    """内存虚拟 CloudDrive2 文件系统，支持 list_files / mkdir / move_file / rename_file / delete_file。"""

    def __init__(self, tree: dict[str, list[dict]]):
        self.tree: dict[str, list[dict]] = {
            k.rstrip("/"): [dict(item) for item in v]
            for k, v in tree.items()
        }
        self.deleted: list[str] = []
        self.moved: list[tuple[str, str]] = []
        self.renamed: list[tuple[str, str]] = []

    async def list_files(self, dir_path: str, force_refresh: bool = False):
        key = dir_path.rstrip("/")
        if key not in self.tree:
            raise FileNotFoundError(f"NotFound: {dir_path}")
        return [dict(item) for item in self.tree[key]]

    async def mkdir(self, dir_path: str):
        key = dir_path.rstrip("/")
        self.tree.setdefault(key, [])
        return {"success": True}

    async def move_file(self, source_path: str, target_parent_path: str, *, skip_existing: bool = False):
        src_dir = posixpath.dirname(source_path).rstrip("/")
        src_name = posixpath.basename(source_path)
        dst_dir = target_parent_path.rstrip("/")
        items = self.tree.get(src_dir, [])
        hit = next((f for f in items if f["name"] == src_name), None)
        if not hit:
            return {"success": False, "error": "not found"}
        self.tree.setdefault(dst_dir, [])
        if any(f["name"].lower() == src_name.lower() for f in self.tree[dst_dir]):
            if skip_existing:
                return {"success": False, "error": "exists"}
        items.remove(hit)
        moved_item = dict(hit)
        moved_item["path"] = f"{dst_dir}/{src_name}"
        self.tree[dst_dir].append(moved_item)
        self.moved.append((source_path, f"{dst_dir}/{src_name}"))
        return {"success": True}

    async def rename_file(self, file_path: str, new_name: str):
        parent = posixpath.dirname(file_path).rstrip("/")
        old_name = posixpath.basename(file_path)
        items = self.tree.get(parent, [])
        hit = next((f for f in items if f["name"] == old_name), None)
        if not hit:
            return {"success": False, "error": "not found"}
        if any(f["name"].lower() == new_name.lower() for f in items if f is not hit):
            return {"success": False, "error": "collision"}
        hit["name"] = new_name
        hit["path"] = f"{parent}/{new_name}"
        self.renamed.append((file_path, hit["path"]))
        return {"success": True}

    async def delete_file(self, file_path: str):
        parent = posixpath.dirname(file_path).rstrip("/")
        name = posixpath.basename(file_path)
        items = self.tree.get(parent, [])
        hit = next((f for f in items if f["name"] == name), None)
        if not hit:
            return {"success": False}
        items.remove(hit)
        self.deleted.append(file_path)
        return {"success": True}

    async def close(self):
        pass


class MockTMDB94664:
    """模拟 TMDB 94664（默认 23 集 + Season 0 番外 + Crunchyroll 24 集 + DVD Order 24 集）。"""

    def __init__(self, direct_s1_count: int = 23):
        self.direct_s1_count = direct_s1_count

    async def fetch_season_detail(self, tv_id: int, season_number: int, language: str | None = None):
        if season_number == 0:
            return (
                {
                    "episodes": [
                        {"episode_number": 1, "name": "番外篇「艾莉丝的哥布林讨伐」", "air_date": "2022-03-16"},
                    ]
                },
                "ok",
                None,
            )
        eps = [
            {
                "episode_number": i,
                "name": ("父子吵架" if i == 16 else ("觉醒，迈出一步" if i == 23 else f"第{i}话标题")),
                "air_date": f"2021-{(i % 12) + 1:02d}-10",
                "episode_type": "standard",
            }
            for i in range(1, self.direct_s1_count + 1)
        ]
        return {"episodes": eps}, "ok", None

    async def fetch_tv_episode_groups(self, tv_id: int):
        return (
            [
                {"id": "grp_cr", "name": "Crunchyroll", "type": 4},
                {"id": "grp_dvd", "name": "DVD Order", "type": 3},
            ],
            "ok",
            None,
        )

    async def fetch_episode_group_detail(self, group_id: str, language: str | None = None):
        base_eps = [
            {"season_number": 1, "episode_number": i, "name": ("父子吵架" if i == 16 else ("觉醒，迈出一步" if i == 23 else f"第{i}话标题")), "air_date": "2021-12-01"}
            for i in range(1, 24)
        ]
        ova = {"season_number": 0, "episode_number": 1, "name": "番外篇「艾莉丝的哥布林讨伐」", "air_date": "2022-03-16"}
        if group_id == "grp_cr":
            seq = [*base_eps, ova]
            return {"name": "Crunchyroll", "groups": [{"order": 1, "episodes": [{**e, "order": idx} for idx, e in enumerate(seq)]}]}, "ok", None
        if group_id == "grp_dvd":
            seq = [*base_eps[:15], ova, *base_eps[15:]]
            return {"name": "DVD Order", "groups": [{"order": 1, "episodes": [{**e, "order": idx} for idx, e in enumerate(seq)]}]}, "ok", None
        return {}, "not_found", "not found"


def _build_94664_live_files(include_e05_dup: bool = True) -> list[dict]:
    base = "/115/src/anime/无职转生 (2021) [tmdbid=94664]/Season 1"
    files = [
        {"id": "poster", "name": "poster.jpg", "path": f"{base}/poster.jpg", "size": 646927, "isDirectory": False},
        {"id": "snfo", "name": "season.nfo", "path": f"{base}/season.nfo", "size": 1880, "isDirectory": False},
    ]
    for i in range(1, 25):
        stem = f"无职转生 - S01E{i:02d} - Mushoku Tensei S01E{i:02d}-[1080p][BDRIP][x265.FLAC]"
        files.append({"id": f"bd_{i}", "name": f"{stem}.mkv", "path": f"{base}/{stem}.mkv", "size": 1_300_000_000, "isDirectory": False})
        if i <= 23:
            files.append({"id": f"bd_{i}_jpg", "name": f"{stem}.jpg", "path": f"{base}/{stem}.jpg", "size": 180_000, "isDirectory": False})
            files.append({"id": f"bd_{i}_nfo", "name": f"{stem}.nfo", "path": f"{base}/{stem}.nfo", "size": 2400, "isDirectory": False})
        else:
            # E24 实盘特征：仅 435B 占位 .nfo，无缩略图
            files.append({"id": "bd_24_nfo", "name": f"{stem}.nfo", "path": f"{base}/{stem}.nfo", "size": 435, "isDirectory": False})
    if include_e05_dup:
        ad = "无职转生 - S01E05 - Mushoku.Tensei.2026.S01E05.1080p.NF.WEB-DL.x264.AAC-ADWeb"
        files.append({"id": "ad_5", "name": f"{ad}.mkv", "path": f"{base}/{ad}.mkv", "size": 1_205_978_032, "isDirectory": False})
        files.append({"id": "ad_5_jpg", "name": f"{ad}.jpg", "path": f"{base}/{ad}.jpg", "size": 126_081, "isDirectory": False})
        files.append({"id": "ad_5_nfo", "name": f"{ad}.nfo", "path": f"{base}/{ad}.nfo", "size": 2284, "isDirectory": False})
        files.append({"id": "ad_5_srt", "name": f"{ad}.zh.srt", "path": f"{base}/{ad}.zh.srt", "size": 35_000, "isDirectory": False})
    return files


class TestV2625GitHubIssues(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()

    def test_v06_v07_consistency_first_vs_quality_first_with_episode_titles(self):
        """V06 & V07: 单集标题各不相同，默认保留与其余 11 集一致的 1080p-SubA，切换 quality_first 留 2160p-SubB。"""
        titles = ["序幕", "出发", "朋友", "旅途", "试炼", "重逢", "迷宫", "秘密", "抉择", "风暴", "黎明", "终章"]
        files = [
            {
                "id": f"a_{i}",
                "name": f"Show - S01E{i:02d} - {titles[i - 1]} - 1080p.WEB-DL.H265-SubA.mkv",
                "path": f"/s/A_{i:02d}.mkv",
                "size": 1_200_000_000,
                "isDirectory": False,
            }
            for i in range(1, 13)
        ]
        files.append({
            "id": "b_12",
            "name": "Show - S01E12 - 终章 - 2160p.WEB-DL.H265-SubB.mkv",
            "path": "/s/B_12.mkv",
            "size": 3_800_000_000,
            "isDirectory": False,
        })

        plan_cons = generate_review_clean_plan(files, season_number=1, total_episodes=12, strategy="consistency_first")
        self.assertTrue(plan_cons["can_clean"])
        self.assertEqual([d["path"] for d in plan_cons["to_delete"]], ["/s/B_12.mkv"])
        self.assertIn("/s/A_12.mkv", [k["path"] for k in plan_cons["to_keep"]])
        self.assertIn("SubA", plan_cons["season_consensus_summary"])
        self.assertEqual(len(plan_cons["decision_groups"]), 1)

        plan_qual = generate_review_clean_plan(files, season_number=1, total_episodes=12, strategy="quality_first")
        self.assertTrue(plan_qual["can_clean"])
        self.assertEqual([d["path"] for d in plan_qual["to_delete"]], ["/s/A_12.mkv"])
        self.assertIn("/s/B_12.mkv", [k["path"] for k in plan_qual["to_keep"]])
        self.assertNotEqual(plan_cons["plan_id"], plan_qual["plan_id"])

    def test_v08_airing_incomplete_uses_anchor_consistency(self):
        """V08: 连载中仅 1..6 集（总 12 集），E01..E05 为锚点集，E06 优先保留一致版本。"""
        files = [
            {"id": f"a_{i}", "name": f"Anime - S01E{i:02d} - EpTitle{i} - 1080p.HEVC-SubA.mkv", "path": f"/s/A{i}.mkv", "size": 900_000_000, "isDirectory": False}
            for i in range(1, 7)
        ] + [
            {"id": "b_6", "name": "Anime - S01E06 - EpTitle6 - 2160p.HEVC-SubB.mkv", "path": "/s/B6.mkv", "size": 2_500_000_000, "isDirectory": False},
        ]
        plan = generate_review_clean_plan(files, season_number=1, total_episodes=12, strategy="consistency_first")
        self.assertTrue(plan["can_clean"])
        self.assertEqual([d["path"] for d in plan["to_delete"]], ["/s/B6.mkv"])
        self.assertIn("其余 5 集一致", plan["season_consensus_summary"])

    def test_v09_ddp51_not_penalized_as_duplicate_marker(self):
        """V09: DDP5.1 / AAC2.0 / Atmos 7.1 不扣分；(1) / 副本 / copy 2 / _1 正常扣分。"""
        for clean_name in (
            "Show.S01E03.1080p.WEB-DL.DDP5.1.H.265-SubA.mkv",
            "Show.S01E03.1080p.WEB-DL.AAC2.0.H.265-SubA.mkv",
            "Show.S01E03.1080p.TrueHD.Atmos.7.1.H.265-SubA.mkv",
            "Show (2026) - S01E03 - 1080p.mkv",
        ):
            self.assertFalse(has_duplicate_copy_marker(clean_name), clean_name)
            self.assertEqual(rank_copy({"name": clean_name, "size": 100})[1], 1, clean_name)

        for dup_name in (
            "Show.S01E03.1080p (1).mkv",
            "Show.S01E03.1080p（2）.mkv",
            "Show.S01E03.1080p - 副本.mkv",
            "Show.S01E03.1080p copy 2.mkv",
            "Show.S01E03.1080p_1.mkv",
        ):
            self.assertTrue(has_duplicate_copy_marker(dup_name), dup_name)
            self.assertEqual(rank_copy({"name": dup_name, "size": 100})[1], 0, dup_name)

    def test_v11_v13_manual_override_all_keep_all_delete_and_special_isolation(self):
        """V11 & V13: 允许一组全保留；禁止全删；禁止跨组删除加长版或花絮。"""
        files = [
            {"id": "f1", "name": "Show.S01E01.1080p-SubA.mkv", "path": "/s/e1_a.mkv", "size": 1000, "isDirectory": False},
            {"id": "f2", "name": "Show.S01E01.2160p-SubB.mkv", "path": "/s/e1_b.mkv", "size": 2000, "isDirectory": False},
            {"id": "f3", "name": "Show.S01E01.加长版.1080p.mkv", "path": "/s/e1_ext.mkv", "size": 1500, "isDirectory": False},
            {"id": "f4", "name": "Show.S01E01.Vlog花絮.1080p.mkv", "path": "/s/e1_vlog.mkv", "size": 500, "isDirectory": False},
        ]
        base_plan = generate_review_clean_plan(files, 1, 1)
        self.assertEqual(len(base_plan["decision_groups"]), 1)
        gid = base_plan["decision_groups"][0]["group_id"]

        # 全保留 -> 待删为 0，manual_kept_all = True
        keep_all = generate_review_clean_plan(files, 1, 1, manual_keep_overrides={gid: ["f1", "f2"]})
        self.assertFalse(keep_all["can_clean"])
        self.assertTrue(keep_all["manual_kept_all"])
        self.assertEqual(keep_all["to_delete"], [])

        # 试图全删 -> ValueError 拒绝
        with self.assertRaises(ValueError):
            generate_review_clean_plan(files, 1, 1, manual_keep_overrides={gid: []})

        # 试图跨组指向受保护加长版/花絮 -> ValueError 拒绝
        with self.assertRaises(ValueError):
            generate_review_clean_plan(files, 1, 1, manual_keep_overrides={"ep:1|seg:none|kind:regular|ver:extended": []})

    async def test_v01_v02_v03_v04_tmdb_order_investigation_and_verdicts(self):
        """V01–V04: 94664 尾部番外判定、DVD 偏移判定、未知口径判定、MP 缓存滞后直连升级。"""
        # V01: 94664 实盘（E01..E23 正常刮削，E24 仅 435B NFO 无图）
        res_v01 = await investigate_overflow_episode_order(
            tmdb_id=94664,
            season_num=1,
            show_name="无职转生",
            recognized=list(range(1, 25)),
            current_total=23,
            season_files=_build_94664_live_files(include_e05_dup=False),
            tmdb_client=MockTMDB94664(direct_s1_count=23),
            episodes_from_mp=True,
        )
        ev01 = res_v01["tmdb_order_evidence"]
        self.assertIsNotNone(ev01)
        self.assertEqual(ev01["aired_total"], 23)
        self.assertEqual(ev01["local_order_verdict"], "tail_special")
        self.assertFalse(ev01["has_mid_shift"])
        self.assertEqual(ev01["recommended_action"], "move_tail_to_season0")
        self.assertTrue(has_unresolved_tmdb_order_issue({"tmdb_order_evidence": ev01}))

        # 未处置前，supplemental_coverage_preserved 严禁放行归档
        fake_rec = {
            "total_episodes": 23,
            "recognized_episodes": list(range(1, 25)),
            "status": "review_needed",
            "season_finished": True,
        }
        fake_ev = {
            "metadata_binding_verified": True,
            "broadcast_evidence": {"status": "finished"},
            "tmdb_order_evidence": ev01,
        }
        self.assertFalse(supplemental_coverage_preserved(fake_rec, fake_ev))
        cat, _ = classify_single_record({**fake_rec, "evidence": fake_ev})
        self.assertEqual(cat, "anomaly")

        # V02: DVD 偏移（本地 E16 标题为番外，E17 为父子吵架，E24 为觉醒迈出一步）
        dvd_files = [
            {"name": f"无职转生 - S01E{i:02d} - 第{i}话标题.mkv", "path": f"/d/e{i}.mkv", "size": 1000, "isDirectory": False}
            for i in range(1, 16)
        ] + [
            {"name": "无职转生 - S01E16 - 番外篇 艾莉丝的哥布林讨伐.mkv", "path": "/d/e16.mkv", "size": 1000, "isDirectory": False},
            {"name": "无职转生 - S01E17 - 父子吵架.mkv", "path": "/d/e17.mkv", "size": 1000, "isDirectory": False},
            {"name": "无职转生 - S01E24 - 觉醒，迈出一步.mkv", "path": "/d/e24.mkv", "size": 1000, "isDirectory": False},
        ]
        res_v02 = await investigate_overflow_episode_order(
            tmdb_id=94664,
            season_num=1,
            show_name="无职转生",
            recognized=list(range(1, 25)),
            current_total=23,
            season_files=dvd_files,
            tmdb_client=MockTMDB94664(direct_s1_count=23),
        )
        ev02 = res_v02["tmdb_order_evidence"]
        self.assertEqual(ev02["local_order_verdict"], "dvd")
        self.assertTrue(ev02["has_mid_shift"])
        self.assertEqual(ev02["recommended_action"], "renumber_dvd_to_aired")
        self.assertEqual(ev02["recommended_shift_from"], 16)

        # V03: 无单集标题且无刮削占位信号 -> 判 unknown，严禁放行
        plain_files = [
            {"name": f"Show.S01E{i:02d}.1080p.mkv", "path": f"/p/e{i}.mkv", "size": 1000, "isDirectory": False}
            for i in range(1, 25)
        ]
        res_v03 = await investigate_overflow_episode_order(
            tmdb_id=94664,
            season_num=1,
            show_name="无职转生",
            recognized=list(range(1, 25)),
            current_total=23,
            season_files=plain_files,
            tmdb_client=MockTMDB94664(direct_s1_count=23),
        )
        ev03 = res_v03["tmdb_order_evidence"]
        self.assertEqual(ev03["local_order_verdict"], "unknown")
        self.assertTrue(ev03["has_mid_shift"])

        # V04: MP 缓存滞后返回 23 集，直连 TMDB 已是 24 集 -> 自动升级为 24 集
        res_v04 = await investigate_overflow_episode_order(
            tmdb_id=94664,
            season_num=1,
            show_name="无职转生",
            recognized=list(range(1, 25)),
            current_total=23,
            season_files=plain_files,
            tmdb_client=MockTMDB94664(direct_s1_count=24),
            episodes_from_mp=True,
        )
        self.assertIsNotNone(res_v04["direct_upgrade"])
        self.assertEqual(res_v04["direct_upgrade"]["total"], 24)
        self.assertIsNone(res_v04["tmdb_order_evidence"])

    async def test_v05_v10_v12_v14_v15_v16_v17_end_to_end_api_flows(self):
        """端到端 API 闭环：V05/V10/V12/V14/V15/V16/V17 + Season 0 迁入 & DVD 重编号执行。"""
        show_path = "/115/src/anime/无职转生 (2021) [tmdbid=94664]"
        season_path = f"{show_path}/Season 1"
        live_files = _build_94664_live_files(include_e05_dup=True)

        async with async_session_factory() as db:
            t = Task(id="task_v2625", name="测试任务", source_path="/115/src", status="completed")
            db.add(t)
            order_ev_res = await investigate_overflow_episode_order(
                tmdb_id=94664,
                season_num=1,
                show_name="无职转生",
                recognized=list(range(1, 25)),
                current_total=23,
                season_files=live_files,
                tmdb_client=MockTMDB94664(direct_s1_count=23),
            )
            rec = SeasonRecord(
                id="rec_94664_s1",
                task_id=t.id,
                show_name="无职转生",
                show_path=show_path,
                season_number=1,
                season_path=season_path,
                tmdb_id="94664",
                total_episodes=23,
                local_episode_count=25,
                recognized_episodes_json=json.dumps(list(range(1, 25))),
                missing_episodes_json="[]",
                duplicate_episodes_json="[5]",
                season_finished=True,
                status="review_needed",
                status_detail="当前资料收录 23 集，本地另有集号 [24] 待核实；第 5 集另有重复版本",
                evidence_json=json.dumps({
                    "metadata_binding_verified": True,
                    "broadcast_evidence": {"status": "finished"},
                    "tmdb_order_evidence": order_ev_res["tmdb_order_evidence"],
                }, ensure_ascii=False),
            )
            db.add(rec)
            await db.commit()

            # 1. V16 & V17: 默认预览保留列表覆盖全部 24 个视频（含 E24 标注超范围），待删 E05 ADWeb 及伴生
            cd2 = MockCD2({season_path: live_files})
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await clean_duplicates_preview(
                    _ArchiveRequest(season_record_ids=[rec.id], strategy="consistency_first"),
                    db=db,
                )
            self.assertTrue(prev.ok)
            p0 = prev.previews[0]
            self.assertTrue(p0.can_clean)
            self.assertEqual(len(p0.to_keep), 24, "保留列表必须包含 E01-E23 及超范围 E24 共 24 个视频")
            e24_keep = next((k for k in p0.to_keep if k.get("episode") == 24), None)
            self.assertIsNotNone(e24_keep)
            self.assertTrue(e24_keep.get("is_out_of_range"))
            self.assertEqual(len(p0.decision_groups), 1)
            gid = p0.decision_groups[0]["group_id"]

            # 2. V10: 手工改选 E05 保留 ADWeb、淘汰 BDRip -> 伴生 .nfo/.jpg 自动切换到淘汰 BDRip，外挂字幕绝不删
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev_manual = await clean_duplicates_preview(
                    _ArchiveRequest(
                        season_record_ids=[rec.id],
                        strategy="consistency_first",
                        manual_keep_overrides={rec.id: {gid: ["ad_5"]}},
                    ),
                    db=db,
                )
            pm = prev_manual.previews[0]
            del_names = [d["name"] for d in pm.to_delete]
            self.assertTrue(any("S01E05" in n and "BDRIP" in n and n.endswith(".mkv") for n in del_names))
            self.assertTrue(any("S01E05" in n and "BDRIP" in n and n.endswith(".nfo") for n in del_names))
            self.assertFalse(any(n.endswith(".srt") for n in del_names))

            # 3. V12: 预览后目录新增视频 -> G24 拦截执行
            cd2_drifted = MockCD2({
                season_path: [
                    *live_files,
                    {"id": "new_vid", "name": "无职转生 - S01E05 - NEW.2160p.mkv", "path": f"{season_path}/new.mkv", "size": 5_000_000_000, "isDirectory": False},
                ]
            })
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2_drifted):
                res_drift = await clean_duplicates(
                    _ArchiveRequest(season_record_ids=[rec.id], plan_id=pm.plan_id),
                    db=db,
                )
            self.assertFalse(res_drift.ok)

            # 4. V05 & V16: 执行人工覆盖计划（无漂移）-> 精准删 BDRip E05，清理后状态仍保持 review_needed（不越级归档！）
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                res_exec = await clean_duplicates(
                    _ArchiveRequest(season_record_ids=[rec.id], plan_id=pm.plan_id),
                    db=db,
                )
            self.assertTrue(res_exec.ok, res_exec.message)
            await db.refresh(rec)
            self.assertEqual(rec.status, "review_needed", "清理完副本后仍有未处置 E24，不得直接跳变 archive_ready")
            self.assertEqual(json.loads(rec.duplicate_episodes_json), [])
            logs = list((await db.scalars(select(OperationLog).where(OperationLog.season_record_id == rec.id))).all())
            self.assertTrue(any(gid in (json.loads(lg.detail_json or "{}").get("manual_override_groups") or []) for lg in logs))

            # 5. V14: 外部已无副本后点 clean-preview -> already_resolved_on_disk = True
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev_after = await clean_duplicates_preview(_ArchiveRequest(season_record_ids=[rec.id]), db=db)
            self.assertTrue(prev_after.previews[0].already_resolved_on_disk)

            # 6. V01 处置执行: 预览并执行将 E24 移入 Season 0 命名为 S00E01，清理 435B 占位 NFO -> 变 23/23 archive_ready!
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                sp_prev = await preview_overflow_special(
                    OverflowSpecialPreviewRequest(season_record_id=rec.id, mode="move_tail_to_season0"),
                    db=db,
                )
            self.assertTrue(sp_prev["can_execute"], sp_prev)
            self.assertEqual(len(sp_prev["drop_placeholders"]), 1)
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                sp_exec = await execute_overflow_special(
                    OverflowSpecialExecuteRequest(plan_id=sp_prev["plan_id"]),
                    db=db,
                )
            self.assertTrue(sp_exec["ok"], sp_exec)
            await db.refresh(rec)
            self.assertEqual(rec.status, "archive_ready")
            self.assertEqual(json.loads(rec.recognized_episodes_json), list(range(1, 24)))
            s0_files = [f["name"] for f in cd2.tree[f"{show_path}/Season 0"]]
            self.assertTrue(any("S00E01" in n and n.endswith(".mkv") for n in s0_files))
            self.assertFalse(any("S01E24" in f["name"] for f in cd2.tree[season_path]))

            # 7. V15: 模拟外部手动删副本同时误删 E10 唯一正片 -> clean_done 分支实时重解析，转 download_needed 绝不假齐全
            rec2 = SeasonRecord(
                id="rec_v15_missing",
                task_id=t.id,
                show_name="外部误删测试",
                show_path="/115/src/tv/TestV15",
                season_number=1,
                season_path="/115/src/tv/TestV15/Season 1",
                tmdb_id="10001",
                total_episodes=3,
                local_episode_count=4,
                recognized_episodes_json="[1, 2, 3]",
                missing_episodes_json="[]",
                duplicate_episodes_json="[2]",
                season_finished=True,
                status="review_needed",
                status_detail="存在重复版本",
                evidence_json="{}",
            )
            db.add(rec2)
            await db.commit()
            cd2_v15 = MockCD2({
                "/115/src/tv/TestV15/Season 1": [
                    {"id": "v1", "name": "TestV15.S01E01.1080p.mkv", "path": "/115/src/tv/TestV15/Season 1/e1.mkv", "size": 1000, "isDirectory": False},
                    {"id": "v2", "name": "TestV15.S01E02.1080p.mkv", "path": "/115/src/tv/TestV15/Season 1/e2.mkv", "size": 1000, "isDirectory": False},
                    # 外部误删了 E03！
                ]
            })
            res_v15 = await _clean_duplicates_impl(
                _ArchiveRequest(season_record_ids=[rec2.id]),
                db=db,
                cd2_client=cd2_v15,
            )
            self.assertTrue(res_v15.ok)
            await db.refresh(rec2)
            self.assertEqual(rec2.status, "download_needed", "外部误删 E03 后必须识别缺集，严禁假齐全")
            self.assertEqual(json.loads(rec2.missing_episodes_json), [3])
            self.assertEqual(json.loads(rec2.recognized_episodes_json), [1, 2])

    async def test_v02_dvd_renumber_two_phase_execute(self):
        """V02 处置执行：DVD 偏移两阶段安全重编号 E16->Season 0/S00E01，E17..E18->E16..E17 零碰撞。"""
        show_path = "/115/src/anime/DVDShow (2021) [tmdbid=94664]"
        season_path = f"{show_path}/Season 1"
        files = [
            {"id": f"e{i}", "name": f"DVDShow - S01E{i:02d} - 1080p.mkv", "path": f"{season_path}/DVDShow - S01E{i:02d} - 1080p.mkv", "size": 1000, "isDirectory": False}
            for i in range(1, 19)
        ]
        cd2 = MockCD2({season_path: files})
        async with async_session_factory() as db:
            t = Task(id="task_dvd", name="DVD任务", source_path="/115/src", status="completed")
            db.add(t)
            rec = SeasonRecord(
                id="rec_dvd_s1",
                task_id=t.id,
                show_name="DVDShow",
                show_path=show_path,
                season_number=1,
                season_path=season_path,
                tmdb_id="94664",
                total_episodes=17,
                local_episode_count=18,
                recognized_episodes_json=json.dumps(list(range(1, 19))),
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                season_finished=True,
                status="review_needed",
                status_detail="DVD 偏移待处理",
                evidence_json=json.dumps({"tmdb_order_evidence": {"recommended_shift_from": 16, "recommended_special_episode": 1}}),
            )
            db.add(rec)
            await db.commit()
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await preview_overflow_special(
                    OverflowSpecialPreviewRequest(season_record_id=rec.id, mode="renumber_dvd_to_aired", shift_from_position=16),
                    db=db,
                )
            self.assertTrue(prev["can_execute"], prev)
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                ex = await execute_overflow_special(OverflowSpecialExecuteRequest(plan_id=prev["plan_id"]), db=db)
            self.assertTrue(ex["ok"], ex)
            await db.refresh(rec)
            self.assertEqual(rec.status, "archive_ready")
            self.assertEqual(json.loads(rec.recognized_episodes_json), list(range(1, 18)))
            self.assertIn("DVDShow - S00E01 - 1080p.mkv", [f["name"] for f in cd2.tree[f"{show_path}/Season 0"]])
            self.assertNotIn("DVDShow - S01E18 - 1080p.mkv", [f["name"] for f in cd2.tree[season_path]])


if __name__ == "__main__":
    unittest.main()
