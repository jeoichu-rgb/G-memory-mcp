"""Verify transcript rewrites and cache boundaries without running Claude Code."""

import ast
import copy
import json
import logging
import os
import re
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from openrouter_cache import (
    DIARY_CONTEXT_BLOCK_PREFIX,
    DIARY_CONTEXT_HEADER,
    OpenRouterCacheConfig,
    build_keepalive_payload,
    inherited_context_end,
    prepare_openrouter_payload,
)


GATEWAY_PATH = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"


class OpenRouterDiaryCompactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        tree = ast.parse(GATEWAY_PATH.read_text(encoding="utf-8"))
        functions = {node.name: node for node in tree.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        start = functions["_estimate_tokens"].lineno
        end = functions["forge_session"].end_lineno
        extra_functions = {
            "_diary_context_prefix", "_diary_context_blocks",
            "_adopt_forged_transcript_in_place", "_compact_cc_with_diary",
        }
        extra_constants = {
            "_DIARY_SEGMENT_RE", "_DIARY_CHECKPOINT_INJECTION_RE", "_HOUSE_TAG_RE",
        }
        nodes = []
        for node in tree.body:
            in_forge_section = start <= node.lineno <= end
            is_extra_function = (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in extra_functions
            )
            is_extra_constant = (
                isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id in extra_constants
                        for target in node.targets)
            )
            if in_forge_section or is_extra_function or is_extra_constant:
                nodes.append(node)
        self.scope = {
            "copy": copy, "json": json, "logging": logging, "os": os,
            "re": re, "uuid": uuid, "datetime": datetime, "timezone": timezone,
            "FORGE_RETAIN_TOKENS": 15000, "CC_TRANSCRIPT_DIR": self.directory,
            "CC_USER": "audit", "SGT": timezone(timedelta(hours=8)),
            "OPENROUTER_RUNTIME": "openrouter", "Session": object,
            "DIARY_CONTEXT_HEADER": DIARY_CONTEXT_HEADER,
            "DIARY_CONTEXT_BLOCK_PREFIX": DIARY_CONTEXT_BLOCK_PREFIX,
            "inherited_context_end": inherited_context_end,
            "log": logging.getLogger("test-diary-compaction"),
            "tmux_is_running": AsyncMock(return_value=False),
            "save_session_meta": Mock(), "_set_tmux_cc_id": Mock(),
            "_diary_segments_for_session": Mock(return_value=[]),
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]),
                     str(GATEWAY_PATH), "exec"), self.scope)
        self.session = SimpleNamespace(
            id="gateway", cc_session_id="current", runtime="openrouter",
            compaction_count=0, last_context_size=0,
        )
        self.chown = patch("shutil.chown")
        self.chown.start()
        self.addCleanup(self.chown.stop)

    def event(self, role, content):
        return {
            "type": role, "uuid": str(uuid.uuid4()), "sessionId": "current",
            "timestamp": "2026-12-01T00:00:00Z",
            "message": {"role": role, "content": content},
        }

    def dialogue(self, start, stop):
        events = []
        for house in range(start, stop, 2):
            events.append(self.event("user", (
                f"[2026-12-01 Tue 08:00 UTC+8 #{house}]\nRAW_USER_{house}_END"
            )))
            events.append(self.event("assistant", f"RAW_REPLY_{house + 1}_END"))
        return events

    def inherited(self):
        return [
            self.event("user", "PREVIOUS_WINDOW_DIARY_BUNDLE"),
            self.event("user", "PREVIOUS_WINDOW_15K_CONTEXT"),
            self.event("assistant", [
                {"type": "thinking", "thinking": "inherited thinking"},
                {"type": "text", "text": "INHERITED_REPLY"},
            ]),
            self.event("user", "[forge-verify] current window verification"),
            self.event("assistant", [{"type": "text", "text": "OK"}]),
        ]

    def write(self, events):
        path = self.directory / "current.jsonl"
        path.write_text("\n".join(json.dumps(ev) for ev in events), encoding="utf-8")
        return path

    def read(self):
        return [json.loads(line) for line in
                (self.directory / "current.jsonl").read_text(encoding="utf-8").splitlines()]

    async def compact(self, end, entries):
        self.scope["_diary_segments_for_session"].return_value = entries
        result = await self.scope["_compact_cc_with_diary"](self.session, end)
        self.assertNotIn("error", result)
        return self.read()

    async def test_repeated_compaction_preserves_background_and_uses_edited_diaries(self):
        inherited = self.inherited()
        self.write(inherited + self.dialogue(1, 43))
        first_diary = {"start_house": 1, "end_house": 40, "content": "DIARY_ONE"}
        first = await self.compact(40, [first_diary])
        self.assertEqual([ev["message"] for ev in first[:len(inherited)]],
                         [ev["message"] for ev in inherited])
        first_blocks = first[len(inherited)]["message"]["content"]
        self.assertEqual(len(first_blocks), 2)
        self.assertIn("DIARY_ONE", first_blocks[1]["text"])
        self.assertNotIn("RAW_USER_1_END", json.dumps(first))
        self.assertIn("RAW_USER_41_END", json.dumps(first))

        self.write(first + self.dialogue(43, 83))
        first_diary["content"] = "DIARY_ONE_EDITED_IN_PANEL"
        second_diary = {"start_house": 41, "end_house": 80, "content": "DIARY_TWO"}
        second = await self.compact(80, [first_diary, second_diary])
        self.assertEqual([ev["message"] for ev in second[:len(inherited)]],
                         [ev["message"] for ev in inherited])
        blocks = second[len(inherited)]["message"]["content"]
        self.assertEqual(len(blocks), 3)
        self.assertIn("DIARY_ONE_EDITED_IN_PANEL", blocks[1]["text"])
        self.assertIn("DIARY_TWO", blocks[2]["text"])
        self.assertNotIn("RAW_USER_41_END", json.dumps(second))
        self.assertIn("RAW_USER_81_END", json.dumps(second))
        self.assertEqual(self.session.compaction_count, 2)

    async def test_actual_compaction_output_has_background_diary_and_body_cache_points(self):
        inherited = self.inherited()
        self.write(inherited + self.dialogue(1, 43))
        entries = [{"start_house": 1, "end_house": 40, "content": "DIARY_ONE"}]
        events = await self.compact(40, entries)
        messages = [ev["message"] for ev in events]
        messages.append({"role": "user", "content": "LIVE_REQUEST"})
        config = OpenRouterCacheConfig("sticky", "1h", ("anthropic",), True,
                                       "local", "upstream")
        payload, count = prepare_openrouter_payload(
            {"system": "PERSONA", "messages": messages}, config)
        self.assertEqual(count, 4)
        base_end = len(inherited) - 1
        self.assertIn("cache_control", messages[base_end]["content"][-1])
        self.assertIn("cache_control", messages[base_end + 1]["content"][-1])
        self.assertIn("cache_control", messages[-2]["content"][-1])
        self.assertEqual(messages[-1]["content"], "LIVE_REQUEST")
        heartbeat = build_keepalive_payload(payload)
        self.assertNotIn("LIVE_REQUEST", json.dumps(heartbeat))
        self.assertIn("DIARY_ONE", json.dumps(heartbeat))
        self.assertEqual(heartbeat["messages"][:-1], messages[:-1])

    async def test_fresh_session_preserves_restored_context_without_old_real_messages(self):
        injection = (
            "═══ 自动注入 · 以下是系统为你恢复的上下文，不是Jeoi的消息 ═══\n\n"
            "RESTORED_PANEL_CONTEXT\n\n"
            "═══════════════════════════════════════════════════════════════"
        )
        for block_content in (False, True):
            with self.subTest(block_content=block_content):
                events = self.dialogue(1, 43)
                text = injection + "\n\n" + events[0]["message"]["content"]
                events[0]["message"]["content"] = (
                    [{"type": "text", "text": text}] if block_content else text
                )
                self.write(events)
                result = await self.compact(40, [
                    {"start_house": 1, "end_house": 40, "content": "NEW_DIARY"},
                ])
                self.assertIn("RESTORED_PANEL_CONTEXT", json.dumps(result[0]))
                self.assertNotIn("RAW_USER_1_END", json.dumps(result))
                self.assertIn("RAW_USER_41_END", json.dumps(result))

    async def test_missing_anchor_preserves_original_transcript(self):
        path = self.write(self.inherited() + self.dialogue(1, 41))
        original = path.read_bytes()
        self.scope["_diary_segments_for_session"].return_value = [
            {"start_house": 1, "end_house": 40, "content": "DIARY"},
        ]
        result = await self.scope["_compact_cc_with_diary"](self.session, 40)
        self.assertIn("error", result)
        self.assertEqual(path.read_bytes(), original)

    async def test_full_reply_fallback_replaces_old_raw_and_keeps_current_round(self):
        reply = "ROUND_21_REPLY_WITH_UNMARKED_DIARY"
        events = self.inherited() + self.dialogue(1, 43)
        events[-1]["message"]["content"] = reply
        self.write(events)
        result = await self.compact(40, [{
            "start_house": 1, "end_house": 40, "content": reply,
            "capture_mode": "full_reply",
        }])
        blocks = result[len(self.inherited())]["message"]["content"]
        self.assertIn(reply, blocks[1]["text"])
        self.assertNotIn("RAW_USER_1_END", json.dumps(result))
        self.assertIn("RAW_USER_41_END", json.dumps(result))
        self.assertEqual(result[-1]["message"]["content"], reply)

    async def test_later_diary_cannot_drop_a_missing_or_empty_earlier_checkpoint(self):
        for earlier in ([], [{"start_house": 1, "end_house": 40, "content": ""}]):
            with self.subTest(earlier=earlier):
                path = self.write(self.inherited() + self.dialogue(1, 83))
                original = path.read_bytes()
                self.scope["_diary_segments_for_session"].return_value = earlier + [
                    {"start_house": 41, "end_house": 80, "content": "LATER_DIARY"},
                ]
                result = await self.scope["_compact_cc_with_diary"](self.session, 80)
                self.assertIn("error", result)
                self.assertEqual(path.read_bytes(), original)
                self.scope["tmux_is_running"].assert_not_awaited()

    def test_new_window_still_bundles_panel_diaries_into_one_text(self):
        self.write(self.dialogue(1, 5))
        result = self.scope["forge_session"](
            "current", inherited_diary="PANEL_DIARY_ONE\n\nPANEL_DIARY_TWO")
        events = [json.loads(line) for line in
                  (self.directory / f"{result['new_id']}.jsonl").read_text().splitlines()]
        content = events[0]["message"]["content"]
        self.assertIsInstance(content, str)
        self.assertIn("PANEL_DIARY_ONE\n\nPANEL_DIARY_TWO", content)


if __name__ == "__main__":
    unittest.main()
