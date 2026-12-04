"""Translate the existing Claude agent wire protocol for the pinned OR 4o route.

History, MCP execution, diary compaction and background jobs stay in Claude Code.
Cache markers remain in local snapshots for KAL prefix selection, but are never
sent to GPT-4o: its upstream cache is automatic, with no configurable 1h TTL.
"""
import copy
import hashlib
import json
import os
import uuid
from collections import OrderedDict

MODEL = "openai/gpt-4o-2024-11-20"

# Store fingerprints only, bounded across sessions. No prompt text is retained.
_cache_request_history = OrderedDict()


def is_4o(model):
    return str(model or "").removeprefix("openrouter:").lstrip("~") == MODEL


def _system_content(value):
    """Drop Claude-only billing telemetry, never instructions or user text.

    Some CLI builds put a rotating cch nonce before the entire stable prefix.
    Keep the original payload/snapshot intact, and normalize the 4o wire only.
    """
    blocks = _content(value)
    result = []
    for block in blocks:
        if block["type"] == "text":
            text = "".join(line for line in block["text"].splitlines(keepends=True)
                           if not line.lstrip().startswith("x-anthropic-billing-header:"))
            if text.strip():
                result.append({"type": "text", "text": text})
        else:
            result.append(block)
    return result


def cache_diagnostics(original, wire, session_key=None):
    """Return sizes/hashes only; never log instructions, chat text or keys."""
    def fingerprint(value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()[:20]
    messages = wire.get("messages", [])
    system = [m for m in messages if m.get("role") == "system"]
    first = next((m for m in messages if m.get("role") != "system"), None)
    blocks = _content(original.get("system", []))
    stripped = sum(line.lstrip().startswith("x-anthropic-billing-header:")
                   for block in blocks if block["type"] == "text"
                   for line in block["text"].splitlines())
    result = {"system_hash": fingerprint(system), "tools_hash": fingerprint(wire.get("tools", [])),
            "first_message_hash": fingerprint(first),
            "original_system_hash": fingerprint(original.get("system")),
            "billing_header_lines_removed": stripped, "message_count": len(messages)}

    def wire_fingerprint(value):
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return {"hash": hashlib.sha256(raw).hexdigest()[:20], "bytes": len(raw)}

    signatures = []
    for message in messages:
        content = message.get("content")
        content_blocks = content if isinstance(content, list) else [content]
        signatures.append({
            **wire_fingerprint(message), "role": message.get("role"),
            "metadata_hash": wire_fingerprint({
                k: v for k, v in message.items() if k != "content"
            })["hash"],
            "blocks": [wire_fingerprint(block) for block in content_blocks],
        })
    parameters = {k: wire_fingerprint(v)["hash"] for k, v in wire.items()
                  if k not in ("messages", "tools")}
    current = {
        "messages": signatures,
        "tools": wire_fingerprint(wire.get("tools", [])),
        "parameters": parameters,
        "top_level_fields": list(wire),
    }
    result.update({
        "diagnostics_version": 2,
        "wire_body": wire_fingerprint(wire),
        "system_wire": wire_fingerprint(system),
        "tools_wire": current["tools"],
        "message_signatures": signatures,
        "parameter_hashes": parameters,
        "wire_top_level_fields": current["top_level_fields"],
    })
    previous = _cache_request_history.get(session_key) if session_key else None
    if previous is None:
        result["history_relation"] = "first_request"
    else:
        old_messages = previous["messages"]
        common = 0
        for old, new in zip(old_messages, signatures):
            if old["hash"] != new["hash"]:
                break
            common += 1
        relation = ("changed" if common < min(len(old_messages), len(signatures))
                    else "append_only" if len(signatures) > len(old_messages)
                    else "truncated" if len(signatures) < len(old_messages)
                    else "identical")
        result.update({
            "history_relation": relation,
            "previous_message_count": len(old_messages),
            "unchanged_leading_messages": common,
            "unchanged_leading_message_json_bytes": sum(
                m["bytes"] for m in signatures[:common]),
            "tools_wire_changed": previous["tools"] != current["tools"],
            "changed_parameters": sorted(
                k for k in previous["parameters"].keys() | parameters.keys()
                if previous["parameters"].get(k) != parameters.get(k)),
            "top_level_order_changed": previous["top_level_fields"] != current["top_level_fields"],
        })
        if relation == "changed":
            old, new = old_messages[common], signatures[common]
            shared_blocks = 0
            for old_block, new_block in zip(old["blocks"], new["blocks"]):
                if old_block["hash"] != new_block["hash"]:
                    break
                shared_blocks += 1
            result.update({
                "first_changed_message_1based": common + 1,
                "first_changed_message_role": new["role"],
                "message_metadata_changed": old["metadata_hash"] != new["metadata_hash"],
                "unchanged_leading_blocks_in_changed_message": shared_blocks,
            })
    if session_key:
        _cache_request_history[session_key] = current
        _cache_request_history.move_to_end(session_key)
        while len(_cache_request_history) > 64:
            _cache_request_history.popitem(last=False)
    return result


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
        system = _system_content(payload["system"])
        if system:
            messages.append({"role": "system", "content": system})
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
    # An explicit route-specific setting overrides the incoming sampling value.
    temperature = os.getenv("OPENROUTER_4O_TEMPERATURE", "").strip()
    if temperature:
        try:
            value = float(temperature)
        except ValueError as exc:
            raise ValueError("OPENROUTER_4O_TEMPERATURE must be a number from 0 to 2") from exc
        if not 0 <= value <= 2:
            raise ValueError("OPENROUTER_4O_TEMPERATURE must be a number from 0 to 2")
        out["temperature"] = value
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


async def message_stream(lines, on_usage=None):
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
    generation_id = None
    usage_seen = False
    try:
        async for line in lines:
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                done = True
                break
            data = json.loads(raw)
            generation_id = data.get("id") or generation_id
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
                usage_seen = True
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
        if on_usage is not None:
            try:
                on_usage(usage if usage_seen else None, generation_id)
            except Exception:
                pass  # Diagnostics must not turn a completed response into a failure.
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
