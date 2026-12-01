"""Exercise diary selection without starting the Linux-only gateway services."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


GATEWAY_PATH = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"


class OpenRouterDiaryInheritanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tree = ast.parse(GATEWAY_PATH.read_text(encoding="utf-8"))
        self.store = Mock(return_value={"items": []})
        self.archive = AsyncMock(return_value=("ARCHIVE_DIARY", "今天"))
        self.scope = {
            "SUBSCRIPTION_RUNTIME": "subscription",
            "OPENROUTER_RUNTIME": "openrouter",
            "load_context_store": self.store,
            "fetch_diary_for_injection": self.archive,
        }
        functions = [
            node for node in self.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in {"get_context_items_for_injection", "build_injection"}
        ]
        exec(compile(ast.Module(body=functions, type_ignores=[]),
                     str(GATEWAY_PATH), "exec"), self.scope)

    async def test_openrouter_uses_all_current_panel_text_without_archive_reads(self):
        self.store.return_value = {"items": [
            {"content": "EDITED_PANEL_DIARY", "date": "2026-11-30",
             "kind": "diary_segment", "archived": True},
            {"content": "CURRENT_PANEL_DIARY", "date": "2026-12-01"},
            {"content": "  "},
        ]}
        result = await self.scope["build_injection"]("openrouter")
        self.assertIn("EDITED_PANEL_DIARY", result)
        self.assertIn("CURRENT_PANEL_DIARY", result)
        self.assertNotIn("ARCHIVE_DIARY", result)
        self.archive.assert_not_awaited()

    async def test_empty_openrouter_panel_has_no_historical_fallback(self):
        result = await self.scope["build_injection"]("openrouter")
        self.assertEqual(result, "")
        self.archive.assert_not_awaited()

    async def test_repeated_sessions_read_panel_again_without_accumulating_diaries(self):
        self.store.return_value = {"items": [{"content": "REMOVED_DIARY"}]}
        first = await self.scope["build_injection"]("openrouter")
        self.store.return_value = {"items": [{"content": "REPLACEMENT_DIARY"}]}
        second = await self.scope["build_injection"]("openrouter")
        self.assertIn("REMOVED_DIARY", first)
        self.assertNotIn("REMOVED_DIARY", second)
        self.assertIn("REPLACEMENT_DIARY", second)
        self.store.return_value = {"items": []}
        self.assertEqual(await self.scope["build_injection"]("openrouter"), "")
        self.archive.assert_not_awaited()

    async def test_subscription_keeps_archive_and_latest_date_selection(self):
        self.store.return_value = {"items": [
            {"content": "OLDER_PANEL", "date": "2026-11-30"},
            {"content": "LATEST_PANEL", "date": "2026-12-01"},
            {"content": "ARCHIVED_SEGMENT", "date": "2026-12-02",
             "kind": "diary_segment", "archived": True},
        ]}
        result = await self.scope["build_injection"]()
        self.assertIn("ARCHIVE_DIARY", result)
        self.assertIn("LATEST_PANEL", result)
        self.assertNotIn("OLDER_PANEL", result)
        self.assertNotIn("ARCHIVED_SEGMENT", result)
        self.archive.assert_awaited_once()

    def forge_from_websocket_handler(self, runtime):
        # Run the actual argument-preparation block and call from session:forge.
        # The gateway module itself opens log files and starts external services.
        for node in ast.walk(self.tree):
            body = getattr(node, "body", None)
            if not isinstance(body, list):
                continue
            for index, statement in enumerate(body):
                call = getattr(statement, "value", None)
                if (isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "forge_session"
                        and any(k.arg == "retain_tokens" for k in call.keywords)):
                    block = body[index - 2:index + 1]
                    forge = Mock(return_value={"new_id": "new"})
                    self.scope.update({
                        "src_session": SimpleNamespace(runtime=runtime),
                        "old_cc_id": "old",
                        "FORGE_RETAIN_TOKENS": 15000,
                        "src_route": {"model": "test-model"},
                        "route_guard": False,
                        "forge_session": forge,
                    })
                    exec(compile(ast.Module(body=block, type_ignores=[]),
                                 str(GATEWAY_PATH), "exec"), self.scope)
                    return forge.call_args
        self.fail("session:forge did not call forge_session")

    def test_openrouter_forge_reads_current_panel_each_time(self):
        self.store.return_value = {"items": [{"content": "FIRST_PANEL_DIARY"}]}
        first = self.forge_from_websocket_handler("openrouter")
        self.assertEqual(first.kwargs["inherited_diary"], "FIRST_PANEL_DIARY")
        self.assertEqual(first.kwargs["retain_tokens"], 15000)
        self.store.return_value = {"items": [{"content": "EDITED_PANEL_DIARY"}]}
        second = self.forge_from_websocket_handler("openrouter")
        self.assertEqual(second.kwargs["inherited_diary"], "EDITED_PANEL_DIARY")
        self.store.return_value = {"items": []}
        empty = self.forge_from_websocket_handler("openrouter")
        self.assertEqual(empty.kwargs["inherited_diary"], "")
        self.archive.assert_not_called()

    def test_subscription_forge_does_not_add_panel_diary(self):
        result = self.forge_from_websocket_handler("subscription")
        self.assertEqual(result.kwargs["inherited_diary"], "")
        self.store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
