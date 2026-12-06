"""Exercise the Forge WebSocket handler without a paid GPU or tmux."""

import ast
import asyncio
import json
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from runtime_policy import forge_route


GATEWAY = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"
OMNI = "openrouter:OmniDimen-e"


class Disconnected(Exception):
    pass


class Session:
    def __init__(self, sid):
        self.id = sid
        self.last_active = 1

    def to_dict(self):
        return {"id": self.id}


class Socket:
    def __init__(self, *, disconnect_during_verify=False):
        self.events = []
        self.disconnect_during_verify = disconnect_during_verify
        self.closed = False
        self.received = False

    async def accept(self):
        pass

    async def receive_text(self):
        if self.received:
            raise Disconnected
        self.received = True
        return json.dumps({"event": "session:forge", "sessionId": "source"})

    async def send_json(self, event):
        if self.disconnect_during_verify and event.get("stage") == "verifying":
            self.closed = True
        if self.closed:
            raise Disconnected
        self.events.append(event)


class OmniForgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = SimpleNamespace(
            id="source", runtime="openrouter", transcript_runtime="openrouter",
            cc_session_id="original", model=OMNI, effort="medium", api_adaptive_thinking=False,
            last_active=0, to_dict=lambda: {},
        )
        self.gpu = SimpleNamespace(lock=asyncio.Lock(), start=AsyncMock(side_effect=self.start),
                                   select_session=AsyncMock(side_effect=self.select),
                                   status="off", active_session="source")
        self.scope = {
            "WebSocket": Socket, "WebSocketDisconnect": Disconnected,
            "forge_route": forge_route, "THUNDER_MODEL_ROUTE": OMNI,
            "OPENROUTER_RUNTIME": "openrouter", "DEVIN_RUNTIME": "devin",
            "sessions": {self.source.id: self.source}, "json": json, "uuid": uuid,
            "Session": Session,
            "_thunder": self.gpu, "_thunder_turn_lock": asyncio.Lock(),
            "_tmux_send_lock": asyncio.Lock(), "_user_msg_active": False,
            "_cli_forge_in_progress": False, "_thunder_authorized_ws": set(),
            "peb_state": {}, "pomo_state": {}, "_frontend_ws_sessions": {},
            "time_mod": SimpleNamespace(time=lambda: 0), "log": Mock(),
            "_api_request_gateway_session_id": None, "_api_keepalive_snapshots": {},
            "_active_runtime": "openrouter", "FORGE_RETAIN_TOKENS": 15000,
            "datetime": SimpleNamespace(now=lambda _: SimpleNamespace(strftime=lambda _: "now")),
            "SGT": None, "_load_last_model": lambda: OMNI,
            "_bind_runtime_scheduler": lambda *_, **__: self.scope["_set_api_request_context"](None),
            "tmux_is_running": AsyncMock(return_value=False),
            "get_context_items_for_injection": lambda _: [],
            "forge_session": Mock(return_value={"new_id": "candidate", "events": 1,
                                               "tokens": 10, "time_range": "range"}),
            "verify_forged_session": AsyncMock(side_effect=self.verify),
            "merge_pending_core_at_boundary": AsyncMock(return_value={}),
            "_archive_diary_segments": AsyncMock(return_value={"ok": True}),
            "_broadcast_thunder_status": AsyncMock(), "_openrouter_keepalive_status": Mock(),
        }
        for name in ("_register_frontend_ws", "_unregister_frontend_ws", "_bind_frontend_ws",
                     "_set_active_runtime", "_set_dashboard_session", "_set_tmux_cc_id",
                     "_adopt_background_session_after_forge", "save_session_meta", "save_last_good"):
            self.scope[name] = Mock()
        names = {"websocket_endpoint", "_prepare_thunder_session", "_set_api_request_context",
                 "_set_api_request_job", "_send_forge_progress"}
        functions = [node for node in ast.parse(GATEWAY.read_text()).body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
        for node in functions:
            node.decorator_list = []
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(GATEWAY), "exec"), self.scope)
        self.verdict = {"ok": True, "real_id": "verified"}

    async def start(self):
        self.gpu.status = "on"

    async def select(self, sid):
        self.assertEqual(self.gpu.status, "on")
        self.gpu.active_session = sid

    async def verify(self, backend_id, model, effort):
        self.assertEqual((backend_id, model, effort), ("candidate", OMNI, "medium"))
        self.assertEqual(self.scope["_api_request_gateway_session_id"], "source")
        self.assertEqual(self.scope["_api_request_job"], "forge_verify")
        self.assertNotIn(self.gpu.active_session, self.scope["sessions"])
        self.assertTrue(self.scope["_thunder_turn_lock"].locked())
        retry = Socket()
        await self.run_forge(retry)
        self.assertFalse(retry.events[-1]["ok"])
        self.assertTrue(self.scope["_user_msg_active"])
        return self.verdict

    async def run_forge(self, ws, *, authorized=True):
        if authorized:
            self.scope["_thunder_authorized_ws"].add(id(ws))
        await self.scope["websocket_endpoint"](ws)

    async def test_routes_verification_and_publishes_after_reply_even_if_socket_closes(self):
        ws = Socket(disconnect_during_verify=True)
        await self.run_forge(ws)
        self.gpu.start.assert_awaited_once()
        self.scope["verify_forged_session"].assert_awaited_once()
        child = self.scope["sessions"][self.gpu.active_session]
        self.assertEqual((child.inherited_from, child.cc_session_id), ("source", "verified"))
        self.assertEqual(self.source.cc_session_id, "original")
        self.assertIsNone(self.scope["_api_request_gateway_session_id"])
        self.assertFalse(self.scope["_thunder_turn_lock"].locked())

    async def test_failed_verification_leaves_original_window_available(self):
        self.verdict = {"ok": False, "error": "timeout"}
        ws = Socket()
        await self.run_forge(ws)
        self.assertEqual(ws.events[-1]["error"], "timeout")
        self.assertEqual(list(self.scope["sessions"]), ["source"])
        self.assertIsNone(self.gpu.active_session)
        self.assertIsNone(self.scope["_api_request_gateway_session_id"])
        self.scope["merge_pending_core_at_boundary"].assert_not_awaited()

    async def test_unauthorized_forge_cannot_start_gpu(self):
        ws = Socket()
        await self.run_forge(ws, authorized=False)
        self.assertEqual(ws.events[-1]["error"], "请先登录 Palace，再使用 GPU")
        self.gpu.start.assert_not_awaited()
