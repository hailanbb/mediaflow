"""v2.6.36 综艺排期观察分流、多源集数、跨模块守卫与单季异步复核验收套件 (A01-A08, B01-B05, C01-C04, D03, D09)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_TMP = tempfile.mkdtemp(prefix="mf_v2636_test_")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _TMP
os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.archive import ArchivePreviewRequest, _ArchiveRequest, preview_archive, execute_archive, _clean_source_redundant_impl
from app.api.source_discard import _resolve_discard_scope
from app.api.tasks import (
    SeasonRecheckCreateRequest,
    _format_utc_iso,
    create_season_recheck_job,
    get_season_recheck_job,
    _SEASON_RECHECK_TASKS,
    reconcile_source_presence,
)
from app.core.inspector import _classify_episode_air_time
from app.core.season_classifier import (
    BIZ_TZ,
    build_counts_by_source,
    classify_single_record,
    consolidate_seasons_to_work_records,
    evaluate_airing_schedule_watch,
)
from app.database import Base
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import compute_season_gap_fill_view


def _make_s08_record(
    *,
    last_aired_str: str = "2026-10-22",
    source_eps: list[int] | None = None,
    archived_eps: list[int] | None = None,
    emby_eps: list[int] | None = None,
    undated_eps: list[int] | None = None,
    aired_eps: list[int] | None = None,
    partial_listing: bool = False,
    listing_truncated: bool = False,
    tmdb_show_status: str = "Returning Series",
    extra_evidence: dict | None = None,
    rec_id: str = "rec-s08",
) -> dict:
    src = [3] if source_eps is None else source_eps
    arc = [1, 2] if archived_eps is None else archived_eps
    emby = [] if emby_eps is None else emby_eps
    aired = [1, 2, 3] if aired_eps is None else aired_eps
    undated = list(range(4, 14)) if undated_eps is None else undated_eps
    union_rec = sorted(set(src) | set(arc) | set(emby))
    ev = {
        "meta_status": "verified",
        "metadata_binding_verified": True,
        "raw_tmdb_total": 13,
        "source_only_episodes": src,
        "dual_archive_info": {
            "primary_path": "/115/Library_incs/nas.finish/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8" if arc else "",
            "archived_episodes": arc,
        },
        "mediaserver_check": {
            "checked": bool(emby),
            "trusted_match": True,
            "season_episodes": emby,
        },
        "broadcast_evidence": {
            "status": "evidence_pending",
            "schedule_verified": False,
            "partial_listing": partial_listing,
            "schedule_fetch_truncated": listing_truncated,
            "tmdb_show_status": tmdb_show_status,
            "aired_episodes": aired,
            "aired_date_by_ep": {
                "1": (date.fromisoformat(last_aired_str) - timedelta(days=14)).isoformat(),
                "2": (date.fromisoformat(last_aired_str) - timedelta(days=7)).isoformat(),
                "3": last_aired_str,
            } if aired == [1, 2, 3] else {str(e): last_aired_str for e in aired},
            "today_scheduled_episodes": [],
            "upcoming_episodes": [],
            "undated_episodes": undated,
            "last_aired_on": last_aired_str,
            "source_episodes": src,
            "archived_episodes": arc,
            "fetched_at": "2026-10-25T15:24:00+00:00",
        },
    }
    if extra_evidence:
        ev.update(extra_evidence)
    return {
        "id": rec_id,
        "task_id": "t-v2636",
        "show_name": "花儿与少年",
        "tmdb_id": "106621",
        "season_number": 8,
        "season_path": "/115/Library_incs/nas/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8",
        "show_path": "/115/Library_incs/nas/综艺/花儿与少年 (2014) [tmdbid=106621]",
        "archive_target_path": "/115/Library_incs/nas.finish/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8",
        "status": "period_review",
        "total_episodes": 13,
        "local_episode_count": len(src),
        "recognized_episodes": union_rec,
        "missing_episodes": [],
        "duplicate_episodes": [],
        "evidence": ev,
        "conflict": None,
        "mapping": None,
    }


def _make_s06_record() -> dict:
    return {
        "id": "rec-s06",
        "task_id": "t-v2636",
        "show_name": "花儿与少年",
        "tmdb_id": "121876",
        "season_number": 6,
        "season_path": "/115/Library_incs/nas/综艺/花儿与少年 (2024) [tmdbid=121876]/Season 6",
        "show_path": "/115/Library_incs/nas/综艺/花儿与少年 (2024) [tmdbid=121876]",
        "archive_target_path": "/115/Library_incs/nas.finish/综艺/花儿与少年 (2024) [tmdbid=121876]/Season 6",
        "status": "period_review",
        "total_episodes": 23,
        "local_episode_count": 0,
        "recognized_episodes": [],
        "missing_episodes": list(range(1, 24)),
        "duplicate_episodes": [],
        "evidence": {
            "meta_status": "verified",
            "metadata_binding_verified": True,
            "raw_tmdb_total": 23,
            "douban_total": 13,
            "video_file_count": 1,
            "source_only_episodes": [],
            "source_total_conflict": {
                "tmdb_total": 23,
                "douban_total": 13,
                "tail_basis": "TMDB 列 23 集，豆瓣条目 37019052 列 13 集",
            },
            "source_fusion": {
                "douban_id": "37019052",
                "douban_lookup": {"douban_id": "37019052", "episode_count": 13, "checked_at": "2026-10-25T15:24:00+00:00"},
            },
            "segment_integrity": {
                "incomplete_episodes": {
                    "1": {
                        "present_parts": [1],
                        "sample_files": ["花儿与少年·好友记.S06E01-Part1.mp4"],
                    }
                }
            },
            "release_evidence": {
                "dominant_release_title": "花儿与少年·好友记",
                "sample_files": ["花儿与少年·好友记.S06E01-Part1.mp4"],
            },
            "dual_archive_info": {"primary_path": "", "archived_episodes": []},
            "broadcast_evidence": {"status": "finished", "schedule_verified": True},
        },
        "conflict": None,
        "mapping": None,
    }


class TestV2636Backend(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db_path = os.path.join(_TMP, f"db_{self._testMethodName}.sqlite")
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_path}")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    def test_a01_a02_a04_a05_a06_a07_schedule_watch_boundaries(self) -> None:
        today_now = datetime.now(BIZ_TZ).date()
        recent_aired = (today_now - timedelta(days=3)).isoformat()

        # A01: S08 replay -> airing_schedule_watch, schedule_verified stays False, broadcast status stays evidence_pending
        s08 = _make_s08_record(last_aired_str=recent_aired)
        sw = evaluate_airing_schedule_watch(s08, today_biz=today_now)
        self.assertTrue(sw["active"])
        self.assertEqual(sw["days_since_last_aired"], 3)
        self.assertEqual(sw["last_aired_on"], recent_aired)
        self.assertEqual(sw["physical_covered_episodes"], [1, 2, 3])
        self.assertEqual(sw["undated_episodes"], list(range(4, 14)))

        cat, act = classify_single_record(s08)
        self.assertEqual((cat, act), ("airing", "skip"))
        works, counts = consolidate_seasons_to_work_records([s08])
        work = works[0]
        self.assertEqual(counts["airing"], 1)
        self.assertEqual(counts["airing_schedule_watch"], 1)
        self.assertEqual(work["main_category"], "airing")
        self.assertEqual(work["card_reason_code"], "airing_schedule_watch")
        self.assertTrue(work["airing_protected"])
        self.assertEqual(work["evidence"]["broadcast_evidence"]["status"], "evidence_pending")
        self.assertFalse(work["airing_view"]["schedule_verified"])
        self.assertEqual(work["airing_view"]["badge_text"], "排期待更新")
        self.assertEqual(work["detail_topic"], "schedule")

        # A02: partial_listing valid -> same watch gate; truncated -> rejected to anomaly
        s08_partial = _make_s08_record(last_aired_str=recent_aired, partial_listing=True)
        self.assertTrue(evaluate_airing_schedule_watch(s08_partial, today_biz=today_now)["active"])
        s08_trunc = _make_s08_record(last_aired_str=recent_aired, partial_listing=True, listing_truncated=True)
        self.assertFalse(evaluate_airing_schedule_watch(s08_trunc, today_biz=today_now)["active"])

        # A04: all undated / E00-only / middle hole / >90d stale -> rejected
        s_all_undated = _make_s08_record(last_aired_str=recent_aired, aired_eps=[], undated_eps=list(range(1, 14)))
        self.assertFalse(evaluate_airing_schedule_watch(s_all_undated, today_biz=today_now)["active"])
        s_hole = _make_s08_record(last_aired_str=recent_aired, aired_eps=[1, 3], undated_eps=[2, 4, 5], source_eps=[1, 3], archived_eps=[])
        self.assertFalse(evaluate_airing_schedule_watch(s_hole, today_biz=today_now)["active"])
        s_old = _make_s08_record(last_aired_str=(today_now - timedelta(days=365)).isoformat())
        self.assertFalse(evaluate_airing_schedule_watch(s_old, today_biz=today_now)["active"])

        # A05: 28 / 29 (no vs with corroboration) / 90 / 91 day boundaries + repeated rechecks never extend
        anchor = date(2026, 10, 22)
        d28 = anchor + timedelta(days=28)
        d29 = anchor + timedelta(days=29)
        d90 = anchor + timedelta(days=90)
        d91 = anchor + timedelta(days=91)
        s_no_corr = _make_s08_record(last_aired_str="2026-10-22", aired_eps=[1], undated_eps=list(range(2, 14)), source_eps=[1], archived_eps=[], tmdb_show_status="")
        self.assertTrue(evaluate_airing_schedule_watch(s_no_corr, today_biz=d28)["active"])
        self.assertFalse(evaluate_airing_schedule_watch(s_no_corr, today_biz=d29)["active"])
        s_with_corr = _make_s08_record(last_aired_str="2026-10-22", tmdb_show_status="Returning Series")
        self.assertTrue(evaluate_airing_schedule_watch(s_with_corr, today_biz=d29)["active"])
        self.assertTrue(evaluate_airing_schedule_watch(s_with_corr, today_biz=d90)["active"])
        self.assertFalse(evaluate_airing_schedule_watch(s_with_corr, today_biz=d91)["active"])

        # Rollback flag MF_DISABLE_SCHEDULE_WATCH=1 -> anomaly (never archive!)
        with patch.dict(os.environ, {"MF_DISABLE_SCHEDULE_WATCH": "1"}):
            cat_off, _ = classify_single_record(s08)
            self.assertEqual(cat_off, "anomaly")

        # A06: Emby-only E02 does NOT satisfy physical coverage
        s_emby_only = _make_s08_record(last_aired_str=recent_aired, source_eps=[3], archived_eps=[1], emby_eps=[2])
        sw_emby = evaluate_airing_schedule_watch(s_emby_only, today_biz=today_now)
        self.assertFalse(sw_emby["active"])
        self.assertEqual(sw_emby["emby_only_episodes"], [2])

        # A07: segment incomplete or blocking conflict rejects schedule watch
        s_broken = _make_s08_record(
            last_aired_str=recent_aired,
            extra_evidence={"segment_integrity": {"incomplete_episodes": {"3": {"present_parts": [1]}}}}
        )
        self.assertFalse(evaluate_airing_schedule_watch(s_broken, today_biz=today_now)["active"])
        s_conf = _make_s08_record(last_aired_str=recent_aired)
        s_conf["conflict"] = {"blocking": True, "kind": "mixed_works"}
        self.assertFalse(evaluate_airing_schedule_watch(s_conf, today_biz=today_now)["active"])

    def test_a03_air_time_classification(self) -> None:
        now_biz = datetime(2026, 10, 22, 12, 0, tzinfo=BIZ_TZ)
        # Future date
        self.assertEqual(_classify_episode_air_time("2026-10-25", now_biz)[0], "upcoming")
        # Today date-only -> today_date_only (not aired, has_time=False)
        st_day, date_day, has_t = _classify_episode_air_time("2026-10-22", now_biz)
        self.assertEqual(st_day, "today_date_only")
        self.assertEqual(date_day, "2026-10-22")
        self.assertFalse(has_t)
        # Today future concrete time -> today_future_time + has_time=True (NOT aired!)
        st_fut, date_fut, has_t_fut = _classify_episode_air_time("2026-10-22T20:00:00+08:00", now_biz)
        self.assertEqual(st_fut, "today_future_time")
        self.assertEqual(date_fut, "2026-10-22")
        self.assertTrue(has_t_fut)
        # Today past concrete time -> aired + has_time=True
        st_past, date_past, has_t_past = _classify_episode_air_time("2026-10-22T10:00:00+08:00", now_biz)
        self.assertEqual(st_past, "aired")
        self.assertEqual(date_past, "2026-10-22")
        self.assertTrue(has_t_past)

    async def test_b01_to_b05_s06_priority_and_counts_by_source(self) -> None:
        s06 = _make_s06_record()
        works_s06, _ = consolidate_seasons_to_work_records([s06])
        work = works_s06[0]
        self.assertEqual(work["main_category"], "anomaly")
        self.assertEqual(work["card_reason_code"], "file_identity_and_segment_review")
        self.assertEqual(work["detail_topic"], "file")
        self.assertIn("source_total_conflict", work["secondary_reasons"])
        self.assertIn("archive_not_located", work["secondary_reasons"])
        providers = {c["provider"]: c for c in work["counts_by_source"]}
        self.assertEqual(providers["tmdb"]["value"], 23)
        self.assertEqual(providers["douban"]["value"], 13)
        self.assertEqual(work["count_decision"]["comparison_total"], 23)

        # Gap fill state must NOT expose 23 submittable missing episodes on S06 anomaly
        async with self.Session() as db:
            db.add(Task(id="t-s06", name="S06", source_path="/src", media_type="tv", status="completed"))
            rec_s06 = SeasonRecord(
                id="rec-s06",
                task_id="t-s06",
                show_name="花儿与少年",
                tmdb_id="121876",
                season_number=6,
                season_path=s06["season_path"],
                show_path=s06["show_path"],
                status="period_review",
                total_episodes=23,
                local_episode_count=0,
                recognized_episodes_json=json.dumps([]),
                missing_episodes_json=json.dumps(list(range(1, 24))),
                duplicate_episodes_json=json.dumps([]),
                evidence_json=json.dumps(s06["evidence"], ensure_ascii=False),
            )
            db.add(rec_s06)
            await db.commit()
            gf = await compute_season_gap_fill_view(db, rec_s06)
            self.assertEqual(gf["submittable_missing_episodes"], [])
            self.assertTrue(bool(gf["submit_blocked_reason"]))

        # B03: TMDB 20 -> 10 periods retains raw 20 with segmented_period_merge
        seg_rec = {
            "total_episodes": 10,
            "tmdb_id": "999",
            "status": "period_ready",
            "evidence": {
                "raw_tmdb_total": 20,
                "period_evidence": {"is_segmented": True},
                "metadata_binding_verified": True,
            },
        }
        c_list, c_dec = build_counts_by_source(seg_rec, seg_rec["evidence"])
        self.assertEqual(c_list[0]["provider"], "tmdb")
        self.assertEqual(c_list[0]["value"], 20)
        self.assertEqual(c_dec["business_total"], 10)
        self.assertIn("按分段合为 10 期", c_dec["mapping_rule"])

        # B04: NeoDB bridged Douban does NOT double-count
        bridge_rec = {
            "total_episodes": 12,
            "tmdb_id": "888",
            "status": "archive_ready",
            "evidence": {
                "evidence_provenance": {"total_episodes_source": "douban_bridge"},
                "source_fusion": {
                    "douban_id": "123456",
                    "neodb_lookup": {"status": "bridged_douban", "douban_id": "123456", "douban_verified_episode_count": 12},
                },
            },
        }
        b_list, _ = build_counts_by_source(bridge_rec, bridge_rec["evidence"])
        self.assertEqual(len([x for x in b_list if x["provider"] == "douban"]), 1)
        self.assertEqual(len([x for x in b_list if x["provider"] == "neodb"]), 0)

    async def test_a08_cross_module_protection_guards(self) -> None:
        recent_aired = (datetime.now(BIZ_TZ).date() - timedelta(days=3)).isoformat()
        s08 = _make_s08_record(last_aired_str=recent_aired)
        async with self.Session() as db:
            db.add(Task(id="t-v2636", name="Variety", source_path="/115/Library_incs/nas/综艺", media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="rec-s08",
                task_id="t-v2636",
                show_name="花儿与少年",
                tmdb_id="106621",
                season_number=8,
                season_path=s08["season_path"],
                show_path=s08["show_path"],
                archive_target_path=s08["archive_target_path"],
                status="period_review",
                total_episodes=13,
                local_episode_count=1,
                recognized_episodes_json=json.dumps([1, 2, 3]),
                missing_episodes_json=json.dumps([]),
                duplicate_episodes_json=json.dumps([]),
                evidence_json=json.dumps(s08["evidence"], ensure_ascii=False),
            )
            db.add(rec)
            await db.commit()

            # 1. preview_archive & execute_archive (even force_archive=True) blocked
            prev = await preview_archive(
                ArchivePreviewRequest(task_id="t-v2636", season_record_ids=["rec-s08"], force_archive=True),
                db=db,
            )
            self.assertEqual(prev["executable_count"], 0)
            self.assertEqual(len(prev["items"]), 1)
            self.assertFalse(prev["items"][0]["executable"])
            self.assertIn("连载", prev["items"][0]["block_reason"])

            exec_res = await execute_archive(
                _ArchiveRequest(task_id="t-v2636", season_record_ids=["rec-s08"], force_archive=True),
                db=db,
            )
            self.assertFalse(exec_res.ok)

            # 2. clean_source_redundant blocked
            clean_res = await _clean_source_redundant_impl(
                _ArchiveRequest(task_id="t-v2636", season_record_ids=["rec-s08"]),
                db,
            )
            self.assertFalse(clean_res.ok)

            # 3. source_discard blocked (raises HTTPException with 连载保护)
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as cm_disc:
                await _resolve_discard_scope(db, rec)
            self.assertIn("连载", str(cm_disc.exception.detail))

    async def test_c01_c03_c04_async_recheck_dedup_superseded_and_utc(self) -> None:
        # C04: _format_utc_iso always preserves explicit +00:00 on naive SQLite UTC datetimes
        naive_utc = datetime(2026, 12, 16, 15, 24, 0)
        self.assertEqual(_format_utc_iso(naive_utc), "2026-12-16T15:24:00+00:00")

        s08 = _make_s08_record()
        async with self.Session() as db:
            db.add(Task(id="t-recheck", name="Recheck", source_path="/src", media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="rec-rc1",
                task_id="t-recheck",
                show_name="花儿与少年",
                tmdb_id="106621",
                season_number=8,
                season_path=s08["season_path"],
                show_path=s08["show_path"],
                archive_target_path=s08["archive_target_path"],
                status="period_review",
                total_episodes=13,
                local_episode_count=1,
                recognized_episodes_json=json.dumps([1, 2, 3]),
                missing_episodes_json=json.dumps([]),
                duplicate_episodes_json=json.dumps([]),
                evidence_json=json.dumps(s08["evidence"], ensure_ascii=False),
            )
            db.add(rec)
            await db.commit()

            gate = asyncio.Event()
            from types import SimpleNamespace

            async def _slow_inspect(**kwargs):
                await gate.wait()
                diag = SimpleNamespace(
                    season_path=s08["season_path"],
                    tmdb_id="106621",
                    total_episodes=13,
                    local_episode_count=1,
                    recognized_episodes=[1, 2, 3],
                    missing_episodes=[],
                    duplicate_episodes=[],
                    status="period_review",
                    status_detail="rechecked",
                    archive_target_path=s08["archive_target_path"],
                    season_finished=False,
                    evidence=s08["evidence"],
                    conflict=None,
                    mapping=None,
                )
                return SimpleNamespace(seasons=[diag])

            with (
                patch("app.database.async_session", self.Session),
                patch("app.core.inspector.run_inspection", side_effect=_slow_inspect),
                patch("app.api.tasks.source_entry", new=AsyncMock(return_value={"name": "Season 8", "is_dir": True})),
                patch("app.api.tasks.refresh_task_summary", new=AsyncMock(return_value={"total": 1, "airing": 1})),
            ):
                # C01: start + deduplicate concurrent click
                r1 = await create_season_recheck_job("t-recheck", SeasonRecheckCreateRequest(record_ids=["rec-rc1"], mode="standard"), db=db)
                r2 = await create_season_recheck_job("t-recheck", SeasonRecheckCreateRequest(record_ids=["rec-rc1"], mode="standard"), db=db)
                self.assertTrue(bool(r1["job_id"]))
                self.assertEqual(r1["job_id"], r2["job_id"])
                self.assertTrue(r2["deduplicated"])

                # C03: simulate concurrent manual confirmation edit while job is in-flight -> superseded!
                async with self.Session() as db2:
                    rec2 = await db2.get(SeasonRecord, "rec-rc1")
                    ev2 = json.loads(rec2.evidence_json)
                    ev2["manual_confirmation"] = {"broadcast_status": "finished", "confirmed_at": "2026-10-25T16:00:00+00:00"}
                    rec2.evidence_json = json.dumps(ev2, ensure_ascii=False)
                    await db2.commit()

                # 等待实际任务结束。并行跑套件时 SQLite 可能需要超过 100 ms。
                worker = _SEASON_RECHECK_TASKS[r1["job_id"]]
                gate.set()
                await asyncio.wait_for(asyncio.shield(worker), timeout=10)
                st = await get_season_recheck_job("t-recheck", r1["job_id"])
                self.assertEqual(st["status"], "superseded")

    async def test_d03_four_state_reconcile_source_presence(self) -> None:
        s08 = _make_s08_record()
        async with self.Session() as db:
            db.add(Task(id="t-rec", name="Reconcile", source_path="/src", media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="rec-d03",
                task_id="t-rec",
                show_name="测试剧",
                tmdb_id="100",
                season_number=1,
                season_path="/src/测试剧/Season 1",
                show_path="/src/测试剧",
                status="download_needed",
                total_episodes=10,
                local_episode_count=5,
                recognized_episodes_json=json.dumps([1, 2, 3, 4, 5]),
                missing_episodes_json=json.dumps([6, 7, 8, 9, 10]),
                duplicate_episodes_json=json.dumps([]),
                evidence_json=json.dumps({}, ensure_ascii=False),
            )
            db.add(rec)
            await db.commit()

            # 1. still_exists
            with patch("app.api.tasks.source_entry", new=AsyncMock(return_value={"name": "Season 1", "is_dir": True})):
                res = await reconcile_source_presence("t-rec", "rec-d03", db=db)
                self.assertEqual(res["reconcile_outcome"], "still_exists")
                self.assertIn("仍存在", res["message"])

            # 2. unverified_error (timeout/failure -> HTTP 409 preserving pending)
            from fastapi import HTTPException
            with patch("app.api.tasks.source_entry", new=AsyncMock(side_effect=OSError("CD2 read timeout"))):
                with self.assertRaises(HTTPException) as cm:
                    await reconcile_source_presence("t-rec", "rec-d03", db=db)
                self.assertEqual(cm.exception.status_code, 409)
                self.assertIn("保留待办", str(cm.exception.detail))

            # 3. confirmed_absent (moves out of pending without touching download/archive)
            with (
                patch("app.api.tasks.source_entry", new=AsyncMock(return_value=None)),
                patch("app.api.tasks.refresh_task_summary", new=AsyncMock(return_value={"total": 0})),
            ):
                res = await reconcile_source_presence("t-rec", "rec-d03", db=db)
                self.assertEqual(res["reconcile_outcome"], "confirmed_absent")
                self.assertIn("下载任务保持原状", res["message"])

    def test_d09_zero_drift_vs_watch_diff(self) -> None:
        recent_aired = (datetime.now(BIZ_TZ).date() - timedelta(days=3)).isoformat()
        s08 = _make_s08_record(last_aired_str=recent_aired)
        s06 = _make_s06_record()
        normal_arch = {
            "id": "rec-arch",
            "show_name": "普通剧",
            "tmdb_id": "555",
            "season_number": 1,
            "season_path": "/src/普通剧/Season 1",
            "status": "archive_ready",
            "total_episodes": 12,
            "local_episode_count": 12,
            "recognized_episodes": list(range(1, 13)),
            "missing_episodes": [],
            "duplicate_episodes": [],
            "evidence": {"broadcast_evidence": {"status": "finished", "schedule_verified": True}},
        }
        with patch.dict(os.environ, {"MF_DISABLE_SCHEDULE_WATCH": "1"}):
            _, counts_off = consolidate_seasons_to_work_records([s08, s06, normal_arch])
        _, counts_on = consolidate_seasons_to_work_records([s08, s06, normal_arch])
        self.assertEqual(counts_off["anomaly"], 2)
        self.assertEqual(counts_off["airing"], 0)
        self.assertEqual(counts_on["anomaly"], 1)
        self.assertEqual(counts_on["airing"], 1)
        self.assertEqual(counts_on["airing_schedule_watch"], 1)
        self.assertEqual(counts_on["archive"], counts_off["archive"])


if __name__ == "__main__":
    unittest.main()
