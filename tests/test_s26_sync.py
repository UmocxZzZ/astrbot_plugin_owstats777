"""Offline tests for the S26 sync. No real player credentials or upstream calls."""
import asyncio
from contextlib import ExitStack
from datetime import date
import importlib.util
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Overstats"))
os.environ["OVERSTATS_ENABLE_DATABASE_WRITE"] = "false"
os.environ["OVERSTATS_PRELOAD_IMAGES"] = "0"

from src import server
from src.client import apiclient
from src.constants import ranks
from src.constants.rank_queues import rank_card_track, standard_card_role
from src.modules import season_config
from src.modules.dashen_match import enhanced_render, render as match_render
from src.modules.dashen_match.requests import (
    DashenMatchQuery, DashenMatchRequests, resolve_match_filters, _matches_filters,
)
from src.modules.dashen_summary import engine as summary_engine
from src.modules.dashen_summary.runtime import season_conclusion as summary
from src.modules.dashen_profile import engine as profile, render as profile_render
from src.modules.dashen_map_treemap import service as maps
from src.modules.dashen_rank_history import render as history
from src.modules.dashen_rank_history.service import DashenRankHistoryModule
from src.modules.errors import ModuleError
from src.modules.patch_notes.service import PatchNotesModule
from src.modules.query_tool import service as config
from src.modules.query_tool.requests import QueryToolRequests


def setUpModule():
    global stack
    stack = ExitStack()
    for name in ("httpx.Client.request", "httpx.AsyncClient.request"):
        stack.enter_context(patch(name, side_effect=AssertionError("external requests forbidden")))
    folder = stack.enter_context(TemporaryDirectory())
    db_path = Path(folder) / "stats.sqlite3"
    db_path.touch()
    stack.enter_context(patch.object(enhanced_render.MATCH_STATS_DB, "db_path", db_path))


def tearDownModule():
    stack.close()


def _load_plugin():
    # The bot's decorator and dashboard are not dependencies of the embedded test server.
    api = SimpleNamespace(AstrBotConfig=dict, logger=logging.getLogger("test"))
    event = SimpleNamespace(filter=SimpleNamespace(command=lambda _: lambda fn: fn),
                            AstrMessageEvent=object, MessageEventResult=object)
    star = SimpleNamespace(Star=object, StarTools=object, Context=object)
    quart = SimpleNamespace(jsonify=None, request=None)
    spec = importlib.util.spec_from_file_location("ow_test_main", ROOT / "main.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"astrbot.api": api, "astrbot.api.star": star,
                                  "astrbot.api.event": event, "quart": quart}):
        spec.loader.exec_module(module)
    return module


plugin = _load_plugin()


class ConfigTests(unittest.TestCase):
    def test_api_diagnostics_omit_private_context(self):
        client = object.__new__(apiclient.SafeClient)
        route = SimpleNamespace(label="direct")
        url = "https://example.org/query?token=fixture-token"
        with self.assertLogs("overstats", level="WARNING") as log:
            client._log_route_error("GET", url, route, TimeoutError(url), 20, 1, False, "normal", "fixture-name")
            client._log_request_success(1, "GET", url, route, SimpleNamespace(status_code=503),
                                        20, 1, "normal", "fixture-name")
        rendered = " ".join(log.output)
        self.assertNotIn("fixture-", rendered)
        self.assertIn("/query", rendered)
        self.assertIn("TimeoutError", rendered)
        self.assertIn("503", rendered)

    def test_embedded_catalog_and_emerald(self):
        data = config.load_query_tool()
        self.assertEqual(season_config.get_dashen_current_season(data), 26)
        self.assertEqual(str(season_config.get_dashen_season_rollover_at(data).date()), "2026-12-09")
        self.assertIn("哈德逊", [row["name"] for row in data["heroList"]])
        for offset in range(5):
            for code in (445 + offset, 895 + offset):
                self.assertEqual(ranks.raw_rank_score_parts(code), (8, 5 - offset))
                self.assertEqual(ranks.get_rank_sub_tier({"rankScore": code}), 5 - offset)
                self.assertEqual(ranks.rank_info_score_to_strength({"rankScore": code}), 2500 + 100 * offset)
                self.assertEqual(ranks.normalize_raw_rank_bucket(code), 8)
                self.assertEqual(match_render._rank_label({"rankScore": code}, mode="normal"), f"翡翠{5-offset}")
        self.assertEqual(ranks.raw_rank_score_to_strength(495), 3000)
        self.assertFalse(summary._is_rank_distribution_snapshot_compatible({"version": 3}))
        self.assertEqual(summary.QUICK_DIST_SNAPSHOT_VERSION, 4)

    def test_startup_local_then_partial_refresh_and_offline_fallback(self):
        with TemporaryDirectory() as folder, patch.object(config, "_CONFIG_CACHE", None):
            base, runtime = Path(folder) / "query_tool.json", Path(folder) / "runtime.json"
            base.write_text(json.dumps({"heroConfig": {"static": 1}, "seasonList": {"26": {"desc": "test"}},
                                        "mapList": [{"guid": "1"}], "heroList": [{"heroGuid": "2"}]}))
            before = base.read_bytes()
            runtime.write_text(json.dumps({"heroConfig": {}, "mapList": [{"guid": "3"}]}))
            with patch.object(config, "QUERY_TOOL_PATH", base), patch.object(config, "QUERY_TOOL_RUNTIME_PATH", runtime):
                fetch = AsyncMock(return_value={"mapList": [], "heroConfig": {"bad": True}, "noticeMessage": "维护",
                                                "heroList": [{"heroGuid": "5"}], "AIEvaluateConfig": [{"seasonIdList": [27]}]})
                module = config.QueryToolModule(SimpleNamespace(fetch_remote_query_tool=fetch))
                local = module.load()
                fetch.assert_not_called()
                self.assertEqual(local["heroConfig"], {"static": 1})
                result = module.refresh()
                self.assertEqual(season_config.get_dashen_current_season(), 27)
                self.assertEqual({r["guid"] for r in result["mapList"]}, {"1", "3"})
                self.assertEqual({r["heroGuid"] for r in result["heroList"]}, {"2", "5"})
                self.assertEqual(result["heroConfig"], {"static": 1})
                self.assertNotIn("seasonList", json.loads(runtime.read_bytes()))
                self.assertNotIn("noticeMessage", json.loads(runtime.read_bytes()))
                self.assertEqual(json.loads(runtime.read_bytes())["heroList"], [{"heroGuid": "5"}])
                cached = runtime.read_bytes()
                fetch.return_value = {}
                self.assertEqual(module.refresh(), result)
                self.assertEqual(cached, runtime.read_bytes())
                self.assertEqual(base.read_bytes(), before)
                self.assertEqual(config.read_query_tool(), result)

    def test_optional_titles_database(self):
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "titles.sqlite3"
            db_path.touch()
            db = type(enhanced_render.MATCH_STATS_DB)(db_path)
            with patch.object(db, "_warn_once") as warn:
                self.assertEqual(db.get_group_titles("1"), [])
                warn.assert_not_called()
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE group_title (bnet_id, battletag, battlenum, title, color, created_at)")
                conn.execute("INSERT INTO group_title VALUES ('1','测试','2','称号',NULL,123)")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(db.get_group_titles("1")[0]["title"], "称号")

    def test_late_asset_manifest(self):
        with TemporaryDirectory() as folder, patch.object(match_render, "_ASSET_MANIFEST_CACHE", None):
            path = Path(folder) / "assets_manifest.json"
            with patch.object(config, "QUERY_TOOL_ASSET_MANIFEST_PATH", path), patch.object(match_render, "ASSET_MANIFEST_PATH", path):
                self.assertEqual(match_render._asset_manifest(), {})
                config._write_asset_manifest({"sample": {"category": "maps"}})
                self.assertEqual(match_render._asset_manifest()["sample"]["category"], "maps")

    def test_summary_lookup_tracks_background_refresh(self):
        with patch.object(config, "_CONFIG_CACHE", {}), patch.object(summary, "_catalog_cache", None):
            self.assertEqual(summary._hero_name("123"), "Unknown Hero")
            self.assertEqual(summary._map_name("456"), "Unknown Map")
            config._CONFIG_CACHE = {
                "heroList": [{"name": "样例英雄", "heroGuid": "123", "id": 89, "roleGuid": "972777519512029265"}],
                "mapList": [{"guid": "456", "name": "样例地图"}],
            }
            self.assertEqual(summary._hero_name("89"), "样例英雄")
            self.assertEqual(summary._map_name("456"), "样例地图")
            self.assertEqual(summary._role_label("123"), "Support")
            self.assertIs(summary._catalog(), summary._catalog())

    def test_roles(self):
        row = {"roleGuid": "972777519512029265", "lastRankInfo": {"rankScore": 445}}
        self.assertEqual(standard_card_role(row), "healer")
        self.assertEqual(standard_card_role(dict(row, queueGuid="445856363109679913")), "open")
        self.assertEqual(rank_card_track(row, "stadium"), ("stadium", "healer"))
        self.assertEqual(rank_card_track(dict(row, gameMode="SportOpen"), "stadium")[0], None)
        self.assertEqual(DashenRankHistoryModule()._serialize_roles([row])[0]["queue_key"], "preset:healer")
        self.assertTrue(any(e.role_type == "healer" and e.score == 445 for e in profile.build_role_panel_entries([row], [])))

    def test_tank_grade_and_stadium(self):
        for info in ({"rankScore": 295}, {"rankScore": 2000}, {"rankName": "Gold", "rankSubTier": 5}):
            self.assertEqual(match_render._rank_label(info, mode="fight"), "斗士5")
            self.assertEqual(match_render._rank_badge_asset_path(info, mode="fight").name, "c3.png")
            current = DashenRankHistoryModule()._serialize_roles(
                [{"roleType": "tank", "lastRankInfo": info}], scope="stadium")[0]["current"]
            self.assertEqual((current["rank_level"], current["rank_sub_tier"]), (3, 5))
        self.assertEqual(ranks.stadium_rank_info({"rankScore": 445}), (0, "未定级"))
        me = dict(name="A", roleType="tank", heroDamage=18000, death=1, finalHit=15, resistDamage=10000)
        other = dict(name="B", roleType="tank", heroDamage=5000, death=9, finalHit=2, resistDamage=2000)
        detail = {"teammateList": [me], "enemyList": [other], "gameTimeSec": 600}
        self.assertEqual(summary._match_annotation({}, detail, me), "S")
        self.assertEqual(summary._match_annotation({}, dict(detail, gameTimeSec=60), me), "")
        self.assertEqual(summary._match_annotation({"gameMode": "SportFight"}, detail,
                         dict(me, rankInfo={"rankName": "Gold", "rankSubTier": 2})), "斗士2")
        self.assertEqual(summary._match_annotation({"gameMode": "SportFight"}, detail,
                         dict(me, rankInfo={"rankName": "None", "rankSubTier": 0})), "未定级")

    def test_profile_auto_and_explicit(self):
        quick = {"matchList": [{"beginTs": 500, "gameMode": "QuickFight"}, {"beginTs": 1}],
                 "presetsSummaryData": {"matchSum": 3}}
        comp = {"recentMatchList": [{"beginTs": 2, "gameMode": "SportOpen"}],
                "openSummaryData": {"matchSum": 4}, "presetsSummaryData": {"matchSum": 7}}
        mode, panel = profile._select_profile_mode(quick, comp, "auto")
        self.assertFalse(mode)
        self.assertNotIn("presetsSummaryData", panel)
        self.assertIn("presetsSummaryData", comp)
        self.assertTrue(profile._select_profile_mode(quick, comp, "quick")[0])
        self.assertFalse(profile._select_profile_mode(quick, {}, "competitive")[0])
        self.assertEqual(server._coerce_profile_render_mode({}), "auto")

    def test_render_cards_and_missing_data(self):
        self.assertEqual(match_render._fmt_num(0), "0")
        self.assertEqual(match_render._fmt_num(None), "—")
        player = {"name": "测试#1", "roleType": "tank", "kill": 0, "finalBlows": 3, "rankInfo": {"rankScore": 445}}
        match = {"matchId": "one", "beginTs": 1760000000000, "gameMode": "sport", "matchRet": 1,
                 "teammateList": [player], "enemyList": [dict(player, name="对手#2")]}
        prompt = enhanced_render.generate_match_summary_text(match, "测试#1")
        self.assertIn("0 | 未知 | 未知 | 3", prompt)
        self.assertEqual(enhanced_render._match_stat(dict(player, finalHit=0), "finalHit"), 0)
        context = profile.ProfileRenderContext(
            {}, {}, {}, "测试#1", "测试", "1", "", 1, 60, 26, False, None, {}, (), "", (), (), (match,), (), (),
        )
        with patch.object(profile_render, "build_random_map_background", return_value=None):
            for image in (profile_render.render_profile_summary(context), match_render.render_match_list([match]),
                          match_render.render_match_detail(match, query_full_id="测试#1")):
                Image.open(BytesIO(image.content)).verify()

    def test_render_ai_reports(self):
        match = {"matchRet": 2, "teammateList": [{"name": "甲#1"}], "enemyList": [{"name": "乙#2"}]}
        self.assertIn("结果：失败", enhanced_render.generate_match_summary_text(match, "甲#1"))
        report = {"player_id": "甲#1", "score": "B", "verdict": "无功无过",
                  "attribute_scores": enhanced_render.calculate_match_scores(match),
                  "carry_index_data": enhanced_render.build_carry_index_data(match)}
        for render in (enhanced_render.render_analysis_report, enhanced_render.render_court_report):
            with self.subTest(renderer=render.__name__):
                image = render(report, match_result="失败", map_name="国王大道", footer_source="AstrBot LLM")
                Image.open(BytesIO(image.content)).verify()


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_fetch(self):
        client = QueryToolRequests()
        async def fetch(_client, url, key):
            if key == "heroList":
                return [{"heroGuid": "1"}]
            raise TimeoutError
        client._fetch_json = fetch
        with patch("httpx.AsyncClient"):
            self.assertEqual(await client.fetch_remote_query_tool(), {"heroList": [{"heroGuid": "1"}]})

    async def test_recent_matches_keep_mode(self):
        async def page(token, game_mode, page=1, season=None):
            return {"data": {"matchList": [{"matchId": f"{game_mode}{page}"}]}}
        api = SimpleNamespace(query_count_info=page, query_match_list=page)
        result = await DashenMatchRequests(api).list_recent_matches(
            DashenMatchQuery(customer_token="test", include_previous_season=False, include_fight=False))
        self.assertEqual({r["matchId"]: r["gameMode"] for r in result},
                         {f"{mode}{i}": mode for mode in ("sport", "leisure") for i in (1, 2)})

    async def test_search_filters_and_repeat_page(self):
        catalog = config.load_query_tool()
        ana = next(row for row in catalog["heroList"] if row["name"] == "安娜")
        match = {"heroGuid": ana["heroGuid"], "mapGuid": catalog["mapList"][0]["guid"],
                 "gameMode": "sport", "matchId": "a", "beginTs": 10, "cure": 10}
        self.assertTrue(_matches_filters(match, resolve_match_filters({"search": "安娜 支援"})))
        self.assertTrue(resolve_match_filters({"hero": "Hudson"})["_hero_ids"])
        self.assertTrue(resolve_match_filters({"search": "推车"})["_map_mode_ids"])
        data = [match, dict(match, matchId="b", cure=20), dict(match, matchId="c", cure=None)]
        api = SimpleNamespace(query_match_list=AsyncMock(return_value={"code": 0, "data": {"matchList": data}}))
        query = DashenMatchQuery(customer_token="test", include_previous_season=False,
                                 filters={"mode": "竞技", "sort": "治疗", "hero": "安娜"})
        results = await asyncio.wait_for(DashenMatchRequests(api).list_recent_matches(query), timeout=2)
        self.assertEqual([r["matchId"] for r in results], ["b", "a", "c"])
        self.assertEqual(api.query_match_list.await_count, 2)
        with self.assertRaises(ModuleError):
            resolve_match_filters({"hero": "不存在的英雄"})

    async def test_banner_download_and_retry(self):
        image = BytesIO()
        Image.new("RGB", (60, 40)).save(image, format="PNG")
        html = '<a><h2>Overwatch Season 6</h2><blz-image src="https://example.org/test.png" timestamp="2026"></a>'
        get = AsyncMock(side_effect=[SimpleNamespace(text=html, raise_for_status=Mock()),
                                     SimpleNamespace(content=image.getvalue(), raise_for_status=Mock())])
        with TemporaryDirectory() as folder, patch.object(history, "QUERY_TOOL_ASSET_DIR", Path(folder)), \
                patch.object(history, "_banner_checked_at", {}), patch("httpx.AsyncClient") as client:
            client.return_value.__aenter__.return_value.get = get
            await history.ensure_season_banners([{"season": 26}, {"season": 25}])
            await history.ensure_season_banners([{"season": 26}, {"season": 25}])
            self.assertEqual(get.await_count, 2)
            self.assertTrue(history._find_season_banner_path(26).is_file())

    async def test_map_and_season_paging(self):
        match = {"matchId": "id", "matchRet": 1, "beginTs": 10, "heroGuid": "no-art", "mapName": "样例"}
        async def page(token, game_mode, page, season):
            self.assertIsNone(season)
            return {"code": 0, "data": {"matchList": [match] if page == 1 else []}}
        api = SimpleNamespace(query_match_list=AsyncMock(side_effect=page),
                              fight_query_match_list=AsyncMock(side_effect=page))
        with patch.object(summary_engine, "dashen_api_client", api), patch.object(summary_engine, "_WEATHER_MATCH_CACHE", {}), \
                patch.object(maps, "_resolve_player", AsyncMock(return_value={"customer_token": "test", "full_id": "甲#1", "bnet_id": "1"})):
            core = server.OverstatsCoreService()
            result = await core.handle_dashen_map_treemap({"bnet_id": "甲#1"})
            count = api.query_match_list.await_count
            self.assertEqual(result["match_count"], 1)
            self.assertEqual(result["maps"][0]["win_rate"], 100)
            self.assertEqual(result["season"], 26)
            image = await core.handle_dashen_map_treemap({"bnet_id": "甲#1"}, render=True)
            Image.open(BytesIO(image)).verify()
            self.assertEqual(count, api.query_match_list.await_count)

    async def test_patch_reader(self):
        candidate = {"source": "cn", "source_name": "国服", "title": "英雄更新", "date": date(2026, 12, 9),
                     "url": "https://example.org/patch", "sections": [
                         {"title": "英雄更新", "intro": ["调整说明"], "hero_updates": [
                             {"name": "安娜", "bullets": ["伤害从 10 提高至 20。"]}]}]}
        with TemporaryDirectory() as folder:
            module = PatchNotesModule(cache_root=folder)
            module.requests.scan_sources = AsyncMock(return_value=({"latest": candidate}, {}))
            module.requests.cache_images = AsyncMock(return_value={})
            with patch.object(server, "patch_notes_module", module):
                core = server.OverstatsCoreService()
                data = await core.handle_patch_notes_replies({})
                self.assertEqual(data["reader"]["view"], "overview")
                snapshot_id = data["reader"]["patch_id"]
                self.assertEqual(data["reader"]["detail_request"]["patch_id"], snapshot_id)
                self.assertTrue(module._snapshot_path(snapshot_id).exists())
                module._latest.clear()
                image = await core.handle_patch_notes_image({"hero": "安娜", "view": "detail", "patch_id": snapshot_id})
                Image.open(BytesIO(image)).verify()
                module.requests.scan_sources.assert_awaited_once()
                with self.assertRaises(ModuleError):
                    await core.handle_patch_notes({"patch_id": "../bad"})
                with self.assertRaises(ModuleError):
                    await core.handle_patch_notes({"page": 0})
                with self.assertRaises(ModuleError):
                    await core.handle_patch_notes({"hero": "没有这个英雄"})


class HttpTests(unittest.TestCase):
    def test_http_startup_while_refresh_pending_and_routing(self):
        from http.client import HTTPConnection
        import threading
        from config.loader import APIConfig

        entered, release, ended = threading.Event(), threading.Event(), threading.Event()
        def blocked_refresh(*, stop):
            entered.set()
            release.wait(timeout=5)
            ended.set()
            return {}

        def call(method, path, payload=None):
            conn = HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
            try:
                conn.request(method, path, json.dumps(payload).encode() if payload else None,
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                body = response.read()
                self.assertEqual(response.status, 200, body[:200])
                return body
            finally:
                conn.close()

        module = server.dashen_match_module
        fake_entries = [{"matchId": "my-match", "gameMode": "sport", "matchRet": 1}]
        search_result = SimpleNamespace(customer_token="only-a-fixture", full_id="测试#1", bnet_id="1", query="测试#1")
        with ExitStack() as mock:
            refresh = mock.enter_context(patch.object(config.query_tool_module, "refresh", side_effect=blocked_refresh))
            mock.enter_context(patch.object(server.OWHeroLeaderboardSyncService, "start", AsyncMock()))
            mock.enter_context(patch.object(module.search_module, "search", AsyncMock(return_value=SimpleNamespace(result=search_result))))
            listed = mock.enter_context(patch.object(module.requests, "list_recent_matches", AsyncMock(return_value=fake_entries)))
            mock.enter_context(patch.object(module, "_fetch_player_risk_status", AsyncMock(return_value=None)))
            mock.enter_context(patch.object(module, "_fetch_cached_player_card", AsyncMock(return_value={})))
            mock.enter_context(patch.object(module, "_hydrate_match_detail_risk_statuses", AsyncMock(return_value={})))
            got = mock.enter_context(patch.object(module.requests.api_client, "query_match_info",
                                      AsyncMock(return_value={"data": {"matchRet": 1}})))
            mock.enter_context(patch.object(maps, "query_map_treemap", AsyncMock(return_value=b"map-image")))
            mock.enter_context(patch.object(server.patch_notes_module, "query_patch_notes", AsyncMock(
                return_value=SimpleNamespace(to_dict=lambda: {"ok": True}, image=SimpleNamespace(content=b"image"),
                                             reader={"page": 1, "page_count": 1, "view": "overview"}))))
            httpd = server.create_server(APIConfig("127.0.0.1", 0, False, False, 2))
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                self.assertTrue(json.loads(call("GET", "/healthz"))["ok"])
                self.assertFalse(ended.is_set(), "health check must not wait for the remote config")
                self.assertEqual(call("POST", "/api/v2/dashen-map-treemap/image", {"bnet_id": "测试#1"}), b"map-image")
                self.assertEqual(len(json.loads(call("POST", "/api/v2/patch-notes/replies", {"view": "overview"}))["replies"]), 2)
                args = {"bnet_id": "测试#1", "mode": "竞技", "hero": "安娜"}
                data = json.loads(call("POST", "/api/v2/dashen-match/replies", args))
                self.assertEqual(data["replies"][0]["data"]["match_entries"][0]["matchId"], "my-match")
                self.assertEqual(listed.await_args.args[0].filters, {"mode": "竞技", "hero": "安娜"})
                selector = {"bnet_id": "测试#1", "match_id": "my-match", "match_mode": "sport"}
                for route in ("detail", "detail/replies"):
                    result = json.loads(call("POST", "/api/v2/dashen-match/" + route, selector))
                    self.assertEqual(result["match_id"], "my-match")
                self.assertEqual(got.await_count, 2)
                self.assertEqual(listed.await_count, 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                release.set()
                worker.join(timeout=2)
            self.assertTrue(refresh.call_args.kwargs["stop"].is_set())
            self.assertTrue(ended.wait(timeout=2))


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = object.__new__(plugin.OWStatsPlugin)
        self.bot._query_contexts = {}
        self.bot.get_kv_data = AsyncMock(return_value="绑定#2")
        self.bot._call_astrbot_llm = AsyncMock(return_value='{"score":"A","player_id":"错误","attribute_scores":{}}')
        self.bot._save_temp_image = AsyncMock(return_value="test.png")
        self.bot._check_ai_cooldown = AsyncMock(return_value=(True, 0))
        self.bot._set_ai_cooldown = AsyncMock()
        self.bot._call_overstats_image = AsyncMock(return_value=b"png")
        self.bot._call_overstats = AsyncMock(return_value={"ok": True, "replies": [
            {"type": "meta", "data": {"match_entries": [{"matchId": "abc", "gameMode": "sport"}]}},
            {"type": "text", "data": "列表"},
        ]})
        self.event = SimpleNamespace(get_platform_name=lambda: "test", get_sender_id=lambda: "1",
                                     unified_msg_origin="group1", should_call_llm=Mock(),
                                     plain_result=str, image_result=str)

    async def send(self, message):
        self.event.message_str = "/ow " + message
        return [reply async for reply in self.bot.ow_dispatch(self.event, *message.split()[:4])]

    async def test_list_detail_and_ai_share_match(self):
        self.assertEqual(await self.send("战绩 玩家#1 竞技 安娜 治疗最高"), ["列表"])
        self.bot._call_overstats.assert_awaited_with("/api/v2/dashen-match/replies", {
            "bnet_id": "玩家#1", "mode": "竞技", "search": "安娜", "sort": "治疗"})
        selector = {"bnet_id": "玩家#1", "match_id": "abc", "match_mode": "sport"}
        await self.send("详情 1")
        self.bot._call_overstats.assert_awaited_with("/api/v2/dashen-match/detail/replies",
                                                    {**selector, "show_all_heroes": True})
        self.assertIn("只有 1 场", (await self.send("详情 2"))[0])
        self.bot._call_astrbot_llm.assert_not_called()
        self.bot._call_overstats.return_value = {"ok": True, "match_kind": "normal", "resolved": None,
            "detail": {"teammateList": [{"name": "玩家#1"}], "enemyList": [{"name": "B#2"}], "matchRet": 0}}
        for command, renderer in (("详情 1 锐评", "render_analysis_report"), ("开庭 1", "render_court_report")):
            with patch.object(enhanced_render, renderer, return_value=SimpleNamespace(content=b"png")) as render:
                replies = await self.send(command)
                self.assertEqual(replies[-1], "test.png", replies)
                self.bot._call_overstats.assert_awaited_with("/api/v2/dashen-match/detail", selector)
                self.assertEqual(render.call_args.args[0]["player_id"], "玩家#1")
                self.assertEqual(render.call_args.kwargs["match_result"], "平局")
                self.assertIn("teamwork", render.call_args.args[0]["attribute_scores"])
        self.assertEqual(self.bot._call_astrbot_llm.await_count, 2)

    async def test_isolation_and_expiry(self):
        await self.send("战绩 其他#1 安娜")
        event = self.event
        event.unified_msg_origin = "group2"
        self.assertEqual(await self.bot._match_selector(event, "", 0), {"bnet_id": "绑定#2", "index": 0})
        event.unified_msg_origin = "group1"
        event.get_sender_id = lambda: "2"
        self.assertNotIn("match_id", await self.bot._match_selector(event, "", 0))
        event.get_sender_id = lambda: "1"
        with patch.object(plugin.time, "monotonic", return_value=10**12):
            self.assertNotIn("match_id", await self.bot._match_selector(event, "", 0))

    async def test_names_list_limit_and_unbind(self):
        self.assertEqual(plugin._parse_match_args(["安娜"]), ("", {"search": "安娜"}))
        self.assertEqual(plugin._parse_match_args(["玩家:安娜"]), ("安娜", {}))
        self.assertEqual(plugin._parse_match_args(["玩家无歧义123"]), ("玩家无歧义123", {}))
        meta = self.bot._call_overstats.return_value["replies"][0]["data"]
        meta["resolved"] = {"full_id": "甲#1"}
        meta["match_entries"] = [{"matchId": str(i), "gameMode": "sport"} for i in range(25)]
        for group in ("group1", "group2"):
            self.event.unified_msg_origin = group
            await self.send("战绩 玩家:甲")
            self.assertEqual((await self.bot._match_selector(self.event, "甲", 0))["bnet_id"], "甲#1")
            self.assertIn("只有 20 场", (await self.send("详情 21"))[0])
        self.bot.delete_kv_data = AsyncMock()
        await self.send("解绑")
        self.assertFalse(self.bot._query_contexts)

    async def test_ordinary_query_never_calls_model(self):
        await self.send("资料 竞技")
        self.bot._call_overstats_image.assert_awaited_with("/api/v2/dashen-profile/image",
                                                         {"bnet_id": "绑定#2", "mode": "competitive"})
        self.event.should_call_llm.assert_called_with(False)
        self.bot._call_overstats.return_value = {"ok": True, "match_kind": "fight"}
        await self.send("开庭 1")
        self.bot._call_astrbot_llm.assert_not_called()
        self.bot._set_ai_cooldown.assert_not_called()

    def test_patch_navigation(self):
        next_page = {"patch_id": "abc", "view": "detail", "page": 2, "hero": "安娜"}
        reader = {"patch_id": "abc", "next_request": next_page}
        self.assertEqual(plugin._parse_patch_args(["下一页"], reader), next_page)
        self.assertEqual(plugin._parse_patch_args(["详情", "2"], reader)["patch_id"], "abc")
        self.assertNotIn("patch_id", plugin._parse_patch_args([], reader))
