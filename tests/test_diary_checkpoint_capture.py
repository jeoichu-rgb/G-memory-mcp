"""Checkpoint extraction and persistence without starting gateway services."""

import ast
import copy
import logging
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock


GATEWAY_PATH = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"


class DiaryCheckpointCaptureTests(unittest.TestCase):
    def setUp(self):
        names = {
            "_capture_openrouter_diary", "_store_diary_segment",
            "_find_due_diary_range", "_diary_segments_for_session",
            "_recover_openrouter_diaries",
            "_diary_written_time",
        }
        constants = {"_DIARY_TAIL_RE", "DIARY_SEGMENT_MESSAGES"}
        tree = ast.parse(GATEWAY_PATH.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in names
        ) or (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id in constants
                    for target in node.targets)
        )]
        self.store = {"items": []}
        self.history = {"messages": [{"timestamp": str(n)} for n in range(100)]}
        self.scope = {
            "re": re, "datetime": datetime, "SGT": timezone.utc,
            "log": logging.getLogger("test-diary-capture"),
            "load_context_store": lambda: copy.deepcopy(self.store),
            "save_context_store": self.save,
            "load_history": lambda sid: self.history,
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(GATEWAY_PATH), "exec"),
             self.scope)

    def save(self, data):
        self.store = copy.deepcopy(data)

    def capture(self, text, diary_range=(1, 40)):
        return self.scope["_capture_openrouter_diary"]("session", diary_range, text)

    def test_tail_is_saved_with_missing_or_damaged_closer(self):
        for suffix in ("-->", "--", ">", "]", "", "-->]\n```", "\n> ]"):
            with self.subTest(suffix=suffix):
                self.store = {"items": []}
                reply = "正常回复。\n<!--diary-segment:#1-#40\n日记。\n第二段！" + suffix
                self.assertEqual(self.capture(reply), ("正常回复。", 40))
                item = self.store["items"][0]
                self.assertEqual(item["content"], "日记。\n第二段！")
                self.assertEqual(item["capture_mode"], "marker_tail")
                self.assertEqual((item["start_house"], item["end_house"]), (1, 40))

    def test_marker_spelling_and_missing_range_are_tolerated(self):
        for header in ("diary segment", "[DIARY_SEGMENT]", "<!--diary segment:",
                       "<!-- diary-segment:#1-#40", "diary segment: #1—#40"):
            with self.subTest(header=header):
                self.store = {"items": []}
                self.assertEqual(self.capture("回答。\n" + header + "\n日记。"),
                                 ("回答。", 40))
                self.assertEqual(self.store["items"][0]["content"], "日记。")

    def test_tail_keeps_quotes_emoji_and_unpunctuated_last_sentence(self):
        for body in ('她说：“喜欢。”', "我记住了。♥", "我记住了。( ˘ω˘ )", "末句没有句号"):
            with self.subTest(body=body):
                self.store = {"items": []}
                self.capture("回答\n<!--diary-segment:#1-#40\n" + body + "-->")
                self.assertEqual(self.store["items"][0]["content"], body)

    def test_everything_after_marker_including_an_early_closer_is_captured(self):
        self.capture("回答\n<!--diary-segment:#1-#40\n第一段。-->\n最后一段。")
        self.assertEqual(self.store["items"][0]["content"], "第一段。-->\n最后一段。")

    def test_no_marker_falls_back_to_same_checkpoint_reply_and_stays_visible(self):
        reply = "本轮正常回答。\n梗概：已经写好的日记，但没有标签。"
        self.assertEqual(self.capture(reply), (reply, 40))
        item = self.store["items"][0]
        self.assertEqual(item["content"], reply)
        self.assertEqual(item["capture_mode"], "full_reply")
        self.assertEqual(self.history["messages"][0]["timestamp"], item["start_time"])

    def test_empty_marker_body_also_saves_the_whole_reply(self):
        reply = "正常回答\n<!--diary-segment:#1-#40\n-->"
        self.assertEqual(self.capture(reply), (reply, 40))
        self.assertEqual(self.store["items"][0]["content"], reply)
        self.assertEqual(self.store["items"][0]["capture_mode"], "full_reply")

    def test_empty_response_or_unsolicited_marker_cannot_trigger_compaction(self):
        self.assertEqual(self.capture(" \n"), (" \n", 0))
        reply = "<!--diary-segment:#1-#40\n日记。-->"
        self.assertEqual(self.capture(reply, None), (reply, 0))
        self.assertEqual(self.store["items"], [])

    def test_range_comes_from_requested_checkpoint_not_model_output(self):
        self.capture("<!--diary-segment:#1-#99999\n日记。-->", (41, 80))
        item = self.store["items"][0]
        self.assertEqual((item["start_house"], item["end_house"]), (41, 80))

    def test_store_failure_cannot_authorize_a_raw_cut(self):
        self.scope["save_context_store"] = Mock(side_effect=OSError("disk full"))
        with self.assertRaises(OSError):
            self.capture("正常回答，作为兜底。")
        self.assertEqual(self.store["items"], [])

    def test_edited_checkpoint_is_not_overwritten(self):
        self.capture("首次完整回复。")
        self.store["items"][0]["content"] = "面板编辑后的日记。"
        self.capture("第二次不同的回复。")
        self.assertEqual(len(self.store["items"]), 1)
        self.assertEqual(self.store["items"][0]["content"], "面板编辑后的日记。")

    def test_prompt_only_occurs_on_round_21_41_61_81_without_catchup(self):
        due = self.scope["_find_due_diary_range"]
        for round_number in range(1, 100):
            house = round_number * 2 - 1
            expected = (house - 40, house - 1) if round_number in (21, 41, 61, 81) else None
            self.assertEqual(due("session", house, retry_missing=False), expected)

    def test_fallback_is_a_saved_checkpoint_for_legacy_missing_checks_too(self):
        self.capture("第21轮的整条回复。")
        self.assertIsNone(self.scope["_find_due_diary_range"]("session", 43))

    def test_existing_failed_checkpoint_uses_round_21_reply_not_round_20(self):
        self.history["messages"] = [
            {"role": "user" if n % 2 == 0 else "assistant", "content": f"MESSAGE_{n + 1}"}
            for n in range(43)
        ]
        self.history["messages"][41]["content"] = "已写好但没有标记的第21轮日记。"
        recovered = self.scope["_recover_openrouter_diaries"]("session")
        self.assertEqual(recovered, 40)
        self.assertEqual(self.store["items"][0]["content"], "已写好但没有标记的第21轮日记。")
        self.store["items"][0]["content"] = "面板已修改。"
        self.assertEqual(self.scope["_recover_openrouter_diaries"]("session"), 0)
        self.assertEqual(self.store["items"][0]["content"], "面板已修改。")

    def test_recovery_waits_for_checkpoint_answer_and_skips_voice_calls(self):
        self.history["messages"] = [
            {"role": "user" if n % 2 == 0 else "assistant", "content": f"MESSAGE_{n + 1}"}
            for n in range(41)
        ]
        recover = self.scope["_recover_openrouter_diaries"]
        self.assertEqual(recover("session"), 0)
        self.history["messages"].append({"role": "assistant", "content": "通话回复。"})
        self.history["messages"][40]["source"] = "voice_call"
        self.assertEqual(recover("session"), 0)
        self.assertEqual(self.store["items"], [])


if __name__ == "__main__":
    unittest.main()
