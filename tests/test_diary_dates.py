"""Verify manual diary dates and session archive dates without external services."""

import ast
import copy
from contextlib import chdir
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from pydantic import BaseModel


ROOT = Path(__file__).resolve().parents[1]
SGT = timezone(timedelta(hours=8))


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 4, 10, 20, tzinfo=SGT).astimezone(tz or SGT)


def load_functions(path, names, scope):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body
             if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name in names]
    for node in nodes:
        node.decorator_list.clear()
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)


class ManualDiaryDateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = {"BaseModel": BaseModel, "datetime": Clock, "SGT": SGT,
                      "HTTPException": HTTPException}
        load_functions(ROOT / "main.py", {"AdminDiaryCreate", "admin_create_diary"}, self.scope)

    async def create(self, **fields):
        payload = self.scope["AdminDiaryCreate"](title="手动 日记", content="正文", **fields)
        return await self.scope["admin_create_diary"](payload)

    async def test_selected_date_controls_filename_and_header(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            result = await self.create(date="2026-12-01")
            self.assertTrue(result["filename"].startswith("2026-12-01_10-20_"))
            text = (Path("claude_diary") / result["filename"]).read_text()
            self.assertIn("日期：2026-12-01 10:20", text)
            self.assertNotIn("2026-12-04", text)

    async def test_callers_without_a_date_keep_today_as_default(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            result = await self.create()
            self.assertTrue(result["filename"].startswith("2026-12-04_"))

    async def test_invalid_or_noncanonical_dates_do_not_write_files(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            for value in ("2026-02-30", "2026-12-1", "../2026-12-01", "2026-12-01T10:00"):
                with self.subTest(value=value), self.assertRaises(HTTPException) as raised:
                    await self.create(date=value)
                self.assertEqual(raised.exception.status_code, 400)
            self.assertEqual(list(Path(directory).iterdir()), [])


class SessionDiaryDateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = {"items": []}
        self.histories = {}
        self.client = Mock()
        self.client.post = AsyncMock(return_value=Mock(
            status_code=200, json=lambda: {"filename": "SAVED.md"}))
        manager = Mock(__aenter__=AsyncMock(return_value=self.client),
                       __aexit__=AsyncMock(return_value=False))
        self.scope = {
            "datetime": Clock, "SGT": SGT, "DIARY_SEGMENT_MESSAGES": 40,
            "load_history": lambda sid: self.histories.get(sid, {"messages": []}),
            "load_context_store": lambda: copy.deepcopy(self.store),
            "save_context_store": self.save,
            "log": logging.getLogger("test-diary-date"),
            "httpx": Mock(AsyncClient=Mock(return_value=manager)),
            "ADMIN_API": "https://example.test", "PALACE_SECRET": "test",
        }
        load_functions(ROOT / "cc_ws_gateway.py", {
            "_diary_written_time", "_session_diary_date", "_diary_segments_for_session",
            "_store_diary_segment", "_compose_diary_from_segments", "_archive_diary_segments",
        }, self.scope)

    def save(self, data):
        self.store = copy.deepcopy(data)

    def entry(self, start, end, stamp, *, archived=False, sid="session"):
        item = {"id": f"{sid}_{start}", "kind": "diary_segment", "source_session": sid,
                "start_house": start, "end_house": end, "created_at": stamp,
                "content": f"DIARY_{sid}_{start}", "archived": archived}
        self.store["items"].append(item)
        return item

    def history_reply(self, end, stamp, sid="session"):
        history = self.histories.setdefault(sid, {"messages": [{} for _ in range(125)]})
        history["messages"][end + 1] = {"role": "assistant", "timestamp": stamp}

    async def archive(self, sid="session"):
        result = await self.scope["_archive_diary_segments"](sid)
        self.assertTrue(result["ok"], result)
        return self.client.post.call_args.kwargs["json"]

    async def test_midnight_segments_all_archive_under_first_diary_day(self):
        self.entry(41, 80, "2026-12-04T00:10:00+08:00")
        self.entry(1, 40, "2026-12-03T23:30:00+08:00")
        self.entry(81, 120, "2026-12-04T01:00:00+08:00")
        payload = await self.archive()
        self.assertEqual(payload["date"], "2026-12-03")
        self.assertLess(payload["content"].index("DIARY_session_1\n"),
                        payload["content"].index("DIARY_session_41"))
        self.assertTrue(all(item["archived"] for item in self.store["items"]))

    async def test_later_archive_uses_first_diary_even_if_already_archived(self):
        self.entry(1, 40, "2026-12-03T23:30:00+08:00", archived=True)
        self.entry(41, 80, "2026-12-04T00:10:00+08:00")
        payload = await self.archive()
        self.assertEqual(payload["date"], "2026-12-03")
        self.assertNotIn("DIARY_session_1\n", payload["content"])

    async def test_deleted_first_panel_entry_still_uses_its_original_reply_day(self):
        self.entry(41, 80, "2026-12-04T00:10:00+08:00")
        self.history_reply(40, "2026-12-03T23:30:00+08:00")
        self.assertEqual((await self.archive())["date"], "2026-12-03")

    async def test_recovered_legacy_segment_uses_reply_time_not_recovery_day(self):
        self.entry(1, 40, "2026-12-04T10:00:00+08:00")
        self.history_reply(40, "2026-12-03T23:30:00+08:00")
        self.assertEqual((await self.archive())["date"], "2026-12-03")

    async def test_diary_reply_day_wins_over_session_and_summarized_messages_day(self):
        item = self.entry(1, 40, "2026-12-04T00:01:00+08:00")
        item["start_time"] = item["end_time"] = "2026-12-03T23:59:00+08:00"
        self.histories["session"] = {"meta": {"created_at": "2026-12-02"}, "messages": []}
        self.assertEqual((await self.archive())["date"], "2026-12-04")

    async def test_utc_timestamp_is_converted_to_china_calendar_day(self):
        self.entry(1, 40, "2026-12-03T16:30:00Z")
        self.assertEqual((await self.archive())["date"], "2026-12-04")

    async def test_sessions_have_independent_anchor_dates(self):
        self.entry(1, 40, "2026-12-01T23:00:00+08:00", sid="one")
        self.entry(1, 40, "2026-12-03T23:00:00+08:00", sid="two")
        self.assertEqual((await self.archive("two"))["date"], "2026-12-03")
        self.assertEqual((await self.archive("one"))["date"], "2026-12-01")

    async def test_missing_original_date_does_not_silently_archive_under_today(self):
        self.entry(1, 40, "invalid")
        result = await self.scope["_archive_diary_segments"]("session")
        self.assertFalse(result["ok"])
        self.client.post.assert_not_awaited()
        self.assertFalse(self.store["items"][0]["archived"])

    def test_recovered_storage_keeps_original_written_time_separate_from_created_at(self):
        self.history_reply(40, "2026-12-03T23:30:00+08:00")
        item = self.scope["_store_diary_segment"]("session", 1, 40, "正文")
        self.assertEqual(item["date"], "2026-12-03")
        self.assertEqual(item["written_at"], "2026-12-03T23:30:00+08:00")
        self.assertTrue(item["created_at"].startswith("2026-12-04"))


if __name__ == "__main__":
    unittest.main()
