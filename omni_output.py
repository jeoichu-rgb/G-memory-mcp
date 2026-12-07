"""Clean confirmed Omni reasoning-boundary duplicates before Claude stores them."""

import json
import re
from dataclasses import dataclass, field


THINK_CLOSE = "</think>"
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def clean_text(body: str) -> str:
    before, marker, after = body.partition(THINK_CLOSE)
    if not marker:
        return body
    if before.strip() and before.strip() == after.strip():
        return after.lstrip("\r\n")

    # Preserve the existing repair for an isolated repeated line within a reply.
    kept_lines = []
    fence = ""
    for line in body.splitlines(keepends=True):
        if match := _FENCE.match(line):
            marker, suffix = match.groups()
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not suffix.strip():
                fence = ""
        stripped = line.strip()
        if (not fence and len(kept_lines) >= 2 and stripped and stripped != THINK_CLOSE
                and kept_lines[-1].strip() == THINK_CLOSE
                and kept_lines[-2].strip() == stripped):
            del kept_lines[-2:]
        kept_lines.append(line)
    return "".join(kept_lines)


def clean_message(raw: bytes) -> bytes:
    """Handle a non-streaming Anthropic response with the same rule."""
    try:
        message = json.loads(raw)
    except (ValueError, UnicodeError):
        return raw
    if (not isinstance(message, dict) or message.get("type") != "message"
            or not isinstance(message.get("content"), list)):
        return raw
    changed = False
    for block in message["content"]:
        if not isinstance(block, dict) or block.get("type") != "text" or block.get("citations"):
            continue
        if isinstance(text := block.get("text"), str) and (cleaned := clean_text(text)) != text:
            block["text"] = cleaned
            changed = True
    return json.dumps(message, ensure_ascii=False).encode() if changed else raw


async def sse_frames(lines):
    """Yield complete SSE frames, including comments and empty separators."""
    frame = []
    async for line in lines:
        if line:
            frame.append(line)
            continue
        yield _read_frame(frame, "\n\n" if frame else "\n")
        frame = []
    if frame:
        yield _read_frame(frame, "\n")


def _read_frame(lines, ending):
    data = "\n".join(line[5:].removeprefix(" ") for line in lines if line.startswith("data:"))
    try:
        event = json.loads(data) if data else None
    except ValueError:
        event = None
    return ("\n".join(lines) + ending).encode(), event if isinstance(event, dict) else None


def _sse(event):
    data = json.dumps(event, ensure_ascii=False)
    return f"event: {event['type']}\ndata: {data}\n\n".encode()


@dataclass
class _TextBlock:
    index: int
    start: dict
    frames: list[bytes] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    def finish(self, stop):
        original = "".join(self.parts)
        cleaned = clean_text(original)
        if cleaned == original:
            return [*self.frames, stop], False
        start = self.frames[0]
        if self.start["content_block"]["text"]:
            block = {**self.start["content_block"], "text": ""}
            start = _sse({**self.start, "content_block": block})
        delta = _sse({"type": "content_block_delta", "index": self.index,
                      "delta": {"type": "text_delta", "text": cleaned}})
        return [start, delta, stop], True


class TextBlockFilter:
    """Delay text until its block closes. Pass thinking and tools through live."""

    def __init__(self):
        self.block = None
        self.repaired_blocks = 0

    def flush(self):
        block, self.block = self.block, None
        return block.frames if block else []

    def feed(self, frame, event):
        if event is None:
            # An SSE comment is a heartbeat. Malformed data ends a candidate.
            if not any(line.startswith(b"data:") for line in frame.splitlines()):
                return [frame]
            return [*self.flush(), frame]

        event_type = event.get("type")
        index = event.get("index")
        if event_type == "ping":
            return [frame]
        if self.block and self.block.index == index:
            delta = event.get("delta") or {}
            if event_type == "content_block_delta" and delta.get("type") == "text_delta":
                if isinstance(text := delta.get("text"), str):
                    self.block.frames.append(frame)
                    self.block.parts.append(text)
                    return []
            if event_type == "content_block_stop":
                frames, changed = self.block.finish(frame)
                self.block = None
                self.repaired_blocks += changed
                return frames

        frames = self.flush()
        block = event.get("content_block") or {}
        if (event_type == "content_block_start" and isinstance(index, int)
                and block.get("type") == "text" and not block.get("citations")
                and isinstance(text := block.get("text"), str)):
            self.block = _TextBlock(index, event, [frame], [text])
            return frames
        return [*frames, frame]
