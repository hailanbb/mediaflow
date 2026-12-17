"""v2.5.93 核对入库断连提示优化、轮询瞬态重试与重启状态自愈专项回归测试。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf-v2593-")
os.environ["MF_DATA_DIR"] = _TMP_DATA_DIR

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base
from app.models.task import Task


class TestV2593ReconcileResilience(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.case_dir = tempfile.mkdtemp(prefix="mf-v2593-case-")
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

    async def test_01_completed_job_survives_memory_reset(self) -> None:
        from app.api.tasks import (
            _RECONCILE_JOBS,
            _RECONCILE_TASK_JOBS,
            get_reconcile_gap_fill_status,
            start_reconcile_gap_fill,
        )

        _RECONCILE_JOBS.clear()
        _RECONCILE_TASK_JOBS.clear()

        async with self.Session() as db:
            db.add(Task(id="t_persist_ok", name="Persist OK", source_path="/src", media_type="tv", status="completed"))
            await db.commit()

            fake_summary = {
                "ok": True,
                "checked_seasons": 2,
                "reconciled_in_library": 1,
                "still_pending": 1,
                "released_to_todo": 0,
                "post_review_completed": 1,
                "post_review_pending": 0,
            }

            async def _fake_reconcile(**kwargs):
                return fake_summary

            with (
                patch("app.database.async_session", self.Session),
                patch("app.api.tasks.reconcile_gap_fill_records", side_effect=_fake_reconcile),
                patch("app.api.tasks.refresh_task_summary", return_value={"total": 2}),
            ):
                started = await start_reconcile_gap_fill("t_persist_ok", body=None, db=db)
                job_id = started["job_id"]
                await asyncio.sleep(0.05)

            # 模拟服务重载导致进程内字典清空，仍可从持久化快照读取已完成结果
            _RECONCILE_JOBS.clear()
            _RECONCILE_TASK_JOBS.clear()

            snap = await get_reconcile_gap_fill_status("t_persist_ok", job_id)
            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["percent"], 100)
            self.assertIn("核对入库完成", snap["message"])

    async def test_02_running_job_after_process_restart_converts_to_clear_failure(self) -> None:
        from app.api.tasks import (
            _RECONCILE_JOBS,
            _persist_reconcile_job,
            get_reconcile_gap_fill_status,
        )

        _RECONCILE_JOBS.clear()
        _persist_reconcile_job({
            "job_id": "jobrestart01",
            "task_id": "t_restart",
            "status": "running",
            "stage": "正在并发强读网盘...",
            "current": 1,
            "total": 3,
            "percent": 30,
        })

        snap = await get_reconcile_gap_fill_status("t_restart", "jobrestart01")
        self.assertEqual(snap["status"], "failed")
        self.assertIn("后台服务在核对期间发生重启", snap["error"])

    def test_03_frontend_network_error_translation_and_polling_retry(self) -> None:
        node_script = r"""
const fs = require('fs');
const vm = require('node:vm');
const assert = require('assert');

const html = fs.readFileSync('frontend/index.html', 'utf8');
const apiMatch = html.match(/async function api\(path, opts = \{\}\) \{[\s\S]*?\n    \}/);
const pollMatch = html.match(/async function pollReconcileGapFillStatus\([\s\S]*?\n    \}/);
assert(apiMatch, '未找到 api 函数定义');
assert(pollMatch, '未找到 pollReconcileGapFillStatus 函数定义');

let fetchImpl = async () => { throw new TypeError('Failed to fetch'); };
const ctx = {
  location: { origin: 'https://mediaflow.example.test' },
  fetch: (...args) => fetchImpl(...args),
  console: { error: () => {} },
  encodeURIComponent,
  Error,
  TypeError,
  Boolean,
  String,
  setTimeout,
};
vm.createContext(ctx);
vm.runInContext(apiMatch[0] + '\n' + pollMatch[0], ctx);

(async () => {
  // 1. TypeError: Failed to fetch 转为明确中文服务连接提示并标记 isNetworkError
  let caught = null;
  try {
    await ctx.api('/api/tasks/t1/reconcile-gap-fill-start', { method: 'POST' });
  } catch (e) {
    caught = e;
  }
  assert(caught, '应抛出错误');
  assert.strictEqual(caught.isNetworkError, true);
  assert(caught.message.includes('mediaflow.example.test'), '应提示检查当前服务地址: ' + caught.message);
  assert(!caught.message.includes('Failed to fetch'), '不应直接暴露英文 Failed to fetch');

  // 2. 轮询期间连续遇到瞬态断连与 503 时可自动恢复直至 completed
  let callIdx = 0;
  const stages = [];
  fetchImpl = async () => {
    callIdx += 1;
    if (callIdx === 1 || callIdx === 2) {
      throw new TypeError('Failed to fetch');
    }
    if (callIdx === 3) {
      return { ok: false, status: 503, statusText: 'Service Unavailable', json: async () => ({ detail: 'busy' }) };
    }
    if (callIdx === 4) {
      return { ok: true, status: 200, json: async () => ({ status: 'running', stage: '核验中', percent: 65, current: 1, total: 2 }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: 'completed', stage: '核对入库完成', percent: 100, message: 'OK' }) };
  };

  const finalSnap = await ctx.pollReconcileGapFillStatus(
    't1',
    'j1',
    (st) => stages.push(st),
    async () => {}
  );
  assert.strictEqual(finalSnap.status, 'completed');
  assert(stages.some(s => s.includes('正在自动重连进度')), '应记录自动重连阶段提示');
  assert(stages.includes('核验中'));

  // 3. 轮询遇到 404 时转为明确的服务重启提示
  fetchImpl = async () => ({
    ok: false,
    status: 404,
    statusText: 'Not Found',
    json: async () => ({ detail: '核对任务不存在或已过期' })
  });
  let err404 = null;
  try {
    await ctx.pollReconcileGapFillStatus('t1', 'j_missing', null, async () => {});
  } catch (e) {
    err404 = e;
  }
  assert(err404 && err404.message.includes('后台服务在核对期间发生重启'), '404 应提示服务重启');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_04_startup_scripts_scope_reload_dir_to_app(self) -> None:
        root = Path(__file__).resolve().parent.parent
        bat = (root / "启动本地服务.bat").read_text(encoding="utf-8")
        ps1 = (root / "start.ps1").read_text(encoding="utf-8")
        self.assertIn("--reload-dir app", bat)
        self.assertIn("--reload-dir app", ps1)

    def test_05_gap_fill_spec_doc_upgraded_to_v2593(self) -> None:
        root = Path(__file__).resolve().parent.parent
        docs = sorted((root / "docs" / "requirements").glob("MediaFlow缺集待补模块需求与交互方案-v*.md"))
        self.assertEqual(len(docs), 1, f"应仅保留唯一最新版缺集待补方案文档: {docs}")
        cur_doc = docs[0]
        self.assertFalse((root / "MediaFlow缺集待补模块需求与交互方案-v2.5.86.md").exists())
        text = cur_doc.read_text(encoding="utf-8")
        self.assertIn("v2.5.93", text)
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"](docs/requirements/{cur_doc.name})", readme)
        index = (root / "docs" / "requirements" / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"]({cur_doc.name})", index)


if __name__ == "__main__":
    unittest.main()
