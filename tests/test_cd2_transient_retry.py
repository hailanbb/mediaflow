"""CD2 读接口指数退避/连接池安全重置与初检末尾瞬断目录自动串行补扫回归测试。"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP_DIR = tempfile.mkdtemp(prefix="mf-test-cd2-retry-")
atexit.register(shutil.rmtree, _TMP_DIR, True)
os.environ.setdefault("MF_DATA_DIR", _TMP_DIR)
os.environ.setdefault("MF_SOURCE_ROOT", "/src")
os.environ.setdefault("MF_ARCHIVE_ROOT", "/dst")
os.environ.setdefault("MF_LIBRARY_ROOT", "/dst")
os.environ.setdefault("MF_AUTH_TOKEN", "fixture")

from app.clients.clouddrive2 import (
    CloudDrive2Client,
    GrpcError,
    _encode_bool_field,
    _encode_field,
    _encode_string_field,
    _encode_varint,
    _make_grpc_frame,
)
from app.core import inspector as inspector_mod
from app.core.inspector import run_inspection


def _build_subfiles_response(names: list[tuple[str, str, bool]]) -> httpx.Response:
    """构造最小合法 CloudDrive2 GetSubFiles gRPC-Web 响应。"""
    reply_pb = b""
    for idx, (name, path, is_dir) in enumerate(names, 1):
        entry_pb = (
            _encode_string_field(1, f"id-{idx}")
            + _encode_string_field(2, name)
            + _encode_string_field(3, path)
            + _encode_bool_field(30, is_dir)
        )
        reply_pb += _encode_field(1, 2, _encode_varint(len(entry_pb)) + entry_pb)
    data_frame = _make_grpc_frame(reply_pb, flag=0x00)
    trailer_frame = _make_grpc_frame(b"grpc-status:0\r\n", flag=0x80)
    return httpx.Response(
        200,
        content=data_frame + trailer_frame,
        headers={"content-type": "application/grpc-web+proto"},
    )


class _FlakyCD2:
    """可按路径脚本化控制失败次数与错误类型的模拟 CD2 客户端。"""

    def __init__(self, tree: dict[str, list[dict]], fail_plan: dict[str, list[BaseException | None]]):
        self.tree = tree
        self.fail_plan = {k: list(v) for k, v in fail_plan.items()}
        self.calls: list[str] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = "/" + path.strip("/")
        self.calls.append(norm)
        plan = self.fail_plan.get(norm)
        if plan:
            nxt = plan.pop(0)
            if nxt is not None:
                raise nxt
        if norm not in self.tree:
            raise FileNotFoundError(norm)
        return [dict(x) for x in self.tree[norm]]

    async def close(self) -> None:
        pass


class TestCD2ClientRetryAndPoolReset(unittest.IsolatedAsyncioTestCase):
    async def test_connect_error_exponential_backoff_and_pool_reset(self):
        """GetSubFiles 遇 4 次 ConnectError 时按 1->2->4->8s 退避、安全切换连接池，第 5 次成功。"""
        created_clients: list[AsyncMock] = []
        attempt_counter = {"n": 0}
        ok_resp = _build_subfiles_response([("Show.S01E01.mkv", "/src/Show/Season 1/Show.S01E01.mkv", False)])

        def _make_fake_client():
            cli = AsyncMock()
            cli.aclose = AsyncMock()

            async def _post(*args, **kwargs):
                attempt_counter["n"] += 1
                if attempt_counter["n"] <= 4:
                    raise httpx.ConnectError("All connection attempts failed")
                return ok_resp

            cli.post = AsyncMock(side_effect=_post)
            created_clients.append(cli)
            return cli

        sleeps: list[float] = []

        async def _fake_sleep(sec: float):
            sleeps.append(sec)

        with patch.object(CloudDrive2Client, "_build_http_client", side_effect=_make_fake_client), \
             patch("app.clients.clouddrive2.asyncio.sleep", side_effect=_fake_sleep):
            cd2 = CloudDrive2Client()
            items = await cd2.list_files("/src/Show/Season 1")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "Show.S01E01.mkv")
            self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0])
            self.assertEqual(cd2._client_gen, 4)
            # 1 个初始 + 4 次重建 = 5 个客户端实例；全部旧实例在 close() 时被干净关闭
            self.assertEqual(len(created_clients), 5)
            await cd2.close()
            for cli in created_clients:
                cli.aclose.assert_awaited()

    async def test_http_503_retries_while_grpc_and_write_rpc_do_not_blindly_retry(self):
        """读接口 503 自动退避重试；GrpcError 与写接口 DeleteFile 不盲目重试。"""
        cd2 = CloudDrive2Client()
        await cd2.close()
        cd2.origin = "https://fixture"

        # 1. 读接口 503 -> 200
        calls = {"n": 0}
        ok_resp = _build_subfiles_response([("ep1.mkv", "/src/a/ep1.mkv", False)])

        def _handler_503(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, text="Service Temporarily Unavailable")
            return ok_resp

        cd2._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler_503))
        sleeps: list[float] = []

        async def _fake_sleep(sec: float):
            sleeps.append(sec)

        with patch("app.clients.clouddrive2.asyncio.sleep", side_effect=_fake_sleep):
            items = await cd2.list_files("/src/a")
        self.assertEqual(len(items), 1)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sleeps, [1.0])
        await cd2.close()

        # 2. 写接口 DeleteFile 遇 ConnectError 立即抛出不重试
        write_calls = {"n": 0}

        def _handler_write(request: httpx.Request) -> httpx.Response:
            write_calls["n"] += 1
            raise httpx.ConnectError("All connection attempts failed")

        cd2._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler_write))
        from app.core.video_guard import VideoProtected
        with self.assertRaises(VideoProtected):
            await cd2.delete_file("/src/a/ep1.mkv")
        self.assertEqual(write_calls["n"], 0)
        with self.assertRaises(httpx.ConnectError):
            await cd2.mkdir("/src/a/new")
        self.assertEqual(write_calls["n"], 1)
        await cd2.close()

        # 3. GrpcError 立即抛出不重试
        grpc_calls = {"n": 0}

        def _handler_grpc(request: httpx.Request) -> httpx.Response:
            grpc_calls["n"] += 1
            return httpx.Response(
                200,
                content=b"",
                headers={"content-type": "application/grpc-web+proto", "grpc-status": "5", "grpc-message": "not found"},
            )

        cd2._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler_grpc))
        with self.assertRaises(GrpcError):
            await cd2.list_files("/src/missing")
        self.assertEqual(grpc_calls["n"], 1)
        await cd2.close()


class TestInspectorAutoSerialRetry(unittest.IsolatedAsyncioTestCase):
    async def _mock_meta(self, show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
        return tmdb_id_num, {
            sn: {
                "total": 2,
                "finished": True,
                "broadcast_evidence": {"status": "finished", "schedule_verified": True},
            }
            for sn in needed_seasons
        }

    async def test_tail_season_connect_errors_auto_recover_without_duplicates(self):
        """复现尾批 Season 目录 All connection attempts failed + 同剧部分季失败：冷却后自动串行补扫 1 轮恢复且零重复。"""
        root = "/src/anime"
        show1 = f"{root}/风物妖厨 (2025) [tmdbid=281601]"
        show2 = f"{root}/食草老龙 (2022) [tmdbid=139161]"
        s1_1 = f"{show1}/Season 1"
        s2_1 = f"{show2}/Season 1"
        s2_2 = f"{show2}/Season 2"

        tree = {
            root: [
                {"name": "风物妖厨 (2025) [tmdbid=281601]", "path": show1, "isDirectory": True, "size": 0},
                {"name": "食草老龙 (2022) [tmdbid=139161]", "path": show2, "isDirectory": True, "size": 0},
            ],
            show1: [{"name": "Season 1", "path": s1_1, "isDirectory": True, "size": 0}],
            show2: [
                {"name": "Season 1", "path": s2_1, "isDirectory": True, "size": 0},
                {"name": "Season 2", "path": s2_2, "isDirectory": True, "size": 0},
            ],
            s1_1: [
                {"name": "FW.S01E01.mkv", "path": f"{s1_1}/FW.S01E01.mkv", "isDirectory": False, "size": 100},
                {"name": "FW.S01E02.mkv", "path": f"{s1_1}/FW.S01E02.mkv", "isDirectory": False, "size": 100},
            ],
            s2_1: [
                {"name": "SC.S01E01.mkv", "path": f"{s2_1}/SC.S01E01.mkv", "isDirectory": False, "size": 100},
                {"name": "SC.S01E02.mkv", "path": f"{s2_1}/SC.S01E02.mkv", "isDirectory": False, "size": 100},
            ],
            s2_2: [
                {"name": "SC.S02E01.mkv", "path": f"{s2_2}/SC.S02E01.mkv", "isDirectory": False, "size": 100},
                {"name": "SC.S02E02.mkv", "path": f"{s2_2}/SC.S02E02.mkv", "isDirectory": False, "size": 100},
            ],
        }
        cd2 = _FlakyCD2(
            tree,
            fail_plan={
                s1_1: [httpx.ConnectError("All connection attempts failed")],
                s2_2: [httpx.ConnectError("All connection attempts failed")],
            },
        )

        with patch.object(inspector_mod, "_TRANSIENT_RETRY_COOLDOWN_SEC", 0.0), \
             patch("app.core.inspector._resolve_show_metadata", side_effect=self._mock_meta):
            res = await run_inspection("t-tail-recover", root, cd2_client=cd2, mp_client=AsyncMock(), tmdb_client=AsyncMock())

        self.assertEqual(res.failed_directories, [])
        self.assertEqual(res.errors, [])
        self.assertFalse(res.root_read_failed)
        season_paths = sorted(s.season_path for s in res.seasons)
        self.assertEqual(season_paths, sorted([s1_1, s2_1, s2_2]))
        # 同剧已成功的 Season 1 在补扫 Season 2 时绝不重读
        self.assertEqual(cd2.calls.count(s2_1), 1)
        self.assertEqual(cd2.calls.count(s2_2), 2)
        self.assertEqual(cd2.calls.count(s1_1), 2)

    async def test_root_discover_transient_failure_auto_recovers(self):
        """阶段 1 根目录发生瞬断 ConnectError，冷却补扫后自动发现并完成全量分析。"""
        root = "/src/anime"
        show1 = f"{root}/龙魂 (2025) [tmdbid=306541]"
        s1_1 = f"{show1}/Season 1"
        tree = {
            root: [{"name": "龙魂 (2025) [tmdbid=306541]", "path": show1, "isDirectory": True, "size": 0}],
            show1: [{"name": "Season 1", "path": s1_1, "isDirectory": True, "size": 0}],
            s1_1: [
                {"name": "LH.S01E01.mkv", "path": f"{s1_1}/LH.S01E01.mkv", "isDirectory": False, "size": 100},
                {"name": "LH.S01E02.mkv", "path": f"{s1_1}/LH.S01E02.mkv", "isDirectory": False, "size": 100},
            ],
        }
        cd2 = _FlakyCD2(tree, fail_plan={root: [httpx.ConnectError("All connection attempts failed")]})

        with patch.object(inspector_mod, "_TRANSIENT_RETRY_COOLDOWN_SEC", 0.0), \
             patch("app.core.inspector._resolve_show_metadata", side_effect=self._mock_meta):
            res = await run_inspection("t-root-recover", root, cd2_client=cd2, mp_client=AsyncMock(), tmdb_client=AsyncMock())

        self.assertFalse(res.root_read_failed)
        self.assertEqual(res.failed_directories, [])
        self.assertEqual(res.errors, [])
        self.assertEqual(len(res.seasons), 1)
        self.assertEqual(res.seasons[0].season_path, s1_1)
        self.assertEqual(res.discovered_show_dirs, 1)

    async def test_non_recoverable_error_not_retried_and_persistent_error_reported_once(self):
        """确定性错误(GrpcError NOT_FOUND)不触发补扫；持续断连只补扫 1 轮并保留干净失败记录。"""
        root = "/src/anime"
        show_missing = f"{root}/缺失剧 (2025) [tmdbid=111]"
        show_down = f"{root}/断连剧 (2025) [tmdbid=222]"
        s_missing = f"{show_missing}/Season 1"
        s_down = f"{show_down}/Season 1"
        tree = {
            root: [
                {"name": "缺失剧 (2025) [tmdbid=111]", "path": show_missing, "isDirectory": True, "size": 0},
                {"name": "断连剧 (2025) [tmdbid=222]", "path": show_down, "isDirectory": True, "size": 0},
            ],
            show_missing: [{"name": "Season 1", "path": s_missing, "isDirectory": True, "size": 0}],
            show_down: [{"name": "Season 1", "path": s_down, "isDirectory": True, "size": 0}],
        }
        cd2 = _FlakyCD2(
            tree,
            fail_plan={
                s_missing: [GrpcError(5, "not found"), GrpcError(5, "not found")],
                s_down: [
                    httpx.ConnectError("All connection attempts failed"),
                    httpx.ConnectError("All connection attempts failed"),
                ],
            },
        )

        with patch.object(inspector_mod, "_TRANSIENT_RETRY_COOLDOWN_SEC", 0.0), \
             patch("app.core.inspector._resolve_show_metadata", side_effect=self._mock_meta):
            res = await run_inspection("t-persist", root, cd2_client=cd2, mp_client=AsyncMock(), tmdb_client=AsyncMock())

        # GrpcError 不补扫（只调 1 次），ConnectError 仅补扫 1 轮（共调 2 次）
        self.assertEqual(cd2.calls.count(s_missing), 1)
        self.assertEqual(cd2.calls.count(s_down), 2)
        self.assertEqual(len(res.failed_directories), 2)
        # 相同错误不会重复堆积
        self.assertEqual(len(res.errors), len(set(res.errors)))


if __name__ == "__main__":
    unittest.main()
