"""v2.5.99 缺集待补「部分在途+余集无源」自动转入等待回执、入库后自动收口无资源与新增缺号筛选回归测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf-v2599-")
os.environ["MF_DATA_DIR"] = _TMP_DATA_DIR

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.source_discard import require_no_resource
from app.config import get_settings
from app.core.season_classifier import consolidate_seasons_to_work_records
from app.database import Base
from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import (
    build_identity_key,
    compute_season_gap_fill_view,
    refresh_task_summary,
)


class TestV2599PartialExhaustedGapRouting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.case_dir = tempfile.mkdtemp(prefix="mf-v2599-case-")
        os.environ["MF_DATA_DIR"] = self.case_dir
        get_settings.cache_clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()
        get_settings.cache_clear()
        shutil.rmtree(self.case_dir, ignore_errors=True)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(_TMP_DATA_DIR, ignore_errors=True)

    async def test_01_partial_exhausted_routes_to_pushed_pending_and_reconciles_to_no_resource(self) -> None:
        async with self.Session() as db:
            db.add(Task(id="t1", name="综艺", source_path="/src", media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="r_partial",
                task_id="t1",
                show_name="一路繁花 (2025) [tmdbid=278324]",
                show_path="/src/一路繁花 (2025) [tmdbid=278324]",
                tmdb_id="278324",
                season_number=1,
                season_path="/src/一路繁花 (2025) [tmdbid=278324]/Season 1",
                total_episodes=6,
                local_episode_count=2,
                recognized_episodes_json="[1, 2]",
                missing_episodes_json="[3, 4, 5, 6]",
                duplicate_episodes_json="[]",
                status="download_needed",
                season_finished=True,
                evidence_json="{}",
            )
            db.add(rec)
            ikey = build_identity_key(rec.show_name, rec.tmdb_id, 1)
            db.add_all([
                GapFillEpisode(
                    task_id="t1", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=3,
                    state="queued", outcome_code="accepted",
                ),
                GapFillEpisode(
                    task_id="t1", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=4,
                    state="queued", outcome_code="accepted",
                ),
                GapFillEpisode(
                    task_id="t1", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=5,
                    state="no_qualified_candidate", outcome_code="no_qualified_candidate",
                ),
                GapFillEpisode(
                    task_id="t1", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=6,
                    state="zero_hits", outcome_code="zero_hits",
                ),
                GapFillSeasonRun(
                    task_id="t1", season_record_id=rec.id, season_path=rec.season_path,
                    show_name=rec.show_name, season_number=1, identity_key=ikey,
                    outcome_status="partial", target_episodes_json="[3, 4, 5, 6]",
                    accepted_episodes_json="[3, 4]",
                ),
            ])
            await db.commit()

            view1 = await compute_season_gap_fill_view(db, rec)
            self.assertEqual(view1["view_bucket"], "pushed_pending")
            self.assertTrue(view1["partial_exhausted"])
            self.assertEqual(view1["pushed_episodes"], [3, 4])
            self.assertEqual(view1["actionable_missing_episodes"], [5, 6])

            # 含在途集时严禁进入批量无资源删源
            with self.assertRaises(HTTPException):
                await require_no_resource(db, rec)

            summary1 = await refresh_task_summary("t1", db)
            self.assertEqual(summary1["download_needed"], 0)
            self.assertEqual(summary1["download_pushed"], 1)
            self.assertEqual(summary1["download_no_resource"], 0)

            # 模拟 E03, E04 已下载入库并完成核对：无需再次重搜，自动收口至无合格资源
            rec.recognized_episodes_json = "[1, 2, 3, 4]"
            rec.missing_episodes_json = "[5, 6]"
            for ep_num in (3, 4):
                row = (
                    await db.execute(
                        GapFillEpisode.__table__.select().where(GapFillEpisode.episode_number == ep_num)
                    )
                ).first()
                self.assertIsNotNone(row)
            from sqlalchemy import update
            await db.execute(
                update(GapFillEpisode)
                .where(GapFillEpisode.episode_number.in_([3, 4]))
                .values(state="in_library", outcome_code="reconciled_in_library")
            )
            await db.commit()

            view2 = await compute_season_gap_fill_view(db, rec)
            self.assertEqual(view2["view_bucket"], "no_resource")
            self.assertFalse(view2["partial_exhausted"])

            summary2 = await refresh_task_summary("t1", db)
            self.assertEqual(summary2["download_needed"], 1)
            self.assertEqual(summary2["download_pushed"], 0)
            self.assertEqual(summary2["download_no_resource"], 1)

    async def test_02_partial_with_aborted_or_new_gap_stays_todo(self) -> None:
        async with self.Session() as db:
            db.add(Task(id="t2", name="综艺2", source_path="/src", media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="r_aborted_rem",
                task_id="t2",
                show_name="宇宙闪烁 [tmdbid=309100]",
                show_path="/src/宇宙闪烁 [tmdbid=309100]",
                tmdb_id="309100",
                season_number=1,
                season_path="/src/宇宙闪烁 [tmdbid=309100]/Season 1",
                total_episodes=5,
                local_episode_count=2,
                recognized_episodes_json="[1, 2]",
                missing_episodes_json="[3, 4, 5]",
                duplicate_episodes_json="[]",
                status="download_needed",
                season_finished=True,
                evidence_json="{}",
            )
            db.add(rec)
            ikey = build_identity_key(rec.show_name, rec.tmdb_id, 1)
            db.add_all([
                GapFillEpisode(
                    task_id="t2", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=3,
                    state="queued", outcome_code="accepted",
                ),
                GapFillEpisode(
                    task_id="t2", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=4,
                    state="aborted_unstarted", outcome_code="aborted_unstarted",
                ),
                GapFillEpisode(
                    task_id="t2", season_record_id=rec.id, season_path=rec.season_path,
                    season_number=1, identity_key=ikey, episode_number=5,
                    state="low_seeders", outcome_code="low_seeders",
                ),
                GapFillSeasonRun(
                    task_id="t2", season_record_id=rec.id, season_path=rec.season_path,
                    show_name=rec.show_name, season_number=1, identity_key=ikey,
                    outcome_status="partial", target_episodes_json="[3, 5]",
                ),
            ])
            await db.commit()

            view = await compute_season_gap_fill_view(db, rec)
            self.assertEqual(view["view_bucket"], "todo")
            self.assertFalse(view["partial_exhausted"])
            self.assertEqual(view["unsearched_episodes"], [4])

    def test_03_multi_dir_conservative_guard_keeps_todo_when_sibling_unsearched(self) -> None:
        r1 = {
            "id": "d1", "show_name": "同剧 [tmdbid=999]", "show_path": "/src/A [tmdbid=999]",
            "tmdb_id": "999", "season_number": 1, "season_path": "/src/A [tmdbid=999]/Season 1",
            "total_episodes": 4, "local_episode_count": 1, "recognized_episodes": [1],
            "missing_episodes": [2, 3, 4], "duplicate_episodes": [], "status": "download_needed",
            "season_finished": True, "evidence": {}, "conflict": {}, "mapping": {},
            "gap_fill_state": {"view_bucket": "pushed_pending", "partial_exhausted": True, "pushed_episodes": [2]},
        }
        r2 = {
            "id": "d2", "show_name": "同剧 [tmdbid=999]", "show_path": "/src/B [tmdbid=999]",
            "tmdb_id": "999", "season_number": 1, "season_path": "/src/B [tmdbid=999]/Season 1",
            "total_episodes": 4, "local_episode_count": 1, "recognized_episodes": [2],
            "missing_episodes": [1, 3, 4], "duplicate_episodes": [], "status": "download_needed",
            "season_finished": True, "evidence": {}, "conflict": {}, "mapping": {},
            "gap_fill_state": {"view_bucket": "todo", "partial_exhausted": False, "pushed_episodes": []},
        }
        work_recs, counts = consolidate_seasons_to_work_records([r1, r2], set())
        self.assertEqual(len(work_recs), 1)
        self.assertEqual(work_recs[0]["gap_fill_state"]["view_bucket"], "todo")
        self.assertEqual(counts["download_pushed"], 0)

    def test_04_frontend_subfilter_new_gaps_and_partial_exhausted_card(self) -> None:
        node_script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync('frontend/index.html', 'utf8');
const elements = new Map();
const node = id => {
  if (!elements.has(id)) elements.set(id, {
    innerHTML: '', textContent: '', checked: false, disabled: false,
    classList: { add(){}, remove(){} }, setAttribute(){}, removeAttribute(){}
  });
  return elements.get(id);
};
const esc = s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const ctx = {
  console: { error: () => {}, warn: () => {} },
  escapeHtml: esc, escapeJsAttr: esc, cleanSeasonStatusNote: s => s,
  currentTaskId: 't', currentCategory: 'download', currentGapView: 'pushed_pending',
  currentGapSubFilter: 'all', configRoots: {}, activeAnomalyTab: 'all',
  document: { getElementById: node, querySelectorAll: () => [] },
  updateGapFillSitesToolbarBadge(){}, renderDirectoryGroupsPanel(){}, updateSelection(){},
};
vm.createContext(ctx);
for (const name of ['isOuterRootFollowupItem', 'formatEpisodeRangeList', 'formatShortDiffPath', 'formatShortCardTime', 'getSeasonUnitWord', 'getSeasonCoverageBreakdown', 'buildSeasonCardView', 'getGapFillLists', 'renderEpisodesList']) {
  const m = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert(m, 'missing ' + name);
  vm.runInContext(m[0], ctx);
}

const newGapTodo = {
  id: 'b1', show: '半熟恋人', season: 'S05', statusText: '已覆盖 25/30集',
  mainCategory: 'download', actionType: 'download', actionText: '重新搜索',
  pathA: '/src/半熟恋人/Season 5', note: '', raw: { status: 'download_needed' },
  gapFillState: {
    view_bucket: 'todo',
    actionable_missing_episodes: [1, 2, 7, 29, 30],
    pushed_episodes: [],
    last_run: { outcome_status: 'no_qualified_candidate', target_episodes: [29, 30] }
  }
};
const partialExhaustedItem = {
  id: 'p1', show: '21天重养自己', season: 'S01', statusText: '已覆盖 4/10集（已推 2 集待入库 · 余 4 集暂无源）',
  mainCategory: 'download', actionType: 'inspect_gap_detail', actionText: '查看进度',
  pathA: '/src/21天重养自己/Season 1', note: '', raw: { status: 'download_needed' },
  gapFillState: {
    view_bucket: 'pushed_pending',
    partial_exhausted: true,
    actionable_missing_episodes: [3, 4, 7, 10],
    pushed_episodes: [1, 2],
    last_run: { outcome_status: 'no_qualified_candidate', summary_text: '未找到合格资源' }
  }
};
ctx.taskList = [{
  id: 't', status: 'completed', counts: { total: 2 },
  categories: { download: [newGapTodo], download_pushed: [partialExhaustedItem] }
}];

const lists = ctx.getGapFillLists(ctx.taskList[0]);
assert.equal(lists.unsearched.length, 1, '新增单分段缺号未覆盖项应归入未搜索子筛选');
assert.equal(lists.unsearched[0].id, 'b1');

ctx.renderEpisodesList();
const rendered = node('episodeItemContainer').innerHTML;
assert(rendered.includes('所选站点未找到'), '应展示余集暂无源说明');
assert(rendered.includes('重搜余集'), '应提供单卡重搜余集按钮');
assert(!rendered.includes('openDeleteSourceSeasonModal'), '等待回执页严禁暴露删除源端按钮');
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


    def test_05_gap_fill_spec_doc_upgraded_to_v2599(self) -> None:
        new_doc, = (ROOT_DIR / "docs" / "requirements").glob("MediaFlow缺集待补模块需求与交互方案-v*.md")
        old_doc = ROOT_DIR / "MediaFlow缺集待补模块需求与交互方案-v2.5.95.md"
        self.assertTrue(new_doc.exists(), "应存在当前版本的缺集待补方案文档")
        self.assertFalse(old_doc.exists(), "旧版 v2.5.95 缺集待补方案文档应已重命名移除")
        text = new_doc.read_text(encoding="utf-8")
        self.assertIn("partial_exhausted", text)
        self.assertIn("D17", text)
        readme = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"](docs/requirements/{new_doc.name})", readme)
        index = (ROOT_DIR / "docs" / "requirements" / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"]({new_doc.name})", index)


if __name__ == "__main__":
    unittest.main()
