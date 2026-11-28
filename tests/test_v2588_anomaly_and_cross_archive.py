"""v2.5.88 异常剧集误报根治、跨二级分类归档定位清源、卡片减负与详情 TMDB 链接专项回归测试。

覆盖核心场景：
1. TMDB 331304《够了，爸爸！》S01：同季同源（friDay / MWeb）分集切换罗马音 moupapa (E01-E02) 与英译名 Thats.Enough.Dad (E03-E06)，自动桥接免误报 release_title_unverified，精准转入 download_needed（缺 E07、E08）；离线重算同步自愈；异源或同集重叠的真实混放仍严格拦截。
2. 人工确认解锁闭环：异源触发的 release_title_unverified 在用户确认「当前作品与季号正确」后解除阻塞；显式多 TMDB ID 混装（mixed_works）继续保持硬拦截。
3. TMDB 298203《人类标本》S01：源端在「电视剧/日本剧集/人类标本 [tmdbid=298203]」（仅剩 NFO 附件），实际归档在「电视剧/欧美剧集/人体标本 [tmdbid=298203]」（5 集正片齐全），初检自动跨二级分类定位真实归档季并判为 already_archived（不伪造跨分类目录组阻塞），且支持一键清源连带回收源端残留目录。
4. Emby 索引命中但 CD2 全库无物理文件时：保持 archive_check 安全待核实，严禁出现“无需补缺”误导表述。
5. 前端契约：剧集卡片移除默认重复的「归档目标」展示；「查看详情」弹窗提供可点击的 TMDB 剧集页与季页外链、精准展示 release_title_unverified 结论与 TMDB 已核实下的豆瓣辅助说明。
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf-test-v2588-")
os.environ.setdefault("MF_DATA_DIR", _TMP_DATA_DIR)
atexit.register(lambda: shutil.rmtree(_TMP_DATA_DIR, ignore_errors=True))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.archive import _ArchiveRequest, _clean_source_redundant_impl
from app.core.identity_resolver import analyze_season_release_signals, reevaluate_offline_conflict
from app.core.inspector import run_inspection
from app.core.manual_confirmation import evaluate_confirmation_outcome
from app.core.season_classifier import consolidate_seasons_to_work_records
from app.database import Base
from app.models.season import SeasonRecord
from app.models.task import Task


def _dir(name: str, parent: str) -> dict:
    p = f"{parent.rstrip('/')}/{name}"
    return {"id": f"dir:{p}", "name": name, "path": p, "isDirectory": True, "size": 0}


def _file(name: str, parent: str, size: int = 1024) -> dict:
    p = f"{parent.rstrip('/')}/{name}"
    return {"id": f"file:{p}", "name": name, "path": p, "isDirectory": False, "size": size}


class FakeTreeCD2:
    def __init__(self, tree: dict[str, list[dict]]):
        self.tree = {k.rstrip("/"): list(v) for k, v in tree.items()}
        self.deleted_paths: list[str] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = path.rstrip("/")
        if norm not in self.tree:
            raise FileNotFoundError(f"not found: {norm}")
        return list(self.tree[norm])

    async def delete_file(self, path: str) -> dict:
        norm = path.rstrip("/")
        self.deleted_paths.append(norm)
        self.tree.pop(norm, None)
        # 同步移除子路径与父目录中的条目
        for k in [k for k in list(self.tree.keys()) if k.startswith(norm + "/")]:
            self.tree.pop(k, None)
        parent = norm.rsplit("/", 1)[0] if "/" in norm else ""
        if parent in self.tree:
            self.tree[parent] = [e for e in self.tree[parent] if e["path"].rstrip("/") != norm]
        return {"success": True}

    async def close(self) -> None:
        return None


class DummyTMDB331304:
    async def fetch_tv_detail(self, tmdb_id: int, language: str = "zh-CN"):
        if int(tmdb_id) == 331304:
            if language == "en-US":
                return (
                    {
                        "id": 331304,
                        "name": "Cut, Dad! Are We the “Best” Family?",
                        "original_name": "もうパパ！",
                        "status": "Ended",
                        "first_air_date": "2026-10-04",
                        "seasons": [{"season_number": 1, "episode_count": 8, "air_date": "2026-10-04"}],
                    },
                    "ok",
                    "",
                )
            return (
                {
                    "id": 331304,
                    "name": "够了，爸爸！",
                    "original_name": "もうパパ！",
                    "status": "Ended",
                    "first_air_date": "2026-10-04",
                    "seasons": [{"season_number": 1, "episode_count": 8, "air_date": "2026-10-04"}],
                },
                "ok",
                "",
            )
        if int(tmdb_id) == 298203:
            return (
                {
                    "id": 298203,
                    "name": "人体标本",
                    "original_name": "人間標本",
                    "status": "Ended",
                    "first_air_date": "2025-12-19",
                    "seasons": [{"season_number": 1, "episode_count": 5, "air_date": "2025-12-19"}],
                },
                "ok",
                "",
            )
        return None, "not_found", ""

    async def fetch_tv_aliases(self, tmdb_id: int):
        if int(tmdb_id) == 331304:
            return {
                "aliases": ["够了，爸爸！", "もうパパ！", "Mo Papa", "Mou Papa!"],
                "en_name": "Cut, Dad! Are We the “Best” Family?",
                "translations_ok": True,
            }
        if int(tmdb_id) == 298203:
            return {
                "aliases": ["人体标本", "人間標本", "Human Specimens", "人类标本"],
                "en_name": "Human Specimens",
                "translations_ok": True,
            }
        return {"aliases": [], "en_name": "", "translations_ok": True}

    async def fetch_season_detail(self, tmdb_id: int, season_number: int, language: str = "zh-CN"):
        if int(tmdb_id) == 331304 and int(season_number) == 1:
            eps = [
                {"episode_number": i, "name": f"第 {i} 集", "air_date": f"2026-10-{i:02d}"}
                for i in range(1, 9)
            ]
            return ({"season_number": 1, "air_date": "2026-10-04", "episodes": eps}, "ok", "")
        if int(tmdb_id) == 298203 and int(season_number) == 1:
            eps = [
                {"episode_number": i, "name": f"第 {i} 集", "air_date": "2025-12-19"}
                for i in range(1, 6)
            ]
            return ({"season_number": 1, "air_date": "2025-12-19", "episodes": eps}, "ok", "")
        return None, "not_found", ""


class TestV2588AnomalyAndCrossArchive(unittest.IsolatedAsyncioTestCase):
    async def test_01_tmdb_331304_same_lineage_romaji_and_english_bridged(self):
        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        show_dir = f"{src_cat}/够了，爸爸！ (2026) [tmdbid=331304]"
        s1_dir = f"{show_dir}/Season 1"
        s1_files = [
            _file("season.nfo", s1_dir, 914),
            _file("够了，爸爸！ - S01E01 - moupapa.S01E01.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
            _file("够了，爸爸！ - S01E02 - moupapa.S01E02.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
            _file("够了，爸爸！ - S01E03 - Thats.Enough.Dad.S01E03.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
            _file("够了，爸爸！ - S01E04 - Thats.Enough.Dad.S01E04.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
            _file("够了，爸爸！ - S01E05 - Thats.Enough.Dad.S01E05.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
            _file("够了，爸爸！ - S01E06 - Thats.Enough.Dad.S01E06.1080p.friDay.WEB-DL.AAC2.0.H.264-MWeb.mkv", s1_dir, 3_300_000_000),
        ]
        cd2 = FakeTreeCD2({
            src_cat: [_dir("够了，爸爸！ (2026) [tmdbid=331304]", src_cat)],
            show_dir: [_dir("Season 1", show_dir)],
            s1_dir: s1_files,
            "/115/Library_incs/nas.finish/电视剧": [_dir("日本剧集", "/115/Library_incs/nas.finish/电视剧")],
            "/115/Library_incs/nas.finish/电视剧/日本剧集": [],
        })

        res = await run_inspection(
            task_id="t-331304",
            source_path=src_cat,
            cd2_client=cd2,
            mp_client=None,
            tmdb_client=DummyTMDB331304(),
            archive_root="/115/Library_incs/nas.finish",
            global_source_root="/115/Library_incs/nas",
        )
        self.assertEqual(len(res.seasons), 1)
        s = res.seasons[0]
        self.assertEqual(s.status, "download_needed")
        self.assertEqual(s.total_episodes, 8)
        self.assertTrue(s.season_finished)
        self.assertEqual(s.recognized_episodes, [1, 2, 3, 4, 5, 6])
        self.assertEqual(s.missing_episodes, [7, 8])
        self.assertFalse(s.conflict.get("blocking"))
        self.assertTrue(s.evidence["release_evidence"]["release_title_bridged"])

        # 离线重算亦能解除历史遗留的 release_title_unverified 阻塞
        old_conflict = {
            "kind": "release_title_unverified",
            "blocking": True,
            "ambiguous": True,
            "clues": ["moupapa", "Thats Enough Dad"],
            "sample_files": [f["name"] for f in s1_files[1:6]],
        }
        still_blocking, _, sig = reevaluate_offline_conflict(
            show_name="够了，爸爸！ (2026) [tmdbid=331304]",
            tmdb_id="331304",
            season_number=1,
            conflict=old_conflict,
            evidence={"matched_work": s.evidence["matched_work"], "release_evidence": old_conflict},
        )
        self.assertFalse(still_blocking)
        self.assertFalse(sig["mixed_works"])

        # 反例：不同压制组且同集重叠（真实跨剧混放）必须继续拦截！
        mixed_files = [
            _file("moupapa.S01E01.1080p.WEB-DL-MWeb.mkv", s1_dir, 1000),
            _file("Completely.Different.Show.S01E01.1080p.WEB-DL-OTHERGRP.mkv", s1_dir, 1000),
        ]
        bad_sig = analyze_season_release_signals(
            mixed_files, [], "够了，爸爸！ (2026) [tmdbid=331304]", s.evidence["matched_work"]
        )
        self.assertTrue(bad_sig["mixed_works"])

    async def test_02_manual_confirmation_clears_release_title_unverified_but_keeps_explicit_id_mix(self):
        # 1) release_title_unverified 经用户确认归属正确后解除死锁
        out = evaluate_confirmation_outcome(
            conf={"identity_confirmed": True, "confirmed_total_episodes": 8, "broadcast_status": "finished"},
            tmdb_id="331304",
            season_number=1,
            recognized_episodes=[1, 2, 3, 4, 5, 6],
            archived_episodes=[],
            emby_episodes=[],
            duplicate_episodes=[],
            current_total_episodes=8,
            current_season_finished=True,
            current_status="identity_review",
            current_status_detail="发行名对应关系尚未核实",
            evidence={"release_evidence": {"mixed_works": True, "explicit_file_tmdb_conflicts": []}},
            conflict={"kind": "release_title_unverified", "blocking": True, "ambiguous": True},
        )
        self.assertTrue(out["identity_cleared"])
        self.assertEqual(out["status"], "download_needed")
        self.assertEqual(out["predicted_category"], "download")
        self.assertEqual(out["missing_episodes"], [7, 8])

        # 2) 显式多 TMDB ID 文件混放仍严格拦截
        out_hard = evaluate_confirmation_outcome(
            conf={"identity_confirmed": True, "confirmed_total_episodes": 8, "broadcast_status": "finished"},
            tmdb_id="331304",
            season_number=1,
            recognized_episodes=[1, 2],
            archived_episodes=[],
            emby_episodes=[],
            duplicate_episodes=[],
            current_total_episodes=8,
            current_season_finished=True,
            current_status="identity_review",
            current_status_detail="显式多 ID 混放",
            evidence={"release_evidence": {"mixed_works": True, "distinct_file_tmdb_ids": ["331304", "999999"]}},
            conflict={"kind": "mixed_works", "blocking": True, "ambiguous": False},
        )
        self.assertFalse(out_hard["identity_cleared"])
        self.assertEqual(out_hard["predicted_category"], "anomaly")

    async def test_03_tmdb_298203_cross_category_archive_located_and_source_shell_cleaned(self):
        src_root = "/115/Library_incs/nas"
        arc_root = "/115/Library_incs/nas.finish"
        src_cat = f"{src_root}/电视剧/日本剧集"
        src_show = f"{src_cat}/人类标本 (2025) [tmdbid=298203]"
        src_s1 = f"{src_show}/Season 1"

        arc_tv = f"{arc_root}/电视剧"
        arc_jp = f"{arc_tv}/日本剧集"
        arc_west = f"{arc_tv}/欧美剧集"
        arc_show = f"{arc_west}/人体标本 (2025) [tmdbid=298203]"
        arc_s1 = f"{arc_show}/Season 1"

        cd2 = FakeTreeCD2({
            src_cat: [_dir("人类标本 (2025) [tmdbid=298203]", src_cat)],
            src_show: [
                _dir("Season 1", src_show),
                _file("tvshow.nfo", src_show, 2985),
                _file("poster.jpg", src_show, 293880),
            ],
            src_s1: [
                _file("season.nfo", src_s1, 367),
                *[_file(f"人类标本 - S01E0{i}.nfo", src_s1, 2000) for i in range(1, 6)],
            ],
            arc_tv: [_dir("日本剧集", arc_tv), _dir("欧美剧集", arc_tv)],
            arc_jp: [],
            arc_west: [_dir("人体标本 (2025) [tmdbid=298203]", arc_west)],
            arc_show: [
                _dir("Season 1", arc_show),
                _file("tvshow.nfo", arc_show, 3166),
                _file("poster.jpg", arc_show, 1343218),
            ],
            arc_s1: [
                *[_file(f"人体标本 - S01E0{i} - [人类标本].Human.Specimens.S01E0{i}.1080p-CMCTV.mkv", arc_s1, 2_500_000_000) for i in range(1, 6)],
            ],
        })

        res = await run_inspection(
            task_id="t-298203",
            source_path=src_cat,
            cd2_client=cd2,
            mp_client=None,
            tmdb_client=DummyTMDB331304(),
            archive_root=arc_root,
            global_source_root=src_root,
        )
        self.assertEqual(len(res.seasons), 1)
        s = res.seasons[0]
        self.assertEqual(s.status, "already_archived")
        self.assertEqual(s.archive_target_path, arc_s1)
        self.assertTrue(s.evidence["dual_archive_info"]["cross_category_archive"])
        self.assertEqual(res.directory_groups, [], "跨二级分类归档不得混入源分类多目录组造成死锁")

        works, counts = consolidate_seasons_to_work_records([s])
        self.assertEqual(counts["review"], 1)
        self.assertEqual(works[0]["main_category"], "review")

        # 验证执行「清理已归档源端」可跨二级分类核验真实归档正片并连带清理源端 NFO 空壳与外层剧根
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        from unittest.mock import patch
        mock_settings = type(
            "S",
            (),
            {"source_root": src_root, "archive_root": arc_root, "enable_multi_dir_governance": True},
        )()
        async with Session() as db:
            db.add(Task(id="t-298203", name="日本剧集", source_path=src_cat, media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="rec-298203",
                task_id="t-298203",
                show_name=s.show_name,
                show_path=s.show_path,
                tmdb_id=int(s.tmdb_id),
                season_number=1,
                season_path=s.season_path,
                total_episodes=5,
                local_episode_count=0,
                recognized_episodes_json="[]",
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                status="already_archived",
                status_detail=s.status_detail,
                archive_target_path=arc_s1,
                season_finished=True,
                evidence_json=json.dumps(s.evidence, ensure_ascii=False),
                conflict_json="{}",
                mapping_json="{}",
            )
            db.add(rec)
            await db.commit()

            with patch("app.api.archive.get_settings", return_value=mock_settings):
                clean_res = await _clean_source_redundant_impl(
                    _ArchiveRequest(season_record_ids=["rec-298203"]),
                    db,
                    cd2_client=cd2,
                )
            self.assertTrue(clean_res.ok, clean_res.message)
            await db.refresh(rec)
            self.assertEqual(rec.status, "cleaned_redundant")
            self.assertIn(src_s1, cd2.deleted_paths)
            self.assertIn(src_show, cd2.deleted_paths)
            self.assertIn(arc_s1, cd2.tree, "归档库跨分类真实正片目录必须完好无损")
        await engine.dispose()

    async def test_04_emby_only_unlocated_archive_never_claims_no_gap_fill_needed(self):
        src_root = "/115/Library_incs/nas"
        arc_root = "/115/Library_incs/nas.finish"
        src_cat = f"{src_root}/电视剧/日本剧集"
        src_show = f"{src_cat}/人类标本 (2025) [tmdbid=298203]"
        src_s1 = f"{src_show}/Season 1"

        cd2 = FakeTreeCD2({
            src_cat: [_dir("人类标本 (2025) [tmdbid=298203]", src_cat)],
            src_show: [_dir("Season 1", src_show)],
            src_s1: [_file("season.nfo", src_s1, 367)],
            f"{arc_root}/电视剧": [_dir("日本剧集", f"{arc_root}/电视剧")],
            f"{arc_root}/电视剧/日本剧集": [],
        })
        fake_mp = AsyncMock()
        fake_mp.check_mediaserver_exists_remote = AsyncMock(
            return_value={"checked": True, "season_episodes": {1: [1, 2, 3, 4, 5]}, "error": ""}
        )
        res = await run_inspection(
            task_id="t-emby-stale",
            source_path=src_cat,
            cd2_client=cd2,
            mp_client=fake_mp,
            tmdb_client=DummyTMDB331304(),
            archive_root=arc_root,
            global_source_root=src_root,
        )
        s = res.seasons[0]
        self.assertEqual(s.status, "archive_check")
        self.assertIn("Emby", s.status_detail)
        self.assertNotIn("无需补缺", s.status_detail)
        self.assertIn("未定位到物理正片", s.status_detail)

    def test_05_frontend_card_declutter_and_detail_tmdb_link_contract(self):
        html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
        # 1. 剧集卡片区域不再渲染冗余的 归档目标：item.pathB
        card_slice_start = html.index("const assocRecs = item.associatedRecords || [];")
        card_slice_end = html.index("openGapFillDetail('${item.id}')")
        card_template = html[card_slice_start:card_slice_end]
        self.assertNotIn("归档目标：", card_template)
        self.assertIn("<b>源端：</b>", card_template)

        # 2. 详情弹窗包含可点击的 TMDB 剧集页与季页外链
        detail_start = html.index("function openGapFillDetail(recordId)")
        detail_end = html.index("function openSeasonMappingModal(recordId)")
        detail_fn = html[detail_start:detail_end]
        self.assertIn("https://www.themoviedb.org/tv/${rawTmdbStr}", detail_fn)
        self.assertIn("${tmdbShowUrl}/season/${seasonNumInt}", detail_fn)
        self.assertIn("查看剧集", detail_fn)


if __name__ == "__main__":
    unittest.main()
