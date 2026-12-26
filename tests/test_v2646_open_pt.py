"""v2.6.46 开放 PT 站点、回源、快照、逐项回执及终态回调离线验收。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="mf-pt-2646-")
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1",
    MF_DATA_DIR=_tmp.name,
    MF_MP_URL="https://mp.example.invalid",
    MF_MP_TOKEN="test-only",
    MF_OPEN_API_KEYS="",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import text

from app.core.open_api_auth import OpenApiError, OpenApiKeyPrincipal, reset_open_api_rate_limits
from app.database import async_session, engine, init_db
from app.models.external_issue import OpenPtSearchJob
from app.schemas.open_v1 import PtSearchJobCreateRequest, PtSearchRequest, PtTorrentAnalyzeRequest
from app.services import open_pt_search_service as pt
from app.services.download_service import save_gap_fill_site_rule
from app.services.open_torrent_arbiter import analyze_offline_torrents, normalize_pt_candidate


def candidate(title="Demo.S01E01", *, site=3, seeds=4, info_hash="", tmdb=20):
    return {
        "torrent_info": {
            "site": site, "title": title, "site_name": f"site{site}", "seeders": seeds,
            "hash": info_hash, "size": 32000000, "enclosure": "https://pt.example.invalid/dl?passkey=PRIVATE",
        },
        "media_info": {"tmdb_id": tmdb, "title": "Demo"},
    }


class OpenPtTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(init_db())

    @classmethod
    def tearDownClass(cls):
        asyncio.run(engine.dispose())
        _tmp.cleanup()

    async def asyncSetUp(self):
        reset_open_api_rate_limits()
        pt.clear_open_pt_search_caches()
        self.user = OpenApiKeyPrincipal("client", "0" * 64, frozenset({"pt:search"}))
        self.other = replace(self.user, key_id="other")
        mock = patch.object(pt, "MoviePilotClient")
        self.mp = mock.start().return_value
        self.addCleanup(mock.stop)
        self.mp.search_resources = AsyncMock(return_value=[])
        self.mp.get_sites = AsyncMock(return_value=[])
        self.mp.get_indexer_sites = AsyncMock(return_value={"ok": True, "value": [3]})
        self.mp.close = AsyncMock()

    async def asyncTearDown(self):
        if pt._BG_JOB_TASKS:
            await asyncio.gather(*pt._BG_JOB_TASKS.values())
        pt.clear_open_pt_search_caches()

    async def _wait_job(self, job_id, user):
        task = pt._BG_JOB_TASKS.get(job_id)
        if task:
            await asyncio.wait_for(asyncio.shield(task), 5)
        async with async_session() as db:
            return await pt.get_pt_search_batch_job(db, job_id, user)

    async def test_sites_live_rules_and_no_sqlite_write_lock_during_api_wait(self):
        async with async_session() as db:
            await save_gap_fill_site_rule(db, "anime", [3, 7], "active")
            await save_gap_fill_site_rule(db, "non_anime", [7], "paused")
            await db.commit()
        rows = [
            {"id": 3, "name": "站点", "url": "https://u:PRIVATE@ex.invalid/a?token=PRIVATE",
             "domain": "ex.invalid/b?passkey=PRIVATE", "comment": "PRIVATE"},
            {"id": 7, "name": "旧站", "is_active": False},
        ]
        self.mp.get_sites.return_value = rows
        async with async_session() as db:
            out = await pt.list_sanitized_pt_sites(db)
        self.assertNotIn("PRIVATE", out.model_dump_json())
        self.assertEqual(out.sites[0].url, "https://ex.invalid")
        self.assertEqual(out.mediaflow_anime_site_ids, [3, 7])
        self.assertEqual(out.mediaflow_non_anime_site_ids, [])
        self.assertEqual(self.mp.get_sites.await_count, 1)

        async def search(**kwargs):
            async with async_session() as db:
                await db.execute(text("PRAGMA busy_timeout=100"))
                await db.execute(text("BEGIN IMMEDIATE"))
                await db.rollback()
            return [candidate(site=7), candidate()]

        self.mp.search_resources.side_effect = search
        q = PtSearchRequest(tmdb_id=20, site_policy="mediaflow_rule", category="anime")
        _, result, _, meta, _ = await pt.execute_open_pt_search(q, self.user)
        self.assertEqual([x.torrent.site_id for x in result.items], [3])
        self.assertEqual(meta.effective_site_ids, [3])
        self.assertEqual(self.mp.search_resources.await_args.kwargs["sites"], [3])
        with self.assertRaises(OpenApiError) as ctx:
            await pt.execute_open_pt_search(q.model_copy(update={"category": "non_anime"}), self.user)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.mp.search_resources.await_count, 1)

    async def test_snapshot_keeps_page_filters_and_hash_identity(self):
        self.mp.search_resources.return_value = [
            candidate("Demo.S01E01", seeds=7, info_hash="one"),
            candidate("Demo.S01E01", seeds=5, info_hash="two"),
            candidate("Demo.S01E01.other", site=8, seeds=8, info_hash="ONE"),
            candidate("Demo.S01E02", seeds=1),
        ]
        q = PtSearchRequest(tmdb_id=20, dedup_cross_site=True, min_seeders=4, page_size=1)
        _, data, page, _, _ = await pt.execute_open_pt_search(q, self.user)
        self.assertEqual(page.total, 2)
        self.assertEqual(data.items[0].torrent.site_sources, ["site3", "site8"])
        self.assertNotIn("PRIVATE", data.model_dump_json())
        next_page = PtSearchRequest(snapshot_id=data.snapshot_id, page=2)
        _, more, second, _, _ = await pt.execute_open_pt_search(next_page, self.user)
        self.assertEqual((second.total, second.page_size, more.items[0].torrent.seeders), (2, 1, 5))
        with self.assertRaises(OpenApiError) as bad:
            await pt.execute_open_pt_search(next_page, self.other)
        self.assertEqual(bad.exception.status_code, 410)
        self.assertEqual(self.mp.search_resources.await_count, 1)

    async def test_forced_identity_on_keyword_fallback_and_arbiter(self):
        self.mp.search_resources.side_effect = [
            [], [candidate(tmdb=21), candidate("Demo.S02E88"), candidate("Demo.S01E03")],
        ]
        q = PtSearchRequest(tmdb_id=20, keyword="Demo", season=1, keyword_fallback=True, verify_identity=False)
        _, data, _, meta, _ = await pt.execute_open_pt_search(q, self.user)
        self.assertTrue(meta.keyword_fallback_used)
        self.assertEqual(len(data.items), 1)
        self.assertEqual(data.arbiter_summary.max_observed_episode, 3)
        self.assertEqual(data.arbiter_summary.stats.rejected_by_identity_count, 2)
        self.assertEqual(self.mp.search_resources.await_count, 2)

    async def test_dirty_rows_empty_and_upstream_failure(self):
        dirty = candidate()
        dirty["torrent_info"].update({
            "labels": [{"passkey": "PRIVATE"}], "page_url": "https://host.invalid/download.php?id=12",
            "site_name": "token=PRIVATE", "pubdate": "passkey=PRIVATE",
        })
        dirty["media_info"]["title"] = "auth=PRIVATE"
        self.mp.search_resources.side_effect = [
            [None, dirty], [], RuntimeError("PRIVATE"), {"unknown": "PRIVATE"},
        ]
        q = PtSearchRequest(tmdb_id=20, cache_mode="bypass_cache", sort_by="mp_order")
        _, data, meta, _, _ = await pt.execute_open_pt_search(q, self.user)
        self.assertEqual(meta.total_raw, 2)
        self.assertTrue(data.items[0].data_incomplete)
        self.assertNotIn("PRIVATE", data.model_dump_json())
        self.assertNotIn("download.php", data.model_dump_json())
        self.assertEqual((await pt.execute_open_pt_search(q, self.user))[1].items, [])
        for _ in range(2):
            with self.assertRaises(OpenApiError) as err:
                await pt.execute_open_pt_search(q, self.user)
            self.assertEqual(err.exception.status_code, 502)
            self.assertNotIn("PRIVATE", err.exception.message)

    async def test_nonstandard_resolution_thresholds_are_exact(self):
        self.mp.search_resources.return_value = [
            candidate("Demo.S01E01.1012p", seeds=100), candidate("Demo.S01E01.1080p"),
            candidate("Demo.S01E01.2025p", seeds=50), candidate("Demo.S01E01.2160p"),
        ]
        q = PtSearchRequest(tmdb_id=20, sort_by="resolution_desc", min_resolution="1080p")
        _, data, _, _, _ = await pt.execute_open_pt_search(q, self.user)
        self.assertEqual([i.media_tags.resolution for i in data.items], ["2160p", "2025p", "1080p"])

    async def test_cancelled_waiter_and_batch_share_one_live_quota(self):
        gate, started = asyncio.Event(), asyncio.Event()

        async def waiting(**kwargs):
            started.set()
            await gate.wait()
            return [candidate()]

        self.mp.search_resources.side_effect = waiting
        user = replace(self.user, pt_live_per_minute=1)
        q = PtSearchRequest(tmdb_id=20, page_size=1)
        call = asyncio.create_task(pt.execute_open_pt_search(q, user))
        await asyncio.wait_for(started.wait(), 3)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        batch = PtSearchJobCreateRequest(queries=[q, PtSearchRequest(tmdb_id=21)])
        queued = await pt.create_pt_search_batch_job(batch, user)
        gate.set()
        job = await self._wait_job(queued.job_id, user)
        self.assertEqual((job.completed_queries, job.failed_queries), (1, 1))
        self.assertTrue(job.results[0].snapshot_id.startswith("snap_"))
        self.assertEqual(job.results[0].pagination.total, 1)
        self.assertEqual(job.results[1].error_code, "RATE_LIMITED")
        self.assertEqual(self.mp.search_resources.await_count, 1)

    async def test_batch_concurrent_idempotency_expiry_and_ownership(self):
        batch = PtSearchJobCreateRequest(queries=[PtSearchRequest(tmdb_id=20)])
        jobs = await asyncio.gather(*(pt.create_pt_search_batch_job(batch, self.user, "req1") for _ in range(4)))
        self.assertEqual(len({x.job_id for x in jobs}), 1)
        job_id = jobs[0].job_id
        await self._wait_job(job_id, self.user)
        other_job = await pt.create_pt_search_batch_job(batch, self.other, "req1")
        self.assertNotEqual(other_job.job_id, job_id)
        with self.assertRaises(OpenApiError) as ctx:
            await self._wait_job(job_id, self.other)
        self.assertEqual(ctx.exception.status_code, 404)
        reader = replace(self.other, scopes=frozenset({"read:all"}))
        self.assertEqual((await self._wait_job(job_id, reader)).job_id, job_id)
        with self.assertRaises(OpenApiError) as conflict:
            await pt.create_pt_search_batch_job(batch.model_copy(update={"notify_webhook": False}), self.user, "req1")
        self.assertEqual(conflict.exception.status_code, 409)
        async with async_session() as db:
            record = await db.get(OpenPtSearchJob, job_id)
            record.created_at = datetime.now(timezone.utc) - timedelta(hours=25)
            await db.commit()
        again = await pt.create_pt_search_batch_job(batch, self.user, "req1")
        self.assertNotEqual(again.job_id, job_id)

    async def test_fallback_job_signed_once_even_if_delivery_fails(self):
        user = replace(self.user, webhook_secret="test-secret", webhook_url="https://receiver.example.invalid/hook")
        q = PtSearchRequest(tmdb_id=20)
        self.mp.search_resources.return_value = [candidate()]
        task = asyncio.create_task(pt._execute_live_mp_fetch(q, "query", None, user))
        with (
            patch.object(pt, "get_Key_by_id", return_value=user),
            patch.object(pt, "_send_webhook_http_post", new=AsyncMock(return_value=httpx.Response(302))) as post,
        ):
            job_id = await pt._create_fallback_async_job_for_inflight(q, user, task)
            job = await self._wait_job(job_id, user)
            self.assertEqual(job.status, "completed")
            await asyncio.gather(pt.notify_terminal_pt_job(job_id), pt.notify_terminal_pt_job(job_id))
            self.assertEqual(post.await_count, 1)
            url, body, headers = post.await_args.args
            self.assertEqual(url, user.webhook_url)
            self.assertEqual(headers["X-MediaFlow-Event"], "pt_search_job.terminal")
            msg = headers["X-MediaFlow-Timestamp"].encode() + b"." + body
            signed = hmac.new(b"test-secret", msg, hashlib.sha256).hexdigest()
            self.assertEqual(headers["X-MediaFlow-Signature"], f"sha256={signed}")
            self.assertNotIn(b"PRIVATE", body)
            self.assertEqual(json.loads(body)["data"]["job_id"], job_id)
            async with async_session() as db:
                self.assertEqual((await db.get(OpenPtSearchJob, job_id)).webhook_status, "failed")
            for changed in (replace(user, webhook_secret=None), replace(user, scopes=frozenset({"read:all"}))):
                with patch.object(pt, "get_Key_by_id", return_value=changed):
                    status = await pt.deliver_static_webhook(user.key_id, "pt_search_job.terminal", {}, expected_webhook_url=url)
                    self.assertEqual(status, "skipped")
            self.assertEqual(post.await_count, 1)

    async def test_offline_cross_season_conflicts_and_file_list(self):
        req = PtTorrentAnalyzeRequest(
            season=1, tmdb_id=20, show_title="Demo",
            torrents=[{"title": t, "tmdb_id": 20} for t in (
                "Demo.S01E01-S02E89", "Demo.S02E77", "Demo.S01E09", "Demo.S01E99.Trailer",
            )],
        )
        items, summary = analyze_offline_torrents(req)
        self.assertEqual(items[0].episode_scope.scope_kind, "multi_season")
        self.assertFalse(items[1].identity_check.verified)
        self.assertEqual(summary.max_observed_episode, 9)
        raw = candidate("Demo.S01")
        raw["torrent_info"]["files"] = ["Demo.S01E01.mkv", "Demo.S01E03.mkv"]
        parsed = normalize_pt_candidate(raw, target_season=1)
        self.assertEqual(parsed.episode_scope.episodes, [1, 3])
        self.assertEqual(parsed.episode_scope.evidence_source, "file_list")
        raw["meta_info"] = {"begin_season": 1, "begin_episode": 4, "end_episode": 6}
        self.assertEqual(normalize_pt_candidate(raw, target_season=1).episode_scope.episodes, [4, 5, 6])
        raw["meta_info"] = {"begin_episode": 1, "end_episode": 2500}
        parsed = normalize_pt_candidate(raw, target_season=1, expected_total_episodes=10)
        self.assertEqual(parsed.episode_scope.scope_kind, "conflict")
        self.mp.search_resources.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
