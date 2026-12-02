"""v2.6.2 第三批交付验收与性能基准测试套件：
- Item 5: 大任务先轻量分类、确定页签成员后再生成完整卡片明细
  1. 200 季连载隔离样本访问「无合格资源」空页签：完整明细生成次数从 200 降为 0；
  2. 混入跨目录同季（互补归档 / 待确认合并 / 跨目录补缺状态提升）、部分集已推送、全量已推送待入库、确认无资源、异常与跳过样本：
     逐页签对照改造前后作品 ID、分类计数、排序、关联目录及补缺回执 100% 一致；
  3. 实测并输出同一数据集改造前后接口耗时 (ms) 与返回 JSON 体积 (Bytes)。
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP_DIR = tempfile.TemporaryDirectory(prefix="mf_test_v262_batch3_")
os.environ["MF_DATA_DIR"] = _TMP_DIR.name

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import tasks
from app.core import season_classifier
from app.database import Base
from app.models.directory_group import DirectoryGroup
from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.download_service import save_gap_fill_work_preference
from app.services.gap_fill_tracker import (
    build_identity_key,
    compute_inspection_integrity_summary,
    prefetch_gap_fill_state,
    refresh_task_summary,
)
from app.services.source_cleanup_state import pending_root_cleanup_ids


async def _legacy_get_task_seasons_reference(
    task_id: str,
    db: AsyncSession,
    *,
    status: str | None = None,
    gap_view: str | None = None,
) -> list[dict]:
    """改造前基准参考实现（全量先序列化 200+ 季再筛选页签），用于逐字段回归比对与耗时对照。"""
    task = await db.get(Task, task_id)
    terminal_tuple = ("manually_handled", "verified_complete", "cleaned_redundant", "source_absent", "archived")
    if status and status in terminal_tuple:
        return []
    stmt = (
        select(SeasonRecord)
        .where(
            SeasonRecord.task_id == task_id,
            SeasonRecord.status.not_in(tuple(s for s in terminal_tuple if s != "cleaned_redundant")),
        )
        .order_by(SeasonRecord.show_name, SeasonRecord.season_number)
    )
    records = list((await db.execute(stmt)).scalars().all())
    pending_roots = await pending_root_cleanup_ids(db, records)
    records = [r for r in records if r.status != "cleaned_redundant" or r.id in pending_roots]
    ledger = await prefetch_gap_fill_state(db, task_id, records)
    preferences = await season_classifier.prefetch_gap_preferences(db, records)
    serialized = [
        await tasks._serialize_season_record(db, r, ledger=ledger, preferences=preferences, task=task)
        for r in records
    ]
    for item in serialized:
        if item["id"] in pending_roots:
            item["status"] = "already_archived"
            item["status_detail"] = "本季已清理，旧回执显示剧集外层未清完；可继续核验并收尾"
            item["evidence"]["source_root_followup"] = True

    pending_dg = (
        await db.execute(
            select(DirectoryGroup.id).where(
                DirectoryGroup.task_id == task_id,
                DirectoryGroup.status == "pending_confirm",
            )
        )
    ).scalars().all()
    work_records, _ = season_classifier.consolidate_seasons_to_work_records(serialized, set(pending_dg))
    raw_summary = tasks._safe_json(task.summary_json, {})
    if isinstance(raw_summary, dict) and isinstance(raw_summary.get("inspection_integrity"), dict):
        compute_inspection_integrity_summary(work_records, raw_summary.get("inspection_integrity"))

    if status:
        status_to_cat = {
            "airing": "airing",
            "archive": "archive",
            "archive_ready": "archive",
            "period_ready": "archive",
            "download": "download",
            "download_needed": "download",
            "period_missing": "download",
            "review": "review",
            "anomaly": "anomaly",
            "held": "held",
        }
        groups = {
            "archive_ready": ("archive_ready", "period_ready"),
            "review_needed": ("review_needed", "period_review", "identity_review", "already_archived"),
            "download_needed": ("download_needed", "period_missing"),
        }
        if status in status_to_cat:
            target_cat = status_to_cat[status]
            work_records = [w for w in work_records if w.get("main_category") == target_cat]
        else:
            allowed_st = groups.get(status, (status,))
            work_records = [
                w for w in work_records
                if w.get("status") in allowed_st and w.get("main_category") != "airing"
            ]

    if gap_view is not None:
        work_records = [
            item
            for item in work_records
            if item.get("main_category") == "download"
            and (item.get("gap_fill_state") or {}).get("view_bucket") == gap_view
        ]
    return work_records


class TestV262Batch3LargeTaskTabPerf(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    def _make_airing_season(self, task_id: str, idx: int) -> SeasonRecord:
        name = f"连载番剧_{idx:03d} (2026) [tmdbid={50000 + idx}]"
        ev = {
            "genres": [16, 10759],
            "broadcast_evidence": {
                "status": "airing",
                "schedule_verified": True,
                "aired_episodes": [1, 2, 3, 4],
                "upcoming_episodes": [5, 6, 7, 8, 9, 10, 11, 12],
                "next_episode_number": 5,
                "next_air_date": "2026-12-08",
            },
            "release_evidence": {
                "sample_files": [f"[SubGroup] AiringShow_{idx:03d} - {ep:02d} [1080p].mkv" for ep in range(1, 5)]
            },
        }
        mapping = {
            "season_number": 1,
            "episode_map": {str(ep): f"/src/动漫/{name}/Season 1/S01E{ep:02d}.mkv" for ep in range(1, 5)},
        }
        return SeasonRecord(
            id=f"air_{idx:03d}",
            task_id=task_id,
            show_name=name,
            show_path=f"/src/动漫/{name}",
            season_path=f"/src/动漫/{name}/Season 1",
            tmdb_id=str(50000 + idx),
            season_number=1,
            total_episodes=12,
            local_episode_count=4,
            recognized_episodes_json="[1, 2, 3, 4]",
            missing_episodes_json="[]",
            duplicate_episodes_json="[]",
            status="airing",
            status_detail="连载中：已播 4 集，已收 4 集",
            season_finished=False,
            evidence_json=json.dumps(ev, ensure_ascii=False),
            conflict_json="{}",
            mapping_json=json.dumps(mapping, ensure_ascii=False),
        )

    async def test_200_airing_seasons_empty_no_resource_tab_zero_detail_generation(self):
        """验收第 5 项核心指标：200 季全连载样本访问「无合格资源」页签，完整明细生成次数从 200 降为 0。"""
        async with self.sessions() as db:
            db.add(Task(id="t200", name="200季连载压测任务", media_type="tv", source_path="/src/动漫", status="completed"))
            db.add_all([self._make_airing_season("t200", i) for i in range(200)])
            await db.commit()

        # 统计改造前参考路径的明细生成次数与耗时
        orig_serialize = tasks._serialize_season_record
        legacy_detail_calls = 0

        async def _counted_legacy(*args, **kwargs):
            nonlocal legacy_detail_calls
            legacy_detail_calls += 1
            return await orig_serialize(*args, **kwargs)

        legacy_times_ms: list[float] = []
        with patch.object(tasks, "_serialize_season_record", side_effect=_counted_legacy):
            for run_i in range(5):
                async with self.sessions() as db:
                    if run_i == 0:
                        legacy_detail_calls = 0
                    t0 = time.perf_counter()
                    legacy_res = await _legacy_get_task_seasons_reference("t200", db, gap_view="no_resource")
                    legacy_times_ms.append((time.perf_counter() - t0) * 1000.0)
                    if run_i == 0:
                        first_legacy_calls = legacy_detail_calls
                        self.assertEqual(legacy_res, [])
                        self.assertEqual(first_legacy_calls, 200)

        # 统计改造后新路径的明细生成次数与耗时
        new_detail_calls = 0
        new_materialize_calls = 0
        orig_materialize = season_classifier.materialize_work_season_group

        async def _counted_new(*args, **kwargs):
            nonlocal new_detail_calls
            new_detail_calls += 1
            return await orig_serialize(*args, **kwargs)

        def _counted_mat(*args, **kwargs):
            nonlocal new_materialize_calls
            new_materialize_calls += 1
            return orig_materialize(*args, **kwargs)

        new_times_ms: list[float] = []
        with (
            patch.object(tasks, "_serialize_season_record", side_effect=_counted_new),
            patch.object(season_classifier, "materialize_work_season_group", side_effect=_counted_mat),
        ):
            for run_i in range(5):
                async with self.sessions() as db:
                    if run_i == 0:
                        new_detail_calls = 0
                        new_materialize_calls = 0
                    t0 = time.perf_counter()
                    new_res = await tasks.get_task_seasons("t200", db=db, gap_view="no_resource")
                    new_times_ms.append((time.perf_counter() - t0) * 1000.0)
                    if run_i == 0:
                        self.assertEqual(new_res, [])
                        self.assertEqual(new_detail_calls, 0, "空页签完整明细生成次数必须从 200 降为 0！")
                        self.assertEqual(new_materialize_calls, 0, "空页签卡片物化次数必须为 0！")

            # 同步验证其他空模块页签同样为 0 次明细生成
            for empty_status in ("archive", "review", "anomaly", "download", "held"):
                new_detail_calls = 0
                async with self.sessions() as db:
                    res_empty = await tasks.get_task_seasons("t200", status=empty_status, db=db)
                self.assertEqual(res_empty, [])
                self.assertEqual(new_detail_calls, 0)

        med_legacy = statistics.median(legacy_times_ms)
        med_new = statistics.median(new_times_ms)
        payload_bytes = len(json.dumps(new_res, ensure_ascii=False).encode("utf-8"))
        print(
            f"\n[Benchmark 200 Airing -> gap_view=no_resource] "
            f"detail_calls: 200 -> 0 | median_latency: {med_legacy:.2f}ms -> {med_new:.2f}ms "
            f"({med_legacy / max(med_new, 0.01):.1f}x faster) | payload={payload_bytes} B"
        )

    async def test_mixed_dataset_exact_parity_with_legacy_pipeline(self):
        """混入跨目录同季、部分集已推送、全量已推送与确认无资源样本，验证作品 ID、分类计数、排序与回执完全一致。"""
        async with self.sessions() as db:
            db.add(Task(id="tmix", name="混合大任务一致性核验", media_type="tv", source_path="/src", status="completed"))
            db.add_all([self._make_airing_season("tmix", i) for i in range(200)])

            # 1) 跨目录同季互补齐全可归档 (tmdb=7001, DirA: 1-3, DirB: 4-6, total=6)
            db.add_all(
                [
                    SeasonRecord(
                        id="comp_a",
                        task_id="tmix",
                        show_name="跨目录互补剧 (2025)",
                        show_path="/src/国产剧/跨目录互补剧_A",
                        season_path="/src/国产剧/跨目录互补剧_A/Season 1",
                        tmdb_id="7001",
                        season_number=1,
                        total_episodes=6,
                        local_episode_count=3,
                        recognized_episodes_json="[1, 2, 3]",
                        missing_episodes_json="[4, 5, 6]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        archive_target_path="/archive/国产剧/跨目录互补剧 (2025) [tmdbid=7001]",
                        season_finished=True,
                        evidence_json="{}",
                    ),
                    SeasonRecord(
                        id="comp_b",
                        task_id="tmix",
                        show_name="跨目录互补剧 (2025)",
                        show_path="/src/国产剧/跨目录互补剧_B",
                        season_path="/src/国产剧/跨目录互补剧_B/Season 1",
                        tmdb_id="7001",
                        season_number=1,
                        total_episodes=6,
                        local_episode_count=3,
                        recognized_episodes_json="[4, 5, 6]",
                        missing_episodes_json="[1, 2, 3]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        archive_target_path="/archive/国产剧/跨目录互补剧 (2025) [tmdbid=7001]",
                        season_finished=True,
                        evidence_json="{}",
                    ),
                ]
            )

            # 2) 跨目录同季待确认合并 -> review (tmdb=7002)
            db.add(
                DirectoryGroup(
                    id="dg_7002",
                    task_id="tmix",
                    tmdb_id="7002",
                    category_key="韩剧",
                    title="多目录待归并剧",
                    paths_json=json.dumps(["/src/韩剧/多目录待归并剧_1", "/src/韩剧/多目录待归并剧_2"]),
                    status="pending_confirm",
                )
            )
            db.add_all(
                [
                    SeasonRecord(
                        id="merge_1",
                        task_id="tmix",
                        show_name="多目录待归并剧",
                        show_path="/src/韩剧/多目录待归并剧_1",
                        season_path="/src/韩剧/多目录待归并剧_1/Season 1",
                        tmdb_id="7002",
                        season_number=1,
                        total_episodes=8,
                        local_episode_count=8,
                        recognized_episodes_json="[1,2,3,4,5,6,7,8]",
                        missing_episodes_json="[]",
                        duplicate_episodes_json="[]",
                        status="archive_ready",
                        season_finished=True,
                        evidence_json=json.dumps({"directory_group": {"id": "dg_7002", "requires_confirm": True}}),
                    ),
                    SeasonRecord(
                        id="merge_2",
                        task_id="tmix",
                        show_name="多目录待归并剧",
                        show_path="/src/韩剧/多目录待归并剧_2",
                        season_path="/src/韩剧/多目录待归并剧_2/Season 1",
                        tmdb_id="7002",
                        season_number=1,
                        total_episodes=8,
                        local_episode_count=4,
                        recognized_episodes_json="[1,2,3,4]",
                        missing_episodes_json="[5,6,7,8]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        season_finished=True,
                        evidence_json=json.dumps({"directory_group": {"id": "dg_7002", "requires_confirm": True}}),
                    ),
                ]
            )

            # 3) 跨目录同季补缺：主目录已记 zero_hits (no_resource)，副目录仍为 todo -> 归并后必须保持 todo！ (tmdb=7003)
            db.add_all(
                [
                    SeasonRecord(
                        id="xdir_dl_1",
                        task_id="tmix",
                        show_name="跨目录补缺提升剧",
                        show_path="/src/日剧/跨目录补缺提升剧_1",
                        season_path="/src/日剧/跨目录补缺提升剧_1/Season 1",
                        tmdb_id="7003",
                        season_number=1,
                        total_episodes=10,
                        local_episode_count=8,
                        recognized_episodes_json="[1,2,3,4,5,6,7,8]",
                        missing_episodes_json="[9,10]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        season_finished=True,
                        evidence_json="{}",
                    ),
                    SeasonRecord(
                        id="xdir_dl_2",
                        task_id="tmix",
                        show_name="跨目录补缺提升剧",
                        show_path="/src/日剧/跨目录补缺提升剧_2",
                        season_path="/src/日剧/跨目录补缺提升剧_2/Season 1",
                        tmdb_id="7003",
                        season_number=1,
                        total_episodes=10,
                        local_episode_count=5,
                        recognized_episodes_json="[1,2,3,4,5]",
                        missing_episodes_json="[6,7,8,9,10]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        season_finished=True,
                        evidence_json="{}",
                    ),
                ]
            )
            db.add(
                GapFillSeasonRun(
                    task_id="tmix",
                    season_path="/src/日剧/跨目录补缺提升剧_1/Season 1",
                    season_record_id="xdir_dl_1",
                    season_number=1,
                    show_name="跨目录补缺提升剧",
                    identity_key=build_identity_key("跨目录补缺提升剧", "7003", 1),
                    outcome_status="zero_hits",
                    target_episodes_json="[9, 10]",
                )
            )

            # 4) 部分集已推送 (缺 5, 6；其中 E05 已推送 queued，E06 仍待补 -> todo) (tmdb=7004)
            partial_rec = SeasonRecord(
                id="dl_partial",
                task_id="tmix",
                show_name="部分集已推送剧",
                show_path="/src/美剧/部分集已推送剧",
                season_path="/src/美剧/部分集已推送剧/Season 1",
                tmdb_id="7004",
                season_number=1,
                total_episodes=6,
                local_episode_count=4,
                recognized_episodes_json="[1,2,3,4]",
                missing_episodes_json="[5,6]",
                duplicate_episodes_json="[]",
                status="download_needed",
                season_finished=True,
                evidence_json="{}",
            )
            db.add(partial_rec)
            db.add(
                GapFillEpisode(
                    task_id="tmix",
                    season_path=partial_rec.season_path,
                    season_record_id=partial_rec.id,
                    identity_key=build_identity_key(partial_rec.show_name, partial_rec.tmdb_id, 1),
                    season_number=1,
                    episode_number=5,
                    state="queued",
                    outcome_code="accepted",
                    torrent_title="Partial.Show.S01E05.1080p",
                )
            )

            # 5) 全部缺口集已推送待入库 -> pushed_pending (tmdb=7005)
            pushed_rec = SeasonRecord(
                id="dl_pushed_all",
                task_id="tmix",
                show_name="全量已推送剧",
                show_path="/src/美剧/全量已推送剧",
                season_path="/src/美剧/全量已推送剧/Season 1",
                tmdb_id="7005",
                season_number=1,
                total_episodes=6,
                local_episode_count=5,
                recognized_episodes_json="[1,2,3,4,5]",
                missing_episodes_json="[6]",
                duplicate_episodes_json="[]",
                status="download_needed",
                season_finished=True,
                evidence_json="{}",
            )
            db.add(pushed_rec)
            db.add(
                GapFillEpisode(
                    task_id="tmix",
                    season_path=pushed_rec.season_path,
                    season_record_id=pushed_rec.id,
                    identity_key=build_identity_key(pushed_rec.show_name, pushed_rec.tmdb_id, 1),
                    season_number=1,
                    episode_number=6,
                    state="queued",
                    outcome_code="accepted",
                    torrent_title="Pushed.Show.S01E06.1080p",
                )
            )

            # 6) 确认无合格资源样本 × 2 -> no_resource (tmdb=7006, 7007)
            for idx_nr, tid_nr in ((1, "7006"), (2, "7007")):
                nr_name = f"确认无资源剧_{idx_nr}"
                nr_path = f"/src/动漫/{nr_name}/Season 1"
                db.add(
                    SeasonRecord(
                        id=f"dl_nores_{idx_nr}",
                        task_id="tmix",
                        show_name=nr_name,
                        show_path=f"/src/动漫/{nr_name}",
                        season_path=nr_path,
                        tmdb_id=tid_nr,
                        season_number=1,
                        total_episodes=12,
                        local_episode_count=10,
                        recognized_episodes_json="[1,2,3,4,5,6,7,8,9,10]",
                        missing_episodes_json="[11,12]",
                        duplicate_episodes_json="[]",
                        status="download_needed",
                        season_finished=True,
                        evidence_json="{}",
                    )
                )
                db.add(
                    GapFillSeasonRun(
                        task_id="tmix",
                        season_path=nr_path,
                        season_record_id=f"dl_nores_{idx_nr}",
                        season_number=1,
                        show_name=nr_name,
                        identity_key=build_identity_key(nr_name, tid_nr, 1),
                        outcome_status="zero_hits",
                        target_episodes_json="[11, 12]",
                        summary_text="全站检索 0 合格做种",
                    )
                )
                await save_gap_fill_work_preference(db, tid_nr, nr_name, "anime")

            # 7) 异常剧集与跳过本轮样本 (tmdb=7008, 7009)
            db.add(
                SeasonRecord(
                    id="anom_1",
                    task_id="tmix",
                    show_name="身份待核对剧",
                    show_path="/src/欧美剧/身份待核对剧",
                    season_path="/src/欧美剧/身份待核对剧/Season 1",
                    tmdb_id="7008",
                    season_number=1,
                    total_episodes=8,
                    local_episode_count=8,
                    recognized_episodes_json="[1,2,3,4,5,6,7,8]",
                    missing_episodes_json="[]",
                    duplicate_episodes_json="[]",
                    status="identity_review",
                    season_finished=True,
                    evidence_json="{}",
                )
            )
            db.add(
                SeasonRecord(
                    id="held_1",
                    task_id="tmix",
                    show_name="本轮跳过剧",
                    show_path="/src/欧美剧/本轮跳过剧",
                    season_path="/src/欧美剧/本轮跳过剧/Season 1",
                    tmdb_id="7009",
                    season_number=1,
                    total_episodes=8,
                    local_episode_count=8,
                    recognized_episodes_json="[1,2,3,4,5,6,7,8]",
                    missing_episodes_json="[]",
                    duplicate_episodes_json="[]",
                    status="archive_ready",
                    season_finished=True,
                    evidence_json=json.dumps({"hold_for_task": {"active": True, "reason": "暂缓归档"}}),
                )
            )
            await refresh_task_summary("tmix", db)
            await db.commit()

        # 逐个页签对比新旧实现的作品 ID、排序、补缺回执与完整 JSON 结构，并记录耗时与体积
        query_matrix = [
            {"status": None, "gap_view": "no_resource"},
            {"status": None, "gap_view": "todo"},
            {"status": None, "gap_view": "pushed_pending"},
            {"status": "review", "gap_view": None},
            {"status": "anomaly", "gap_view": None},
            {"status": "download", "gap_view": None},
            {"status": "archive", "gap_view": None},
            {"status": "airing", "gap_view": None},
            {"status": "held", "gap_view": None},
            {"status": None, "gap_view": None},
        ]

        orig_serialize = tasks._serialize_season_record
        for q in query_matrix:
            st, gv = q["status"], q["gap_view"]
            async with self.sessions() as db_old:
                t0 = time.perf_counter()
                expected = await _legacy_get_task_seasons_reference("tmix", db_old, status=st, gap_view=gv)
                old_ms = (time.perf_counter() - t0) * 1000.0

            detail_calls = 0

            async def _spy_ser(*a, **kw):
                nonlocal detail_calls
                detail_calls += 1
                return await orig_serialize(*a, **kw)

            with patch.object(tasks, "_serialize_season_record", side_effect=_spy_ser):
                async with self.sessions() as db_new:
                    t1 = time.perf_counter()
                    actual = await tasks.get_task_seasons("tmix", status=st, db=db_new, gap_view=gv)
                    new_ms = (time.perf_counter() - t1) * 1000.0

            self.assertEqual(
                [w["id"] for w in actual],
                [w["id"] for w in expected],
                f"页签 {q} 作品 ID 列表或排序不一致",
            )
            self.assertEqual(actual, expected, f"页签 {q} 返回明细字典或回执存在差异")
            self.assertEqual(
                detail_calls,
                len(actual),
                f"页签 {q} 应仅为命中的 {len(actual)} 个作品季生成主明细，实测 {detail_calls} 次",
            )
            payload_sz = len(json.dumps(actual, ensure_ascii=False).encode("utf-8"))
            print(
                f"[Tab Parity status={st!r} gap_view={gv!r}] "
                f"items={len(actual)} | detail_calls={detail_calls} | "
                f"latency: {old_ms:.2f}ms -> {new_ms:.2f}ms | payload={payload_sz} B"
            )

        # 专项核验关键业务断言：
        # - 跨目录补缺提升剧 (xdir_dl_1) 与部分集已推送剧 (dl_partial) 必须在 todo，不在 no_resource
        async with self.sessions() as db_check:
            todo_items = await tasks.get_task_seasons("tmix", db=db_check, gap_view="todo")
            nores_items = await tasks.get_task_seasons("tmix", db=db_check, gap_view="no_resource")
            pushed_items = await tasks.get_task_seasons("tmix", db=db_check, gap_view="pushed_pending")
            archive_items = await tasks.get_task_seasons("tmix", status="archive", db=db_check)

            self.assertEqual({x["id"] for x in todo_items}, {"xdir_dl_1", "dl_partial"})
            partial_card = next(x for x in todo_items if x["id"] == "dl_partial")
            self.assertEqual(partial_card["gap_fill_state"]["pushed_episodes"], [5])
            self.assertEqual(partial_card["gap_fill_state"]["actionable_missing_episodes"], [6])

            self.assertEqual({x["id"] for x in nores_items}, {"dl_nores_1", "dl_nores_2"})
            self.assertEqual([x["id"] for x in pushed_items], ["dl_pushed_all"])
            self.assertEqual([x["id"] for x in archive_items], ["comp_a"])
            self.assertTrue(archive_items[0]["is_complementary_group"])
            self.assertEqual(len(archive_items[0]["associated_records"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
