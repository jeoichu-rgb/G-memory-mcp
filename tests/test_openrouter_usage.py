"""Account billing and durable per-window costs, without starting services."""
import ast
import asyncio
import json
import logging
import math
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]


class OpenRouterUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        names = {
            "openrouter_usage", "_openrouter_account_usage", "_set_dashboard_session",
            "_openrouter_window_cost", "_record_openrouter_window_cost",
            "_accumulate_session_usage", "save_session_meta", "load_all_sessions",
            "load_history", "history_path",
            "_session_usage_totals", "_usage_ws_payload", "_broadcast_session_history",
        }
        nodes = []
        for node in ast.parse((ROOT / "cc_ws_gateway.py").read_text()).body:
            if isinstance(node, ast.ClassDef) and node.name == "Session":
                node.body = [n for n in node.body if isinstance(n, ast.FunctionDef)
                             and n.name == "__init__"]
                nodes.append(node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                node.decorator_list.clear()
                nodes.append(node)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.get = AsyncMock(side_effect=self.response)
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(get=self.get)
        self.scope = {
            "asyncio": asyncio, "json": json, "math": math, "os": os,
            "datetime": datetime, "SGT": timezone.utc, "Path": Path,
            "HISTORY_DIR": Path(self.temp.name),
            "OPENROUTER_RUNTIME": "openrouter", "DEVIN_RUNTIME": "devin",
            "SUBSCRIPTION_RUNTIME": "subscription", "SESSION_MAX_TURNS": 70,
            "log": logging.getLogger("test-or-usage"),
            "time_mod": SimpleNamespace(time=lambda: 5000),
            "httpx": SimpleNamespace(AsyncClient=lambda **kwargs: manager),
            "_openrouter_api_key": lambda: "inference-test-key",
            "_OPENROUTER_USAGE_CACHE": {"ts": 0, "data": None},
            "_USAGE_CACHE_SECS": 60, "sessions": {}, "peb_state": {},
            "_api_scheduler_state": lambda: {}, "save_peb_state": Mock(),
            "_runtime_for_model": lambda model: "openrouter",
            "WebSocket": object, "_frontend_ws_sessions": {},
            "_cache_hit_rate": lambda usage: 0,
            "_claude_model_id": lambda model: model,
            "is_4o": lambda model: "gpt-4o" in model,
            "DEVIN_MODEL_ID": "devin-model",
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "usage-test", "exec"), self.scope)
        self.a = self.session("or-a")
        self.b = self.session("or-b")
        self.scope["_set_dashboard_session"](self.a)

    def session(self, sid, runtime="openrouter"):
        session = self.scope["Session"](sid)
        session.runtime = runtime
        self.scope["sessions"][sid] = session
        return session

    def response(self, url, **kwargs):
        data = ({"total_credits": 30, "total_usage": 3.95} if url.endswith("/credits")
                else {"usage": 3.92, "usage_weekly": 1.58, "limit": 10,
                      "limit_remaining": 9.56, "limit_reset": "daily"})
        return SimpleNamespace(status_code=200, json=lambda: {"data": data})

    async def usage(self, force=0):
        return await self.scope["openrouter_usage"](force)

    async def test_account_balance_is_independent_of_daily_key_cap(self):
        result = await self.usage()
        self.assertEqual(result["total_credits"], 30)
        self.assertEqual(result["balance_remaining"], 26.05)
        self.assertEqual(result["usage_weekly"], 1.58)
        self.assertEqual(result["limit_remaining"], 9.56)
        self.assertIsNone(result["credits_error"])

    async def test_switching_windows_does_not_reuse_cached_window_or_forge_parent(self):
        self.scope["_record_openrouter_window_cost"](self.a, 2)
        self.b.inherited_from = self.a.id
        self.assertEqual((await self.usage())["session_cost"], 2)
        self.scope["_set_dashboard_session"](self.b)
        result = await self.usage()
        self.assertEqual(result["session_id"], self.b.id)
        self.assertEqual(result["session_cost"], 0)
        self.assertEqual(self.get.await_count, 2)  # shared account cache only
        self.scope["_set_dashboard_session"](self.session("devin", "devin"))
        self.assertEqual((await self.usage())["session_id"], self.b.id)
        await self.usage(force=1)
        self.assertEqual(self.get.await_count, 4)

    async def test_missing_management_permission_keeps_other_stats_and_never_uses_key_limit(self):
        original = self.response
        self.get.side_effect = lambda url, **kw: (
            SimpleNamespace(status_code=403) if url.endswith("/credits") else original(url)
        )
        result = await self.usage()
        self.assertTrue(result["ok"])
        self.assertEqual(result["credits_error"], "management_key_required")
        self.assertIsNone(result["balance_remaining"])
        self.assertIsNone(result["total_credits"])
        self.assertEqual(result["usage_weekly"], 1.58)

    async def test_management_key_is_used_only_for_credits_and_never_returned(self):
        with patch.dict(os.environ, {"OPENROUTER_MANAGEMENT_KEY": "management-test-key"}):
            result = await self.usage()
        calls = {args.args[0]: args.kwargs["headers"]["Authorization"]
                 for args in self.get.await_args_list}
        self.assertEqual(calls["https://openrouter.ai/api/v1/key"], "Bearer inference-test-key")
        self.assertEqual(calls["https://openrouter.ai/api/v1/credits"], "Bearer management-test-key")
        self.assertNotIn("management-test-key", json.dumps(result))

    async def test_credits_network_failure_does_not_lose_key_or_window_stats(self):
        original = self.response
        def response(url, **kw):
            if url.endswith("/credits"):
                raise OSError("test timeout")
            return original(url)
        self.get.side_effect = response
        result = await self.usage()
        self.assertTrue(result["ok"])
        self.assertEqual(result["credits_error"], "unreachable")
        self.assertIsNone(result["balance_remaining"])

    async def test_negative_balance_and_no_selected_window(self):
        original = self.response
        self.get.side_effect = lambda url, **kw: (
            SimpleNamespace(status_code=200, json=lambda: {"data": {
                "total_credits": 1, "total_usage": 2}})
            if url.endswith("/credits") else original(url)
        )
        self.scope["sessions"].clear()
        result = await self.usage()
        self.assertEqual(result["balance_remaining"], -1)
        self.assertIsNone(result["session_cost"])

    def test_history_backfill_accumulation_and_restart_do_not_double_count(self):
        path = self.scope["history_path"](self.a.id)
        messages = [{"usage_meta": {"runtime": "openrouter", "cost": 1.25}},
                    {"usage_meta": {"runtime": "devin", "cost": 50}}]
        path.write_text(json.dumps({"messages": messages}))
        self.scope["_accumulate_session_usage"](self.a, {}, 0.5)
        self.scope["_record_openrouter_window_cost"](self.a, 0.1)  # KAL
        persisted = json.loads(path.read_text())
        self.assertEqual(persisted["messages"], messages)
        self.assertAlmostEqual(persisted["meta"]["openrouter_window_cost"], 1.85)
        restored = self.scope["load_all_sessions"]()[0]
        self.assertAlmostEqual(self.scope["_openrouter_window_cost"](restored), 1.85)
        self.scope["_accumulate_session_usage"](restored, {}, 0.2)
        self.assertAlmostEqual(restored.openrouter_window_cost, 2.05)

    async def test_chat_reply_and_history_use_dashboard_cost_after_restart(self):
        self.scope["_record_openrouter_window_cost"](self.a, 2.5)
        restored = self.scope["load_all_sessions"]()[0]
        self.assertEqual(restored.total_cost, 0)  # process-local accumulator
        self.scope["_accumulate_session_usage"](restored, {"input_tokens": 7700}, 0.1)
        self.scope["sessions"][restored.id] = restored
        restored.model = "openrouter:openai/gpt-4o-2024-11-20"
        context = {"input_tokens": 7700}
        payload = self.scope["_usage_ws_payload"](restored, {"input_tokens": 30000}, 0.1, context)
        self.assertAlmostEqual(payload["session_usage"]["total_cost"], (await self.usage())["session_cost"])
        self.assertAlmostEqual(payload["cost"], 0.1)  # bubble stays per-turn
        self.assertEqual(payload["sessionId"], restored.id)
        self.assertEqual(payload["context_size"], context)
        self.assertEqual(payload["context_window"], 128000)
        ws = SimpleNamespace(send_json=AsyncMock())
        self.scope["_frontend_ws_sessions"][1] = (ws, restored.id)
        await self.scope["_broadcast_session_history"](restored)
        history = ws.send_json.await_args.args[0]
        self.assertEqual(history["session_usage"], payload["session_usage"])

    def test_other_routes_keep_their_existing_cost_source(self):
        devin = self.session("devin", "devin")
        devin.total_cost = 8
        devin.openrouter_window_cost = 99
        self.assertEqual(self.scope["_session_usage_totals"](devin)["total_cost"], 8)


if __name__ == "__main__":
    unittest.main()
