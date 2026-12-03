import ast
import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi.responses import JSONResponse, StreamingResponse
from openrouter_4o import MODEL, is_4o, chat_payload, message_response, message_stream, anthropic_usage
from openrouter_cache import OpenRouterCacheConfig, prepare_openrouter_payload, build_keepalive_payload


def payload(stream=True):
    return {"model": MODEL, "stream": stream, "max_tokens": 32000,
            "system": [{"type": "text", "text": "system"}],
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "max"},
            "tools": [{"name": "palace", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "hello"},
                         {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
                         {"role": "user", "content": "next"}]}


CONFIG = OpenRouterCacheConfig("test-session", "1h", ("anthropic",), True, "http://proxy", "https://openrouter.ai/api")


class FourOTests(unittest.TestCase):
    def test_tool_roundtrip_and_image_and_no_anthropic_wire_parameters(self):
        source = payload()
        source["messages"] += [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "palace", "input": {"cmd": "read"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": [{"type": "text", "text": "result"}]},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
                {"type": "text", "text": "look"}]}]
        prepared, _ = prepare_openrouter_payload(source, CONFIG)
        original = copy.deepcopy(prepared)
        wire = chat_payload(prepared)
        self.assertEqual(prepared, original)
        self.assertEqual(wire["provider"]["only"], ["openai"])
        self.assertEqual(wire["max_tokens"], 16384)
        self.assertEqual(wire["prompt_cache_key"], "test-session")
        self.assertNotIn("thinking", wire)
        self.assertNotIn("cache_control", json.dumps(wire))
        self.assertEqual(wire["messages"][-2]["role"], "tool")
        self.assertEqual(wire["messages"][-1]["content"][0]["image_url"]["url"], "data:image/png;base64,AAA")
        result = message_response({"choices": [{"message": {"tool_calls": wire["messages"][-3]["tool_calls"]}, "finish_reason": "tool_calls"}]})
        self.assertEqual(result["content"][0]["input"], {"cmd": "read"})
        self.assertEqual(result["stop_reason"], "tool_use")

    def test_keepalive_uses_existing_prefix_policy_then_converts(self):
        prepared, _ = prepare_openrouter_payload(payload(), CONFIG)
        ping = build_keepalive_payload(prepared)
        ping["max_tokens"] = 8
        wire = chat_payload(ping)
        self.assertFalse(wire["stream"])
        self.assertEqual(wire["max_tokens"], 8)
        self.assertNotIn("stream_options", wire)
        self.assertEqual(wire["messages"][-2]["content"][0]["text"], "reply")
        self.assertIn("cache-keepalive", wire["messages"][-1]["content"][0]["text"])

    def test_usage_does_not_double_count_cached_input(self):
        usage = anthropic_usage({"prompt_tokens": 10000, "completion_tokens": 100,
                                 "prompt_tokens_details": {"cached_tokens": 9000}})
        self.assertEqual(usage, {"input_tokens": 1000, "output_tokens": 100,
                                 "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 0})


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def events(self, chunks, done=True):
        async def lines():
            yield ": OPENROUTER PROCESSING"
            for chunk in chunks:
                yield "data: " + json.dumps(chunk)
            if done:
                yield "data: [DONE]"
        return [json.loads(item.decode().split("data: ", 1)[1]) async for item in message_stream(lines())]

    async def test_parallel_fragmented_tools_and_trailing_usage(self):
        events = await self.events([
            {"id": "gen", "choices": [{"delta": {"content": "hello"}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 1, "id": "b", "function": {"name": "two", "arguments": "{\"y\":"}},
                {"index": 0, "id": "a", "function": {"name": "one", "arguments": "{\"x\":"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "1}"}},
                {"index": 1, "function": {"arguments": "2}"}}]}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 2000, "completion_tokens": 30,
                                       "prompt_tokens_details": {"cached_tokens": 1024}}}])
        starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
        self.assertEqual([b.get("name") for b in starts], [None, "one", "two"])
        self.assertEqual(events[-2]["usage"]["input_tokens"], 976)
        self.assertEqual(events[-2]["delta"]["stop_reason"], "tool_use")
        self.assertEqual(events[-1]["type"], "message_stop")

    async def test_truncated_stream_and_upstream_errors_never_report_success(self):
        for chunks, done in [([{ "choices": [{"delta": {"content": "partial"}}]}], False),
                             ([{"error": {"message": "failure"}}], True),
                             ([{"choices": [{"delta": {}, "finish_reason": "content_filter"}]}], True)]:
            events = await self.events(chunks, done)
            self.assertEqual(events[-1]["type"], "error")
            self.assertNotIn("message_stop", [e["type"] for e in events])


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_converts_request_stream_and_keeps_local_snapshot(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "cc_ws_gateway.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "openrouter_cache_proxy")
        fn.decorator_list = []
        sent = []
        async def upstream(request):
            sent.append(request)
            data = {"id": "test", "choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}
            return httpx.Response(200, content=("data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n").encode(),
                                  headers={"content-type": "text/event-stream", "content-length": "999"})
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        snapshots = {}
        scope = dict(Request=object, JSONResponse=JSONResponse, StreamingResponse=StreamingResponse,
                     httpx=SimpleNamespace(AsyncClient=lambda **kw: client, Timeout=httpx.Timeout),
                     json=json, hmac=__import__("hmac"), os=__import__("os"), time_mod=__import__("time"),
                     replace=replace, log=SimpleNamespace(info=lambda *a: None),
                     _openrouter_proxy_secret=lambda: "secret", _openrouter_api_key=lambda: "key",
                     _api_request_job=None, _api_request_gateway_session_id="s", _current_api_sticky_id=lambda: "sticky",
                     sessions={"s": SimpleNamespace(model="openrouter:"+MODEL, api_adaptive_thinking=True)},
                     OPENROUTER_4O_MODEL=MODEL, OPENROUTER_CACHE_CONFIG=CONFIG,
                     is_4o=is_4o, four_o_chat_payload=chat_payload, four_o_message_stream=message_stream,
                     four_o_message_response=message_response, prepare_openrouter_payload=prepare_openrouter_payload,
                     _PROXY_HOP_HEADERS={"host", "content-length", "x-g-memory-proxy-secret"}, api_diag=lambda *a, **k: None,
                     _api_keepalive_snapshots=snapshots, _record_api_request_success=lambda *a, **k: None)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "gateway", "exec"), scope)
        source = payload()
        request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(source).encode()), method="POST",
                                  headers={"content-type": "application/json", "x-g-memory-proxy-secret": "secret"},
                                  url=SimpleNamespace(query="beta=true"))
        response = await scope["openrouter_cache_proxy"]("v1/messages", request)
        output = b"".join([chunk async for chunk in response.body_iterator])
        self.assertIn(b"message_stop", output)
        self.assertNotIn("content-length", response.headers)
        self.assertEqual(str(sent[0].url), "https://openrouter.ai/api/v1/chat/completions")
        wire = json.loads(sent[0].content)
        self.assertEqual(wire["model"], MODEL)
        self.assertNotIn("thinking", wire)
        self.assertEqual(wire["provider"]["only"], ["openai"])
        snapshot = snapshots[("s", False)]["payload"]
        self.assertIsNotNone(build_keepalive_payload(snapshot))


if __name__ == "__main__":
    unittest.main()
