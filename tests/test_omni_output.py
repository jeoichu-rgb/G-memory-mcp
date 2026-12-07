import ast
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from fastapi.responses import StreamingResponse

from omni_output import THINK_CLOSE, TextBlockFilter, clean_message, clean_text, sse_frames


GATEWAY = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"
ANSWER = "第一段。\n\n第二段。\n\n第三段。"
DUPLICATE = ANSWER + "\n</think>\n" + ANSWER


def event(kind, **fields):
    data = json.dumps({"type": kind, **fields}, ensure_ascii=False)
    return f"event: {kind}\ndata: {data}\r\n\r\n".encode()


def start(index, kind, **fields):
    return event("content_block_start", index=index, content_block={"type": kind, **fields})


def delta(index, kind, **fields):
    return event("content_block_delta", index=index, delta={"type": kind, **fields})


def stop(index):
    return event("content_block_stop", index=index)


class SplitStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        for i in range(0, len(self.body), 7):
            yield self.body[i:i + 7]


class OmniOutputTests(unittest.IsolatedAsyncioTestCase):
    async def run_proxy(self, reply, content_type="text/event-stream", status=200):
        requests = []

        def upstream(request):
            requests.append(json.loads(request.content))
            return httpx.Response(status, headers={"content-type": content_type}, stream=SplitStream(reply))

        client = httpx.AsyncClient(base_url="http://llama", transport=httpx.MockTransport(upstream))
        session = SimpleNamespace(id="test", model="omni", _current_thinking="", _thunder_thinking_send=AsyncMock())
        history = [{"role": "user", "content": "以前的历史"}, {"role": "assistant", "content": "以前的回答"}]
        payload = {"messages": history, "stream": content_type == "text/event-stream"}
        scope = {
            "Request": object, "StreamingResponse": StreamingResponse, "httpx": httpx,
            "_thunder_request_authorized": lambda _: True, "sessions": {"test": session},
            "_api_request_gateway_session_id": "test", "_thunder_read_paths": set(),
            "_thunder": SimpleNamespace(status="on", client=lambda: client),
            "THUNDER_MODEL_ROUTE": "omni", "THUNDER_MODEL_ID": "omni", "log": Mock(),
            "TextBlockFilter": TextBlockFilter, "sse_frames": sse_frames,
            "THINK_CLOSE": THINK_CLOSE, "clean_message": clean_message,
        }
        handler = next(node for node in ast.parse(GATEWAY.read_text()).body
                       if isinstance(node, ast.AsyncFunctionDef) and node.name == "thunder_model_proxy")
        handler.decorator_list = []
        exec(compile(ast.Module(body=[handler], type_ignores=[]), str(GATEWAY), "exec"), scope)
        response = await scope[handler.name]("messages", SimpleNamespace(method="POST", json=AsyncMock(return_value=payload)))
        wire = b"".join([chunk async for chunk in response.body_iterator])
        self.assertEqual(requests[0]["messages"], history)
        self.assertNotIn("cache_prompt", requests[0])
        self.assertTrue(client.is_closed)
        return wire, session, scope["log"]

    async def test_before_claude_code_even_when_boundary_crosses_deltas(self):
        reply = (event("message_start") + start(0, "thinking", thinking="")
                 + delta(0, "thinking_delta", thinking="真实思考") + stop(0)
                 + start(1, "text", text="") + delta(1, "text_delta", text=ANSWER + "\n</th")
                 + b": heartbeat\r\n\r\n" + delta(1, "text_delta", text="ink>\n" + ANSWER)
                 + stop(1) + event("message_delta", usage={"cache_read_input_tokens": 61000})
                 + event("message_stop"))
        output, session, log = await self.run_proxy(reply)
        self.assertNotIn(b"</think>", output)
        self.assertEqual([line.get("delta", {}).get("text") for line in self.events(output)
                          if line.get("delta", {}).get("type") == "text_delta"], [ANSWER])
        self.assertIn(b": heartbeat\n\n", output)
        self.assertIn(b'"cache_read_input_tokens": 61000', output)
        self.assertEqual(session._current_thinking, "真实思考")
        self.assertEqual(log.info.call_args.args[-1], 1)

    async def test_preserves_clean_text_tool_calls_and_incomplete_blocks(self):
        reply = (start(0, "text", text="") + delta(0, "text_delta", text="文件已找到") + stop(0)
                 + start(1, "tool_use", id="tool1", name="Read", input={})
                 + delta(1, "input_json_delta", partial_json='{"file_path":"/tmp/demo"}') + stop(1)
                 + start(2, "text", text="") + delta(2, "text_delta", text=DUPLICATE))
        output, _, _ = await self.run_proxy(reply)
        self.assertEqual(output, reply.replace(b"\r\n", b"\n"))

    async def test_json_response_uses_same_rule_without_touching_usage(self):
        original = {"type": "message", "content": [{"type": "text", "text": DUPLICATE}],
                    "usage": {"cache_read_input_tokens": 61000}}
        raw = json.dumps(original).encode()
        output, _, _ = await self.run_proxy(raw, content_type="application/json")
        self.assertEqual(json.loads(output), {**original, "content": [{"type": "text", "text": ANSWER}]})
        error, _, _ = await self.run_proxy(raw, content_type="application/json", status=500)
        self.assertEqual(error, raw)

    def test_only_known_duplicates_are_removed(self):
        self.assertEqual(clean_text(DUPLICATE), ANSWER)
        self.assertEqual(clean_text("开头\n同一句\n</think>\n同一句\n结尾"), "开头\n同一句\n结尾")
        for text in ("不同的前文\n</think>\n不同的后文", "`</think>` 是一个结束标签。", "重复\n重复",
                     "```text\n同一句\n</think>\n同一句\n```"):
            self.assertEqual(clean_text(text), text)

    @staticmethod
    def events(wire):
        return [json.loads(line[5:]) for line in wire.splitlines() if line.startswith(b"data:")]
