"""MediaFlow v2.6.33 NeoDB 按需元数据桥接与兜底离线验收测试 (N01-N06)。

严格使用临时 MF_DATA_DIR 与 MockTransport，禁止连接生产库或发起真实外网请求。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import os
from pathlib import Path
import shutil
import sys
import tempfile

_ISOLATED_TMP = tempfile.mkdtemp(prefix="mf-test-neodb-")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _ISOLATED_TMP

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx

from app.clients import douban_gateway
from app.clients.neodb import NeoDBClient, extract_external_ids, reset_state_for_tests
from app.core.inspector import (
    _resolve_show_metadata,
    auto_recalibrate_season,
    run_inspection,
)


class _CountingNeoDBClient(NeoDBClient):
    """记录请求次数的 NeoDB Mock 客户端。"""

    def __init__(self, handler, **kwargs):
        self.fetch_calls: list[str] = []
        self.search_calls: list[str] = []
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        super().__init__(
            base_url="https://neodb.social",
            timeout=5.0,
            enabled=True,
            client=http,
            **kwargs,
        )

    async def fetch_by_external_url(self, external_url: str):
        self.fetch_calls.append(external_url)
        return await super().fetch_by_external_url(external_url)

    async def search_tv(self, query: str):
        self.search_calls.append(query)
        return await super().search_tv(query)

    async def aclose_injected(self):
        if self._client is not None:
            await self._client.aclose()


class _FakeTMDB:
    def __init__(self, details: dict[int, dict] | None = None, seasons: dict[tuple[int, int], dict] | None = None):
        self._details = details or {}
        self._seasons = seasons or {}

    async def fetch_tv_detail(self, tv_id: int, language: str | None = None):
        d = self._details.get(int(tv_id))
        if d is None:
            return {}, "not_found", "TMDB 返回 404"
        return d, "ok", None

    async def fetch_season_detail(self, tv_id: int, season_number: int, language: str | None = None):
        s = self._seasons.get((int(tv_id), int(season_number)))
        if s is None:
            return {}, "not_found", "TMDB 返回 404"
        return s, "ok", None

    async def fetch_search_tv(self, query: str, language: str | None = None):
        return [], "ok", None

    async def fetch_tv_aliases(self, tv_id: int):
        d = self._details.get(int(tv_id)) or {}
        return {
            "aliases": [x for x in [d.get("name"), d.get("original_name")] if x],
            "en_name": d.get("en_name") or "",
            "translations_ok": bool(d),
        }

    async def close(self):
        pass


class _FakeMP:
    def __init__(self, douban_search_map=None, douban_detail_map=None, tmdb_seasons_map=None):
        self._douban_search_map = douban_search_map or {}
        self._douban_detail_map = douban_detail_map or {}
        self._tmdb_seasons_map = tmdb_seasons_map or {}
        self.douban_detail_calls: list[str] = []

    async def get_tmdb_seasons(self, tmdb_id: int):
        return self._tmdb_seasons_map.get(int(tmdb_id))

    async def get_tmdb_episodes(self, tmdb_id: int, season_number: int):
        return None

    async def search_media(self, query: str, source: str = "douban"):
        return list(self._douban_search_map.get(query, []))

    async def get_douban_media_info(self, subject_id: str, type_name: str = "电视剧"):
        self.douban_detail_calls.append(str(subject_id))
        return self._douban_detail_map.get(str(subject_id)) or {}

    async def get_douban_detail(self, subject_id: str):
        return self._douban_detail_map.get(str(subject_id)) or {}


class _FakeCD2:
    def __init__(self, tree: dict[str, list[dict]]):
        self._tree = tree

    async def list_files(self, path: str, force_refresh: bool = False):
        norm = path.rstrip("/") or "/"
        return list(self._tree.get(norm, []))


async def test_n01_regular_season_zero_neodb_calls():
    """N01: TMDB 与豆瓣均已正常核实的常规剧季，NeoDB 调用次数必须为 0。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    tmdb = _FakeTMDB(
        details={
            10001: {
                "id": 10001,
                "name": "常规好剧",
                "original_name": "Regular Show",
                "status": "Ended",
                "first_air_date": "2024-01-01",
                "seasons": [{"season_number": 1, "episode_count": 2, "air_date": "2024-01-01"}],
            }
        },
        seasons={
            (10001, 1): {
                "episodes": [
                    {"episode_number": 1, "name": "E1", "air_date": "2024-01-01"},
                    {"episode_number": 2, "name": "E2", "air_date": "2024-01-08"},
                ]
            }
        },
    )
    mp = _FakeMP(
        douban_search_map={"常规好剧": [{"douban_id": "9000001", "title": "常规好剧"}]},
        douban_detail_map={
            "9000001": {
                "douban_id": "9000001",
                "title": "常规好剧",
                "type": "电视剧",
                "year": "2024",
                "number_of_episodes": 2,
                "status": "已完结",
            }
        },
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"常规已核实剧季不得请求 NeoDB: {request.url}")

    nb = _CountingNeoDBClient(_handler)
    try:
        ev: dict = {}
        rid, seasons = await _resolve_show_metadata(
            show_name="常规好剧 (2024) [tmdbid=10001]",
            needed_seasons=[1],
            tmdb_id_num=10001,
            mp_client=mp,
            tmdb_client=tmdb,
            evidence_out=ev,
            neodb_client=nb,
        )
        assert rid == 10001
        assert seasons[1]["total"] == 2
        assert seasons[1]["finished"] is True
        assert seasons[1]["douban_id"] == "9000001"
        assert len(nb.fetch_calls) == 0
        assert len(nb.search_calls) == 0
        assert "neodb_lookup" not in (seasons[1].get("source_fusion") or {})
        print("  [PASS] N01 常规已核实剧季 NeoDB 零调用")
    finally:
        await nb.aclose_injected()


async def test_n02_orig_name_bridge_and_split_entries():
    """N02: 原名桥接破解跨译名与分裂条目（模拟《此味终将成追忆》tmdb=335860）。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    # 场景 A：豆瓣详情可读，通过 NeoDB 原名检索反查 38428092 并自动接通豆瓣
    def _neodb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/catalog/fetch":
            return httpx.Response(302, headers={"location": "/api/tv/season/3iBCPM3hKPP0WiOFM110MZ"})
        if path == "/api/tv/season/3iBCPM3hKPP0WiOFM110MZ":
            return httpx.Response(200, json={
                "type": "TVSeason",
                "uuid": "3iBCPM3hKPP0WiOFM110MZ",
                "url": "/tv/season/3iBCPM3hKPP0WiOFM110MZ",
                "display_title": "Aftertaste",
                "title": "Aftertaste",
                "orig_title": "",
                "year": 2026,
                "season_number": 1,
                "episode_count": 2,
                "external_resources": [{"url": "https://www.themoviedb.org/tv/335860/season/1"}],
            })
        if path == "/api/catalog/search":
            q = request.url.params.get("query", "")
            if "この味もまたいつか恋しくなる" in q:
                return httpx.Response(200, json={"data": [
                    {
                        "type": "TVSeason",
                        "uuid": "5cGNlnhBUUZD4eDHZfDpUf",
                        "url": "/tv/season/5cGNlnhBUUZD4eDHZfDpUf",
                        "display_title": "这滋味，终有一日令人惦念",
                        "title": "这滋味，终有一日令人惦念",
                        "orig_title": "この味もまたいつか恋しくなる",
                        "year": 2026,
                        "release_date": "2026-11-14",
                        "season_number": None,
                        "episode_count": 8,
                        "external_resources": [{"url": "https://movie.douban.com/subject/38428092/"}],
                    },
                    {
                        "type": "TVSeason",
                        "uuid": "3iBCPM3hKPP0WiOFM110MZ",
                        "url": "/tv/season/3iBCPM3hKPP0WiOFM110MZ",
                        "display_title": "Aftertaste",
                        "year": 2026,
                        "season_number": 1,
                        "episode_count": 2,
                        "external_resources": [{"url": "https://www.themoviedb.org/tv/335860/season/1"}],
                    },
                ]})
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    tmdb = _FakeTMDB(
        details={
            335860: {
                "id": 335860,
                "name": "此味终将成追忆",
                "original_name": "この味もまたいつか恋しくなる",
                "status": "Returning Series",
                "first_air_date": "2026-11-14",
                "seasons": [{"season_number": 1, "episode_count": 2, "air_date": "2026-11-14"}],
            }
        },
        seasons={
            (335860, 1): {
                "episodes": [
                    {"episode_number": 1, "name": "第 1 集", "air_date": "2026-11-14"},
                    {"episode_number": 2, "name": "第 2 集", "air_date": None},
                ]
            }
        },
    )
    mp_ok = _FakeMP(
        douban_search_map={},  # 中文译名豆瓣搜索未命中
        douban_detail_map={
            "38428092": {
                "douban_id": "38428092",
                "title": "这滋味，终有一日令人惦念",
                "original_title": "この味もまたいつか恋しくなる",
                "type": "电视剧",
                "year": "2026",
                "number_of_episodes": 8,
                "status": "已完结",
            }
        },
    )

    nb1 = _CountingNeoDBClient(_neodb_handler)
    try:
        ev1: dict = {}
        _, seasons1 = await _resolve_show_metadata(
            show_name="此味终将成追忆 (2026) [tmdbid=335860]",
            needed_seasons=[1],
            tmdb_id_num=335860,
            mp_client=mp_ok,
            tmdb_client=tmdb,
            evidence_out=ev1,
            neodb_client=nb1,
            local_max_by_season={1: 8},
        )
        s1 = seasons1[1]
        assert s1["total"] == 8, f"预期补齐为 8 集，实际 {s1.get('total')}"
        assert s1["douban_id"] == "38428092"
        assert "38428092" in mp_ok.douban_detail_calls
        nb_ev = s1["source_fusion"]["neodb_lookup"]
        assert nb_ev["status"] == "bridged_douban"
        assert nb_ev["adopted_basis"] == "douban_bridge"
        assert nb_ev["discovered_douban_id"] == "38428092"
        assert nb_ev["neodb_url"] == "https://neodb.social/tv/season/5cGNlnhBUUZD4eDHZfDpUf"
        assert nb1.search_calls[0] == "この味もまたいつか恋しくなる", f"原名应第一优先检索: {nb1.search_calls}"
    finally:
        await nb1.aclose_injected()

    # 场景 B：豆瓣详情受风控失败时，策略 B2 仍应结合本地 8 集由 NeoDB 补全 total=8 且不盲判完结
    reset_state_for_tests()
    mp_empty = _FakeMP(douban_search_map={}, douban_detail_map={})
    nb2 = _CountingNeoDBClient(_neodb_handler)
    try:
        ev2: dict = {}
        _, seasons2 = await _resolve_show_metadata(
            show_name="此味终将成追忆 (2026) [tmdbid=335860]",
            needed_seasons=[1],
            tmdb_id_num=335860,
            mp_client=mp_empty,
            tmdb_client=tmdb,
            evidence_out=ev2,
            neodb_client=nb2,
            local_max_by_season={1: 8},
        )
        s2 = seasons2[1]
        assert s2["total"] == 8, f"策略 B2 预期补齐为 8 集，实际 {s2.get('total')}"
        assert s2["finished"] is False, "近期新剧不可仅凭 NeoDB 盲判已完结"
        nb_ev2 = s2["source_fusion"]["neodb_lookup"]
        assert nb_ev2["status"] == "adopted"
        assert nb_ev2["adopted_basis"] == "neodb_incomplete_patch"
        assert nb_ev2["discovered_douban_id"] == "38428092"
        print("  [PASS] N02 原名桥接豆瓣 + 分裂条目残缺集数补全通过")
    finally:
        await nb2.aclose_injected()


async def test_n03_tmdb_404_snapshot_recovery_and_cautious_finish():
    """N03: TMDB 404 历史快照恢复（模拟《食贫道充电纪录片》），历史年可完结、近期新剧保持 evidence_pending。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    recent_date = (datetime.now() - timedelta(days=25)).strftime("%Y-%m-%d")
    recent_year = int(recent_date[:4])

    def _neodb_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/catalog/fetch":
            url_q = request.url.params.get("url", "")
            if url_q.endswith("/season/6"):
                return httpx.Response(302, headers={"location": "/api/tv/season/2heTJCUSIoBoCe347kIdhx"})
            return httpx.Response(404)
        if path == "/api/tv/season/2heTJCUSIoBoCe347kIdhx":
            return httpx.Response(200, json={
                "type": "TVSeason",
                "uuid": "2heTJCUSIoBoCe347kIdhx",
                "url": "/tv/season/2heTJCUSIoBoCe347kIdhx",
                "display_title": "食贫道充电纪录片 Season 6",
                "year": recent_year,
                "release_date": recent_date,
                "season_number": 6,
                "episode_count": 2,
                "external_resources": [{"url": "https://www.themoviedb.org/tv/284720/season/6"}],
            })
        if path == "/api/catalog/search":
            return httpx.Response(200, json={"data": [
                {
                    "type": "TVSeason",
                    "uuid": "0n9vU923rjiIGV8aVE8cHV",
                    "url": "/tv/season/0n9vU923rjiIGV8aVE8cHV",
                    "display_title": "食贫道充电纪录片 Season 1",
                    "year": 2023,
                    "season_number": 1,
                    "episode_count": 2,
                    "external_resources": [],
                },
                {
                    "type": "TVSeason",
                    "uuid": "2heTJCUSIoBoCe347kIdhx",
                    "url": "/tv/season/2heTJCUSIoBoCe347kIdhx",
                    "display_title": "食贫道充电纪录片 Season 6",
                    "year": recent_year,
                    "release_date": recent_date,
                    "season_number": 6,
                    "episode_count": 2,
                    "external_resources": [{"url": "https://www.themoviedb.org/tv/284720/season/6"}],
                },
            ]})
        return httpx.Response(404)

    tmdb = _FakeTMDB(details={})  # 284720 在 TMDB 已 404
    mp = _FakeMP()
    nb = _CountingNeoDBClient(_neodb_handler)
    try:
        ev: dict = {}
        _, seasons = await _resolve_show_metadata(
            show_name="食贫道充电纪录片 (2023) [tmdbid=284720]",
            needed_seasons=[1, 6],
            tmdb_id_num=284720,
            mp_client=mp,
            tmdb_client=tmdb,
            evidence_out=ev,
            neodb_client=nb,
        )
        # S1 (2023, >180 天) -> 恢复 2 集且可判完结
        assert seasons[1]["total"] == 2
        assert seasons[1]["finished"] is True
        assert seasons[1]["broadcast_evidence"]["status"] == "finished"
        assert seasons[1]["broadcast_evidence"]["source"] == "neodb_archive"
        assert seasons[1]["source_fusion"]["neodb_lookup"]["status"] == "adopted"
        assert seasons[1]["source_fusion"]["neodb_lookup"]["adopted_basis"] == "neodb_snapshot"

        # S6 (25 天前开播) -> 恢复 2 集但绝不盲判完结
        assert seasons[6]["total"] == 2
        assert seasons[6]["finished"] is False
        assert seasons[6]["broadcast_evidence"]["status"] == "evidence_pending"
        assert seasons[6]["broadcast_evidence"]["source"] == "neodb_snapshot"
        assert seasons[6]["source_fusion"]["neodb_lookup"]["status"] == "adopted"
        print("  [PASS] N03 TMDB 404 历史快照恢复与播期审慎判定通过")
    finally:
        await nb.aclose_injected()


async def test_n04_matched_no_count_douban_id_discovery():
    """N04: 无集数条目反查豆瓣 ID（模拟《归还礼物》《通灵之战 S23》）。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    def _neodb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/catalog/fetch":
            return httpx.Response(404)
        if request.url.path == "/api/catalog/search":
            q = request.url.params.get("query", "")
            if "归还礼物" in q:
                return httpx.Response(200, json={"data": [{
                    "type": "TVSeason",
                    "uuid": "5msQBClR3lpc8mLzPSnRvi",
                    "url": "/tv/season/5msQBClR3lpc8mLzPSnRvi",
                    "display_title": "Return the Gift",
                    "title": "Return the Gift",
                    "orig_title": "リターン・ザ・ギフト",
                    "localized_title": [{"lang": "zh-cn", "text": "归还礼物"}],
                    "year": 2026,
                    "season_number": None,
                    "episode_count": None,
                    "external_resources": [{"url": "https://movie.douban.com/subject/38396482/"}],
                }]})
            if "通灵之战" in q:
                return httpx.Response(200, json={"data": [{
                    "type": "TVSeason",
                    "uuid": "25dxsTiwKZINjbO0WUCLRk",
                    "url": "/tv/season/25dxsTiwKZINjbO0WUCLRk",
                    "display_title": "通灵之战 第二十三季",
                    "title": "通灵之战 第二十三季",
                    "orig_title": "Битва Экстрасенсов 23 сезон",
                    "year": 2022,
                    "season_number": 23,
                    "episode_count": None,
                    "external_resources": [{"url": "https://movie.douban.com/subject/36093423/"}],
                }]})
        return httpx.Response(200, json={"data": []})

    # 子场景 1：《归还礼物》豆瓣详情也缺集数 -> 端到端保留 matched_no_count 与豆瓣/NeoDB 外链
    cd2 = _FakeCD2({
        "/src": [{"name": "归还礼物 (2026) [tmdbid=320072]", "path": "/src/归还礼物 (2026) [tmdbid=320072]", "isDirectory": True}],
        "/src/归还礼物 (2026) [tmdbid=320072]": [{"name": "Season 1", "path": "/src/归还礼物 (2026) [tmdbid=320072]/Season 1", "isDirectory": True}],
        "/src/归还礼物 (2026) [tmdbid=320072]/Season 1": [
            {"name": "Return.the.Gift.S01E01.1080p.mkv", "path": "/src/归还礼物 (2026) [tmdbid=320072]/Season 1/Return.the.Gift.S01E01.1080p.mkv", "isDirectory": False, "size": 500_000_000},
        ],
    })
    mp_no_detail = _FakeMP()
    nb1 = _CountingNeoDBClient(_neodb_handler)
    try:
        res = await run_inspection(
            task_id="t-n04",
            source_path="/src",
            cd2_client=cd2,
            mp_client=mp_no_detail,
            tmdb_client=_FakeTMDB(),
            archive_root="/dst",
            global_source_root="/src",
            persist_metadata=False,
            neodb_client=nb1,
        )
        assert len(res.seasons) == 1
        diag = res.seasons[0]
        assert "38396482" in mp_no_detail.douban_detail_calls, "应自动回喂反查出的豆瓣 ID 尝试直读"
        nb_ev = diag.evidence["source_fusion"]["neodb_lookup"]
        assert nb_ev["status"] == "matched_no_count"
        assert nb_ev["discovered_douban_id"] == "38396482"
        assert nb_ev["neodb_url"] == "https://neodb.social/tv/season/5msQBClR3lpc8mLzPSnRvi"
    finally:
        await nb1.aclose_injected()

    # 子场景 2：《通灵之战 S23》反查出 36093423 且豆瓣详情可读 16 集 -> 直接 bridged_douban 恢复
    reset_state_for_tests()
    mp_s23 = _FakeMP(
        douban_detail_map={
            "36093423": {
                "douban_id": "36093423",
                "title": "通灵之战 第二十三季",
                "type": "电视剧",
                "year": "2022",
                "season": 23,
                "number_of_episodes": 16,
                "status": "已完结",
            }
        }
    )
    nb2 = _CountingNeoDBClient(_neodb_handler)
    try:
        ev2: dict = {}
        _, seasons2 = await _resolve_show_metadata(
            show_name="通灵之战 (2007) [tmdbid=74218]",
            needed_seasons=[23],
            tmdb_id_num=74218,
            mp_client=mp_s23,
            tmdb_client=_FakeTMDB(),
            evidence_out=ev2,
            neodb_client=nb2,
        )
        assert seasons2[23]["total"] == 16
        assert seasons2[23]["douban_id"] == "36093423"
        assert seasons2[23]["source_fusion"]["neodb_lookup"]["status"] == "bridged_douban"
        print("  [PASS] N04 无集数条目反查豆瓣 ID 回读与留痕通过")
    finally:
        await nb2.aclose_injected()


async def test_n05_split_conflict_guard_and_anti_mismatch():
    """N05: 短剧/动态漫 >=1.5x 口径冲突保护（30 vs 97）+ 不同 TMDB ID 串剧 100% 拒绝。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    def _neodb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/catalog/fetch":
            return httpx.Response(404)
        if request.url.path == "/api/catalog/search":
            q = request.url.params.get("query", "")
            if "师尊明明无敌为何怂如蝼蚁" in q:
                return httpx.Response(200, json={"data": [{
                    "type": "TVSeason",
                    "uuid": "55XIQD3fKVu5YDVJUefYem",
                    "url": "/tv/season/55XIQD3fKVu5YDVJUefYem",
                    "display_title": "师尊明明无敌为何怂如蝼蚁",
                    "year": 2026,
                    "season_number": None,
                    "episode_count": 97,
                    "external_resources": [{"url": "https://movie.douban.com/subject/38564255/"}],
                }]})
            if "将夜" in q:
                # 仅返回绑定另一 TMDB 83612（2018 真人版）的同名剧，必须被 100% 拒绝
                return httpx.Response(200, json={"data": [{
                    "type": "TVSeason",
                    "uuid": "5qIRveTY92azG4NIo9ivM7",
                    "url": "/tv/season/5qIRveTY92azG4NIo9ivM7",
                    "display_title": "将夜 第一季",
                    "year": 2018,
                    "season_number": 1,
                    "episode_count": 60,
                    "external_resources": [
                        {"url": "https://www.themoviedb.org/tv/83612/season/1"},
                        {"url": "https://movie.douban.com/subject/26848645/"},
                    ],
                }]})
        return httpx.Response(200, json={"data": []})

    # 1. 口径冲突保护：TMDB 30 集（无日期 evidence_pending），NeoDB 97 集，本地未超 30 集 -> 绝不覆写为 97
    tmdb_30 = _FakeTMDB(
        details={
            334195: {
                "id": 334195,
                "name": "师尊明明无敌为何怂如蝼蚁",
                "original_name": "师尊明明无敌为何怂如蝼蚁",
                "status": "Returning Series",
                "seasons": [{"season_number": 1, "episode_count": 30, "air_date": None}],
            }
        },
        seasons={
            (334195, 1): {
                "episodes": [{"episode_number": i, "name": f"第 {i} 集", "air_date": None} for i in range(1, 31)]
            }
        },
    )
    nb1 = _CountingNeoDBClient(_neodb_handler)
    try:
        ev1: dict = {}
        _, seasons1 = await _resolve_show_metadata(
            show_name="师尊明明无敌为何怂如蝼蚁 [tmdbid=334195]",
            needed_seasons=[1],
            tmdb_id_num=334195,
            mp_client=_FakeMP(),
            tmdb_client=tmdb_30,
            evidence_out=ev1,
            neodb_client=nb1,
            local_max_by_season={1: 30},
        )
        assert seasons1[1]["total"] == 30, f"不得将 30 集覆写为 97 集，实际 {seasons1[1]['total']}"
        nb_ev1 = seasons1[1]["source_fusion"]["neodb_lookup"]
        assert nb_ev1["status"] == "reference_only"
        assert nb_ev1["adopted_basis"] == "none"
        assert nb_ev1["episode_count"] == 97
        assert nb_ev1["discovered_douban_id"] == "38564255"
    finally:
        await nb1.aclose_injected()

    # 2. 绑定不同 TMDB ID 串剧 100% 拒绝
    reset_state_for_tests()
    tmdb_jy = _FakeTMDB(
        details={
            282136: {
                "id": 282136,
                "name": "将夜",
                "original_name": "将夜",
                "status": "Ended",
                "first_air_date": "2026-04-23",
                "seasons": [{"season_number": 1, "episode_count": 20, "air_date": "2026-04-23"}],
            }
        },
        seasons={
            (282136, 1): {
                "episodes": [
                    *[{"episode_number": i, "name": f"第 {i} 集", "air_date": "2026-04-23"} for i in range(1, 20)],
                    {"episode_number": 20, "name": "第 20 集", "air_date": None},
                ]
            }
        },
    )
    nb2 = _CountingNeoDBClient(_neodb_handler)
    try:
        ev2: dict = {}
        _, seasons2 = await _resolve_show_metadata(
            show_name="将夜 (2026) [tmdbid=282136]",
            needed_seasons=[1],
            tmdb_id_num=282136,
            mp_client=_FakeMP(),
            tmdb_client=tmdb_jy,
            evidence_out=ev2,
            neodb_client=nb2,
        )
        assert seasons2[1]["total"] == 20
        assert seasons2[1]["source_fusion"]["neodb_lookup"]["status"] == "not_found"
        assert any("绑定另一 TMDB 作品" in a.get("reason", "") for a in seasons2[1]["source_fusion"]["neodb_lookup"]["attempts"])
        print("  [PASS] N05 >=1.5x 口径冲突保护与异 TMDB 串剧拦截通过")
    finally:
        await nb2.aclose_injected()


async def test_n06_202_timeout_429_and_url_query_isolation():
    """N06: 202 异步抓取秒级跳过、URL 搜索词拦截、429 冷却退避、超时/断连优雅降级。"""
    reset_state_for_tests()
    douban_gateway.reset_state_for_tests()

    # 1. fetch 202 立即跳过 & search 禁止 URL 形式关键词
    hit_count = {"fetch": 0, "search": 0}

    def _handler_202(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/catalog/fetch":
            hit_count["fetch"] += 1
            return httpx.Response(202, json={"message": "Fetching"})
        if request.url.path == "/api/catalog/search":
            hit_count["search"] += 1
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    nb = _CountingNeoDBClient(_handler_202)
    try:
        item, st, reason = await nb.fetch_by_external_url("https://www.themoviedb.org/tv/999999/season/1")
        assert item is None and st == "skipped_async" and "202" in reason
        assert hit_count["fetch"] == 1

        items_url, st_url, _ = await nb.search_tv("https://www.themoviedb.org/tv/336498")
        assert items_url == [] and st_url == "skipped"
        assert hit_count["search"] == 0, "URL 形式查询不应发出网络请求"
    finally:
        await nb.aclose_injected()

    # 2. 429 冷却退避：首次 429 后冷却期内不发外网请求
    reset_state_for_tests()
    rl_calls = {"n": 0}

    def _handler_429(request: httpx.Request) -> httpx.Response:
        rl_calls["n"] += 1
        return httpx.Response(429, json={"message": "Too Many Requests"})

    nb_rl = _CountingNeoDBClient(_handler_429, rate_limit_cooldown_seconds=60.0)
    try:
        _, st1, _ = await nb_rl.search_tv("南洋识骨")
        assert st1 == "failed" and rl_calls["n"] == 1
        assert nb_rl.is_rate_limited() is True
        _, st2, reason2 = await nb_rl.search_tv("另一部剧")
        assert st2 == "failed" and "冷却" in reason2
        assert rl_calls["n"] == 1, "冷却期内不得再次访问上游"
    finally:
        await nb_rl.aclose_injected()

    # 3. 超时/断连故障隔离：不设 ev["fetch_failed"]，不中断初检，同时校验 auto_recalibrate_season 兜底
    reset_state_for_tests()

    def _handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    nb_to = _CountingNeoDBClient(_handler_timeout)
    try:
        ev: dict = {}
        _, seasons = await _resolve_show_metadata(
            show_name="南洋识骨 (2026) [tmdbid=336498]",
            needed_seasons=[1],
            tmdb_id_num=336498,
            mp_client=_FakeMP(),
            tmdb_client=_FakeTMDB(),
            evidence_out=ev,
            neodb_client=nb_to,
        )
        assert not ev.get("fetch_failed"), "NeoDB 超时绝不能污染主流程 fetch_failed 标志"
        assert ev["neodb_lookups"][1]["status"] == "failed"
        assert 1 not in seasons
    finally:
        await nb_to.aclose_injected()

    # 4. auto_recalibrate_season NeoDB 兜底验证
    reset_state_for_tests()

    def _handler_recalib(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/catalog/search":
            return httpx.Response(200, json={"data": [{
                "type": "TVSeason",
                "uuid": "recalib-uuid-01",
                "url": "/tv/season/recalib-uuid-01",
                "display_title": "绝版纪录片",
                "year": 2022,
                "season_number": 1,
                "episode_count": 6,
                "external_resources": [],
            }]})
        return httpx.Response(404)

    nb_rc = _CountingNeoDBClient(_handler_recalib)
    try:
        tot, fin, tid, src = await auto_recalibrate_season(
            show_name="绝版纪录片 (2022)",
            season_num=1,
            recognized=[1, 2, 3, 4, 5, 6],
            current_total=None,
            current_tmdb_id=None,
            tmdb_client=None,
            mp_client=None,
            neodb_client=nb_rc,
        )
        assert tot == 6 and fin is True and tid is None and "NeoDB" in (src or "")
    finally:
        await nb_rc.aclose_injected()

    # 5. 外链提取辅助单测
    ext = extract_external_ids({
        "external_resources": [
            {"url": "https://www.themoviedb.org/tv/284720/season/6"},
            {"url": "https://movie.douban.com/subject/38428092/"},
        ]
    })
    assert ext == {"tmdb_id": "284720", "tmdb_season": 6, "douban_id": "38428092"}
    print("  [PASS] N06 202跳过/URL拦截/429冷却/超时隔离与自愈校准通过")


async def main():
    print("=== 运行 NeoDB 元数据桥接与兜底离线回归 (N01-N06) ===")
    try:
        await test_n01_regular_season_zero_neodb_calls()
        await test_n02_orig_name_bridge_and_split_entries()
        await test_n03_tmdb_404_snapshot_recovery_and_cautious_finish()
        await test_n04_matched_no_count_douban_id_discovery()
        await test_n05_split_conflict_guard_and_anti_mismatch()
        await test_n06_202_timeout_429_and_url_query_isolation()
        print("ALL N01-N06 TESTS PASSED!")
    finally:
        shutil.rmtree(_ISOLATED_TMP, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
