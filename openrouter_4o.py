"""Translate the existing Claude agent wire protocol for the pinned OR 4o route.

History, MCP execution, diary compaction and background jobs stay in Claude Code.
Cache markers remain in local snapshots for KAL prefix selection, but are never
sent to GPT-4o: its upstream cache is automatic, with no configurable 1h TTL.
"""
import copy
import json
import uuid

MODEL = "openai/gpt-4o-2024-11-20"


def is_4o(model):
    return str(model or "").removeprefix("openrouter:").lstrip("~") == MODEL


def _content(value):
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    result = []
    for block in value or []:
        kind = block.get("type")
        if kind == "text":
            result.append({"type": "text", "text": block["text"]})
        elif kind == "image":
            src = block["source"]
            url = (src["url"] if src.get("type") == "url" else
                   f"data:{src['media_type']};base64,{src['data']}")
            result.append({"type": "image_url", "image_url": {"url": url}})
        elif kind in ("thinking", "redacted_thinking", "tool_use", "tool_result"):
            continue
        else:
            raise ValueError(f"4o does not support Claude content block: {kind}")
    return result


def chat_payload(payload):
    """Create Chat Completions input without mutating a prepared KAL snapshot."""
    messages = []
    if payload.get("system"):
        messages.append({"role": "system", "content": _content(payload["system"])})
    for message in payload.get("messages", []):
        blocks = message.get("content", [])
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if message["role"] == "assistant":
            out = {"role": "assistant", "content": _content(blocks) or None}
            calls = [{"id": b["id"], "type": "function", "function": {
                "name": b["name"], "arguments": json.dumps(b.get("input", {}), ensure_ascii=False),
            }} for b in blocks if b.get("type") == "tool_use"]
            if calls:
                out["tool_calls"] = calls
            if out["content"] or calls:
                messages.append(out)
        else:
            # Tool results must precede the next user message in OpenAI format.
            for block in blocks:
                if block.get("type") == "tool_result":
                    content = _content(block.get("content", ""))
                    messages.append({"role": "tool", "tool_call_id": block["tool_use_id"],
                                     "content": content or ""})
            content = _content(blocks)
            if content:
                messages.append({"role": "user", "content": content})
    out = {"model": MODEL, "messages": messages,
           "stream": bool(payload.get("stream")),
           "max_tokens": min(int(payload.get("max_tokens", 16384)), 16384)}
    for key in ("temperature", "top_p", "session_id"):
        if key in payload:
            out[key] = payload[key]
    if payload.get("stop_sequences"):
        out["stop"] = payload["stop_sequences"]
    out["provider"] = {"only": ["openai"], "allow_fallbacks": False}
    if payload.get("session_id"):
        out["prompt_cache_key"] = payload["session_id"]
    if payload.get("tools"):
        tools = []
        for tool in payload["tools"]:
            if "input_schema" not in tool:
                raise ValueError(f"4o requires a function schema for tool: {tool.get('name')}")
            tools.append({"type": "function", "function": {
                "name": tool["name"], "description": tool.get("description", ""),
                "parameters": copy.deepcopy(tool["input_schema"]),
            }})
        out["tools"] = tools
        choice = payload.get("tool_choice", {})
        kind = choice.get("type", "auto")
        out["tool_choice"] = ({"type": "function", "function": {"name": choice["name"]}}
                              if kind == "tool" else {"any": "required"}.get(kind, kind))
        if choice.get("disable_parallel_tool_use"):
            out["parallel_tool_calls"] = False
    if out["stream"]:
        out["stream_options"] = {"include_usage": True}
    return out


def anthropic_usage(usage):
    usage = usage or {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
    return {"input_tokens": max(0, (usage.get("prompt_tokens", 0) or 0) - cached),
            "output_tokens": usage.get("completion_tokens", 0) or 0,
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def stop_reason(reason):
    if reason == "content_filter":
        raise ValueError("4o response stopped by upstream content filter")
    return {"tool_calls": "tool_use", "length": "max_tokens", "stop": "end_turn"}.get(reason, "end_turn")


def message_response(data):
    if data.get("error"):
        raise ValueError(str(data["error"]))
    if not data.get("choices"):
        raise ValueError("4o returned no choices")
    choice = data["choices"][0]
    message = choice["message"]
    content = []
    if message.get("content") or message.get("refusal"):
        content.append({"type": "text", "text": message.get("content") or message["refusal"]})
    for call in message.get("tool_calls") or []:
        fn = call["function"]
        content.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                        "input": json.loads(fn.get("arguments") or "{}")})
    return {"id": data.get("id", "msg_" + uuid.uuid4().hex), "type": "message",
            "role": "assistant", "model": MODEL, "content": content,
            "stop_reason": stop_reason(choice.get("finish_reason")), "stop_sequence": None,
            "usage": anthropic_usage(data.get("usage"))}


def _event(kind, **data):
    return (f"event: {kind}\ndata: " + json.dumps({"type": kind, **data}, ensure_ascii=False) + "\n\n").encode()


async def message_stream(lines):
    """Stream text immediately; assemble fragmented parallel tool calls safely.

    Finish only after the trailing usage chunk, so transcript/cache billing is
    correct. A broken upstream stream emits an error, never a successful stop.
    """
    started = False
    text_open = False
    calls = {}
    usage = {}
    finish = None
    done = False
    try:
        async for line in lines:
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                done = True
                break
            data = json.loads(raw)
            if data.get("error"):
                raise ValueError(str(data["error"]))
            if not started:
                started = True
                yield _event("message_start", message={
                    "id": data.get("id", "msg_" + uuid.uuid4().hex), "type": "message",
                    "role": "assistant", "model": MODEL, "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": anthropic_usage(None)})
            if data.get("usage"):
                usage = data["usage"]
            for choice in data.get("choices", []):
                delta = choice.get("delta") or {}
                text = delta.get("content") or delta.get("refusal")
                if text:
                    if not text_open:
                        text_open = True
                        yield _event("content_block_start", index=0, content_block={"type": "text", "text": ""})
                    yield _event("content_block_delta", index=0, delta={"type": "text_delta", "text": text})
                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part["index"], {"id": "", "name": "", "arguments": ""})
                    call["id"] += part.get("id") or ""
                    fn = part.get("function") or {}
                    call["name"] += fn.get("name") or ""
                    call["arguments"] += fn.get("arguments") or ""
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
        if not started or not finish or not done:
            raise ValueError("4o upstream stream ended before completion")
        reason = stop_reason(finish)
        index = 0
        if text_open:
            yield _event("content_block_stop", index=index)
            index += 1
        for _, call in sorted(calls.items()):
            if not call["id"] or not call["name"]:
                raise ValueError("4o returned an incomplete tool call")
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("4o tool arguments must be an object")
            yield _event("content_block_start", index=index, content_block={
                "type": "tool_use", "id": call["id"], "name": call["name"], "input": {}})
            yield _event("content_block_delta", index=index, delta={
                "type": "input_json_delta", "partial_json": json.dumps(args, ensure_ascii=False)})
            yield _event("content_block_stop", index=index)
            index += 1
        yield _event("message_delta", delta={"stop_reason": reason, "stop_sequence": None},
                     usage=anthropic_usage(usage))
        yield _event("message_stop")
    except Exception as exc:
        yield _event("error", error={"type": "api_error", "message": str(exc)})
