"""Exercise both gateway KAL controls without starting Linux services."""

import ast
import asyncio
import copy
import hashlib
import json
import logging
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from openrouter_cache import sticky_session_id
from openrouter_4o import is_4o, chat_payload
from runtime_policy import forge_route


GATEWAY_PATH = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"


class KeepaliveControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        names = {
            "_api_scheduler_state", "_devin_scheduler_state", "load_peb_state",
            "save_peb_state", "_session_is_registered", "_session_backend_id",
            "_logical_session_root", "_keepalive_binding", "_devin_keepalive_status",
            "_openrouter_keepalive_status", "_api_keepalive_snapshot",
            "_bind_background_session", "_active_devin_scheduler_session",
            "run_devin_scheduler_if_due", "run_devin_background_oneshot",
            "_handle_keepalive_control",
            "_set_openrouter_keepalive_enabled", "_set_devin_keepalive_enabled",
            "_bind_api_scheduler", "_bind_devin_scheduler", "run_api_cache_keepalive",
            "_suspend_api_scheduler", "_suspend_devin_scheduler", "_bind_runtime_scheduler",
            "_adopt_background_session_after_forge", "_record_devin_request_success",
            "_register_frontend_ws", "_bind_frontend_ws", "_unregister_frontend_ws",
            "websocket_endpoint",
        }
        tree = ast.parse(GATEWAY_PATH.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in names]
        for node in nodes:
            if node.name == "websocket_endpoint":
                node.decorator_list.clear()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.json"
        self.api = SimpleNamespace(id="api-chat", runtime="openrouter",
                                   cc_session_id="cc-api", inherited_from=None)
        self.devin = SimpleNamespace(
            id="devin-chat", runtime="devin", devin_session_id="acp-devin",
            last_active=datetime.fromtimestamp(4000.0, timezone.utc), _in_call=False,
        )
        self.ws = SimpleNamespace(send_json=AsyncMock())
        self.scope = {
            "is_4o": is_4o, "four_o_chat_payload": chat_payload,
            "Session": object, "WebSocket": object, "asyncio": asyncio,
            "json": json, "hashlib": hashlib,
            "OPENROUTER_RUNTIME": "openrouter", "DEVIN_RUNTIME": "devin",
            "peb_state": {}, "PEBBLING_STATE_PATH": self.path,
            "time_mod": SimpleNamespace(time=lambda: 5000.0),
            "sessions": {self.api.id: self.api, self.devin.id: self.devin},
            "sticky_session_id": sticky_session_id,
            "_frontend_ws_sessions": {}, "_api_keepalive_task": None,
            "_api_keepalive_session_id": None, "_api_keepalive_snapshots": {},
            "_devin_background_job": None, "_devin_background_session_id": None,
            "_devin_client": SimpleNamespace(running=True, cancel=AsyncMock()),
            "DevinAcpError": RuntimeError, "_openrouter_api_key": lambda: "test-key",
            "_set_api_request_context": Mock(), "_set_api_request_job": Mock(),
            "_user_msg_active": False, "_api_request_job": None, "api_diag": Mock(),
            "_devin_background_lock": asyncio.Lock(), "_devin_scheduler_lock": asyncio.Lock(),
            "DEVIN_KEEPALIVE_INTERVAL": 240, "API_SCHEDULER_INTERVAL": 3000,
            "log": logging.getLogger("test-keepalive-controls"),
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]),
                     str(GATEWAY_PATH), "exec"), self.scope)
        self.api_state = self.scope["_api_scheduler_state"]()
        self.api_state.update(active=True, gateway_session_id=self.api.id,
                              logical_session_id=self.api.id,
                              sticky_session_id=sticky_session_id(self.api.id))
        self.devin_state = self.scope["_devin_scheduler_state"]()
        self.devin_state.update(active=True, gateway_session_id=self.devin.id,
                                backend_session_id=self.devin.devin_session_id)

    def request(self, session, enabled):
        if session.runtime == "devin":
            status = self.scope["_devin_keepalive_status"](session, None)
        else:
            status = self.scope["_openrouter_keepalive_status"](session)
        return {**status, "enabled": enabled, "requestId": 1}

    async def control(self, session, event, data, pending_runtime=None):
        await self.scope["_handle_keepalive_control"](
            self.ws, session, event, data, pending_runtime
        )

    async def test_each_route_changes_only_its_own_persisted_switch(self):
        self.assertTrue(self.api_state["keepalive_enabled"])
        self.assertFalse(self.devin_state["keepalive_enabled"])
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, False))
        self.assertFalse(self.api_state["keepalive_enabled"])
        self.assertFalse(self.devin_state["keepalive_enabled"])
        await self.control(self.devin, "devin:keepalive_toggle", self.request(self.devin, True))
        saved = self.scope["load_peb_state"]()
        self.assertFalse(saved["api_scheduler"]["keepalive_enabled"])
        self.assertTrue(saved["devin_scheduler"]["keepalive_enabled"])

    async def test_cross_route_missing_and_stale_binding_controls_are_rejected(self):
        valid = self.request(self.api, False)
        cases = [
            (self.devin, "openrouter:keepalive_toggle", valid),
            (self.api, "devin:keepalive_toggle", valid),
            (self.api, "openrouter:keepalive_toggle", {"enabled": False}),
        ]
        for field in ("sessionId", "backendSessionId", "bindingId", "revision"):
            cases.append((self.api, "openrouter:keepalive_toggle",
                          {**valid, field: "stale"}))
        before = copy.deepcopy(self.scope["peb_state"])
        for session, event, request in cases:
            with self.subTest(event=event, request=request):
                await self.control(session, event, request)
                self.assertEqual(self.scope["peb_state"], before)

    async def test_switching_backend_or_suspending_session_invalidates_old_control(self):
        old = self.request(self.api, False)
        self.api.cc_session_id = "replaced-cc"
        await self.control(self.api, "openrouter:keepalive_toggle", old)
        self.assertTrue(self.api_state["keepalive_enabled"])
        self.api_state["active"] = False
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, False))
        self.assertTrue(self.api_state["keepalive_enabled"])

    async def test_other_chat_and_forged_child_cannot_use_previous_binding(self):
        old = self.request(self.api, False)
        child = SimpleNamespace(id="api-child", runtime="openrouter",
                                cc_session_id="child-cc", inherited_from=self.api.id)
        self.scope["sessions"][child.id] = child
        self.scope["_bind_api_scheduler"](child)
        self.assertEqual(self.api_state["sticky_session_id"], old["bindingId"])
        await self.control(child, "openrouter:keepalive_toggle", old)
        await self.control(self.api, "openrouter:keepalive_toggle", old)
        self.assertTrue(self.api_state["keepalive_enabled"])
        await self.control(child, "openrouter:keepalive_toggle", self.request(child, False))
        self.assertFalse(self.api_state["keepalive_enabled"])
        self.scope["_bind_api_scheduler"](child, real_user=True)
        self.assertFalse(self.api_state["keepalive_enabled"])

    async def test_forge_reply_can_immediately_toggle_its_new_session(self):
        class FakeDisconnect(Exception):
            pass

        class FakeSession(SimpleNamespace):
            def to_dict(self):
                return {"id": self.id}

        for parent, other in ((self.devin, self.api), (self.api, self.devin)):
            with self.subTest(runtime=parent.runtime):
                self.api_state["keepalive_enabled"] = True
                self.devin_state["keepalive_enabled"] = False
                parent.model = parent.runtime + ":model"
                parent.effort = "medium"
                parent.transcript_runtime = parent.runtime
                parent.first_msg_seen = True
                parent.api_adaptive_thinking = False
                parent.last_active = other.last_active = datetime.now(timezone.utc)
                parent.to_dict = lambda session=parent: {"id": session.id}
                other.to_dict = lambda session=other: {"id": session.id}
                self.scope["_bind_background_session"](parent)
                previous = self.request(parent, enabled=False)
                old_enabled = parent is self.api
                child = FakeSession(
                    id="devin-child", runtime="devin", devin_session_id="acp-new",
                    model=parent.model, effort=parent.effort, inherited_from=parent.id,
                    last_active=parent.last_active,
                )

                async def forge_devin(_):
                    self.scope["sessions"][child.id] = child
                    return {"ok": True, "session": child, "verified": True}

                async def verify_openrouter(*args):
                    self.scope["_api_keepalive_snapshots"][(parent.id, True)] = {
                        "sticky_id": previous["bindingId"], "last_request_at": 5000.0,
                    }
                    return {"ok": True, "real_id": "cc-new"}

                self.scope.update({
                    "Session": lambda sid: FakeSession(id=sid, last_active=parent.last_active),
                    "WebSocketDisconnect": FakeDisconnect,
                    "DevinModelUnavailable": RuntimeError,
                    "uuid": uuid, "datetime": datetime, "SGT": timezone.utc,
                    "pomo_state": {}, "_coread_slots": {}, "FORGE_RETAIN_TOKENS": 15000,
                    "_load_last_model": lambda: parent.model,
                    "_runtime_for_model": lambda model: model.split(":", 1)[0],
                    "_cancel_devin_background_for_user": AsyncMock(),
                    "_forge_devin_session": forge_devin,
                    "forge_route": forge_route,
                    "_set_active_runtime": Mock(), "_active_runtime": parent.runtime,
                    "tmux_is_running": AsyncMock(return_value=False),
                    "forge_session": Mock(return_value={
                        "new_id": "draft", "events": 1, "tokens": 1, "time_range": "",
                    }),
                    "get_context_items_for_injection": Mock(return_value=[]),
                    "verify_forged_session": verify_openrouter,
                    "merge_pending_core_at_boundary": AsyncMock(return_value={}),
                    "_archive_diary_segments": AsyncMock(return_value={"ok": True}),
                    "_set_dashboard_session": Mock(), "_set_tmux_cc_id": Mock(),
                    "save_session_meta": Mock(), "save_last_good": Mock(),
                })
                replies = []
                turn = iter(range(5))

                async def receive():
                    step = next(turn)
                    if step == 0:
                        return json.dumps({"event": "session:forge", "sessionId": parent.id})
                    result = next(reply for reply in replies if reply["event"] == "session:forge_result")
                    event = parent.runtime + ":keepalive_toggle"
                    if step == 1:
                        return json.dumps({**previous, "event": event, "enabled": not old_enabled})
                    if step == 2:
                        return json.dumps({
                            **result["keepaliveStatus"], "event": event,
                            "enabled": not old_enabled, "requestId": 2,
                        })
                    if step == 3:
                        saved = self.scope["load_peb_state"]()
                        self.assertEqual(
                            (saved["api_scheduler"]["keepalive_enabled"],
                             saved["devin_scheduler"]["keepalive_enabled"]),
                            (False, False) if parent is self.api else (True, True),
                        )
                        return json.dumps({
                            **replies[-1], "event": event,
                            "enabled": old_enabled, "requestId": 3,
                        })
                    raise FakeDisconnect()

                socket = SimpleNamespace(
                    accept=AsyncMock(), receive_text=receive,
                    send_json=AsyncMock(side_effect=lambda reply: replies.append(reply)),
                )
                await self.scope["websocket_endpoint"](socket)
                result = next(reply for reply in replies if reply["event"] == "session:forge_result")
                self.assertTrue(result["ok"])
                self.assertEqual(
                    len([reply for reply in replies if reply["event"] == "session:forge_result"]), 1
                )
                self.assertTrue(any(reply["event"] == "session:list" for reply in replies))
                self.assertEqual(result["model"], parent.model)
                status = result["keepaliveStatus"]
                self.assertEqual(status["sessionId"], result["sessionId"])
                self.assertEqual(status["runtime"], parent.runtime)
                self.assertTrue(status["canToggle"])
                self.assertNotIn("bound", status)
                self.assertIs(status["enabled"], old_enabled)
                if parent is self.api:
                    self.assertEqual(status["backendSessionId"], "cc-new")
                    self.assertEqual(status["bindingId"], previous["bindingId"])
                    self.assertFalse(status["waitingForSnapshot"])
                    self.assertEqual(self.api_state["last_api_request_at"], 5000.0)
                    self.assertNotIn((parent.id, True), self.scope["_api_keepalive_snapshots"])
                else:
                    self.assertEqual(self.devin_state["backend_session_id"], "acp-new")
                    self.assertEqual(self.devin_state["last_request_at"], 5000.0)
                updates = [reply for reply in replies if reply["event"] == status["event"]]
                self.assertEqual(len(updates), 3)
                self.assertIs(updates[0]["enabled"], old_enabled)
                self.assertIs(updates[1]["enabled"], not old_enabled)
                self.assertEqual(updates[1]["requestId"], 2)
                self.assertIs(updates[2]["enabled"], old_enabled)
                self.assertEqual(updates[2]["requestId"], 3)
                saved = self.scope["load_peb_state"]()
                self.assertTrue(saved["api_scheduler"]["keepalive_enabled"])
                self.assertFalse(saved["devin_scheduler"]["keepalive_enabled"])
                del self.scope["sessions"][result["sessionId"]]

    async def test_stale_toggle_after_another_tab_is_rejected_and_only_same_chat_notified(self):
        same = SimpleNamespace(send_json=AsyncMock())
        other = SimpleNamespace(send_json=AsyncMock())
        self.scope["_frontend_ws_sessions"] = {1: (same, self.api.id), 2: (other, self.devin.id)}
        stale = self.request(self.api, True)
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, False))
        await self.control(self.api, "openrouter:keepalive_toggle", stale)
        self.assertFalse(self.api_state["keepalive_enabled"])
        same.send_json.assert_awaited_once()
        other.send_json.assert_not_called()

    async def test_openrouter_off_cancels_only_its_bound_request(self):
        request = Mock()
        self.scope["_api_keepalive_task"] = request
        self.scope["_api_keepalive_session_id"] = self.api.id
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, False))
        request.cancel.assert_called_once()
        self.scope["_devin_client"].cancel.assert_not_called()

    async def test_disabled_openrouter_keepalive_never_starts_a_request(self):
        self.api_state["keepalive_enabled"] = False
        result = await self.scope["run_api_cache_keepalive"](self.api)
        self.assertFalse(result["attempted"])

    def test_legacy_state_loads_route_defaults_and_keeps_saved_flags(self):
        legacy = {"api_scheduler": {}, "devin_scheduler": {"keepalive_enabled": True}}
        self.path.write_text(json.dumps(legacy), encoding="utf-8")
        loaded = self.scope["load_peb_state"]()
        self.assertTrue(loaded["api_scheduler"]["keepalive_enabled"])
        self.assertTrue(loaded["devin_scheduler"]["keepalive_enabled"])

    async def test_unbound_devin_chat_can_toggle_without_rebinding_scheduler(self):
        draft = SimpleNamespace(id="draft", runtime="devin", devin_session_id=None)
        self.scope["sessions"][draft.id] = draft
        self.devin_state["active"] = False
        await self.control(draft, "devin:keepalive_status", {"sessionId": draft.id})
        status = self.ws.send_json.await_args.args[0]
        self.assertTrue(status["canToggle"])
        self.assertNotIn("bound", status)
        self.assertFalse(status["enabled"])
        await self.control(draft, "devin:keepalive_toggle", {**status, "enabled": True})
        self.assertTrue(self.devin_state["keepalive_enabled"])
        self.assertFalse(self.devin_state["active"])
        self.assertEqual(self.devin_state["gateway_session_id"], self.devin.id)

    async def test_devin_toggle_survives_rebinding_but_rejects_stale_switch_state(self):
        another = SimpleNamespace(id="another", runtime="devin", devin_session_id="acp-other")
        self.scope["sessions"][another.id] = another
        other_ws = SimpleNamespace(send_json=AsyncMock())
        self.scope["_frontend_ws_sessions"] = {1: (other_ws, another.id)}
        pending = self.request(self.devin, True)
        self.scope["_bind_devin_scheduler"](another)
        await self.control(self.devin, "devin:keepalive_toggle", pending)
        self.assertTrue(self.devin_state["keepalive_enabled"])
        other_status = other_ws.send_json.await_args.args[0]
        self.assertEqual(other_status["sessionId"], another.id)
        self.assertFalse(other_status["enabled"])
        self.assertEqual(self.devin_state["gateway_session_id"], self.devin.id)
        await self.control(self.devin, "devin:keepalive_toggle", {**pending, "enabled": False})
        self.assertTrue(self.devin_state["keepalive_enabled"])
        stale_session = self.request(another, False)
        await self.control(self.devin, "devin:keepalive_toggle", stale_session)
        self.assertTrue(self.devin_state["keepalive_enabled"])

    async def test_old_devin_window_takes_over_and_runs_after_four_minutes(self):
        child = SimpleNamespace(
            id="devin-child", runtime="devin", devin_session_id="acp-child",
        )
        self.scope["sessions"][child.id] = child
        self.scope["_bind_background_session"](child)
        self.devin_state["keepalive_enabled"] = True
        current = self.request(self.devin, True)
        self.assertFalse(self.scope["_devin_keepalive_status"](self.devin)["enabled"])
        self.assertEqual(self.devin_state["backend_session_id"], "acp-child")
        await self.control(self.devin, "devin:keepalive_toggle", current)
        self.assertTrue(self.ws.send_json.await_args.args[0]["enabled"])
        self.assertEqual(self.scope["peb_state"]["pebbling_session_id"], self.devin.id)
        self.assertEqual(self.devin_state["backend_session_id"], "acp-devin")
        schedule = self.scope["run_devin_scheduler_if_due"]
        keepalive = AsyncMock(return_value=True)
        self.scope["run_devin_keepalive"] = keepalive
        self.assertFalse(await schedule(self.devin))
        self.scope["time_mod"].time = lambda: 5240.0
        self.assertTrue(await schedule(self.devin))
        keepalive.assert_awaited_once_with(self.devin)

    async def test_devin_keepalive_reloads_only_the_selected_old_acp_session(self):
        self.devin_state["keepalive_enabled"] = True
        self.devin.devin_cumulative_cost = 0.0
        self.devin.effort = "medium"
        result = SimpleNamespace(stop_reason="end_turn", usage={})
        client = SimpleNamespace(
            prompt=AsyncMock(side_effect=[RuntimeError("session not loaded"), result]),
            load_session=AsyncMock(return_value={}), forget=Mock(), set_effort=AsyncMock(),
        )
        self.scope.update({
            "_get_devin_client": lambda: client, "_devin_mcp_servers": lambda: [],
            "_devin_config_options": lambda _: [], "_devin_actual_model": lambda _: "test-model",
            "devin_cache_read_tokens": lambda _: None, "save_session_meta": Mock(),
        })
        run = self.scope["run_devin_background_oneshot"]
        _, _, _, usage = await run("kal", self.devin, job="keepalive")
        self.assertIsNotNone(usage)
        client.load_session.assert_awaited_once_with("acp-devin", mcp_servers=[])
        self.assertEqual(
            [call.args[:2] for call in client.prompt.await_args_list],
            [("acp-devin", "kal"), ("acp-devin", "kal")],
        )

        async def load_then_disable(*args, **kwargs):
            self.devin_state["keepalive_enabled"] = False
            return {}

        client.prompt.reset_mock(side_effect=True)
        client.prompt.side_effect = RuntimeError("session not loaded")
        client.load_session.side_effect = load_then_disable
        _, _, _, usage = await run("kal", self.devin, job="keepalive")
        self.assertIsNone(usage)
        client.prompt.assert_awaited_once()

    async def test_old_openrouter_window_uses_its_own_prefix_even_in_same_forge_lineage(self):
        child = SimpleNamespace(
            id="api-child", runtime="openrouter", cc_session_id="cc-child",
            inherited_from=self.api.id,
        )
        self.scope["sessions"][child.id] = child
        sticky_id = sticky_session_id(self.api.id)
        snapshot = self.scope["_api_keepalive_snapshot"]
        snapshots = self.scope["_api_keepalive_snapshots"]
        snapshots[(child.id, False)] = {"sticky_id": sticky_id, "last_request_at": 4500.0}
        self.scope["_bind_background_session"](child)

        status = self.scope["_openrouter_keepalive_status"](self.api)
        self.assertTrue(status["canToggle"])
        self.assertFalse(status["enabled"])
        self.assertTrue(status["waitingForSnapshot"])
        self.assertIsNone(snapshot(self.api.id, sticky_id))
        await self.control(self.api, "openrouter:keepalive_toggle", {**status, "enabled": True})
        self.assertTrue(self.ws.send_json.await_args.args[0]["enabled"])
        self.assertEqual(self.scope["peb_state"]["backend_session_id"], self.api.cc_session_id)
        self.assertEqual(self.api_state["last_api_request_at"], 0)
        self.assertFalse(
            (await self.scope["run_api_cache_keepalive"](self.api))["attempted"]
        )

        snapshots[(self.api.id, False)] = {"sticky_id": sticky_id, "last_request_at": 4000.0}
        self.scope["_bind_background_session"](child)
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, True))
        self.assertEqual(self.api_state["last_api_request_at"], 4000.0)
        self.assertFalse(self.ws.send_json.await_args.args[0]["waitingForSnapshot"])
        self.assertIs(snapshot(self.api.id, sticky_id), snapshots[(self.api.id, False)])
        self.assertIs(snapshot(child.id, sticky_id), snapshots[(child.id, False)])

    async def test_devin_model_selection_can_toggle_before_creating_a_session(self):
        data = {"enabled": True, "sessionId": None, "revision": 0}
        await self.control(None, "devin:keepalive_toggle", data, "openrouter")
        self.assertFalse(self.devin_state["keepalive_enabled"])
        await self.control(None, "devin:keepalive_toggle", data, "devin")
        self.assertTrue(self.devin_state["keepalive_enabled"])

    async def test_devin_off_cancels_running_keepalive_only(self):
        self.devin_state["keepalive_enabled"] = True
        self.scope["_devin_background_job"] = "desire"
        self.scope["_devin_background_session_id"] = "another-acp-session"
        await self.control(self.devin, "devin:keepalive_toggle", self.request(self.devin, False))
        self.scope["_devin_client"].cancel.assert_not_called()
        self.devin_state["keepalive_enabled"] = True
        self.scope["_devin_background_job"] = "keepalive"
        await self.control(self.devin, "devin:keepalive_toggle", self.request(self.devin, False))
        self.scope["_devin_client"].cancel.assert_awaited_once_with("another-acp-session")

    async def start_openrouter_request(self, usage=None):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def post(*args, **kwargs):
            started.set()
            await finish.wait()
            return SimpleNamespace(status_code=200, json=lambda: {"usage": usage or {}})

        client = SimpleNamespace(post=post)
        manager = AsyncMock()
        manager.__aenter__.return_value = client
        self.scope.update({
            "httpx": SimpleNamespace(AsyncClient=lambda **kwargs: manager,
                                     Timeout=lambda *args, **kwargs: None),
            "build_keepalive_payload": lambda payload: {"messages": []},
            "apply_output_token_cap": lambda *args: (True, "applied", 20),
            "API_KEEPALIVE_MAX_TOKENS": 20,
            "OPENROUTER_CACHE_CONFIG": SimpleNamespace(upstream_base_url="test"),
            "os": SimpleNamespace(getenv=lambda key, default: default),
        })
        self.scope["_api_keepalive_snapshots"][(self.api.id, False)] = {
            "payload": {}, "sticky_id": self.api_state["sticky_session_id"],
            "last_request_at": 5000.0,
        }
        pending = asyncio.create_task(self.scope["run_api_cache_keepalive"](self.api))
        await asyncio.wait_for(started.wait(), timeout=2)
        return pending, finish

    async def test_successful_openrouter_keepalive_records_its_window_cost(self):
        record = Mock()
        self.scope.update({
            "_record_openrouter_window_cost": record,
            "_cache_read_tokens": lambda usage: usage.get("cache_read_input_tokens", 0),
            "_response_output_summary": lambda data: ("end_turn", [], ""),
        })
        pending, finish = await self.start_openrouter_request({
            "cost": 0.025, "input_tokens": 3, "output_tokens": 1,
            "cache_read_input_tokens": 1000,
        })
        finish.set()
        result = await pending
        self.assertTrue(result["success"])
        self.assertTrue(result["hit"])
        record.assert_called_once_with(self.api, 0.025)

    async def test_completed_openrouter_request_does_not_update_a_rebound_scheduler(self):
        pending, finish = await self.start_openrouter_request()
        self.api_state["gateway_session_id"] = "different-chat"
        finish.set()
        result = await pending
        self.assertTrue(result["superseded"])
        self.assertEqual(self.api_state["last_api_request_at"], 0)

    async def test_cancelling_openrouter_request_does_not_cancel_scheduler(self):
        pending, _finish = await self.start_openrouter_request()
        await self.control(self.api, "openrouter:keepalive_toggle", self.request(self.api, False))
        result = await asyncio.wait_for(pending, timeout=2)
        self.assertTrue(result["cancelled"])
        self.assertFalse(pending.cancelled())
        self.assertIsNone(self.scope["_api_keepalive_task"])
        self.assertEqual(self.api_state["last_api_request_at"], 0)


if __name__ == "__main__":
    unittest.main()
