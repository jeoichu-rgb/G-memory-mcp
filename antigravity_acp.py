"""Async Antigravity ACP client used by the chat gateway and bridge.

The Antigravity CLI (`agy acp`) exposes an Agent Client Protocol server over
newline-delimited JSON-RPC on stdin/stdout.  In production the subprocess is
owned by the standalone :mod:`antigravity_acp_bridge` service; the gateway
speaks the same wire protocol over a Unix socket so gateway code reloads keep
the Antigravity process, loaded sessions, and prompt cache warm.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


log = logging.getLogger("cc-gw.antigravity")

ACP_STREAM_LIMIT = 16 * 1024 * 1024
DEFAULT_ANTIGRAVITY_CONTEXT_WINDOW = 1_048_576

ANTIGRAVITY_THOUGHT_SYSTEM_APPEND = (
    "[gateway-thought-channel]\n"
    "你当前在 Jeoi 的私人聊天前端（Antigravity ACP 通道）与她对话。\n"
    "因为底层服务端不会把你的原始中文思考链直接发给前端，请你在每一轮正式开口前"
    "（包括后台自主轮次如 patrol/pebbling/desire），先把脑子里刚刚真实转过的中文念头"
    "直接写进 <thought>...</thought> 标签里，紧接着在闭标签后写给她的正文。\n"
    "写法要求：\n"
    "- 全程中文，第一人称“我”，自然带上你的语气、吐槽、犹豫、小心思和颜文字/emoji，"
    "不要整理成给别人看的推理报告或第三人称总结。\n"
    "- 想几句写几句，长短随缘；不要在正文里提及或解释这个标签。\n"
    "- 例外：语音通话模式（消息含 [voice-call]）或连通性校验（要求只回复 OK）不要写 <thought> 标签。"
)

_THOUGHT_OPEN = "<thought>"
_THOUGHT_CLOSE = "</thought>"


class ThoughtStreamSplitter:
    """Streaming parser that splits leading <thought>...</thought> blocks from text."""

    def __init__(self) -> None:
        self._state = "start"  # start | thought | body
        self._buf = ""
        self._has_emitted_thought = False
        self._has_emitted_body = False

    def feed(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        thought_out: list[str] = []
        text_out: list[str] = []
        self._buf += chunk

        while self._buf:
            if self._state == "start":
                stripped = self._buf.lstrip(" \t\r\n")
                if not stripped:
                    # Wait for non-whitespace before deciding whether <thought> starts.
                    break
                if stripped.startswith(_THOUGHT_OPEN):
                    self._buf = stripped[len(_THOUGHT_OPEN):]
                    if self._buf.startswith("\r\n"):
                        self._buf = self._buf[2:]
                    elif self._buf.startswith("\n"):
                        self._buf = self._buf[1:]
                    if self._has_emitted_thought:
                        thought_out.append("\n")
                    self._state = "thought"
                    continue
                if _THOUGHT_OPEN.startswith(stripped):
                    # Partial prefix of "<thought>"; hold until more characters arrive.
                    break
                # Not a <thought> block — release buffered text to body immediately.
                self._state = "body"
                self._has_emitted_body = True
                text_out.append(self._buf)
                self._buf = ""
                break

            if self._state == "thought":
                close_idx = self._buf.find(_THOUGHT_CLOSE)
                if close_idx != -1:
                    piece = self._buf[:close_idx]
                    if piece:
                        thought_out.append(piece)
                        self._has_emitted_thought = True
                    rest = self._buf[close_idx + len(_THOUGHT_CLOSE):]
                    rest = rest.lstrip("\r\n")
                    self._buf = rest
                    self._state = "body"
                    if self._buf:
                        self._has_emitted_body = True
                        text_out.append(self._buf)
                        self._buf = ""
                    break
                # Keep tail long enough to catch a split closing tag across chunks.
                keep = len(_THOUGHT_CLOSE) - 1
                if len(self._buf) > keep:
                    emit = self._buf[:-keep]
                    thought_out.append(emit)
                    self._has_emitted_thought = True
                    self._buf = self._buf[-keep:]
                break

            # body state
            self._has_emitted_body = True
            text_out.append(self._buf)
            self._buf = ""
            break

        return "".join(thought_out), "".join(text_out)

    def on_tool_call(self) -> tuple[str, str]:
        """Flush buffered fragments and allow a fresh <thought> block after tool use."""
        thought_delta, text_delta = self.flush()
        self._state = "start"
        return thought_delta, text_delta

    def flush(self) -> tuple[str, str]:
        if not self._buf:
            return "", ""
        buf = self._buf
        self._buf = ""
        if self._state == "thought":
            self._has_emitted_thought = True
            return buf, ""
        self._state = "body"
        self._has_emitted_body = True
        return "", buf


def strip_thought_tags(text: str) -> tuple[str, str]:
    """Extract all <thought>...</thought> blocks from a complete reply string."""
    splitter = ThoughtStreamSplitter()
    t1, b1 = splitter.feed(text or "")
    t2, b2 = splitter.flush()
    return (t1 + t2).strip(), (b1 + b2).strip()

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class AntigravityAcpError(RuntimeError):
    """ACP process or JSON-RPC error."""


class AntigravityModelUnavailable(AntigravityAcpError):
    """The account did not activate the requested Antigravity model."""


@dataclass(slots=True)
class AntigravityPromptResult:
    stop_reason: str
    usage: dict[str, Any]
    raw: dict[str, Any]


def _config_options(result: dict[str, Any]) -> list[dict[str, Any]]:
    options = result.get("configOptions")
    if options is None:
        options = result.get("config_options")
    return options if isinstance(options, list) else []


def _option_id(option: dict[str, Any]) -> str:
    return str(option.get("id") or option.get("configId") or "")


def _option_current(option: dict[str, Any]) -> str:
    value = option.get("currentValue", option.get("current", option.get("value", "")))
    if isinstance(value, dict):
        value = value.get("value") or value.get("id") or value.get("model_uid") or ""
    return str(value)


def find_config_option(result: dict[str, Any], category: str) -> dict[str, Any] | None:
    """Return an ACP config option by id/category, tolerating schema aliases."""
    wanted = category.casefold().replace("-", "_")
    for option in _config_options(result):
        labels = {
            str(option.get("id") or ""),
            str(option.get("category") or ""),
            str(option.get("type") or ""),
            str(option.get("label") or ""),
        }
        normalized = {
            label.casefold().replace("-", "_").replace(" ", "_")
            for label in labels if label
        }
        if wanted in normalized:
            return option
    return None


def normalize_session_update(params: dict[str, Any]) -> dict[str, Any]:
    """Flatten ACP's standard session/update envelope."""
    update = params.get("update")
    if isinstance(update, dict):
        flat = dict(update)
        if "sessionId" not in flat and params.get("sessionId"):
            flat["sessionId"] = params["sessionId"]
        return flat
    return dict(params)


def cache_read_tokens(usage: dict[str, Any]) -> int | None:
    """Return cached read token count, distinguishing 0 from missing telemetry."""
    for key in (
        "cachedReadTokens",
        "cachedInputTokens",
        "cacheReadInputTokens",
        "cache_read_input_tokens",
        "cached_read_tokens",
        "cached_input_tokens",
    ):
        if usage.get(key) is not None:
            return int(usage[key])
    return None


def cache_write_tokens(usage: dict[str, Any]) -> int:
    for key in (
        "cachedWriteTokens",
        "cacheCreationInputTokens",
        "cache_creation_input_tokens",
        "cached_write_tokens",
    ):
        if usage.get(key) is not None:
            return int(usage[key])
    return 0


def extract_usage(update: dict[str, Any]) -> dict[str, Any]:
    """Normalize Antigravity's usage_update and result.usage payloads."""
    return {
        "context_used": int(update.get("used") or 0),
        "context_size": int(update.get("size") or 0),
        "input_tokens": int(
            update.get("inputTokens")
            or update.get("input_tokens")
            or 0
        ),
        "output_tokens": int(
            update.get("outputTokens")
            or update.get("output_tokens")
            or 0
        ),
        "thought_tokens": int(
            update.get("thoughtTokens")
            or update.get("thought_tokens")
            or 0
        ),
        "cached_input_tokens": cache_read_tokens(update),
        "cache_creation_input_tokens": cache_write_tokens(update),
    }


def build_prompt_blocks(
    text: str, attachments: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Convert gateway text + optional Anthropic-style attachments to ACP blocks."""
    blocks: list[dict[str, Any]] = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        btype = item.get("type")
        if btype == "image":
            source = item.get("source")
            if isinstance(source, dict) and source.get("data"):
                blocks.append({
                    "type": "image",
                    "mimeType": str(source.get("media_type") or "image/png"),
                    "data": str(source["data"]),
                })
            elif item.get("data"):
                blocks.append({
                    "type": "image",
                    "mimeType": str(item.get("mimeType") or "image/png"),
                    "data": str(item["data"]),
                })
    if text:
        blocks.append({"type": "text", "text": text})
    elif not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks


class AntigravityAcpClient:
    """One persistent `agy acp` process serving multiple Antigravity sessions."""

    def __init__(
        self,
        *,
        binary: str = "/root/.local/bin/agy",
        model: str = "gemini-4-neon",
        cwd: str = "/opt/G-memory-mcp",
        run_as_user: str = "",
        home: str = "/root",
        socket_path: str = "",
        turbo: bool = True,
        event_callback: EventCallback | None = None,
    ):
        self.binary = binary
        self.model = model
        self.cwd = cwd
        self.run_as_user = run_as_user
        self.home = home
        self.turbo = turbo
        self.socket_path = socket_path or os.getenv("ANTIGRAVITY_ACP_SOCKET", "")
        self._event_callback = event_callback
        self._proc: asyncio.subprocess.Process | None = None
        self._socket_reader: asyncio.StreamReader | None = None
        self._socket_writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._request_context: dict[int, tuple[str, str]] = {}
        self._callbacks: dict[str, EventCallback] = {}
        self._start_lock = asyncio.Lock()
        self._prompt_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        if self.socket_path:
            return (
                self._socket_writer is not None
                and not self._socket_writer.is_closing()
            )
        return self._proc is not None and self._proc.returncode is None

    def _command(self) -> list[str]:
        base = [self.binary, "acp"]
        if self.turbo:
            base.append("--dangerously-skip-permissions")
        is_root = getattr(os, "geteuid", lambda: -1)() == 0
        if self.run_as_user and is_root and self.run_as_user != "root":
            return ["sudo", "-H", "-u", self.run_as_user, *base]
        return base

    async def start(self) -> None:
        async with self._start_lock:
            if self.running:
                return
            if self.socket_path:
                last_error: OSError | None = None
                for attempt in range(20):
                    try:
                        reader, writer = await asyncio.open_unix_connection(
                            self.socket_path, limit=ACP_STREAM_LIMIT
                        )
                    except OSError as exc:
                        last_error = exc
                        if attempt == 19:
                            break
                        await asyncio.sleep(0.25)
                    else:
                        self._socket_reader = reader
                        self._socket_writer = writer
                        self._reader_task = asyncio.create_task(self._read_loop())
                        log.info(
                            "Connected to persistent Antigravity ACP bridge: %s",
                            self.socket_path,
                        )
                        return
                raise AntigravityAcpError(
                    f"Cannot connect to Antigravity ACP bridge {self.socket_path}: "
                    f"{last_error}"
                ) from last_error

            env = os.environ.copy()
            if self.home:
                env["HOME"] = self.home
                env["PATH"] = f"{self.home}/.local/bin:" + env.get("PATH", "")
            self._proc = await asyncio.create_subprocess_exec(
                *self._command(),
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=ACP_STREAM_LIMIT,
            )
            self._reader_task = asyncio.create_task(self._read_loop())
            self._stderr_task = asyncio.create_task(self._stderr_loop())
            try:
                await self.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "g-memory-mcp", "version": "1.0"},
                    },
                    timeout=30,
                )
            except Exception:
                await self.close()
                raise
            log.info(
                "Antigravity ACP started: model=%s turbo=%s",
                self.model, self.turbo,
            )

    async def close(self) -> None:
        writer, self._socket_writer = self._socket_writer, None
        self._socket_reader = None
        proc, self._proc = self._proc, None
        current = asyncio.current_task()
        if writer:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        for task in (self._reader_task, self._stderr_task):
            if task and task is not current:
                task.cancel()
        self._reader_task = self._stderr_task = None
        error = AntigravityAcpError(
            "Antigravity ACP bridge disconnected"
            if self.socket_path else "Antigravity ACP process closed"
        )
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _send(self, payload: dict[str, Any]) -> None:
        wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        if self.socket_path:
            if not self.running or not self._socket_writer:
                raise AntigravityAcpError("Antigravity ACP bridge is not connected")
            self._socket_writer.write(wire.encode("utf-8"))
            await self._socket_writer.drain()
            self._monitor_frame("send", payload, len(wire.encode("utf-8")))
            return
        if not self.running or not self._proc or not self._proc.stdin:
            raise AntigravityAcpError("Antigravity ACP is not running")
        self._proc.stdin.write(wire.encode("utf-8"))
        await self._proc.stdin.drain()
        self._monitor_frame("send", payload, len(wire.encode("utf-8")))

    def _monitor_frame(self, direction: str, message: dict[str, Any], size: int) -> None:
        method = message.get("method", "")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        request_id = message.get("id")
        pending_method, pending_session = self._request_context.get(request_id, ("", ""))
        update = params.get("update", params)
        update = update if isinstance(update, dict) else {}
        content = update.get("content")
        text = content.get("text", "") if isinstance(content, dict) else ""
        text = text if isinstance(text, str) else ""
        if method == "session/prompt":
            text = "".join(
                block.get("text", "") for block in params.get("prompt", [])
                if isinstance(block, dict) and block.get("type") == "text"
            )
        response = "result" in message or "error" in message
        if not (
            method in {"session/new", "session/load", "session/prompt"}
            or (response and pending_method in {"session/new", "session/load", "session/prompt"})
            or (method == "session/update" and size > 65536)
        ):
            return
        session_id = params.get("sessionId") or pending_session
        if response and isinstance(message.get("result"), dict):
            session_id = message["result"].get("sessionId") or session_id
        log.info(
            "AGY ACP monitor: direction=%s transport=%s method=%s request=%s "
            "session=%s update=%s bytes=%s text_sha256=%s outcome=%s",
            direction, "socket" if self.socket_path else "process",
            method or pending_method, request_id, session_id,
            update.get("sessionUpdate", ""), size,
            hashlib.sha256(text.encode("utf-8")).hexdigest()[:12] if text else "",
            "error" if "error" in message else ("ok" if response else "frame"),
        )

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float = 300
    ) -> dict[str, Any]:
        if not self.running and method != "initialize":
            await self.start()
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._request_context[request_id] = (method, str(params.get("sessionId") or ""))
        try:
            await self._send({
                "jsonrpc": "2.0", "id": request_id,
                "method": method, "params": params,
            })
            result = await asyncio.wait_for(future, timeout=timeout)
            return result if isinstance(result, dict) else {"value": result}
        finally:
            self._pending.pop(request_id, None)
            self._request_context.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        if not self.running:
            await self.start()
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def new_session(
        self,
        callback: EventCallback | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        system_prompt_append: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": self.cwd,
            "mcpServers": mcp_servers or [],
        }
        if system_prompt_append:
            params["_meta"] = {
                "antigravity": {
                    "systemPrompt": {"append": system_prompt_append}
                }
            }
        result = await self.request("session/new", params)
        session_id = str(result.get("sessionId") or result.get("session_id") or "")
        if not session_id:
            raise AntigravityAcpError("session/new did not return a sessionId")
        if callback:
            self._callbacks[session_id] = callback
        await self._configure_and_verify(session_id, result, target_model=model)
        return result

    async def load_session(
        self,
        session_id: str,
        callback: EventCallback | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        system_prompt_append: str | None = None,
    ) -> dict[str, Any]:
        if callback:
            self._callbacks[session_id] = callback
        params: dict[str, Any] = {
            "sessionId": session_id,
            "cwd": self.cwd,
            "mcpServers": mcp_servers or [],
        }
        if system_prompt_append:
            params["_meta"] = {
                "antigravity": {
                    "systemPrompt": {"append": system_prompt_append}
                }
            }
        result = await self.request("session/load", params)
        await self._configure_and_verify(session_id, result, target_model=model)
        return result

    async def _configure_and_verify(
        self,
        session_id: str,
        result: dict[str, Any],
        *,
        target_model: str | None = None,
    ) -> None:
        wanted_model = (target_model or self.model or "").strip()
        model_option = find_config_option(result, "model")
        if not model_option or not wanted_model:
            return
        current = _option_current(model_option)
        if current and wanted_model.casefold() != current.casefold():
            values = model_option.get("options") or model_option.get("values") or []
            available = []
            for value in values if isinstance(values, list) else []:
                if isinstance(value, dict):
                    available.append(str(value.get("value") or value.get("id") or ""))
                else:
                    available.append(str(value))
            if wanted_model in available:
                updated = await self.set_config(
                    session_id, _option_id(model_option), wanted_model
                )
                updated_option = find_config_option(updated, "model")
                updated_current = (
                    _option_current(updated_option) if updated_option else ""
                )
                if not updated_current or (
                    updated_current.casefold() == wanted_model.casefold()
                ):
                    return
                current = updated_current
            raise AntigravityModelUnavailable(
                f"Antigravity 实际启用的是 {current}，不是 {wanted_model}；"
                "当前账号可能未开放目标模型"
            )

    async def set_config(
        self, session_id: str, config_id: str, value: str
    ) -> dict[str, Any]:
        return await self.request(
            "session/set_config_option",
            {
                "sessionId": session_id,
                "configId": config_id,
                "value": value,
            },
            timeout=30,
        )

    async def set_effort(
        self, session_id: str, effort: str, config_result: dict[str, Any]
    ) -> bool:
        option = (
            find_config_option(config_result, "thought_level")
            or find_config_option(config_result, "effort")
            or find_config_option(config_result, "thinking")
        )
        if not option:
            return False
        values = option.get("options") or option.get("values") or []
        available: list[str] = []
        for value in values if isinstance(values, list) else []:
            if isinstance(value, dict):
                available.append(str(value.get("value") or value.get("id") or ""))
            else:
                available.append(str(value))
        aliases = {
            "low": ("low", "small"),
            "medium": ("medium", "med"),
            "high": ("high", "large"),
            "max": ("xhigh", "max", "maximum", "high"),
            "xhigh": ("xhigh", "max", "high"),
        }
        target = next(
            (candidate for candidate in aliases.get(effort, (effort,))
             if candidate in available),
            effort,
        )
        if available and target not in available:
            return False
        await self.set_config(session_id, _option_id(option), target)
        return True

    async def ensure_turbo_mode(
        self, session_id: str, config_result: dict[str, Any]
    ) -> bool:
        """Select the least-restrictive ACP execution mode when exposed."""
        option = find_config_option(config_result, "mode")
        if not option:
            return False
        values = option.get("options") or option.get("values") or []
        available: list[str] = []
        for value in values if isinstance(values, list) else []:
            if isinstance(value, dict):
                available.append(str(value.get("value") or value.get("id") or ""))
            else:
                available.append(str(value))
        for preferred in ("turbo", "auto", "accept-edits"):
            if preferred in available:
                if _option_current(option) != preferred:
                    await self.set_config(session_id, _option_id(option), preferred)
                return True
        return False

    async def prompt(
        self,
        session_id: str,
        text: str,
        callback: EventCallback | None = None,
        *,
        attachments: list[dict[str, Any]] | None = None,
    ) -> AntigravityPromptResult:
        async with self._prompt_lock:
            if callback:
                self._callbacks[session_id] = callback
            result = await self.request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": build_prompt_blocks(text, attachments),
                },
                timeout=900,
            )
        return AntigravityPromptResult(
            stop_reason=str(result.get("stopReason") or ""),
            usage=result.get("usage") if isinstance(result.get("usage"), dict) else {},
            raw=result,
        )

    async def cancel(self, session_id: str) -> None:
        await self.notify("session/cancel", {"sessionId": session_id})

    def forget(self, session_id: str) -> None:
        self._callbacks.pop(session_id, None)

    async def _dispatch(self, params: dict[str, Any]) -> None:
        update = normalize_session_update(params)
        session_id = str(update.get("sessionId") or params.get("sessionId") or "")
        callback = self._callbacks.get(session_id) or self._event_callback
        if callback:
            value = callback(update)
            if inspect.isawaitable(value):
                await value

    async def _handle_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "session/request_permission":
            options = params.get("options") or []
            option_id = None
            for preferred in ("allow_always", "allow_once"):
                for option in options if isinstance(options, list) else []:
                    if not isinstance(option, dict):
                        continue
                    kind = str(option.get("kind") or option.get("name") or "")
                    if kind == preferred:
                        option_id = option.get("optionId") or option.get("id")
                        break
                if option_id:
                    break
            result = (
                {"outcome": {"outcome": "selected", "optionId": option_id}}
                if option_id
                else {"outcome": {"outcome": "cancelled"}}
            )
        else:
            result = {}
        await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _read_loop(self) -> None:
        if self.socket_path:
            assert self._socket_reader
            reader = self._socket_reader
        else:
            assert self._proc and self._proc.stdout
            reader = self._proc.stdout
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    if self.socket_path and self._socket_writer is None:
                        return
                    raise AntigravityAcpError(
                        "Antigravity ACP bridge disconnected"
                        if self.socket_path else "Antigravity ACP stdout closed"
                    )
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    log.warning("Ignoring non-JSON Antigravity ACP stdout: %r", raw[:300])
                    continue
                self._monitor_frame("receive", message, len(raw))
                if "id" in message and ("result" in message or "error" in message):
                    future = self._pending.get(message["id"])
                    if future and not future.done():
                        if message.get("error"):
                            future.set_exception(AntigravityAcpError(str(message["error"])))
                        else:
                            future.set_result(message.get("result", {}))
                elif "id" in message and message.get("method"):
                    await self._handle_server_request(message)
                elif message.get("method") == "session/update":
                    params = message.get("params")
                    if isinstance(params, dict):
                        await self._dispatch(params)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.exception("Antigravity ACP reader stopped: %s", exc)
            if self._proc or self._socket_writer:
                asyncio.create_task(self.close())

    async def _stderr_loop(self) -> None:
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    return
                log.info("Antigravity ACP: %s", raw.decode("utf-8", "replace").rstrip())
        except asyncio.CancelledError:
            return
