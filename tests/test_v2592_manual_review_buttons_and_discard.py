"""v2.5.92 异常剧集「手动复核」功能按钮美化与单季「删除源端」闭环专项回归测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("MF_DATA_DIR", tempfile.mkdtemp(prefix="mf-v2592-"))

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import source_discard
from app.database import Base
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task


def _file(path: str, size: int = 1024) -> dict:
    name = path.rsplit("/", 1)[-1]
    return {
        "name": name,
        "path": path,
        "id": path,
        "size": size,
        "modified": "2026-11-29T12:00:00",
        "isDirectory": False,
    }


def _folder(path: str) -> dict:
    name = path.rsplit("/", 1)[-1]
    return {
        "name": name,
        "path": path,
        "id": path,
        "size": 0,
        "modified": "2026-11-29T12:00:00",
        "isDirectory": True,
    }


class FakeCD2:
    def __init__(self, tree: dict[str, list[dict]]) -> None:
        self.tree = {k: [dict(x) for x in v] for k, v in tree.items()}
        self.deleted: list[str] = []
        self.refreshed: list[str] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        if force_refresh:
            self.refreshed.append(path)
        if path not in self.tree:
            raise FileNotFoundError(f"not found: {path}")
        return [dict(x) for x in self.tree[path]]

    async def delete_file(self, path: str) -> dict:
        self.deleted.append(path)
        for k in list(self.tree.keys()):
            if k == path or k.startswith(path + "/"):
                self.tree.pop(k, None)
        for k in self.tree:
            self.tree[k] = [x for x in self.tree[k] if x["path"] != path]
        return {"success": True}

    async def close(self) -> None:
        pass


class TestV2592ManualReviewButtonsAndDiscard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.settings = SimpleNamespace(
            source_root="/115/Library_incs/nas",
            archive_root="/115/Library_incs/nas.finish",
            mp_url="",
            mp_token="",
        )

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_01_anomaly_single_season_discard_deletes_show_dir_and_refreshes_cd2(self) -> None:
        """异常剧集单季无他季时，手动复核「删除源端」预览与执行一并删除剧根并刷新 CD2，文案精准区分异常删源。"""
        cat_dir = "/115/Library_incs/nas/电视剧/日本剧集"
        show_dir = f"{cat_dir}/异常测试剧 (2025) [tmdbid=990001]"
        season_dir = f"{show_dir}/Season 1"
        cd2 = FakeCD2({
            "/115/Library_incs/nas": [_folder("/115/Library_incs/nas/电视剧")],
            "/115/Library_incs/nas/电视剧": [_folder(cat_dir)],
            cat_dir: [_folder(show_dir)],
            show_dir: [
                _folder(season_dir),
                _file(f"{show_dir}/poster.jpg", 320_000),
                _file(f"{show_dir}/tvshow.nfo", 2_048),
            ],
            season_dir: [
                _file(f"{season_dir}/Show.S01E01.1080p.mkv", 400_000_000),
                _file(f"{season_dir}/Show.S01E02.1080p.mkv", 420_000_000),
                _file(f"{season_dir}/Show.S01E01.zh.srt", 32_000),
                _file(f"{season_dir}/season.nfo", 512),
            ],
        })

        async with self.Session() as db:
            db.add(Task(id="t_anom1", name="日本剧集", source_path=cat_dir, media_type="tv", status="completed"))
            rec = SeasonRecord(
                id="rec_anom1",
                task_id="t_anom1",
                show_name="异常测试剧 (2025) [tmdbid=990001]",
                show_path=show_dir,
                tmdb_id="990001",
                season_number=1,
                season_path=season_dir,
                total_episodes=None,
                local_episode_count=2,
                recognized_episodes_json="[1, 2]",
                missing_episodes_json="[]",
                status="identity_review",
                status_detail="TMDB 未收录 S01",
                evidence_json=json.dumps({"meta_status": "not_listed"}),
            )
            db.add(rec)
            await db.commit()

            with (
                patch.object(source_discard, "CloudDrive2Client", return_value=cd2),
                patch.object(source_discard, "get_settings", return_value=self.settings),
            ):
                prev = (await source_discard.preview(source_discard.PreviewRequest(season_record_id="rec_anom1"), db))["data"]
                self.assertEqual(prev["source_category"], "anomaly")
                self.assertTrue(prev["will_delete_show_dir"])
                self.assertEqual(prev["target_delete_path"], show_dir)
                self.assertEqual(prev["episodes"], ["E01", "E02"])
                self.assertEqual(prev["file_stats"]["video_count"], 2)
                self.assertEqual(prev["file_stats"]["sub_count"], 1)
                self.assertEqual(prev["file_stats"]["other_count"], 3)
                self.assertTrue(all("放弃本季补缺" not in w for w in prev["warnings"]))
                self.assertTrue(any("物理删除" in w for w in prev["warnings"]))

                cd2.refreshed.clear()
                res = await source_discard.execute(
                    source_discard.ExecuteRequest(
                        season_record_id="rec_anom1",
                        preview_token=prev["preview_token"],
                        confirm_abandon=True,
                    ),
                    db,
                )
                self.assertTrue(res["ok"])
                self.assertTrue(res["deleted_show_dir"])
                self.assertEqual(cd2.deleted, [season_dir, show_dir])
                self.assertNotIn(show_dir, cd2.tree)
                self.assertIn(cat_dir, cd2.refreshed)
                self.assertEqual(rec.status, "source_absent")
                self.assertIn("手动复核确认删除源端", rec.status_detail)

                op = (await db.scalars(select(OperationLog).where(OperationLog.season_record_id == "rec_anom1"))).first()
                self.assertIsNotNone(op)
                detail = json.loads(op.detail_json)
                self.assertEqual(detail["reason"], "manual_review_deleted")
                self.assertEqual(detail["source_category"], "anomaly")

    async def test_02_anomaly_specials_or_multi_season_preserves_show_dir(self) -> None:
        """同剧存在其他季度时，删除异常季（含 Specials / S00 子目录）仅删本季并保留剧集根目录与其他季。"""
        cat_dir = "/115/Library_incs/nas/动漫/日本动漫"
        show_dir = f"{cat_dir}/多季测试番 [tmdbid=990002]"
        sp_dir = f"{show_dir}/Specials"
        s1_dir = f"{show_dir}/Season 1"
        cd2 = FakeCD2({
            cat_dir: [_folder(show_dir)],
            show_dir: [_folder(sp_dir), _folder(s1_dir), _file(f"{show_dir}/tvshow.nfo", 500)],
            sp_dir: [_file(f"{sp_dir}/Unknown.OVA.mkv", 200_000_000)],
            s1_dir: [_file(f"{s1_dir}/S01E01.mkv", 300_000_000)],
        })

        async with self.Session() as db:
            db.add(Task(id="t_anom2", name="日本动漫", source_path=cat_dir, media_type="anime", status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_sp0",
                    task_id="t_anom2",
                    show_name="多季测试番 [tmdbid=990002]",
                    show_path=show_dir,
                    tmdb_id="990002",
                    season_number=0,
                    season_path=sp_dir,
                    local_episode_count=0,
                    recognized_episodes_json="[]",
                    status="archive_check",
                    status_detail="特辑集号无法解析",
                )
            )
            await db.commit()

            with (
                patch.object(source_discard, "CloudDrive2Client", return_value=cd2),
                patch.object(source_discard, "get_settings", return_value=self.settings),
            ):
                prev = (await source_discard.preview(source_discard.PreviewRequest(season_record_id="rec_sp0"), db))["data"]
                self.assertEqual(prev["source_category"], "anomaly")
                self.assertFalse(prev["will_delete_show_dir"])
                res = await source_discard.execute(
                    source_discard.ExecuteRequest(
                        season_record_id="rec_sp0",
                        preview_token=prev["preview_token"],
                        confirm_abandon=True,
                    ),
                    db,
                )
                self.assertTrue(res["ok"])
                self.assertFalse(res["deleted_show_dir"])
                self.assertEqual(cd2.deleted, [sp_dir])
                self.assertIn(show_dir, cd2.tree)
                self.assertIn(s1_dir, cd2.tree)

    async def test_03_held_anomaly_can_discard_while_archive_ready_is_blocked(self) -> None:
        """已暂不处理（held）的异常项仍支持手动复核删除源端；齐全可归档（archive）条目则严格拦截。"""
        cat_dir = "/115/Library_incs/nas/电视剧/欧美剧集"
        show_held = f"{cat_dir}/暂留异常剧 [tmdbid=990003]"
        s1_held = f"{show_held}/Season 1"
        show_arch = f"{cat_dir}/齐全剧 [tmdbid=990004]"
        s1_arch = f"{show_arch}/Season 1"
        cd2 = FakeCD2({
            cat_dir: [_folder(show_held), _folder(show_arch)],
            show_held: [_folder(s1_held)],
            s1_held: [_file(f"{s1_held}/S01E01.mkv", 1000)],
            show_arch: [_folder(s1_arch)],
            s1_arch: [_file(f"{s1_arch}/S01E01.mkv", 1000)],
        })

        async with self.Session() as db:
            db.add(Task(id="t_mix", name="欧美剧集", source_path=cat_dir, media_type="tv", status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_held",
                    task_id="t_mix",
                    show_name="暂留异常剧 [tmdbid=990003]",
                    show_path=show_held,
                    tmdb_id="990003",
                    season_number=1,
                    season_path=s1_held,
                    local_episode_count=1,
                    recognized_episodes_json="[1]",
                    status="identity_review",
                    evidence_json=json.dumps({"task_hold": {"held": True, "task_id": "t_mix"}}),
                )
            )
            db.add(
                SeasonRecord(
                    id="rec_arch",
                    task_id="t_mix",
                    show_name="齐全剧 [tmdbid=990004]",
                    show_path=show_arch,
                    tmdb_id="990004",
                    season_number=1,
                    season_path=s1_arch,
                    total_episodes=1,
                    season_finished=True,
                    local_episode_count=1,
                    recognized_episodes_json="[1]",
                    missing_episodes_json="[]",
                    status="archive_ready",
                )
            )
            await db.commit()

            with (
                patch.object(source_discard, "CloudDrive2Client", return_value=cd2),
                patch.object(source_discard, "get_settings", return_value=self.settings),
            ):
                prev = (await source_discard.preview(source_discard.PreviewRequest(season_record_id="rec_held"), db))["data"]
                self.assertEqual(prev["source_category"], "anomaly")
                self.assertTrue(prev["will_delete_show_dir"])

                with self.assertRaises(HTTPException) as ctx:
                    await source_discard.preview(source_discard.PreviewRequest(season_record_id="rec_arch"), db)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("仅适用于缺集待补或异常剧集", ctx.exception.detail)

    def test_04_frontend_manual_review_tactile_buttons_and_delete_flow(self) -> None:
        """验证手动复核 4 大立体功能按钮样式契约，以及点击「删除源端」取消回退、确认删除推进队列的前端行为。"""
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="mcDeleteSourceBtn"', html)
        self.assertIn('onclick="openDeleteSourceFromManualConfirm()"', html)
        self.assertIn("预览删源", html)
        self.assertIn("先预览文件清单，二次确认后删除源目录", html)
        self.assertIn("hover:shadow-md hover:-translate-y-0.5", html)

        js_script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync('frontend/index.html', 'utf8');

const els = new Map();
function getEl(id) {
  if (!els.has(id)) {
    els.set(id, {
      id,
      textContent: '',
      innerHTML: '',
      disabled: false,
      title: '',
      isConnected: true,
      hidden: false,
      classList: {
        add(c) { if (c === 'hidden') els.get(id).hidden = true; },
        remove(c) { if (c === 'hidden') els.get(id).hidden = false; },
        toggle(c, force) { if (c === 'hidden') els.get(id).hidden = Boolean(force); },
      },
    });
  }
  return els.get(id);
}

let nextQueueOpened = 0;
let alerts = [];
const ctx = {
  currentTaskId: 't1',
  currentCategory: 'anomaly',
  currentManualConfirmRecId: 'rec_1',
  manualReviewBusy: false,
  anomalyReviewTaskId: 't1',
  anomalyReviewQueue: ['rec_2'],
  taskList: [{ id: 't1', _seasonsLoaded: true }],
  document: { getElementById: getEl },
  escapeHtml: s => String(s ?? ''),
  openModal(id) { getEl(id).classList.remove('hidden'); },
  closeModal(id, keepQueue = false) {
    if (id === 'manualConfirmModal' && !keepQueue) {
      ctx.anomalyReviewQueue = [];
      ctx.anomalyReviewTaskId = null;
    }
    getEl(id).classList.add('hidden');
  },
  findItemByRecordId(id) {
    return { id, show: '测试异常剧', season: 'S01', raw: { main_category: 'anomaly', status: 'identity_review' } };
  },
  api: async (url, opts) => {
    if (url.endsWith('/preview')) {
      return {
        ok: true,
        data: {
          preview_token: 'tok_123',
          source_category: 'anomaly',
          season_path: '/src/Show/Season 1',
          show_path: '/src/Show',
          target_delete_path: '/src/Show',
          will_delete_show_dir: true,
          episodes: ['E01'],
          file_stats: { video_count: 1, sub_count: 0, other_count: 1, total_size_display: '1.00 GiB' },
          warnings: ['将在源端物理删除此目录内全部视频'],
          files: [{ path: '/src/Show/Season 1/E01.mkv', size: 1024 }],
        },
      };
    }
    return { ok: true, message: '已删除本季及剧集源目录' };
  },
  alert(msg) { alerts.push(msg); },
  loadTasks: async () => {},
  selectTask: async () => {},
  openNextAnomalyReview() { nextQueueOpened += 1; },
};

vm.createContext(ctx);
const blockMatch = html.match(/let currentDeleteSourceSeasonRecId = null;[\s\S]*?async function executeDeleteSourceSeason\(\) \{[\s\S]*?\n    \}/);
assert(blockMatch, '未能提取单季删源 JS 代码块');
vm.runInContext(blockMatch[0], ctx);

// 模拟 confirmBtn.innerHTML 赋值后同步更新 confirmDeleteSourceSeasonBtnLabel
Object.defineProperty(getEl('confirmDeleteSourceSeasonBtn'), 'innerHTML', {
  get() { return this._html || ''; },
  set(v) {
    this._html = v;
    const m = v.match(/id="confirmDeleteSourceSeasonBtnLabel">([^<]*)</);
    if (m) getEl('confirmDeleteSourceSeasonBtnLabel').textContent = m[1];
  }
});

(async () => {
  getEl('manualConfirmModal').hidden = false;
  await ctx.openDeleteSourceFromManualConfirm();
  assert.equal(getEl('manualConfirmModal').hidden, true, '打开删源预检时应暂隐手动复核窗');
  assert.equal(getEl('deleteSourceSeasonModal').hidden, false, '应显示删源预检窗');
  assert.equal(getEl('deleteSourceSeasonTitle').textContent, '删除源端目录: 测试异常剧 S01');
  assert.equal(getEl('confirmDeleteSourceSeasonBtnLabel').textContent, '确认删除整剧源目录');
  assert(!getEl('deleteSourceSeasonBody').innerHTML.includes('主动放弃补缺'), '异常模式不应展示放弃补缺文案');

  // 点击取消：无缝退回手动复核，且核对队列不丢失
  ctx.cancelDeleteSourceSeasonModal();
  assert.equal(getEl('deleteSourceSeasonModal').hidden, true);
  assert.equal(getEl('manualConfirmModal').hidden, false, '取消删源后应回到手动复核窗');
  assert.equal(ctx.anomalyReviewTaskId, 't1', '取消删源不应清空核对队列');

  // 再次打开并确认执行删除：关闭双弹窗并推进队列下一项
  await ctx.openDeleteSourceFromManualConfirm();
  await ctx.executeDeleteSourceSeason();
  assert.equal(getEl('deleteSourceSeasonModal').hidden, true);
  assert.equal(getEl('manualConfirmModal').hidden, true);
  assert.equal(nextQueueOpened, 1, '删除完成后应自动推进异常逐项核对队列');
  assert.match(alerts[0], /已删除本季及剧集源目录/);
  console.log('FRONTEND_MANUAL_DELETE_FLOW_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", js_script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        self.assertIn("FRONTEND_MANUAL_DELETE_FLOW_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
