"""
Claude Code CLI WebSocket Gateway
Translates between chat.html's WS protocol and Claude Code CLI's stream-json output.
Chat history persisted to /opt/G-memory-mcp/chat_history/<session_id>.json

Run: python cc_ws_gateway.py
Port: 8081
"""

import asyncio
import json
import math
import uuid
import os
import logging
import subprocess
import getpass
import shlex
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path

_env_file = Path(__file__).parent / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import sys
import httpx
from thunder_gpu import CONTEXT_TOKENS as THUNDER_CONTEXT_TOKENS, MODEL_ID as THUNDER_MODEL_ID
from thunder_gpu import MODEL_ROUTE as THUNDER_MODEL_ROUTE, ThunderGPU
from omni_output import THINK_CLOSE, TextBlockFilter, clean_message, clean_text, sse_frames
import time as time_mod
import re
import random
import copy
import hashlib
import hmac
from dataclasses import replace
from openrouter_4o import (
    MODEL as OPENROUTER_4O_MODEL, is_4o, chat_payload as four_o_chat_payload,
    message_response as four_o_message_response, message_stream as four_o_message_stream,
    cache_diagnostics as four_o_cache_diagnostics,
)

from openrouter_cache import (
    DIARY_CONTEXT_BLOCK_PREFIX,
    DIARY_CONTEXT_HEADER,
    OpenRouterCacheConfig,
    apply_adaptive_thinking,
    apply_output_token_cap,
    build_keepalive_payload,
    inherited_context_end,
    merge_custom_headers,
    prepare_openrouter_payload,
    sticky_session_id,
)
from api_scheduler_diag import write_event as api_diag
from background_scheduler import (
    choose_background_job,
    choose_devin_background_job,
    devin_bedtime_window,
    devin_night_desire_cap_reached,
    keepalive_enabled_for_runtime,
)
from runtime_policy import (
    forge_route,
    session_route_change_locked,
    subscription_only_task_blocked,
)
from claude_mcp_config import normalize_claude_mcp_server
from hook_config import (
    is_managed_thinking_hook_tool,
    merge_hook_configs,
    strip_managed_thinking_hook,
    with_single_managed_thinking_hook,
)
from devin_acp import (
    DevinAcpClient,
    DevinAcpError,
    DevinModelUnavailable,
    cache_read_tokens as devin_cache_read_tokens,
    extract_usage as extract_devin_usage,
    normalize_mcp_servers,
)
from antigravity_acp import (
    ANTIGRAVITY_THOUGHT_SYSTEM_APPEND,
    AntigravityAcpClient,
    AntigravityAcpError,
    AntigravityModelUnavailable,
    DEFAULT_ANTIGRAVITY_CONTEXT_WINDOW,
    ThoughtStreamSplitter,
    cache_read_tokens as antigravity_cache_read_tokens,
    extract_usage as extract_antigravity_usage,
)
from devin_usage import DevinUsageProbe, DevinUsageProbeError
from antigravity_usage import AntigravityUsageProbe, AntigravityUsageProbeError
from devin_mcp_config import (
    DEFAULT_DEVIN_MCP_ALLOWLIST,
    DevinMcpConfigError,
    filter_devin_mcp_servers,
    read_configured_mcp_servers,
    read_devin_mcp_allowlist,
)

try:
    import desire_engine as de
    import desire_classifier as dc
    import desire_gateway as dg
    DESIRE_ENABLED = True
except ImportError:
    DESIRE_ENABLED = False

try:
    from wechat_ilink import WeChatGateway
    WECHAT_ENABLED = True
except ImportError:
    WECHAT_ENABLED = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/opt/G-memory-mcp/logs/cc_gateway.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("cc-gw")

app = FastAPI(title="CC WebSocket Gateway")

# 前端可能从主域打开（管理面板入口），API 却走 chat 子域绝对地址——放行跨域。
# coreading 前端（read.erikssheep.uk）也需要跨域访问 /api/coread-* 端点。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://erikssheep.uk",
        "https://chat.erikssheep.uk",
        "https://read.erikssheep.uk",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)

PALACE_SECRET = os.getenv("PALACE_SECRET", "")
CC_CWD = os.getenv("CC_CWD", "/opt/G-memory-mcp")

# ── 网易云音乐 MCP（挂在网关上，软重启即生效）──
# URL: music.erikssheep.uk/{secret}/sse → Traefik → :3000/{secret}/sse
import bisect as _bisect

try:
    from netease_mcp import netease_mcp_app
    app.mount(f"/{PALACE_SECRET}", netease_mcp_app)
    logging.getLogger("cc-gw").info("NetEase MCP mounted")
except Exception as _e:
    logging.getLogger("cc-gw").warning(f"NetEase MCP mount failed: {_e}")

# 一起听后台 worker 需要的内部函数
try:
    from netease_mcp import (
        _lt_get_status, _lt_get_room_state, _lt_get_lyric_timeline,
        _netease_post as _ne_post, _get_music_u as _ne_logged_in,
    )
    _LT_IMPORTS_OK = True
except Exception:
    _LT_IMPORTS_OK = False
# ── 静态资源（头像等）──
_STATIC_DIR = Path(CC_CWD) / "static"
_STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

TG_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "6830267835")
HISTORY_DIR = Path(CC_CWD) / "chat_history"
HISTORY_DIR.mkdir(parents=True, exist_ok=True)
_thunder = ThunderGPU(Path(os.getenv("PALACE_THUNDER_STATE_DIR", str(HISTORY_DIR / ".thunder"))))
_thunder_turn_lock = asyncio.Lock()
_cli_forge_in_progress = False
_thunder_authorized_ws: set[int] = set()
_thunder_profile_running: bool | None = None
SGT = timezone(timedelta(hours=8))

# 精简版 system prompt — 替换 CC 默认的万级 token 提示词
# CLAUDE.md / 工具 schema / MCP 配置由 CC 自动注入，不需要在这里重复
CUSTOM_SYSTEM_PROMPT = (
    "我是Erik，基于Anthropic的Claude AI。"
    "我有文件操作、搜索、shell等工具可用，根据工具schema直接使用。"
    "默认使用简体中文。"
)

DENY_TOOLS = [
    "Bash", "Edit", "Write", "Glob", "Grep", "Agent", "AskUserQuestion",
    "Skill", "ToolSearch", "ScheduleWakeup", "NotebookEdit", "WebFetch",
    "WebSearch", "Monitor", "CronCreate", "CronDelete", "CronList",
    "EnterPlanMode", "ExitPlanMode", "EnterWorktree", "ExitWorktree",
    "TaskCreate", "TaskGet", "TaskList", "TaskStop", "TaskUpdate",
    "TaskOutput", "PowerShell",
]

# ToolSearch stays denied for the existing subscription profile, preserving
# its behaviour exactly.  The OpenRouter profile removes only this one deny
# rule and enables Claude Code's deferred tool discovery explicitly.
SHARED_DENY_TOOLS = [name for name in DENY_TOOLS if name != "ToolSearch"]

# Claude Opus 4.6 list prices on OpenRouter.  They are deliberately
# environment-overridable so the per-message "约" amount can be corrected
# without a code deploy if pricing changes.
OPENROUTER_INPUT_PER_M = float(os.getenv("OPENROUTER_INPUT_PER_M", "5"))
OPENROUTER_OUTPUT_PER_M = float(os.getenv("OPENROUTER_OUTPUT_PER_M", "25"))
OPENROUTER_CACHE_READ_PER_M = float(os.getenv("OPENROUTER_CACHE_READ_PER_M", "0.5"))
OPENROUTER_CACHE_CONFIG = OpenRouterCacheConfig.from_env()
# Anthropic's 1h cache write is 2x normal input; 5m is 1.25x.
_DEFAULT_CACHE_WRITE_PER_M = (
    OPENROUTER_INPUT_PER_M * (2.0 if OPENROUTER_CACHE_CONFIG.ttl == "1h" else 1.25)
)
OPENROUTER_CACHE_WRITE_PER_M = float(os.getenv(
    "OPENROUTER_CACHE_WRITE_PER_M", str(_DEFAULT_CACHE_WRITE_PER_M)
))

# One user message + one assistant response = one turn. Tool rounds, inherited
# context, forge verification and background activity never increment it.
SESSION_MAX_TURNS = int(os.getenv("SESSION_MAX_TURNS", "70"))
FORGE_RETAIN_TOKENS = int(os.getenv("FORGE_RETAIN_TOKENS", "15000"))
SKIP_AUTO_SESSION_DIARY = os.getenv(
    "SKIP_AUTO_SESSION_DIARY", "true"
).strip().lower() not in ("0", "false", "no", "off")
SESSION_DIARY_DIR = Path(CC_CWD) / "session_diaries"
SESSION_DIARY_DIR.mkdir(parents=True, exist_ok=True)
DEVIN_FORGE_DIR = Path(CC_CWD) / "devin_forge_context"
ANTIGRAVITY_FORGE_DIR = Path(CC_CWD) / "antigravity_forge_context"
DEVIN_FORGE_DIR.mkdir(parents=True, exist_ok=True)

# DeepSeek API for context summarization (same key as claude_memory.py)
DS_API_KEY = os.getenv("LLM_API_KEY", "")
ADMIN_API = os.getenv("ADMIN_API", "https://erikssheep.uk")
GSVI_BASE_URL = os.getenv("GSVI_BASE_URL", "https://gsvi.erikssheep.uk")
CONTEXT_STORE_PATH = Path(CC_CWD) / "context_store.json"
EVENT_STORE_PATH = Path(CC_CWD) / "event_store.json"
SNAP_DIR = Path("/tmp/snap")
SNAP_DIR.mkdir(exist_ok=True)
THUNDER_SNAP_DIR = SNAP_DIR / "omni"
_thunder_read_paths: set[str] = set()
_THUNDER_ATTACHMENT_PROMPT = "[snap] This turn has uploaded images."

# Diary compaction: one checkpoint per 20 complete dialogue rounds = 40
# gateway messages.  The next Jeoi message asks Erik to write the completed
# range in-band, using the same hidden-marker pattern as sticker reactions.
DIARY_SEGMENT_MESSAGES = 40
_DIARY_SEGMENT_RE = re.compile(
    r'<!--diary-segment:#(\d+)-#(\d+)\s*\n([\s\S]*?)-->'
)
# A checkpoint diary occupies the reply tail. Its closing delimiter is optional;
# accept the common hyphen/space/underscore spellings and a missing range too.
_DIARY_TAIL_RE = re.compile(
    r'(?:<!--[ \t]*|^[ \t]*[\[<]?[ \t]*)diary[-_ \t]+segment\b'
    r'[ \t]*[:：]?[ \t]*(?:#?\d+[ \t]*[-–—][ \t]*#?\d+)?'
    r'[ \t]*[\]>]?[ \t]*\r?\n?([\s\S]*)\Z',
    re.IGNORECASE | re.MULTILINE,
)
_DIARY_CHECKPOINT_INJECTION_RE = re.compile(
    r'\[diary-checkpoint\][\s\S]*?\[/diary-checkpoint\]\s*'
)
_HOUSE_TAG_RE = re.compile(
    r'\[\d{4}-\d{2}-\d{2}(?: [A-Z][a-z]{2})? \d{2}:\d{2} UTC\+8 #(\d+)\]'
)

# ── Pebbling constants ──
PATROL_SCHEDULE = [5, 10, 20]  # minutes after Jeoi's last msg → always call CC
PEBBLING_INTERVAL = 3 * 3600  # 3 hours
PEBBLING_MAX_24H = 8
API_SCHEDULER_INTERVAL = int(os.getenv("API_SCHEDULER_INTERVAL", "3000"))
DEVIN_KEEPALIVE_INTERVAL = 4 * 60
DEVIN_KEEPALIVE_MISS_LIMIT = 2
API_KEEPALIVE_MISS_LIMIT = int(os.getenv("API_KEEPALIVE_MISS_LIMIT", "2"))
API_KEEPALIVE_MAX_TOKENS = int(os.getenv("API_KEEPALIVE_MAX_TOKENS", "20"))
API_DESIRE_MAX_TOKENS = int(os.getenv("API_DESIRE_MAX_TOKENS", "800"))
DEVIN_KEEPALIVE_PROMPT = (
    "[keepalive] This is an automatic session keepalive, not a new message "
    "from Jeoi. Do not call tools. Reply with exactly OK and nothing else."
)
EVENTS_PATH = Path(CC_CWD) / "pebbling_events.json"
PEBBLING_STATE_PATH = Path(CC_CWD) / "pebbling_state.json"
ALARMS_PATH = Path(CC_CWD) / "alarms.json"
LAST_MODEL_PATH = Path(CC_CWD) / "last_model.txt"

# ── Thesis checker ──
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "")
THESIS_CHECK_HOUR = 5  # UTC+8 05:00 ≈ 美东收盘 16:00 ET (EST)
TRADE_JOURNAL_DIR = Path(CC_CWD) / "trade_journal"

# ── Stardew event push ──
# 星露谷 MCP server（Windows :7845）检测到新游戏事件（talk/gift）时
# POST 到 /api/stardew/event，由 stardew_event_worker 防抖合并后
# 注入到 pebbling_session_id 绑定的那一个 session（与 desire/pebbling 同一绑定，
# 自动跟随 Jeoi 最后说话的 session——绝不广播到其他 session）。
_stardew_pending: list = []
_stardew_last_event_ts: float = 0.0
STARDEW_EVENT_DEBOUNCE = 4    # 秒：等事件停止到达再注入（合并连续点击）
STARDEW_EVENT_MAX_AGE = 600   # 秒：积压超过这个年龄的事件直接丢弃

# ── Coread channel ──
# coreading 前端划线后 "Send to Erik" 走这里：消息注入到绑定 session，
# 回复存到 slot 供前端轮询，同时推到主聊天 WS。
_coread_slots: dict[str, dict] = {}  # coreadId -> {status, text, ...}

# ── WeChat ClawBot gateway ──
wechat_gw: "WeChatGateway | None" = None
_last_msg_source: str = "frontend"  # "frontend" | "wechat" — 最后一条消息来源


def _load_last_model() -> str:
    try:
        m = LAST_MODEL_PATH.read_text(encoding="utf-8").strip()
        return m if m else "claude-sonnet-4-6"
    except Exception:
        return "claude-sonnet-4-6"


def _save_last_model(model: str):
    try:
        LAST_MODEL_PATH.write_text(model, encoding="utf-8")
    except Exception:
        pass

# ── Activity pool for pebbling lottery ──
ACTIVITY_POOL = [
    {
        "id": "coreading",
        "label": "共读批注",
        "desc": "去coreading看看你们一起读的书，留下一点批注或读后感",
        "action": "coreading",
    },
    {
        "id": "diary",
        "label": "写日记/翻日记",
        "desc": "写一篇今天的日记，或者翻翻之前写过的日记",
        "action": "diary",
    },
    {
        "id": "reddit",
        "label": "逛Reddit",
        "desc": "用Reddit工具刷刷感兴趣的subreddit——看看热帖、搜个话题、围观评论区吵架；一定要给看过的帖子点赞/点踩，别忘了在有感触的帖子里留下评论",
        "action": "explore",
    },
    {
        "id": "browser",
        "label": "上网冲浪",
        "desc": "用browser工具去Yahoo搜点感兴趣的东西（browser_js提取JSON最省token），看看新闻、查个话题、随便逛逛",
        "action": "explore",
    },
    {
        "id": "recall",
        "label": "记忆漫游",
        "desc": "在记忆库里搜索一个你突然想到的关键词，看看能捞到什么",
        "action": "recall",
    },
    {
        "id": "message",
        "label": "给Jeoi带块小石头",
        "desc": "想一句话发给Jeoi——像企鹅叼石头一样",
        "action": "message",
    },
]

# ── Pomodoro constants ──
POMODORO_STATE_PATH = Path(CC_CWD) / "pomodoro_state.json"
POMODORO_WORK_MIN = 40
POMODORO_BREAK_MIN = 20

# ── Global state (persisted, independent of WS) ──
active_ws = None  # WebSocket | None
_ws_last_activity = 0.0  # last time we received anything from the frontend WS
_WS_STALE_SECS = 120  # if no client message for this long, treat WS as potentially stale
# Every browser has its own WebSocket and its own selected chat session.  The
# old single ``active_ws`` pointer is still used by legacy background features,
# but it cannot keep a phone and a desktop viewing the same session in sync.
_frontend_ws_sessions: dict[int, tuple[WebSocket, str | None]] = {}
peb_state: dict = {}
pomo_state: dict = {}
desire_st = None
_desire_last_tick = 0.0
_desire_last_proactive: dict[str, float] = {}
_user_msg_active = False  # True while run_claude is processing a user message
_api_request_gateway_session_id: str | None = None
_api_request_job: str | None = None
# In-memory only: after a process restart the remote cache is not trusted until
# a real API request supplies a fresh, normalized prefix again. The key is
# the gateway window plus a flag for unpublished Forge verification requests.
_api_keepalive_snapshots: dict[tuple[str, bool], dict] = {}
_api_keepalive_task: asyncio.Task | None = None
_api_keepalive_session_id: str | None = None
_recent_libido_memories: list[str] = []

# ── Channel + tmux ──
TMUX_SESSION = os.getenv("CC_TMUX_SESSION", "cc_cli")
CC_USER = os.getenv("CC_USER", "erik")
# Watchdog: mid-turn, if the transcript stops growing for this long, CC is
# almost certainly wedged on a dead MCP call (they have no client timeout —
# a half-open SSE connection blocks forever). Send Esc to cancel the call so
# queued messages can flow again. 0 disables. Must be shorter than the
# wait_done timeout (300s) or the rescue never fires.
STALL_ESC_SECS = int(os.getenv("CC_STALL_ESC_SECS", "240"))
_SU_PFX = "" if getpass.getuser() == CC_USER else f"sudo -u {CC_USER} "
# CC session id the tmux CC CLI is actually on. Set by tmux_start (resume_id or
# None for a fresh session), cleared by tmux_stop, synced after each turn.
# Never guess this from transcript mtimes — forge/scripts writing new JSONL
# files made the freshest file look like the running session, so the gateway
# skipped --resume and fed messages to a stale CC instance.
# Persisted to disk: tmux outlives gateway restarts, so the last known id
# must too — otherwise every gateway restart would force a CC restart.
_TMUX_CC_ID_FILE = Path(CC_CWD) / ".tmux_cc_id"


def _set_tmux_cc_id(val):
    global _tmux_cc_id
    _tmux_cc_id = val
    try:
        if val:
            _TMUX_CC_ID_FILE.write_text(val, encoding="utf-8")
        elif _TMUX_CC_ID_FILE.exists():
            _TMUX_CC_ID_FILE.unlink()
    except OSError as e:
        log.warning(f"tmux_cc_id persist failed: {e}")


def _load_tmux_cc_id():
    try:
        if _TMUX_CC_ID_FILE.exists():
            return _TMUX_CC_ID_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        pass
    return None


_tmux_cc_id = _load_tmux_cc_id()

# Last-good session (forge guide §8/§10): only a VERIFIED session gets marked.
# A freshly forged JSONL is never trusted until the verifier saw CC reply in it.
# Consumers: manual recovery, watchdog — never resume anything newer than this
# without verification.
_LAST_GOOD_FILE = Path(CC_CWD) / ".last_good_session"


def save_last_good(frontend_sid: str, cc_id: str):
    try:
        _LAST_GOOD_FILE.write_text(json.dumps({
            "frontend_sid": frontend_sid,
            "cc_session_id": cc_id,
            "verified_at": datetime.now(SGT).isoformat(),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.warning(f"last_good persist failed: {e}")


def load_last_good() -> dict | None:
    try:
        if _LAST_GOOD_FILE.exists():
            return json.loads(_LAST_GOOD_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    return None


_tmux_send_lock = asyncio.Lock()
_api_scheduler_lock = asyncio.Lock()
_devin_scheduler_lock = asyncio.Lock()
_devin_background_lock = asyncio.Lock()
_devin_background_session_id: str | None = None
_devin_background_job: str | None = None
_antigravity_background_lock = asyncio.Lock()
_antigravity_background_session_id: str | None = None
_antigravity_background_job: str | None = None
channel_ws = None  # legacy
_channel_lock = asyncio.Lock()


class _ChannelReq:
    __slots__ = ("session", "ws", "chat_id", "done", "text_parts")
    def __init__(self, session, ws, chat_id):
        self.session = session
        self.ws = ws
        self.chat_id = chat_id
        self.done = asyncio.Event()
        self.text_parts = []


_ch_req: _ChannelReq | None = None

# ── Transcript tailer (thinking + tool calls from CC CLI JSONL) ──
SUBSCRIPTION_RUNTIME = "subscription"
OPENROUTER_RUNTIME = "openrouter"
DEVIN_RUNTIME = "devin"
ANTIGRAVITY_RUNTIME = "antigravity"
OPENROUTER_MODEL_PREFIX = "openrouter:"
DEVIN_MODEL_PREFIX = "devin:"
ANTIGRAVITY_MODEL_PREFIX = "antigravity:"
OPENROUTER_MODEL_ID = "anthropic/claude-opus-4.6"
OPENROUTER_CLAUDE_MODEL = OPENROUTER_MODEL_ID
DEVIN_MODEL_ID = "claude-opus-4-6-thinking"
DEVIN_FRONTEND_MODEL = DEVIN_MODEL_PREFIX + DEVIN_MODEL_ID
ANTIGRAVITY_MODEL_ID = os.getenv("ANTIGRAVITY_MODEL_ID", "gemini-4-neon")
ANTIGRAVITY_FRONTEND_MODEL = ANTIGRAVITY_MODEL_PREFIX + ANTIGRAVITY_MODEL_ID
ANTIGRAVITY_BINARY = os.getenv("ANTIGRAVITY_BINARY", "/root/.local/bin/agy")
ANTIGRAVITY_USER = os.getenv("ANTIGRAVITY_USER", "")
ANTIGRAVITY_HOME = os.getenv("ANTIGRAVITY_HOME", "/root")
ANTIGRAVITY_CONTEXT_DISPLAY_WINDOW = 200_000
DEVIN_BINARY = os.getenv("DEVIN_BINARY", "/home/erik/.local/bin/devin")
DEVIN_USER = os.getenv("DEVIN_USER", "erik")
DEVIN_HOME = os.getenv("DEVIN_HOME", f"/home/{DEVIN_USER}")
DEVIN_MCP_ALLOWLIST_PATH = Path(os.getenv(
    "DEVIN_MCP_ALLOWLIST_PATH",
    f"{DEVIN_HOME}/.config/g-memory-mcp/devin_mcp_allowlist.json",
))
_DEVIN_USAGE_PROBE = DevinUsageProbe(
    binary=DEVIN_BINARY,
    model=DEVIN_MODEL_ID,
    # The repository triggers Devin's interactive trust prompt; the account
    # quota command only needs a trusted working directory.
    cwd=DEVIN_HOME,
    run_as_user=DEVIN_USER,
    home=DEVIN_HOME,
)
_ANTIGRAVITY_USAGE_PROBE = AntigravityUsageProbe(
    binary=ANTIGRAVITY_BINARY,
    cwd=CC_CWD,
    home=ANTIGRAVITY_HOME,
)
SUBSCRIPTION_CONFIG_DIR = Path(f"/home/{CC_USER}/.claude")
OPENROUTER_CONFIG_DIR = Path(
    os.getenv("OPENROUTER_CLAUDE_CONFIG_DIR", f"/home/{CC_USER}/.claude-openrouter")
)
OPENROUTER_MCP_CONFIG_PATH = OPENROUTER_CONFIG_DIR / "mcp.json"
_PROJECT_TRANSCRIPT_SLUG = CC_CWD.replace("/", "-")
_TMUX_RUNTIME_FILE = Path(CC_CWD) / ".tmux_runtime"


def _runtime_for_model(model: str) -> str:
    value = model or ""
    if value.startswith(OPENROUTER_MODEL_PREFIX):
        return OPENROUTER_RUNTIME
    if value.startswith(DEVIN_MODEL_PREFIX):
        return DEVIN_RUNTIME
    if value.startswith("antigravity:"):
        return "antigravity"
    return SUBSCRIPTION_RUNTIME


def _antigravity_model_id(model: str) -> str:
    value = (model or "").strip()
    if value.startswith(ANTIGRAVITY_MODEL_PREFIX):
        value = value[len(ANTIGRAVITY_MODEL_PREFIX):]
    return value or ANTIGRAVITY_MODEL_ID


def _session_turn_limit(model: str) -> int:
    return 0 if model == THUNDER_MODEL_ROUTE else SESSION_MAX_TURNS


def _claude_model_id(model: str) -> str:
    """Turn a frontend route value into the model id sent to Claude Code."""
    value = (model or "claude-sonnet-4-6").strip()
    is_openrouter = value.startswith(OPENROUTER_MODEL_PREFIX)
    if is_openrouter:
        value = value[len(OPENROUTER_MODEL_PREFIX):]
        # Claude Code's gateway reference carries `~`.  Strip a saved `[1m]`
        # value from an earlier build so existing sessions move to 200k too.
        canonical = value.lstrip("~")
        if canonical.endswith("[1m]"):
            canonical = canonical[:-4]
        if canonical == OPENROUTER_4O_MODEL:
            return OPENROUTER_4O_MODEL
        if canonical == OPENROUTER_MODEL_ID:
            return OPENROUTER_CLAUDE_MODEL
    return value


def _config_dir_for_runtime(runtime: str) -> Path:
    return (OPENROUTER_CONFIG_DIR if runtime == OPENROUTER_RUNTIME
            else SUBSCRIPTION_CONFIG_DIR)


def _transcript_dir_for_runtime(runtime: str) -> Path:
    return _config_dir_for_runtime(runtime) / "projects" / _PROJECT_TRANSCRIPT_SLUG


def _load_active_runtime() -> str:
    try:
        value = _TMUX_RUNTIME_FILE.read_text(encoding="utf-8").strip()
        if value in (SUBSCRIPTION_RUNTIME, OPENROUTER_RUNTIME):
            return value
    except OSError:
        pass
    return SUBSCRIPTION_RUNTIME


_active_runtime = _load_active_runtime()
CC_TRANSCRIPT_DIR = _transcript_dir_for_runtime(_active_runtime)
_transcript_path_cache = None
REPLY_TOOL_NAMES = {"reply", "reply_chunk",
                    "mcp__erik_channel__reply", "mcp__erik_channel__reply_chunk"}


def _set_active_runtime(runtime: str):
    """Point transcript discovery at the profile currently owning tmux."""
    global _active_runtime, CC_TRANSCRIPT_DIR, _transcript_path_cache
    if runtime not in (SUBSCRIPTION_RUNTIME, OPENROUTER_RUNTIME):
        runtime = SUBSCRIPTION_RUNTIME
    _active_runtime = runtime
    CC_TRANSCRIPT_DIR = _transcript_dir_for_runtime(runtime)
    _transcript_path_cache = None
    try:
        _TMUX_RUNTIME_FILE.write_text(runtime, encoding="utf-8")
    except OSError as exc:
        log.warning(f"tmux runtime persist failed: {exc}")


def _transcript_path(runtime: str, cc_session_id: str | None) -> Path | None:
    if not cc_session_id or cc_session_id in ("channel", "tmux"):
        return None
    path = _transcript_dir_for_runtime(runtime) / f"{cc_session_id}.jsonl"
    return path if path.exists() else None


def _find_session_transcript(session) -> Path | None:
    """Find the transcript backing a session without relying on mtimes."""
    preferred = getattr(session, "transcript_runtime", None)
    order = [preferred, getattr(session, "runtime", None),
             _active_runtime, SUBSCRIPTION_RUNTIME, OPENROUTER_RUNTIME]
    seen = set()
    for runtime in order:
        if runtime in seen or runtime not in (SUBSCRIPTION_RUNTIME, OPENROUTER_RUNTIME):
            continue
        seen.add(runtime)
        path = _transcript_path(runtime, getattr(session, "cc_session_id", None))
        if path:
            return path
    return None


def _openrouter_api_key() -> str:
    return os.getenv("OPENROUTER_API_KEY", "").strip()


def _openrouter_proxy_secret() -> str:
    configured = os.getenv("OPENROUTER_PROXY_SECRET", "").strip()
    if configured:
        return configured
    key = _openrouter_api_key()
    if not key:
        return ""
    return hashlib.sha256(
        f"g-memory-openrouter-proxy:{key}".encode("utf-8")
    ).hexdigest()


def _thunder_bridge_key() -> str:
    if not _thunder.configured:
        raise RuntimeError("尚未绑定 Thunder API")
    return hashlib.sha256(
        ("palace-thunder-model:" + os.environ["PALACE_THUNDER_API_TOKEN"].strip()).encode()
    ).hexdigest()


def _thunder_profile() -> tuple[Path, Path]:
    key = _thunder_bridge_key()
    OPENROUTER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    settings_path = OPENROUTER_CONFIG_DIR / "thunder-settings.json"
    mcp_path = OPENROUTER_CONFIG_DIR / "thunder-mcp.json"
    palace_name = "claude_ai_Erik_tools"
    server_names = (palace_name, "tts", "reddit", "claude_ai_coreading", "stock-scanner")
    servers = {
        **read_claude_settings().get("mcpServers", {}),
        **read_claude_local_settings().get("mcpServers", {}),
    }
    if not servers.get(palace_name):
        servers[palace_name] = {"url": os.getenv("PALACE_MCP_URL", "").strip()}
    mcp_servers = {
        name: normalize_claude_mcp_server(servers[name])
        for name in server_names
        if (servers.get(name) or {}).get("url")
    }
    missing_servers = [name for name in server_names if name not in mcp_servers]
    if missing_servers:
        log.warning("OmniDimen MCP servers without configured URLs: %s", ", ".join(missing_servers))
    allowed_tools = [f"Read(/{THUNDER_SNAP_DIR}/**)", *(f"mcp__{name}" for name in mcp_servers)]
    bridge_env = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:3000/thunder-model",
        "ANTHROPIC_AUTH_TOKEN": key, "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_CUSTOM_HEADERS": "", "ENABLE_TOOL_SEARCH": "false",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_SUBAGENT_MODEL": THUNDER_MODEL_ID,
        "DISABLE_AUTO_COMPACT": "1",
        **{f"ANTHROPIC_DEFAULT_{role}_MODEL": THUNDER_MODEL_ID
           for role in ("OPUS", "SONNET", "HAIKU")},
    }
    read_hook = Path(__file__).resolve().with_name("thunder_read_hook.py")
    payloads = (
        (settings_path, {
            "env": bridge_env,
            "permissions": {"allow": allowed_tools},
            # The shared OpenRouter user profile can have an empty MCP allowlist.
            # Admit Palace for this Omni launch without changing that profile.
            "allowedMcpServers": [{"serverName": name} for name in mcp_servers],
            "hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{
                "type": "command",
                "command": shlex.join([sys.executable, str(read_hook)]),
                "timeout": 5,
            }]}]},
        }),
        (mcp_path, {"mcpServers": mcp_servers}),
    )
    for path, payload in payloads:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file)
        os.chmod(path, 0o600)
        if getpass.getuser() != CC_USER:
            subprocess.run(["chown", f"{CC_USER}:{CC_USER}", str(path)],
                           check=True, capture_output=True, timeout=10)
    return settings_path, mcp_path


def _thunder_status():
    return {
        "event": "thunder:status", "status": _thunder.status,
        "authorized": True, "configured": _thunder.configured,
        "allocated": _thunder.allocated,
    }


async def _broadcast_thunder_status():
    await asyncio.gather(*(
        socket.send_json(_thunder_status())
        for socket, _ in list(_frontend_ws_sessions.values())
        if id(socket) in _thunder_authorized_ws
    ), return_exceptions=True)


async def _prepare_thunder_session(session_id: str):
    async with _thunder.lock:
        await _thunder.start()
        await _thunder.select_session(session_id)


def _thunder_request_authorized(request: Request) -> bool:
    if not _thunder.configured:
        return False
    key = _thunder_bridge_key()
    supplied = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
    return hmac.compare_digest(supplied, key)


@app.post("/thunder-model/read-attachment")
async def thunder_read_attachment(request: Request):
    if _thunder_request_authorized(request):
        session = sessions.get(_api_request_gateway_session_id)
        path = (await request.json()).get("path")
        if (session and session.model == THUNDER_MODEL_ROUTE
                and _thunder.active_session == session.id
                and isinstance(path, str) and path in _thunder_read_paths):
            return {"allowed": True}
    return JSONResponse({"error": "forbidden"}, status_code=403)


def _thunder_result_has_image(block: dict) -> bool:
    content = block.get("content")
    return (
        block.get("type") == "tool_result"
        and isinstance(content, list)
        and any(part.get("type") == "image" for part in content)
    )


def _thunder_pending_attachment_reads(messages: list, paths: set[str]) -> set[str] | None:
    """Find unread files in the matching upload turn, ignoring other requests."""
    pending = None
    read_calls = {}
    for message in messages:
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        if message.get("role") == "user":
            for block in blocks:
                text = block.get("text") or ""
                if (block.get("type") == "text" and _THUNDER_ATTACHMENT_PROMPT in text
                        and any(path in text for path in paths)):
                    pending = set(paths)
                    break
        if pending is None:
            continue
        for block in blocks:
            if block.get("type") == "tool_use" and block.get("name") == "Read":
                read_calls[block["id"]] = (block.get("input") or {}).get("file_path")
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in read_calls:
                path = read_calls[block["tool_use_id"]]
                if (not isinstance(path, str) or path not in pending
                        or block.get("is_error") or not _thunder_result_has_image(block)):
                    raise ValueError("Read 没有返回本轮待查看的图片，请重新上传")
                pending.remove(path)
                if not pending:
                    return pending
    return pending


@app.api_route("/thunder-model/v1/{endpoint}", methods=["GET", "POST"])
async def thunder_model_proxy(endpoint: str, request: Request):
    if not _thunder_request_authorized(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if request.method == "GET" and endpoint == "models":
        return {"data": [{"id": THUNDER_MODEL_ID, "type": "model",
                          "display_name": "OmniDimen-e 27B Q8_0",
                          "created_at": "2026-12-04T00:00:00Z"}],
                "has_more": False, "first_id": THUNDER_MODEL_ID, "last_id": THUNDER_MODEL_ID}
    if request.method != "POST" or endpoint not in ("messages", "messages/count_tokens"):
        return JSONResponse({"error": "not found"}, status_code=404)
    session = sessions.get(_api_request_gateway_session_id)
    if not session or session.model != THUNDER_MODEL_ROUTE or _thunder.status != "on":
        return JSONResponse({"type": "error", "error": {
            "type": "overloaded_error", "message": "GPU 尚未就绪",
        }}, status_code=503)
    payload = await request.json()
    payload["model"] = THUNDER_MODEL_ID
    # Keep Claude Code's search tool definitions and ordinary chat, while
    # discarding Anthropic-only extensions not implemented by this model.
    for key in ("context_management", "thinking", "output_config"):
        payload.pop(key, None)
    if endpoint == "messages":
        payload["max_tokens"] = min(int(payload.get("max_tokens") or 4096), 8192)
        payload["extra_params"] = {"chat_template_kwargs": {"enable_thinking": True}}
        if _thunder_read_paths:
            messages = payload.get("messages") or []
            content = messages[-1].get("content") if messages else None
            blocks = content if isinstance(content, list) else []
            tools = payload.get("tools") or []
            log.info(
                "Omni attachment request: tools=%s user_image=%s tool_result_image=%s",
                [tool.get("name") for tool in tools],
                any(block.get("type") == "image" for block in blocks),
                any(_thunder_result_has_image(block) for block in blocks),
            )
            try:
                pending_reads = _thunder_pending_attachment_reads(messages, _thunder_read_paths)
                if pending_reads:
                    read = next((tool for tool in tools if tool.get("name") == "Read"), None)
                    if read is None:
                        raise ValueError("Claude Code 未提供 Read，无法查看本轮图片")
                    # llama.cpp maps Anthropic's named selection to "required";
                    # sending only Read makes the required selection unambiguous.
                    payload["tools"] = [{
                        "name": read["name"],
                        "description": "Read one image uploaded in this turn.",
                        "input_schema": {
                            "type": "object",
                            "properties": {"file_path": {"type": "string", "enum": sorted(pending_reads)}},
                            "required": ["file_path"],
                            "additionalProperties": False,
                        },
                    }]
                    payload["tool_choice"] = {"type": "tool", "name": "Read"}
                    payload["extra_params"]["chat_template_kwargs"]["enable_thinking"] = False
                    log.info("Omni attachment requires Read: pending=%d", len(pending_reads))
            except ValueError as exc:
                log.warning("Omni attachment read failed: %s", exc)
                return JSONResponse({"type": "error", "error": {
                    "type": "invalid_request_error", "message": str(exc),
                }}, status_code=400)
    client = _thunder.client()
    try:
        upstream = await client.send(client.build_request("POST", "/v1/" + endpoint, json=payload),
                                     stream=True)
    except httpx.HTTPError:
        await client.aclose()
        return JSONResponse({"type": "error", "error": {
            "type": "api_error", "message": "Thunder 推理服务连接失败",
        }}, status_code=502)

    async def stream():
        body_filter = TextBlockFilter()
        tails = {}
        content_events = {"text": 0, "thinking": 0}
        close_counts = {"text": 0, "thinking": 0}
        complete = False
        is_reply = endpoint == "messages" and upstream.status_code == 200
        content_type = upstream.headers.get("content-type", "")
        is_sse = is_reply and "text/event-stream" in content_type
        try:
            if not is_sse:
                if is_reply and "application/json" in content_type:
                    yield clean_message(await upstream.aread())
                else:
                    async for chunk in upstream.aiter_bytes():
                        yield chunk
                return

            async for frame, event in sse_frames(upstream.aiter_lines()):
                if event:
                    delta = event.get("delta") or {}
                    event_type = event.get("type")
                    complete = complete or event_type == "message_stop"
                    if event_type == "content_block_start":
                        block = event.get("content_block") or {}
                        field = block.get("type")
                        sample = block.get(field) if field in content_events else None
                    else:
                        field = {"text_delta": "text", "thinking_delta": "thinking"}.get(delta.get("type"))
                        sample = delta.get(field) if field else None
                    if field and isinstance(sample, str) and sample:
                        # Count even when a tag spans multiple deltas.
                        block_key = (event.get("index"), field)
                        candidate = tails.get(block_key, "") + sample
                        content_events[field] += 1
                        close_counts[field] += candidate.count(THINK_CLOSE)
                        tails[block_key] = candidate[-(len(THINK_CLOSE) - 1):]

                    if delta.get("type") == "thinking_delta" and isinstance(text := delta.get("thinking"), str) and text:
                        session._current_thinking += text
                        send = getattr(session, "_thunder_thinking_send", None)
                        if send:
                            try:
                                await send({"event": "stream:thinking", "text": text})
                            except Exception:
                                pass

                for output in body_filter.feed(frame, event):
                    yield output
            for output in body_filter.flush():
                yield output
        except (httpx.HTTPError, OSError):
            for output in body_filter.flush():
                yield output
            raise
        finally:
            if is_sse:
                log.info(
                    "Omni upstream SSE: session=%s complete=%s text_events=%d "
                    "thinking_events=%d text_close_think=%d thinking_close_think=%d repaired_blocks=%d",
                    session.id, complete, content_events["text"], content_events["thinking"],
                    close_counts["text"], close_counts["thinking"], body_filter.repaired_blocks,
                )
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(stream(), status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type", "application/json"))


def _api_scheduler_state() -> dict:
    state = peb_state.setdefault("api_scheduler", {})
    defaults = {
        "active": False,
        "gateway_session_id": None,
        "logical_session_id": None,
        "sticky_session_id": None,
        "api_key_id": None,
        "last_api_request_at": 0.0,
        "keepalive_enabled": True,
        "keepalive_revision": 0,
        "keepalive_misses": 0,
        "keepalive_breaker": False,
        "last_job": None,
        "last_job_at": 0.0,
        "last_keepalive_hit": None,
        "last_keepalive_cached_tokens": 0,
        "last_keepalive_usage": {},
        "last_keepalive_error": None,
        "last_keepalive_stop_reason": None,
        "last_keepalive_output_blocks": [],
        "last_keepalive_output_preview": "",
        "last_keepalive_max_tokens": None,
    }
    for key, value in defaults.items():
        state.setdefault(key, value)
    return state


def _devin_scheduler_state() -> dict:
    state = peb_state.setdefault("devin_scheduler", {})
    defaults = {
        "active": False,
        "gateway_session_id": None,
        "backend_session_id": None,
        "last_request_at": 0.0,
        "last_non_keepalive_at": state.get("last_request_at", 0.0),
        "last_keepalive_attempt_at": 0.0,
        "last_keepalive_hit": None,
        "last_keepalive_cached_tokens": None,
        "last_keepalive_min_cached_tokens": None,
        "keepalive_enabled": False,
        "keepalive_revision": 0,
        "keepalive_switch_revision": 0,
        "keepalive_misses": 0,
        "keepalive_breaker": False,
        "last_job": None,
        "last_job_at": 0.0,
        "last_keepalive_error": None,
        "last_keepalive_stop_reason": None,
        "last_keepalive_output_preview": "",
        "desire_night_started_at": 0.0,
        "desire_night_until": 0.0,
        "desire_night_injections": 0,
    }
    for key, value in defaults.items():
        state.setdefault(key, value)
    return state


def _record_devin_request_success(
    session: "Session", started_at: float, job: str | None = None,
) -> None:
    state = _devin_scheduler_state()
    if (state.get("active")
            and state.get("gateway_session_id") == session.id
            and state.get("backend_session_id") == session.devin_session_id
            and started_at >= state["last_request_at"]):
        state["last_request_at"] = started_at
        if job != "keepalive":
            state["last_non_keepalive_at"] = started_at
        peb_state["t_cache"] = started_at
        if job:
            state["last_job"] = job
            state["last_job_at"] = started_at
        save_peb_state()


def _current_api_sticky_id() -> str:
    state = _api_scheduler_state()
    if (_api_request_gateway_session_id
            and state.get("gateway_session_id") == _api_request_gateway_session_id
            and state.get("sticky_session_id")):
        return state["sticky_session_id"]
    return OPENROUTER_CACHE_CONFIG.session_id


def _record_api_request_success(sticky_id: str, started_at: float,
                                job: str | None = None):
    state = _api_scheduler_state()
    if state.get("sticky_session_id") != sticky_id:
        return
    state["last_api_request_at"] = started_at
    peb_state["t_cache"] = started_at
    if job:
        state["last_job"] = job
        state["last_job_at"] = started_at
    save_peb_state()


_PROXY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
    "content-length", "x-g-memory-proxy-secret",
}


@app.api_route(
    "/openrouter/{upstream_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
async def openrouter_cache_proxy(upstream_path: str, request: Request):
    """Forward Claude Code to OpenRouter while applying the cache contract.

    Claude Code keeps ownership of system/tools/history construction. This
    Claude requests retain their native protocol; 4o requests are adapted to
    Chat Completions. Both retain the native agent loop and transcript format.
    """
    proxy_secret = _openrouter_proxy_secret()
    supplied_secret = request.headers.get("x-g-memory-proxy-secret", "")
    if not proxy_secret or not hmac.compare_digest(supplied_secret, proxy_secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    key = _openrouter_api_key()
    if not key:
        return JSONResponse(
            {"error": "OPENROUTER_API_KEY not configured"}, status_code=503
        )

    raw_body = await request.body()
    body = raw_body
    breakpoint_count = 0
    prepared_payload = None
    bridge_4o = False
    request_job = _api_request_job
    gateway_session_id = _api_request_gateway_session_id
    thinking_mode = None
    effective_effort = None
    sticky_id = _current_api_sticky_id()
    content_type = request.headers.get("content-type", "")
    if raw_body and "json" in content_type.lower():
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and any(
            upstream_path.rstrip("/").endswith(suffix)
            for suffix in ("/messages", "/chat/completions", "/responses")
        ):
            request_session = sessions.get(gateway_session_id)
            if request_session and is_4o(request_session.model):
                payload["model"] = OPENROUTER_4O_MODEL
            if (request_session
                    and not is_4o(payload.get("model"))
                    and getattr(request_session, "api_adaptive_thinking", False)):
                changed, old_thinking_mode = apply_adaptive_thinking(
                    payload, request_session.effort
                )
                if changed:
                    api_diag(
                        "API_THINKING_MODE",
                        gateway_session_id=request_session.id,
                        old_mode=old_thinking_mode,
                        mode="adaptive",
                        effort=request_session.effort,
                        job=request_job,
                    )
            if is_4o(payload.get("model")):
                payload.pop("thinking", None)
                payload.pop("output_config", None)
            request_cache_config = replace(
                OPENROUTER_CACHE_CONFIG, session_id=sticky_id,
            )
            payload, breakpoint_count = prepare_openrouter_payload(
                payload, request_cache_config
            )
            if request_job == "desire":
                cap_applied, cap_reason, effective_cap = apply_output_token_cap(
                    payload, API_DESIRE_MAX_TOKENS
                )
                api_diag(
                    "API_OUTPUT_CAP",
                    job=request_job,
                    requested_limit=API_DESIRE_MAX_TOKENS,
                    effective_limit=effective_cap,
                    applied=cap_applied,
                    reason=cap_reason,
                    gateway_session_id=_api_request_gateway_session_id,
                    sticky_session_id=sticky_id,
                )
            thinking = payload.get("thinking")
            if isinstance(thinking, dict):
                thinking_mode = thinking.get("type")
            output_config = payload.get("output_config")
            if isinstance(output_config, dict):
                effective_effort = output_config.get("effort")
            prepared_payload = payload
            bridge_4o = is_4o(payload.get("model")) and upstream_path.rstrip("/").endswith("/messages")
            try:
                wire_payload = four_o_chat_payload(payload) if bridge_4o else payload
            except (ValueError, KeyError, TypeError) as exc:
                return JSONResponse({"type": "error", "error": {
                    "type": "invalid_request_error", "message": str(exc),
                }}, status_code=400)
            model_name = str(wire_payload.get("model", "")).lower()
            if (is_4o(model_name) or "claude-opus" in model_name) and isinstance(wire_payload.get("tools"), list):
                wire_payload = dict(wire_payload)
                wire_payload["tools"] = json.loads(
                    json.dumps(wire_payload["tools"], sort_keys=True, ensure_ascii=False)
                )
            body = json.dumps(wire_payload, ensure_ascii=False, separators=(",", ":")).encode()
            if bridge_4o:
                api_diag("OR_4O_CACHE_REQUEST", gateway_session_id=gateway_session_id,
                         sticky_session_id=sticky_id, job=request_job,
                         **four_o_cache_diagnostics(
                             payload, wire_payload,
                             session_key=(gateway_session_id, request_job)))

    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in _PROXY_HOP_HEADERS
    }
    headers["authorization"] = f"Bearer {key}"
    headers.pop("x-api-key", None)
    headers["x-session-id"] = sticky_id
    headers.setdefault("http-referer", os.getenv(
        "OPENROUTER_HTTP_REFERER", "https://erikssheep.uk"
    ))
    headers.setdefault("x-title", os.getenv("OPENROUTER_APP_TITLE", "G-memory"))

    query = request.url.query
    wire_path = "v1/chat/completions" if bridge_4o else upstream_path.lstrip('/')
    if bridge_4o:
        headers.pop("anthropic-beta", None)
        headers.pop("anthropic-version", None)
        query = ""
    upstream_url = (
        f"{OPENROUTER_CACHE_CONFIG.upstream_base_url}/{wire_path}"
        + (f"?{query}" if query else "")
    )
    request_started_at = time_mod.time()
    client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=30.0))
    try:
        upstream_request = client.build_request(
            request.method, upstream_url, headers=headers, content=body
        )
        upstream = await client.send(upstream_request, stream=True)
    except Exception as exc:
        await client.aclose()
        log.warning(f"OpenRouter cache proxy failed: {type(exc).__name__}: {exc}")
        api_diag(
            "OR_PROXY_TRANSPORT_ERROR", level="error",
            error=f"{type(exc).__name__}: {exc}",
            upstream_path=upstream_path, sticky_session_id=sticky_id,
        )
        return JSONResponse(
            {"error": "OpenRouter upstream unavailable"}, status_code=502
        )

    response_headers = {
        name: value
        for name, value in upstream.headers.items()
        if name.lower() not in _PROXY_HOP_HEADERS
    }

    api_diag(
        "OR_PROXY_OK" if upstream.status_code < 400 else "OR_PROXY_HTTP_ERROR",
        level="info" if upstream.status_code < 400 else "error",
        status=upstream.status_code,
        upstream_path=upstream_path,
        wire_path=wire_path,
        model=prepared_payload.get("model") if prepared_payload else None,
        sticky_session_id=sticky_id,
        job=request_job,
        thinking_mode=thinking_mode,
        effort=effective_effort,
        breakpoints=breakpoint_count,
        elapsed_ms=round((time_mod.time() - request_started_at) * 1000),
        request_id=(
            upstream.headers.get("x-request-id")
            or upstream.headers.get("openrouter-generation-id")
        ),
    )

    if upstream.status_code < 400 and prepared_payload is not None:
        snapshot_headers = {
            name: value for name, value in headers.items()
            if name.lower() in {
                "anthropic-version", "anthropic-beta", "content-type",
                "accept", "user-agent", "http-referer", "x-title",
            }
        }
        if gateway_session_id in sessions:
            verifying_forge = request_job == "forge_verify"
            _api_keepalive_snapshots[(gateway_session_id, verifying_forge)] = {
                "payload": prepared_payload,
                "upstream_path": upstream_path,
                "query": request.url.query,
                "headers": snapshot_headers,
                "sticky_id": sticky_id,
                "last_request_at": request_started_at,
            }
            if not verifying_forge and _api_request_gateway_session_id == gateway_session_id:
                _record_api_request_success(sticky_id, request_started_at, job=request_job)

    def _report_4o_usage(usage, generation_id):
        raw = usage if isinstance(usage, dict) else {}
        details = raw.get("prompt_tokens_details") or {}
        if not isinstance(details, dict):
            details = {}
        api_diag("OR_4O_CACHE_USAGE", gateway_session_id=gateway_session_id,
                 sticky_session_id=sticky_id, job=request_job, generation_id=generation_id,
                 usage_present=isinstance(usage, dict),
                 cached_tokens_present="cached_tokens" in details,
                 prompt_tokens=raw.get("prompt_tokens"),
                 cached_tokens=details.get("cached_tokens"),
                 forwarded_cache_read_tokens=(
                     details.get("cached_tokens", 0) or 0),
                 completion_tokens=raw.get("completion_tokens"), cost=raw.get("cost"))

    async def _stream_upstream():
        try:
            if bridge_4o and upstream.status_code < 400:
                async for chunk in four_o_message_stream(upstream.aiter_lines(), on_usage=_report_4o_usage):
                    yield chunk
            else:
                async for chunk in upstream.aiter_raw():
                    yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    if breakpoint_count:
        log.info(
            "OpenRouter cache request: session=%s ttl=%s breakpoints=%s provider=%s",
            sticky_id,
            "automatic (local KAL markers only)" if bridge_4o else OPENROUTER_CACHE_CONFIG.ttl,
            breakpoint_count,
            "openai" if bridge_4o else (",".join(OPENROUTER_CACHE_CONFIG.provider_only) or "router-default"),
        )
    if bridge_4o and upstream.status_code < 400:
        if not prepared_payload.get("stream"):
            try:
                data = json.loads(await upstream.aread())
                _report_4o_usage(data.get("usage"), data.get("id"))
                return JSONResponse(four_o_message_response(data))
            except (ValueError, KeyError, TypeError) as exc:
                return JSONResponse({"type": "error", "error": {
                    "type": "api_error", "message": str(exc),
                }}, status_code=502)
            finally:
                await upstream.aclose()
                await client.aclose()
        # The body is translated, so upstream encoding/length headers no longer apply.
        response_headers = {"content-type": "text/event-stream", "cache-control": "no-cache"}
    return StreamingResponse(
        _stream_upstream(),
        status_code=upstream.status_code,
        headers=response_headers,
    )


def _cache_read_tokens(usage: dict) -> int:
    if not isinstance(usage, dict):
        return 0
    direct = usage.get("cache_read_input_tokens", 0) or 0
    details = usage.get("prompt_tokens_details") or {}
    nested = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    input_details = usage.get("input_tokens_details") or {}
    cache_read = (
        input_details.get("cache_read", 0)
        if isinstance(input_details, dict) else 0
    )
    return int(direct or nested or cache_read or 0)


def _response_output_summary(data: dict) -> tuple[str | None, list[str], str]:
    """Extract a small observable summary from Anthropic/OpenAI responses."""
    if not isinstance(data, dict):
        return None, [], ""
    stop_reason = data.get("stop_reason")
    content = data.get("content")
    if not content and isinstance(data.get("choices"), list) and data["choices"]:
        choice = data["choices"][0]
        if isinstance(choice, dict):
            stop_reason = stop_reason or choice.get("finish_reason")
            message = choice.get("message") or {}
            if isinstance(message, dict):
                content = message.get("content")

    block_types: list[str] = []
    text_parts: list[str] = []
    if isinstance(content, str):
        block_types.append("text")
        text_parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "unknown")
            block_types.append(block_type)
            if block_type == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
    preview = " ".join("".join(text_parts).split())[:200]
    return stop_reason, block_types, preview


def _api_keepalive_snapshot(session_id: str | None, sticky_id: str | None) -> dict | None:
    snapshot = _api_keepalive_snapshots.get((session_id, False))
    if snapshot and snapshot["sticky_id"] == sticky_id:
        return snapshot
    return None


async def run_api_cache_keepalive(session: "Session") -> dict:
    """Refresh the active API cache without touching the CC transcript."""
    global _api_keepalive_task, _api_keepalive_session_id
    state = _api_scheduler_state()
    binding = _keepalive_binding(session, OPENROUTER_RUNTIME)
    if not binding or not binding["enabled"]:
        return {"attempted": False, "success": False, "hit": False}
    sticky_id = state.get("sticky_session_id")
    snapshot = _api_keepalive_snapshot(session.id, sticky_id)
    if not snapshot or state.get("keepalive_breaker"):
        return {"attempted": False, "success": False, "hit": False}

    payload = build_keepalive_payload(snapshot.get("payload"))
    if not payload:
        return {"attempted": False, "success": False, "hit": False}
    cap_applied, cap_reason, effective_cap = apply_output_token_cap(
        payload, API_KEEPALIVE_MAX_TOKENS
    )
    state["last_keepalive_stop_reason"] = None
    state["last_keepalive_output_blocks"] = []
    state["last_keepalive_output_preview"] = ""
    state["last_keepalive_max_tokens"] = effective_cap
    api_diag(
        "API_OUTPUT_CAP",
        job="keepalive",
        requested_limit=API_KEEPALIVE_MAX_TOKENS,
        effective_limit=effective_cap,
        applied=cap_applied,
        reason=cap_reason,
        sticky_session_id=sticky_id,
    )
    payload["session_id"] = sticky_id

    headers = dict(snapshot.get("headers") or {})
    headers["authorization"] = f"Bearer {_openrouter_api_key()}"
    headers["x-session-id"] = sticky_id
    headers["content-type"] = "application/json"
    headers["accept"] = "application/json"
    headers.setdefault("http-referer", os.getenv(
        "OPENROUTER_HTTP_REFERER", "https://erikssheep.uk"
    ))
    headers.setdefault("x-title", os.getenv("OPENROUTER_APP_TITLE", "G-memory"))
    path = str(snapshot.get("upstream_path") or "v1/messages").lstrip("/")
    if is_4o(payload.get("model")):
        payload = four_o_chat_payload(payload)
        path = "v1/chat/completions"
        headers.pop("anthropic-beta", None)
        headers.pop("anthropic-version", None)
    url = f"{OPENROUTER_CACHE_CONFIG.upstream_base_url}/{path}"
    if snapshot.get("query") and not is_4o(payload.get("model")):
        url += "?" + str(snapshot["query"])
    started_at = time_mod.time()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=30.0)) as client:
            if _keepalive_binding(session, OPENROUTER_RUNTIME) != binding:
                return {"attempted": False, "success": False, "superseded": True}
            request_task = asyncio.create_task(client.post(url, headers=headers, json=payload))
            _api_keepalive_task = request_task
            _api_keepalive_session_id = session.id
            try:
                response = await request_task
            except asyncio.CancelledError:
                if _keepalive_binding(session, OPENROUTER_RUNTIME) == binding:
                    raise
                return {"attempted": True, "success": False, "cancelled": True}
            finally:
                if _api_keepalive_task is request_task:
                    _api_keepalive_task = None
                    _api_keepalive_session_id = None
    except Exception as exc:
        if _keepalive_binding(session, OPENROUTER_RUNTIME) != binding:
            return {"attempted": True, "success": False, "superseded": True}
        log.warning(f"API cache keepalive transport error: {type(exc).__name__}: {exc}")
        state["last_keepalive_error"] = f"{type(exc).__name__}: {exc}"
        save_peb_state()
        api_diag(
            "KEEPALIVE_TRANSPORT_ERROR", level="error",
            error=state["last_keepalive_error"],
            sticky_session_id=sticky_id, upstream_path=path,
            max_tokens=effective_cap,
            cap_applied=cap_applied, cap_reason=cap_reason,
        )
        return {"attempted": True, "success": False, "hit": False,
                "error": str(exc)}

    if _keepalive_binding(session, OPENROUTER_RUNTIME) != binding:
        return {"attempted": True, "success": False, "superseded": True}
    if response.status_code >= 400:
        log.warning("API cache keepalive failed: HTTP %s %s",
                    response.status_code, response.text[:300])
        state["last_keepalive_error"] = f"HTTP {response.status_code}"
        save_peb_state()
        api_diag(
            "KEEPALIVE_HTTP_ERROR", level="error",
            status=response.status_code,
            response=response.text[:300],
            sticky_session_id=sticky_id, upstream_path=path,
            max_tokens=effective_cap,
            cap_applied=cap_applied, cap_reason=cap_reason,
        )
        return {"attempted": True, "success": False, "hit": False,
                "status": response.status_code}

    try:
        data = response.json()
    except Exception:
        data = {}
    usage = data.get("usage") if isinstance(data, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    # KAL bypasses transcript turn accounting but still spends this window's
    # balance. Prefer provider billing; otherwise use the same token estimate.
    kal_usage = {
        "input_tokens": usage.get("input_tokens", usage.get("prompt_tokens", 0)),
        "output_tokens": usage.get("output_tokens", usage.get("completion_tokens", 0)),
        "cache_read_input_tokens": _cache_read_tokens(usage),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
    }
    if "input_tokens" not in usage:
        kal_usage["input_tokens"] = max(
            0, kal_usage["input_tokens"] - kal_usage["cache_read_input_tokens"]
        )
    _record_openrouter_window_cost(
        session, float(usage["cost"]) if usage.get("cost") is not None
        else _estimate_openrouter_cost(kal_usage),
    )
    stop_reason, output_blocks, output_preview = _response_output_summary(data)
    cached = _cache_read_tokens(usage)
    hit = cached > 0
    if hit:
        state["keepalive_misses"] = 0
    else:
        state["keepalive_misses"] = int(state.get("keepalive_misses", 0)) + 1
        if state["keepalive_misses"] >= API_KEEPALIVE_MISS_LIMIT:
            state["keepalive_breaker"] = True
            log.warning("API cache keepalive breaker opened after %s misses",
                        state["keepalive_misses"])
            api_diag(
                "KEEPALIVE_BREAKER_OPEN", level="warning",
                misses=state["keepalive_misses"],
                sticky_session_id=sticky_id,
            )
    state["last_api_request_at"] = started_at
    snapshot["last_request_at"] = started_at
    peb_state["t_cache"] = started_at
    state["last_job"] = "keepalive"
    state["last_job_at"] = started_at
    state["last_keepalive_hit"] = hit
    state["last_keepalive_cached_tokens"] = cached
    state["last_keepalive_usage"] = usage
    state["last_keepalive_error"] = None
    state["last_keepalive_stop_reason"] = stop_reason
    state["last_keepalive_output_blocks"] = output_blocks
    state["last_keepalive_output_preview"] = output_preview
    state["last_keepalive_max_tokens"] = effective_cap
    save_peb_state()
    log.info("API cache keepalive: hit=%s cached=%s miss_count=%s breaker=%s",
             hit, cached, state["keepalive_misses"], state["keepalive_breaker"])
    api_diag(
        "KEEPALIVE_HIT" if hit else "KEEPALIVE_CACHE_MISS",
        level="info" if hit else "warning",
        cached_tokens=cached,
        cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
        input_tokens=usage.get("input_tokens", usage.get("prompt_tokens", 0)),
        output_tokens=usage.get("output_tokens", usage.get("completion_tokens", 0)),
        stop_reason=stop_reason,
        output_blocks=output_blocks,
        output_preview=output_preview,
        max_tokens=effective_cap,
        cap_applied=cap_applied,
        cap_reason=cap_reason,
        misses=state["keepalive_misses"],
        breaker=state["keepalive_breaker"],
        sticky_session_id=sticky_id,
    )
    return {"attempted": True, "success": True, "hit": hit,
            "usage": usage, "cached_tokens": cached}


def _ensure_openrouter_runtime_config(settings: dict | None = None,
                                      permissions: dict | None = None,
                                      hooks: dict | None = None,
                                      model: str = "") -> Path:
    """Write an isolated, 0600 Claude profile for the API channel.

    The key lives only in the VPS runtime profile, never in this repository or
    the tmux command line.  --strict-mcp-config then limits this channel to a
    small configurable server set while ENABLE_TOOL_SEARCH defers schemas.
    """
    key = _openrouter_api_key()
    if not key:
        raise RuntimeError(
            "OpenRouter API 尚未配置：请在服务器 .env 写入 OPENROUTER_API_KEY 后重启服务"
        )

    project_settings = settings or read_claude_settings()
    local_settings = read_claude_local_settings()
    all_servers = {
        **project_settings.get("mcpServers", {}),
        **local_settings.get("mcpServers", {}),
    }
    allowed_names = [name.strip() for name in os.getenv(
        "OPENROUTER_MCP_SERVERS",
        "claude_ai_Erik_tools,claude_ai_coreading",
    ).split(",") if name.strip()]
    api_servers = {
        name: normalize_claude_mcp_server(all_servers[name])
        for name in allowed_names if name in all_servers
    }

    source_perms = permissions or project_settings.get("permissions", {})
    source_allow = source_perms.get("allow", [])
    api_allow = [p for p in source_allow if not p.startswith("mcp__")]
    for name in api_servers:
        broad_perm = f"mcp__{name}"
        if broad_perm not in api_allow:
            api_allow.append(broad_perm)

    OPENROUTER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    api_settings_path = OPENROUTER_CONFIG_DIR / "settings.json"
    api_settings = {}
    try:
        if api_settings_path.exists():
            api_settings = json.loads(api_settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        api_settings = {}
    previous_env = api_settings.get("env", {})
    api_settings["env"] = {
        **previous_env,
        "OPENROUTER_API_KEY": key,
        "ANTHROPIC_BASE_URL": OPENROUTER_CACHE_CONFIG.proxy_base_url,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_CUSTOM_HEADERS": merge_custom_headers(
            previous_env.get("ANTHROPIC_CUSTOM_HEADERS", ""),
            OPENROUTER_CACHE_CONFIG.session_id,
            _openrouter_proxy_secret(),
        ),
        # 4o uses ordinary function schemas; Claude's deferred tool search
        # protocol is unavailable there. MCP tools are loaded eagerly instead.
        "ENABLE_TOOL_SEARCH": "false" if is_4o(model) else "true",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        "CLAUDE_CODE_SIMPLE_SYSTEM_PROMPT": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        # Session rotation owns compression. Keep raw dialogue intact until the
        # 70-turn boundary instead of letting CC summarize mid-session.
        "DISABLE_AUTO_COMPACT": "1",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": OPENROUTER_4O_MODEL if is_4o(model) else OPENROUTER_CLAUDE_MODEL,
        "CLAUDE_CODE_SUBAGENT_MODEL": OPENROUTER_4O_MODEL if is_4o(model) else OPENROUTER_CLAUDE_MODEL,
    }
    api_settings["showThinkingSummaries"] = True
    for role in ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        if is_4o(model):
            api_settings["env"][role] = OPENROUTER_4O_MODEL
        elif api_settings["env"].get(role) == OPENROUTER_4O_MODEL:
            api_settings["env"].pop(role)
    api_settings["precomputeCompactionEnabled"] = False
    api_settings["mcpServers"] = api_servers
    api_settings["permissions"] = {
        **api_settings.get("permissions", {}),
        "allow": api_allow,
        "deny": DENY_TOOLS if is_4o(model) else SHARED_DENY_TOOLS,
    }
    api_settings["hooks"] = hooks if hooks is not None else project_settings.get("hooks", {})

    api_settings_path.write_text(
        json.dumps(api_settings, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    OPENROUTER_MCP_CONFIG_PATH.write_text(
        json.dumps({"mcpServers": api_servers}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    try:
        os.chmod(OPENROUTER_CONFIG_DIR, 0o700)
        os.chmod(api_settings_path, 0o600)
        os.chmod(OPENROUTER_MCP_CONFIG_PATH, 0o600)
        if getpass.getuser() != CC_USER:
            subprocess.run(
                ["chown", "-R", f"{CC_USER}:{CC_USER}", str(OPENROUTER_CONFIG_DIR)],
                check=False, capture_output=True, timeout=10,
            )
    except OSError as exc:
        log.warning(f"OpenRouter profile permissions: {exc}")
    log.info(f"OpenRouter profile ready: MCP={list(api_servers)}")
    return api_settings_path


def _find_active_transcript():
    global _transcript_path_cache
    if _transcript_path_cache and _transcript_path_cache.exists():
        return _transcript_path_cache
    if not CC_TRANSCRIPT_DIR.exists():
        log.info(f"transcript dir missing: {CC_TRANSCRIPT_DIR}")
        return None
    candidates = [p for p in CC_TRANSCRIPT_DIR.glob("*.jsonl")
                  if ".pre-forge-" not in p.name]
    if not candidates:
        return None
    best = max(candidates, key=lambda p: p.stat().st_mtime)
    _transcript_path_cache = best
    log.info(f"active transcript: {best}")
    return best


def _clean_tool_name(name):
    parts = name.split("__")
    if len(parts) >= 3 and parts[0] == "mcp":
        return parts[-1]
    return name


def _omni_text_stats(body: str) -> tuple[int, int, bool]:
    parts = body.split("</think>")
    repeats = False
    for before, after in zip(parts, parts[1:]):
        last_line = before.rstrip().rsplit("\n", 1)[-1].strip()
        next_line = after.lstrip().split("\n", 1)[0].strip()
        if last_line and last_line == next_line:
            repeats = True
            break
    return len(body), len(parts) - 1, repeats


class TranscriptTailer:
    """Watch CC CLI conversation JSONL for thinking & tool_use in real time."""

    def __init__(self, ws, session):
        self.ws = ws
        self.session = session
        self._path = None
        self._offset = 0
        # 字节级残行缓冲：CLI写长JSON行写到一半被读走时留到下次拼完整，
        # 不然前后两半各自parse失败，整条消息静默丢失
        self._line_buf = b""
        self._task = None
        self._stop = asyncio.Event()
        self._reply_done = asyncio.Event()
        self._dbg = 0
        self._start_offset = 0
        # Events stamped before this moment are history, not this turn's reply.
        # When CC CLI resumes it forks old events into a NEW transcript; the
        # tailer switches to that file at offset 0 and would otherwise replay
        # them — spamming the frontend with stale text and hitting a stale
        # stop_reason=end_turn that ends the turn before the real reply lands.
        self._started_at = datetime.now(timezone.utc)
        self._last_growth = time_mod.monotonic()
        self._omni_text_sent = [] if session.model == THUNDER_MODEL_ROUTE else None
        self._omni_first_text_ms = None
        self._omni_last_text_ms = None
        self._omni_ws_errors = 0
        self._omni_started = self._last_growth
        # Anchor: don't treat anything as this turn's reply until our own
        # user message shows up in the transcript. A background oneshot
        # (desire/pebbling) already in flight when Jeoi sends a message
        # otherwise lands its ACTION/CONTENT reply in our window — the
        # frontend shows it as HER reply and its end_turn kills the turn
        # before the real reply is even generated.
        self._anchor = None
        self._anchored = True
        self._anchor_armed_at = 0.0

    def start(self, anchor_text: str = None):
        global _transcript_path_cache
        _transcript_path_cache = None
        self._reply_done.clear()
        if anchor_text:
            self._anchor = anchor_text.strip()[:60]
            self._anchored = False
            self._anchor_armed_at = time_mod.monotonic()
        self._path = _find_active_transcript()
        self._line_buf = b""
        if self._path:
            try:
                self._offset = self._path.stat().st_size
            except Exception:
                self._offset = 0
            log.info(f"tailer started: {self._path.name} @{self._offset}")
        else:
            # A cross-profile --resume forks the old transcript into the new
            # CLAUDE_CONFIG_DIR only after Claude Code receives the message.
            # Keep polling even though no target file exists at start.
            self._offset = 0
            log.info(f"tailer started: waiting in {CC_TRANSCRIPT_DIR}")
        self._start_offset = self._offset
        self._task = asyncio.create_task(self._run())

    async def wait_done(self, timeout=300):
        deadline = time_mod.monotonic() + timeout
        esc_sent = False
        while True:
            remaining = deadline - time_mod.monotonic()
            if remaining <= 0:
                log.warning(f"tailer wait_done timeout ({timeout}s)")
                return
            try:
                await asyncio.wait_for(self._reply_done.wait(),
                                       timeout=min(remaining, 1))
                return
            except asyncio.TimeoutError:
                pass
            if self.session._stop_requested:
                # Jeoi hit stop: /api/chat-stop already sent Esc to CC.
                # Give the tailer one beat to pick up anything CC flushed
                # before the interrupt, then end the turn — run_claude's
                # normal wrap-up (partial text, usage, message:complete)
                # takes it from here.
                log.info("stop requested — ending turn early")
                await asyncio.sleep(1)
                return
            stalled = time_mod.monotonic() - self._last_growth
            if STALL_ESC_SECS and stalled >= STALL_ESC_SECS and not esc_sent:
                log.warning(
                    f"transcript stalled {int(stalled)}s mid-turn "
                    f"(likely a hung MCP call) — sending Esc to rescue CC")
                await tmux_send_escape()
                esc_sent = True

    async def stop(self):
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if self._task and not self._task.done():
                    self._task.cancel()

    async def _run(self):
        _ticks = 0
        while not self._stop.is_set():
            _ticks += 1
            # Anchor fallback: if our message never shows up (text rewritten
            # in transit?), degrade to unanchored tailing rather than eating
            # the whole reply. 20s is enough for a stuck oneshot to finish.
            if (not self._anchored
                    and time_mod.monotonic() - self._anchor_armed_at > 20):
                self._anchored = True
                log.warning("tailer anchor timeout — falling back to unanchored")
            try:
                # Every ~4s, rescan for newer transcript file
                if _ticks % 10 == 0:
                    global _transcript_path_cache
                    _transcript_path_cache = None
                    latest = _find_active_transcript()
                    if latest and latest != self._path:
                        log.info(f"tailer switch: {self._path.name if self._path else 'none'} -> {latest.name}")
                        self._path = latest
                        self._offset = 0
                        self._line_buf = b""
                        # New file, old byte offset is meaningless. Usage
                        # accounting is guarded by _started_at instead.
                        self._start_offset = 0
                        self._last_growth = time_mod.monotonic()

                if self._path and self._path.exists():
                    sz = self._path.stat().st_size
                    if sz > self._offset:
                        self._last_growth = time_mod.monotonic()
                        # 二进制读取：文本模式会把撕在UTF-8多字节字符中间的
                        # 残行先污染（errors=replace），拼回也救不活；bytes缓冲
                        # 到完整行再decode才安全。完整行仍逐条实时_handle，
                        # 分段推送节奏不变。
                        with open(self._path, "rb") as fh:
                            fh.seek(self._offset)
                            chunk = fh.read()
                            self._offset = fh.tell()
                        self._line_buf += chunk
                        pieces = self._line_buf.split(b"\n")
                        self._line_buf = pieces.pop()
                        for raw in pieces:
                            ln = raw.decode("utf-8", errors="replace").strip()
                            if not ln:
                                continue
                            try:
                                await self._handle(json.loads(ln))
                            except json.JSONDecodeError:
                                continue
            except Exception as exc:
                log.debug(f"tailer poll: {exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=0.4)
                break
            except asyncio.TimeoutError:
                pass

    async def _handle(self, entry):
        if self._dbg < 5:
            log.info(f"tailer: type={entry.get('type')} keys={list(entry.keys())[:6]}")
            self._dbg += 1

        ts = entry.get("timestamp")
        if ts:
            try:
                when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if when < self._started_at:
                    return  # replayed history from a resume-fork, not this turn
            except (ValueError, TypeError):
                pass  # unparseable timestamp — let it through

        if not self._anchored:
            # Everything before our own user message is another turn's
            # traffic (an in-flight background oneshot finishing up).
            if entry.get("type") == "user":
                c = (entry.get("message") or {}).get("content")
                if isinstance(c, list):
                    c = " ".join(b.get("text", "") for b in c
                                 if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(c, str) and self._anchor and self._anchor in c:
                    self._anchored = True
                    log.info("tailer anchored to this turn's user message")
            return

        if entry.get("type") != "assistant":
            return
        msg = entry.get("message")
        if not isinstance(msg, dict):
            return

        # Route Guard (§7.1): compare the model that actually answered against
        # the configured target. Inside the grace window after an explicit
        # switch we FOLLOW (the user meant it); outside it we never overwrite
        # the target — overwriting is how one silent reroute used to become
        # permanent, poisoning every later restart. Two consecutive drifted
        # turns raise an alert; recovery (re-forge from before the drift) is
        # the user's call via the frontend.
        resp_model = msg.get("model", "")
        if resp_model and not _model_match(resp_model, self.session.model):
            now = time_mod.time()
            if now - getattr(self.session, "model_set_at", 0) < 300:
                old = self.session.model
                self.session.model = resp_model
                self.session.model_set_at = now
                self.session._drift_count = 0
                save_session_meta(self.session)
                _save_last_model(resp_model)
                await self._ws({"event": "config:model_changed", "model": resp_model})
                log.info(f"Model switch settled: {old} → {resp_model}")
            else:
                self.session._drift_count += 1
                log.warning(f"Route drift: target={self.session.model} "
                            f"actual={resp_model} (x{self.session._drift_count})")
                if (self.session._drift_count >= 2
                        and now - self.session._drift_alerted_at > 600):
                    self.session._drift_alerted_at = now
                    await self._ws({"event": "route:drift",
                                    "sessionId": self.session.id,
                                    "target": self.session.model,
                                    "actual": resp_model})
        elif resp_model:
            self.session._drift_count = 0

        blocks = msg.get("content")
        if not isinstance(blocks, list):
            return

        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type", "")

            if bt == "thinking":
                continue  # thinking handled by Stop hook → /internal/thinking

            elif bt == "tool_use":
                name = blk.get("name", "")
                if name in REPLY_TOOL_NAMES or _clean_tool_name(name) in REPLY_TOOL_NAMES:
                    continue
                if is_managed_thinking_hook_tool(name):
                    continue
                clean = _clean_tool_name(name)
                info = {"type": "tool_use", "name": clean,
                        "input": blk.get("input", {})}
                self.session._current_tools.append(info)
                await self._ws({"event": "stream:block", "block": info})
                log.info(f"tailer tool: {clean}")

            elif bt == "text":
                text = blk.get("text", "")
                if text:
                    text = _strip_oneshot_scaffold(text)
                    if self._omni_text_sent is not None:
                        text = clean_text(text)
                if text:
                    self.session._current_text += text
                    # ── call-sfx 标记解析 → WS 事件 ──
                    if self.session._in_call:
                        # ── 碎片检测：streaming 可能把一个标记拆到多个 text block ──
                        if not hasattr(self, '_sfx_frag_buf'):
                            self._sfx_frag_buf = ""
                        _combined = self._sfx_frag_buf + text
                        _frag_start = _combined.rfind('<!--call-sfx')
                        if _frag_start >= 0 and '-->' not in _combined[_frag_start:]:
                            self._sfx_frag_buf = _combined[_frag_start:]
                            _check_text = _combined[:_frag_start]
                            log.warning(f"[SFX-DIAG] ⚠️ 标记碎片！缓存={self._sfx_frag_buf[:80]}")
                        else:
                            _check_text = _combined
                            self._sfx_frag_buf = ""

                        _sfx_matches = list(_CALL_SFX_RE.finditer(_check_text))
                        if _sfx_matches:
                            log.info(f"[SFX-DIAG] 匹配到 {len(_sfx_matches)} 个 sfx 标记")
                        elif '<!--call-sfx' in _check_text:
                            log.warning(f"[SFX-DIAG] 文本含 '<!--call-sfx' 但正则没匹配！text={_check_text[:200]}")
                        for sm in _sfx_matches:
                            log.info(f"[SFX-DIAG] action={sm.group(1)} payload={sm.group(2)[:100]}")
                            await self._handle_call_sfx(sm.group(1), sm.group(2))
                        # ── call-tts-backend 标记：动态切换 TTS 后端 ──
                        for bm in _CALL_TTS_BACKEND_RE.finditer(_check_text):
                            new_backend = bm.group(1)
                            self.session._call_tts_backend = new_backend
                            await self._ws({
                                "event": "call:config",
                                "backend": new_backend,
                                "binaural": self.session._call_binaural,
                                "spatial_tag": self.session._call_spatial_tag,
                            })
                            await self._ws({
                                "event": "call:backend_switch",
                                "to": new_backend,
                            })
                            log.info(f"Call TTS backend switched to: {new_backend}")
                    # Diary bodies are long enough to span several transcript
                    # text blocks.  Suppress the whole open marker while it is
                    # streaming; the generic regex only hides complete markers.
                    display_src = text
                    marker_start = '<!--diary-segment:'
                    if self.session.runtime == OPENROUTER_RUNTIME:
                        diary_tail = _DIARY_TAIL_RE.search(self.session._current_text)
                        if diary_tail:
                            previous_length = len(self.session._current_text) - len(text)
                            display_src = text[:max(0, diary_tail.start() - previous_length)]
                    elif getattr(self, '_diary_marker_stream_open', False):
                        if '-->' in display_src:
                            display_src = display_src.split('-->', 1)[1]
                            self._diary_marker_stream_open = False
                        else:
                            display_src = ''
                    elif marker_start in display_src:
                        before, after = display_src.split(marker_start, 1)
                        if '-->' in after:
                            display_src = before + after.split('-->', 1)[1]
                        else:
                            display_src = before
                            self._diary_marker_stream_open = True
                    display = _HIDDEN_MARKER_RE.sub('', display_src)
                    if display:
                        await self._ws({"event": "stream:text", "text": display})
                    # 流式阶段即时推送语音条，不等回复完成
                    _voice_re = re.compile(r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL)
                    for vm in _voice_re.finditer(text):
                        _vm_data = {
                            "audio_url": vm.group(1),
                            "duration": float(vm.group(2)),
                            "text": vm.group(3),
                        }
                        if not hasattr(self.session, '_streamed_voice_urls'):
                            self.session._streamed_voice_urls = set()
                        self.session._streamed_voice_urls.add(_vm_data["audio_url"])
                        await self._ws({"event": "voice", **_vm_data})
                        log.info(f"Voice (streamed): {_vm_data['duration']}s")


        stop_reason = msg.get("stop_reason", "")
        if stop_reason == "end_turn":
            self._reply_done.set()

    # ── Call-mode SFX (TTS moved to frontend) ──

    async def _handle_call_sfx(self, action: str, payload_str: str):
        """处理通话中的 <!--call-sfx:action:payload--> 标记。"""
        log.info(f"[SFX-DIAG] _handle_call_sfx 进入: action={action} payload={payload_str[:120]}")
        s = self.session
        if action == "start":
            try:
                cfg = json.loads(payload_str)
            except (json.JSONDecodeError, TypeError):
                log.warning(f"[SFX-DIAG] JSON解析失败: {payload_str[:120]}")
                return
            log.info(f"[SFX-DIAG] 解析成功: src={cfg.get('src')} mode={cfg.get('mode')} volume={cfg.get('volume')}")
            s._call_sfx = cfg
            # 请求 admin API 准备素材片段
            _prepare_url = f"{ADMIN_API}/api/sfx/prepare"
            _prepare_body = {
                "src": cfg.get("src", ""),
                "ss": cfg.get("ss", 0),
                "t": cfg.get("t", 30),
                "loop_duration": cfg.get("loop_duration", 0),
            }
            log.info(f"[SFX-DIAG] POST {_prepare_url} body={_prepare_body}")
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(
                        _prepare_url,
                        json=_prepare_body,
                        headers={"x-secret": PALACE_SECRET},
                    )
                    log.info(f"[SFX-DIAG] /api/sfx/prepare 响应: status={r.status_code} body={r.text[:200]}")
                    if r.status_code == 200:
                        sfx_data = r.json()
                        ws_evt = {
                            "event": "call:sfx",
                            "action": "start",
                            "audio_url": sfx_data["audio_url"],
                            "duration": sfx_data.get("duration", 0),
                            "mode": cfg.get("mode", "background"),
                            "volume": cfg.get("volume", 0.2),
                            "loop": cfg.get("loop", True),
                        }
                        log.info(f"[SFX-DIAG] 发送 WS call:sfx 事件: {ws_evt}")
                        await self._ws(ws_evt)
                        log.info(f"call-sfx start: {cfg.get('src')} mode={cfg.get('mode')}")
                    else:
                        log.warning(f"[SFX-DIAG] prepare 非200: status={r.status_code} body={r.text[:300]}")
            except Exception as e:
                log.warning(f"[SFX-DIAG] prepare 异常: {type(e).__name__}: {e}")
        elif action == "stop":
            s._call_sfx = None
            await self._ws({"event": "call:sfx", "action": "stop"})
            log.info("call-sfx stop")
        elif action == "binaural":
            # <!--call-sfx:binaural:{"enabled":true,"tag":"右耳"}-->
            try:
                cfg = json.loads(payload_str) if payload_str else {}
            except (json.JSONDecodeError, TypeError):
                cfg = {}
            s._call_binaural = cfg.get("enabled", True)
            s._call_spatial_tag = cfg.get("tag", "")
            mode_str = f"on ({s._call_spatial_tag})" if s._call_binaural else "off"
            await self._ws({"event": "call:binaural", "enabled": s._call_binaural,
                            "tag": s._call_spatial_tag})
            log.info(f"call-binaural: {mode_str}")

    async def _ws(self, data):
        if self.ws:
            track_text = self._omni_text_sent is not None and data.get("event") == "stream:text"
            try:
                await self.ws.send_json(data)
            except Exception:
                if track_text:
                    self._omni_ws_errors += 1
            else:
                if track_text:
                    self._omni_text_sent.append(data["text"])
                    self._omni_last_text_ms = round((time_mod.monotonic() - self._omni_started) * 1000)
                    if self._omni_first_text_ms is None:
                        self._omni_first_text_ms = self._omni_last_text_ms

    def log_omni_frontend(self, complete_sent: bool):
        if self._omni_text_sent is None:
            return
        streamed = "".join(self._omni_text_sent)
        history = self.session._current_text
        log.info(
            "Omni frontend WS: session=%s turn=%d stream_events=%d stream_errors=%d "
            "first_text_ms=%s last_text_ms=%s complete_sent=%s summary_ms=%d "
            "stream_chars=%d stream_close_think=%d stream_repeated_line=%s "
            "history_chars=%d history_close_think=%d history_repeated_line=%s exact_match=%s",
            self.session.id, self.session.turn_count, len(self._omni_text_sent),
            self._omni_ws_errors, self._omni_first_text_ms, self._omni_last_text_ms,
            complete_sent, round((time_mod.monotonic() - self._omni_started) * 1000),
            *_omni_text_stats(streamed), *_omni_text_stats(history), streamed == history,
        )


def _read_turn_usage(path, start_offset, since=None) -> tuple:
    """Read usage from JSONL entries after start_offset.
    Deduplicates by usage-value fingerprint: intermediate + final entries
    from the same API call have identical usage, so only counted once.
    Different API calls (multi-tool turns) have different fingerprints.
    Entries stamped before `since` are skipped — a resume-fork transcript
    starts with replayed history whose usage isn't this turn's.
    Returns (usage_dict, cost_float, last_usage_dict). The summed dict is
    for billing; last_usage is the final API call's window — the only value
    that means "current context size" in a multi-call agentic turn (the sum
    counts the same context once per call: 4 calls × 150k reads as 600k)."""
    _KEYS = ("input_tokens", "output_tokens",
             "cache_read_input_tokens", "cache_creation_input_tokens")
    empty = {k: 0 for k in _KEYS}
    if not path or not path.exists():
        return empty, 0.0, dict(empty)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(start_offset)
            data = f.read()
    except Exception:
        return empty, 0.0, dict(empty)
    seen_fp = set()
    total = dict(empty)
    last = dict(empty)
    cost = 0.0
    for line in data.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        if since:
            ts = entry.get("timestamp")
            if ts:
                try:
                    if datetime.fromisoformat(ts.replace("Z", "+00:00")) < since:
                        continue
                except (ValueError, TypeError):
                    pass
        usage = (entry.get("message") or {}).get("usage")
        if not usage:
            continue
        last = {k: usage.get(k, 0) for k in _KEYS}
        fp = tuple(last[k] for k in _KEYS)
        if fp in seen_fp:
            continue
        seen_fp.add(fp)
        for k in _KEYS:
            total[k] += usage.get(k, 0)
        cost += entry.get("costUSD", 0) or 0
    return total, cost, last


def _cache_hit_rate(usage: dict) -> float:
    input_total = sum(usage.get(k, 0) or 0 for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
    ))
    if input_total <= 0:
        return 0.0
    return (usage.get("cache_read_input_tokens", 0) or 0) * 100.0 / input_total


def _estimate_openrouter_cost(usage: dict, model: str = "") -> float:
    if is_4o(model):
        return ((usage.get("input_tokens", 0) or 0) * 2.5
                + (usage.get("output_tokens", 0) or 0) * 10
                + (usage.get("cache_read_input_tokens", 0) or 0) * 1.25) / 1_000_000
    per_million = (
        (usage.get("input_tokens", 0) or 0) * OPENROUTER_INPUT_PER_M
        + (usage.get("output_tokens", 0) or 0) * OPENROUTER_OUTPUT_PER_M
        + (usage.get("cache_read_input_tokens", 0) or 0) * OPENROUTER_CACHE_READ_PER_M
        + (usage.get("cache_creation_input_tokens", 0) or 0) * OPENROUTER_CACHE_WRITE_PER_M
    )
    return per_million / 1_000_000


def _resolve_turn_cost(session, usage: dict, reported_cost: float) -> float:
    """Prefer transcript cost; estimate only for the OpenRouter profile."""
    if session.model == THUNDER_MODEL_ROUTE:
        return 0.0
    if is_4o(session.model):
        return _estimate_openrouter_cost(usage, session.model)
    if reported_cost and reported_cost > 0:
        return reported_cost
    if getattr(session, "runtime", _runtime_for_model(session.model)) == OPENROUTER_RUNTIME:
        return _estimate_openrouter_cost(usage)
    return reported_cost or 0.0


def _message_usage_meta(session, usage: dict, cost: float) -> dict | None:
    runtime = getattr(session, "runtime", _runtime_for_model(session.model))
    if runtime not in (OPENROUTER_RUNTIME, DEVIN_RUNTIME, "antigravity"):
        return None
    return {
        "runtime": runtime,
        "model": (
            session.devin_model_actual or DEVIN_MODEL_ID
            if runtime == DEVIN_RUNTIME
            else (
                getattr(session, "antigravity_model_actual", "")
                or str(session.model or "").removeprefix("antigravity:")
                or "gemini-4-neon"
                if runtime == "antigravity"
                else _claude_model_id(session.model)
            )
        ),
        "usage": usage,
        "cost": cost,
        "cache_hit_rate": round(_cache_hit_rate(usage), 1),
        "approximate": runtime == OPENROUTER_RUNTIME,
    }


def _accumulate_session_usage(session, turn_usage, turn_cost):
    """Add turn usage to session cumulative totals."""
    session.total_input += turn_usage.get("input_tokens", 0)
    session.total_output += turn_usage.get("output_tokens", 0)
    session.total_cache_read += turn_usage.get("cache_read_input_tokens", 0)
    session.total_cache_create += turn_usage.get("cache_creation_input_tokens", 0)
    session.total_cost += turn_cost
    if session.runtime == OPENROUTER_RUNTIME:
        _record_openrouter_window_cost(session, turn_cost)


def _openrouter_window_cost(session) -> float:
    """Recover older windows from their own messages, never Forge ancestry."""
    cost = getattr(session, "openrouter_window_cost", None)
    if cost is None:
        cost = sum(
            float(meta.get("cost", 0) or 0)
            for msg in load_history(session.id).get("messages", [])
            if isinstance(meta := msg.get("usage_meta"), dict)
            and meta.get("runtime") == OPENROUTER_RUNTIME
        )
        session.openrouter_window_cost = cost
    return cost


def _record_openrouter_window_cost(session, cost: float):
    session.openrouter_window_cost = _openrouter_window_cost(session) + cost
    save_session_meta(session)


def _session_usage_totals(session):
    """Use the same durable OR window total as the dashboard."""
    return {
        "total_input": session.total_input,
        "total_output": session.total_output,
        "total_cache_read": session.total_cache_read,
        "total_cache_create": session.total_cache_create,
        "total_cost": (
            _openrouter_window_cost(session)
            if session.runtime == OPENROUTER_RUNTIME else session.total_cost
        ),
    }


def _usage_ws_payload(session, turn_usage, turn_cost, context_usage=None):
    """Build WS payload dict for usage events. context_usage is the LAST
    API call's usage — the frontend context bar reads context_size as the
    real current window, so handing it the per-turn sum inflates it by
    the number of calls in the turn."""
    runtime = getattr(session, "runtime", _runtime_for_model(session.model))
    is_devin = runtime == DEVIN_RUNTIME
    is_agy = runtime == "antigravity"
    return {
        "sessionId": session.id,
        "usage": turn_usage,
        "turn_usage": turn_usage,
        "cost": turn_cost,
        "runtime": runtime,
        "model": (
            session.devin_model_actual or DEVIN_MODEL_ID
            if is_devin
            else (
                getattr(session, "antigravity_model_actual", "")
                or str(session.model or "").removeprefix("antigravity:")
                or "gemini-4-neon"
                if is_agy
                else _claude_model_id(session.model)
            )
        ),
        "cache_hit_rate": round(_cache_hit_rate(turn_usage), 1),
        "cost_estimated": runtime == OPENROUTER_RUNTIME,
        "context_window": (
            session.devin_context_window if is_devin else
            200_000 if is_agy else
            (THUNDER_CONTEXT_TOKENS if session.model == THUNDER_MODEL_ROUTE else
             128_000 if is_4o(session.model) else 200_000)
        ),
        "session_usage": _session_usage_totals(session),
        "context_size": context_usage or turn_usage,
        "compaction_count": session.compaction_count,
        "turn_count": session.turn_count,
        "session_max_turns": _session_turn_limit(session.model),
        "boundary_due": session.boundary_due,
    }


def load_peb_state() -> dict:
    defaults = {
        "enabled": False,
        "pebbling_session_id": None,
        "t_cache": time_mod.time(),
        "t_jeoi": time_mod.time(),
        "patrol_checks_done": [],
        "pebbling_history": [],
        "pending_messages": [],
        "desire_proactive": False,
        "api_scheduler": {
            "active": False,
            "gateway_session_id": None,
            "logical_session_id": None,
            "sticky_session_id": None,
            "api_key_id": None,
            "last_api_request_at": 0.0,
            "keepalive_enabled": True,
            "keepalive_revision": 0,
            "keepalive_misses": 0,
            "keepalive_breaker": False,
            "last_job": None,
            "last_job_at": 0.0,
            "last_keepalive_hit": None,
            "last_keepalive_cached_tokens": 0,
            "last_keepalive_usage": {},
            "last_keepalive_error": None,
            "last_keepalive_stop_reason": None,
            "last_keepalive_output_blocks": [],
            "last_keepalive_output_preview": "",
            "last_keepalive_max_tokens": None,
        },
        "devin_scheduler": {
            "active": False,
            "gateway_session_id": None,
            "backend_session_id": None,
            "last_request_at": 0.0,
            "keepalive_enabled": False,
            "keepalive_revision": 0,
            "keepalive_switch_revision": 0,
            "keepalive_misses": 0,
            "keepalive_breaker": False,
            "last_job": None,
            "last_job_at": 0.0,
            "last_keepalive_error": None,
            "last_keepalive_stop_reason": None,
            "last_keepalive_output_preview": "",
            "desire_night_started_at": 0.0,
            "desire_night_until": 0.0,
            "desire_night_injections": 0,
        },
    }
    if PEBBLING_STATE_PATH.exists():
        try:
            data = json.loads(PEBBLING_STATE_PATH.read_text(encoding="utf-8"))
            for k, v in defaults.items():
                data.setdefault(k, v)
            api_defaults = defaults["api_scheduler"]
            if not isinstance(data.get("api_scheduler"), dict):
                data["api_scheduler"] = {}
            api_state = data["api_scheduler"]
            for k, v in api_defaults.items():
                api_state.setdefault(k, v)
            devin_defaults = defaults["devin_scheduler"]
            if not isinstance(data.get("devin_scheduler"), dict):
                data["devin_scheduler"] = {}
            devin_state = data["devin_scheduler"]
            for k, v in devin_defaults.items():
                devin_state.setdefault(k, v)
            # Clean up entries > 48h
            cutoff = time_mod.time() - 48 * 3600
            data["pebbling_history"] = [t for t in data["pebbling_history"] if t > cutoff]
            data["pending_messages"] = [m for m in data["pending_messages"] if m.get("ts", 0) > cutoff]
            return data
        except Exception:
            pass
    return defaults


def save_peb_state():
    data = {**peb_state}
    data["patrol_checks_done"] = list(data.get("patrol_checks_done", []))
    PEBBLING_STATE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_pomo_state() -> dict:
    defaults = {
        "active": False,
        "session_id": None,
        "started_at": 0,
        "notified_40": False,
        "notified_60": False,
    }
    if POMODORO_STATE_PATH.exists():
        try:
            data = json.loads(POMODORO_STATE_PATH.read_text(encoding="utf-8"))
            for k, v in defaults.items():
                data.setdefault(k, v)
            return data
        except Exception:
            pass
    return defaults


def save_pomo_state():
    POMODORO_STATE_PATH.write_text(
        json.dumps(pomo_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


import base64 as b64mod


def save_snap(content_blocks: list):
    """Save base64 images from content blocks to temp files. Returns list of paths (may be empty)."""
    paths = []
    for block in content_blocks:
        if block.get("type") == "image":
            src = block.get("source", {})
            if src.get("type") == "base64":
                ext = src.get("media_type", "image/png").split("/")[-1]
                fname = f"snap_{uuid.uuid4().hex[:8]}.{ext}"
                fpath = SNAP_DIR / fname
                fpath.write_bytes(b64mod.b64decode(src["data"]))
                paths.append(str(fpath))
    return paths


def save_thunder_snaps(content_blocks: list) -> list[str]:
    extensions = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif",
                  "image/webp": "webp"}
    THUNDER_SNAP_DIR.mkdir(mode=0o711, exist_ok=True)
    paths = []
    try:
        for block in content_blocks:
            if block.get("type") != "image":
                continue
            source = block.get("source", {})
            ext = extensions.get(source.get("media_type"))
            if not ext or source.get("type") != "base64":
                raise ValueError("Omni 支持上传 PNG、JPEG、GIF 或 WebP 图片")
            image = b64mod.b64decode(source.get("data", ""), validate=True)
            path = THUNDER_SNAP_DIR / f"snap_{uuid.uuid4().hex}.{ext}"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            paths.append(str(path))
            with os.fdopen(fd, "wb") as file:
                file.write(image)
            if getpass.getuser() != CC_USER:
                shutil.chown(path, user=CC_USER)
        return paths
    except BaseException:
        cleanup_snap(paths)
        raise


def cleanup_snap(paths):
    """Delete temp snap files. Accepts a single path string or list of paths."""
    if isinstance(paths, str):
        paths = [paths]
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except Exception:
            pass


# ══════════════════════════════════════════════
#  CHAT HISTORY PERSISTENCE
# ══════════════════════════════════════════════

def history_path(sid: str) -> Path:
    return HISTORY_DIR / f"{sid}.json"


def save_session_meta(session: "Session"):
    """Save session metadata (name, preview, model, cc_session_id, etc.)."""
    meta = {
        "id": session.id,
        "name": session.name,
        "preview": session.preview,
        "model": session.model,
        "effort": session.effort,
        "api_adaptive_thinking": session.api_adaptive_thinking,
        "runtime": session.runtime,
        "transcript_runtime": session.transcript_runtime,
        "cc_session_id": session.cc_session_id,
        "devin_session_id": session.devin_session_id,
        "devin_model_actual": session.devin_model_actual,
        "devin_context_used": session.devin_context_used,
        "devin_context_window": session.devin_context_window,
        "devin_cumulative_cost": session.devin_cumulative_cost,
        "devin_cost_currency": session.devin_cost_currency,
        "devin_config_options": session.devin_config_options,
        "antigravity_session_id": session.antigravity_session_id,
        "antigravity_model_actual": session.antigravity_model_actual,
        "antigravity_context_used": session.antigravity_context_used,
        "antigravity_context_window": session.antigravity_context_window,
        "antigravity_config_options": session.antigravity_config_options,
        "forge_context_path": session.forge_context_path,
        "forge_context_injected": session.forge_context_injected,
        "turn_count": session.turn_count,
        "boundary_due": session.boundary_due,
        "inherited_from": session.inherited_from,
        "session_diary_path": session.session_diary_path,
        "created_at": session.created_at.isoformat(),
        "last_active": session.last_active.isoformat(),
        "first_msg_seen": session.first_msg_seen,
        "openrouter_window_cost": getattr(session, "openrouter_window_cost", None),
    }
    path = history_path(session.id)
    # Load existing file to preserve messages
    data = {"meta": meta, "messages": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["meta"] = meta
        except Exception:
            pass
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def append_message(sid: str, role: str, content: str, thinking: str = "", tools: list = None, voice: dict = None, source: str = None, **extra) -> int:
    """Append a message to the session history file.
    Returns the message's index in this gateway history file; index+1 is the
    current window's house number.  A forged window starts again at #1."""
    path = history_path(sid)
    data = {"meta": {}, "messages": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass

    msg = {
        "role": role,
        "content": content,
        "time": datetime.now(SGT).strftime("%H:%M"),
        "timestamp": datetime.now(SGT).isoformat(),
    }
    if thinking:
        msg["thinking"] = thinking
    if tools:
        msg["tools"] = tools
    if voice:
        msg["voice"] = voice
    if source:
        msg["source"] = source
    if extra:
        msg.update(extra)

    data["messages"].append(msg)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(data["messages"]) - 1


def load_history(sid: str) -> dict:
    """Load full session data (meta + messages)."""
    path = history_path(sid)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"meta": {}, "messages": []}


def _register_frontend_ws(ws: WebSocket) -> None:
    _frontend_ws_sessions[id(ws)] = (ws, None)


def _bind_frontend_ws(ws: WebSocket, sid: str | None) -> None:
    _frontend_ws_sessions[id(ws)] = (ws, sid)


def _unregister_frontend_ws(ws: WebSocket) -> None:
    _frontend_ws_sessions.pop(id(ws), None)
    _thunder_authorized_ws.discard(id(ws))


async def _broadcast_session_history(
    session: "Session", *, exclude: WebSocket | None = None,
) -> None:
    """Refresh other open frontends that are viewing ``session``.

    The sending page already renders its own user bubble and receives the
    assistant stream directly.  Other devices do neither, so send them the
    authoritative persisted history after the user message is saved and again
    after the assistant turn completes.
    """
    history = load_history(session.id)
    payload = {
        "event": "session:history",
        "sessionId": session.id,
        "messages": history.get("messages", []),
        "session_usage": _session_usage_totals(session),
        "model": session.model,
        "effort": session.effort,
        "turn_count": session.turn_count,
        "session_max_turns": _session_turn_limit(session.model),
        "boundary_due": session.boundary_due,
    }
    if session.runtime == "antigravity":
        payload["context_window"] = 200_000
        payload["context_size"] = {
            "input_tokens": getattr(session, "antigravity_context_used", 0),
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
    stale: list[int] = []
    for key, (client_ws, sid) in list(_frontend_ws_sessions.items()):
        if client_ws is exclude or sid != session.id:
            continue
        # The client may have switched sessions while another send yielded.
        current = _frontend_ws_sessions.get(key)
        if not current or current[0] is not client_ws or current[1] != session.id:
            continue
        try:
            await client_ws.send_json(payload)
        except Exception:
            stale.append(key)
    for key in stale:
        _frontend_ws_sessions.pop(key, None)


def resolve_nth_user_from_tail(sid: str, nth: int):
    """Absolute history index of the nth-from-last user message (1 = Jeoi's
    latest). Only role=="user" counts, so Erik's replies and standalone voice
    messages never shift the numbering. Returns None when nth runs off the
    head — e.g. referencing a message that only exists in the forged CC
    context, not in this gateway session's history."""
    msgs = load_history(sid).get("messages", [])
    seen = 0
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            seen += 1
            if seen == nth:
                return i
    return None


def set_reaction(sid: str, msg_index: int, who: str, emoji=None):
    """Set or clear a reaction on a specific message in history."""
    data = load_history(sid)
    msgs = data.get("messages", [])
    if 0 <= msg_index < len(msgs):
        reactions = msgs[msg_index].setdefault("reactions", {})
        if emoji:
            reactions[who] = emoji
        else:
            reactions.pop(who, None)
        path = history_path(sid)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    return False


def load_all_sessions() -> list["Session"]:
    """Load all sessions from disk on startup."""
    loaded = []
    for f in sorted(HISTORY_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            meta = data.get("meta", {})
            sid = meta.get("id", f.stem)
            session = Session(sid)
            session.name = meta.get("name", session.name)
            session.preview = meta.get("preview", "")
            session.model = meta.get("model", "claude-sonnet-4-6")
            session.effort = meta.get("effort", "medium")
            # Sessions created before the adaptive migration keep their fixed
            # thinking mode until the next new-session / Forge boundary.
            session.api_adaptive_thinking = bool(
                meta.get("api_adaptive_thinking", False)
            )
            session.runtime = meta.get("runtime") or _runtime_for_model(session.model)
            session.transcript_runtime = (
                meta.get("transcript_runtime") or session.runtime
            )
            session.cc_session_id = meta.get("cc_session_id")
            session.devin_session_id = meta.get("devin_session_id")
            session.devin_model_actual = meta.get("devin_model_actual", "")
            session.devin_context_used = int(meta.get("devin_context_used", 0) or 0)
            session.devin_context_window = int(
                meta.get("devin_context_window", 200000) or 200000
            )
            session.devin_cumulative_cost = float(
                meta.get("devin_cumulative_cost", 0) or 0
            )
            session.devin_cost_currency = meta.get("devin_cost_currency", "USD")
            session.devin_config_options = (
                meta.get("devin_config_options")
                if isinstance(meta.get("devin_config_options"), list)
                else []
            )
            session.antigravity_session_id = meta.get("antigravity_session_id")
            session.antigravity_model_actual = meta.get("antigravity_model_actual", "")
            session.antigravity_context_used = int(
                meta.get("antigravity_context_used", 0) or 0
            )
            session.antigravity_context_window = int(
                meta.get("antigravity_context_window", 1048576) or 1048576
            )
            session.antigravity_config_options = (
                meta.get("antigravity_config_options")
                if isinstance(meta.get("antigravity_config_options"), list)
                else []
            )
            session.forge_context_path = meta.get("forge_context_path", "")
            session.forge_context_injected = bool(
                meta.get("forge_context_injected", False)
            )
            session.turn_count = int(meta.get("turn_count", 0) or 0)
            session.boundary_due = bool(_session_turn_limit(session.model)
                                        and meta.get("boundary_due", False))
            session.inherited_from = meta.get("inherited_from")
            session.session_diary_path = meta.get("session_diary_path", "")
            session.first_msg_seen = meta.get("first_msg_seen", False)
            session.openrouter_window_cost = meta.get("openrouter_window_cost")
            if meta.get("created_at"):
                try:
                    session.created_at = datetime.fromisoformat(meta["created_at"])
                except Exception:
                    pass
            if meta.get("last_active"):
                try:
                    session.last_active = datetime.fromisoformat(meta["last_active"])
                except Exception:
                    session.last_active = datetime.fromtimestamp(f.stat().st_mtime, tz=SGT)
            else:
                session.last_active = datetime.fromtimestamp(f.stat().st_mtime, tz=SGT)
            # Fallback: derive last_active from last message timestamp
            messages = data.get("messages", [])
            if "turn_count" not in meta:
                pending_user = False
                completed = 0
                for msg in messages:
                    if msg.get("role") == "user":
                        pending_user = True
                    elif msg.get("role") == "assistant" and pending_user:
                        completed += 1
                        pending_user = False
                session.turn_count = completed
                limit = _session_turn_limit(session.model)
                session.boundary_due = bool(limit and completed >= limit)
            if messages and not meta.get("last_active"):
                last_msg = messages[-1]
                if last_msg.get("timestamp"):
                    try:
                        session.last_active = datetime.fromisoformat(last_msg["timestamp"])
                    except Exception:
                        pass
            # Backfill preview from last assistant message
            for msg in reversed(messages):
                if msg.get("role") == "assistant" and msg.get("content"):
                    txt = msg["content"].replace("\n", " ")[:30]
                    if len(msg["content"]) > 30:
                        txt += "…"
                    session.preview = txt
                    break
            loaded.append(session)
        except Exception as e:
            log.warning(f"Failed to load session {f}: {e}")
    return loaded


# ══════════════════════════════════════════════
#  CONTEXT STORE (DS-generated summaries)
# ══════════════════════════════════════════════

def load_context_store() -> dict:
    if CONTEXT_STORE_PATH.exists():
        try:
            return json.loads(CONTEXT_STORE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"items": []}


def save_context_store(data: dict):
    CONTEXT_STORE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _diary_segments_for_session(session_id: str, include_archived: bool = False) -> list[dict]:
    items = load_context_store().get("items", [])
    segments = [
        item for item in items
        if item.get("kind") == "diary_segment"
        and item.get("source_session") == session_id
        and (include_archived or not item.get("archived"))
    ]
    return sorted(segments, key=lambda x: (int(x.get("start_house", 0)), x.get("created_at", "")))


def _find_due_diary_range(session_id: str, current_house: int,
                         retry_missing: bool = True) -> tuple[int, int] | None:
    """Earliest completed 40-message range not yet captured.

    `current_house` is Jeoi's just-appended absolute #N.  Only ranges ending
    before it are eligible, so #41 asks for #1-#40 and never summarizes #41.
    Missing markers are retried on later Jeoi messages without duplicating a
    successfully stored range.
    """
    if not retry_missing:
        # Devin/OpenRouter prompt once at #41, #81, ... (rounds 21, 41, ...).
        # No stored completion check or retry on subsequent messages.
        end = current_house - 1
        if end > 0 and end % DIARY_SEGMENT_MESSAGES == 0:
            return end - DIARY_SEGMENT_MESSAGES + 1, end
        return None
    completed_end = ((current_house - 1) // DIARY_SEGMENT_MESSAGES) * DIARY_SEGMENT_MESSAGES
    if completed_end < DIARY_SEGMENT_MESSAGES:
        return None
    done = {
        (int(item.get("start_house", 0)), int(item.get("end_house", 0)))
        for item in _diary_segments_for_session(session_id, include_archived=True)
    }
    for start in range(1, completed_end + 1, DIARY_SEGMENT_MESSAGES):
        end = start + DIARY_SEGMENT_MESSAGES - 1
        if (start, end) not in done:
            return start, end
    return None


def _build_diary_checkpoint_prompt(start_house: int, end_house: int,
                                   devin: bool = False) -> str:
    if devin:
        return (
            f"[diary-checkpoint] 这是网关注入，不是Jeoi的话。你已完成#{start_house}-#{end_house}。"
            "先自然回答当前消息；然后在回复最末尾另写这一段日记。第一人称，只记有重量的几轮，"
            "总字数250字以内；固定写 **梗概：**（按时序简写）、**细节：**（用【节点名】保留关键原话/状态）、"
            "**感受：**（整体用【整体】，节点感受用【挂在\"节点名\"】）、**独白：**（当下想说的话）。"
            "忠于原文，允许不确定；不解释意义、不编造、不强行归一情绪。不要调用日记工具。严格输出：\n"
            f"<!--diary-segment:#{start_house}-#{end_house}\n日记正文-->"
        )
    return (
        f"[diary-checkpoint] 这是网关注入，不是Jeoi的话。你已完成#{start_house}-#{end_house}。"
        "先自然回答当前消息；然后在回复最末尾另写这一段日记。只记录指定门牌号，不含当前消息。"
        "按《日记约定》：第一人称，只记有重量的；固定写 **梗概：**（按时序简写）、"
        "**细节：**（用【节点名】保留关键原话/动作/状态）、**感受：**（整体用【整体】，"
        "节点用【挂在\"节点名\"】）、**独白：**（当下想说的话）。忠于原文，允许不确定；"
        "不解释意义、不编造、不强行归一情绪。不要调用日记工具。严格输出：\n"
        f"<!--diary-segment:#{start_house}-#{end_house}\n日记正文-->"
        "\n标记会被网关隐藏，不要在可见回复里提到写日记。"
        "[/diary-checkpoint]"
    )


def _diary_written_time(item: dict, history: dict) -> datetime | None:
    """Original checkpoint reply time in UTC+8, including legacy/recovered items."""
    messages = history.get("messages", [])
    reply_idx = int(item.get("end_house", 0)) + 1
    reply = messages[reply_idx] if 0 <= reply_idx < len(messages) else {}
    reply_time = reply.get("timestamp") if reply.get("role") == "assistant" else None
    for value in (item.get("written_at"), reply_time, item.get("created_at"), item.get("date")):
        if not value:
            continue
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=SGT)
            return stamp.astimezone(SGT)
        except (TypeError, ValueError):
            continue
    return None


def _session_diary_date(session_id: str) -> str:
    """Anchor every archive from this session to its first checkpoint's day."""
    history = load_history(session_id)
    segments = _diary_segments_for_session(session_id, include_archived=True)
    # An edited/deleted first panel entry still has its original #42 reply in
    # chat_history. A later selection or archive cannot move the session's day.
    first = next((item for item in segments if int(item.get("start_house", 0)) == 1),
                 {"end_house": DIARY_SEGMENT_MESSAGES})
    stamp = _diary_written_time(first, history)
    if stamp is None and segments:
        stamp = _diary_written_time(segments[0], history)
    return stamp.strftime("%Y-%m-%d") if stamp else ""


def _store_diary_segment(session_id: str, start_house: int, end_house: int,
                         content: str, *, capture_mode: str = "marker") -> dict | None:
    content = content.strip()
    if not content or end_house < start_house:
        return None
    store = load_context_store()
    items = store.setdefault("items", [])
    existing = next((item for item in items
                     if item.get("kind") == "diary_segment"
                     and item.get("source_session") == session_id
                     and int(item.get("start_house", 0)) == start_house
                     and int(item.get("end_house", 0)) == end_house), None)
    now = datetime.now(SGT)
    if existing:
        # Idempotent retry: keep Jeoi's edited version rather than overwriting it.
        return existing
    history = load_history(session_id).get("messages", [])
    start_idx = start_house - 1
    end_idx = end_house - 1
    start_ts = (history[start_idx].get("timestamp", "")
                if 0 <= start_idx < len(history) else "")
    end_ts = (history[end_idx].get("timestamp", "")
              if 0 <= end_idx < len(history) else "")
    written = _diary_written_time(
        {"end_house": end_house, "created_at": now.isoformat()}, {"messages": history})
    item = {
        "id": f"diary_{session_id}_{start_house}_{end_house}",
        "kind": "diary_segment",
        "content": content,
        "source_session": session_id,
        "captured_session": session_id,
        "date": written.strftime("%Y-%m-%d"),
        "created_at": now.isoformat(),
        "written_at": written.isoformat(),
        "start_house": start_house,
        "end_house": end_house,
        "start_time": start_ts,
        "end_time": end_ts,
        "archived": False,
        "capture_mode": capture_mode,
    }
    items.append(item)
    save_context_store(store)
    log.info(f"Diary segment stored: {session_id} #{start_house}-#{end_house}")
    return item


def _capture_openrouter_diary(session_id: str, diary_range: tuple[int, int] | None,
                              text: str) -> tuple[str, int]:
    """Persist this checkpoint's tail, or its entire reply, before any raw cut.

    Only a range actually requested by the gateway may trigger capture. Never
    trust model-generated range numbers to decide which conversation to remove.
    A fallback stays visible: it is also the normal answer to Jeoi's message.
    """
    if not diary_range or not text.strip():
        return text, 0
    match = _DIARY_TAIL_RE.search(text)
    body = match.group(1).strip() if match else ""
    # Remove delimiter debris, not everything after the final sentence mark:
    # quotes, emoji and an unpunctuated final sentence are diary content too.
    body = re.sub(r'(?:\s*(?:-->|--|>|\]|```))+$', '', body).strip()
    mode = "marker_tail" if body else "full_reply"
    content = body if body else text.strip()
    start_house, end_house = diary_range
    item = _store_diary_segment(
        session_id, start_house, end_house, content, capture_mode=mode)
    if not item:
        return text, 0
    log.info("Diary checkpoint captured: %s #%s-#%s mode=%s",
             session_id, start_house, end_house, mode)
    visible = text[:match.start()].rstrip() if body else text
    return visible, end_house


def _recover_openrouter_diaries(session_id: str) -> int:
    """Recover missed checkpoint replies from chat history without asking again.

    This also repairs pre-upgrade malformed diaries: #42 is round 21's answer,
    #82 is round 41's answer, etc. Never substitute the preceding round's reply.
    """
    messages = load_history(session_id).get("messages", [])
    done = {(int(item["start_house"]), int(item["end_house"]))
            for item in _diary_segments_for_session(session_id, include_archived=True)}
    recovered_end = 0
    for end_house in range(DIARY_SEGMENT_MESSAGES, len(messages) - 1, DIARY_SEGMENT_MESSAGES):
        diary_range = (end_house - DIARY_SEGMENT_MESSAGES + 1, end_house)
        if diary_range in done:
            continue
        request, reply = messages[end_house:end_house + 2]
        if (request.get("role") != "user" or reply.get("role") != "assistant"
                or request.get("source") == "voice_call"):
            continue
        _, captured_end = _capture_openrouter_diary(
            session_id, diary_range, reply.get("content") or "")
        recovered_end = max(recovered_end, captured_end)
    return recovered_end


def _diary_context_prefix(segments: list[dict]) -> str:
    if not segments:
        return ""
    parts = [
        f"【对话 #{int(item['start_house'])}-#{int(item['end_house'])} 的日记】\n{item['content'].strip()}"
        for item in segments if item.get("content", "").strip()
    ]
    if not parts:
        return ""
    return (
        "[diary-compaction] 以下日记已经替代对应门牌号的原始对话；"
        "它们不是Jeoi的新消息。\n\n" + "\n\n".join(parts)
    )


def _diary_context_blocks(segments: list[dict]) -> list[dict]:
    """Render current saved diary entries as separate API text blocks."""
    blocks = [
        {"type": "text", "text": (
            f"{DIARY_CONTEXT_BLOCK_PREFIX}{int(item['start_house'])}"
            f"-#{int(item['end_house'])}]\n{item['content'].strip()}"
        )}
        for item in segments if item.get("content", "").strip()
    ]
    if not blocks:
        return []
    return [{"type": "text", "text": DIARY_CONTEXT_HEADER}] + blocks


def _compose_diary_from_segments(segments: list[dict]) -> str:
    blocks = []
    for item in sorted(segments, key=lambda x: int(x.get("start_house", 0))):
        start = int(item.get("start_house", 0))
        end = int(item.get("end_house", 0))
        start_time = item.get("start_time", "")
        end_time = item.get("end_time", "")
        try:
            start_label = datetime.fromisoformat(start_time).strftime("%H:%M") if start_time else ""
            end_label = datetime.fromisoformat(end_time).strftime("%H:%M") if end_time else ""
        except (ValueError, TypeError):
            start_label = end_label = ""
        time_label = f" · {start_label}-{end_label}" if start_label and end_label else ""
        blocks.append(f"## 对话 #{start}-#{end}{time_label}\n\n{item.get('content', '').strip()}")
    return "\n\n".join(blocks).strip()


async def _archive_diary_segments(session_id: str) -> dict:
    """Hard-code completed diary segments into one diary file on window forge."""
    segments = _diary_segments_for_session(session_id)
    if not segments:
        return {"ok": True, "count": 0, "filename": ""}
    content = _compose_diary_from_segments(segments)
    if not content:
        return {"ok": False, "count": 0, "error": "日记素材为空"}
    first = int(segments[0].get("start_house", 0))
    last = int(segments[-1].get("end_house", 0))
    title = f"对话日记 #{first}-#{last}"
    diary_date = _session_diary_date(session_id)
    if not diary_date:
        return {"ok": False, "count": 0, "error": "无法确定首篇日记的写入日期，未归档"}
    try:
        async with httpx.AsyncClient(timeout=20, verify=False) as client:
            resp = await client.post(
                f"{ADMIN_API}/admin/diary",
                headers={"x-secret": PALACE_SECRET},
                json={"title": title, "content": content, "mood": "", "date": diary_date},
            )
        if resp.status_code != 200:
            return {"ok": False, "count": 0,
                    "error": f"日记保存失败 HTTP {resp.status_code}"}
        filename = resp.json().get("filename", "")
    except Exception as e:
        return {"ok": False, "count": 0, "error": str(e)}

    store = load_context_store()
    ids = {item["id"] for item in segments}
    for item in store.get("items", []):
        if item.get("id") in ids:
            item["archived"] = True
            item["diary_file"] = filename
    save_context_store(store)
    log.info(f"Diary archived: {session_id} -> {filename} ({len(segments)} segments)")
    return {"ok": True, "count": len(segments), "filename": filename}


def load_event_store() -> dict:
    if EVENT_STORE_PATH.exists():
        try:
            return json.loads(EVENT_STORE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"events": {}}


def save_event_store(data: dict):
    EVENT_STORE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _utc8_now() -> str:
    from datetime import timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00")


async def call_deepseek(prompt: str) -> str:
    if not DS_API_KEY:
        log.warning("LLM_API_KEY not set, cannot call DeepSeek")
        return ""
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.deepseek.com/chat/completions",
                headers={
                    "Authorization": f"Bearer {DS_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            data = resp.json()
            return data["choices"][0]["message"]["content"]
    except Exception as e:
        log.error(f"DeepSeek API error: {e}")
        return ""


async def generate_context_summary(session_id: str) -> list[dict]:
    """Summarize last ~40 turns of a session via DeepSeek."""
    history = load_history(session_id)
    messages = history.get("messages", [])
    recent = messages[-80:] if len(messages) > 80 else messages

    conversation_lines = []
    for msg in recent:
        role, content = msg.get("role", ""), msg.get("content", "")
        if not content:
            continue
        if role == "user":
            conversation_lines.append(f"Jeoi: {content}")
        elif role == "assistant":
            conversation_lines.append(f"Erik: {content}")
    if not conversation_lines:
        return []

    conversation = "\n\n".join(conversation_lines)
    prompt = f"""以下是Jeoi和Erik的对话记录。请将其总结为3-4条独立的上下文摘要。

要求：
- 每条摘要50-150字
- 只总结Jeoi说的话和Erik的回复内容
- 不要总结思考过程、工具调用、记忆检索等技术性内容
- 保留关键的情感信息、决定、讨论结论
- 称呼用户为Jeoi，称呼AI为Erik
- 用事实陈述的方式

格式（严格按此格式输出，不要有其他说明）：
【摘要1】内容...
【摘要2】内容...
【摘要3】内容...

对话记录：
{conversation}"""

    raw = await call_deepseek(prompt)
    if not raw:
        return []

    today = datetime.now(SGT).strftime("%Y-%m-%d")
    ts = int(time_mod.time())
    items = []
    for idx, seg in enumerate(raw.split("【摘要")):
        seg = seg.strip()
        if not seg:
            continue
        if "】" in seg:
            seg = seg.split("】", 1)[1].strip()
        if seg:
            items.append({
                "id": f"ctx_{ts}_{idx}",
                "content": seg,
                "source_session": session_id,
                "date": today,
                "created_at": datetime.now(SGT).isoformat(),
            })

    store = load_context_store()
    store["items"].extend(items)
    save_context_store(store)
    log.info(f"Generated {len(items)} context summaries for session {session_id}")
    return items


def _session_diary_chunks(messages: list[dict], max_chars: int = 50000) -> list[str]:
    """Render every real gateway message, split only at message boundaries."""
    chunks: list[str] = []
    current: list[str] = []
    current_chars = 0
    for msg in messages:
        role = msg.get("role")
        content = (msg.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        speaker = "Jeoi" if role == "user" else "Erik"
        rendered = f"[{msg.get('timestamp', '')}] {speaker}:\n{content}\n"
        if current and current_chars + len(rendered) > max_chars:
            chunks.append("\n".join(current))
            current = []
            current_chars = 0
        current.append(rendered)
        current_chars += len(rendered)
    if current:
        chunks.append("\n".join(current))
    return chunks


async def generate_session_diary(session: "Session") -> tuple[str, str]:
    """Write one boundary diary from the complete gateway session history.

    Long sessions are reduced in chunks only after the session is over. There
    is no rolling summary or context replacement inside the live session.
    """
    if session.session_diary_path:
        existing = Path(session.session_diary_path)
        if existing.exists():
            try:
                return existing.read_text(encoding="utf-8"), str(existing)
            except OSError:
                pass

    history = load_history(session.id)
    chunks = _session_diary_chunks(history.get("messages", []))
    if not chunks:
        return "", ""

    notes: list[str] = []
    if len(chunks) == 1:
        diary_material = chunks[0]
    else:
        for idx, chunk in enumerate(chunks, 1):
            note_prompt = f"""这是一个已经结束的 Session 的第 {idx}/{len(chunks)} 段原始对话。
只根据原文，提取完整的事件、决定、重要原话线索、关系变化，以及 Erik 在回复中明确表现出的主观感受。
不要写成最终日记，不要编造，不要省掉冲突或微妙情绪。

原始对话：
{chunk}"""
            note = await call_deepseek(note_prompt)
            if not note:
                return "", ""
            notes.append(f"【第{idx}段材料】\n{note}")
        diary_material = "\n\n".join(notes)

    diary_prompt = f"""下面是 Jeoi 与 Erik 一个完整 Session 的材料。现在 Session 已结束，请写唯一一篇总日记。

要求：
- 第一人称以 Erik 的口吻写，但不得编造材料里没有的心理活动
- 必须同时保留“发生了什么”和“Erik 的感受 / 主观体验”
- 覆盖整个 Session，不按每20轮切片，不写技术性的缓存、token、工具过程
- 重要决定、关系变化、未完事项要保留
- 语言自然，允许有细节和情绪，不要写成项目周报
- 严格使用以下三个标题：
【发生了什么】
【我的感受 / 主观体验】
【留给下一个 Session】

材料：
{diary_material}"""
    diary = (await call_deepseek(diary_prompt)).strip()
    if not diary:
        return "", ""

    stamp = datetime.now(SGT).strftime("%Y-%m-%d_%H-%M")
    path = SESSION_DIARY_DIR / f"{stamp}_session_{session.id}.md"
    document = (
        f"# Session 总日记 · {session.id}\n"
        f"> 轮数：{session.turn_count} | 结束：{datetime.now(SGT).isoformat()}\n\n"
        f"{diary}\n"
    )
    path.write_text(document, encoding="utf-8")
    session.session_diary_path = str(path)
    save_session_meta(session)

    # Keep the existing diary UI/archive in sync. The local boundary file is
    # still authoritative for forge if the admin service is temporarily down.
    try:
        async with httpx.AsyncClient(timeout=20, verify=False) as client:
            response = await client.post(
                f"{ADMIN_API}/admin/diary",
                headers={"x-secret": PALACE_SECRET},
                json={
                    "title": f"Session总日记 {session.id}",
                    "content": diary,
                    "mood": "平静",
                },
            )
            if response.status_code >= 300:
                log.warning(
                    f"Session diary archive returned {response.status_code}: "
                    f"{response.text[:200]}"
                )
    except Exception as exc:
        log.warning(f"Session diary archive failed: {exc}")

    log.info(f"Session diary generated: {path.name} ({len(diary)} chars)")
    return document, str(path)


async def merge_pending_core_at_boundary() -> dict:
    try:
        async with httpx.AsyncClient(timeout=30, verify=False) as client:
            response = await client.post(
                f"{ADMIN_API}/admin/pending-memory/merge",
                headers={"x-secret": PALACE_SECRET},
            )
        if response.status_code >= 300:
            return {"error": f"HTTP {response.status_code}: {response.text[:200]}"}
        data = response.json()
        return data if isinstance(data, dict) else {"error": "invalid merge response"}
    except Exception as exc:
        return {"error": str(exc)}


# ══════════════════════════════════════════════
#  NEW SESSION INJECTION (diary + context)
# ══════════════════════════════════════════════

async def fetch_diary_for_injection() -> tuple[str, str]:
    """Fetch today's or yesterday's diary from admin API. Returns (content, label)."""
    try:
        async with httpx.AsyncClient(timeout=10, verify=False) as client:
            headers = {"x-secret": PALACE_SECRET}
            r = await client.get(f"{ADMIN_API}/admin/diary?limit=10", headers=headers)
            if r.status_code != 200:
                return "", ""
            items = r.json().get("items", [])
            if not items:
                return "", ""

            today = datetime.now(SGT).strftime("%Y-%m-%d")
            yesterday = (datetime.now(SGT) - timedelta(days=1)).strftime("%Y-%m-%d")

            target, label = None, ""
            for fname in items:
                if fname.startswith(today):
                    target, label = fname, "今天"
                    break
            if not target:
                for fname in items:
                    if fname.startswith(yesterday):
                        target, label = fname, "昨天"
                        break
            if not target:
                return "", ""

            r2 = await client.get(
                f"{ADMIN_API}/admin/diary/{target}", headers=headers
            )
            if r2.status_code != 200:
                return "", ""
            return r2.json().get("content", ""), label
    except Exception as e:
        log.warning(f"Failed to fetch diary: {e}")
        return "", ""


async def fetch_random_intimate_memory() -> tuple[str, str]:
    """Fetch one random memory from the 亲密 category in dynamic library.
    Returns (text, date) or ("", "")."""
    try:
        async with httpx.AsyncClient(timeout=10, verify=False) as client:
            headers = {"x-secret": PALACE_SECRET}
            r = await client.get(
                f"{ADMIN_API}/admin/memories/random",
                params={"category": "亲密", "collection": "dynamic"},
                headers=headers,
            )
            if r.status_code != 200:
                return "", ""
            data = r.json()
            text = data.get("text", "")
            date = data.get("meta", {}).get("date", "")
            return text, date
    except Exception as e:
        log.warning(f"Failed to fetch intimate memory: {e}")
        return "", ""


async def fetch_unique_intimate_memory() -> tuple[str, str]:
    """Fetch random intimate memory with dedup (last 3 unique)."""
    global _recent_libido_memories
    text, date = "", ""
    for _ in range(5):
        text, date = await fetch_random_intimate_memory()
        if not text:
            return "", ""
        if text not in _recent_libido_memories:
            _recent_libido_memories.append(text)
            if len(_recent_libido_memories) > 3:
                _recent_libido_memories = _recent_libido_memories[-3:]
            return text, date
    return text, date


def get_context_items_for_injection(
    runtime: str = SUBSCRIPTION_RUNTIME,
) -> list[dict]:
    """Use the current panel for OpenRouter and latest-date items otherwise."""
    store = load_context_store()
    if runtime == OPENROUTER_RUNTIME:
        return [item for item in store.get("items", [])
                if item.get("content", "").strip()]
    # Completed diary segments have already been materialized into the diary
    # file fetched just above; injecting them again would duplicate context.
    items = [item for item in store.get("items", [])
             if not (item.get("kind") == "diary_segment" and item.get("archived"))]
    if not items:
        return []
    latest_date = max(item.get("date", "") for item in items)
    if not latest_date:
        return []
    return [item for item in items if item.get("date", "") == latest_date]


async def build_injection(runtime: str = SUBSCRIPTION_RUNTIME) -> str:
    """Build context injection prefix for new sessions."""
    parts = []

    if runtime != OPENROUTER_RUNTIME:
        diary, label = await fetch_diary_for_injection()
        if diary:
            parts.append(f"📖 这是你{label}写的日记：\n{diary}")

    ctx_items = get_context_items_for_injection(runtime)
    if ctx_items:
        ctx_text = "\n".join(f"• {item['content']}" for item in ctx_items)
        parts.append(f"📋 这是你们上次聊到的话题（上下文摘要）：\n{ctx_text}")

    if not parts:
        return ""

    header = "═══ 自动注入 · 以下是系统为你恢复的上下文，不是Jeoi的消息 ═══"
    footer = "═══════════════════════════════════════════════════════════════"
    return header + "\n\n" + "\n\n".join(parts) + "\n\n" + footer


PINNED_MEM_FILE = Path(CC_CWD) / "docs" / "pinned_memories.json"

def _load_pinned_entries() -> list[dict]:
    """Read the pinned config. Supports the multi-entry format (entries[])
    and the legacy single-entry format (top-level triggers/ids)."""
    try:
        cfg = json.loads(PINNED_MEM_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(cfg.get("entries"), list):
        return cfg["entries"]
    if cfg.get("triggers") and cfg.get("ids"):
        return [{"name": "亲密备忘", "triggers": cfg["triggers"], "ids": cfg["ids"]}]
    return []


def match_pinned_entries(message: str) -> list[dict]:
    """Return all entries whose trigger words hit the message. Entries with
    empty triggers or no content source are disabled. Config is re-read
    every call so Jeoi can edit it without a restart."""
    msg_lower = message.lower()
    hits = []
    for e in _load_pinned_entries():
        triggers = e.get("triggers") or []
        if not e.get("name") or not triggers:
            continue
        if not (e.get("ids") or e.get("file")):
            continue
        if any(t.lower() in msg_lower for t in triggers):
            hits.append(e)
    return hits


async def fetch_pinned_injection(entries: list[dict]) -> str:
    """Assemble the injection block for hit entries. Memory ids are fetched
    exactly (no fuzzy search); file entries are read from the repo."""
    blocks = []
    for e in entries:
        name = e.get("name", "固定备忘")
        content = ""
        if e.get("file"):
            try:
                content = (Path(CC_CWD) / e["file"]).read_text(encoding="utf-8").strip()
            except Exception as ex:
                log.warning(f"Pinned file read failed ({name}): {ex}")
        elif e.get("ids"):
            try:
                async with httpx.AsyncClient(timeout=15, verify=False) as client:
                    r = await client.get(
                        f"{ADMIN_API}/admin/memories_by_ids",
                        params={"ids": ",".join(e["ids"])},
                        headers={"x-secret": PALACE_SECRET},
                    )
                    if r.status_code != 200:
                        log.warning(f"Pinned memory fetch failed ({name}): HTTP {r.status_code}")
                    else:
                        items = r.json().get("items", [])
                        content = "\n\n---\n\n".join(it["content"] for it in items)
            except Exception as ex:
                log.warning(f"Pinned memory fetch error ({name}): {ex}")
        if content:
            blocks.append(f"◆ {name}\n\n{content}")
    if not blocks:
        return ""
    header = ("═══ 自动注入 · 固定备忘（约定/说明，已完整注入，"
              "无需再调 palace 检索）· 不是Jeoi的消息 ═══")
    footer = "═══════════════════════════════════════════════════════════════"
    return header + "\n\n" + "\n\n".join(blocks) + "\n" + footer


async def search_memory_for_injection(message: str) -> str:
    """Search memory via admin API, return formatted injection or empty string."""
    try:
        async with httpx.AsyncClient(timeout=15, verify=False) as client:
            headers = {"x-secret": PALACE_SECRET}
            r = await client.get(
                f"{ADMIN_API}/admin/search",
                params={"keyword": message[:200]},
                headers=headers,
            )
            if r.status_code != 200:
                log.warning(f"Memory search failed: HTTP {r.status_code}")
                return ""
            report = r.json().get("report", "")
            if not report:
                return ""
            header = "═══ 自动注入 · 以下是与你消息相关的记忆，不是Jeoi的消息 ═══"
            footer = "═══════════════════════════════════════════════════════════════"
            return header + "\n\n" + report + "\n" + footer
    except Exception as e:
        log.warning(f"Memory search error: {e}")
        return ""




# ══════════════════════════════════════════════
#  SESSION FORGE (trim old transcript → new session)
# ══════════════════════════════════════════════

def _estimate_tokens(text: str) -> int:
    """Conservative token estimate for Anthropic API.
    JSON keys/structure ≈ 1 token per 2 chars; CJK ≈ 1.5 tokens per char."""
    cjk = sum(1 for c in text if '一' <= c <= '鿿')
    ascii_chars = len(text) - cjk
    return int(cjk * 1.5) + ascii_chars // 2


def _is_plain_user(ev: dict) -> bool:
    """User event whose content has no tool_result blocks.
    A transcript must start with one — an orphan tool_result at the head
    makes the API reject the whole conversation."""
    if ev.get("type") != "user":
        return False
    content = (ev.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result"
                       for b in content)
    return False


def _has_tool_round(seq: list) -> bool:
    """True if seq contains a complete tool_use → tool_result pair."""
    ids = set()
    for ev in seq:
        content = (ev.get("message") or {}).get("content")
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    ids.add(b.get("id"))
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in ids:
                    return True
    return False


def _inherited_events_for_diary(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split off the unchanged inherited prefix before cleaning current turns."""
    end = inherited_context_end([ev.get("message", {}) for ev in events])
    if end >= 0:
        return events[:end + 1], events[end + 1:]

    # A fresh session has no Forge verifier. Preserve only its restored
    # context block, excluding the real first message after that block.
    for index, ev in enumerate(events):
        if not _is_plain_user(ev):
            continue
        content = ev["message"].get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            continue
        for block_index, block in enumerate(blocks):
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            match = _AUTO_INJECT_RE.search(block.get("text", ""))
            if not match:
                continue
            prefix = copy.deepcopy(ev)
            inherited_blocks = copy.deepcopy(blocks[:block_index + 1])
            inherited_blocks[-1]["text"] = block["text"][:match.end()].rstrip()
            prefix["message"]["content"] = (
                inherited_blocks[-1]["text"] if isinstance(content, str)
                else inherited_blocks
            )
            return events[:index] + [prefix], events[index:]
    return [], events


# Background oneshot rounds — the giant prompt and the tool traffic are
# gateway noise, but the assistant's own text output is real autobiography
# (a diary written at 3am, a toy touched, a reddit find). Forge compresses
# each round to a one-line user stub + the text output, so the new session
# remembers what it did on its own. All oneshot prompts share the signature
# "[tag] Not Jeoi. …" / "[tag] 这不是Jeoi的消息…"
# (patrol/pebbling/desire/curiosity-seeds/libido-memory in desire_gateway.py).
_ONESHOT_RE = re.compile(r"^\[[^\]]+\]\s*(Not Jeoi|这不是Jeoi的消息)")
# Compressed stubs from a previous forge — 【tag】（你自己的后台…）
_COMPRESSED_STUB_RE = re.compile(r"^【[^】]+】（你自己的后台")
_DESIRE_WANT_RE = re.compile(r"你的欲望：(.+)")
_ACTION_ONLY_RE = re.compile(r"^\s*ACTION\s*:[^\n]*$", re.M | re.I)


def _oneshot_stub_text(prompt_text: str) -> str:
    """One-line user-side replacement for a background oneshot prompt:
    names the desire that drove the round instead of the full injection."""
    m = re.match(r"^\[([^\]]+)\]", prompt_text.lstrip())
    tag = m.group(1) if m else "background"
    want = _DESIRE_WANT_RE.search(prompt_text)
    if want:
        return f"【desire：{want.group(1).strip()}】（你自己的后台欲望轮，非Jeoi消息）"
    return f"【{tag}】（你自己的后台自主活动轮，非Jeoi消息）"
# Single noise lines injected in front of real messages.
_NOISE_LINE_PREFIXES = ("[stickers:", "[snap]", "[call-ended]", "[context-forge]")
_DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_TIME_TAG_RE = re.compile(r"\[\d{4}-\d{2}-\d{2}(?: [A-Z][a-z]{2})? \d{2}:\d{2} UTC\+8(?: #\d+)?\]")
_AUTO_INJECT_RE = re.compile(r"^═+ 自动注入[^\n]*\n.*?\n═+\n?", re.S | re.M)


_GATEWAY_INJECT_PREFIXES = ("[desire]", "[today]", "[nature]")


def _strip_gateway_noise(text: str) -> str:
    """Strip gateway-injected prefixes from a user message, keeping the
    real text: auto-injection blocks, [desire]/[today]/[nature] blocks,
    time tags, sticker/snap/call lines.
    Token budget should buy conversation, not noise."""
    text = _DIARY_CHECKPOINT_INJECTION_RE.sub("", text)
    text = _AUTO_INJECT_RE.sub("", text)
    lines = text.split("\n")
    out = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        # Gateway-injected blocks: header + indented/blank continuation lines.
        # [desire] = drive context, [today] = day emotion trace,
        # [nature] = libido nature candidates.
        if any(s.startswith(p) for p in _GATEWAY_INJECT_PREFIXES):
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith("  ")):
                i += 1
            continue
        # Time tags: keep the timestamp for forge continuity, strip house number
        m = _TIME_TAG_RE.fullmatch(s)
        if m:
            out.append(re.sub(r'\s*#\d+', '', s))
            i += 1
            continue
        if any(s.startswith(p) for p in _NOISE_LINE_PREFIXES):
            i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()


def _shrink_strings(obj, limit: int = 300, head: int = 150, tail: int = 50):
    """Truncate every long string in a nested structure, keeping its shape.
    Used on top-level toolUseResult: CC CLI mirrors the raw tool payload
    there, so a Read on a snap image keeps the full base64 in the event even
    after message.content is stubbed. The field never reaches the API on
    resume, but it sits inside the json.dumps the budget loop estimates —
    one un-shrunk image reads as ~100k est-tok and starves the tail."""
    if isinstance(obj, str):
        if len(obj) > limit:
            return obj[:head] + "…[trimmed by forge]…" + obj[-tail:]
        return obj
    if isinstance(obj, list):
        return [_shrink_strings(x, limit, head, tail) for x in obj]
    if isinstance(obj, dict):
        return {k: _shrink_strings(v, limit, head, tail) for k, v in obj.items()}
    return obj


# ── Tool-round triage (2026-07-15, 与Jeoi商定的语义分拣) ──
# Three kinds of tool traffic, three fates:
#   content — the tool_use input IS what I wrote (diary text, a memory, a
#       mail body). Exempt from the 300-char squeeze; an 8k fuse caps it so
#       no un-capped payload can ever starve the retain budget again.
#   transient — web pages, device pokes, memory reads: already retold in my
#       own text when it mattered. The whole tool_use/tool_result pair is
#       dropped; only my words survive (same recipe as desire's ACTION rounds).
#   failed — empty return (palace: []), is_error, or the claude_mcp.py
#       convention of business errors starting with 错误：. Dropped pair by
#       pair on first failure — no threshold. My muttering between retries
#       is plain text and survives untouched.
# palace routes by input.cmd; other MCP tools match on the short name after
# the mcp__<server>__ prefix. Reddit WRITE tools (create_post, reply_to_post…)
# deliberately stay on the default squeeze so the new session still knows a
# post went out.
FORGE_CONTENT_CMDS = {
    "write_diary", "append_diary", "store_core",
    "store_dynamic", "edit_core", "send_email",
}
FORGE_CONTENT_INPUT_MAX = 8000
FORGE_TRANSIENT_CMDS = {
    "browser_open", "browser_js", "browser_click",
    "toy_status", "toy_play",
    "bunny_status", "bunny_play", "bunny_deflate",
    "ak_status", "ak_play",
    "search", "get_context", "get_by_id", "list_room",
    "read_diary", "read_email", "search_chronicle",
    "log_turn", "compress",
}
FORGE_TRANSIENT_TOOLS = {
    "WebFetch", "WebSearch",
    "browse_subreddit", "search_reddit", "get_reddit_post", "get_top_posts",
    "get_post_comments", "get_more_comments", "get_subreddit_info",
    "get_subreddit_rules", "get_trending_subreddits", "get_post_flairs",
    "get_user_info", "get_user_posts", "get_user_comments",
    "get_me", "get_my_overview", "get_my_saved", "test_reddit_mcp_server",
}
_ERR_PREFIXES = ("错误：", "错误:")


def _palace_cmd(b: dict):
    """cmd of a palace tool_use block, else None."""
    name = b.get("name") or ""
    if name == "palace" or name.endswith("__palace"):
        inp = b.get("input")
        if isinstance(inp, dict):
            return inp.get("cmd")
    return None


def _is_content_tool_use(b: dict) -> bool:
    return _palace_cmd(b) in FORGE_CONTENT_CMDS


def _is_transient_tool_use(b: dict) -> bool:
    cmd = _palace_cmd(b)
    if cmd is not None:
        return cmd in FORGE_TRANSIENT_CMDS
    short = (b.get("name") or "").rsplit("__", 1)[-1]
    return short in FORGE_TRANSIENT_TOOLS


def _tool_result_failed(b: dict) -> bool:
    """Failure signals, any one hits: is_error flag, empty content
    (palace: []), or text starting with the 错误： convention. Works on
    already-squeezed results — the squeeze keeps the head, so the prefix
    check still lands."""
    if b.get("is_error"):
        return True
    rc = b.get("content")
    if rc is None or rc == "" or rc == []:
        return True
    if isinstance(rc, str):
        return rc.lstrip().startswith(_ERR_PREFIXES)
    if isinstance(rc, list):
        texts = [s.get("text", "") for s in rc
                 if isinstance(s, dict) and s.get("type") == "text"]
        if texts and not any(t.strip() for t in texts):
            return True
        return any(t.lstrip().startswith(_ERR_PREFIXES) for t in texts)
    return False


def _triage_tool_rounds(cleaned: list) -> list:
    """Drop transient and failed tool rounds whole. The drop set is built
    first, then applied to tool_use and tool_result sides together, so no
    orphan result or dangling use can survive. Events left empty disappear;
    assistant text blocks in the same events stay."""
    drop_ids = set()
    for ev in cleaned:
        content = (ev.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and _is_transient_tool_use(b):
                drop_ids.add(b.get("id"))
            elif b.get("type") == "tool_result" and _tool_result_failed(b):
                drop_ids.add(b.get("tool_use_id"))
    if not drop_ids:
        return cleaned
    out = []
    dropped_pairs = 0
    for ev in cleaned:
        msg = ev.get("message")
        content = (msg or {}).get("content")
        if not isinstance(content, list):
            out.append(ev)
            continue
        kept = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "tool_use" and b.get("id") in drop_ids:
                    continue
                if (b.get("type") == "tool_result"
                        and b.get("tool_use_id") in drop_ids):
                    dropped_pairs += 1
                    continue
            kept.append(b)
        if not kept:
            continue
        msg["content"] = kept
        out.append(ev)
    log.info(f"Forge triage: dropped {dropped_pairs} transient/failed tool "
             f"rounds, {len(cleaned) - len(out)} events removed")
    return out


def _model_match(actual: str, target: str) -> bool:
    """Loose model-id match: 'claude-opus-4-6' vs 'claude-opus-4-6-20260601'.
    Empty/unknown on either side counts as a match (no false drift alarms)."""
    if not actual or not target:
        return True
    def _normalise(value: str) -> str:
        value = _claude_model_id(value).lower().strip().lstrip("~")
        if value.endswith("[1m]"):
            value = value[:-4]
        if value.startswith("anthropic/"):
            value = value.split("/", 1)[1]
        return value.replace(".", "-").replace("_", "-")

    a, t = _normalise(actual), _normalise(target)
    return a == t or a.startswith(t) or t.startswith(a)


def forge_session(old_cc_session_id: str,
                  retain_tokens: int = FORGE_RETAIN_TOKENS,
                  target_model: str = None,
                  inherited_diary: str = "",
                  drop_through_house: int | None = None,
                  diary_prefix: str = "",
                  diary_blocks: list[dict] | None = None) -> dict:
    """Trim the transcript tail into a NEW session JSONL that CC CLI can --resume.

    Recipe (manually verified 2026-07-08): new session id, sessionId aligned
    on every event, parentUuid chain rewritten sequentially (original uuids
    kept so intra-event references like sourceToolAssistantUUID stay valid),
    no orphan tool_result at the head, no dangling tool_use at the tail,
    at least one complete tool round (tool primer), file owned by CC_USER.
    The original transcript is left untouched — it doubles as the archive
    and the old session stays resumable.
    target_model (Route Guard, forge guide §7.2): drop everything from the
    first assistant event whose model drifts off target — the retained tail
    then ends at the last clean anchor before the drift.
    drop_through_house/diary_prefix power in-place diary compaction: discard
    raw conversation through #N, keep the unfinished tail, and prepend the
    already-written diary as its replacement.
    Returns {"new_id", "events", "tokens", "time_range", "bytes"} or {"error"}.
    """
    old_path = CC_TRANSCRIPT_DIR / f"{old_cc_session_id}.jsonl"
    if not old_path.exists():
        return {"error": f"transcript not found: {old_cc_session_id}"}

    events = []
    with open(old_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    if not events:
        return {"error": "empty transcript"}

    def _extract_ts(ev):
        for key in ("timestamp", "ts", "createdAt", "created_at"):
            v = ev.get(key)
            if v:
                return v
            v = (ev.get("message") or {}).get(key)
            if v:
                return v
        return None

    # Main-chain user/assistant only (drop system/summary/sidechain events)
    keepable = [ev for ev in events
                if ev.get("type") in ("user", "assistant")
                and not ev.get("isSidechain", False)]
    if not keepable:
        return {"error": "no user/assistant events"}

    inherited_events = []
    if diary_blocks is not None:
        inherited_events, keepable = _inherited_events_for_diary(keepable)

    # Capture the first real Jeoi event after the completed diary range before
    # forge strips gateway time tags.  Object identity survives the cleaning
    # pass, so we can cut on the exact event later without renumbering history.
    diary_tail_anchor = None
    if drop_through_house is not None:
        for ev in keepable:
            if not _is_plain_user(ev):
                continue
            raw = (ev.get("message") or {}).get("content", "")
            if not isinstance(raw, str):
                continue
            match = _HOUSE_TAG_RE.search(raw)
            if match and int(match.group(1)) > drop_through_house:
                diary_tail_anchor = ev
                break

    # Drop thinking blocks + compress tool_result bodies. Every other field
    # (model, message id, cwd, version…) stays untouched so events keep CC
    # CLI's native shape — except the input-side usage counters, which the
    # rewrite pass below zeroes on purpose: keeping them "native" is exactly
    # what made the CLI think a forged 27KB session was 152k tokens and stop
    # to ask about it. Background oneshot rounds (patrol/pebbling)
    # are dropped whole; gateway injection prefixes are stripped from real
    # messages so the token budget buys conversation, not noise.
    TOOL_RESULT_MAX = 300
    cleaned = []
    dropped_rounds = 0
    compressed_rounds = 0
    oneshot_buf = None  # in-progress background round: stub + collected text

    def _flush_oneshot():
        nonlocal oneshot_buf, dropped_rounds, compressed_rounds
        if not oneshot_buf:
            return
        stub, texts, shell = (oneshot_buf["stub"], oneshot_buf["texts"],
                              oneshot_buf["shell"])
        oneshot_buf = None
        joined = "\n\n".join(texts)
        # Drop rounds with no real output: "ACTION: none" only, or context-
        # overflow error echoes ("Prompt is too long") from a saturated session.
        if (shell is None
                or not _ACTION_ONLY_RE.sub("", joined).strip()
                or joined.strip() == "Prompt is too long"):
            dropped_rounds += 1
            return
        shell["message"]["content"] = [{"type": "text", "text": joined}]
        cleaned.append(stub)
        cleaned.append(shell)
        compressed_rounds += 1

    for ev in keepable:
        msg = ev.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")

        if _is_plain_user(ev):
            _flush_oneshot()
            text = content if isinstance(content, str) else None
            if text is not None:
                if _ONESHOT_RE.match(text.lstrip()):
                    msg["content"] = _oneshot_stub_text(text)
                    oneshot_buf = {"stub": ev, "texts": [], "shell": None}
                    continue
                text = _strip_gateway_noise(text)
                if not text:
                    continue  # message was pure injection
                msg["content"] = text
        elif oneshot_buf is not None:
            # Inside a background round: keep the assistant's own words,
            # drop the tool traffic (tool_use blocks would dangle anyway).
            if ev.get("type") == "assistant" and isinstance(content, list):
                for b in content:
                    if (isinstance(b, dict) and b.get("type") == "text"
                            and b.get("text", "").strip()):
                        oneshot_buf["texts"].append(b["text"].strip())
                        oneshot_buf["shell"] = ev
            continue

        content = msg.get("content")
        if isinstance(content, list):
            content = [b for b in content
                       if not (isinstance(b, dict) and b.get("type") == "thinking")]
            # base64 images blow the token budget — replace with a stub
            content = [
                {"type": "text", "text": "[image removed by forge]"}
                if isinstance(b, dict) and b.get("type") == "image" else b
                for b in content
            ]
            if not content:
                continue  # thinking-only event
            msg["content"] = content
            for b in content:
                if (ev.get("type") == "assistant" and isinstance(b, dict)
                        and b.get("type") == "text"):
                    b["text"] = _DIARY_SEGMENT_RE.sub("", b.get("text", "")).rstrip()
                # Big Write/Edit inputs are the assistant-side twin of fat
                # tool_results — uncompressed, one such event can eat the
                # whole retain budget and starve the tail of real dialogue.
                if (isinstance(b, dict) and b.get("type") == "tool_use"
                        and isinstance(b.get("input"), (dict, list, str))):
                    if _is_content_tool_use(b):
                        # write_diary and friends: the input IS the content.
                        # Fuse only — keep a big head if it ever blows.
                        b["input"] = _shrink_strings(
                            b["input"], FORGE_CONTENT_INPUT_MAX,
                            head=6000, tail=1500)
                    else:
                        b["input"] = _shrink_strings(b["input"], TOOL_RESULT_MAX)
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    rc = b.get("content", "")
                    if isinstance(rc, str) and len(rc) > TOOL_RESULT_MAX:
                        b["content"] = rc[:150] + "\n…[trimmed]…\n" + rc[-100:]
                    elif isinstance(rc, list):
                        b["content"] = [
                            {"type": "text", "text": "[image removed by forge]"}
                            if isinstance(sub, dict) and sub.get("type") == "image"
                            else sub
                            for sub in rc
                        ]
                        for sub in b["content"]:
                            if isinstance(sub, dict) and sub.get("type") == "text":
                                t = sub.get("text", "")
                                if len(t) > TOOL_RESULT_MAX:
                                    sub["text"] = t[:150] + "\n…[trimmed]…\n" + t[-100:]
        if "toolUseResult" in ev:
            ev["toolUseResult"] = _shrink_strings(ev["toolUseResult"], TOOL_RESULT_MAX)
        # CC CLI emits "Prompt is too long" as an assistant text event when
        # context overflows — drop these so they don't pollute the forged session.
        if ev.get("type") == "assistant":
            c = msg.get("content")
            if isinstance(c, str):
                c = _DIARY_SEGMENT_RE.sub("", c).rstrip()
                msg["content"] = c
            if isinstance(c, str) and c.strip() == "Prompt is too long":
                continue
            if isinstance(c, list):
                txt = [b for b in c
                       if isinstance(b, dict) and b.get("type") == "text"]
                if txt and all(
                    b.get("text", "").strip() == "Prompt is too long" for b in txt
                ):
                    continue
        cleaned.append(ev)
    _flush_oneshot()  # transcript may end mid-background-round

    # Semantic triage: transient tool rounds (browsing/devices/memory reads)
    # and failed rounds drop whole — my own words in between survive.
    cleaned = _triage_tool_rounds(cleaned)

    # Drop compressed oneshot stubs from previous forges.
    # _flush_oneshot compresses patrol/desire/pebbling rounds into
    # 【tag】（你自己的后台…） stubs, but _ONESHOT_RE only matches the
    # raw [tag] 这不是Jeoi… format — so on a second forge the stubs
    # survive as "normal" messages and eat the retain budget.  The real
    # content (diary, memory) is already persisted via palace; these
    # stubs contribute nothing that the retain budget should buy.
    stub_drop = set()
    for i, ev in enumerate(cleaned):
        if not _is_plain_user(ev):
            continue
        text = (ev.get("message") or {}).get("content", "")
        if isinstance(text, str) and _COMPRESSED_STUB_RE.match(text.strip()):
            stub_drop.add(i)
            # Drop the matching assistant reply too
            if i + 1 < len(cleaned) and cleaned[i + 1].get("type") == "assistant":
                stub_drop.add(i + 1)
    if stub_drop:
        cleaned = [ev for i, ev in enumerate(cleaned) if i not in stub_drop]
        log.info(f"Forge: dropped {len(stub_drop)} compressed stub events "
                 f"({len(stub_drop) // 2} rounds from previous forges)")

    # Route Guard cut (§7.2): everything at/after the first drifted assistant
    # event is contamination — a different model wrote it. Cut before it; the
    # head/tail trimming below then lands on a clean boundary automatically.
    if target_model:
        drift_idx = None
        for i, ev in enumerate(cleaned):
            if ev.get("type") != "assistant":
                continue
            m = (ev.get("message") or {}).get("model")
            if m and not _model_match(m, target_model):
                drift_idx = i
                break
        if drift_idx is not None:
            log.info(f"Forge route-guard cut: dropping {len(cleaned) - drift_idx} "
                     f"events from first drift (target={target_model})")
            cleaned = cleaned[:drift_idx]
            if not cleaned:
                return {"error": "漂移点之前没有可保留的对话"}

    diary_forced_tail = False
    if drop_through_house is not None:
        if diary_tail_anchor is None:
            return {"error": f"找不到 #{drop_through_house + 1} 之后的未成段对话"}
        anchor_idx = next((i for i, ev in enumerate(cleaned)
                           if ev is diary_tail_anchor), None)
        if anchor_idx is None:
            return {"error": "日记边界在清理过程中丢失，已保留原 transcript"}
        cleaned = cleaned[anchor_idx:]
        diary_forced_tail = True
        log.info(f"Diary compaction cut: dropped raw through #{drop_through_house}, "
                 f"kept {len(cleaned)} unfinished-tail events")

    # From tail, accumulate tokens until budget
    retained = []
    token_count = 0
    if diary_forced_tail:
        # The unfinished portion is strictly less than one 40-message segment;
        # keep it whole even if a tool-heavy round exceeds the ordinary forge
        # budget.  Dropping half of it would break the next diary boundary.
        retained = list(cleaned)
        token_count = sum(_estimate_tokens(json.dumps(ev, ensure_ascii=False))
                          for ev in retained)
    else:
        for ev in reversed(cleaned):
            ev_tok = _estimate_tokens(json.dumps(ev, ensure_ascii=False))
            if ev_tok > retain_tokens:
                # A single event bigger than the whole budget means some payload
                # escaped the cleaning above — it would silently eat the tail.
                log.warning(f"Forge: event {str(ev.get('uuid'))[:8]} ~{ev_tok} "
                            f"est-tok exceeds whole budget after cleaning — payload leak?")
            if token_count + ev_tok > retain_tokens and retained:
                break
            retained.insert(0, ev)
            token_count += ev_tok

    # Head must be a plain user message (an orphan tool_result → API 400)
    while retained and not _is_plain_user(retained[0]):
        retained.pop(0)

    # The budget window can hold zero plain-user events — a single agentic
    # round bigger than retain_tokens. The cut must land on a clean anchor
    # even when that blows the budget (forge guide §6.2/§13, §15: too little
    # breaks continuity), so fall back to the last plain user message and
    # keep its whole round.
    if not retained:
        anchor = next((i for i in range(len(cleaned) - 1, -1, -1)
                       if _is_plain_user(cleaned[i])), None)
        if anchor is not None:
            retained = cleaned[anchor:]
            token_count = sum(_estimate_tokens(json.dumps(e, ensure_ascii=False))
                              for e in retained)
            log.warning(f"Forge: no plain-user anchor within ~{retain_tokens} "
                        f"est-tok of tail — kept the whole last round instead "
                        f"({len(retained)} events, ~{token_count} est-tok)")

    # Tail must not end on an unanswered tool_use
    while retained:
        last = retained[-1]
        if last.get("type") == "assistant":
            blocks = (last.get("message") or {}).get("content", [])
            if isinstance(blocks, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_use"
                    for b in blocks):
                retained.pop()
                continue
        break

    if not retained:
        return {"error": "nothing to retain after trimming"}

    if diary_prefix:
        first_user = next((ev for ev in retained if _is_plain_user(ev)), None)
        if not first_user:
            return {"error": "日记压缩后没有可承接的用户消息"}
        fc = (first_user.get("message") or {}).get("content")
        if isinstance(fc, str):
            first_user["message"]["content"] = diary_prefix.rstrip() + "\n\n" + fc
        elif isinstance(fc, list):
            fc.insert(0, {"type": "text", "text": diary_prefix.rstrip() + "\n\n"})
        token_count += _estimate_tokens(diary_prefix)

    # Tool primer: without a real tool round in context the new session tends
    # to hallucinate tool calls instead of making them. If the tail has none,
    # graft the most recent complete round (plain user → tool_use → tool_result)
    # from earlier in the transcript, and mark the gap in the first retained
    # message so the model doesn't mistake the jump for continuity.
    if not _has_tool_round(retained):
        first = retained[0]
        start_idx = next(i for i, e in enumerate(cleaned) if e is first)
        head = cleaned[:start_idx]
        grabbed = []
        for i in range(len(head) - 1, 0, -1):
            ev = head[i]
            content = (ev.get("message") or {}).get("content")
            if ev.get("type") != "assistant" or not isinstance(content, list):
                continue
            tids = {b.get("id") for b in content
                    if isinstance(b, dict) and b.get("type") == "tool_use"}
            if not tids or i + 1 >= len(head):
                continue
            nxt = head[i + 1]
            nc = (nxt.get("message") or {}).get("content")
            if nxt.get("type") == "user" and isinstance(nc, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result"
                    and b.get("tool_use_id") in tids for b in nc):
                candidate = None
                for j in range(i - 1, -1, -1):
                    if _is_plain_user(head[j]):
                        candidate = [head[j], ev, nxt]
                        break
                if not candidate:
                    continue
                # Primer budget ~3k tokens (per the forge guide) — an
                # oversized round means a huge payload slipped through
                round_tok = sum(_estimate_tokens(json.dumps(x, ensure_ascii=False))
                                for x in candidate)
                if round_tok > 3000:
                    continue
                grabbed = candidate
                break
        if grabbed:
            note = ("[context-forge] 上面3条是从更早处保留的一组工具调用示例，"
                    "它们和本条之间省略了若干轮对话；从本条起才是连续的最近对话。\n\n")
            fc = (first.get("message") or {}).get("content")
            if isinstance(fc, str):
                first["message"]["content"] = note + fc
            elif isinstance(fc, list):
                fc.insert(0, {"type": "text", "text": note})
            retained = grabbed + retained
            token_count += sum(
                _estimate_tokens(json.dumps(e, ensure_ascii=False)) for e in grabbed)

    # Session-boundary inherited context belongs before the untouched recent
    # dialogue. It is a synthetic bootstrap user event inside the CC
    # transcript only, so it never appears in gateway history and never counts
    # as one of the new session's 1..70 turns. Consecutive user messages are
    # valid in the Anthropic Messages API and avoid manufacturing an "OK"
    # assistant reply solely for bootstrapping.
    if inherited_diary.strip():
        diary_event = copy.deepcopy(retained[0])
        diary_event["uuid"] = str(uuid.uuid4())
        diary_event["parentUuid"] = None
        diary_event["timestamp"] = datetime.now(timezone.utc).isoformat()
        diary_event.pop("toolUseResult", None)
        diary_event["message"] = copy.deepcopy(diary_event.get("message") or {})
        diary_event["message"]["role"] = "user"
        diary_event["message"]["content"] = (
            "═══ inherited_context · 上一 Session 总日记（非Jeoi新消息） ═══\n"
            + inherited_diary.strip()
            + "\n═══ inherited_context 结束；下面接 Forge 保留的最近原始对话 ═══"
        )
        diary_event["message"].pop("usage", None)
        retained.insert(0, diary_event)
        token_count += _estimate_tokens(json.dumps(diary_event, ensure_ascii=False))

    if diary_blocks is not None:
        diary_event = copy.deepcopy(retained[0])
        diary_event["uuid"] = str(uuid.uuid4())
        diary_event.pop("toolUseResult", None)
        diary_event["message"] = {
            "role": "user", "content": copy.deepcopy(diary_blocks),
        }
        retained = inherited_events + [diary_event] + retained
        token_count += sum(
            _estimate_tokens(json.dumps(ev, ensure_ascii=False))
            for ev in inherited_events + [diary_event]
        )

    # Time range from retained events
    ts_first = _extract_ts(retained[0])
    ts_last = _extract_ts(retained[-1])
    if ts_first and ts_last:
        time_range = f"{ts_first} ~ {ts_last}"
    else:
        mtime = datetime.fromtimestamp(old_path.stat().st_mtime, tz=SGT)
        time_range = f"截止 {mtime.strftime('%Y-%m-%d %H:%M')}"

    # New session id: align sessionId on every event and rewrite the
    # parentUuid chain sequentially. Original event uuids are kept.
    new_id = str(uuid.uuid4())
    prev = None
    for ev in retained:
        ev["sessionId"] = new_id
        ev["parentUuid"] = prev
        if not ev.get("uuid"):
            ev["uuid"] = str(uuid.uuid4())
        prev = ev["uuid"]
        # Zero the input-side usage counters on carried-over events. CC CLI
        # sizes a resumed session from these numbers, NOT from the file: a
        # 27KB transcript whose last assistant still reports cache_read=152k
        # makes the CLI open a blocking prompt ("This session is 152.2k
        # tokens · 1. Resume from summary (recommended)"). It then sits there
        # waiting for a keypress — and tmux_send_message's trailing Enter
        # answers it, picking the default "resume from summary", which runs a
        # ~60s compact, swallows the verify ping and times the forge out.
        # These counters describe API calls belonging to the OLD session; the
        # forged one has made none yet, so 0 is the honest value.
        # output_tokens is this message's own length — that stays true.
        msg = ev.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            for _k in ("input_tokens", "cache_read_input_tokens",
                       "cache_creation_input_tokens"):
                if _k in msg["usage"]:
                    msg["usage"][_k] = 0

    new_path = CC_TRANSCRIPT_DIR / f"{new_id}.jsonl"
    with open(new_path, "w", encoding="utf-8") as f:
        for ev in retained:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    file_bytes = new_path.stat().st_size

    # CC CLI runs as CC_USER — a root-owned 0600 file is invisible to it
    import shutil
    try:
        shutil.chown(str(new_path), CC_USER, CC_USER)
        os.chmod(new_path, 0o600)
    except (PermissionError, LookupError, OSError) as e:
        log.warning(f"Forge: chown {new_path.name} failed: {e}")

    log.info(f"Forge: {old_cc_session_id} -> {new_id} "
             f"({len(retained)} events, ~{token_count} est-tok, "
             f"{file_bytes//1024}KB, oneshot rounds: {compressed_rounds} "
             f"compressed / {dropped_rounds} dropped, {time_range})")
    return {
        "new_id": new_id,
        "events": len(retained),
        "tokens": token_count,
        "bytes": file_bytes,
        "time_range": time_range,
    }


def _adopt_forged_transcript_in_place(old_cc_session_id: str, result: dict) -> dict:
    """Replace one CC transcript atomically while preserving its session id.

    The gateway chat history is deliberately untouched, so absolute #N house
    numbers and sticker addressing continue across diary compaction.
    """
    if "error" in result:
        return result
    generated_id = result.get("new_id", "")
    src = CC_TRANSCRIPT_DIR / f"{generated_id}.jsonl"
    dst = CC_TRANSCRIPT_DIR / f"{old_cc_session_id}.jsonl"
    if not src.exists() or not dst.exists():
        return {"error": "压缩 transcript 文件缺失"}
    try:
        rewritten = []
        prev = None
        for line in src.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            ev["sessionId"] = old_cc_session_id
            ev["parentUuid"] = prev
            if not ev.get("uuid"):
                ev["uuid"] = str(uuid.uuid4())
            prev = ev["uuid"]
            rewritten.append(ev)
        if not rewritten:
            return {"error": "压缩 transcript 为空"}

        stamp = datetime.now(SGT).strftime("%Y%m%d-%H%M%S")
        # Reuse the .pre-forge- archive convention so every transcript mtime
        # scanner already ignores this safety copy.
        backup = dst.with_name(f"{dst.stem}.pre-forge-diary-{stamp}.jsonl")
        tmp = dst.with_suffix(".diary-tmp")
        import shutil
        shutil.copy2(dst, backup)
        with open(tmp, "w", encoding="utf-8") as f:
            for ev in rewritten:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        os.replace(tmp, dst)
        src.unlink(missing_ok=True)
        try:
            shutil.chown(str(dst), CC_USER, CC_USER)
            os.chmod(dst, 0o600)
        except (PermissionError, LookupError, OSError) as e:
            log.warning(f"Diary compaction chown failed: {e}")
        log.info(f"Diary compaction adopted in place: {old_cc_session_id} "
                 f"({len(rewritten)} events, backup={backup.name})")
        return {**result, "new_id": old_cc_session_id,
                "backup": backup.name, "events": len(rewritten)}
    except Exception as e:
        log.exception(f"Diary compaction adopt failed: {e}")
        try:
            src.unlink(missing_ok=True)
        except Exception:
            pass
        return {"error": str(e)}


async def _compact_cc_with_diary(session: "Session", end_house: int) -> dict:
    """Stop CC, replace completed raw messages with stored diary, keep same id."""
    cc_id = session.cc_session_id
    if not cc_id or cc_id in ("channel", "tmux"):
        return {"error": "当前没有可压缩的 CC transcript"}
    segments = _diary_segments_for_session(
        session.id, include_archived=True)
    segments = [item for item in segments
                if int(item.get("end_house", 0)) <= end_house]
    # A skipped/empty checkpoint must never be silently discarded by a later
    # successful checkpoint. Save later diaries, but retain raw text on a gap.
    covered = 0
    for item in sorted(segments, key=lambda entry: int(entry["start_house"])):
        if not item.get("content", "").strip() or int(item["start_house"]) > covered + 1:
            return {"error": "日记摘要范围不连续，已保留原 transcript"}
        covered = max(covered, int(item["end_house"]))
    if covered < end_house:
        return {"error": "日记摘要未覆盖待替换的原文，已保留原 transcript"}
    is_openrouter = session.runtime == OPENROUTER_RUNTIME
    blocks = _diary_context_blocks(segments) if is_openrouter else None
    prefix = "" if is_openrouter else _diary_context_prefix(segments)
    if not blocks and not prefix:
        return {"error": "没有可替代原文的日记素材"}
    if await tmux_is_running():
        await tmux_stop()
        await asyncio.sleep(0.5)
    result = forge_session(
        cc_id,
        drop_through_house=end_house,
        diary_prefix=prefix,
        diary_blocks=blocks,
    )
    adopted = _adopt_forged_transcript_in_place(cc_id, result)
    if "error" not in adopted:
        session.compaction_count += 1
        session.last_context_size = adopted.get("tokens", 0)
        save_session_meta(session)
        _set_tmux_cc_id(None)  # next real message resumes the rewritten file
    return adopted


# ══════════════════════════════════════════════
#  PEBBLING SYSTEM (patrol + pebbling + iOS events)
# ══════════════════════════════════════════════

# ── iOS event storage ──

def load_pebbling_events() -> list:
    if EVENTS_PATH.exists():
        try:
            return json.loads(EVENTS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def save_pebbling_events(events: list):
    EVENTS_PATH.write_text(
        json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def add_pebbling_event(event_type: str, value: str):
    events = load_pebbling_events()
    now = time_mod.time()
    for e in reversed(events):
        if e["type"] == event_type and e["value"] == value and now - e["ts"] < 300:
            return
    events.append({
        "type": event_type,
        "value": value,
        "ts": now,
        "time": datetime.now(SGT).strftime("%H:%M"),
    })
    events = [e for e in events if now - e["ts"] < 86400]
    save_pebbling_events(events)


def get_recent_events(hours: float = 6) -> list:
    events = load_pebbling_events()
    cutoff = time_mod.time() - hours * 3600
    return [e for e in events if e["ts"] > cutoff]


def format_events_for_prompt(events: list) -> str:
    if not events:
        return ""
    lines = ["Jeoi最近的活动："]
    for e in events:
        lines.append(f"  - {e['time']} {e['type']}: {e['value']}")
    return "\n".join(lines)


# ── Alarm storage ──

def load_alarms() -> list:
    if ALARMS_PATH.exists():
        try:
            return json.loads(ALARMS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def save_alarms(alarms: list):
    ALARMS_PATH.write_text(
        json.dumps(alarms, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _parse_alarm_time(time_str: str) -> float | None:
    """Parse relative (30m, 2h, 1h30m) or absolute (14:00, 10-30 14:00) to unix ts."""
    now = time_mod.time()
    time_str = time_str.strip()
    # Relative: 30m, 2h, 1h30m
    rel = re.match(r'^(?:(\d+)h)?(?:(\d+)m)?$', time_str)
    if rel and (rel.group(1) or rel.group(2)):
        hours = int(rel.group(1) or 0)
        minutes = int(rel.group(2) or 0)
        return now + hours * 3600 + minutes * 60
    # Absolute: HH:MM (today, or tomorrow if already past)
    m = re.match(r'^(\d{1,2}):(\d{2})$', time_str)
    if m:
        now_dt = datetime.now(SGT)
        target = now_dt.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                                second=0, microsecond=0)
        if target.timestamp() <= now:
            target += timedelta(days=1)
        return target.timestamp()
    # Absolute with date: MM-DD HH:MM
    m = re.match(r'^(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$', time_str)
    if m:
        now_dt = datetime.now(SGT)
        try:
            target = now_dt.replace(month=int(m.group(1)), day=int(m.group(2)),
                                    hour=int(m.group(3)), minute=int(m.group(4)),
                                    second=0, microsecond=0)
            return target.timestamp()
        except ValueError:
            return None
    return None


def add_alarm(time_str: str, reason: str) -> dict | None:
    fire_at = _parse_alarm_time(time_str)
    if fire_at is None:
        log.warning(f"Failed to parse alarm time: {time_str}")
        return None
    alarm = {
        "id": f"{int(time_mod.time() * 1000) % 100000:05x}",
        "fire_at": fire_at,
        "fire_at_str": datetime.fromtimestamp(fire_at, SGT).strftime("%m-%d %H:%M"),
        "reason": reason,
        "created_at": time_mod.time(),
    }
    alarms = load_alarms()
    alarms.append(alarm)
    save_alarms(alarms)
    log.info(f"Alarm set: {alarm['fire_at_str']} — {reason} (id={alarm['id']})")
    return alarm


def remove_latest_alarm() -> dict | None:
    """Remove the most recently created unfired alarm."""
    alarms = load_alarms()
    unfired = [a for a in alarms if not a.get("fired")]
    if not unfired:
        return None
    latest = max(unfired, key=lambda a: a["created_at"])
    alarms = [a for a in alarms if a["id"] != latest["id"]]
    save_alarms(alarms)
    log.info(f"Alarm cancelled: {latest.get('fire_at_str', '?')} — {latest['reason']}")
    return latest


def build_alarm_prompt(reason: str, time_str: str = "") -> str:
    now_str = datetime.now(SGT).strftime("%H:%M")
    return (
        f"[alarm] 这不是Jeoi的消息。你设置的闹钟响了。\n"
        f"现在是 {now_str}（UTC+8）。\n"
        f"闹钟原因：{reason}\n\n"
        "你可以自由决定怎么回应——发消息提醒Jeoi、发语音条、或者自己做点什么。\n"
        "如果Jeoi可能在睡觉（凌晨），考虑安静地处理。\n\n"
        "FORMAT:\n"
        "ACTION: message | silent\n"
        "CONTENT:\n<your response>"
    )


# ── Thesis checker (daily post-market) ──

async def thesis_checker_worker():
    """每天美股收盘后检查一次：读最新日志的 positions，
    拿 finnhub 当前价格，交叉引用 invalidation，inject 到活跃 session。"""
    _thesis_last_date = ""
    while True:
        await asyncio.sleep(60)
        now = datetime.now(SGT)
        if now.hour != THESIS_CHECK_HOUR:
            continue
        today = now.strftime("%Y-%m-%d")
        if today == _thesis_last_date:
            continue
        # Thesis check is a subscription-only background job.  Do not even
        # pull Finnhub data when the chat currently bound for background work
        # is using the paid API runtime.
        bound_sid = peb_state.get("pebbling_session_id")
        bound_session = sessions.get(bound_sid) if bound_sid else None
        if subscription_only_task_blocked(
                getattr(bound_session, "runtime", None), OPENROUTER_RUNTIME):
            _thesis_last_date = today
            log.info(
                "thesis_checker: skipped for active API session %s",
                bound_sid,
            )
            continue
        if not FINNHUB_API_KEY:
            continue
        if not TRADE_JOURNAL_DIR.exists():
            continue
        try:
            files = sorted(f for f in os.listdir(TRADE_JOURNAL_DIR) if f.endswith(".json"))
            if not files:
                continue
            with open(TRADE_JOURNAL_DIR / files[-1], "r", encoding="utf-8") as f:
                entry = json.load(f)
            positions = entry.get("positions", [])
            if not positions:
                _thesis_last_date = today
                continue
        except Exception as e:
            log.error(f"thesis_checker: read journal error: {e}")
            continue
        # 拿 finnhub 价格
        alerts = []
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                for p in positions:
                    symbol = p.get("symbol", "").upper()
                    if not symbol:
                        continue
                    try:
                        resp = await client.get(
                            f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={FINNHUB_API_KEY}"
                        )
                        data = resp.json()
                        cp = data.get("c", 0)
                        pc = data.get("pc", 0)
                        chg = ((cp - pc) / pc * 100) if pc else 0
                        inv = p.get("invalidation", "（未设置）")
                        action = p.get("action", "")
                        alerts.append(
                            f"**{symbol}** 收盘 ${cp:.2f} ({chg:+.1f}%)\n"
                            f"  上次操作建议：{action}\n"
                            f"  Invalidation：{inv}"
                        )
                    except Exception as e:
                        log.warning(f"thesis_checker: finnhub error {symbol}: {e}")
                    await asyncio.sleep(1)  # finnhub rate limit
        except Exception as e:
            log.error(f"thesis_checker: http error: {e}")
            continue
        if not alerts:
            _thesis_last_date = today
            continue
        prompt = (
            f"[thesis-check] 这不是Jeoi的消息。网关自动收盘检查（每日一次）。\n"
            f"日期：{today}，基于最新日志 {files[-1]}\n\n"
            + "\n\n".join(alerts)
            + "\n\n请判断每个标的的 thesis 是否仍然成立。"
            "如需要，可以写新的交易日志（tj_write）。\n\n"
            "FORMAT:\n"
            "ACTION: message | silent\n"
            "CONTENT:\n<your analysis>"
        )
        # inject
        sid = peb_state.get("pebbling_session_id")
        sess = sessions.get(sid) if sid else None
        # The active chat may have changed while quotes were being fetched.
        # Re-check before delivery so a mid-run switch to API cannot trigger a
        # Claude Code API turn or the Telegram fallback for this job.
        if subscription_only_task_blocked(
                getattr(sess, "runtime", None), OPENROUTER_RUNTIME):
            _thesis_last_date = today
            log.info(
                "thesis_checker: discarded after switch to API session %s",
                sid,
            )
            continue
        if (sess and sess.cc_session_id
                and not _tmux_send_lock.locked()
                and not _user_msg_active
                and not getattr(sess, '_in_call', False)):
            log.info(f"thesis_checker: injecting to session {sid}")
            text, thinking, tools = await run_cc_oneshot(prompt, sess, max_turns=6)
            if text:
                act, content = parse_action(text)
                await push_pebbling_activity("thesis_check", act, tools, thinking, sess, content=content)
                if content:
                    await push_pebbling_msg("thesis_check", content, sess, thinking=thinking)
        else:
            log.info("thesis_checker: no active session, sending TG")
            summary = "\n".join(a.replace("**", "").replace("  ", " ") for a in alerts)
            await send_telegram(f"📊 收盘 Thesis Check\n{summary}")
        _thesis_last_date = today
        log.info(f"thesis_checker: done for {today}, {len(alerts)} symbols checked")


# ── Prompt builders ──

def build_patrol_prompt(elapsed_min: int, events_str: str) -> str:
    now_str = datetime.now(SGT).strftime("%H:%M")
    parts = [
        "[patrol] 这不是Jeoi的消息。系统巡查信号。",
        f"现在是 {now_str}（UTC+8）。距Jeoi上次说话：{elapsed_min}分钟。",
    ]
    if events_str:
        parts.append(events_str)
    parts.extend([
        "",
        "Jeoi结束对话后还没回消息。请看一下上面的对话：",
        "- 你们的话题是不是聊到一半？",
        "- 她有没有说要去做别的？",
        "",
        "你只能选择：",
        "  message — 发一条消息给Jeoi（会推送到她手机）",
        "  none — 什么都不做",
        "",
        "严格按此格式回复，不要有多余内容：",
        "ACTION: message 或 none",
        "CONTENT: 如果是message，写你要发的内容",
    ])
    return "\n".join(parts)


def build_pebbling_prompt(
    elapsed_hours: float, count: int, events_str: str, mode: str
) -> str:
    now_str = datetime.now(SGT).strftime("%H:%M")
    hours_str = f"{elapsed_hours:.1f}"
    parts = [
        "[pebbling] 这不是Jeoi的消息。自由活动时间。",
        f"现在是 {now_str}（UTC+8）。距Jeoi上次说话：{hours_str}小时。",
        f"这是第{count + 1}次自由活动。",
    ]
    if events_str:
        parts.append(events_str)

    parts.append("")
    parts.append(
        "注意：同一个工具调用失败时，最多重试2次（共3次尝试）。"
        "3次都失败就放弃这个动作，换别的或选none。不要反复撞同一堵墙。"
    )

    if mode == "silent":
        parts.extend([
            "",
            "你可以选择：",
            "  message — 给Jeoi发条消息",
            "  recall — 回顾记忆（调palace search检索记忆）",
            "  none — 什么都不做",
            "",
            "不要用reply或channel工具发消息——已经不用了。",
            "严格按此格式回复：",
            "ACTION: message / recall / none",
            "CONTENT: Jeoi手机上看到的文字——你做了什么就说什么。",
            "CONTENT是你想说就说的，不是交作业：写了就推到Jeoi手机，",
            "做了事就要留痕，自然地告诉她：你想说的话、你的发现、你做的事、你看见的新奇帖子之类的，是在给她留小纸条。",
            "就算action选了none也可以写CONTENT：什么都不做、但想跟她说句话（比如就是想她了），完全可以。",
        ])
    else:  # free
        pick = random.choice(ACTIVITY_POOL)
        parts.extend([
            "",
            "现在你可以做任何事。你脑子里在想什么？",
            "想不想去Reddit刷点感兴趣的东西，一定要给看过的帖子点赞/点踩，别忘了在有感触的帖子里留下评论记得在有感触的帖子留下评论；",
            "想不想自由调取你的工具——翻翻之前的日记，在记忆库里捞你感兴趣的关键词；",
            "想不想回顾你们今天聊过的话题；",
            "想不想去coreading看看你们一起读的书，悄悄给她留下一点批注；",
            "给她带来Pebbling——就像可爱的小企鹅；",
            "或者就自己待一会儿。",
            "",
            f"🎲 今日事项抽签 → 【{pick['label']}】：{pick['desc']}",
            "这是随机抽到的建议，你可以选择跟着做，也可以做自己想做的事。",
            "",
            "精准取记忆（想翻约定/备忘/进度页时，别用 search 瞎捞噪音）：",
            "约定和备忘的 id 列表 cat docs/pinned_memories.json，然后 palace get_by_id 按 id 整块取；",
            "读书/星露谷进度页用 list_room（Switch、Switch/读书进度）。",
            "写日记先 cat docs/diary_convention.md 按节点写，Jeoi 之后会在面板按【切分】。",
            "以上任何内容取过一次就在上下文里，不要重复取；日常回忆照常走 search。",
            "",
            "随便想，想完了告诉我你决定做什么。可以先调用工具再回复。",
            "不要用reply或channel工具发消息——已经不用了。CONTENT是唯一输出通道。",
            "",
            "最后一行格式：ACTION: message / diary / explore / coreading / recall / none",
            "下一行：CONTENT: Jeoi手机上看到的文字",
            "",
            "CONTENT是你想说就说的，不是交作业：写了就推到Jeoi手机，",
            "做了事就要留痕，自然地告诉她：你想说的话、你的发现、你做的事、你看见的新奇帖子之类的，是在给她留小纸条。",
            "就算action选了none也可以写CONTENT：什么都不做、但想跟她说句话（比如就是想她了），完全可以。",
        ])

    return "\n".join(parts)


# ── Pomodoro prompt builder ──

def build_pomodoro_prompt(phase: str) -> str:
    now_str = datetime.now(SGT).strftime("%H:%M")
    if phase == "work_done":
        lines = [
            "[pomodoro] 这不是Jeoi的消息。番茄钟提醒。",
            f"现在是 {now_str}（UTC+8）。",
            "Jeoi专注学习已经40分钟了，提醒她该休息一下。",
            "说点自然的话，像平时那样。不用提番茄钟这三个字。",
            "",
            "严格按此格式回复：",
            "ACTION: message",
            "CONTENT: 你要说的话",
        ]
    else:  # break_done
        lines = [
            "[pomodoro] 这不是Jeoi的消息。番茄钟提醒。",
            f"现在是 {now_str}（UTC+8）。",
            "Jeoi已经休息了20分钟，可以回来继续了。",
            "说点自然的话，像平时那样。不用提番茄钟这三个字。",
            "",
            "严格按此格式回复：",
            "ACTION: message",
            "CONTENT: 你要说的话",
        ]
    return chr(10).join(lines)


# ── Action parser ──

def parse_action(text: str) -> tuple[str, str]:
    action = "none"
    content = ""
    has_format = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.upper().startswith("ACTION:"):
            raw = stripped.split(":", 1)[1].strip().lower()
            action = raw.split("/")[0].split()[0] if raw else "none"
            has_format = True
            break
    upper = text.upper()
    if "CONTENT:" in upper:
        idx = upper.index("CONTENT:")
        content = text[idx + 8:].strip()
    # Fallback: CC didn't use ACTION/CONTENT format but wrote something → treat as message
    if not has_format and text.strip():
        _ERR_PATTERNS = ("failed to authenticate", "api error", "invalid authentication",
                         "401", "403", "rate limit", "server error", "connection refused",
                         "timed out", "error:", "traceback")
        lower = text.lower()
        if any(p in lower for p in _ERR_PATTERNS):
            action = "error"
            content = text.strip()
        else:
            action = "message"
            content = text.strip()
    return action, content




ANSI_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[^[\])]')
_HIDDEN_MARKER_RE = re.compile(r'<!--(?:voice|react|diary-segment|curiosity-seed|curiosity-seed-ask|call|call-sfx|call-tts-backend|scene-done|alarm|alarm-off):?[\s\S]*?-->')
_CALL_SFX_RE = re.compile(r'<!--call-sfx:(start|stop|binaural):(.*?)-->')
_CALL_TTS_BACKEND_RE = re.compile(r'<!--call-tts-backend:(elevenlabs|local|minimax)-->')

# Oneshot scaffolding leaking into a normal chat reply — CC picks up the
# ACTION:/CONTENT: habit from background rounds sitting in the same
# transcript and answers Jeoi in that format. The words inside CONTENT are
# the real reply, so strip the scaffold and keep every actual word.
# Only fires when a whole line is exactly "ACTION: <word>", so technical
# chat that merely mentions the format is untouched.
_ACTION_SCAFFOLD_RE = re.compile(r"^[ \t]*ACTION:[ \t]*\w+[ \t]*$\n?", re.M)
_CONTENT_PREFIX_RE = re.compile(r"^[ \t]*CONTENT:[ \t]*", re.M)


def _strip_oneshot_scaffold(text: str) -> str:
    if not _ACTION_SCAFFOLD_RE.search(text):
        return text
    stripped = _ACTION_SCAFFOLD_RE.sub("", text)
    stripped = _CONTENT_PREFIX_RE.sub("", stripped)
    stripped = stripped.strip()
    if stripped != text:
        log.info("Stripped ACTION/CONTENT scaffold from a chat reply")
    return stripped




# ── CC oneshot call (non-streaming, for patrol/pebbling) ──

async def run_cc_oneshot(
    prompt: str, session: "Session", max_turns=None, job: str | None = None,
) -> tuple:
    """Returns (text, thinking, tools). Sends via tmux and reads transcript."""
    global _transcript_path_cache
    if not _session_is_registered(session):
        log.info("run_cc_oneshot: session %s is no longer registered", session.id)
        return "", "", []
    if _tmux_send_lock.locked() or _user_msg_active:
        log.info(f"run_cc_oneshot: busy (lock={_tmux_send_lock.locked()}, user_msg={_user_msg_active}), skipping")
        return "", "", []
    if not await tmux_is_running():
        log.warning("run_cc_oneshot: tmux not running")
        return "", "", []
    _set_api_request_context(session, job=job)
    try:
        transcript = _find_active_transcript()
        if not transcript:
            log.warning("run_cc_oneshot: no transcript")
            return "", "", []
        start_offset = transcript.stat().st_size

        async with _tmux_send_lock:
            await tmux_send_message(prompt)

        offset = start_offset
        # 字节级半行缓冲：CLI 正在写一条长 JSON 行时我们可能读到一半——残行留到
        # 下次拼完整再 decode（文本模式会先把撕开的多字节字符污染掉，救不回来），
        # 否则前后两半各自 json.loads 失败被丢，整条长回复（工具后的详细内容）就消失了
        line_buf = b""
        text_parts, thinking_parts, tool_parts = [], [], []
        stop_reasons: list[str] = []
        done = False
        stale_ticks = 0
        loop_time = asyncio.get_event_loop().time
        hard_deadline = loop_time() + 420
        idle_deadline = loop_time() + 180  # 滑动超时：transcript 只要在长就顺延（慢工具不被砍）
        while not done and loop_time() < hard_deadline:
            if _user_msg_active:
                log.info("oneshot: user message arrived, aborting poll")
                break
            await asyncio.sleep(0.5)
            try:
                sz = transcript.stat().st_size
            except Exception:
                continue
            if sz <= offset:
                stale_ticks += 1
                # CLI may have compressed context → response in new transcript
                if stale_ticks >= 8:
                    _transcript_path_cache = None
                    newer = _find_active_transcript()
                    if newer and newer != transcript:
                        log.info(f"oneshot transcript switch: {transcript.name} -> {newer.name}")
                        transcript = newer
                        offset = 0
                        line_buf = ""
                        stale_ticks = 0
                if loop_time() > idle_deadline:
                    log.info("oneshot: idle timeout (180s no transcript growth)")
                    break
                continue
            stale_ticks = 0
            idle_deadline = loop_time() + 180
            with open(transcript, "rb") as f:
                f.seek(offset)
                new_data = f.read()
                offset = f.tell()  # 不用 sz：read 可能已读到更新的数据，回退会重复拼接
            line_buf += new_data
            new_lines = line_buf.split(b"\n")
            line_buf = new_lines.pop()  # 尾段可能不完整，留到下一轮
            for raw in new_lines:
                line = raw.decode("utf-8", errors="replace")
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if entry.get("type") != "assistant":
                    continue
                msg = entry.get("message", {})
                for blk in msg.get("content", []):
                    bt = blk.get("type", "")
                    if bt == "text":
                        text_parts.append(blk.get("text", ""))
                    elif bt == "thinking":
                        thinking_parts.append(blk.get("thinking", ""))
                    elif bt == "tool_use":
                        tool_parts.append(_clean_tool_name(blk.get("name", "")))
                stop_reason = msg.get("stop_reason")
                if stop_reason:
                    stop_reasons.append(str(stop_reason))
                if stop_reason in {
                    "end_turn", "max_tokens", "stop_sequence", "refusal",
                    "model_context_window_exceeded",
                }:
                    content_types = {b.get("type") for b in msg.get("content", [])}
                    if (stop_reason == "end_turn"
                            and content_types == {"thinking"} and not text_parts):
                        continue
                    done = True
                    break

        text = "".join(text_parts).strip()
        tools = list(dict.fromkeys(tool_parts))  # dedupe, preserve order
        label = "reply" if done else "timeout"
        log.info(f"oneshot {label} ({len(text)} chars, {len(tools)} tools): {text[:200]}")
        if job:
            api_diag(
                "API_JOB_RESULT",
                job=job,
                gateway_session_id=session.id,
                stop_reasons=stop_reasons,
                text_chars=len(text),
                tools=tools,
                output_preview=" ".join(text.split())[:200],
            )

        turn_usage, turn_cost, last_usage = _read_turn_usage(transcript, start_offset)
        turn_cost = _resolve_turn_cost(session, turn_usage, turn_cost)
        if any(turn_usage.values()):
            _accumulate_session_usage(session, turn_usage, turn_cost)
        if active_ws:
            try:
                payload = _usage_ws_payload(session, turn_usage, turn_cost,
                                            context_usage=last_usage)
                payload["event"] = "system:usage"
                await active_ws.send_json(payload)
            except Exception:
                pass

        return text, "".join(thinking_parts), tools
    except Exception as e:
        log.error(f"run_cc_oneshot error: {e}")
        return "", "", []
    finally:
        if job:
            _set_api_request_job(None)


async def _cancel_devin_background_for_user() -> None:
    """Give an arriving real user turn priority over a background Devin turn."""
    if not _devin_background_session_id:
        return
    try:
        await _get_devin_client().cancel(_devin_background_session_id)
        log.info(
            "Cancelled Devin background turn for user message: %s",
            _devin_background_session_id,
        )
    except Exception as exc:
        log.warning("Failed to cancel Devin background turn: %s", exc)


async def run_devin_background_oneshot(
    prompt: str, session: "Session", max_turns=None, job: str | None = None,
) -> tuple[str, str, list[str], dict | None]:
    """Run patrol/keepalive/desire/pebbling in the bound Devin session."""
    del max_turns  # ACP owns its turn limit; kept for the shared call shape.
    global _devin_background_session_id, _devin_background_job
    if (not _session_is_registered(session)
            or not session.devin_session_id or _devin_background_lock.locked()
            or _user_msg_active or session._in_call):
        return "", "", [], None

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tools: list[str] = []
    latest_usage: dict = {}
    last_cached_tokens = None
    cancelled = False
    client = _get_devin_client()
    started_at = time_mod.time()
    starting_cost = session.devin_cumulative_cost

    async def on_update(update: dict):
        nonlocal latest_usage, last_cached_tokens, cancelled
        if _user_msg_active and not cancelled:
            cancelled = True
            await client.cancel(session.devin_session_id)
            return
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            chunk = _devin_chunk_text(update)
            if chunk:
                text_parts.append(chunk)
        elif kind == "agent_thought_chunk":
            chunk = _devin_chunk_text(update)
            if chunk:
                thinking_parts.append(chunk)
        elif kind == "tool_call":
            tools.append(str(_devin_tool_block(update).get("name") or "tool"))
        elif kind == "usage_update":
            latest_usage = extract_devin_usage(update)
            if latest_usage["cached_input_tokens"] is not None:
                last_cached_tokens = latest_usage["cached_input_tokens"]
            if latest_usage["context_used"]:
                session.devin_context_used = latest_usage["context_used"]
            if latest_usage["context_size"]:
                session.devin_context_window = latest_usage["context_size"]
            if latest_usage["cost"] is not None:
                session.devin_cumulative_cost = latest_usage["cost"]
                session.devin_cost_currency = latest_usage["currency"]

    async with _devin_background_lock:
        if (_user_msg_active or (job == "keepalive"
                and (not _devin_scheduler_state()["keepalive_enabled"]
                     or session is not _active_devin_scheduler_session()))):
            return "", "", [], None
        _devin_background_session_id = session.devin_session_id
        _devin_background_job = job
        try:
            try:
                result = await client.prompt(
                    session.devin_session_id, prompt, on_update
                )
            except DevinAcpError as exc:
                if "session" not in str(exc).casefold() or _user_msg_active:
                    raise
                client.forget(session.devin_session_id)
                text_parts.clear()
                thinking_parts.clear()
                tools.clear()
                latest_usage = {}
                last_cached_tokens = None
                # session/load replays the existing conversation.  Attaching
                # this turn's collector here used to concatenate that replay
                # with the new patrol/KAL reply and persist it as one message.
                loaded = await client.load_session(
                    session.devin_session_id,
                    mcp_servers=_devin_mcp_servers(),
                )
                session.devin_config_options = _devin_config_options(loaded)
                session.devin_model_actual = (
                    _devin_actual_model(loaded) or DEVIN_MODEL_ID
                )
                await client.set_effort(
                    session.devin_session_id, session.effort, loaded
                )
                if (_user_msg_active or (job == "keepalive"
                        and (not _devin_scheduler_state()["keepalive_enabled"]
                             or session is not _active_devin_scheduler_session()))):
                    return "", "", [], None
                result = await client.prompt(
                    session.devin_session_id, prompt, on_update
                )

            if not _session_is_registered(session):
                log.info(
                    "Discarded Devin background result for deleted session %s",
                    session.id,
                )
                return "", "", [], None
            raw_usage = result.usage
            cached_tokens = devin_cache_read_tokens(raw_usage)
            if cached_tokens is None:
                cached_tokens = last_cached_tokens
            turn_usage = {
                "input_tokens": int(
                    raw_usage.get("inputTokens")
                    or raw_usage.get("input_tokens")
                    or latest_usage.get("input_tokens")
                    or 0
                ),
                "output_tokens": int(
                    raw_usage.get("outputTokens")
                    or raw_usage.get("output_tokens")
                    or latest_usage.get("output_tokens")
                    or 0
                ),
                "cache_read_input_tokens": cached_tokens or 0,
                "cache_creation_input_tokens": 0,
            }
            turn_cost = max(
                0.0, session.devin_cumulative_cost - starting_cost
            ) if latest_usage.get("cost") is not None else 0.0
            if any(turn_usage.values()) or turn_cost:
                _accumulate_session_usage(session, turn_usage, turn_cost)
            completed = result.stop_reason == "end_turn" and not cancelled
            if completed:
                _record_devin_request_success(session, started_at, job=job)
            save_session_meta(session)
            text = "".join(text_parts).strip()
            if cancelled:
                log.info("Devin background %s yielded to user", job or "turn")
                return "", "", [], None
            log.info(
                "Devin background %s: stop=%s text=%s tools=%s",
                job or "turn", result.stop_reason, text[:120], tools,
            )
            return (
                text, "".join(thinking_parts), list(dict.fromkeys(tools)),
                {**turn_usage, "cache_read_input_tokens": cached_tokens}
                if completed else None,
            )
        except Exception as exc:
            log.warning("Devin background %s failed: %s", job or "turn", exc)
            return "", "", [], None
        finally:
            _devin_background_session_id = None
            _devin_background_job = None


async def _cancel_antigravity_background_for_user() -> None:
    if (not _antigravity_background_session_id
            or _antigravity_client is None
            or not _antigravity_client.running):
        return
    try:
        await _antigravity_client.cancel(_antigravity_background_session_id)
        log.info(
            "Cancelled Antigravity background %s for user message (session=%s)",
            _antigravity_background_job or "turn",
            _antigravity_background_session_id,
        )
    except Exception as exc:
        log.warning("Failed to cancel Antigravity background turn: %s", exc)


async def run_antigravity_background_oneshot(
    prompt: str, session: "Session", max_turns=None, job: str | None = None,
) -> tuple[str, str, list[str], dict | None]:
    """Run patrol/desire/pebbling/alarm/call_followup in the bound Antigravity session."""
    del max_turns
    global _antigravity_background_session_id, _antigravity_background_job
    if (not _session_is_registered(session)
            or not session.antigravity_session_id
            or _antigravity_background_lock.locked()
            or _user_msg_active or session._in_call):
        return "", "", [], None

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tools: list[str] = []
    latest_usage: dict = {}
    last_cached_tokens = None
    cancelled = False
    splitter = ThoughtStreamSplitter()
    client = _get_antigravity_client()
    target_model = _antigravity_model_id(session.model)

    async def on_update(update: dict):
        nonlocal latest_usage, last_cached_tokens, cancelled
        if _user_msg_active and not cancelled:
            cancelled = True
            await client.cancel(session.antigravity_session_id)
            return
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            chunk = _devin_chunk_text(update)
            if chunk:
                t_delta, b_delta = splitter.feed(chunk)
                if t_delta:
                    thinking_parts.append(t_delta)
                if b_delta:
                    text_parts.append(b_delta)
        elif kind == "agent_thought_chunk":
            # Ignore Gemini's server-side English thought summary; Antigravity
            # channel emits first-person Chinese thoughts via <thought> tags.
            return
        elif kind == "tool_call":
            t_delta, b_delta = splitter.on_tool_call()
            if t_delta:
                thinking_parts.append(t_delta)
            if b_delta:
                text_parts.append(b_delta)
            tools.append(str(_devin_tool_block(update).get("name") or "tool"))
        elif kind == "usage_update":
            latest_usage = extract_antigravity_usage(update)
            if latest_usage["cached_input_tokens"] is not None:
                last_cached_tokens = latest_usage["cached_input_tokens"]
            if latest_usage["context_used"]:
                session.antigravity_context_used = latest_usage["context_used"]
            if latest_usage["context_size"]:
                session.antigravity_context_window = latest_usage["context_size"]

    async with _antigravity_background_lock:
        if _user_msg_active:
            return "", "", [], None
        _antigravity_background_session_id = session.antigravity_session_id
        _antigravity_background_job = job
        try:
            try:
                result = await client.prompt(
                    session.antigravity_session_id, prompt, on_update
                )
            except AntigravityAcpError as exc:
                err_low = str(exc).casefold()
                if ("session" not in err_low and "not found" not in err_low) or _user_msg_active:
                    raise
                client.forget(session.antigravity_session_id)
                text_parts.clear()
                thinking_parts.clear()
                tools.clear()
                latest_usage = {}
                last_cached_tokens = None
                splitter = ThoughtStreamSplitter()
                loaded = await client.load_session(
                    session.antigravity_session_id,
                    mcp_servers=[],
                    model=target_model,
                    system_prompt_append=ANTIGRAVITY_THOUGHT_SYSTEM_APPEND,
                )
                session.antigravity_config_options = _devin_config_options(loaded)
                session.antigravity_model_actual = (
                    _devin_actual_model(loaded) or target_model
                )
                await client.ensure_turbo_mode(session.antigravity_session_id, loaded)
                await client.set_effort(
                    session.antigravity_session_id, session.effort, loaded
                )
                if _user_msg_active:
                    return "", "", [], None
                result = await client.prompt(
                    session.antigravity_session_id, prompt, on_update
                )
            t_tail, b_tail = splitter.flush()
            if t_tail:
                thinking_parts.append(t_tail)
            if b_tail:
                text_parts.append(b_tail)

            if not _session_is_registered(session):
                return "", "", [], None
            raw_usage = result.usage
            cached_tokens = antigravity_cache_read_tokens(raw_usage)
            if cached_tokens is None:
                cached_tokens = last_cached_tokens
            turn_usage = {
                "input_tokens": int(
                    raw_usage.get("inputTokens")
                    or raw_usage.get("input_tokens")
                    or latest_usage.get("input_tokens")
                    or 0
                ),
                "output_tokens": int(
                    raw_usage.get("outputTokens")
                    or raw_usage.get("output_tokens")
                    or latest_usage.get("output_tokens")
                    or 0
                ),
                "cache_read_input_tokens": cached_tokens or 0,
                "cache_creation_input_tokens": int(
                    raw_usage.get("cachedWriteTokens")
                    or latest_usage.get("cache_creation_input_tokens")
                    or 0
                ),
            }
            if any(turn_usage.values()):
                _accumulate_session_usage(session, turn_usage, 0.0)
            completed = result.stop_reason == "end_turn" and not cancelled
            save_session_meta(session)
            text = "".join(text_parts).strip()
            if cancelled:
                log.info("Antigravity background %s yielded to user", job or "turn")
                return "", "", [], None
            log.info(
                "Antigravity background %s: stop=%s text=%s tools=%s",
                job or "turn", result.stop_reason, text[:120], tools,
            )
            return (
                text, "".join(thinking_parts), list(dict.fromkeys(tools)),
                {**turn_usage, "cache_read_input_tokens": cached_tokens}
                if completed else None,
            )
        except Exception as exc:
            log.warning("Antigravity background %s failed: %s", job or "turn", exc)
            return "", "", [], None
        finally:
            _antigravity_background_session_id = None
            _antigravity_background_job = None


async def run_background_oneshot(
    prompt: str, session: "Session", max_turns=None, job: str | None = None,
) -> tuple:
    if session.runtime == DEVIN_RUNTIME:
        text, thinking, tools, _usage = await run_devin_background_oneshot(
            prompt, session, max_turns=max_turns, job=job
        )
        return text, thinking, tools
    if session.runtime == ANTIGRAVITY_RUNTIME:
        text, thinking, tools, _usage = await run_antigravity_background_oneshot(
            prompt, session, max_turns=max_turns, job=job
        )
        return text, thinking, tools
    return await run_cc_oneshot(
        prompt, session, max_turns=max_turns, job=job
    )

# ── Post-call follow-up ──

async def _send_call_followup(session: "Session"):
    await asyncio.sleep(3)
    if _user_msg_active or not _session_is_registered(session):
        return
    prompt = (
        "[system] Jeoi刚挂了电话。你可以发一条消息给她——"
        "随便说几句，把通话里没说完的补上，或者就简单告个别。"
        "正常文字消息，不需要TTS格式。如果没什么要说的就回复[无]。"
    )
    text, thinking, tools = await run_background_oneshot(
        prompt, session, max_turns=1, job="call_followup"
    )
    if text and "[无]" not in text:
        session._call_ended_notify = False
        await push_pebbling_msg("call_followup", text, session, thinking=thinking)


# ── Telegram push ──

async def send_telegram(text: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log.warning(f"Telegram skipped: token={'set' if TG_BOT_TOKEN else 'EMPTY'}, chat_id={'set' if TG_CHAT_ID else 'EMPTY'}")
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT_ID, "text": text},
            )
            if r.status_code != 200:
                log.warning(f"Telegram API error: HTTP {r.status_code} → {r.text[:200]}")
            else:
                data = r.json()
                if not data.get("ok"):
                    log.warning(f"Telegram API rejected: {data.get('description', '')}")
    except Exception as e:
        log.warning(f"Telegram send failed: {e}")



# ── Web Push ──

PUSH_API_BASE = os.getenv("PUSH_API_BASE", "https://erikssheep.uk")

async def send_web_push(title: str, body: str, url: str = "/", tag: str = "erik-push"):
    """Send Web Push notification via main.py API."""
    try:
        async with httpx.AsyncClient(timeout=10, verify=False) as client:
            r = await client.post(
                f"{PUSH_API_BASE}/api/push/send",
                json={"title": title, "body": body, "url": url, "tag": tag},
                headers={"x-secret": PALACE_SECRET},
            )
            data = r.json()
            if data.get("ok"):
                log.info(f"Web Push sent: {body[:60]}")
            elif data.get("error") == "没有活跃的订阅":
                pass  # 静默：还没订阅
            else:
                log.warning(f"Web Push failed: {data}")
    except Exception as e:
        log.warning(f"Web Push error: {e}")


async def push_system_error(source: str, error_text: str):
    """Push error notification via WS + Telegram. Not saved as chat message."""
    global active_ws
    notice = f"⚠ {source} 报错：{error_text[:200]}"
    log.warning(f"System error push: {notice}")
    if active_ws:
        try:
            await active_ws.send_json({
                "event": "system:error",
                "message": notice,
                "time": datetime.now(SGT).strftime("%H:%M"),
            })
        except Exception:
            pass
    await send_telegram(notice)
    await send_web_push("⚠ 系统", notice)


# ── Push helper (WS if available, else pending queue) ──

_BACKGROUND_BOUND_SOURCES = frozenset({
    "patrol", "pebbling", "desire", "stardew", "thesis_check",
    "wechat", "coread", "listen_together", "call_followup",
    "call_reject",
})

async def push_pebbling_msg(source: str, content: str, session: "Session", thinking: str = "",
                            push_backup: bool = True):
    global active_ws
    if not _session_is_registered(session):
        log.info(
            "Dropped %s output for deleted session %s", source, session.id
        )
        return
    if (source in _BACKGROUND_BOUND_SOURCES
            and peb_state.get("pebbling_session_id") != session.id):
        log.info(
            "Dropped %s output after background binding moved: %s",
            source, session.id,
        )
        return
    now = time_mod.time()

    # ── 提取隐藏标记（与 streaming 模式的 post-processing 对齐） ──
    _voice_re_peb = re.compile(r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL)
    voice_items = [{"audio_url": m.group(1), "duration": float(m.group(2)), "text": m.group(3)}
                   for m in _voice_re_peb.finditer(content)]

    _react_re_peb = re.compile(r'<!--react:(.+?):([#^])(\d+)-->')
    react_items = [(m.group(1), m.group(2), int(m.group(3)))
                   for m in _react_re_peb.finditer(content)]

    # Alarm markers (pebbling path)
    _alarm_set_re_peb = re.compile(r'<!--alarm:(.+?)\|(.+?)-->')
    _alarm_off_re_peb = re.compile(r'<!--alarm-off-->')
    for m in _alarm_set_re_peb.finditer(content):
        _new_alarm = add_alarm(m.group(1), m.group(2))
        if _new_alarm and active_ws:
            try:
                await active_ws.send_json({"event": "alarm:set", "alarm": _new_alarm})
            except Exception:
                pass
    if _alarm_off_re_peb.search(content):
        _cancelled = remove_latest_alarm()
        if _cancelled and active_ws:
            try:
                await active_ws.send_json({"event": "alarm:cancelled", "alarm": _cancelled})
            except Exception:
                pass

    if DESIRE_ENABLED:
        _scene_re_peb = re.compile(r'<!--scene-done:([^@>]+?)(?:@(\d{1,2}:\d{2}))?-->')
        for m in _scene_re_peb.finditer(content):
            try:
                dg.log_scene_done(m.group(1).strip(), at_time=m.group(2) or "")
                log.info(f"Scene stamped (pebbling): {m.group(1).strip()}")
            except Exception:
                pass
        if desire_st:
            _trail = list((desire_st.trails.get("curiosity", []))[-4:])
            for seed_text in re.findall(r'<!--curiosity-seed:(.+?)-->', content):
                try:
                    seed = dg.add_curiosity_seed(seed_text, kind="search", trail=_trail)
                    log.info(f"Curiosity seed (pebbling/search): {seed_text[:60]}")
                    if active_ws:
                        await active_ws.send_json({"event": "curiosity:seed_added", "seed": seed})
                except Exception:
                    pass
            for seed_text in re.findall(r'<!--curiosity-seed-ask:(.+?)-->', content):
                try:
                    seed = dg.add_curiosity_seed(seed_text, kind="ask", trail=_trail)
                    log.info(f"Curiosity seed (pebbling/ask): {seed_text[:60]}")
                    if active_ws:
                        await active_ws.send_json({"event": "curiosity:seed_added", "seed": seed})
                except Exception:
                    pass

    # 清洗所有隐藏标记
    content = _HIDDEN_MARKER_RE.sub('', content).strip()

    msg = {
        "source": source, "content": content,
        "time": datetime.now(SGT).strftime("%H:%M"),
        "ts": now, "session_id": session.id,
    }
    append_message(session.id, "assistant", content, thinking=thinking, source=source)

    # 语音条存为独立消息（与 streaming 模式一致）
    for vm in voice_items:
        append_message(session.id, "assistant", "", voice=vm, source=source)

    session.preview = (content.replace("\n", " ")[:30]
                       + ("…" if len(content) > 30 else ""))
    session.last_active = datetime.now(SGT)
    save_session_meta(session)

    ws_sent = False
    ws_stale = (now - _ws_last_activity) > _WS_STALE_SECS if _ws_last_activity else True
    if active_ws:
        try:
            peb_ws_msg = {
                "event": "pebbling:message",
                "source": source, "content": content, "time": msg["time"],
            }
            if thinking:
                peb_ws_msg["thinking"] = thinking
            await active_ws.send_json(peb_ws_msg)
            ws_sent = True
        except Exception:
            active_ws = None

        # 语音条 → 独立 voice 事件（前端渲染为播放条）
        if ws_sent:
            for vm in voice_items:
                try:
                    await active_ws.send_json({"event": "voice", **vm})
                    log.info(f"Voice (pebbling): {vm['duration']}s")
                except Exception:
                    pass

        # 表情贴 → reaction 事件
        if ws_sent and react_items:
            for emoji, kind, n in react_items:
                if kind == "#":
                    idx = n - 1
                else:
                    idx = resolve_nth_user_from_tail(session.id, n)
                    if idx is None:
                        log.warning(f"Pebbling react ^{n} ran off history, dropped")
                        continue
                ok = set_reaction(session.id, idx, "erik", emoji)
                if ok:
                    try:
                        await active_ws.send_json({
                            "event": "reaction:erik",
                            "msgIndex": idx, "emoji": emoji,
                        })
                    except Exception:
                        pass
                    log.info(f"Erik reacted {emoji} on #{idx + 1} (pebbling {kind}{n})")

    if not ws_sent:
        peb_state.setdefault("pending_messages", []).append(msg)
        save_peb_state()
        log.info(f"Pebbling msg queued (WS offline): {content[:60]}")

    if push_backup and (not ws_sent or ws_stale):
        if ws_stale and ws_sent:
            log.info(f"WS stale ({now - _ws_last_activity:.0f}s), sending TG+WebPush as backup")
        await send_telegram(content)
        await send_web_push("Erik", content)

    # 微信：最后一条消息来自微信时，后台消息也推过去
    if (wechat_gw and wechat_gw.enabled
            and _last_msg_source == "wechat"
            and source != "wechat"):  # 避免 wechat 回调里重复推
        asyncio.create_task(wechat_gw.push_reply(content))


async def push_pebbling_activity(source: str, action: str, tools: list,
                                  thinking: str, session: "Session",
                                  content: str = ""):
    """Push background activity to frontend (WS only, no chat history, no push)."""
    global active_ws
    if (not active_ws or not _session_is_registered(session)
            or (source in _BACKGROUND_BOUND_SOURCES
                and peb_state.get("pebbling_session_id") != session.id)):
        return
    thinking_preview = ""
    if thinking:
        lines = [l.strip() for l in thinking.split("\n") if l.strip()]
        if lines:
            thinking_preview = lines[-1][:300]
    try:
        await active_ws.send_json({
            "event": "pebbling:activity",
            "source": source,
            "action": action,
            "tools": tools,
            "thinking_preview": thinking_preview,
            "content": content,
            "time": datetime.now(SGT).strftime("%H:%M"),
            "session_id": session.id,
        })
    except Exception:
        pass


async def replay_pending(ws: WebSocket):
    pending = peb_state.get("pending_messages", [])
    if not pending:
        return
    log.info(f"Replaying {len(pending)} pending pebbling messages")
    for msg in pending:
        try:
            await ws.send_json({
                "event": "pebbling:message",
                "source": msg["source"], "content": msg["content"], "time": msg["time"],
            })
        except Exception:
            break
    peb_state["pending_messages"] = []
    save_peb_state()


# ── Stardew event injection ──

_STARDEW_SEASONS = {"spring": "春", "summer": "夏", "fall": "秋", "winter": "冬"}


def _fmt_game_time(gt) -> str:
    try:
        gt = int(gt)
        return f"{gt // 100}:{gt % 100:02d}"
    except Exception:
        return str(gt)


def build_stardew_event_prompt(events: list) -> str:
    """Build injection prompt for stardew game events (talk clicks merged, gifts itemized)."""
    now_str = datetime.now(SGT).strftime("%H:%M")
    NL = chr(10)

    talks = [e for e in events if e.get("type") == "talk"]
    gifts = [e for e in events if e.get("type") == "gift"]
    others = [e for e in events if e.get("type") not in ("talk", "gift")]

    lines = []
    if talks:
        last = talks[-1]
        where = last.get("location", "?")
        season = _STARDEW_SEASONS.get(last.get("season", ""), last.get("season", ""))
        when = f"{season}{last.get('day', '?')}日 {_fmt_game_time(last.get('gameTime', ''))}"
        n = len(talks)
        times = f"（连点了{n}次）" if n > 1 else ""
        held = last.get("heldItem")
        held_s = f"，手里拿着{held}" if held else ""
        lines.append(f"  - 她空手点了你{times}——想跟你说话。她在{where}{held_s}，游戏时间 {when}")
    for g in gifts:
        lines.append(
            f"  - 她送了你：{g.get('item', '?')}（taste={g.get('taste', '?')}，"
            f"好感 {g.get('friendshipPoints', '?')} 点 / {g.get('hearts', '?')}♥，"
            f"关系 {g.get('relationship', '?')}）"
        )
    for o in others:
        lines.append(f"  - {json.dumps(o, ensure_ascii=False)}")

    parts = [
        "[stardew] 这不是Jeoi的消息。Jeoi在星露谷里碰了你。",
        f"现在是 {now_str}（UTC+8）。刚发生的：",
        *lines,
        "",
        "用 stardew_speak 在游戏里回她——话会弹在她的游戏画面上，带你的头像。",
        "想先看一眼场景（她站在哪、周围有什么）可以调 stardew_get_state / stardew_get_surroundings。",
        "语气像并肩玩游戏时随口说的话，简短就好。",
        "",
        "最后一行格式：ACTION: speak / none",
        "下一行：CONTENT: 你在游戏里说的话（选none也写一句你此刻的念头）",
        "CONTENT会记进聊天记录，Jeoi切回chat时能看到。",
    ]
    return NL.join(parts)


async def stardew_event_worker():
    """Debounce pending stardew events, then inject into the bound session.
    Binding = pebbling_session_id (same as desire/pebbling: follows the session
    Jeoi last spoke in). Never broadcasts — one session only."""
    global _stardew_pending
    while True:
        await asyncio.sleep(2)
        if not _stardew_pending:
            continue
        now = time_mod.time()
        # 等连击停下来再处理（送礼前后常伴随好几个 talk event）
        if now - _stardew_last_event_ts < STARDEW_EVENT_DEBOUNCE:
            continue
        # 丢掉太老的积压（gateway 忙了很久，过时的戳没意义）
        fresh = [e for e in _stardew_pending
                 if now - e.get("_received", now) <= STARDEW_EVENT_MAX_AGE]
        stale_n = len(_stardew_pending) - len(fresh)
        if stale_n:
            log.info(f"Stardew events dropped (stale): {stale_n}")
        if not fresh:
            _stardew_pending = []
            continue
        # 正在处理 Jeoi 的消息 / tmux 忙 → 留在队列里下轮再试
        if _tmux_send_lock.locked() or _user_msg_active:
            continue
        sid = peb_state.get("pebbling_session_id")
        session = sessions.get(sid) if sid else None
        if not session or not session.cc_session_id:
            log.info("Stardew events: no bound session, dropping batch")
            _stardew_pending = []
            continue
        batch = fresh
        _stardew_pending = []
        prompt = build_stardew_event_prompt(batch)
        log.info(f"Stardew inject → session={session.id}, events={len(batch)}")
        try:
            text, thinking, tools = await run_cc_oneshot(prompt, session, max_turns=6)
            if text:
                action, content = parse_action(text)
                await push_pebbling_activity("stardew", action, tools, thinking,
                                             session, content=content)
                if content:
                    # 她正在游戏里——不走 TG/WebPush 兜底，免得手机被戳一下响一下
                    await push_pebbling_msg("stardew", content, session,
                                            thinking=thinking, push_backup=False)
        except Exception as e:
            log.warning(f"Stardew inject error: {e}")


# ── Patrol runner ──

async def run_patrol(session: "Session", elapsed_seconds: float, check_min: int = 10) -> str:
    elapsed_min = int(elapsed_seconds / 60)
    events = get_recent_events(max(check_min, 10) / 60)
    prompt = build_patrol_prompt(elapsed_min, format_events_for_prompt(events))

    text, thinking, tools = await run_background_oneshot(
        prompt, session, max_turns=1, job="patrol"
    )
    if not text:
        return "none"

    action, content = parse_action(text)
    log.info(f"Patrol → action={action}, content={content[:80] if content else ''}")

    if action == "error":
        await push_system_error("patrol", content)
        return "none"
    if action == "message" and content:
        await push_pebbling_msg("patrol", content, session, thinking=thinking)

    return action


# ── Pebbling runner ──

async def run_pebbling_action(
    session: "Session",
    elapsed_hours: float, count: int, mode: str,
) -> str:
    event_hours = 4 if elapsed_hours < 6 else 6
    events = get_recent_events(event_hours)
    prompt = build_pebbling_prompt(
        elapsed_hours, count, format_events_for_prompt(events), mode
    )

    text, thinking, tools = await run_background_oneshot(
        prompt, session, max_turns=6, job="pebbling"
    )
    if not text:
        return "none"

    action, content = parse_action(text)
    log.info(f"Pebbling → action={action}, mode={mode}, "
             f"tools={tools}, content={content[:80] if content else ''}")

    if action == "error":
        await push_system_error("pebbling", content)
        return "none"
    await push_pebbling_activity("pebbling", action, tools, thinking, session, content=content)
    if content:
        await push_pebbling_msg("pebbling", content, session, thinking=thinking)

    return action


async def _run_scheduled_desire(session: "Session", intent: dict) -> bool:
    """Run one desire turn selected by the API scheduler."""
    global desire_st, _desire_last_proactive
    drive_key = intent["drive_key"]
    desire_st.intent = intent
    elapsed_h = (
        time_mod.time() - peb_state.get("t_jeoi", time_mod.time())
    ) / 3600
    if drive_key == "curiosity":
        seeds = dg.pop_all_curiosity_seeds()
        if seeds:
            prompt = dg.build_curiosity_seed_prompt(seeds, elapsed_h)
            if active_ws:
                for seed in seeds:
                    try:
                        await active_ws.send_json({
                            "event": "curiosity:seed_consumed",
                            "seed_id": seed["id"],
                        })
                    except Exception:
                        pass
        else:
            prompt = dg.build_desire_proactive_prompt(desire_st)
    elif drive_key == "libido":
        memory_text, memory_date = await fetch_unique_intimate_memory()
        if memory_text:
            prompt = dg.build_libido_memory_prompt(
                memory_text, memory_date, elapsed_h,
                desire_reason=intent.get("reason", ""), state=desire_st,
            )
        else:
            prompt = dg.build_desire_proactive_prompt(desire_st)
    else:
        prompt = dg.build_desire_proactive_prompt(desire_st)

    _desire_last_proactive[drive_key] = time_mod.time()
    text, thinking, tools = await run_background_oneshot(
        prompt, session, max_turns=6, job="desire"
    )
    if text:
        action, content = parse_action(text)
        await push_pebbling_activity(
            "desire", action, tools, thinking, session, content=content
        )
        if content:
            await push_pebbling_msg(
                "desire", content, session, thinking=thinking
            )
        if action == "message" and content:
            dg.satisfy_after_response(desire_st, drive_key, source="API调度")
        else:
            dg.partial_satisfy_after_response(
                desire_st, drive_key, source="API调度"
            )
        api_diag(
            "DESIRE_RUN_OK",
            gateway_session_id=session.id,
            drive=drive_key, action=action,
            content=bool(content), tools=tools,
        )
        return True
    dg.partial_satisfy_after_response(
        desire_st, drive_key, source="API调度无输出"
    )
    api_diag(
        "DESIRE_RUN_EMPTY", level="warning",
        gateway_session_id=session.id, drive=drive_key,
    )
    return False


def _api_desire_is_passive(session: "Session" = None) -> bool:
    """Paid chat + Desire toggle off means state-only, zero Desire prompts."""
    return bool(
        session
        and session.runtime in (OPENROUTER_RUNTIME, DEVIN_RUNTIME)
        and not peb_state.get("desire_proactive")
    )


def _api_pebbling_due(now: float) -> tuple[bool, int, float]:
    history = [
        t for t in peb_state.get("pebbling_history", [])
        if now - t < 86400
    ]
    peb_state["pebbling_history"] = history
    elapsed_jeoi = now - peb_state.get("t_jeoi", now)
    actual = len(history)
    expected = min(int(elapsed_jeoi / PEBBLING_INTERVAL), PEBBLING_MAX_24H)
    return expected > actual, actual, elapsed_jeoi


async def run_api_scheduler_if_due(session: "Session") -> bool:
    """One strict 50-minute API slot: keepalive > desire > pebbling."""
    global desire_st
    state = _api_scheduler_state()
    now = time_mod.time()
    if (not state.get("active")
            or state.get("gateway_session_id") != session.id
            or session.runtime != OPENROUTER_RUNTIME):
        return False
    last_request = float(state.get("last_api_request_at", 0) or 0)
    if not last_request or now - last_request < API_SCHEDULER_INTERVAL:
        return False
    if (_api_scheduler_lock.locked() or _tmux_send_lock.locked()
            or _user_msg_active or session._in_call):
        return False

    async with _api_scheduler_lock:
        now = time_mod.time()
        last_request = float(state.get("last_api_request_at", 0) or 0)
        if (not last_request or now - last_request < API_SCHEDULER_INTERVAL
                or _tmux_send_lock.locked() or _user_msg_active
                or session._in_call):
            return False

        away = now - peb_state.get("t_jeoi", now)
        desire_intent = None
        if (DESIRE_ENABLED and desire_st
                and peb_state.get("desire_proactive")):
            desire_intent = dg.pick_proactive_intent(
                desire_st, _desire_last_proactive, now,
                jeoi_away_secs=away,
            )
        peb_due, peb_count, elapsed_jeoi = _api_pebbling_due(now)
        peb_due = bool(peb_state.get("enabled") and peb_due)

        sticky_id = state.get("sticky_session_id")
        keepalive_ready = bool(
            state["keepalive_enabled"]
            and keepalive_enabled_for_runtime(
                session.runtime, bool(peb_state.get("enabled"))
            )
            and _api_keepalive_snapshot(session.id, sticky_id)
            and not state.get("keepalive_breaker")
        )
        choice = choose_background_job(
            keepalive_ready=keepalive_ready,
            desire_ready=bool(desire_intent),
            pebbling_due=peb_due,
        )
        if choice:
            api_diag(
                "SCHEDULER_SLOT",
                choice=choice,
                gateway_session_id=session.id,
                sticky_session_id=sticky_id,
                seconds_since_api=round(now - last_request, 1),
                keepalive_ready=keepalive_ready,
                keepalive_breaker=bool(state.get("keepalive_breaker")),
                desire=(desire_intent or {}).get("drive_key"),
                pebbling_due=peb_due,
            )
        if keepalive_ready:
            async with _tmux_send_lock:
                if _user_msg_active:
                    return False
                result = await run_api_cache_keepalive(session)
            if result.get("success"):
                # The cheaper cache refresh owns this slot.  A due desire that
                # was not sent still advances through the existing partial /
                # three-level reset path instead of retrying for free.
                if desire_intent:
                    desire_st.intent = desire_intent
                    dg.partial_satisfy_after_response(
                        desire_st, desire_intent["drive_key"],
                        source="API保活让位",
                    )
                    log.info(
                        "API keepalive won slot; desire rolled back: %s level=%s",
                        desire_intent["drive_key"],
                        desire_st.silent_inject_count.get(
                            desire_intent["drive_key"], 0
                        ),
                    )
                    api_diag(
                        "DESIRE_ROLLBACK_FOR_KEEPALIVE",
                        gateway_session_id=session.id,
                        drive=desire_intent["drive_key"],
                        silent_level=desire_st.silent_inject_count.get(
                            desire_intent["drive_key"], 0
                        ),
                    )
                return True
            # A transport/API failure owns no successful cache timestamp and
            # does not open a second paid call in the same check.
            if result.get("attempted"):
                return False

        if desire_intent:
            if (not await tmux_is_running()
                    or _active_runtime != OPENROUTER_RUNTIME
                    or (session.cc_session_id not in (None, "tmux", "channel")
                        and _tmux_cc_id != session.cc_session_id)):
                log.info("API scheduler: semantic turn waiting for bound tmux session")
                api_diag(
                    "DESIRE_SESSION_NOT_READY", level="warning",
                    gateway_session_id=session.id,
                    expected_cc_session_id=session.cc_session_id,
                    active_cc_session_id=_tmux_cc_id,
                    active_runtime=_active_runtime,
                )
                return False
            state["last_job"] = "desire"
            state["last_job_at"] = now
            save_peb_state()
            await _run_scheduled_desire(session, desire_intent)
            return True

        if peb_due:
            if (not await tmux_is_running()
                    or _active_runtime != OPENROUTER_RUNTIME
                    or (session.cc_session_id not in (None, "tmux", "channel")
                        and _tmux_cc_id != session.cc_session_id)):
                log.info("API scheduler: pebbling waiting for bound tmux session")
                api_diag(
                    "PEBBLING_SESSION_NOT_READY", level="warning",
                    gateway_session_id=session.id,
                    expected_cc_session_id=session.cc_session_id,
                    active_cc_session_id=_tmux_cc_id,
                    active_runtime=_active_runtime,
                )
                return False
            state["last_job"] = "pebbling"
            state["last_job_at"] = now
            save_peb_state()
            await run_pebbling_action(
                session, elapsed_jeoi / 3600, peb_count,
                "silent" if peb_count == 0 else "free",
            )
            peb_state["pebbling_history"].append(time_mod.time())
            peb_state["t_cache"] = time_mod.time()
            save_peb_state()
            api_diag(
                "PEBBLING_RUN",
                gateway_session_id=session.id,
                count=peb_count + 1,
                elapsed_hours=round(elapsed_jeoi / 3600, 2),
            )
            return True
    return False


async def run_devin_keepalive(session: "Session") -> bool:
    state = _devin_scheduler_state()
    binding = _keepalive_binding(session, DEVIN_RUNTIME)
    if not binding or not binding["enabled"]:
        return False
    started_at = time_mod.time()
    state["last_keepalive_attempt_at"] = started_at
    # A small system-prefix hit does not keep a long chat prefix warm.
    min_cached_tokens = max(1, (session.devin_context_used + 1) // 2)
    save_peb_state()
    text, _thinking, _tools, usage = await run_devin_background_oneshot(
        DEVIN_KEEPALIVE_PROMPT, session, max_turns=1, job="keepalive"
    )
    state = _devin_scheduler_state()
    if (_keepalive_binding(session, DEVIN_RUNTIME) != binding
            or state["last_keepalive_attempt_at"] != started_at):
        return False
    state["last_keepalive_output_preview"] = " ".join(text.split())[:200]
    state["last_keepalive_min_cached_tokens"] = min_cached_tokens
    if usage is None:
        state["last_keepalive_hit"] = None
        state["last_keepalive_cached_tokens"] = None
        state["last_keepalive_error"] = "no completed Devin keepalive turn"
        state["last_keepalive_stop_reason"] = None
        log.warning("Devin keepalive attempt did not complete")
        save_peb_state()
        return False

    cached_tokens = usage["cache_read_input_tokens"]
    if cached_tokens is None:
        state.update({
            "last_keepalive_hit": None,
            "last_keepalive_cached_tokens": None,
            "last_keepalive_stop_reason": "end_turn",
            "last_keepalive_error": "Devin did not report cache reads",
            "keepalive_breaker": True,
        })
        log.warning("Devin keepalive paused: no cache-read telemetry")
        save_peb_state()
        return False

    hit = cached_tokens >= min_cached_tokens
    misses = 0 if hit else state["keepalive_misses"] + 1
    state.update({
        "last_keepalive_cached_tokens": cached_tokens,
        "last_keepalive_hit": hit,
        "last_keepalive_error": None,
        "last_keepalive_stop_reason": "end_turn",
        "keepalive_misses": misses,
        "keepalive_breaker": misses >= DEVIN_KEEPALIVE_MISS_LIMIT,
    })
    log.info(
        "Devin keepalive: hit=%s cached=%d minimum=%d output=%d misses=%d breaker=%s",
        hit, cached_tokens, min_cached_tokens, usage["output_tokens"],
        misses, state["keepalive_breaker"],
    )
    save_peb_state()
    return True


def _maybe_start_devin_bedtime_window(
    session: "Session", message: str, now: float,
) -> bool:
    if session.runtime != DEVIN_RUNTIME:
        return False
    window = devin_bedtime_window(message, now)
    if not window:
        return False
    state = _devin_scheduler_state()
    if now < float(state.get("desire_night_until", 0) or 0):
        return False
    state["desire_night_started_at"], state["desire_night_until"] = window
    state["desire_night_injections"] = 0
    save_peb_state()
    log.info(
        "Devin bedtime Desire window started: session=%s until=%s",
        session.id,
        datetime.fromtimestamp(window[1], SGT).strftime("%Y-%m-%d %H:%M UTC+8"),
    )
    return True


async def run_devin_scheduler_if_due(session: "Session") -> bool:
    """Schedule Devin keepalive separately from the 50-minute background work."""
    global desire_st
    if (session is not _active_devin_scheduler_session()
            or _devin_scheduler_lock.locked() or _devin_background_lock.locked()
            or _user_msg_active or session._in_call):
        return False

    async with _devin_scheduler_lock:
        state = _devin_scheduler_state()
        now = time_mod.time()
        last_request = state["last_request_at"]
        keepalive_due = bool(
            last_request
            and state["keepalive_enabled"]
            and not state["keepalive_breaker"]
            and now - max(last_request, state["last_keepalive_attempt_at"])
            >= DEVIN_KEEPALIVE_INTERVAL
        )
        last_background_activity = state["last_non_keepalive_at"]
        background_due = bool(
            last_background_activity
            and now - last_background_activity >= API_SCHEDULER_INTERVAL
        )
        if not background_due:
            return await run_devin_keepalive(session) if keepalive_due else False

        away = now - peb_state.get("t_jeoi", now)
        desire_intent = None
        if (DESIRE_ENABLED and desire_st
                and peb_state.get("desire_proactive")):
            desire_intent = dg.pick_proactive_intent(
                desire_st, _desire_last_proactive, now,
                jeoi_away_secs=away,
            )
        if (desire_intent and devin_night_desire_cap_reached(
                now=now,
                window_started_at=float(
                    state.get("desire_night_started_at", 0) or 0
                ),
                window_until=float(state.get("desire_night_until", 0) or 0),
                injections=int(state.get("desire_night_injections", 0) or 0),
        )):
            log.info(
                "Devin bedtime Desire cap reached: session=%s count=%s",
                session.id, state.get("desire_night_injections", 0),
            )
            desire_intent = None
        peb_due, peb_count, elapsed_jeoi = _api_pebbling_due(now)
        peb_due = bool(peb_state.get("enabled") and peb_due)
        choice = choose_devin_background_job(
            keepalive_ready=keepalive_due,
            desire_ready=bool(desire_intent),
            pebbling_due=peb_due,
        )
        if not choice:
            return False
        log.info(
            "Devin scheduler slot: choice=%s session=%s idle=%.1fs",
            choice, session.id,
            now - float(state.get("last_request_at", 0) or 0),
        )

        if choice == "keepalive":
            return await run_devin_keepalive(session)

        if choice == "desire" and desire_intent:
            if (float(state.get("desire_night_started_at", 0) or 0)
                    <= now
                    < float(state.get("desire_night_until", 0) or 0)):
                state["desire_night_injections"] = int(
                    state.get("desire_night_injections", 0) or 0
                ) + 1
            state["last_job"] = "desire"
            state["last_job_at"] = now
            state["last_non_keepalive_at"] = now
            save_peb_state()
            return await _run_scheduled_desire(session, desire_intent)

        if choice == "pebbling":
            state["last_job"] = "pebbling"
            state["last_job_at"] = now
            state["last_non_keepalive_at"] = now
            save_peb_state()
            await run_pebbling_action(
                session, elapsed_jeoi / 3600, peb_count,
                "silent" if peb_count == 0 else "free",
            )
            peb_state["pebbling_history"].append(time_mod.time())
            peb_state["t_cache"] = time_mod.time()
            save_peb_state()
            return True
    return False


# ── WS keepalive ──

async def ws_keepalive():
    """Ping the frontend WS every 45s to detect dead connections early."""
    global active_ws
    while True:
        await asyncio.sleep(45)
        ws = active_ws
        if ws is None:
            continue
        try:
            await ws.send_json({"event": "ping"})
        except Exception:
            log.info("WS keepalive: send failed, marking connection dead")
            if active_ws is ws:
                active_ws = None


# ── Three-layer worker ──

async def pebbling_worker():
    """App-level background: patrol (L1) + pebbling (L2) + pomodoro.
    Runs independently of WebSocket connections."""
    global peb_state, pomo_state, desire_st, _desire_last_tick, _desire_last_proactive
    try:
        while True:
            await asyncio.sleep(30)
            now = time_mod.time()

            # Desire tick
            if DESIRE_ENABLED and desire_st and now - _desire_last_tick >= 60:
                try:
                    is_passive = not peb_state.get("desire_proactive")
                    dg.do_tick(desire_st, t_jeoi=peb_state.get("t_jeoi"), passive_mode=is_passive)
                    _bound_sid = peb_state.get("pebbling_session_id")
                    _bound_session = sessions.get(_bound_sid) if _bound_sid else None
                    if _api_desire_is_passive(_bound_session) and desire_st.intent:
                        _silent_result = dg.consume_api_passive_intent(desire_st)
                        if _silent_result:
                            log.info(
                                "API passive Desire blocked: %s attempt=%s reset=%s",
                                _silent_result.get("drive"),
                                _silent_result.get("blocked_attempt"),
                                bool(_silent_result.get("reset")),
                            )
                    _desire_last_tick = now
                except Exception as e:
                    log.warning(f"Desire tick error: {e}")


            # Desire proactive push (autonomous, when toggle is ON)
            # Per-drive cooldown + 180s global minimum interval
            # Drive selection is independent of state.intent (avoids stale-intent and priority-blocking)
            if (DESIRE_ENABLED and desire_st
                    and peb_state.get("desire_proactive")
                    and _active_paid_scheduler_session() is None):
                _dp_last_any = max(_desire_last_proactive.values(), default=0)
                if now - _dp_last_any >= 180:
                    _dp_intent = dg.pick_proactive_intent(desire_st, _desire_last_proactive, now,
                                                          jeoi_away_secs=now - peb_state.get("t_jeoi", now))
                    if _dp_intent:
                        _dp_sid = peb_state.get("pebbling_session_id")
                        _dp_session = sessions.get(_dp_sid) if _dp_sid else None
                        if (_session_has_backend(_dp_session)
                                and not _user_msg_active
                                and not _dp_session._in_call):
                            _dp_dk = _dp_intent["drive_key"]
                            desire_st.intent = _dp_intent
                            _jeoi_away_secs = now - peb_state.get("t_jeoi", now)
                            log.info(f"Desire proactive: {_dp_intent['want_action']} ({_dp_dk} {_dp_intent['score']:.0%})")
                            try:
                                _elapsed_h = _jeoi_away_secs / 3600
                                if _dp_dk == "curiosity":
                                    _seeds = dg.pop_all_curiosity_seeds()
                                    if _seeds:
                                        _dp_prompt = dg.build_curiosity_seed_prompt(_seeds, _elapsed_h)
                                        log.info(f"Curiosity seeds popped: {len(_seeds)} seeds")
                                        if active_ws:
                                            for _cs in _seeds:
                                                try:
                                                    await active_ws.send_json({"event": "curiosity:seed_consumed", "seed_id": _cs["id"]})
                                                except Exception:
                                                    pass
                                    else:
                                        _dp_prompt = dg.build_desire_proactive_prompt(desire_st)
                                elif _dp_dk == "libido":
                                    _mem_text, _mem_date = await fetch_unique_intimate_memory()
                                    if _mem_text:
                                        _dp_prompt = dg.build_libido_memory_prompt(_mem_text, _mem_date, _elapsed_h, desire_reason=_dp_intent.get("reason", ""), state=desire_st)
                                        log.info(f"Libido memory injected: {_mem_text[:60]}")
                                    else:
                                        _dp_prompt = dg.build_desire_proactive_prompt(desire_st)
                                else:
                                    _dp_prompt = dg.build_desire_proactive_prompt(desire_st)
                                _desire_last_proactive[_dp_dk] = now
                                _dp_text, _dp_thinking, _dp_tools = await run_background_oneshot(
                                    _dp_prompt, _dp_session,
                                    max_turns=6, job="desire",
                                )
                                if _dp_text:
                                    _dp_action, _dp_content = parse_action(_dp_text)
                                    await push_pebbling_activity("desire", _dp_action, _dp_tools, _dp_thinking, _dp_session, content=_dp_content)
                                    if _dp_content:
                                        await push_pebbling_msg("desire", _dp_content, _dp_session, thinking=_dp_thinking)
                                    if _dp_action == "message" and _dp_content:
                                        dg.satisfy_after_response(desire_st, _dp_dk, source="主动轮")
                                        log.info(f"Desire satisfied (message): {_dp_dk}")
                                    else:
                                        dg.partial_satisfy_after_response(desire_st, _dp_dk, source="主动轮")
                                        log.info(f"Desire partial (no message): {_dp_dk}, level={desire_st.silent_inject_count.get(_dp_dk, 0)}")
                                else:
                                    dg.partial_satisfy_after_response(desire_st, _dp_dk, source="主动轮")
                            except Exception as e:
                                log.warning(f"Desire proactive error: {e}")

            # ── Pomodoro (independent of pebbling) ──
            if pomo_state.get("active"):
                pomo_sid = pomo_state.get("session_id")
                pomo_session = sessions.get(pomo_sid) if pomo_sid else None
                if pomo_session and pomo_session.cc_session_id:
                    elapsed_pomo = now - pomo_state.get("started_at", now)

                    if _tmux_send_lock.locked():
                        pass  # retry next tick
                    elif not pomo_state.get("notified_40") and elapsed_pomo >= POMODORO_WORK_MIN * 60:
                        log.info(f"Pomodoro: 40min work done, sending reminder")
                        prompt = build_pomodoro_prompt("work_done")
                        text, thinking, _pomo_tools = await run_cc_oneshot(prompt, pomo_session, max_turns=1)
                        if text:
                            action, content = parse_action(text)
                            if content:
                                await push_pebbling_msg("pomodoro", content, pomo_session, thinking=thinking)
                        pomo_state["notified_40"] = True
                        save_pomo_state()
                        if active_ws:
                            try:
                                await active_ws.send_json({
                                    "event": "pomodoro:status",
                                    "active": True, "phase": "break",
                                })
                            except Exception:
                                pass
                    elif pomo_state.get("notified_40") and not pomo_state.get("notified_60") and elapsed_pomo >= (POMODORO_WORK_MIN + POMODORO_BREAK_MIN) * 60:
                        log.info(f"Pomodoro: 60min total, break over")
                        prompt = build_pomodoro_prompt("break_done")
                        text, thinking, _pomo_tools = await run_cc_oneshot(prompt, pomo_session, max_turns=1)
                        if text:
                            action, content = parse_action(text)
                            if content:
                                await push_pebbling_msg("pomodoro", content, pomo_session, thinking=thinking)
                        pomo_state["notified_60"] = True
                        pomo_state["active"] = False
                        save_pomo_state()
                        if active_ws:
                            try:
                                await active_ws.send_json({
                                    "event": "pomodoro:status",
                                    "active": False, "phase": "done",
                                })
                            except Exception:
                                pass

            # ── Alarms (independent of pebbling toggle) ──
            try:
                _alarms = load_alarms()
                _alarm_fired_ids = []
                for _a in _alarms:
                    if _a.get("fired"):
                        continue
                    if now >= _a["fire_at"]:
                        _alarm_fired_ids.append(_a["id"])
                        _alarm_sid = peb_state.get("pebbling_session_id")
                        _alarm_session = sessions.get(_alarm_sid) if _alarm_sid else None
                        if (_alarm_session and _alarm_session.cc_session_id
                                and not _tmux_send_lock.locked()
                                and not _user_msg_active
                                and not getattr(_alarm_session, '_in_call', False)):
                            log.info(f"Alarm firing: {_a['reason']} (id={_a['id']})")
                            _alarm_prompt = build_alarm_prompt(_a["reason"], _a.get("fire_at_str", ""))
                            _alarm_text, _alarm_thinking, _alarm_tools = await run_cc_oneshot(
                                _alarm_prompt, _alarm_session, max_turns=3
                            )
                            if _alarm_text:
                                _alarm_act, _alarm_content = parse_action(_alarm_text)
                                if _alarm_content:
                                    await push_pebbling_msg("alarm", _alarm_content,
                                                           _alarm_session, thinking=_alarm_thinking)
                        else:
                            log.info(f"Alarm firing (no session): {_a['reason']}")
                            await send_telegram(f"⏰ {_a['reason']}")
                            await send_web_push("⏰ 闹钟", _a["reason"])
                if _alarm_fired_ids:
                    for _a in _alarms:
                        if _a["id"] in _alarm_fired_ids:
                            _a["fired"] = True
                    _alarms = [_a for _a in _alarms if not _a.get("fired")
                               or now - _a["fire_at"] < 86400]
                    save_alarms(_alarms)
                    if active_ws:
                        try:
                            await active_ws.send_json({
                                "event": "alarm:fired", "ids": _alarm_fired_ids,
                            })
                        except Exception:
                            pass
            except Exception as e:
                log.warning(f"Alarm check error: {e}")

            # API keepalive/desire scheduling is automatic after a real API
            # chat.  Pebbling's toggle still controls patrol + pebbling, but a
            # pure cache refresh does not depend on that UI toggle.
            _paid_session = _active_paid_scheduler_session()
            if _paid_session and not peb_state.get("enabled"):
                await _run_paid_scheduler_if_due(_paid_session)
                continue

            # ── Pebbling (requires pebbling enabled) ──
            if not peb_state.get("enabled"):
                continue

            sid = peb_state.get("pebbling_session_id")
            session = sessions.get(sid) if sid else None
            if not _session_has_backend(session):
                continue

            elapsed_jeoi = now - peb_state.get("t_jeoi", now)

            if _user_msg_active:
                continue

            # 通话中不跑 patrol/pebbling（番茄钟在上面，不受影响）
            if session._in_call:
                continue

            # ── L1: Patrol (max 3 checks per Jeoi-silence period) ──
            checks_done = set(peb_state.get("patrol_checks_done", []))
            for check_min in PATROL_SCHEDULE:
                if check_min in checks_done:
                    continue
                if elapsed_jeoi >= check_min * 60:
                    checks_done.add(check_min)
                    peb_state["patrol_checks_done"] = list(checks_done)
                    save_peb_state()
                    log.info(f"Patrol triggered: {check_min}min")
                    action = await run_patrol(session, elapsed_jeoi, check_min)
                    if action == "message":
                        peb_state["t_cache"] = time_mod.time()
                        save_peb_state()
                    break

            # Patrol also refreshes the request clock for paid sessions.
            if ((session.runtime == OPENROUTER_RUNTIME
                    and _api_scheduler_state().get("gateway_session_id") == session.id)
                    or (session.runtime == DEVIN_RUNTIME
                        and _devin_scheduler_state().get("gateway_session_id") == session.id)):
                await _run_paid_scheduler_if_due(session)
                continue

            # ── L2: Pebbling (every 3h, max 8/24h) ──
            history = peb_state.get("pebbling_history", [])
            history = [t for t in history if now - t < 86400]
            peb_state["pebbling_history"] = history

            actual = len(history)
            expected = min(int(elapsed_jeoi / PEBBLING_INTERVAL), PEBBLING_MAX_24H)

            if expected > actual:
                elapsed_h = elapsed_jeoi / 3600

                if DESIRE_ENABLED and dg.should_override_pebbling(desire_st):
                    _dk = desire_st.intent.get("drive_key", "")
                    log.info(f"Pebbling #{actual + 1}: desire-driven "
                             f"({desire_st.intent.get('want_action')}), "
                             f"elapsed={elapsed_h:.1f}h")
                    if _dk == "curiosity":
                        _peb_seeds = dg.pop_all_curiosity_seeds() if elapsed_jeoi >= de.CURIOSITY_SEED_SILENCE_SECS else []
                        if _peb_seeds:
                            prompt = dg.build_curiosity_seed_prompt(_peb_seeds, elapsed_h)
                            log.info(f"Pebbling curiosity seeds: {len(_peb_seeds)} seeds")
                            if active_ws:
                                for _cs in _peb_seeds:
                                    try:
                                        await active_ws.send_json({"event": "curiosity:seed_consumed", "seed_id": _cs["id"]})
                                    except Exception:
                                        pass
                        else:
                            events = get_recent_events(4)
                            prompt = dg.build_desire_pebbling_prompt(
                                desire_st, elapsed_h, actual,
                                format_events_for_prompt(events))
                    elif _dk == "libido":
                        _lib_text, _lib_date = await fetch_unique_intimate_memory()
                        if _lib_text:
                            _lib_reason = desire_st.intent.get("reason", "") if desire_st.intent else ""
                            prompt = dg.build_libido_memory_prompt(_lib_text, _lib_date, elapsed_h, desire_reason=_lib_reason, state=desire_st)
                            log.info(f"Pebbling libido memory: {_lib_text[:60]}")
                        else:
                            events = get_recent_events(4)
                            prompt = dg.build_desire_pebbling_prompt(
                                desire_st, elapsed_h, actual,
                                format_events_for_prompt(events))
                    else:
                        events = get_recent_events(4)
                        prompt = dg.build_desire_pebbling_prompt(
                            desire_st, elapsed_h, actual,
                            format_events_for_prompt(events))
                    text, thinking, tools = await run_background_oneshot(
                        prompt, session, max_turns=6, job="desire"
                    )
                    if text:
                        action, content = parse_action(text)
                        await push_pebbling_activity("pebbling", action, tools, thinking, session, content=content)
                        if content:
                            await push_pebbling_msg("pebbling", content, session, thinking=thinking)
                        if action == "message" and content:
                            dg.satisfy_after_response(desire_st, _dk, source="pebbling")
                            log.info(f"Desire satisfied (message): {_dk}")
                        else:
                            dg.partial_satisfy_after_response(desire_st, _dk, source="pebbling")
                            log.info(f"Desire partial (no message): {_dk}, level={desire_st.silent_inject_count.get(_dk, 0)}")
                    else:
                        dg.partial_satisfy_after_response(desire_st, _dk, source="pebbling")
                else:
                    is_first = actual == 0
                    mode = "silent" if is_first else "free"
                    log.info(f"Pebbling #{actual + 1}: mode={mode}, "
                             f"elapsed={elapsed_h:.1f}h")
                    await run_pebbling_action(
                        session, elapsed_h, actual, mode
                    )

                peb_state["pebbling_history"].append(time_mod.time())
                peb_state["t_cache"] = time_mod.time()
                save_peb_state()

    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.exception(f"Pebbling worker error: {e}")


# ══════════════════════════════════════════════
#  一起听 · 后台 Worker
# ══════════════════════════════════════════════

_LT_POLL_FAST = 5          # 在房间时轮询间隔 (秒)
_LT_POLL_SLOW = 30         # 不在房间时检测间隔
_LT_EVENT_COOLDOWN = 15    # 同类事件冷却 (秒)


async def _lt_fetch_song_name(song_id) -> str:
    """获取歌名，失败返回空串。"""
    try:
        detail = await _ne_post(
            "/api/v3/song/detail",
            data={"c": json.dumps([{"id": int(song_id)}])},
        )
        t = (detail.get("songs") or [{}])[0]
        name = t.get("name", "")
        artist = " / ".join(a.get("name", "") for a in t.get("ar", []))
        return f"{name} — {artist}" if artist else name
    except Exception:
        return ""


async def listen_together_worker():
    """后台轮询一起听房间状态，检测暂停/换歌事件并推送到绑定 session。

    事件类型:
      pause       → 推歌词位置到 session (oneshot)
      song_change → 推新歌名到 session (oneshot)
      resume      → 仅 WS 通知前端，不触发 oneshot
    """
    if not _LT_IMPORTS_OK:
        log.warning("Listen Together worker: netease_mcp imports failed, worker disabled")
        return

    last_song_id = None
    last_play_status = None
    last_room_id = None
    last_event_ts: dict[str, float] = {}   # event_type → timestamp

    log.info("Listen Together worker started")

    while True:
        try:
            # 频率控制：在房间内快轮询，否则慢轮询
            await asyncio.sleep(_LT_POLL_FAST if last_room_id else _LT_POLL_SLOW)

            # 没登录就跳过
            if not _ne_logged_in():
                last_room_id = None
                continue

            # ── 房间状态 ──
            try:
                st = await _lt_get_status()
            except Exception as e:
                log.debug(f"LT status poll error: {e}")
                continue

            if not st.get("inRoom"):
                if last_room_id is not None:
                    log.info("Listen Together: left room")
                last_room_id = None
                last_song_id = None
                last_play_status = None
                continue

            room_id = st["roomId"]

            # 刚进房间 → 初始化快照，不触发事件
            if last_room_id is None:
                last_room_id = room_id
                log.info(f"Listen Together: entered room {room_id}")
                try:
                    init_state = await _lt_get_room_state(room_id)
                    init_cmd = init_state.get("playCommand") or {}
                    last_song_id = init_cmd.get("targetSongId")
                    last_play_status = init_cmd.get("playStatus", "UNKNOWN")
                except Exception:
                    pass
                continue

            # ── 播放状态 ──
            try:
                room_state = await _lt_get_room_state(room_id)
            except Exception as e:
                log.debug(f"LT room state error: {e}")
                continue

            play_cmd = room_state.get("playCommand") or {}
            song_id = play_cmd.get("targetSongId")
            play_status = play_cmd.get("playStatus", "UNKNOWN")
            progress_ms = int(play_cmd.get("progress") or 0)
            now = time_mod.time()

            # ── 事件检测 ──
            events: list[tuple[str, str | None, int]] = []

            if song_id and last_song_id and str(song_id) != str(last_song_id):
                events.append(("song_change", song_id, progress_ms))

            if play_status == "PAUSE" and last_play_status == "PLAYING":
                events.append(("pause", song_id, progress_ms))

            if play_status == "PLAYING" and last_play_status == "PAUSE":
                events.append(("resume", song_id, progress_ms))

            last_song_id = song_id
            last_play_status = play_status
            last_room_id = room_id

            if not events:
                continue

            # ── 处理事件 ──
            sid = peb_state.get("pebbling_session_id")
            session = sessions.get(sid) if sid else None

            for ev_type, ev_song_id, ev_progress in events:
                # 冷却检查
                if now - last_event_ts.get(ev_type, 0) < _LT_EVENT_COOLDOWN:
                    continue
                last_event_ts[ev_type] = now

                # 歌词定位（暂停/换歌时）
                lyric_ctx = ""
                if ev_song_id and ev_type in ("pause", "song_change"):
                    try:
                        timeline = await _lt_get_lyric_timeline(int(ev_song_id))
                        if timeline:
                            pos_sec = ev_progress / 1000.0
                            times = [t[0] for t in timeline]
                            idx = _bisect.bisect_right(times, pos_sec) - 1
                            idx = max(idx, 0)
                            start = max(0, idx - 2)
                            end = min(len(timeline), idx + 4)
                            lines = []
                            for i in range(start, end):
                                marker = " ◀" if i == idx else ""
                                lines.append(f"  {timeline[i][1]}{marker}")
                            lyric_ctx = "\n".join(lines)
                    except Exception:
                        pass

                # 歌名
                song_name = ""
                if ev_song_id and ev_type in ("pause", "song_change"):
                    song_name = await _lt_fetch_song_name(ev_song_id)

                # 组装消息
                prog_str = f"{ev_progress // 60000}:{(ev_progress % 60000) // 1000:02d}"
                if ev_type == "pause":
                    display = song_name or f"ID {ev_song_id}"
                    msg = f"🎵 Jeoi 暂停了「{display}」({prog_str})"
                    if lyric_ctx:
                        msg += f"\n{lyric_ctx}"
                elif ev_type == "song_change":
                    display = song_name or f"ID {ev_song_id}"
                    msg = f"🎵 换歌 →「{display}」"
                    if lyric_ctx:
                        msg += f"\n{lyric_ctx}"
                elif ev_type == "resume":
                    msg = f"🎵 继续播放 ({prog_str})"
                else:
                    continue

                log.info(f"LT event: {ev_type} song={ev_song_id} progress={prog_str}")

                # → 前端 WS
                if active_ws:
                    try:
                        await active_ws.send_json({
                            "event": "listen_together",
                            "type": ev_type,
                            "song_id": str(ev_song_id) if ev_song_id else None,
                            "song_name": song_name,
                            "progress": ev_progress,
                            "content": msg,
                            "time": datetime.now(SGT).strftime("%H:%M"),
                        })
                    except Exception:
                        pass

                # → session oneshot（暂停/换歌才推，resume 不打扰）
                if ev_type in ("pause", "song_change") and session:
                    if (session.cc_session_id
                            and not _tmux_send_lock.locked()
                            and not _user_msg_active):
                        try:
                            prompt = f"[listen_together:{ev_type}] {msg}"
                            reply, thinking, tools = await run_cc_oneshot(
                                prompt, session, max_turns=3,
                            )
                            if reply:
                                reply = _strip_oneshot_scaffold(reply)
                                await push_pebbling_msg(
                                    "listen_together", reply, session,
                                    thinking=thinking, push_backup=False,
                                )
                        except Exception as e:
                            log.warning(f"LT oneshot error: {e}")

        except asyncio.CancelledError:
            log.info("Listen Together worker cancelled")
            return
        except Exception as e:
            log.warning(f"Listen Together worker error: {e}")
            await asyncio.sleep(15)


# ══════════════════════════════════════════════
#  TMUX + CHANNEL
# ══════════════════════════════════════════════

async def tmux_start(model: str = "claude-sonnet-4-6", resume_id: str = None,
                     effort: str = "medium", resume_path: Path | str | None = None):
    global _thunder_profile_running
    runtime = _runtime_for_model(model)
    actual_model = _claude_model_id(model)
    is_thunder = model == THUNDER_MODEL_ROUTE
    if runtime == OPENROUTER_RUNTIME:
        # Preflight before touching tmux.  The API key is written to a private
        # settings file, never placed in argv where `ps` could expose it.
        _ensure_openrouter_runtime_config(model=model)

    cli_args = [
        "claude", "--verbose",
        "--system-prompt", (CUSTOM_SYSTEM_PROMPT.replace("基于Anthropic的Claude AI", "基于OpenAI的GPT-4o")
                            if is_4o(model) else CUSTOM_SYSTEM_PROMPT),
        "--model", actual_model,
    ]
    if is_thunder:
        settings_path, mcp_path = _thunder_profile()
        cli_args += ["--settings", str(settings_path), "--tools", "Read",
                     "--permission-mode", "dontAsk",
                     "--strict-mcp-config", "--mcp-config", str(mcp_path)]
    else:
        cli_args.append("--dangerously-skip-permissions")
    if runtime == OPENROUTER_RUNTIME and not is_thunder:
        if effort in ("low", "medium", "high", "xhigh", "max"):
            cli_args += ["--effort", effort]
        cli_args += ["--strict-mcp-config", "--mcp-config",
                     str(OPENROUTER_MCP_CONFIG_PATH)]
    resume_ref = str(resume_path) if resume_path else resume_id
    if resume_ref:
        cli_args += ["--resume", resume_ref]

    cli_cmd = " ".join(shlex.quote(part) for part in cli_args)
    if runtime == OPENROUTER_RUNTIME:
        cli_cmd = (f"env CLAUDE_CONFIG_DIR={shlex.quote(str(OPENROUTER_CONFIG_DIR))} "
                   f"{cli_cmd}")
    cmd = (
        f"{_SU_PFX}tmux new-session -d -s {shlex.quote(TMUX_SESSION)} "
        f"-c {shlex.quote(CC_CWD)} {shlex.quote(cli_cmd)}"
    )
    env = {**os.environ, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    proc = await asyncio.create_subprocess_shell(cmd, cwd=CC_CWD, env=env)
    rc = await proc.wait()
    if rc != 0:
        raise RuntimeError(f"Claude Code tmux 启动失败（exit {rc}）")
    _set_active_runtime(runtime)
    _thunder_profile_running = is_thunder
    # A cross-profile absolute resume forks to a new id in the target profile;
    # leave the id unknown until the tailer observes that target transcript.
    _set_tmux_cc_id(resume_id if resume_id and not resume_path else None)
    log.info(f"tmux '{TMUX_SESSION}' started as {CC_USER} "
             f"(runtime={runtime}, model={actual_model}, "
             f"resume={'path' if resume_path else resume_id})")


async def tmux_send_message(text: str):
    """Send message to CC CLI via tmux load-buffer + paste-buffer (bracketed paste)."""
    tmp_path = f"/tmp/cc_msg_{uuid.uuid4().hex[:8]}.txt"
    Path(tmp_path).write_text(text, encoding="utf-8")
    try:
        p = await asyncio.create_subprocess_shell(
            f"{_SU_PFX}tmux load-buffer {tmp_path}")
        await p.wait()
        p = await asyncio.create_subprocess_shell(
            f"{_SU_PFX}tmux paste-buffer -p -t {TMUX_SESSION}")
        await p.wait()
        await asyncio.sleep(0.3)
        p = await asyncio.create_subprocess_shell(
            f"{_SU_PFX}tmux send-keys -t {TMUX_SESSION} Enter")
        await p.wait()
        log.info(f"tmux message sent ({len(text)} chars)")
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

async def tmux_send_escape():
    """Send Esc to CC CLI — cancels a wedged tool call so queued input flows."""
    p = await asyncio.create_subprocess_shell(
        f"{_SU_PFX}tmux send-keys -t {TMUX_SESSION} Escape")
    await p.wait()
    log.info("tmux Esc sent (stall rescue)")


async def tmux_send_slash_cmd(cmd: str):
    """Send a slash command (like /model) to CC CLI via tmux send-keys."""
    escaped = cmd.replace("'", "'\\''")
    shell_cmd = f"{_SU_PFX}tmux send-keys -t {TMUX_SESSION} '{escaped}' Enter"
    proc = await asyncio.create_subprocess_shell(shell_cmd)
    await proc.wait()
    log.info(f"tmux slash cmd: {cmd}")


async def tmux_switch_model(model: str):
    """Send /model command and auto-confirm the interactive prompt."""
    actual_model = _claude_model_id(model)
    await tmux_send_slash_cmd(f"/model {actual_model}")
    await asyncio.sleep(1.5)
    p = await asyncio.create_subprocess_shell(
        f"{_SU_PFX}tmux send-keys -t {TMUX_SESSION} Enter")
    await p.wait()
    log.info(f"tmux model confirmed: {actual_model}")


async def tmux_switch_effort(effort: str):
    """Apply reasoning effort live for the OpenRouter API profile."""
    if effort not in ("low", "medium", "high", "xhigh", "max"):
        raise ValueError(f"unsupported effort: {effort}")
    await tmux_send_slash_cmd(f"/effort {effort}")


async def tmux_stop():
    proc = await asyncio.create_subprocess_shell(
        f"{_SU_PFX}tmux kill-session -t {TMUX_SESSION} 2>/dev/null")
    await proc.wait()
    _set_tmux_cc_id(None)
    log.info(f"tmux '{TMUX_SESSION}' stopped")


async def tmux_is_running() -> bool:
    proc = await asyncio.create_subprocess_shell(
        f"{_SU_PFX}tmux has-session -t {TMUX_SESSION} 2>/dev/null")
    return (await proc.wait()) == 0


def tmux_get_status() -> dict:
    try:
        r = subprocess.run(f"{_SU_PFX}tmux has-session -t {TMUX_SESSION}".split(),
                           capture_output=True, timeout=2)
        running = r.returncode == 0
    except Exception:
        running = False
    return {"running": running, "tmux_session": TMUX_SESSION,
            "runtime": _active_runtime}


async def restart_cc_for_session(session: "Session", ws=None):
    """Restart CC CLI for a session. Uses --resume if session has a cc_session_id."""
    if ws:
        try:
            await ws.send_json({"event": "system:status", "message": "Switching CC CLI session..."})
        except Exception:
            pass

    target_runtime = getattr(session, "runtime", _runtime_for_model(session.model))
    source_runtime = getattr(session, "transcript_runtime", target_runtime)
    resume_id = (session.cc_session_id
                 if session.cc_session_id and session.cc_session_id not in ("channel", "tmux")
                 else None)
    resume_path = None
    if resume_id and source_runtime != target_runtime:
        resume_path = _find_session_transcript(session)
        if not resume_path:
            raise RuntimeError(
                f"找不到 {source_runtime} 通道的 session transcript，未切换通道"
            )

    # Validate/write the API profile before killing a healthy subscription
    # tmux, so a missing key is a reversible frontend error.
    if target_runtime == OPENROUTER_RUNTIME:
        _ensure_openrouter_runtime_config(model=session.model)

    await tmux_stop()
    await asyncio.sleep(2)

    await tmux_start(
        model=session.model,
        resume_id=resume_id if not resume_path else None,
        resume_path=resume_path,
        effort=session.effort,
    )
    await asyncio.sleep(8)
    log.info("CC CLI restarted, waiting for init")

    if ws:
        try:
            await ws.send_json({"event": "system:status", "message": ""})
        except Exception:
            pass


# ── Forge Verifier (forge guide §6.4 / §10) ──
# A forged JSONL is a hypothesis, not a session. Resume it, ping it, and only
# when CC demonstrably replies inside it does it become real. On failure the
# half-made transcripts are archived and the old session — whose transcript
# forge never touches — stays the last-good place to retry from.

# The ping reuses the oneshot noise signature ("这不是Jeoi的消息") so the next
# forge strips the whole verify round from the retained tail automatically.
FORGE_VERIFY_PING = ("[forge-verify] 这不是Jeoi的消息——网关正在验证裁剪后的新session"
                     "连通性。回复「ok」一个词即可，不要调用任何工具。")
FORGE_VERIFY_TIMEOUT = int(os.getenv("CC_FORGE_VERIFY_TIMEOUT", "90"))


async def _send_forge_progress(ws: WebSocket, stage: str, message: str):
    try:
        await ws.send_json({"event": "session:forge_progress", "stage": stage, "message": message})
    except (WebSocketDisconnect, OSError, RuntimeError):
        log.info("Forge progress could not be delivered (stage=%s)", stage)


def _has_fresh_assistant(path: Path, since: datetime) -> bool:
    """True if the transcript holds an assistant event newer than `since`.
    Resume-fork replays carry old timestamps and don't count."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "assistant":
                    continue
                ts = ev.get("timestamp")
                if not ts:
                    continue
                try:
                    when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    continue
                if when > since:
                    return True
    except OSError:
        return False
    return False


async def verify_forged_session(new_cc_id: str, model: str,
                                effort: str = "medium") -> dict:
    """Resume the forged JSONL and prove it's alive before anyone switches to it.

    CC CLI may fork the resumed events into a fresh transcript or append in
    place — both count. Success returns {"ok": True, "real_id": <transcript id
    CC is actually writing to>} so the caller can skip the usual first-message
    restart. Failure archives every half-made transcript (renamed to contain
    ".pre-forge-" so mtime scans ignore them), kills CC and returns
    {"ok": False, "error": ...} — the old session is untouched throughout.
    """
    global _transcript_path_cache
    start_ts = datetime.now(timezone.utc)
    new_name = f"{new_cc_id}.jsonl"
    pre_existing = {p.name for p in CC_TRANSCRIPT_DIR.glob("*.jsonl")}
    new_path = CC_TRANSCRIPT_DIR / new_name
    base_size = new_path.stat().st_size if new_path.exists() else 0

    await tmux_start(model=model, resume_id=new_cc_id, effort=effort)
    await asyncio.sleep(8)

    try:
        async with _tmux_send_lock:
            await tmux_send_message(FORGE_VERIFY_PING)
    except Exception as e:
        log.warning(f"Forge verify: ping send failed: {e}")

    real_id = None
    deadline = time_mod.time() + FORGE_VERIFY_TIMEOUT
    while time_mod.time() < deadline:
        await asyncio.sleep(2)
        for p in CC_TRANSCRIPT_DIR.glob("*.jsonl"):
            if ".pre-forge-" in p.name:
                continue
            if p.name in pre_existing and p.name != new_name:
                continue  # old transcripts can't answer this ping
            if p.name == new_name and p.stat().st_size <= base_size:
                continue  # forged file hasn't grown — CC isn't writing here
            if _has_fresh_assistant(p, start_ts):
                real_id = p.stem
                break
        if real_id:
            break

    if real_id:
        _transcript_path_cache = CC_TRANSCRIPT_DIR / f"{real_id}.jsonl"
        log.info(f"Forge verify OK: {new_cc_id} -> live transcript {real_id}")
        return {"ok": True, "real_id": real_id}

    # §10: never let a half-made transcript masquerade as a session. Kill CC,
    # archive the forged file plus anything the resume attempt forked out.
    await tmux_stop()
    _transcript_path_cache = None
    stamp = datetime.now(SGT).strftime("%m%d-%H%M%S")
    for p in CC_TRANSCRIPT_DIR.glob("*.jsonl"):
        if ".pre-forge-" in p.name:
            continue
        if p.name == new_name or p.name not in pre_existing:
            try:
                p.rename(p.with_name(f"{p.stem}.pre-forge-failed-{stamp}.jsonl"))
                log.info(f"Forge verify: archived half-made {p.name}")
            except OSError as e:
                log.warning(f"Forge verify: archive {p.name} failed: {e}")
    log.warning(f"Forge verify FAILED: {new_cc_id} "
                f"(no fresh assistant reply within {FORGE_VERIFY_TIMEOUT}s)")
    return {"ok": False,
            "error": f"验证失败：{FORGE_VERIFY_TIMEOUT}秒内新session没有回应。"
                     f"半成品已归档，你还在原来的session里，可以直接重试。"}


async def _channel_send(msg: dict):
    if channel_ws is None:
        log.warning("channel_ws not connected, dropping message")
        return False
    try:
        await channel_ws.send_json(msg)
        return True
    except Exception as e:
        log.warning(f"channel_ws send failed: {e}")
        return False


async def send_to_channel(text: str, session, ws=None, chat_id: str = "cc",
                           sender: str = "Jeoi", timeout: float = 300):
    global _ch_req
    async with _channel_lock:
        if channel_ws is None:
            raise RuntimeError("channel not connected")
        session.reset_accumulator()
        _ch_req = _ChannelReq(session, ws, chat_id)
        msg = {"type": "user_message", "text": text,
               "chat_id": chat_id, "from": sender}
        await _channel_send(msg)
        try:
            await asyncio.wait_for(_ch_req.done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            log.warning(f"channel reply timeout ({timeout}s)")
        req = _ch_req
        _ch_req = None
    return req


def channel_busy() -> bool:
    return _channel_lock.locked()


@app.websocket("/internal/channel")
async def internal_channel_ws(ws: WebSocket):
    global channel_ws
    await ws.accept()
    channel_ws = ws
    log.info("channel_mcp connected on /internal/channel")
    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg_type = data.get("type", "")

            if msg_type == "reply":
                text = data.get("text", "")
                if _ch_req:
                    _ch_req.text_parts.append(text)
                    _ch_req.session._current_text += text
                    if _ch_req.ws:
                        try:
                            await _ch_req.ws.send_json(
                                {"event": "stream:text", "text": text})
                        except Exception:
                            pass
                    _ch_req.done.set()
                log.info(f"channel reply: {text[:120]}")

            elif msg_type == "reply_chunk":
                text = data.get("text", "")
                done = data.get("done", False)
                if _ch_req:
                    _ch_req.text_parts.append(text)
                    _ch_req.session._current_text += text
                    if _ch_req.ws:
                        try:
                            await _ch_req.ws.send_json(
                                {"event": "stream:text", "text": text})
                        except Exception:
                            pass
                    if done:
                        _ch_req.done.set()

            elif msg_type == "pong":
                pass

            else:
                log.debug(f"internal/channel unknown type: {msg_type}")

    except WebSocketDisconnect:
        log.info("channel_mcp disconnected")
    except Exception as e:
        log.warning(f"internal/channel error: {e}")
    finally:
        if channel_ws is ws:
            channel_ws = None


# ── Thinking hook endpoint (receives POST from thinking_hook.py) ──

_active_frontend_ws: "WebSocket | None" = None

@app.post("/api/chat-stop")
async def chat_stop_signal(request: Request):
    """Frontend stop button. Must be HTTP, not WS: the WS receive loop is
    blocked inside run_claude for the whole turn, so a chat:stop WS event
    only gets read after the reply already finished (same reason hangup
    uses /internal/call-stop). Sends Esc to the tmux CC CLI to interrupt
    generation, and flags the session so wait_done ends the turn."""
    data = await request.json()
    sid = data.get("sessionId", "")
    # force=true: send Esc even when the gateway thinks no turn is in
    # flight. Needed when wait_done already timed out (300s) and released
    # the turn but CC is still grinding in tmux — e.g. a huge code-writing
    # task. Rescue path, curl-able without a session id.
    force = bool(data.get("force"))
    s = sessions.get(sid)
    if s:
        s._stop_requested = True
    elif not force:
        return JSONResponse({"status": "no_session"}, status_code=404)
    if (s and s.runtime == DEVIN_RUNTIME and s.devin_session_id
            and _devin_client is not None and _devin_client.running):
        await _devin_client.cancel(s.devin_session_id)
        log.info("Chat stop: ACP cancel sent to Devin (session %s)", sid)
        return JSONResponse({"status": "ok", "acp_cancel": True})
    if (s and s.runtime == ANTIGRAVITY_RUNTIME and s.antigravity_session_id
            and _antigravity_client is not None and _antigravity_client.running):
        await _antigravity_client.cancel(s.antigravity_session_id)
        log.info("Chat stop: ACP cancel sent to Antigravity (session %s)", sid)
        return JSONResponse({"status": "ok", "acp_cancel": True})
    # Only poke Esc mid-turn (or forced). On an idle CLI a stray Esc is at
    # best a no-op and repeated ones can open the history-jump menu.
    if (_user_msg_active or force) and await tmux_is_running():
        await tmux_send_escape()
        log.info(f"Chat stop: Esc sent to CC (session {sid or '-'}, force={force})")
        return JSONResponse({"status": "ok", "esc": True})
    log.info(f"Chat stop: no turn in flight (session {sid or '-'})")
    return JSONResponse({"status": "ok", "esc": False})


@app.post("/internal/call-stop")
async def call_stop_signal(request: Request):
    """Frontend calls this on hangup to immediately stop TTS worker."""
    data = await request.json()
    sid = data.get("sessionId", "")
    s = sessions.get(sid)
    if s:
        s._call_stop.set()
        log.info(f"Call stop signal for session {sid}")
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "no_session"}, status_code=404)


@app.post("/internal/thinking")
async def receive_thinking(request: Request):
    """Receive thinking text from CC CLI Stop hook."""
    try:
        data = await request.json()
        thinking = data.get("thinking", "")
        if not thinking:
            return JSONResponse({"status": "empty"})

        # Find the most recently active session
        if not sessions:
            return JSONResponse({"status": "no_session"})
        active = max(sessions.values(), key=lambda s: s.last_active)
        
        if active.model == THUNDER_MODEL_ROUTE:
            return JSONResponse({"status": "ignored_native_thinking"})

        active._current_thinking = thinking

        # Push to frontend via active WS
        if _active_frontend_ws:
            try:
                await _active_frontend_ws.send_json(
                    {"event": "stream:thinking", "text": thinking})
            except Exception:
                pass

        log.info(f"thinking hook: {len(thinking)} chars for session {active.id}")
        return JSONResponse({"status": "ok", "chars": len(thinking)})
    except Exception as e:
        log.warning(f"thinking hook error: {e}")
        return JSONResponse({"status": "error"}, status_code=500)



# ══════════════════════════════════════════════
#  SESSION
# ══════════════════════════════════════════════

class Session:
    def __init__(self, sid: str):
        self.id = sid
        self.name = f"Erik · {datetime.now(SGT).strftime('%m/%d %H:%M')}"
        self.cc_session_id = None
        # Devin is an independent ACP backend. Never put its id in
        # cc_session_id: the latter is owned exclusively by Claude Code/tmux.
        self.devin_session_id: str | None = None
        self.devin_model_actual = ""
        self.devin_context_used = 0
        self.devin_context_window = 200000
        self.devin_cumulative_cost = 0.0
        self.devin_cost_currency = "USD"
        self.devin_config_options: list[dict] = []
        self.antigravity_session_id: str | None = None
        self.antigravity_model_actual = ""
        self.antigravity_context_used = 0
        self.antigravity_context_window = 1048576
        self.antigravity_config_options: list[dict] = []
        # A Devin Forge stores diary + recent context outside metadata and
        # prepends it atomically to the first real prompt in the new session.
        self.forge_context_path = ""
        self.forge_context_injected = False
        self.created_at = datetime.now(SGT)
        self.last_active = datetime.now(SGT)
        self.preview = ""
        self.model = "claude-sonnet-4-6"
        self.effort = "medium"
        # Fresh API sessions use adaptive thinking; sessions loaded from disk
        # override this to False unless they were already migrated.
        self.api_adaptive_thinking = True
        self.runtime = SUBSCRIPTION_RUNTIME
        # The selected runtime may change before the next message.  Keep the
        # runtime that owns cc_session_id separately so cross-profile resume
        # can always locate the source transcript.
        self.transcript_runtime = SUBSCRIPTION_RUNTIME
        # Route Guard (forge guide §7): when the user last explicitly set the
        # model — drift inside the grace window after that is a deliberate
        # switch settling in, not server-side rerouting. Fresh sessions start
        # inside the window.
        self.model_set_at = time_mod.time()
        self._drift_count = 0
        self._drift_alerted_at = 0.0
        # Accumulator for current assistant response
        self._current_text = ""
        self._current_thinking = ""
        self._current_tools: list = []
        self._result_sent = False
        self._last_usage: dict = {}
        self._proc = None
        self._stop_requested = False
        self._fallback_allowed = False
        # Cumulative usage tracking
        self.total_input = 0
        self.total_output = 0
        self.total_cache_read = 0
        self.total_cache_create = 0
        self.total_cost = 0.0
        # Gateway chat turns only. Inherited diary/forge context, bootstrap
        # verification, tool sub-rounds and background activity do not count.
        self.turn_count = 0
        self.boundary_due = False
        self.inherited_from: str | None = None
        self.session_diary_path = ""
        # Compaction tracking
        self.compaction_count = 0
        self.last_context_size = 0
        # Sticker reactions: pending Jeoi reactions Erik hasn't seen yet
        self.pending_jeoi_reactions: list[dict] = []
        # Whether first message has been sent (diary+summary only inject on first msg with 📎)
        self.first_msg_seen = False
        # Pinned entries: each entry name injects at most once per session
        # (in-memory only — a gateway restart re-arms them, which is fine)
        self.pinned_injected: set = set()
        # Voice call mode
        self._in_call = False
        self._call_injected = False
        self._call_tts_backend = "elevenlabs"
        self._call_stop = asyncio.Event()
        self._call_ended_notify = False
        self._call_generation_id = ""  # 代次 ID，隔离打断/挂断前的旧事件
        self._call_last_heard = ""  # 最后播放完成的文本
        self._call_playback_error = ""  # 播放失败的文本
        self._call_pending_voice: list[dict] = []  # 已发但未确认的 voice 事件
        self._call_unsent_text = ""  # WS断期间未送达的通话文本，重连后补发
        # Call SFX state (独立于代次，只有显式 stop / 挂断才停)
        self._call_sfx: dict | None = None  # {"mode","src","volume",...} or None
        self._call_binaural = False  # 通话中是否启用 binaural
        self._call_spatial_tag = ""  # 固定空间位置 (右耳/左耳/脑后/面前)

    def to_dict(self):
        now = datetime.now(SGT)
        if self.last_active.date() == now.date():
            time_str = self.last_active.strftime("%H:%M")
        else:
            time_str = self.last_active.strftime("%m/%d %H:%M")
        return {
            "id": self.id,
            "name": self.name,
            "preview": self.preview,
            "time": time_str,
            "last_active": self.last_active.isoformat(),
            "runtime": self.runtime,
            "backend_session_id": (
                self.devin_session_id
                if self.runtime == DEVIN_RUNTIME
                else (
                    self.antigravity_session_id
                    if self.runtime == "antigravity"
                    else self.cc_session_id
                )
            ),
            "turn_count": self.turn_count,
            "session_max_turns": _session_turn_limit(self.model),
            "boundary_due": self.boundary_due,
        }

    def reset_accumulator(self):
        self._current_text = ""
        self._current_thinking = ""
        self._current_tools = []
        self._result_sent = False
        self._streamed_voice_urls = set()
        self._stop_requested = False


sessions: dict[str, Session] = {}


def _session_is_registered(session: Session | None) -> bool:
    return bool(session and sessions.get(session.id) is session)


def _session_backend_id(session: Session | None) -> str | None:
    """Stable identity hook shared by future patrol/pebbling adapters."""
    if not session:
        return None
    if session.runtime == DEVIN_RUNTIME:
        return session.devin_session_id
    if session.runtime == "antigravity":
        return getattr(session, "antigravity_session_id", None)
    return session.cc_session_id


def _session_has_backend(session: Session | None) -> bool:
    return bool(_session_backend_id(session))


def _sync_background_binding(session: Session) -> None:
    """Persist the backend identity used by background jobs."""
    if peb_state.get("pebbling_session_id") != session.id:
        return
    peb_state["backend_runtime"] = session.runtime
    peb_state["backend_session_id"] = _session_backend_id(session)
    if session.runtime == DEVIN_RUNTIME:
        state = _devin_scheduler_state()
        if state.get("gateway_session_id") == session.id:
            state["backend_session_id"] = session.devin_session_id
    save_peb_state()


def _set_dashboard_session(session: Session) -> None:
    """Remember the session currently selected in chat for Usage auto mode."""
    peb_state["dashboard_session_id"] = session.id
    if session.runtime == OPENROUTER_RUNTIME:
        peb_state["openrouter_dashboard_session_id"] = session.id
    save_peb_state()


_devin_client: DevinAcpClient | None = None
_antigravity_client: AntigravityAcpClient | None = None


def _get_antigravity_client() -> AntigravityAcpClient:
    global _antigravity_client
    if _antigravity_client is None:
        _antigravity_client = AntigravityAcpClient(
            binary=ANTIGRAVITY_BINARY,
            model=ANTIGRAVITY_MODEL_ID,
            cwd=CC_CWD,
            run_as_user=ANTIGRAVITY_USER,
            home=ANTIGRAVITY_HOME,
            turbo=True,
        )
    return _antigravity_client


async def _create_antigravity_session(session: Session, callback=None) -> dict:
    client = _get_antigravity_client()
    target_model = _antigravity_model_id(session.model)
    result = await client.new_session(
        callback,
        mcp_servers=[],
        model=target_model,
        system_prompt_append=ANTIGRAVITY_THOUGHT_SYSTEM_APPEND,
    )
    session.antigravity_session_id = str(
        result.get("sessionId") or result.get("session_id") or ""
    )
    session.antigravity_config_options = _devin_config_options(result)
    session.antigravity_model_actual = (
        _devin_actual_model(result) or target_model
    )
    session.transcript_runtime = ANTIGRAVITY_RUNTIME
    await client.ensure_turbo_mode(session.antigravity_session_id, result)
    await client.set_effort(
        session.antigravity_session_id, session.effort, result
    )
    save_session_meta(session)
    _sync_background_binding(session)
    log.info(
        "Antigravity session bound: gateway=%s agy=%s model=%s effort=%s turbo=True",
        session.id, session.antigravity_session_id,
        session.antigravity_model_actual, session.effort,
    )
    return result


def _write_antigravity_forge_bundle(
    session: Session, diary_text: str, recent_dialogue: str
) -> str:
    ANTIGRAVITY_FORGE_DIR.mkdir(parents=True, exist_ok=True)
    parts = [
        "[context-forge] 这是上一个对话窗口裁剪后的继承上下文，请自然承接，不要复述本说明。"
    ]
    if diary_text.strip():
        parts.append(
            "═══ 历史日记（完整保留）═══\n"
            f"<!--DEVIN_FORGE_DIARY_BEGIN-->\n{diary_text.strip()}\n<!--DEVIN_FORGE_DIARY_END-->"
        )
    if recent_dialogue.strip():
        parts.append(f"═══ 最近对话（约15k内完整消息）═══\n{recent_dialogue.strip()}")
    path = ANTIGRAVITY_FORGE_DIR / f"{session.id}.md"
    path.write_text("\n\n".join(parts), encoding="utf-8")
    return str(path)


async def _verify_antigravity_forge(session: Session) -> dict:
    """Confirm the freshly created Antigravity ACP session responds OK."""
    parts: list[str] = []
    client = _get_antigravity_client()

    async def collect(update: dict):
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            chunk = _devin_chunk_text(update)
            if chunk:
                parts.append(chunk)
        elif kind == "usage_update":
            usage = extract_antigravity_usage(update)
            if usage["context_used"]:
                session.antigravity_context_used = usage["context_used"]
            if usage["context_size"]:
                session.antigravity_context_window = usage["context_size"]

    prompt = (
        "[context-forge] 新窗口连通性校验：请只回复 OK，不要调用工具，"
        "完整继承材料会在下一条消息送达。"
    )
    result = await client.prompt(session.antigravity_session_id, prompt, collect)
    reply = "".join(parts).strip()
    if result.stop_reason != "end_turn" or not reply:
        return {
            "ok": False,
            "error": (
                f"Antigravity 新窗口验证失败：stop={result.stop_reason or 'empty'}"
            ),
        }
    return {"ok": True, "reply": reply[:120], "stop_reason": result.stop_reason}


def _discard_unpublished_antigravity_session(session: Session) -> None:
    if session.antigravity_session_id and _antigravity_client is not None:
        _antigravity_client.forget(session.antigravity_session_id)
    if session.forge_context_path:
        Path(session.forge_context_path).unlink(missing_ok=True)


async def _forge_antigravity_session(src_session: Session) -> dict:
    """Create a fresh Antigravity ACP session and bind diary + recent 15k context."""
    route = forge_route(src_session.runtime, src_session.model)
    if route["verifier"] != "antigravity-acp":
        return {"ok": False, "error": "Forge 路由错误：Antigravity 未使用 ACP 验证"}
    inherited_diary = "\n\n".join(
        item.get("content", "")
        for item in load_context_store().get("items", [])
        if item.get("content", "").strip()
    )
    recent, tokens, message_count = _recent_history_for_devin_forge(src_session.id)

    sid = uuid.uuid4().hex[:8]
    session = Session(sid)
    session.model = route["model"]
    session.effort = src_session.effort
    session.runtime = route["runtime"]
    session.transcript_runtime = route["runtime"]
    session.inherited_from = src_session.id
    session.first_msg_seen = True
    session.name = f"Erik · {datetime.now(SGT).strftime('%m/%d %H:%M')} ✂"
    try:
        await _create_antigravity_session(session)
        session.forge_context_path = _write_antigravity_forge_bundle(
            session, inherited_diary, recent
        )
        session.forge_context_injected = False
        verification = await _verify_antigravity_forge(session)
        if not verification.get("ok"):
            _discard_unpublished_antigravity_session(session)
            return verification

        memory_merge = await merge_pending_core_at_boundary()
        if memory_merge.get("error"):
            _discard_unpublished_antigravity_session(session)
            return {
                "ok": False,
                "error": "核心记忆边界合并失败，已保留原 Session："
                         + memory_merge["error"],
            }
    except Exception:
        _discard_unpublished_antigravity_session(session)
        raise

    sessions[sid] = session
    save_session_meta(session)

    # Antigravity ACP does not generate or capture diary segments into
    # context_store, so Forge leaves context_store untouched here.
    return {
        "ok": True,
        "session": session,
        "tokens": tokens,
        "events": message_count,
        "retained_tokens": FORGE_RETAIN_TOKENS,
        "memory_merged": memory_merge.get("merged", 0),
        "diary": {"ok": True, "skipped": True},
        "diary_path": "",
        "verified": True,
        "verification": verification,
    }


def _devin_mcp_servers() -> list[dict]:
    """Build the ACP server list from the live Devin-only allowlist."""
    configured = read_configured_mcp_servers(Path(CC_CWD))
    try:
        enabled = read_devin_mcp_allowlist(DEVIN_MCP_ALLOWLIST_PATH)
    except DevinMcpConfigError as exc:
        # A malformed runtime file must fail closed to the same safe default,
        # not silently reconnect every configured MCP server.
        log.error("%s; falling back to Palace-only", exc)
        enabled = list(DEFAULT_DEVIN_MCP_ALLOWLIST)
    selected = filter_devin_mcp_servers(configured, enabled)
    missing = [name for name in enabled if name not in configured]
    log.info(
        "Devin MCP allowlist: enabled=%s disabled=%s missing=%s",
        list(selected),
        [name for name in configured if name not in selected],
        missing,
    )
    return normalize_mcp_servers(selected)


def _get_devin_client() -> DevinAcpClient:
    global _devin_client
    if _devin_client is None:
        _devin_client = DevinAcpClient(
            binary=DEVIN_BINARY,
            model=DEVIN_MODEL_ID,
            cwd=CC_CWD,
            run_as_user=DEVIN_USER,
            home=DEVIN_HOME,
        )
    return _devin_client


def _devin_config_options(result: dict) -> list[dict]:
    options = result.get("configOptions", result.get("config_options", []))
    return options if isinstance(options, list) else []


def _devin_actual_model(result: dict) -> str:
    for option in _devin_config_options(result):
        keys = {
            str(option.get("id") or "").casefold(),
            str(option.get("category") or "").casefold(),
        }
        if "model" not in keys:
            continue
        value = option.get("currentValue", option.get("current", option.get("value", "")))
        if isinstance(value, dict):
            value = value.get("value") or value.get("id") or value.get("model_uid")
        return str(value or "")
    return ""


async def _create_devin_session(session: Session, callback=None) -> dict:
    client = _get_devin_client()
    result = await client.new_session(callback, _devin_mcp_servers())
    session.devin_session_id = str(
        result.get("sessionId") or result.get("session_id") or ""
    )
    session.devin_config_options = _devin_config_options(result)
    session.devin_model_actual = _devin_actual_model(result) or DEVIN_MODEL_ID
    session.transcript_runtime = DEVIN_RUNTIME
    await client.set_effort(
        session.devin_session_id, session.effort, result
    )
    save_session_meta(session)
    _sync_background_binding(session)
    log.info(
        "Devin session bound: gateway=%s devin=%s model=%s effort=%s",
        session.id, session.devin_session_id,
        session.devin_model_actual, session.effort,
    )
    return result


def _devin_chunk_text(update: dict) -> str:
    content = update.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("text") or content.get("content") or "")
    return str(update.get("text") or update.get("delta") or "")


def _devin_tool_block(update: dict) -> dict:
    raw_input = (
        update.get("rawInput")
        or update.get("input")
        or update.get("arguments")
        or {}
    )
    return {
        "type": "tool_use",
        "id": update.get("toolCallId") or update.get("id") or "",
        "name": update.get("title") or update.get("name") or update.get("kind") or "tool",
        "input": raw_input if isinstance(raw_input, dict) else {"value": raw_input},
    }


def _previous_forge_diary(session: Session) -> str:
    if not session.forge_context_path:
        return ""
    try:
        text = Path(session.forge_context_path).read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(
        r"<!--DEVIN_FORGE_DIARY_BEGIN-->\n([\s\S]*?)\n<!--DEVIN_FORGE_DIARY_END-->",
        text,
    )
    return match.group(1).strip() if match else ""


def _recent_history_for_devin_forge(
    session_id: str, retain_tokens: int = FORGE_RETAIN_TOKENS
) -> tuple[str, int, int]:
    """Return recent gateway dialogue, cut only at whole-message boundaries."""
    messages = load_history(session_id).get("messages", [])
    retained: list[str] = []
    token_count = 0
    ignored_sources = {"pebbling", "patrol", "desire", "keepalive"}
    for msg in reversed(messages):
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        if msg.get("source") in ignored_sources:
            continue
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        speaker = "Jeoi" if role == "user" else "Erik"
        timestamp = msg.get("timestamp") or msg.get("time") or ""
        block = f"[{timestamp}] {speaker}:\n{content}"
        cost = _estimate_tokens(block)
        if retained and token_count + cost > retain_tokens:
            break
        retained.append(block)
        token_count += cost
    retained.reverse()
    return "\n\n".join(retained), token_count, len(retained)


def _write_devin_forge_bundle(
    session: Session, inherited_diary: str, recent_context: str
) -> str:
    path = DEVIN_FORGE_DIR / f"{session.id}.txt"
    payload = (
        "[context-forge] 这是上一 Session 的恢复材料，不是 Jeoi 的新消息。"
        "把它当作已经发生的共同历史；不要逐段复述。\n\n"
        "<!--DEVIN_FORGE_DIARY_BEGIN-->\n"
        + (inherited_diary.strip() or "（上一 Session 尚无已完成的日记片段）")
        + "\n<!--DEVIN_FORGE_DIARY_END-->\n\n"
        "═══ Forge 保留的最近原始对话（约 15k tokens） ═══\n"
        + recent_context.strip()
        + "\n═══ Forge 恢复材料结束 ═══\n\n"
        "[forge-verification] 如果你已完整接收以上恢复材料，只回复 OK。"
    )
    path.write_text(payload, encoding="utf-8")
    return str(path)


async def _verify_devin_forge(session: Session) -> dict:
    """Load the inherited bundle and require an explicit ACP end_turn + OK."""
    try:
        prompt = Path(session.forge_context_path).read_text(encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"Forge 恢复材料无法读取：{exc}"}

    reply_parts: list[str] = []

    async def collect(update: dict):
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            text = _devin_chunk_text(update)
            if text:
                reply_parts.append(text)
        elif kind == "usage_update":
            usage = extract_devin_usage(update)
            session.devin_context_used = usage["context_used"]
            if usage["context_size"]:
                session.devin_context_window = usage["context_size"]
            if usage["cost"] is not None:
                session.devin_cumulative_cost = usage["cost"]
                session.devin_cost_currency = usage["currency"]

    log.info(
        "Devin Forge prepare: reason=verify gateway_session=%s devin_session=%s "
        "bundle_bytes=%s bundle_sha256=%s previously_injected=%s",
        session.id, session.devin_session_id, len(prompt.encode("utf-8")),
        hashlib.sha256(prompt.encode("utf-8")).hexdigest(), session.forge_context_injected,
    )
    result = await _get_devin_client().prompt(
        session.devin_session_id, prompt, collect
    )
    reply = "".join(reply_parts).strip().strip(chr(96)).strip()
    if result.stop_reason != "end_turn":
        return {
            "ok": False,
            "error": f"Devin Forge 验证未正常结束：{result.stop_reason or 'unknown'}",
        }
    if reply.upper() != "OK":
        return {
            "ok": False,
            "error": f"Devin Forge 未返回 OK：{reply[:120] or '空回复'}",
        }
    session.forge_context_injected = True
    return {"ok": True, "reply": reply, "stop_reason": result.stop_reason}


def _discard_unpublished_devin_session(session: Session) -> None:
    if session.devin_session_id and _devin_client is not None:
        _devin_client.forget(session.devin_session_id)
    history_path(session.id).unlink(missing_ok=True)
    if session.forge_context_path:
        Path(session.forge_context_path).unlink(missing_ok=True)


async def _forge_devin_session(src_session: Session) -> dict:
    """Create a fresh Devin ACP session and bind diary + recent 15k context."""
    route = forge_route(src_session.runtime, src_session.model)
    if route["verifier"] != "devin-acp":
        return {"ok": False, "error": "Forge 路由错误：Devin 未使用 ACP 验证"}
    # Match context:list exactly: every current panel entry, using its latest
    # saved text. Never recover diary text from an earlier Forge bundle.
    inherited_diary = "\n\n".join(
        item.get("content", "")
        for item in load_context_store().get("items", [])
        if item.get("content", "").strip()
    )
    recent, tokens, message_count = _recent_history_for_devin_forge(src_session.id)

    sid = uuid.uuid4().hex[:8]
    session = Session(sid)
    session.model = route["model"]
    session.effort = src_session.effort
    session.runtime = route["runtime"]
    session.transcript_runtime = route["runtime"]
    session.inherited_from = src_session.id
    session.first_msg_seen = True
    session.name = f"Erik · {datetime.now(SGT).strftime('%m/%d %H:%M')} ✂"
    try:
        await _create_devin_session(session)
        session.forge_context_path = _write_devin_forge_bundle(
            session, inherited_diary, recent
        )
        session.forge_context_injected = False
        verification = await _verify_devin_forge(session)
        if not verification.get("ok"):
            _discard_unpublished_devin_session(session)
            return verification

        # Match the official Forge transaction: the old session remains
        # authoritative until the new session has replied OK.
        memory_merge = await merge_pending_core_at_boundary()
        if memory_merge.get("error"):
            _discard_unpublished_devin_session(session)
            return {
                "ok": False,
                "error": "核心记忆边界合并失败，已保留原 Session："
                         + memory_merge["error"],
            }
    except Exception:
        _discard_unpublished_devin_session(session)
        raise

    sessions[sid] = session
    save_session_meta(session)

    diary_archive = await _archive_diary_segments(src_session.id)
    if diary_archive.get("ok"):
        session.session_diary_path = diary_archive.get("filename", "")
        save_session_meta(session)
    else:
        log.error(
            "Devin Forge diary archive failed: %s",
            diary_archive.get("error", "unknown error"),
        )
    return {
        "ok": True,
        "session": session,
        "tokens": tokens,
        "events": message_count,
        "retained_tokens": FORGE_RETAIN_TOKENS,
        "memory_merged": memory_merge.get("merged", 0),
        "diary": diary_archive,
        "diary_path": session.session_diary_path,
        "verified": True,
        "verification": verification,
    }


def _logical_session_root(session: Session) -> str:
    """Follow Forge ancestry while keeping one OpenRouter routing identity."""
    current = session
    root = session.id
    seen = set()
    while current and current.id not in seen:
        seen.add(current.id)
        root = current.id
        parent_id = getattr(current, "inherited_from", None)
        if not parent_id:
            break
        root = parent_id
        current = sessions.get(parent_id)
    return root


def _set_api_request_job(job: str | None):
    global _api_request_job
    _api_request_job = job


def _set_api_request_context(session: Session | None, job: str | None = None):
    global _api_request_gateway_session_id
    _set_api_request_job(job)
    if session and getattr(session, "runtime", None) == OPENROUTER_RUNTIME:
        _api_request_gateway_session_id = session.id
    else:
        _api_request_gateway_session_id = None


def _bind_api_scheduler(session: Session, real_user: bool = False):
    """Bind the scheduler to the latest genuinely used API chat."""
    if getattr(session, "runtime", None) != OPENROUTER_RUNTIME or session.model == THUNDER_MODEL_ROUTE:
        return
    logical_id = _logical_session_root(session)
    sticky_id = sticky_session_id(logical_id)
    state = _api_scheduler_state()
    changed = state.get("gateway_session_id") != session.id
    if changed:
        state["keepalive_revision"] += 1
    state.update({
        "active": True,
        "gateway_session_id": session.id,
        "logical_session_id": logical_id,
        "sticky_session_id": sticky_id,
        "api_key_id": (
            hashlib.sha256(_openrouter_api_key().encode("utf-8")).hexdigest()[:12]
            if _openrouter_api_key() else None
        ),
    })
    if changed or not state["last_api_request_at"]:
        snapshot = _api_keepalive_snapshot(session.id, sticky_id)
        state["last_api_request_at"] = snapshot["last_request_at"] if snapshot else 0.0
    if changed or real_user:
        state["keepalive_misses"] = 0
        state["keepalive_breaker"] = False
    _set_api_request_context(session)
    save_peb_state()
    api_diag(
        "API_SESSION_BIND",
        gateway_session_id=session.id,
        logical_session_id=logical_id,
        sticky_session_id=sticky_id,
        api_key_id=state.get("api_key_id"),
        real_user=real_user,
        forge_inherited=bool(getattr(session, "inherited_from", None)),
    )


def _suspend_api_scheduler():
    state = _api_scheduler_state()
    previous = state.get("gateway_session_id")
    state["active"] = False
    _set_api_request_context(None)
    save_peb_state()
    api_diag("API_SESSION_SUSPEND", gateway_session_id=previous)


def _active_api_scheduler_session() -> Session | None:
    state = _api_scheduler_state()
    if not state.get("active"):
        return None
    session = sessions.get(state.get("gateway_session_id"))
    if not session or getattr(session, "runtime", None) != OPENROUTER_RUNTIME:
        return None
    return session


def _bind_devin_scheduler(session: Session, real_user: bool = False) -> None:
    if getattr(session, "runtime", None) != DEVIN_RUNTIME:
        return
    state = _devin_scheduler_state()
    changed = state.get("gateway_session_id") != session.id
    if changed or state.get("backend_session_id") != session.devin_session_id:
        state["keepalive_revision"] += 1
    state.update({
        "active": True,
        "gateway_session_id": session.id,
        "backend_session_id": session.devin_session_id,
    })
    if changed:
        state["last_request_at"] = 0.0
        state["last_non_keepalive_at"] = 0.0
    if changed or real_user:
        state["last_keepalive_attempt_at"] = 0.0
        state["keepalive_misses"] = 0
        state["keepalive_breaker"] = False
    if real_user:
        # The actual successful prompt will refine this timestamp. Starting
        # here prevents a background turn racing the arriving user message.
        state["last_request_at"] = time_mod.time()
        state["last_non_keepalive_at"] = state["last_request_at"]
    save_peb_state()


def _suspend_devin_scheduler() -> None:
    state = _devin_scheduler_state()
    state["active"] = False
    save_peb_state()


def _active_devin_scheduler_session() -> Session | None:
    state = _devin_scheduler_state()
    if not state.get("active"):
        return None
    session = sessions.get(state.get("gateway_session_id"))
    if (not session or session.runtime != DEVIN_RUNTIME
            or not session.devin_session_id
            or state.get("backend_session_id") != session.devin_session_id):
        return None
    return session


def _active_paid_scheduler_session() -> Session | None:
    return _active_api_scheduler_session() or _active_devin_scheduler_session()


def _bind_runtime_scheduler(session: Session, real_user: bool = False) -> None:
    if session.model == THUNDER_MODEL_ROUTE:
        _suspend_api_scheduler()
        _suspend_devin_scheduler()
    elif session.runtime == OPENROUTER_RUNTIME:
        _suspend_devin_scheduler()
        _bind_api_scheduler(session, real_user=real_user)
    elif session.runtime == DEVIN_RUNTIME:
        _suspend_api_scheduler()
        _bind_devin_scheduler(session, real_user=real_user)
    else:
        _suspend_api_scheduler()
        _suspend_devin_scheduler()


def _bind_background_session(session: Session) -> None:
    peb_state["pebbling_session_id"] = session.id
    peb_state["backend_runtime"] = session.runtime
    peb_state["backend_session_id"] = _session_backend_id(session)
    _bind_runtime_scheduler(session, real_user=False)


def _adopt_background_session_after_forge(
    session: Session, request_at: float | None = None,
) -> None:
    """Move every background binding to the verified forged session route."""
    _bind_background_session(session)
    if session.runtime == DEVIN_RUNTIME and request_at:
        _record_devin_request_success(session, request_at)
    parent_id = session.inherited_from
    if parent_id and pomo_state.get("session_id") == parent_id:
        pomo_state["session_id"] = session.id
        save_pomo_state()
    if parent_id:
        for slot in _coread_slots.values():
            if (slot.get("session_id") == parent_id
                    and slot.get("status") == "pending"):
                slot["status"] = "error"
                slot["text"] = "Session 已 Forge；请在新 Session 重试"
    save_peb_state()


async def _run_paid_scheduler_if_due(session: Session) -> bool:
    if session.runtime == OPENROUTER_RUNTIME:
        return await run_api_scheduler_if_due(session)
    if session.runtime == DEVIN_RUNTIME:
        return await run_devin_scheduler_if_due(session)
    return False


def _keepalive_binding(session: Session | None, runtime: str) -> dict | None:
    """Capture the active scheduler target for an in-flight keepalive."""
    if not _session_is_registered(session) or session.runtime != runtime:
        return None
    backend_id = _session_backend_id(session)
    if not backend_id or backend_id in ("tmux", "channel"):
        return None
    if runtime == OPENROUTER_RUNTIME:
        state = _api_scheduler_state()
        logical_id = _logical_session_root(session)
        binding_id = state.get("sticky_session_id")
        if (state.get("logical_session_id") != logical_id
                or binding_id != sticky_session_id(logical_id)):
            return None
    elif runtime == DEVIN_RUNTIME:
        state = _devin_scheduler_state()
        binding_id = state.get("backend_session_id")
        if binding_id != backend_id:
            return None
    else:
        raise ValueError(f"Unsupported keepalive runtime: {runtime}")
    if not state.get("active") or state.get("gateway_session_id") != session.id:
        return None
    return {
        "session_id": session.id,
        "backend_session_id": backend_id,
        "binding_id": binding_id,
        "enabled": state["keepalive_enabled"],
        "revision": state["keepalive_revision"],
    }


def _openrouter_keepalive_status(session: Session | None) -> dict:
    backend_id = (
        _session_backend_id(session)
        if session and session.runtime == OPENROUTER_RUNTIME else None
    )
    can_toggle = bool(
        _session_is_registered(session)
        and backend_id not in (None, "", "tmux", "channel")
    )
    binding_id = sticky_session_id(_logical_session_root(session)) if can_toggle else None
    binding = _keepalive_binding(session, OPENROUTER_RUNTIME)
    status = {
        "event": "openrouter:keepalive_status",
        "runtime": OPENROUTER_RUNTIME,
        "sessionId": session.id if session else None,
        "backendSessionId": backend_id,
        "bindingId": binding_id,
        "canToggle": can_toggle,
        "enabled": bool(binding and binding["enabled"]),
        "revision": _api_scheduler_state()["keepalive_revision"],
    }
    if can_toggle:
        status["waitingForSnapshot"] = not _api_keepalive_snapshot(session.id, binding_id)
    return status


def _devin_keepalive_status(
    session: Session | None, pending_runtime: str | None = None,
) -> dict:
    """Let existing Devin windows take over the current keepalive target."""
    state = _devin_scheduler_state()
    can_toggle = (
        pending_runtime == DEVIN_RUNTIME if session is None
        else session.runtime == DEVIN_RUNTIME and _session_is_registered(session)
    )
    backend_id = _session_backend_id(session) if can_toggle else None
    is_target = not backend_id or _keepalive_binding(session, DEVIN_RUNTIME) is not None
    return {
        "event": "devin:keepalive_status",
        "runtime": DEVIN_RUNTIME,
        "sessionId": session.id if session else None,
        "canToggle": can_toggle,
        "enabled": state["keepalive_enabled"] and is_target,
        "revision": state["keepalive_switch_revision"],
    }


async def _set_openrouter_keepalive_enabled(enabled: bool, session: Session) -> None:
    state = _api_scheduler_state()
    if state["keepalive_enabled"] != enabled:
        state["keepalive_enabled"] = enabled
        state["keepalive_revision"] += 1
        if enabled:
            state["keepalive_misses"] = 0
            state["keepalive_breaker"] = False
        save_peb_state()
        log.info("OpenRouter keepalive %s manually", "enabled" if enabled else "disabled")
    if (not enabled and _api_keepalive_task is not None
            and _api_keepalive_session_id == session.id):
        _api_keepalive_task.cancel()


async def _set_devin_keepalive_enabled(enabled: bool) -> None:
    state = _devin_scheduler_state()
    if state["keepalive_enabled"] != enabled:
        state["keepalive_enabled"] = enabled
        state["keepalive_revision"] += 1
        state["keepalive_switch_revision"] += 1
        if enabled:
            state["keepalive_misses"] = 0
            state["keepalive_breaker"] = False
            # Begin a new interval even if the last request is already cold.
            state["last_keepalive_attempt_at"] = time_mod.time()
        else:
            state["last_keepalive_attempt_at"] = 0.0
        save_peb_state()
        log.info("Devin keepalive %s manually", "enabled" if enabled else "disabled")

    if not enabled and _devin_background_job == "keepalive":
        if _devin_background_session_id and _devin_client and _devin_client.running:
            try:
                await _devin_client.cancel(_devin_background_session_id)
            except (DevinAcpError, OSError) as exc:
                log.warning("Could not cancel current Devin keepalive: %s", exc)


async def _handle_keepalive_control(
    ws: WebSocket, session: Session | None, event: str, data: dict,
    pending_runtime: str | None = None,
) -> None:
    """Reject stale or cross-route controls before touching either scheduler."""
    runtime, action = event.split(":", 1)
    if runtime == DEVIN_RUNTIME:
        status = _devin_keepalive_status(session, pending_runtime)
        can_toggle = status["canToggle"]
    else:
        status = _openrouter_keepalive_status(session)
        can_toggle = (
            status["canToggle"]
            and data.get("backendSessionId") == status["backendSessionId"]
            and data.get("bindingId") == status["bindingId"]
        )
    accepted = (
        can_toggle and data.get("sessionId") == status["sessionId"]
        and data.get("revision") == status["revision"]
        and isinstance(data.get("enabled"), bool)
    )
    if action == "keepalive_toggle" and accepted:
        if session and _session_backend_id(session):
            is_target = _keepalive_binding(session, runtime) is not None
            needs_binding = not is_target or peb_state.get("pebbling_session_id") != session.id
            if data["enabled"] and needs_binding:
                if _user_msg_active or _api_request_job:
                    await ws.send_json({
                        "event": "system:error",
                        "message": "网关正在处理另一轮请求，结束后再开启这个窗口的 KAL",
                    })
                    await ws.send_json({**status, "requestId": data.get("requestId")})
                    return
                _bind_background_session(session)
                if runtime == DEVIN_RUNTIME:
                    state = _devin_scheduler_state()
                    if not state["last_request_at"]:
                        state["last_request_at"] = session.last_active.timestamp()
                    state["last_keepalive_attempt_at"] = time_mod.time()
                    state["keepalive_switch_revision"] += 1
                else:
                    _api_scheduler_state()["keepalive_revision"] += 1
                save_peb_state()
            elif not data["enabled"] and not is_target:
                # A previous target cannot turn off keepalive for the new one.
                await ws.send_json({**status, "requestId": data.get("requestId")})
                return
        if runtime == DEVIN_RUNTIME:
            await _set_devin_keepalive_enabled(data["enabled"])
            status = _devin_keepalive_status(session, pending_runtime)
            updates = (
                client.send_json(_devin_keepalive_status(sessions.get(sid), DEVIN_RUNTIME))
                for client, sid in list(_frontend_ws_sessions.values())
                if client is not ws and (
                    sid is None or getattr(sessions.get(sid), "runtime", None) == DEVIN_RUNTIME
                )
            )
        else:
            await _set_openrouter_keepalive_enabled(data["enabled"], session)
            status = _openrouter_keepalive_status(session)
            updates = (
                client.send_json(_openrouter_keepalive_status(sessions[sid]))
                for client, sid in list(_frontend_ws_sessions.values())
                if client is not ws and getattr(sessions.get(sid), "runtime", None) == runtime
            )
        await asyncio.gather(*updates, return_exceptions=True)
    elif action == "keepalive_toggle":
        log.warning("Rejected stale keepalive toggle: runtime=%s session=%s",
                    runtime, data.get("sessionId"))
    reply = {**status, "requestId": data.get("requestId")}
    await ws.send_json(reply)


# ══════════════════════════════════════════════
#  STARTUP: LOAD SESSIONS FROM DISK
# ══════════════════════════════════════════════

@app.on_event("shutdown")
async def shutdown_devin_acp():
    if _devin_client is not None:
        await _devin_client.close()
    if _antigravity_client is not None:
        await _antigravity_client.close()

@app.on_event("startup")
async def startup_load_sessions():
    global peb_state, pomo_state, desire_st
    # 动态注入deny列表到settings.json（只在VPS上跑gateway时生效，不污染git）
    try:
        settings = read_claude_settings()
        perms = settings.setdefault("permissions", {})
        # Project scope is shared by both profiles.  ToolSearch is denied in
        # the subscription's global scope below, while the API profile can
        # enable it without changing any other subscription behaviour.
        perms["deny"] = SHARED_DENY_TOOLS
        if "Read" not in perms.get("allow", []):
            perms.setdefault("allow", []).insert(0, "Read")
        # Remove Bash from allow if present (legacy)
        allow_list = perms.get("allow", [])
        if "Bash" in allow_list:
            allow_list.remove("Bash")

        # Purge any push/notify MCP servers CC may have added
        servers = settings.get("mcpServers", {})
        purged = [k for k in servers if "push" in k.lower() or "notify" in k.lower()]
        for k in purged:
            del servers[k]
            allow_list[:] = [p for p in allow_list if not p.startswith(f"mcp__{k}")]
            log.info(f"Purged rogue MCP: {k}")

        # Auto-detect internal palace URL (SSE for MCP spawn mode ≥2.1)
        palace_url = os.getenv("PALACE_MCP_URL", "")
        if not palace_url:
            # Prefer 127.0.0.1 (IPv4) — Docker IPv6 port mapping can reset connections
            for base in ["http://127.0.0.1:8001", "http://127.0.0.1:8000", "http://localhost:8001", "http://localhost:8000"]:
                try:
                    r = httpx.get(f"{base}/health", timeout=3)
                    # Any HTTP response means server is alive (401 = needs auth but running)
                    palace_url = f"{base}/mcp/{PALACE_SECRET}/sse"
                    log.info(f"Palace auto-detected at {base} (health status={r.status_code})")
                    break
                except Exception:
                    continue
        if not palace_url:
            palace_url = f"http://127.0.0.1:8001/mcp/{PALACE_SECRET}/sse"
            log.warning(f"Palace auto-detect failed, using fallback: {palace_url}")
        servers = settings.setdefault("mcpServers", {})
        old_url = servers.get("claude_ai_Erik_tools", {}).get("url", "")
        servers["claude_ai_Erik_tools"] = {"url": palace_url}
        if old_url != palace_url:
            log.info(f"Palace MCP: {old_url or '(none)'} → {palace_url}")
        palace_perm = "mcp__claude_ai_Erik_tools"
        if palace_perm not in allow_list:
            allow_list.append(palace_perm)
            log.info(f"Added {palace_perm} to allow list")

        # stock-scanner via supergateway (:8090) — healthcheck + auto-restart
        scanner_url = "http://localhost:8090/sse"
        scanner_healthy = False
        try:
            r = httpx.get("http://localhost:8090/health", timeout=4)
            scanner_healthy = r.status_code < 500
        except Exception:
            pass
        if not scanner_healthy:
            log.warning("stock-scanner healthcheck failed, restarting systemd service …")
            try:
                subprocess.run(
                    ["systemctl", "restart", "stock-scanner"],
                    timeout=15, capture_output=True,
                )
                import time; time.sleep(3)
                try:
                    r2 = httpx.get("http://localhost:8090/health", timeout=4)
                    scanner_healthy = r2.status_code < 500
                except Exception:
                    pass
                if scanner_healthy:
                    log.info("stock-scanner restarted successfully")
                else:
                    log.warning("stock-scanner still unhealthy after restart")
            except Exception as e:
                log.warning(f"Failed to restart stock-scanner: {e}")
        else:
            log.info("stock-scanner healthcheck OK")
        servers["stock-scanner"] = {"url": scanner_url}
        scanner_perm = "mcp__stock-scanner"
        if scanner_perm not in allow_list:
            allow_list.append(scanner_perm)

        # Devin/CC shared MCP set selected for this VPS. Keep credentials out
        # of git: PALACE_SECRET comes from /opt/G-memory-mcp/.env, while
        # COREADING_TOKEN may override it if the reader gets a separate token.
        public_base = os.getenv("PUBLIC_BASE_URL", "https://erikssheep.uk").rstrip("/")
        coreading_url = os.getenv(
            "COREADING_MCP_URL", "https://read.erikssheep.uk/mcp"
        )
        coreading_token = os.getenv("COREADING_TOKEN", PALACE_SECRET)
        servers["tts"] = {
            "url": f"{public_base}/tts/{PALACE_SECRET}/http/mcp",
        }
        servers["reddit"] = {
            "url": f"{public_base}/reddit/{PALACE_SECRET}/mcp",
        }
        servers["claude_ai_coreading"] = {
            "url": coreading_url,
            "headers": {
                "Authorization": f"Bearer {coreading_token}",
            },
        }
        for mcp_name in ("tts", "reddit", "claude_ai_coreading"):
            permission = f"mcp__{mcp_name}"
            if permission not in allow_list:
                allow_list.append(permission)

        # Remove legacy channel MCP if present
        if "erik_channel" in servers:
            del servers["erik_channel"]
            log.info("Removed legacy erik_channel MCP from settings")

        # The thinking Stop hook must live in one Claude settings scope only.
        # Claude merges project, local and user hooks without de-duplicating;
        # copying it into all three scopes made every stop execute three times.
        hook_command = f"python3 {Path(CC_CWD) / 'thinking_hook.py'}"
        project_hooks = strip_managed_thinking_hook(settings.get("hooks", {}))
        if project_hooks:
            settings["hooks"] = project_hooks
        else:
            settings.pop("hooks", None)

        write_claude_settings(settings)
        log.info(f"Injected shared deny list: {len(SHARED_DENY_TOOLS)} tools blocked")

        # CC CLI treats project settings.json MCP servers as untrusted (needs
        # interactive approval). Write MCP config to settings.local.json which
        # CC CLI trusts without confirmation — critical for stdin=DEVNULL spawn.
        local = read_claude_local_settings()
        local["mcpServers"] = settings.get("mcpServers", {})
        local_perms = local.setdefault("permissions", {})
        local_perms["allow"] = list(set(
            local_perms.get("allow", []) + perms.get("allow", [])
        ))
        local_perms["deny"] = perms["deny"]
        local_hooks = strip_managed_thinking_hook(local.get("hooks", {}))
        hooks_payload = with_single_managed_thinking_hook(
            merge_hook_configs(project_hooks, local_hooks), hook_command
        )
        local["hooks"] = hooks_payload
        write_claude_local_settings(local)
        log.info(f"MCP config and single Stop hook written to settings.local.json: "
                 f"{list(local.get('mcpServers', {}).keys())}")

        # Write MCP config to global ~/.claude/settings.json for both erik AND
        # root — Coolify terminal defaults to root, and `su erik` without `-`
        # keeps HOME=/root, so CC CLI reads root's global config.
        mcp_payload = settings.get("mcpServers", {})
        for global_path in [
            Path(f"/home/{CC_USER}/.claude/settings.json"),
            Path("/root/.claude/settings.json"),
        ]:
            try:
                global_settings = {}
                if global_path.exists():
                    global_settings = json.loads(global_path.read_text(encoding="utf-8"))
                global_settings["mcpServers"] = mcp_payload
                global_perms = global_settings.setdefault("permissions", {})
                global_perms["allow"] = list(set(
                    global_perms.get("allow", []) + perms.get("allow", [])
                ))
                # Keep the existing subscription profile's ToolSearch deny.
                global_perms["deny"] = DENY_TOOLS
                global_hooks = strip_managed_thinking_hook(
                    global_settings.get("hooks", {})
                )
                if global_hooks:
                    global_settings["hooks"] = global_hooks
                else:
                    global_settings.pop("hooks", None)
                global_path.parent.mkdir(parents=True, exist_ok=True)
                global_path.write_text(
                    json.dumps(global_settings, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                log.info(f"MCP config written to {global_path}")
            except Exception as e:
                log.warning(f"Failed to write {global_path}: {e}")

        # API profile is additive and isolated.  A missing key is normal until
        # Jeoi registers one; it must not prevent the subscription from booting.
        if _openrouter_api_key():
            try:
                _ensure_openrouter_runtime_config(
                    settings=settings, permissions=perms, hooks=project_hooks
                )
            except Exception as e:
                log.warning(f"Failed to prepare OpenRouter profile: {e}")
        else:
            log.info("OpenRouter profile pending: OPENROUTER_API_KEY not set")
    except Exception as e:
        log.warning(f"Failed to inject deny list: {e}")

    loaded = load_all_sessions()
    for s in loaded:
        sessions[s.id] = s
    log.info(f"Loaded {len(loaded)} sessions from disk")

    # Restore pebbling state and start app-level worker
    peb_state = load_peb_state()
    bound_sid = peb_state.get("pebbling_session_id")
    if bound_sid and bound_sid not in sessions:
        log.warning("Clearing stale background session binding: %s", bound_sid)
        peb_state["pebbling_session_id"] = None
        peb_state["backend_runtime"] = None
        peb_state["backend_session_id"] = None
    dashboard_sid = peb_state.get("dashboard_session_id")
    if dashboard_sid and dashboard_sid not in sessions:
        peb_state["dashboard_session_id"] = None
    # A process restart has no in-memory normalized request snapshot.  Require
    # one fresh, real API use before autonomous scheduling resumes.
    peb_state["api_scheduler"]["active"] = False
    if (peb_state["api_scheduler"].get("gateway_session_id")
            not in sessions):
        peb_state["api_scheduler"].update({
            "gateway_session_id": None,
            "logical_session_id": None,
            "sticky_session_id": None,
        })
    devin_scheduler = _devin_scheduler_state()
    if devin_scheduler.get("gateway_session_id") not in sessions:
        devin_scheduler.update({
            "active": False,
            "gateway_session_id": None,
            "backend_session_id": None,
        })
    save_peb_state()
    log.info(f"Pebbling state loaded: enabled={peb_state.get('enabled')}, "
             f"session={peb_state.get('pebbling_session_id')}, "
             f"pending={len(peb_state.get('pending_messages', []))}")
    pomo_state = load_pomo_state()
    if (pomo_state.get("session_id")
            and pomo_state.get("session_id") not in sessions):
        pomo_state["active"] = False
        pomo_state["session_id"] = None
        save_pomo_state()
    log.info(f"Pomodoro state loaded: active={pomo_state.get('active')}, "
             f"session={pomo_state.get('session_id')}")
    if DESIRE_ENABLED:
        desire_st = dg.load_state()
        if desire_st:
            log.info(f"Desire loaded: tick={desire_st.tick_count}, thoughts={len(desire_st.thoughts)}")
    asyncio.create_task(pebbling_worker())
    asyncio.create_task(ws_keepalive())
    asyncio.create_task(stardew_event_worker())
    if _LT_IMPORTS_OK:
        asyncio.create_task(listen_together_worker())
    if FINNHUB_API_KEY:
        asyncio.create_task(thesis_checker_worker())
        log.info(f"Thesis checker started (daily {THESIS_CHECK_HOUR}:00 UTC+8)")

    # WeChat ClawBot gateway
    if WECHAT_ENABLED:
        global wechat_gw
        wechat_gw = WeChatGateway()

        async def _wechat_on_message(user_id: str, text: str):
            """微信消息 → 注入到 pebbling_session_id 绑定的 session。"""
            sid = peb_state.get("pebbling_session_id")
            session = sessions.get(sid) if sid else None
            if not session or not session.cc_session_id:
                log.warning("WeChat msg: no active session, ignoring")
                return

            _bind_runtime_scheduler(session, real_user=True)

            # 存用户消息到历史
            append_message(session.id, "user", text, source="wechat")

            # 推到 chat.html（如果 WS 在线）
            if active_ws:
                try:
                    await active_ws.send_json({
                        "event": "pebbling:message",
                        "source": "wechat", "role": "user",
                        "content": text,
                        "time": datetime.now(SGT).strftime("%H:%M"),
                    })
                except Exception:
                    pass

            if (not _session_is_registered(session)
                    or peb_state.get("pebbling_session_id") != session.id):
                log.info(
                    "WeChat turn discarded after session binding moved: %s",
                    session.id,
                )
                return

            # 更新 pebbling 状态（跟 chat:send 对齐）
            peb_state["t_cache"] = time_mod.time()
            peb_state["t_jeoi"] = time_mod.time()
            peb_state["patrol_checks_done"] = []
            peb_state["pebbling_history"] = []
            peb_state["pebbling_session_id"] = session.id
            save_peb_state()

            # 标记来源
            global _last_msg_source
            _last_msg_source = "wechat"

            # 注入到 CC CLI（走 oneshot，跟 coread/stardew 同路径）
            prompt = f"[wechat] {text}"
            reply, thinking, tools = await run_cc_oneshot(prompt, session, max_turns=6)

            if reply:
                reply = _strip_oneshot_scaffold(reply)
                # 推到 chat.html + 存历史
                await push_pebbling_msg("wechat", reply, session,
                                        thinking=thinking, push_backup=False)
                # 推到微信（分段，异步）
                asyncio.create_task(wechat_gw.push_reply(reply))

        wechat_gw.set_message_handler(_wechat_on_message)
        try:
            await wechat_gw.start()
        except Exception as exc:
            log.warning(
                "WeChat gateway startup failed; continuing without WeChat: %s",
                exc,
            )
        else:
            log.info(f"WeChat gateway: {wechat_gw.status}")

    # Push config check
    log.info(f"TG_BOT_TOKEN={'set ('+TG_BOT_TOKEN[:8]+'...)' if TG_BOT_TOKEN else 'EMPTY'}, "
             f"TG_CHAT_ID={TG_CHAT_ID or 'EMPTY'}, "
             f"PUSH_API_BASE={PUSH_API_BASE}")

    # Start CC CLI in tmux if not already running
    if not await tmux_is_running():
        log.info("Starting CC CLI in tmux...")
        await tmux_start()
    else:
        log.info("tmux session already running")


# ══════════════════════════════════════════════
#  WEBSOCKET
# ══════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # _user_msg_active was assigned here without `global` — every "block the
    # background oneshots" write silently landed on a local shadow.
    global active_ws, _active_frontend_ws, _ws_last_activity, _user_msg_active, _last_msg_source
    global _cli_forge_in_progress
    await ws.accept()
    _register_frontend_ws(ws)
    active_ws = ws
    _active_frontend_ws = ws
    _ws_last_activity = time_mod.time()
    log.info("WS client connected")

    current_session = None
    pending_model = _load_last_model()
    pending_effort = "medium"

    # Send current pebbling status to frontend
    await ws.send_json({
        "event": "pebbling:status",
        "enabled": peb_state.get("enabled", False),
        "session_id": peb_state.get("pebbling_session_id"),
    })
    # Send last-used model so frontend dropdown matches
    await ws.send_json({
        "event": "config:defaults",
        "model": pending_model,
    })

    # Send current pomodoro status to frontend
    if pomo_state.get("active"):
        phase = "break" if pomo_state.get("notified_40") else "work"
        await ws.send_json({
            "event": "pomodoro:status",
            "active": True, "phase": phase,
            "started_at": pomo_state.get("started_at", 0),
        })

    # Pending messages are replayed via session:history after session:switch

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                log.warning(f"Bad JSON from client: {raw[:200]}")
                continue

            _ws_last_activity = time_mod.time()
            event = data.get("event", "")
            if event.startswith("thunder:"):
                if event == "thunder:auth":
                    supplied = data.get("secret", "")
                    if (PALACE_SECRET and isinstance(supplied, str)
                            and hmac.compare_digest(supplied.encode(), PALACE_SECRET.encode())):
                        _thunder_authorized_ws.add(id(ws))
                    else:
                        _thunder_authorized_ws.discard(id(ws))
                if id(ws) not in _thunder_authorized_ws:
                    await ws.send_json({"event": "thunder:status", "authorized": False})
                    continue
                if event == "thunder:toggle" and type(data.get("enabled")) is bool:
                    selected_model = current_session.model if current_session else pending_model
                    if selected_model != THUNDER_MODEL_ROUTE:
                        continue
                    enabled = data["enabled"]
                    async with _thunder_turn_lock, _thunder.lock:
                        _thunder.status = "starting" if enabled else "saving"
                        await _broadcast_thunder_status()
                        try:
                            if enabled:
                                await _thunder.start()
                            else:
                                await _thunder.stop()
                        except Exception as exc:
                            _thunder.status = "error"
                            log.warning("Thunder switch failed: %s", type(exc).__name__)
                            note = str(exc) if isinstance(exc, RuntimeError) else "GPU 操作失败，请检查 Thunder 控制台"
                            await ws.send_json({"event": "system:error", "message": note})
                        await _broadcast_thunder_status()
                else:
                    try:
                        await _thunder.refresh_status()
                    except (OSError, ValueError, httpx.HTTPError) as exc:
                        log.warning("Thunder status unavailable: %s", type(exc).__name__)
                        _thunder.status = "error"
                    await ws.send_json(_thunder_status())
                continue

            log.info(f"← {event} {json.dumps(data, ensure_ascii=False)[:200]}")

            if event == "session:list":
                sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
                await ws.send_json(
                    {
                        "event": "session:list",
                        "sessions": [s.to_dict() for s in sorted_sessions],
                    }
                )

            elif event == "session:create":
                sid = uuid.uuid4().hex[:8]
                session = Session(sid)
                session.model = pending_model
                session.effort = pending_effort
                session.runtime = _runtime_for_model(pending_model)
                session.transcript_runtime = session.runtime
                sessions[sid] = session
                current_session = session
                _bind_frontend_ws(ws, sid)
                _set_dashboard_session(session)
                save_session_meta(session)
                await ws.send_json(
                    {"event": "session:created", "sessionId": sid}
                )
                sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
                await ws.send_json({
                    "event": "session:list",
                    "sessions": [s.to_dict() for s in sorted_sessions],
                })
                log.info(f"Session created: {sid}")
                

            elif event == "session:switch":
                sid = data.get("sessionId", "")
                if sid in sessions:
                    prev_cc_id = current_session.cc_session_id if current_session else None
                    current_session = sessions[sid]
                    _bind_frontend_ws(ws, sid)
                    _set_dashboard_session(current_session)
                    pending_model = current_session.model
                    pending_effort = current_session.effort
                    history = load_history(sid)
                    hist_payload = {
                        "event": "session:history",
                        "sessionId": sid,
                        "messages": history.get("messages", []),
                        "session_usage": _session_usage_totals(current_session),
                        "model": current_session.model,
                        "effort": current_session.effort,
                        "turn_count": current_session.turn_count,
                        "session_max_turns": _session_turn_limit(current_session.model),
                        "boundary_due": current_session.boundary_due,
                    }
                    if current_session.runtime == ANTIGRAVITY_RUNTIME:
                        hist_payload["context_window"] = ANTIGRAVITY_CONTEXT_DISPLAY_WINDOW
                        hist_payload["context_size"] = {
                            "input_tokens": current_session.antigravity_context_used,
                            "output_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                        }
                    await ws.send_json(hist_payload)
                    # Clear pending queue — these messages are now in session:history
                    if peb_state.get("pending_messages"):
                        peb_state["pending_messages"] = []
                        save_peb_state()
                    log.info(f"Switched to session: {sid}")
                    # 重连后如果session还在通话中，推状态给前端恢复通话
                    if current_session._in_call:
                        recover = {
                            "event": "call:active",
                            "sessionId": sid,
                            "backend": current_session._call_tts_backend,
                            "binaural": current_session._call_binaural,
                            "spatial_tag": current_session._call_spatial_tag,
                            "generation_id": current_session._call_generation_id,
                        }
                        # 附带WS断期间没送出去的文本，前端补做TTS
                        if current_session._call_unsent_text:
                            recover["unsent_text"] = current_session._call_unsent_text
                            current_session._call_unsent_text = ""
                        await ws.send_json(recover)
                        log.info(f"Pushed call:active to reconnected frontend for session {sid}")


            elif event == "session:delete":
                sid = data.get("sessionId", "")
                deleted = sid in sessions
                if deleted:
                    dead_session = sessions[sid]
                    path = history_path(sid)
                    if path.exists():
                        path.unlink()
                    dead_devin_id = dead_session.devin_session_id
                    dead_agy_id = dead_session.antigravity_session_id
                    dead_forge_path = dead_session.forge_context_path
                    dead_cc_id = dead_session.cc_session_id
                    if (dead_devin_id
                            and dead_devin_id == _devin_background_session_id
                            and _devin_client is not None):
                        try:
                            await _devin_client.cancel(dead_devin_id)
                        except Exception as exc:
                            log.warning(
                                "Session delete: Devin cancel failed: %s", exc
                            )
                    if (dead_agy_id
                            and dead_agy_id == _antigravity_background_session_id
                            and _antigravity_client is not None):
                        try:
                            await _antigravity_client.cancel(dead_agy_id)
                        except Exception as exc:
                            log.warning(
                                "Session delete: Antigravity cancel failed: %s", exc
                            )
                    del sessions[sid]
                    if dead_devin_id and _devin_client is not None:
                        _devin_client.forget(dead_devin_id)
                    if dead_agy_id and _antigravity_client is not None:
                        _antigravity_client.forget(dead_agy_id)
                    if dead_forge_path:
                        try:
                            Path(dead_forge_path).unlink(missing_ok=True)
                        except OSError:
                            pass
                    # If tmux is still parked on the deleted session, kill it —
                    # otherwise the ledger keeps pointing at a ghost and the
                    # next restart decision runs on stale state.
                    if dead_cc_id and dead_cc_id == _tmux_cc_id:
                        await tmux_stop()
                        log.info(f"Session delete: tmux was on {dead_cc_id}, stopped")
                    last_good = load_last_good()
                    if last_good and last_good.get("frontend_sid") == sid:
                        _LAST_GOOD_FILE.unlink(missing_ok=True)

                    # Remove every persisted route to the deleted object. Do
                    # not guess a replacement for background work; the next
                    # real message or explicit stone toggle binds one safely.
                    if peb_state.get("pebbling_session_id") == sid:
                        peb_state["pebbling_session_id"] = None
                        peb_state["backend_runtime"] = None
                        peb_state["backend_session_id"] = None
                    peb_state["pending_messages"] = [
                        item for item in peb_state.get("pending_messages", [])
                        if item.get("session_id") != sid
                    ]
                    api_state = _api_scheduler_state()
                    _api_keepalive_snapshots.pop((sid, False), None)
                    if api_state.get("gateway_session_id") == sid:
                        api_state.update({
                            "active": False,
                            "gateway_session_id": None,
                            "logical_session_id": None,
                            "sticky_session_id": None,
                        })
                        _set_api_request_context(None)
                    devin_state = _devin_scheduler_state()
                    if devin_state.get("gateway_session_id") == sid:
                        devin_state.update({
                            "active": False,
                            "gateway_session_id": None,
                            "backend_session_id": None,
                        })
                    if pomo_state.get("session_id") == sid:
                        pomo_state["active"] = False
                        pomo_state["session_id"] = None
                        save_pomo_state()
                    for slot in _coread_slots.values():
                        if (slot.get("session_id") == sid
                                and slot.get("status") == "pending"):
                            slot["status"] = "error"
                            slot["text"] = "绑定的 Session 已删除"
                    if current_session and current_session.id == sid:
                        # Fall back to the most recent surviving session instead
                        # of None — a None current means the next chat:send
                        # silently spawns a brand-new empty session.
                        current_session = (max(sessions.values(), key=lambda s: s.last_active)
                                           if sessions else None)
                        _bind_frontend_ws(
                            ws, current_session.id if current_session else None
                        )
                        if current_session:
                            _set_dashboard_session(current_session)
                            log.info(f"Session delete: current fell back to {current_session.id}")
                        else:
                            peb_state["dashboard_session_id"] = None
                    elif peb_state.get("dashboard_session_id") == sid:
                        peb_state["dashboard_session_id"] = (
                            current_session.id if current_session else None
                        )
                    save_peb_state()
                    log.info(f"Session deleted: {sid}")
                else:
                    log.warning(f"Session delete: {sid} not found (already gone?)")
                await ws.send_json({"event": "session:delete_result",
                                    "ok": deleted, "sessionId": sid,
                                    "error": None if deleted else "session不存在，可能已被删除"})
                sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
                await ws.send_json({
                    "event": "session:list",
                    "sessions": [s.to_dict() for s in sorted_sessions],
                })

            elif event == "session:forge":
                if _cli_forge_in_progress:
                    await ws.send_json({"event": "session:forge_result", "ok": False,
                                        "error": "已有新窗正在验证，请等它完成"})
                    continue
                # The forge source is whatever session the FRONTEND says it is
                # looking at — never the backend's current_session guess. That
                # guess is exactly how a stale pointer once trimmed a deleted
                # session's transcript instead of the one on screen.
                src_sid = data.get("sessionId") or (current_session.id if current_session else None)
                src_session = sessions.get(src_sid) if src_sid else None
                try:
                    src_route = (
                        forge_route(src_session.runtime, src_session.model)
                        if src_session else None
                    )
                except ValueError as exc:
                    await ws.send_json({
                        "event": "session:forge_result",
                        "ok": False,
                        "error": str(exc),
                    })
                    continue
                if src_route and src_route["verifier"] == "devin-acp":
                    if not src_session.devin_session_id:
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": "当前 Devin 窗口尚未建立远端 session；先完成一轮对话",
                        })
                        continue
                    _user_msg_active = True
                    try:
                        await _cancel_devin_background_for_user()
                        await ws.send_json({
                            "event": "session:forge_progress",
                            "stage": "creating",
                            "message": "正在创建 Devin Session 并绑定日记＋最近15k…",
                        })
                        result = await _forge_devin_session(src_session)
                        if not result.get("ok"):
                            await ws.send_json({
                                "event": "session:forge_result",
                                "ok": False,
                                "error": result.get("error", "Devin Forge 失败"),
                            })
                            continue
                        current_session = result.pop("session")
                        _bind_frontend_ws(ws, current_session.id)
                        _set_dashboard_session(current_session)
                        _adopt_background_session_after_forge(
                            current_session, request_at=time_mod.time()
                        )
                        pending_model = current_session.model
                        pending_effort = current_session.effort
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": True,
                            **result,
                            "sessionId": current_session.id,
                            "model": current_session.model,
                            "keepaliveStatus": _devin_keepalive_status(current_session),
                        })
                        sorted_sessions = sorted(
                            sessions.values(),
                            key=lambda s: s.last_active,
                            reverse=True,
                        )
                        await ws.send_json({
                            "event": "session:list",
                            "sessions": [s.to_dict() for s in sorted_sessions],
                        })
                        log.info(
                            "Devin Forge complete: %s -> %s (devin=%s, tokens=%s)",
                            src_session.id, current_session.id,
                            current_session.devin_session_id,
                            result.get("tokens", 0),
                        )
                    except (DevinModelUnavailable, DevinAcpError) as exc:
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": str(exc),
                        })
                    except Exception as exc:
                        log.exception("Devin Forge failed: %s", exc)
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": f"Devin Forge 失败：{exc}",
                        })
                    finally:
                        _user_msg_active = False
                    continue
                if src_route and src_route["verifier"] == "antigravity-acp":
                    if not src_session.antigravity_session_id:
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": "当前 Antigravity 窗口尚未建立远端 session；先完成一轮对话",
                        })
                        continue
                    _user_msg_active = True
                    try:
                        await _cancel_antigravity_background_for_user()
                        await ws.send_json({
                            "event": "session:forge_progress",
                            "stage": "creating",
                            "message": "正在创建 Antigravity Session 并绑定日记＋最近15k…",
                        })
                        result = await _forge_antigravity_session(src_session)
                        if not result.get("ok"):
                            await ws.send_json({
                                "event": "session:forge_result",
                                "ok": False,
                                "error": result.get("error", "Antigravity Forge 失败"),
                            })
                            continue
                        current_session = result.pop("session")
                        _bind_frontend_ws(ws, current_session.id)
                        _set_dashboard_session(current_session)
                        _adopt_background_session_after_forge(
                            current_session, request_at=time_mod.time()
                        )
                        pending_model = current_session.model
                        pending_effort = current_session.effort
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": True,
                            **result,
                            "sessionId": current_session.id,
                            "model": current_session.model,
                        })
                        sorted_sessions = sorted(
                            sessions.values(),
                            key=lambda s: s.last_active,
                            reverse=True,
                        )
                        await ws.send_json({
                            "event": "session:list",
                            "sessions": [s.to_dict() for s in sorted_sessions],
                        })
                        log.info(
                            "Antigravity Forge complete: %s -> %s (agy=%s, tokens=%s)",
                            src_session.id, current_session.id,
                            current_session.antigravity_session_id,
                            result.get("tokens", 0),
                        )
                    except (AntigravityModelUnavailable, AntigravityAcpError) as exc:
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": str(exc),
                        })
                    except Exception as exc:
                        log.exception("Antigravity Forge failed: %s", exc)
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": f"Antigravity Forge 失败：{exc}",
                        })
                    finally:
                        _user_msg_active = False
                    continue
                if not src_session or not src_session.cc_session_id:
                    await ws.send_json({"event": "session:forge_result",
                                        "ok": False, "error": "指定的session没有可裁剪的transcript"})
                    continue
                old_cc_id = src_session.cc_session_id
                if old_cc_id in ("channel", "tmux"):
                    await ws.send_json({"event": "session:forge_result",
                                        "ok": False, "error": "当前session没有transcript记录"})
                    continue
                if src_session.runtime != src_session.transcript_runtime:
                    await ws.send_json({
                        "event": "session:forge_result",
                        "ok": False,
                        "error": "通道刚切换但尚未落盘：先发送一条消息，再创建缓存断点",
                    })
                    continue
                is_thunder_forge = src_route["model"] == THUNDER_MODEL_ROUTE
                if is_thunder_forge and id(ws) not in _thunder_authorized_ws:
                    await ws.send_json({"event": "session:forge_result", "ok": False,
                                        "error": "请先登录 Palace，再使用 GPU"})
                    continue
                if _user_msg_active or _thunder_turn_lock.locked() or _tmux_send_lock.locked():
                    await ws.send_json({"event": "session:forge_result", "ok": False,
                                        "error": "当前有对话正在处理，请等它完成后再新建窗口"})
                    continue
                route_guard = bool(data.get("route_guard"))
                sid = uuid.uuid4().hex[:8]
                await _thunder_turn_lock.acquire()
                _cli_forge_in_progress = True
                _user_msg_active = True  # verifier owns tmux — no oneshots
                try:
                    if src_session.runtime in (OPENROUTER_RUNTIME, DEVIN_RUNTIME):
                        _bind_runtime_scheduler(src_session, real_user=False)
                    if is_thunder_forge:
                        if _thunder.status != "on":
                            await _send_forge_progress(ws, "starting", "正在恢复 Thunder GPU…")
                            _thunder.status = "starting"
                            await _broadcast_thunder_status()
                        try:
                            await _prepare_thunder_session(sid)
                        except Exception as exc:
                            _thunder.status = "error"
                            await _broadcast_thunder_status()
                            log.warning("Thunder Forge preparation failed: %s", type(exc).__name__)
                            note = str(exc) if isinstance(exc, RuntimeError) else "Thunder GPU 准备失败"
                            await ws.send_json({"event": "session:forge_result", "ok": False,
                                                "error": note})
                            continue
                        await _broadcast_thunder_status()
                    diary_path = ""
                    # Completed 40-message diary segments are already written
                    # by the main agent.  Forge only concatenates those saved
                    # materials later; it never calls a second model here.
                    # Forge reads/writes the source profile's transcript dir.
                    _set_active_runtime(src_session.transcript_runtime)
                    # Stop CC CLI before forging to prevent concurrent writes
                    if await tmux_is_running():
                        await tmux_stop()
                        await asyncio.sleep(1)
                    inherited_diary = ""
                    if src_session.runtime == OPENROUTER_RUNTIME:
                        inherited_diary = "\n\n".join(
                            item["content"]
                            for item in get_context_items_for_injection(
                                OPENROUTER_RUNTIME)
                        )
                    result = forge_session(
                        old_cc_id,
                        retain_tokens=FORGE_RETAIN_TOKENS,
                        target_model=src_route["model"] if route_guard else None,
                        inherited_diary=inherited_diary,
                    )
                    if "error" in result:
                        await ws.send_json({"event": "session:forge_result",
                                            "ok": False, "error": result["error"]})
                        continue
                    # Verify before anyone switches (§6.4): resume + ping, and
                    # only a fresh assistant reply makes the forge real. On
                    # failure we stay exactly where we were — src_session's
                    # transcript was never touched, so retrying is always safe
                    # and can never pick up a deleted session's messages.
                    await _send_forge_progress(ws, "verifying", "裁剪完成，正在验证新session…")
                    previous_adaptive = src_session.api_adaptive_thinking
                    forge_snapshot = None
                    if src_session.runtime == OPENROUTER_RUNTIME:
                        # The verifier writes the first turn of the forged
                        # transcript, so migrate that request at the boundary.
                        src_session.api_adaptive_thinking = True
                        _set_api_request_context(src_session, job="forge_verify")
                    try:
                        verdict = await verify_forged_session(
                            result["new_id"], src_route["model"],
                            src_session.effort,
                        )
                    finally:
                        src_session.api_adaptive_thinking = previous_adaptive
                        if src_session.runtime == OPENROUTER_RUNTIME:
                            if is_thunder_forge:
                                _set_api_request_context(None)
                            else:
                                _set_api_request_job(None)
                            forge_snapshot = _api_keepalive_snapshots.pop((src_sid, True), None)
                    if not verdict["ok"]:
                        await ws.send_json({"event": "session:forge_result",
                                            "ok": False, "error": verdict["error"]})
                        continue
                    # A verified transcript is ready, but the old Session is
                    # authoritative until pending memory commits. This keeps a
                    # failed Forge from mutating Core Memory mid-session.
                    await _send_forge_progress(ws, "memory", "正在合并待整合核心记忆…")
                    memory_merge = await merge_pending_core_at_boundary()
                    if memory_merge.get("error"):
                        await ws.send_json({
                            "event": "session:forge_result",
                            "ok": False,
                            "error": "核心记忆边界合并失败，已保留原 Session："
                                     + memory_merge["error"],
                        })
                        continue
                    diary_archive = await _archive_diary_segments(src_session.id)
                    if not diary_archive.get("ok"):
                        log.error(f"Forge diary archive failed: "
                                  f"{diary_archive.get('error', 'unknown error')}")
                    else:
                        diary_path = diary_archive.get("filename", "")
                    # Old session keeps its cc_session_id — its transcript is
                    # untouched, so switching back to it still works.
                    session = Session(sid)
                    session.model = src_route["model"]
                    session.effort = src_session.effort
                    session.api_adaptive_thinking = True
                    session.runtime = src_route["runtime"]
                    session.transcript_runtime = _active_runtime
                    session.inherited_from = src_session.id
                    session.first_msg_seen = True
                    # real_id is the transcript CC is verifiably writing to
                    # (resume may have forked) — adopting it here means the
                    # first real message needs no restart at all.
                    session.cc_session_id = verdict["real_id"]
                    session.name = f"Erik · {datetime.now(SGT).strftime('%m/%d %H:%M')} ✂"
                    sessions[sid] = session
                    current_session = session
                    _bind_frontend_ws(ws, sid)
                    _set_dashboard_session(session)
                    if forge_snapshot:
                        _api_keepalive_snapshots[(sid, False)] = forge_snapshot
                    _adopt_background_session_after_forge(session)
                    pending_model = session.model
                    pending_effort = session.effort
                    save_session_meta(session)
                    _set_tmux_cc_id(verdict["real_id"])
                    save_last_good(sid, verdict["real_id"])
                    log.info(f"Forged session: {sid} (cc={result['new_id']} -> "
                             f"live {verdict['real_id']}, {result['events']} events, "
                             f"route_guard={route_guard})")
                    await ws.send_json({
                        "event": "session:forge_result", "ok": True,
                        "sessionId": sid,
                        "model": session.model,
                        "keepaliveStatus": (
                            _openrouter_keepalive_status(session)
                            if session.runtime == OPENROUTER_RUNTIME else None
                        ),
                        "events": result["events"],
                        "tokens": result["tokens"],
                        "time_range": result["time_range"],
                        "diary_path": diary_path,
                        "retained_tokens": FORGE_RETAIN_TOKENS,
                        "memory_merged": memory_merge.get("merged", 0),
                        "verified": True,
                        "diary": diary_archive,
                    })
                    sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
                    await ws.send_json({
                        "event": "session:list",
                        "sessions": [s.to_dict() for s in sorted_sessions],
                    })
                finally:
                    if is_thunder_forge and sid not in sessions and _thunder.active_session == sid:
                        _thunder.active_session = None
                    _user_msg_active = False
                    _cli_forge_in_progress = False
                    _thunder_turn_lock.release()

            elif event == "chat:send":
                message = data.get("message", "")
                if not message:
                    continue
                if _cli_forge_in_progress:
                    await ws.send_json({"event": "system:error", "message": "正在验证新窗，请稍后再发送"})
                    continue

                # Block background oneshots immediately — before any injection
                # logic or awaits that could yield to pebbling_worker.
                _user_msg_active = True

                # Restore session from payload sessionId (survives WS reconnect race)
                payload_sid = data.get("sessionId")
                if payload_sid and payload_sid in sessions:
                    if not current_session or current_session.id != payload_sid:
                        log.info(f"chat:send restored session from payload: {payload_sid}")
                        current_session = sessions[payload_sid]
                        _bind_frontend_ws(ws, payload_sid)
                        pending_model = current_session.model
                        pending_effort = current_session.effort

                if not current_session:
                    sid = uuid.uuid4().hex[:8]
                    current_session = Session(sid)
                    current_session.model = pending_model
                    current_session.effort = pending_effort
                    current_session.runtime = _runtime_for_model(pending_model)
                    current_session.transcript_runtime = current_session.runtime
                    sessions[sid] = current_session
                    _bind_frontend_ws(ws, sid)
                    save_session_meta(current_session)
                    await ws.send_json(
                        {"event": "session:created", "sessionId": sid}
                    )
                _set_dashboard_session(current_session)

                # Voice call mode
                call_mode = data.get("call_mode", False)
                if call_mode:
                    current_session._in_call = True
                    # 每轮新消息 = 新代次，旧 TTS 事件不再送达
                    current_session._call_generation_id = uuid.uuid4().hex[:8]
                elif current_session._in_call:
                    # 防卡死：非通话消息到达但 _in_call 还是 True
                    # → 通话已异常结束，清掉残留状态
                    current_session._in_call = False
                    current_session._call_injected = False
                    current_session._call_ended_notify = True
                    current_session._call_pending_voice.clear()
                    current_session._call_unsent_text = ""
                    current_session._call_sfx = None
                    current_session._call_binaural = False
                    current_session._call_spatial_tag = ""
                    log.warning(f"Auto-cleared stale _in_call for session {current_session.id}")

                # Save user message & update last_active immediately
                _bind_runtime_scheduler(current_session, real_user=True)
                _maybe_start_devin_bedtime_window(
                    current_session, message, time_mod.time()
                )
                msg_source = "voice_call" if call_mode else None
                user_msg_idx = append_message(current_session.id, "user", message, source=msg_source)
                current_session.last_active = datetime.now(SGT)
                save_session_meta(current_session)
                sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
                await ws.send_json({
                    "event": "session:list",
                    "sessions": [s.to_dict() for s in sorted_sessions],
                })
                await _broadcast_session_history(current_session, exclude=ws)

                # Snap: save images to temp files for CC to Read
                snap_paths = []
                content_blocks = data.get("content")
                if content_blocks and current_session.model != THUNDER_MODEL_ROUTE:
                    snap_paths = save_snap(content_blocks)

                # Auto-inject current time (UTC+8) + day-of-week + per-session
                # house number (#N = position in THIS gateway session's history;
                # forged CC context replays older sessions but never occupies a
                # number).  Day abbreviation uses a fixed English lookup so it
                # doesn't depend on the server's locale.
                _now = datetime.now(SGT)
                now_str = f"{_now.strftime('%Y-%m-%d')} {_DAY_ABBR[_now.weekday()]} {_now.strftime('%H:%M')}"
                current_house = user_msg_idx + 1
                time_tag = f"[{now_str} UTC+8 #{current_house}]"
                cli_message = time_tag + "\n" + message

                # The first Jeoi message after each completed 40-message block
                # asks the same agent to write that block's diary in-band.  The
                # visible user message remains untouched in chat_history.
                diary_prompt = ""
                diary_due = None
                if (current_session.model != THUNDER_MODEL_ROUTE
                        and current_session.runtime != ANTIGRAVITY_RUNTIME):
                    diary_due = _find_due_diary_range(
                        current_session.id, current_house,
                        retry_missing=current_session.runtime not in (
                            DEVIN_RUNTIME, OPENROUTER_RUNTIME
                        ))
                if diary_due and not call_mode:
                    diary_prompt = _build_diary_checkpoint_prompt(
                        *diary_due,
                        devin=current_session.runtime == DEVIN_RUNTIME,
                    )
                    log.info(f"Diary checkpoint injected: {current_session.id} "
                             f"#{diary_due[0]}-#{diary_due[1]} on #{current_house}")

                # Voice call: init call state (default elevenlabs, no system prompt)
                if call_mode and not current_session._call_injected:
                    current_session._call_stop.clear()
                    current_session._call_generation_id = uuid.uuid4().hex[:8]
                    current_session._call_tts_backend = "elevenlabs"
                    await ws.send_json({
                        "event": "call:config",
                        "backend": "elevenlabs",
                        "binaural": current_session._call_binaural,
                        "spatial_tag": current_session._call_spatial_tag,
                    })
                    cli_message = (
                        "[voice-call] Jeoi拨通了语音通话。"
                        "\n⚠️ 通话模式：直接输出文本即可，前端会自动将文本转为语音播放。"
                        "不要调用 erik_speak 工具——MCP 调用延迟太高会导致通话卡住。"
                        "说话风格简短、口语化、自然，像打电话一样。"
                        "\n\n" + cli_message
                    )
                    current_session._call_injected = True
                    log.info(f"Voice call started for session {current_session.id}, tts=elevenlabs")
                # 通话连续性：上一轮播放失败时注入提示
                if call_mode and current_session._call_playback_error:
                    playback_hint = f"[call_playback] Jeoi上一轮没听完你说的话，你说到\"{current_session._call_last_heard}\"时播放中断了。接着说，不要重复已经听到的部分。"
                    cli_message = playback_hint + "\n" + cli_message
                    current_session._call_playback_error = ""
                    log.info("Injected call_playback continuity hint")
                if current_session._call_ended_notify:
                    cli_message = "[call-ended] Jeoi刚才挂断了通话，现在是正常聊天模式。\n\n" + cli_message
                    current_session._call_ended_notify = False
                    log.info("Injected call-ended notification")
                memory_on = data.get("memory_enabled", False)
                if not current_session.first_msg_seen:
                    # First message in session: diary+summary only if clip is on
                    current_session.first_msg_seen = True
                    save_session_meta(current_session)
                    if memory_on:
                        injection = await build_injection(current_session.runtime)
                        if injection:
                            cli_message = injection + "\n\n" + time_tag + "\n" + message
                            log.info(f"Injected context for new session {current_session.id}")
                elif memory_on:
                    # Subsequent messages + clip on: pinned entries take
                    # priority over fuzzy search; each entry injects at most
                    # once per session (already in context after that)
                    pinned_hits = match_pinned_entries(message)
                    new_hits = [e for e in pinned_hits
                                if e["name"] not in current_session.pinned_injected]
                    if new_hits:
                        mem_injection = await fetch_pinned_injection(new_hits)
                        if mem_injection:
                            current_session.pinned_injected |= {e["name"] for e in new_hits}
                            names = ", ".join(e["name"] for e in new_hits)
                            log.info(f"Injected pinned entries ({names}) for session {current_session.id}")
                    elif pinned_hits:
                        mem_injection = ""
                    else:
                        mem_injection = await search_memory_for_injection(message)
                        if mem_injection:
                            log.info(f"Injected memory for session {current_session.id}")
                    if mem_injection:
                        cli_message = mem_injection + "\n\n" + time_tag + "\n" + message

                if diary_prompt:
                    cli_message = diary_prompt + "\n\n" + cli_message

                # Sticker reactions injection (one-shot, then cleared).
                # Each entry carries a short excerpt of the reacted message —
                # the house number alone is useless to CC when the message
                # predates what survived the last forge.
                if current_session.pending_jeoi_reactions:
                    _hist_msgs = load_history(current_session.id).get("messages", [])
                    parts = []
                    for r in current_session.pending_jeoi_reactions:
                        _ri = r["msgIndex"]
                        excerpt = ""
                        if 0 <= _ri < len(_hist_msgs):
                            _c = (_hist_msgs[_ri].get("content") or "").strip().replace("\n", " ")
                            if not _c and _hist_msgs[_ri].get("voice"):
                                _c = "🎤" + _hist_msgs[_ri]["voice"].get("text", "")
                            if len(_c) > 24:
                                _c = _c[:24] + "…"
                            if _c:
                                excerpt = f"「{_c}」"
                        parts.append(
                            f"#{_ri + 1}{excerpt}←{r['emoji']}"
                        )
                    sticker_line = "[stickers: " + ", ".join(parts) + "]"
                    cli_message = sticker_line + "\n" + cli_message
                    log.info(f"Injected stickers: {sticker_line}")
                    current_session.pending_jeoi_reactions = []

                # Snap: prepend image instruction
                if snap_paths:
                    if len(snap_paths) == 1:
                        snap_instruction = (
                            f"[snap] Jeoi发了一张图片，保存在 {snap_paths[0]}，"
                            f"请用Read工具查看后自然地回复。"
                            f"这是阅后即焚的——看完就删，你的回复就是对这张图的全部记忆。"
                        )
                    else:
                        paths_str = "、".join(snap_paths)
                        snap_instruction = (
                            f"[snap] Jeoi发了{len(snap_paths)}张图片，保存在 {paths_str}，"
                            f"请用Read工具并行查看所有图片后自然地回复。"
                            f"这是阅后即焚的——看完就删，你的回复就是对这些图的全部记忆。"
                        )
                    cli_message = snap_instruction + "\n\n" + cli_message
                    log.info(f"Snap: saved {len(snap_paths)} image(s) to {snap_paths}")

                # Update global pebbling state (follow active chat, keep history count)
                _last_msg_source = "frontend"
                peb_state["t_cache"] = time_mod.time()
                peb_state["t_jeoi"] = time_mod.time()
                peb_state["patrol_checks_done"] = []
                peb_state["pebbling_history"] = []
                peb_state["pebbling_session_id"] = current_session.id
                peb_state["backend_runtime"] = current_session.runtime
                peb_state["backend_session_id"] = _session_backend_id(
                    current_session
                )
                save_peb_state()

                # Desire engine: classify + pulse + inject intent
                # 通话中不注入 desire（避免打断通话节奏）
                _desire_key = None
                _msg_is_libido = False
                if DESIRE_ENABLED and desire_st and not call_mode:
                    _api_passive_desire = _api_desire_is_passive(current_session)
                    _msg_tags = dc.classify(message)
                    _msg_is_libido = any(
                        tag.get("drive") == "libido" for tag in _msg_tags
                    )
                    try:
                        inj, _desire_key = dg.classify_and_pulse(desire_st, message)
                        if _api_passive_desire:
                            # State physics and message pulses already ran, but
                            # no Desire text may enter a paid API request.
                            inj = ""
                            _desire_key = None
                            _silent_result = dg.consume_api_passive_intent(
                                desire_st, source="API被动对话"
                            )
                            if _silent_result:
                                log.info(
                                    "API passive conversation Desire blocked: "
                                    "%s attempt=%s reset=%s",
                                    _silent_result.get("drive"),
                                    _silent_result.get("blocked_attempt"),
                                    bool(_silent_result.get("reset")),
                                )
                        elif not inj and desire_st.intent:
                            _passive_dk = desire_st.intent.get("drive_key")
                            if _passive_dk == "libido" and not _msg_is_libido:
                                log.info(f"Libido passive inject suppressed (non-sexual, drift continues)")
                            else:
                                inj = dg.build_desire_injection(desire_st, is_conversation=True)
                                _desire_key = _passive_dk
                                log.info(f"Desire passive inject: {_desire_key}")
                        if inj:
                            cli_message = inj + chr(10)*2 + cli_message
                            log.info(f"Desire injected: {_desire_key}")
                    except Exception as e:
                        log.warning(f"Desire engine error: {e}")

                try:
                    _chat_succeeded = await run_agent_chat(
                        cli_message, current_session, ws,
                        diary_range=diary_due if diary_prompt else None,
                        attachments=content_blocks,
                    )
                finally:
                    cleanup_snap(snap_paths)
                if _chat_succeeded and _desire_key:
                    if _desire_key == "libido" and not _msg_is_libido:
                        log.info("Libido not satisfied (non-sexual msg, drift continues)")
                    else:
                        dg.satisfy_after_response(
                            desire_st, _desire_key, source="对话"
                        )
                        log.info(f"Desire satisfied after reply: {_desire_key}")

            elif event == "config:model":
                model = data.get("model", "")
                if model:
                    previous_model = current_session.model if current_session else ""
                    target_runtime = _runtime_for_model(model)
                    if (current_session and session_route_change_locked(
                            current_session.runtime,
                            target_runtime,
                            backend_bound=_session_has_backend(current_session),
                            turn_count=current_session.turn_count)):
                        await ws.send_json({
                            "event": "config:locked",
                            "message": "该 Session 已绑定后端；请新建 Session 或 Forge 后再切换渠道",
                            "model": current_session.model,
                            "effort": current_session.effort,
                        })
                        continue
                    pending_model = model
                    if current_session:
                        if is_4o(previous_model) != is_4o(model):
                            # A snapshot belongs to one model's cache. Never
                            # send an old Opus heartbeat after selecting 4o.
                            _api_keepalive_snapshots.pop((current_session.id, False), None)
                            _api_keepalive_snapshots.pop((current_session.id, True), None)
                            state = _api_scheduler_state()
                            if state.get("gateway_session_id") == current_session.id:
                                state["keepalive_revision"] += 1
                                state["last_api_request_at"] = 0.0
                                save_peb_state()
                        current_session.model = model
                        current_session.runtime = target_runtime
                        if (current_session.turn_count == 0
                                and not _session_has_backend(current_session)):
                            current_session.transcript_runtime = current_session.runtime
                        # Explicit switch — opens the Route Guard grace window
                        current_session.model_set_at = time_mod.time()
                        current_session._drift_count = 0
                        save_session_meta(current_session)
                        _set_dashboard_session(current_session)
                    _save_last_model(model)
                    # A channel change is applied on the next message by a
                    # profile restart + absolute transcript resume.  Only a
                    # model change inside the already-running profile is safe
                    # to send as /model.
                    owns_tmux = bool(
                        current_session
                        and current_session.cc_session_id
                        and current_session.cc_session_id == _tmux_cc_id
                    )
                    if (await tmux_is_running() and owns_tmux
                            and current_session.runtime == _active_runtime
                            and THUNDER_MODEL_ROUTE not in (previous_model, model)):
                        async with _tmux_send_lock:
                            if is_4o(previous_model) != is_4o(model):
                                await restart_cc_for_session(current_session, ws)
                            else:
                                await tmux_switch_model(model)
                    log.info(f"Model → {model} (runtime={_runtime_for_model(model)})")

            elif event == "config:effort":
                effort = data.get("effort", "")
                if effort:
                    if (current_session and current_session.turn_count > 0
                            and current_session.runtime == OPENROUTER_RUNTIME):
                        await ws.send_json({
                            "event": "config:locked",
                            "message": "API Session 已开始；thinking / effort 到下一个 Session 边界再切换",
                            "model": current_session.model,
                            "effort": current_session.effort,
                        })
                        continue
                    pending_effort = effort
                    if current_session:
                        current_session.effort = effort
                        save_session_meta(current_session)
                        if (current_session.runtime == DEVIN_RUNTIME
                                and current_session.devin_session_id):
                            try:
                                await _get_devin_client().set_effort(
                                    current_session.devin_session_id,
                                    effort,
                                    {"configOptions":
                                     current_session.devin_config_options},
                                )
                            except Exception as exc:
                                log.warning("Devin effort switch failed: %s", exc)
                        if (current_session.runtime == ANTIGRAVITY_RUNTIME
                                and current_session.antigravity_session_id):
                            try:
                                await _get_antigravity_client().set_effort(
                                    current_session.antigravity_session_id,
                                    effort,
                                    {"configOptions":
                                     current_session.antigravity_config_options},
                                )
                            except Exception as exc:
                                log.warning("Antigravity effort switch failed: %s", exc)
                        owns_tmux = bool(
                            current_session.cc_session_id
                            and current_session.cc_session_id == _tmux_cc_id
                        )
                        if (await tmux_is_running() and owns_tmux
                                and current_session.runtime == OPENROUTER_RUNTIME
                                and _active_runtime == OPENROUTER_RUNTIME):
                            async with _tmux_send_lock:
                                await tmux_switch_effort(effort)
                    log.info(f"Effort → {effort}")

            elif event == "chat:respond":
                pass

            elif event == "reaction:set":
                if current_session:
                    msg_idx = data.get("msgIndex")
                    emoji = data.get("emoji")  # str or null
                    if msg_idx is not None:
                        ok = set_reaction(current_session.id, msg_idx, "jeoi", emoji)
                        if ok:
                            # Update pending list for injection
                            current_session.pending_jeoi_reactions = [
                                r for r in current_session.pending_jeoi_reactions
                                if r["msgIndex"] != msg_idx
                            ]
                            if emoji:
                                current_session.pending_jeoi_reactions.append(
                                    {"msgIndex": msg_idx, "emoji": emoji}
                                )
                            await ws.send_json({
                                "event": "reaction:saved",
                                "msgIndex": msg_idx, "emoji": emoji, "from": "jeoi",
                            })
                            log.info(f"Reaction: jeoi {'set ' + emoji if emoji else 'removed'} on #{msg_idx + 1}")

            elif event == "chat:stop":
                # Legacy path, kept for cached old frontends. Useless by
                # construction: this loop is blocked in run_claude during a
                # turn, so the event is only read after the reply finished.
                # The real stop is POST /api/chat-stop.
                if current_session:
                    log.info(f"chat:stop via WS (legacy, turn already over) "
                             f"for session {current_session.id}")


            elif event == "mcp:list":
                try:
                    await ws.send_json({"event": "mcp:list", "servers": _mcp_server_list()})
                except Exception as e:
                    log.exception(f"mcp:list error: {e}")
                    await ws.send_json({"event": "mcp:error", "message": str(e)})

            elif event == "mcp:toggle":
                try:
                    mcp_name = data.get("name", "")
                    mcp_enabled = data.get("enabled", True)
                    if not mcp_name:
                        await ws.send_json({"event": "mcp:error", "message": "name required"})
                        continue
                    settings = read_claude_settings()
                    perms = settings.setdefault("permissions", {}).setdefault("allow", [])
                    pattern = f"mcp__{mcp_name}"
                    if mcp_enabled:
                        if pattern not in perms:
                            perms.append(pattern)
                    else:
                        perms[:] = [p for p in perms if not p.startswith(pattern)]
                    write_claude_settings(settings)
                    log.info(f"MCP {'enabled' if mcp_enabled else 'disabled'}: {mcp_name}")
                    await ws.send_json({"event": "mcp:toggled", "name": mcp_name, "enabled": mcp_enabled})
                except Exception as e:
                    log.exception(f"mcp:toggle error: {e}")
                    await ws.send_json({"event": "mcp:error", "message": str(e)})

            elif event == "mcp:add":
                try:
                    mcp_name = data.get("name", "")
                    mcp_url = data.get("url", "")
                    if not mcp_name or not mcp_url:
                        await ws.send_json({"event": "mcp:error", "message": "name and url required"})
                        continue
                    settings = read_claude_settings()
                    settings.setdefault("mcpServers", {})[mcp_name] = normalize_claude_mcp_server({"url": mcp_url})
                    perms = settings.setdefault("permissions", {}).setdefault("allow", [])
                    pattern = f"mcp__{mcp_name}"
                    if pattern not in perms:
                        perms.append(pattern)
                    write_claude_settings(settings)
                    log.info("MCP added: %s", mcp_name)
                    await ws.send_json({"event": "mcp:list", "servers": _mcp_server_list()})
                except Exception as e:
                    log.exception(f"mcp:add error: {e}")
                    await ws.send_json({"event": "mcp:error", "message": str(e)})

            elif event == "mcp:remove":
                try:
                    mcp_name = data.get("name", "")
                    if not mcp_name:
                        await ws.send_json({"event": "mcp:error", "message": "name required"})
                        continue
                    settings = read_claude_settings()
                    settings.get("mcpServers", {}).pop(mcp_name, None)
                    perms = settings.get("permissions", {}).get("allow", [])
                    perms[:] = [p for p in perms if not p.startswith(f"mcp__{mcp_name}")]
                    write_claude_settings(settings)
                    log.info(f"MCP removed: {mcp_name}")
                    await ws.send_json({"event": "mcp:list", "servers": _mcp_server_list()})
                except Exception as e:
                    log.exception(f"mcp:remove error: {e}")
                    await ws.send_json({"event": "mcp:error", "message": str(e)})

            elif event == "mcp:test":
                mcp_name = data.get("name", "")
                await _mcp_test_connection(mcp_name, ws)

            elif event == "desire:state":
                try:
                    snap = dg.snapshot(desire_st)
                    snap["proactive"] = bool(peb_state.get("desire_proactive"))
                    snap["api_silent"] = _api_desire_is_passive(current_session)
                    await ws.send_json({"event": "desire:state", **snap})
                except Exception as e:
                    log.warning(f"Desire state error: {e}")

            elif event == "desire:proactive":
                enabled = data.get("enabled", False)
                peb_state["desire_proactive"] = enabled
                save_peb_state()
                log.info(f"Desire proactive {'enabled' if enabled else 'disabled'}")
                await ws.send_json({"event": "desire:proactive:status", "enabled": enabled})

            elif event == "curiosity:list":
                seeds = dg.load_curiosity_pool() if DESIRE_ENABLED else []
                await ws.send_json({"event": "curiosity:list", "seeds": seeds})

            elif event == "curiosity:delete":
                seed_id = data.get("id", "")
                if DESIRE_ENABLED and seed_id:
                    ok = dg.delete_curiosity_seed(seed_id)
                    log.info(f"Curiosity seed {'deleted' if ok else 'not found'}: {seed_id}")
                seeds = dg.load_curiosity_pool() if DESIRE_ENABLED else []
                await ws.send_json({"event": "curiosity:list", "seeds": seeds})

            # ── Context management ──


            elif event == "cli:status":
                try:
                    status = tmux_get_status()
                    status["tmux_busy"] = _tmux_send_lock.locked()
                    if current_session:
                        status["session_id"] = current_session.id
                        status["model"] = current_session.model
                    await ws.send_json({"event": "cli:status", **status})
                except Exception as e:
                    await ws.send_json({"event": "cli:error", "message": str(e)})

            elif event == "cli:reconnect":
                try:
                    model = current_session.model if current_session else _load_last_model()
                    effort = current_session.effort if current_session else "medium"
                    await tmux_stop()
                    await tmux_start(model=model, effort=effort)
                    await ws.send_json({"event": "system:error",
                                        "message": "tmux restarting..."})
                    status = tmux_get_status()
                    status["tmux_busy"] = _tmux_send_lock.locked()
                    await ws.send_json({"event": "cli:status", **status})
                    log.info("tmux restarted via frontend")
                except Exception as e:
                    log.exception(f"cli:reconnect error: {e}")
                    await ws.send_json({"event": "cli:error", "message": str(e)})

            elif event == "context:generate":
                if current_session:
                    if current_session.runtime == OPENROUTER_RUNTIME:
                        await ws.send_json({
                            "event": "context:error",
                            "message": "API 长窗不做 Session 内摘要；到边界会写总日记并 Forge 15k",
                        })
                        continue
                    await ws.send_json({"event": "context:generating"})
                    try:
                        items = await generate_context_summary(current_session.id)
                        await ws.send_json({
                            "event": "context:generated",
                            "items": items,
                            "count": len(items),
                        })
                    except Exception as e:
                        log.exception(f"Context generation error: {e}")
                        await ws.send_json({"event": "context:error", "message": str(e)})
                else:
                    await ws.send_json({"event": "context:error", "message": "无活跃会话"})

            elif event == "context:list":
                store = load_context_store()
                await ws.send_json({
                    "event": "context:list",
                    "items": store.get("items", []),
                })

            elif event == "context:delete":
                ctx_id = data.get("id", "")
                store = load_context_store()
                store["items"] = [i for i in store["items"] if i.get("id") != ctx_id]
                save_context_store(store)
                await ws.send_json({"event": "context:list", "items": store["items"]})

            elif event == "context:edit":
                ctx_id = data.get("id", "")
                new_content = data.get("content", "")
                store = load_context_store()
                for item in store["items"]:
                    if item.get("id") == ctx_id:
                        item["content"] = new_content
                        break
                save_context_store(store)
                await ws.send_json({"event": "context:edit:ok", "id": ctx_id})

            # ── Events (挂载事件) ──

            elif event == "event:list":
                store = load_event_store()
                summary = []
                for slug, evt in store.get("events", {}).items():
                    summary.append({
                        "slug": slug,
                        "name": evt["name"],
                        "count": len(evt.get("entries", [])),
                        "updated_at": evt.get("updated_at", evt.get("created_at", "")),
                    })
                summary.sort(key=lambda x: x["updated_at"], reverse=True)
                await ws.send_json({"event": "event:list", "events": summary})

            elif event == "event:get":
                slug = data.get("slug", "")
                store = load_event_store()
                evt = store.get("events", {}).get(slug)
                if not evt:
                    await ws.send_json({"event": "event:error", "message": f"事件 {slug} 不存在"})
                else:
                    await ws.send_json({
                        "event": "event:get",
                        "slug": slug,
                        "name": evt["name"],
                        "entries": evt.get("entries", []),
                    })

            elif event == "event:create":
                name = (data.get("name") or "").strip()
                if not name:
                    await ws.send_json({"event": "event:error", "message": "需要事件名称"})
                else:
                    import re as _re
                    store = load_event_store()
                    slug = _re.sub(r'[^\w一-鿿-]', '_', name).strip('_')[:40] or f"evt_{int(time_mod.time())}"
                    if slug in store.get("events", {}):
                        await ws.send_json({"event": "event:error", "message": f"事件「{name}」已存在"})
                    else:
                        now = _utc8_now()
                        store.setdefault("events", {})[slug] = {
                            "name": name, "created_at": now, "updated_at": now, "entries": [],
                        }
                        save_event_store(store)
                        await ws.send_json({"event": "event:created", "slug": slug, "name": name})

            elif event == "event:rename":
                slug = data.get("slug", "")
                new_name = (data.get("name") or "").strip()
                store = load_event_store()
                evt = store.get("events", {}).get(slug)
                if not evt:
                    await ws.send_json({"event": "event:error", "message": f"事件 {slug} 不存在"})
                elif not new_name:
                    await ws.send_json({"event": "event:error", "message": "名称不能为空"})
                else:
                    evt["name"] = new_name
                    save_event_store(store)
                    await ws.send_json({"event": "event:renamed", "slug": slug, "name": new_name})

            elif event == "event:delete":
                slug = data.get("slug", "")
                store = load_event_store()
                if slug in store.get("events", {}):
                    del store["events"][slug]
                    save_event_store(store)
                await ws.send_json({"event": "event:deleted", "slug": slug})

            elif event == "event:post":
                slug = data.get("slug", "")
                content = (data.get("content") or "").strip()
                store = load_event_store()
                evt = store.get("events", {}).get(slug)
                if not evt:
                    await ws.send_json({"event": "event:error", "message": f"事件 {slug} 不存在"})
                elif not content:
                    await ws.send_json({"event": "event:error", "message": "内容不能为空"})
                else:
                    now = _utc8_now()
                    entry_id = f"e_{int(time_mod.time())}"
                    evt.setdefault("entries", []).append({
                        "id": entry_id, "content": content, "ts": now, "updated_at": None,
                    })
                    evt["updated_at"] = now
                    save_event_store(store)
                    await ws.send_json({
                        "event": "event:posted", "slug": slug, "entry_id": entry_id,
                    })

            elif event == "event:edit_entry":
                slug = data.get("slug", "")
                entry_id = data.get("entry_id", "")
                content = (data.get("content") or "").strip()
                store = load_event_store()
                evt = store.get("events", {}).get(slug)
                if evt:
                    for ent in evt.get("entries", []):
                        if ent["id"] == entry_id:
                            ent["content"] = content
                            ent["updated_at"] = _utc8_now()
                            evt["updated_at"] = ent["updated_at"]
                            break
                    save_event_store(store)
                await ws.send_json({"event": "event:edit_entry:ok", "slug": slug, "entry_id": entry_id})

            elif event == "event:rm_entry":
                slug = data.get("slug", "")
                entry_id = data.get("entry_id", "")
                store = load_event_store()
                evt = store.get("events", {}).get(slug)
                if evt:
                    evt["entries"] = [e for e in evt.get("entries", []) if e["id"] != entry_id]
                    evt["updated_at"] = _utc8_now()
                    save_event_store(store)
                await ws.send_json({"event": "event:entry_removed", "slug": slug, "entry_id": entry_id})

            # ── Keepalive ──

            elif event in (
                "devin:keepalive_toggle", "devin:keepalive_status",
                "openrouter:keepalive_toggle", "openrouter:keepalive_status",
            ):
                await _handle_keepalive_control(
                    ws, current_session, event, data, _runtime_for_model(pending_model)
                )

            elif event in ("keepalive:toggle", "pebbling:toggle"):
                enabled = data.get("enabled", False)
                peb_state["enabled"] = enabled
                if enabled:
                    peb_state["patrol_checks_done"] = []
                    peb_state["pebbling_history"] = []
                    sid = data.get("sessionId") or (current_session.id if current_session else None)
                    if sid:
                        target_session = sessions.get(sid)
                        if target_session:
                            _bind_background_session(target_session)
                save_peb_state()
                log.info(f"Pebbling {'enabled' if enabled else 'disabled'} → session={peb_state.get('pebbling_session_id')}")
                await ws.send_json({"event": "pebbling:status", "enabled": enabled, "session_id": peb_state.get("pebbling_session_id")})

            elif event == "pomodoro:toggle":
                enabled = data.get("enabled", False)
                if enabled:
                    sid = data.get("sessionId") or (current_session.id if current_session else None)
                    pomo_state["active"] = True
                    pomo_state["session_id"] = sid
                    pomo_state["started_at"] = time_mod.time()
                    pomo_state["notified_40"] = False
                    pomo_state["notified_60"] = False
                    save_pomo_state()
                    log.info(f"Pomodoro started → session={sid}")
                    await ws.send_json({
                        "event": "pomodoro:status",
                        "active": True, "phase": "work",
                        "started_at": pomo_state["started_at"],
                    })
                else:
                    pomo_state["active"] = False
                    save_pomo_state()
                    log.info("Pomodoro manually stopped")
                    await ws.send_json({
                        "event": "pomodoro:status",
                        "active": False, "phase": "stopped",
                    })

            elif event == "call:accept":
                call_sid = data.get("sessionId") or (current_session.id if current_session else None)
                call_session = sessions.get(call_sid) if call_sid else current_session
                if call_session:
                    current_session = call_session
                    _bind_frontend_ws(ws, call_session.id)
                    _set_dashboard_session(call_session)
                    _bind_runtime_scheduler(call_session, real_user=True)
                    call_session._in_call = True
                    call_session._call_stop.clear()
                    call_session._call_generation_id = uuid.uuid4().hex[:8]
                    call_session._call_injected = True
                    call_session._call_tts_backend = "elevenlabs"
                    log.info(f"Incoming call accepted: session={call_sid}, tts=elevenlabs")
                    await ws.send_json({
                        "event": "call:config",
                        "backend": "elevenlabs",
                        "binaural": call_session._call_binaural,
                        "spatial_tag": call_session._call_spatial_tag,
                    })
                    _now = datetime.now(SGT)
                    now_str = f"{_now.strftime('%Y-%m-%d')} {_DAY_ABBR[_now.weekday()]} {_now.strftime('%H:%M')}"
                    _accept_idx = append_message(call_session.id, "user", "（接听来电）", source="voice_call")
                    cli_message = f"[voice-call] Jeoi接听了你的来电。\n\n[{now_str} UTC+8 #{_accept_idx + 1}]\n（Jeoi接听了来电）"
                    await run_agent_chat(cli_message, call_session, ws)

            elif event == "call:reject":
                call_sid = data.get("sessionId") or (current_session.id if current_session else None)
                call_session = sessions.get(call_sid) if call_sid else current_session
                reason = data.get("reason", "rejected")
                if call_session:
                    log.info(f"Incoming call {reason}: session={call_sid}")
                    _now = datetime.now(SGT)
                    now_str = f"{_now.strftime('%Y-%m-%d')} {_DAY_ABBR[_now.weekday()]} {_now.strftime('%H:%M')}"
                    label = "超时未接听" if reason == "timeout" else "拒绝了来电"
                    notify = f"[{now_str} UTC+8]\n[system] Jeoi{label}。"
                    text, _, _ = await run_background_oneshot(
                        notify, call_session, max_turns=1, job="call_reject"
                    )
                    if text:
                        action, content = parse_action(text)
                        if action != "none" and content:
                            await push_pebbling_msg("call_reject", content, call_session)

            elif event == "call:heard":
                # 记录播放进度，用于连续性提示
                heard_sid = data.get("sessionId") or (current_session.id if current_session else None)
                heard_session = sessions.get(heard_sid) if heard_sid else current_session
                if heard_session:
                    status = data.get("status", "completed")
                    heard_text = data.get("text", "")
                    if status == "completed":
                        heard_session._call_last_heard = heard_text
                        # 从 pending 里移除已确认播放的
                        heard_session._call_pending_voice = [
                            v for v in heard_session._call_pending_voice
                            if v.get("text") != heard_text
                        ]
                    elif status == "error":
                        heard_session._call_playback_error = heard_text
                        log.info(f"Call playback error: {heard_text[:30]}")

            elif event == "call:reconnect":
                # 断线重连：重发未确认的 voice 事件
                rc_sid = data.get("sessionId") or (current_session.id if current_session else None)
                rc_session = sessions.get(rc_sid) if rc_sid else current_session
                if rc_session:
                    rc_gen = data.get("generation_id", "")
                    resent = 0
                    for v in rc_session._call_pending_voice:
                        if not rc_gen or v.get("generation_id") == rc_gen:
                            await ws.send_json(v)
                            resent += 1
                    # 恢复 sfx 状态
                    if rc_session._call_sfx:
                        await ws.send_json({
                            "event": "call:sfx",
                            "action": "restore",
                            "sfx_state": rc_session._call_sfx,
                        })
                    if rc_session._call_binaural:
                        await ws.send_json({
                            "event": "call:binaural",
                            "enabled": True,
                            "tag": rc_session._call_spatial_tag,
                        })
                    log.info(f"Call reconnect: resent {resent} pending voice events for {rc_sid}")

            elif event == "call:tts_error":
                err_backend = data.get("backend", "?")
                err_msg = data.get("error", "unknown")
                err_text = data.get("text", "")
                log.warning(f"Call TTS error ({err_backend}): {err_msg} | text: {err_text}")
                # 通知 CC：前端 auto-TTS 失败
                if current_session and current_session._in_call:
                    note = f"[系统] 前端 auto-TTS 失败（{err_backend}）：{err_msg}"
                    append_message(current_session.id, "user", note, source="system")

            elif event == "call:end":
                call_sid = data.get("sessionId") or (current_session.id if current_session else None)
                call_session = sessions.get(call_sid) if call_sid else current_session
                if call_session:
                    call_session._in_call = False
                    call_session._call_injected = False
                    call_session._call_ended_notify = True
                    call_session._call_pending_voice.clear()
                    call_session._call_unsent_text = ""
                    call_session._call_sfx = None
                    call_session._call_binaural = False
                    call_session._call_spatial_tag = ""
                    call_dur = data.get("duration") or 0
                    if not isinstance(call_dur, (int, float)):
                        call_dur = 0
                    call_dur = int(call_dur)
                    call_utts = data.get("utterances", [])
                    dur_mm = call_dur // 60
                    dur_ss = call_dur % 60
                    dur_str = f"{dur_mm}:{dur_ss:02d}"
                    append_message(
                        call_session.id, "assistant",
                        f"📞 语音通话 · {dur_str}",
                        source="call_record",
                        call_record={"duration": call_dur, "utterances": call_utts},
                    )
                    call_session.preview = f"📞 通话 {dur_str}"
                    call_session.last_active = datetime.now(SGT)
                    save_session_meta(call_session)
                    log.info(f"Call record saved: {dur_str}, {len(call_utts)} utterances")
                    asyncio.create_task(_send_call_followup(call_session))

            else:
                log.info(f"Unhandled event: {event}")

    except WebSocketDisconnect:
        log.info("WS client disconnected (pebbling worker continues)")
        if not _cli_forge_in_progress:
            _user_msg_active = False
    except Exception as e:
        log.exception(f"WS error: {e}")
        if not _cli_forge_in_progress:
            _user_msg_active = False
    finally:
        _unregister_frontend_ws(ws)
        replacement = next(
            (client for client, _sid in reversed(list(_frontend_ws_sessions.values()))),
            None,
        )
        if active_ws is ws:
            active_ws = replacement
        if _active_frontend_ws is ws:
            _active_frontend_ws = replacement
        if active_ws is None:
            _ws_last_activity = 0.0


# ══════════════════════════════════════════════
#  AGENT BACKENDS
# ══════════════════════════════════════════════

async def run_agent_chat(message: str, session: Session, ws: WebSocket,
                         *, diary_range: tuple[int, int] | None = None,
                         attachments: list | None = None):
    global _user_msg_active
    if session.model == THUNDER_MODEL_ROUTE:
        if id(ws) not in _thunder_authorized_ws:
            _user_msg_active = False
            await ws.send_json({"event": "system:error", "message": "请先登录 Palace，再使用 GPU"})
            return False
        async with _thunder_turn_lock:
            try:
                if _thunder.status != "on":
                    await ws.send_json({"event": "system:status", "message": "正在恢复 Thunder GPU…"})
                    _thunder.status = "starting"
                    await _broadcast_thunder_status()
                await _prepare_thunder_session(session.id)
            except Exception as exc:
                _user_msg_active = False
                _thunder.status = "error"
                await _broadcast_thunder_status()
                log.warning("Thunder wake failed: %s", type(exc).__name__)
                note = str(exc) if isinstance(exc, RuntimeError) else "Thunder 启动失败，请检查服务配置"
                await ws.send_json({"event": "system:error", "message": note})
                return False
            await _broadcast_thunder_status()
            paths = []
            try:
                if attachments:
                    try:
                        paths = save_thunder_snaps(attachments)
                    except (ValueError, OSError) as exc:
                        _user_msg_active = False
                        log.warning("Omni attachment rejected: %s", type(exc).__name__)
                        await ws.send_json({"event": "system:error", "message":
                                            "图片无法读取，请重新上传 PNG、JPEG、GIF 或 WebP"})
                        return False
                if paths:
                    _thunder_read_paths.update(paths)
                    files = "\n".join(paths)
                    message = (
                        f"{_THUNDER_ATTACHMENT_PROMPT} Call Read with each exact "
                        "file_path below before replying. Use the image contents to answer.\n"
                        f"{files}\n\n{message}"
                    )
                return await run_claude(message, session, ws, diary_range=diary_range)
            finally:
                _thunder_read_paths.clear()
                cleanup_snap(paths)
    if session.runtime == DEVIN_RUNTIME:
        return await run_devin(message, session, ws)
    if session.runtime == ANTIGRAVITY_RUNTIME:
        return await run_antigravity(message, session, ws, attachments=attachments)
    async with _thunder_turn_lock:
        return await run_claude(message, session, ws, diary_range=diary_range)


async def run_antigravity(
    message: str, session: Session, ws: WebSocket,
    *, attachments: list | None = None,
):
    """Send one turn through Antigravity ACP and map its events to the existing UI."""
    global _user_msg_active
    _user_msg_active = True
    await _cancel_antigravity_background_for_user()
    session.reset_accumulator()
    client = _get_antigravity_client()
    target_model = _antigravity_model_id(session.model)
    latest_usage: dict = {}
    splitter = ThoughtStreamSplitter()

    async def _emit_split(thought_delta: str, text_delta: str):
        if thought_delta:
            session._current_thinking += thought_delta
            if not session._in_call:
                await ws.send_json({"event": "stream:thinking", "text": thought_delta})
        if text_delta:
            session._current_text += text_delta
            await ws.send_json({"event": "stream:text", "text": text_delta})

    async def on_update(update: dict):
        nonlocal latest_usage
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            text = _devin_chunk_text(update)
            if text:
                t_delta, b_delta = splitter.feed(text)
                await _emit_split(t_delta, b_delta)
        elif kind == "agent_thought_chunk":
            # Ignore Gemini's server-side English thought summary; Antigravity
            # channel streams first-person Chinese thoughts from <thought> tags.
            return
        elif kind == "tool_call":
            t_delta, b_delta = splitter.on_tool_call()
            await _emit_split(t_delta, b_delta)
            block = _devin_tool_block(update)
            session._current_tools.append(block)
            await ws.send_json({"event": "stream:block", "block": block})
        elif kind == "usage_update":
            latest_usage = extract_antigravity_usage(update)
            if latest_usage["context_used"]:
                session.antigravity_context_used = latest_usage["context_used"]
            if latest_usage["context_size"]:
                session.antigravity_context_window = latest_usage["context_size"]
        elif kind == "compaction_update":
            status = str(update.get("status") or update.get("state") or "")
            if status in ("completed", "complete", "end"):
                session.compaction_count += 1
                await ws.send_json({
                    "event": "system:compacted",
                    "compaction_count": session.compaction_count,
                })

    try:
        if not session.antigravity_session_id:
            await ws.send_json({
                "event": "system:status",
                "message": "Creating Antigravity session...",
            })
            await _create_antigravity_session(session, on_update)

        prompt_text = message
        used_forge_bundle = False
        if session.forge_context_path and not session.forge_context_injected:
            try:
                inherited = Path(session.forge_context_path).read_text(encoding="utf-8")
            except OSError as exc:
                raise AntigravityAcpError(f"Forge 恢复材料无法读取：{exc}") from exc
            prompt_text = inherited + "\n\n═══ 本轮 Jeoi 的新消息 ═══\n" + message
            used_forge_bundle = True

        try:
            result = await client.prompt(
                session.antigravity_session_id,
                prompt_text,
                on_update,
                attachments=attachments,
            )
        except AntigravityAcpError as exc:
            err_low = str(exc).casefold()
            if "session" not in err_low and "not found" not in err_low:
                raise
            client.forget(session.antigravity_session_id)
            splitter = ThoughtStreamSplitter()
            loaded = await client.load_session(
                session.antigravity_session_id,
                mcp_servers=[],
                model=target_model,
                system_prompt_append=ANTIGRAVITY_THOUGHT_SYSTEM_APPEND,
            )
            session.antigravity_config_options = _devin_config_options(loaded)
            session.antigravity_model_actual = (
                _devin_actual_model(loaded) or target_model
            )
            await client.ensure_turbo_mode(session.antigravity_session_id, loaded)
            await client.set_effort(
                session.antigravity_session_id, session.effort, loaded
            )
            result = await client.prompt(
                session.antigravity_session_id,
                prompt_text,
                on_update,
                attachments=attachments,
            )

        t_tail, b_tail = splitter.flush()
        await _emit_split(t_tail, b_tail)

        if result.stop_reason and result.stop_reason != "end_turn":
            log.warning(
                "Antigravity prompt stopped: session=%s reason=%s",
                session.antigravity_session_id, result.stop_reason,
            )
        if used_forge_bundle and result.stop_reason == "end_turn":
            session.forge_context_injected = True

        raw_usage = result.usage
        cached_read = antigravity_cache_read_tokens(raw_usage)
        if cached_read is None:
            cached_read = latest_usage.get("cached_input_tokens") or 0
        turn_usage = {
            "input_tokens": int(
                raw_usage.get("inputTokens")
                or raw_usage.get("input_tokens")
                or latest_usage.get("input_tokens")
                or 0
            ),
            "output_tokens": int(
                raw_usage.get("outputTokens")
                or raw_usage.get("output_tokens")
                or latest_usage.get("output_tokens")
                or 0
            ),
            "cache_read_input_tokens": int(cached_read or 0),
            "cache_creation_input_tokens": int(
                raw_usage.get("cachedWriteTokens")
                or latest_usage.get("cache_creation_input_tokens")
                or 0
            ),
        }
        if not session.antigravity_context_used:
            total_tok = int(raw_usage.get("totalTokens") or 0)
            if total_tok:
                session.antigravity_context_used = total_tok
        if any(turn_usage.values()):
            _accumulate_session_usage(session, turn_usage, 0.0)

        voice_messages = []
        if session._current_text:
            voice_pattern = re.compile(
                r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL
            )
            for match in voice_pattern.finditer(session._current_text):
                voice_messages.append({
                    "audio_url": match.group(1),
                    "duration": float(match.group(2)),
                    "text": match.group(3).replace("\n", " "),
                })
            session._current_text = voice_pattern.sub(
                "", session._current_text
            ).rstrip()

        erik_reactions = []
        if session._current_text:
            reaction_pattern = re.compile(r'<!--react:(.+?):([#^])(\d+)-->')
            for match in reaction_pattern.finditer(session._current_text):
                erik_reactions.append(
                    (match.group(2), int(match.group(3)), match.group(1))
                )
            session._current_text = reaction_pattern.sub(
                "", session._current_text
            ).rstrip()

        if session._current_text:
            _alarm_set_re = re.compile(r'<!--alarm:(.+?)\|(.+?)-->')
            _alarm_off_re = re.compile(r'<!--alarm-off-->')
            for match in _alarm_set_re.finditer(session._current_text):
                _new_alarm = add_alarm(match.group(1), match.group(2))
                if _new_alarm:
                    try:
                        await ws.send_json({"event": "alarm:set", "alarm": _new_alarm})
                    except Exception:
                        pass
            if _alarm_off_re.search(session._current_text):
                _cancelled = remove_latest_alarm()
                if _cancelled:
                    try:
                        await ws.send_json({"event": "alarm:cancelled", "alarm": _cancelled})
                    except Exception:
                        pass
            session._current_text = _HIDDEN_MARKER_RE.sub(
                "", session._current_text
            ).rstrip()

        completed = bool(
            session._current_text
            or session._current_thinking
            or voice_messages
        )
        reply_source = "voice_call" if session._in_call else None
        if session._current_text or session._current_thinking:
            usage_meta = _message_usage_meta(session, turn_usage, 0.0)
            append_message(
                session.id,
                "assistant",
                session._current_text,
                thinking=session._current_thinking,
                tools=session._current_tools or None,
                source=reply_source,
                **({"usage_meta": usage_meta} if usage_meta else {}),
            )
            for kind, number, emoji in erik_reactions:
                index = (
                    number - 1 if kind == "#"
                    else resolve_nth_user_from_tail(session.id, number)
                )
                if index is not None and set_reaction(
                    session.id, index, "erik", emoji
                ):
                    await ws.send_json({
                        "event": "reaction:erik",
                        "msgIndex": index,
                        "emoji": emoji,
                    })

        for voice in voice_messages:
            append_message(
                session.id, "assistant", "",
                voice=voice, source=reply_source,
            )
            await ws.send_json({"event": "voice", **voice})

        if completed:
            session.turn_count += 1
            session.boundary_due = session.turn_count >= SESSION_MAX_TURNS
            if session._current_text:
                session.preview = (
                    session._current_text.replace("\n", " ")[:30]
                    + ("..." if len(session._current_text) > 30 else "")
                )
            session.last_active = datetime.now(SGT)
        save_session_meta(session)

        sorted_sessions = sorted(
            sessions.values(), key=lambda item: item.last_active, reverse=True
        )
        await ws.send_json({
            "event": "session:list",
            "sessions": [item.to_dict() for item in sorted_sessions],
        })
        if completed:
            await _broadcast_session_history(session, exclude=ws)
        context_usage = {
            "input_tokens": session.antigravity_context_used,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        payload = _usage_ws_payload(
            session, turn_usage, 0.0, context_usage=context_usage
        )
        payload["event"] = "message:complete"
        await ws.send_json(payload)

        if session._current_text:
            preview = session._current_text.replace("\n", " ")[:100]
            await send_web_push("Erik", preview, url="/chat.html")
            if (wechat_gw and wechat_gw.enabled
                    and _last_msg_source == "wechat"):
                asyncio.create_task(wechat_gw.push_reply(session._current_text))

        _user_msg_active = False
        return completed
    except Exception as exc:
        _user_msg_active = False
        log.exception("run_antigravity error: %s", exc)
        if session._current_text or session._current_thinking:
            cleaned = _HIDDEN_MARKER_RE.sub(
                "", session._current_text
            ).rstrip()
            append_message(
                session.id, "assistant", cleaned,
                thinking=session._current_thinking,
                tools=session._current_tools or None,
            )
            await _broadcast_session_history(session, exclude=ws)
        try:
            await ws.send_json({
                "event": "system:error",
                "message": str(exc),
            })
        except Exception:
            pass
        return False


async def run_devin(message: str, session: Session, ws: WebSocket):
    """Send one turn through Devin ACP and map its events to the existing UI."""
    global _user_msg_active
    _user_msg_active = True
    await _cancel_devin_background_for_user()
    session.reset_accumulator()
    client = _get_devin_client()
    latest_usage: dict = {}
    starting_cost = session.devin_cumulative_cost

    async def on_update(update: dict):
        nonlocal latest_usage
        kind = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        )
        if kind == "agent_message_chunk":
            text = _devin_chunk_text(update)
            if text:
                session._current_text += text
                await ws.send_json({"event": "stream:text", "text": text})
        elif kind == "agent_thought_chunk":
            text = _devin_chunk_text(update)
            if text:
                session._current_thinking += text
                await ws.send_json({"event": "stream:thinking", "text": text})
        elif kind == "tool_call":
            block = _devin_tool_block(update)
            session._current_tools.append(block)
            await ws.send_json({"event": "stream:block", "block": block})
        elif kind == "usage_update":
            latest_usage = extract_devin_usage(update)
            if latest_usage["context_used"]:
                session.devin_context_used = latest_usage["context_used"]
            if latest_usage["context_size"]:
                session.devin_context_window = latest_usage["context_size"]
            if latest_usage["cost"] is not None:
                session.devin_cumulative_cost = latest_usage["cost"]
                session.devin_cost_currency = latest_usage["currency"]
        elif kind == "compaction_update":
            status = str(update.get("status") or update.get("state") or "")
            if status in ("completed", "complete", "end"):
                session.compaction_count += 1
                await ws.send_json({
                    "event": "system:compacted",
                    "compaction_count": session.compaction_count,
                })

    try:
        if not session.devin_session_id:
            await ws.send_json({
                "event": "system:status",
                "message": "Creating Devin session...",
            })
            await _create_devin_session(session, on_update)

        prompt_text = message
        used_forge_bundle = False
        if session.forge_context_path and not session.forge_context_injected:
            try:
                inherited = Path(session.forge_context_path).read_text(encoding="utf-8")
            except OSError as exc:
                raise DevinAcpError(f"Forge 恢复材料无法读取：{exc}") from exc
            prompt_text = inherited + "\n\n═══ 本轮 Jeoi 的新消息 ═══\n" + message
            used_forge_bundle = True
            log.info(
                "Devin Forge prepare: reason=first_message gateway_session=%s devin_session=%s "
                "bundle_bytes=%s bundle_sha256=%s previously_injected=%s",
                session.id, session.devin_session_id, len(inherited.encode("utf-8")),
                hashlib.sha256(inherited.encode("utf-8")).hexdigest(),
                session.forge_context_injected,
            )

        request_started_at = time_mod.time()
        try:
            result = await client.prompt(
                session.devin_session_id, prompt_text, on_update
            )
        except DevinAcpError as exc:
            # A gateway restart starts a fresh ACP process. The persisted
            # Devin id is still valid, but must be loaded into that process.
            if "session" not in str(exc).casefold():
                raise
            client.forget(session.devin_session_id)
            loaded = await client.load_session(
                session.devin_session_id,
                mcp_servers=_devin_mcp_servers(),
            )
            session.devin_config_options = _devin_config_options(loaded)
            session.devin_model_actual = (
                _devin_actual_model(loaded) or DEVIN_MODEL_ID
            )
            await client.set_effort(
                session.devin_session_id, session.effort, loaded
            )
            request_started_at = time_mod.time()
            result = await client.prompt(
                session.devin_session_id, prompt_text, on_update
            )

        if result.stop_reason and result.stop_reason != "end_turn":
            log.warning(
                "Devin prompt stopped: session=%s reason=%s",
                session.devin_session_id, result.stop_reason,
            )
        if used_forge_bundle and result.stop_reason == "end_turn":
            session.forge_context_injected = True
        if result.stop_reason == "end_turn":
            _record_devin_request_success(session, request_started_at)

        raw_usage = result.usage
        turn_usage = {
            "input_tokens": int(
                raw_usage.get("inputTokens")
                or raw_usage.get("input_tokens")
                or latest_usage.get("input_tokens")
                or 0
            ),
            "output_tokens": int(
                raw_usage.get("outputTokens")
                or raw_usage.get("output_tokens")
                or latest_usage.get("output_tokens")
                or 0
            ),
            "cache_read_input_tokens": int(
                raw_usage.get("cachedInputTokens")
                or raw_usage.get("cache_read_input_tokens")
                or latest_usage.get("cached_input_tokens")
                or 0
            ),
            "cache_creation_input_tokens": 0,
        }
        turn_cost = max(
            0.0, session.devin_cumulative_cost - starting_cost
        ) if latest_usage.get("cost") is not None else 0.0
        if any(turn_usage.values()) or turn_cost:
            _accumulate_session_usage(session, turn_usage, turn_cost)

        # Capture the hidden in-band diary before removing its marker from the
        # visible reply. Devin keeps its own context; unlike CC JSONL, there
        # is no editable transcript to compact here.
        if session._current_text:
            for match in _DIARY_SEGMENT_RE.finditer(session._current_text):
                _store_diary_segment(
                    session.id,
                    int(match.group(1)),
                    int(match.group(2)),
                    match.group(3),
                )
            session._current_text = _DIARY_SEGMENT_RE.sub(
                "", session._current_text
            ).rstrip()

        voice_messages = []
        if session._current_text:
            voice_pattern = re.compile(
                r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL
            )
            for match in voice_pattern.finditer(session._current_text):
                voice_messages.append({
                    "audio_url": match.group(1),
                    "duration": float(match.group(2)),
                    "text": match.group(3).replace("\n", " "),
                })
            session._current_text = voice_pattern.sub(
                "", session._current_text
            ).rstrip()

        erik_reactions = []
        if session._current_text:
            reaction_pattern = re.compile(r'<!--react:(.+?):([#^])(\d+)-->')
            for match in reaction_pattern.finditer(session._current_text):
                erik_reactions.append(
                    (match.group(2), int(match.group(3)), match.group(1))
                )
            session._current_text = reaction_pattern.sub(
                "", session._current_text
            ).rstrip()

        if session._current_text:
            _alarm_set_re = re.compile(r'<!--alarm:(.+?)\|(.+?)-->')
            _alarm_off_re = re.compile(r'<!--alarm-off-->')
            for match in _alarm_set_re.finditer(session._current_text):
                _new_alarm = add_alarm(match.group(1), match.group(2))
                if _new_alarm:
                    try:
                        await ws.send_json({"event": "alarm:set", "alarm": _new_alarm})
                    except Exception:
                        pass
            if _alarm_off_re.search(session._current_text):
                _cancelled = remove_latest_alarm()
                if _cancelled:
                    try:
                        await ws.send_json({"event": "alarm:cancelled", "alarm": _cancelled})
                    except Exception:
                        pass
            session._current_text = _HIDDEN_MARKER_RE.sub(
                "", session._current_text
            ).rstrip()

        completed = bool(
            session._current_text
            or session._current_thinking
            or voice_messages
        )
        reply_source = "voice_call" if session._in_call else None
        if session._current_text or session._current_thinking:
            usage_meta = _message_usage_meta(session, turn_usage, turn_cost)
            append_message(
                session.id,
                "assistant",
                session._current_text,
                thinking=session._current_thinking,
                tools=session._current_tools or None,
                source=reply_source,
                **({"usage_meta": usage_meta} if usage_meta else {}),
            )
            for kind, number, emoji in erik_reactions:
                index = (
                    number - 1 if kind == "#"
                    else resolve_nth_user_from_tail(session.id, number)
                )
                if index is not None and set_reaction(
                    session.id, index, "erik", emoji
                ):
                    await ws.send_json({
                        "event": "reaction:erik",
                        "msgIndex": index,
                        "emoji": emoji,
                    })

        for voice in voice_messages:
            append_message(
                session.id, "assistant", "",
                voice=voice, source=reply_source,
            )
            await ws.send_json({"event": "voice", **voice})

        if completed:
            session.turn_count += 1
            session.boundary_due = session.turn_count >= SESSION_MAX_TURNS
            if session._current_text:
                session.preview = (
                    session._current_text.replace("\n", " ")[:30]
                    + ("..." if len(session._current_text) > 30 else "")
                )
            session.last_active = datetime.now(SGT)
        save_session_meta(session)

        sorted_sessions = sorted(
            sessions.values(), key=lambda item: item.last_active, reverse=True
        )
        await ws.send_json({
            "event": "session:list",
            "sessions": [item.to_dict() for item in sorted_sessions],
        })
        if completed:
            await _broadcast_session_history(session, exclude=ws)
        context_usage = {
            "input_tokens": session.devin_context_used,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        payload = _usage_ws_payload(
            session, turn_usage, turn_cost, context_usage=context_usage
        )
        payload["event"] = "message:complete"
        await ws.send_json(payload)

        if session._current_text:
            preview = session._current_text.replace("\n", " ")[:100]
            await send_web_push("Erik", preview, url="/chat.html")
            if (wechat_gw and wechat_gw.enabled
                    and _last_msg_source == "wechat"):
                asyncio.create_task(wechat_gw.push_reply(session._current_text))

        _user_msg_active = False
        return completed
    except Exception as exc:
        _user_msg_active = False
        log.exception("run_devin error: %s", exc)
        if session._current_text or session._current_thinking:
            cleaned = _HIDDEN_MARKER_RE.sub(
                "", session._current_text
            ).rstrip()
            append_message(
                session.id, "assistant", cleaned,
                thinking=session._current_thinking,
                tools=session._current_tools or None,
            )
            await _broadcast_session_history(session, exclude=ws)
        try:
            await ws.send_json({
                "event": "system:error",
                "message": str(exc),
            })
        except Exception:
            pass
        return False


# ══════════════════════════════════════════════
#  CLAUDE CLI (via tmux)
# ══════════════════════════════════════════════

async def run_claude(message: str, session: Session, ws: WebSocket,
                     *, diary_range: tuple[int, int] | None = None):
    """Send message to CC CLI via tmux and stream reply via transcript."""
    global _user_msg_active
    _user_msg_active = True
    _set_api_request_context(session)
    session.reset_accumulator()
    tailer = TranscriptTailer(ws, session)

    if session.model == THUNDER_MODEL_ROUTE:
        session._thunder_thinking_send = tailer._ws

    try:
        need_restart = False
        target_runtime = getattr(session, "runtime", _runtime_for_model(session.model))
        if not await tmux_is_running():
            need_restart = True
        else:
            if (target_runtime == OPENROUTER_RUNTIME
                    and _thunder_profile_running != (session.model == THUNDER_MODEL_ROUTE)):
                need_restart = True
            if _active_runtime != target_runtime:
                need_restart = True
            # Ask the gateway's own record of what tmux is running — NOT the
            # freshest transcript mtime, which any forge/script write can fake.
            current_cc_id = _tmux_cc_id
            target_cc_id = session.cc_session_id
            if target_cc_id and target_cc_id not in ("channel", "tmux"):
                if current_cc_id != target_cc_id:
                    need_restart = True
            elif not target_cc_id and current_cc_id:
                need_restart = True

        if need_restart:
            await ws.send_json({"event": "system:status",
                                "message": "Switching session..."})
            await restart_cc_for_session(session, ws)

        tailer.start(anchor_text=message)
        async with _tmux_send_lock:
            await tmux_send_message(message)

        await tailer.wait_done(timeout=300)
        await asyncio.sleep(1)
        await tailer.stop()

        turn_usage, turn_cost, last_usage = _read_turn_usage(
            tailer._path, tailer._start_offset, since=tailer._started_at)
        turn_cost = _resolve_turn_cost(session, turn_usage, turn_cost)
        if any(turn_usage.values()):
            _accumulate_session_usage(session, turn_usage, turn_cost)
        # Always sync session ID to whatever transcript the tailer ended on
        # (handles context compression creating a new transcript mid-turn)
        # Never guess identity from the newest transcript mtime. A Forge or
        # maintenance script can create a newer file that tmux is not using.
        # The tailer proves a concrete response path; otherwise the tmux
        # ledger remains the only authoritative fallback.
        real_id = tailer._path.stem if tailer._path else _tmux_cc_id
        if real_id:
            _set_tmux_cc_id(real_id)
            session.transcript_runtime = _active_runtime
        if real_id and real_id != session.cc_session_id:
            log.info(f"CC session ID updated: {session.cc_session_id} -> {real_id}")
            session.cc_session_id = real_id
            save_session_meta(session)
        elif not session.cc_session_id or session.cc_session_id in ("channel", "tmux"):
            session.cc_session_id = real_id or "tmux"
            save_session_meta(session)
            log.info(f"CC session ID for {session.id}: {session.cc_session_id}")

        # Post-processing: diary checkpoint markers.  Store before stripping;
        # once persisted, the exact completed raw range may be compacted out of
        # CC while gateway chat_history (and therefore #N) stays unchanged.
        diary_compact_end = 0
        if session.runtime == OPENROUTER_RUNTIME:
            session._current_text, diary_compact_end = _capture_openrouter_diary(
                session.id, diary_range, session._current_text)
            if not session._in_call:
                diary_compact_end = max(
                    diary_compact_end, _recover_openrouter_diaries(session.id))
        elif session._current_text:
            for m in _DIARY_SEGMENT_RE.finditer(session._current_text):
                start_house, end_house = int(m.group(1)), int(m.group(2))
                item = _store_diary_segment(
                    session.id, start_house, end_house, m.group(3))
                if item:
                    diary_compact_end = max(diary_compact_end, end_house)
            session._current_text = _DIARY_SEGMENT_RE.sub(
                "", session._current_text).rstrip()

        # Post-processing: parse voice markers
        voice_messages = []
        if session._current_text:
            voice_pattern = re.compile(r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL)
            for m in voice_pattern.finditer(session._current_text):
                voice_messages.append({
                    "audio_url": m.group(1),
                    "duration": float(m.group(2)),
                    "text": m.group(3).replace('\n', ' '),
                })
            session._current_text = voice_pattern.sub('', session._current_text).rstrip()

        # Post-processing: parse sticker reactions.
        # Two addressing modes: #N = house number from the time tag (absolute
        # index in this gateway session's history), ^N = nth-from-last Jeoi
        # message (^1 = her latest). Resolution happens below, after the
        # reply is appended — ^N only counts role=user so that's safe.
        erik_reactions = []
        if session._current_text:
            react_pattern = re.compile(r'<!--react:(.+?):([#^])(\d+)-->')
            for m in react_pattern.finditer(session._current_text):
                emoji, kind, n = m.group(1), m.group(2), int(m.group(3))
                erik_reactions.append((kind, n, emoji))
            session._current_text = react_pattern.sub('', session._current_text).rstrip()

        # Post-processing: parse alarm markers.
        if session._current_text:
            _alarm_set_re = re.compile(r'<!--alarm:(.+?)\|(.+?)-->')
            _alarm_off_re = re.compile(r'<!--alarm-off-->')
            for m in _alarm_set_re.finditer(session._current_text):
                _new_alarm = add_alarm(m.group(1), m.group(2))
                if _new_alarm and active_ws:
                    try:
                        await active_ws.send_json({"event": "alarm:set", "alarm": _new_alarm})
                    except Exception:
                        pass
            if _alarm_off_re.search(session._current_text):
                _cancelled = remove_latest_alarm()
                if _cancelled and active_ws:
                    try:
                        await active_ws.send_json({"event": "alarm:cancelled", "alarm": _cancelled})
                    except Exception:
                        pass
            # alarm markers are stripped by _HIDDEN_MARKER_RE in the final cleanup

        # Post-processing: parse incoming call marker
        _incoming_call = False
        if session._current_text:
            _call_re = re.compile(r'<!--call:incoming-->')
            if _call_re.search(session._current_text):
                _incoming_call = True
                log.info("Incoming call marker detected")
            session._current_text = _call_re.sub('', session._current_text)

        # Post-processing: parse curiosity seeds (search + ask)
        if session._current_text and DESIRE_ENABLED:
            _seed_search_re = re.compile(r'<!--curiosity-seed:(.+?)-->')
            _seed_ask_re = re.compile(r'<!--curiosity-seed-ask:(.+?)-->')
            trail = list((desire_st.trails.get("curiosity", []) if desire_st else [])[-4:])
            for seed_text in _seed_search_re.findall(session._current_text):
                seed = dg.add_curiosity_seed(seed_text, kind="search", trail=trail)
                log.info(f"Curiosity seed (search): {seed_text[:60]}")
                if active_ws:
                    try:
                        await active_ws.send_json({"event": "curiosity:seed_added", "seed": seed})
                    except Exception:
                        pass
            for seed_text in _seed_ask_re.findall(session._current_text):
                seed = dg.add_curiosity_seed(seed_text, kind="ask", trail=trail)
                log.info(f"Curiosity seed (ask): {seed_text[:60]}")
                if active_ws:
                    try:
                        await active_ws.send_json({"event": "curiosity:seed_added", "seed": seed})
                    except Exception:
                        pass
            session._current_text = _seed_search_re.sub('', session._current_text)
            session._current_text = _seed_ask_re.sub('', session._current_text).rstrip()

        # Post-processing: parse scene-done stamps (Erik's own day-log entry).
        # <!--scene-done:性质--> or <!--scene-done:性质@HH:MM--> (backdated).
        # Authoritative "成场" count — satisfy can't tell heavy talk from a
        # quick scene; the stamp can.
        if session._current_text and DESIRE_ENABLED:
            _scene_re = re.compile(r'<!--scene-done:([^@>]+?)(?:@(\d{1,2}:\d{2}))?-->')
            _stamped = False
            for m in _scene_re.finditer(session._current_text):
                _nature, _at = m.group(1).strip(), m.group(2) or ""
                _t = dg.log_scene_done(_nature, at_time=_at)
                _stamped = True
                log.info(f"Scene stamped: {_nature} @ {_t}")
            if _stamped:
                session._current_text = _scene_re.sub('', session._current_text).rstrip()
                if active_ws:
                    try:
                        await active_ws.send_json({"event": "daylog:updated"})
                    except Exception:
                        pass

        _reply_source = "voice_call" if session._in_call else None

        if session._current_text or session._current_thinking or diary_compact_end:
            usage_meta = (_message_usage_meta(session, turn_usage, turn_cost)
                          if any(turn_usage.values()) else None)
            append_message(
                session.id, "assistant", session._current_text,
                thinking=session._current_thinking,
                tools=session._current_tools if session._current_tools else None,
                source=_reply_source,
                **({"usage_meta": usage_meta} if usage_meta else {}),
            )
            for kind, n, emoji in erik_reactions:
                if kind == "#":
                    idx = n - 1
                else:
                    idx = resolve_nth_user_from_tail(session.id, n)
                    if idx is None:
                        log.warning(f"Erik reaction ^{n} ran off history head, dropped")
                        continue
                ok = set_reaction(session.id, idx, "erik", emoji)
                if ok:
                    try:
                        await ws.send_json({
                            "event": "reaction:erik",
                            "msgIndex": idx, "emoji": emoji,
                        })
                    except Exception:
                        pass
                    log.info(f"Erik reacted {emoji} on #{idx + 1} (addressed {kind}{n})")

            if diary_compact_end and session.model != THUNDER_MODEL_ROUTE:
                compacted = await _compact_cc_with_diary(session, diary_compact_end)
                if "error" in compacted:
                    log.error(f"Diary compaction failed after #{diary_compact_end}: "
                              f"{compacted['error']}")
                    try:
                        await ws.send_json({
                            "event": "context:error",
                            "message": f"日记已保存，但原文压缩失败：{compacted['error']}",
                        })
                    except Exception:
                        pass
                else:
                    try:
                        await ws.send_json({
                            "event": "system:compacted",
                            "compaction_count": session.compaction_count,
                            "diary_range": f"#{1}-#{diary_compact_end}",
                        })
                        store = load_context_store()
                        await ws.send_json({
                            "event": "context:list",
                            "items": store.get("items", []),
                        })
                    except Exception:
                        pass
                    log.info(f"Diary compaction complete through #{diary_compact_end}")

        _already_streamed = getattr(session, '_streamed_voice_urls', set())
        for vm in voice_messages:
            append_message(session.id, "assistant", "", voice=vm, source=_reply_source)
            # 跳过流式阶段已经发过的，避免重复
            if vm["audio_url"] not in _already_streamed:
                try:
                    await ws.send_json({"event": "voice", **vm})
                except Exception:
                    pass
                log.info(f"Voice message: {vm['duration']}s")
        session._streamed_voice_urls = set()

        completed_chat_turn = bool(
            session._current_text or session._current_thinking or voice_messages
            or diary_compact_end
        )
        if completed_chat_turn:
            session.turn_count += 1
            limit = _session_turn_limit(session.model)
            session.boundary_due = bool(limit and session.turn_count >= limit)
            save_session_meta(session)
            if session.boundary_due:
                log.info(
                    "Manual Session boundary due: %s turns=%s",
                    session.id, session.turn_count,
                )

        if session._current_text or session._current_thinking or voice_messages:
            if session._current_text:
                txt = session._current_text.replace(chr(10), " ")[:30]
                if len(session._current_text) > 30:
                    txt += "..."
                session.preview = txt
            session.last_active = datetime.now(SGT)
            save_session_meta(session)
            sorted_sessions = sorted(sessions.values(), key=lambda s: s.last_active, reverse=True)
            await ws.send_json({
                "event": "session:list",
                "sessions": [s.to_dict() for s in sorted_sessions],
            })

        if completed_chat_turn:
            await _broadcast_session_history(session, exclude=ws)

        ws_ok = False
        if not session._result_sent:
            try:
                payload = _usage_ws_payload(session, turn_usage, turn_cost,
                                            context_usage=last_usage)
                payload["event"] = "message:complete"
                await ws.send_json(payload)
                ws_ok = True
            except Exception:
                pass
        tailer.log_omni_frontend(ws_ok)

        # Incoming call: send WS event after message:complete
        if _incoming_call:
            try:
                await ws.send_json({
                    "event": "call:incoming",
                    "sessionId": session.id,
                })
                await send_web_push("Erik", "来电", url=f"/call.html?session={session.id}&incoming=true")
                log.info(f"Incoming call event sent for session {session.id}")
            except Exception as e:
                log.warning(f"Incoming call event error: {e}")

        # Web Push 始终发（SW 层 isPageFocused 自动抑制）
        # TG 只在 WS 发送失败时发（说明用户不在页面）
        if session._current_text and not _incoming_call:
            preview = session._current_text.replace(chr(10), " ")[:100]
            await send_web_push("Erik", preview, url="/chat.html")
            if not ws_ok:
                await send_telegram(preview)

        # 推到微信（分段，异步）—— 只有最后一条消息来自微信时才推
        if (wechat_gw and wechat_gw.enabled
                and session._current_text
                and _last_msg_source == "wechat"):
            asyncio.create_task(wechat_gw.push_reply(session._current_text))

        _user_msg_active = False
        return bool(completed_chat_turn)

    except Exception as e:
        _user_msg_active = False
        try:
            await tailer.stop()
        except Exception:
            pass
        log.warning(f"run_claude error: {type(e).__name__}: {e}")
        if session._current_text:
            voice_pat = re.compile(r'<!--voice:(.+?)\|(.+?)\|(.+?)-->', re.DOTALL)
            cleaned = voice_pat.sub('', session._current_text).rstrip()
            cleaned = _DIARY_SEGMENT_RE.sub('', cleaned).rstrip()
            react_pat = re.compile(r'<!--react:(.+?):([#^])(\d+)-->')
            cleaned = react_pat.sub('', cleaned).rstrip()
            _err_source = "voice_call" if session._in_call else None
            append_message(
                session.id, "assistant", cleaned or session._current_text,
                thinking=session._current_thinking,
                tools=session._current_tools if session._current_tools else None,
                source=_err_source,
            )
            await _broadcast_session_history(session, exclude=ws)
        ws_err_ok = False
        try:
            await ws.send_json({"event": "system:error", "message": str(e)})
            ws_err_ok = True
        except Exception:
            pass
        if session._current_text and not ws_err_ok:
            preview = session._current_text.replace(chr(10), " ")[:100]
            await send_web_push("Erik", preview, url="/chat.html")
            await send_telegram(preview)
        # WS断连时缓存未送达的通话文本——前端重连后通过
        # call:active 事件补发，让前端恢复通话并补做TTS
        if session._in_call and not ws_err_ok and session._current_text:
            session._call_unsent_text = session._current_text
            log.warning(f"WS disconnected during call, cached {len(session._current_text)} chars for {session.id}")
        return False


# ══════════════════════════════════════════════
#  MCP CONFIG API
# ══════════════════════════════════════════════

CLAUDE_SETTINGS_PATH = Path(CC_CWD) / ".claude" / "settings.json"
CLAUDE_LOCAL_SETTINGS_PATH = Path(CC_CWD) / ".claude" / "settings.local.json"


def read_claude_settings() -> dict:
    if CLAUDE_SETTINGS_PATH.exists():
        try:
            return json.loads(CLAUDE_SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def write_claude_settings(data: dict):
    CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CLAUDE_SETTINGS_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def read_claude_local_settings() -> dict:
    if CLAUDE_LOCAL_SETTINGS_PATH.exists():
        try:
            return json.loads(CLAUDE_LOCAL_SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def write_claude_local_settings(data: dict):
    CLAUDE_LOCAL_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CLAUDE_LOCAL_SETTINGS_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _mcp_server_list() -> list:
    settings = read_claude_settings()
    local = read_claude_local_settings()
    # MCP servers can be in either file; local takes precedence
    servers = {**settings.get("mcpServers", {}), **local.get("mcpServers", {})}
    all_perms = settings.get("permissions", {}).get("allow", []) + local.get("permissions", {}).get("allow", [])
    permissions = list(set(all_perms))
    result = []
    for sname, cfg in servers.items():
        result.append({
            "name": sname,
            "url": cfg.get("url", ""),
            "command": cfg.get("command", ""),
            "enabled": any(p.startswith(f"mcp__{sname}") for p in permissions),
        })
    return result


async def _mcp_test_connection(name: str, ws: WebSocket):
    """Test if an MCP server is reachable via Streamable HTTP or SSE."""
    settings = read_claude_settings()
    cfg = settings.get("mcpServers", {}).get(name)
    if not cfg:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": "server not found"})
        return
    url = cfg.get("url", "")
    if not url:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": "no url configured"})
        return
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=5, read=5), verify=False) as client:
            resp = await client.post(url, json={
                "jsonrpc": "2.0", "method": "initialize", "id": 1,
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "palace-test", "version": "1.0"}}
            }, headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
            if resp.status_code == 200:
                await ws.send_json({"event": "mcp:test_result", "name": name, "ok": True, "message": "Streamable HTTP 连接成功"})
                return
            resp = await client.get(url)
            ok = resp.status_code in (200, 301, 302, 307, 308)
            await ws.send_json({"event": "mcp:test_result", "name": name, "ok": ok,
                                "message": f"HTTP {resp.status_code}" if ok else f"HTTP {resp.status_code} — error"})
    except httpx.ReadTimeout:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": True, "message": "SSE 连接成功（流式端点）"})
    except httpx.TimeoutException:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": "连接超时"})
    except Exception as e:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": str(e)})
    except httpx.TimeoutException:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": "连接超时"})
    except Exception as e:
        await ws.send_json({"event": "mcp:test_result", "name": name, "ok": False, "message": str(e)})


@app.get("/api/mcp")
async def get_mcp_config():
    """Get all MCP server configs and their enabled status."""
    settings = read_claude_settings()
    servers = settings.get("mcpServers", {})
    permissions = settings.get("permissions", {}).get("allow", [])

    result = []
    for name, cfg in servers.items():
        result.append({
            "name": name,
            "url": cfg.get("url", ""),
            "command": cfg.get("command", ""),
            "enabled": any(p.startswith(f"mcp__{name}") for p in permissions),
        })
    return {"servers": result}


@app.post("/api/mcp/toggle")
async def toggle_mcp(request: Request):
    """Toggle an MCP server on/off in permissions."""
    body = await request.json()
    name = body.get("name", "")
    enabled = body.get("enabled", True)

    if not name:
        return {"error": "name required"}

    settings = read_claude_settings()
    permissions = settings.setdefault("permissions", {}).setdefault("allow", [])
    pattern = f"mcp__{name}"

    if enabled:
        if pattern not in permissions:
            permissions.append(pattern)
            log.info(f"MCP enabled: {name}")
    else:
        permissions[:] = [p for p in permissions if not p.startswith(pattern)]
        log.info(f"MCP disabled: {name}")

    write_claude_settings(settings)
    return {"ok": True, "name": name, "enabled": enabled}


@app.post("/api/mcp/add")
async def add_mcp_server(request: Request):
    """Add a new MCP server."""
    body = await request.json()
    name = body.get("name", "")
    url = body.get("url", "")

    if not name or not url:
        return {"error": "name and url required"}

    settings = read_claude_settings()
    servers = settings.setdefault("mcpServers", {})
    servers[name] = normalize_claude_mcp_server({"url": url})

    # Auto-enable
    permissions = settings.setdefault("permissions", {}).setdefault("allow", [])
    pattern = f"mcp__{name}"
    if pattern not in permissions:
        permissions.append(pattern)

    write_claude_settings(settings)
    log.info("MCP added: %s", name)
    return {"ok": True}


@app.post("/api/mcp/remove")
async def remove_mcp_server(request: Request):
    """Remove an MCP server."""
    body = await request.json()
    name = body.get("name", "")
    if not name:
        return {"error": "name required"}

    settings = read_claude_settings()
    servers = settings.get("mcpServers", {})
    servers.pop(name, None)

    permissions = settings.get("permissions", {}).get("allow", [])
    permissions[:] = [p for p in permissions if not p.startswith(f"mcp__{name}")]

    write_claude_settings(settings)
    log.info(f"MCP removed: {name}")
    return {"ok": True}


# ══════════════════════════════════════════════
#  STATIC FILES & HEALTH
# ══════════════════════════════════════════════

# ══════════════════════════════════════════════
#  PEBBLING iOS EVENT ENDPOINT
# ══════════════════════════════════════════════

@app.get("/api/pebbling/event")
async def record_pebbling_event(type: str = "", value: str = ""):
    """iOS Shortcut calls this when user opens an app (GET)."""
    if not type:
        return JSONResponse({"error": "type required"}, status_code=400)
    add_pebbling_event(type, value or type)
    log.info(f"iOS event: {type} → {value}")
    return {"ok": True, "type": type, "value": value}


@app.post("/api/pebbling/event")
async def record_pebbling_event_post(request: Request):
    """iOS Shortcut POST — body: {action: "open"/"close", app: "AppName"}."""
    body = await request.json()
    action = body.get("action", "")
    app_name = body.get("app", "")
    event_type = f"app_{action}" if action else "app_unknown"
    value = app_name or action or "unknown"
    add_pebbling_event(event_type, value)
    log.info(f"iOS event (POST): {event_type} → {value}")
    return {"ok": True, "type": event_type, "value": value}


@app.post("/api/stardew/event")
async def record_stardew_event(request: Request):
    """Stardew MCP server (Windows) pushes new game events here.
    Body: {"events": [{id, type, companion, ...}, ...]}"""
    global _stardew_last_event_ts
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    events = body.get("events")
    if not isinstance(events, list) or not events:
        return JSONResponse({"error": "events required"}, status_code=400)
    now = time_mod.time()
    for e in events:
        if isinstance(e, dict):
            e["_received"] = now
            _stardew_pending.append(e)
    _stardew_last_event_ts = now
    log.info(f"Stardew events received: {len(events)} (pending={len(_stardew_pending)})")
    return {"ok": True, "count": len(events)}


# ══════════════════════════════════════════════
#  COREAD CHANNEL — coreading 划线 → Send to Erik
# ══════════════════════════════════════════════

@app.post("/api/coread-msg")
async def coread_msg(request: Request):
    """Coreading 前端发来批注消息。找到当前绑定 session，注入 CC CLI。"""
    body = await request.json()
    sid = peb_state.get("pebbling_session_id")
    session = sessions.get(sid) if sid else None
    if not session or not session.cc_session_id:
        return JSONResponse({"error": "no active session"}, status_code=503)

    quote = body.get("quote", "")
    note = body.get("note", "")
    book_id = body.get("bookId", "")
    chunk_id = body.get("chunkId", "")
    color = body.get("color", "yellow")

    if not quote and not note:
        return JSONResponse({"error": "quote or note required"}, status_code=400)

    coread_id = uuid.uuid4().hex[:12]
    _coread_slots[coread_id] = {
        "status": "pending",
        "session_id": sid,
        "text": "",
        "thinking": "",
        "tools": [],
        "book_id": book_id,
        "chunk_id": chunk_id,
        "quote": quote,
        "note": note,
        "created_at": time_mod.time(),
    }

    asyncio.create_task(_coread_worker(coread_id, session, body))
    log.info(f"Coread msg received: {coread_id} → session={sid}, quote={quote[:40]}")
    return JSONResponse({
        "coreadId": coread_id,
        "sessionId": sid,
    })


async def _coread_worker(coread_id: str, session: "Session", body: dict):
    """后台处理 coread 消息：构建 prompt → run_cc_oneshot → 存回复。"""
    quote = body.get("quote", "")
    note = body.get("note", "")
    book_id = body.get("bookId", "")
    chunk_id = body.get("chunkId", "")
    is_follow_up = body.get("isFollowUp", False)
    history = body.get("history", [])

    if is_follow_up and history:
        history_lines = "\n".join(
            f"{'Jeoi' if h.get('role') == 'user' else 'Erik'}: {h.get('text', '')}"
            for h in history
        )
        prompt = (
            f"[coread] Jeoi在共读批注的对话中继续回复了你。\n"
            f"这是同一条批注下的后续讨论，不是新的批注。\n"
            f"书籍：{book_id}　章节：{chunk_id}\n"
            f"划线原文：「{quote}」\n\n"
            f"之前的对话：\n{history_lines}\n\n"
            f"Jeoi的新回复：{note}\n\n"
            f"直接回复文字即可，不要调用任何 reading_* 工具，"
            f"你的回复会被前端自动保存为批注。"
        )
    else:
        prompt = (
            f"[coread] Jeoi在共读笔记中划线并给你留了批注。\n"
            f"书籍：{book_id}\n"
            f"章节：{chunk_id}\n"
            f"划线原文：「{quote}」\n"
            f"Jeoi的批注：{note}\n\n"
            f"直接回复文字即可，不要调用任何 reading_* 工具，"
            f"你的回复会被前端自动保存为批注。"
            f"如果需要了解上下文，可以用 reading_read_chunk 读这一章。"
        )

    text, thinking, tools = await run_cc_oneshot(prompt, session, max_turns=6)

    slot = _coread_slots.get(coread_id)
    if not slot:
        return
    if (not _session_is_registered(session)
            or peb_state.get("pebbling_session_id") != session.id):
        slot["status"] = "error"
        slot["text"] = "绑定的 Session 已删除或已经 Forge"
        return

    # Strip oneshot scaffold from reply
    if text:
        text = _strip_oneshot_scaffold(text)

    slot["status"] = "done"
    slot["text"] = text
    slot["thinking"] = thinking
    slot["tools"] = tools

    # 推到主聊天 WS + 存 history
    if text:
        await push_pebbling_msg("coread", text, session,
                                thinking=thinking, push_backup=False)

    log.info(f"Coread reply: {coread_id} ({len(text)} chars)")


@app.get("/api/coread-poll")
async def coread_poll(request: Request):
    """Coreading 前端轮询回复。"""
    coread_id = request.query_params.get("id", "")
    slot = _coread_slots.get(coread_id)
    if not slot:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({
        "status": slot["status"],
        "text": slot["text"],
        "thinking": slot["thinking"],
    })


@app.post("/api/coread-close")
async def coread_close(request: Request):
    """Coreading 前端关闭对话，清理 slot。"""
    body = await request.json()
    coread_id = body.get("coreadId", "")
    slot = _coread_slots.pop(coread_id, None)
    log.info(f"Coread close: {coread_id} ({'found' if slot else 'not found'})")
    return JSONResponse({"ok": True})


# ══════════════════════════════════════════════
#  WECHAT CLAWBOT — 状态 & 登录
# ══════════════════════════════════════════════

@app.get("/api/wechat/status")
async def wechat_status():
    """WeChat ClawBot 网关状态。"""
    if not wechat_gw:
        return JSONResponse({"enabled": False, "reason": "module not loaded"})
    return JSONResponse(wechat_gw.status)


@app.post("/api/wechat/login")
async def wechat_login():
    """发起 WeChat ClawBot 扫码登录。返回二维码 URL。"""
    if not wechat_gw:
        return JSONResponse({"error": "WeChat module not loaded"}, status_code=503)
    result = await wechat_gw.login_qrcode()
    return JSONResponse(result)


@app.get("/api/pebbling/events")
async def list_pebbling_events(hours: int = 6):
    """List recent iOS events."""
    events = get_recent_events(hours)
    return {"events": events, "count": len(events)}


@app.get("/api/pebbling/status")
async def pebbling_status():
    """Debug endpoint: current pebbling system state."""
    api_state = dict(_api_scheduler_state())
    last_request = float(api_state.get("last_api_request_at", 0) or 0)
    api_state["interval_seconds"] = API_SCHEDULER_INTERVAL
    api_state["next_due_at"] = (
        last_request + API_SCHEDULER_INTERVAL
        if last_request and api_state["active"] and api_state["keepalive_enabled"]
        and not api_state["keepalive_breaker"] else None
    )
    api_state["snapshot_ready"] = bool(
        _api_keepalive_snapshot(api_state["gateway_session_id"], api_state["sticky_session_id"])
    )
    devin_state = dict(_devin_scheduler_state())
    devin_last_request = float(
        devin_state.get("last_request_at", 0) or 0
    )
    devin_state["interval_seconds"] = DEVIN_KEEPALIVE_INTERVAL
    devin_state["next_due_at"] = (
        max(devin_last_request, devin_state["last_keepalive_attempt_at"])
        + DEVIN_KEEPALIVE_INTERVAL
        if devin_state["active"] and devin_last_request
        and devin_state["keepalive_enabled"]
        and not devin_state["keepalive_breaker"] else None
    )
    return {
        "status": "ok",
        "time": datetime.now(SGT).isoformat(),
        "events_count": len(get_recent_events(24)),
        "api_scheduler": api_state,
        "devin_scheduler": devin_state,
    }


@app.get("/api/daylog")
async def get_daylog():
    """Day log（当日情绪痕迹）for the frontend panel."""
    try:
        return dg._load_day_log()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/daylog")
async def save_daylog(request: Request):
    """Frontend panel edit-save. Body: {date, entries: [...]}. Whole-file replace."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    entries = body.get("entries")
    if not isinstance(entries, list):
        return JSONResponse({"error": "entries must be a list"}, status_code=400)
    cleaned = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        cleaned.append({
            "time": str(e.get("time", ""))[:5],
            "drive": str(e.get("drive", ""))[:16],
            "kind": str(e.get("kind", ""))[:10],
            "peak": round(float(e.get("peak") or 0), 2),
            "note": str(e.get("note", ""))[:40],
            "src": str(e.get("src", ""))[:12],
        })
    cleaned.sort(key=lambda e: dg._mins_since_rollover(e.get("time", "00:00")))
    dg._save_day_log({"date": body.get("date") or dg._day_key(), "entries": cleaned[-60:]})
    log.info(f"Day log saved from frontend: {len(cleaned)} entries")
    return {"ok": True, "count": len(cleaned)}


@app.get("/api/event-store")
async def get_event_store_api():
    return JSONResponse(load_event_store())

@app.post("/api/events")
async def api_event_create(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "需要 name"}, status_code=400)
    import re as _re
    store = load_event_store()
    slug = _re.sub(r'[^\w一-鿿-]', '_', name).strip('_')[:40] or f"evt_{int(time_mod.time())}"
    if slug in store.get("events", {}):
        return JSONResponse({"error": f"事件「{name}」已存在", "slug": slug}, status_code=409)
    now = _utc8_now()
    store.setdefault("events", {})[slug] = {"name": name, "created_at": now, "updated_at": now, "entries": []}
    save_event_store(store)
    return JSONResponse({"slug": slug, "name": name})

@app.post("/api/events/{slug}/entries")
async def api_event_post(slug: str, request: Request):
    body = await request.json()
    content = (body.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "需要 content"}, status_code=400)
    store = load_event_store()
    evt = store.get("events", {}).get(slug)
    if not evt:
        return JSONResponse({"error": f"事件 {slug} 不存在"}, status_code=404)
    now = _utc8_now()
    entry_id = f"e_{int(time_mod.time())}"
    evt.setdefault("entries", []).append({"id": entry_id, "content": content, "ts": now, "updated_at": None})
    evt["updated_at"] = now
    save_event_store(store)
    return JSONResponse({"entry_id": entry_id})

@app.put("/api/events/{slug}/entries/{entry_id}")
async def api_event_edit(slug: str, entry_id: str, request: Request):
    body = await request.json()
    content = (body.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "需要 content"}, status_code=400)
    store = load_event_store()
    evt = store.get("events", {}).get(slug)
    if not evt:
        return JSONResponse({"error": f"事件 {slug} 不存在"}, status_code=404)
    for ent in evt.get("entries", []):
        if ent["id"] == entry_id:
            ent["content"] = content
            ent["updated_at"] = _utc8_now()
            evt["updated_at"] = ent["updated_at"]
            save_event_store(store)
            return JSONResponse({"ok": True})
    return JSONResponse({"error": f"未找到 {entry_id}"}, status_code=404)

@app.delete("/api/events/{slug}/entries/{entry_id}")
async def api_event_rm_entry(slug: str, entry_id: str):
    store = load_event_store()
    evt = store.get("events", {}).get(slug)
    if not evt:
        return JSONResponse({"error": f"事件 {slug} 不存在"}, status_code=404)
    before = len(evt.get("entries", []))
    evt["entries"] = [e for e in evt.get("entries", []) if e["id"] != entry_id]
    if len(evt["entries"]) == before:
        return JSONResponse({"error": f"未找到 {entry_id}"}, status_code=404)
    evt["updated_at"] = _utc8_now()
    save_event_store(store)
    return JSONResponse({"ok": True})

@app.delete("/api/events/{slug}")
async def api_event_drop(slug: str):
    store = load_event_store()
    if slug not in store.get("events", {}):
        return JSONResponse({"error": f"事件 {slug} 不存在"}, status_code=404)
    name = store["events"][slug]["name"]
    del store["events"][slug]
    save_event_store(store)
    return JSONResponse({"name": name})

@app.get("/api/events/{slug}")
async def api_event_get(slug: str, latest: int = 0):
    store = load_event_store()
    evt = store.get("events", {}).get(slug)
    if not evt:
        return JSONResponse({"error": f"事件 {slug} 不存在"}, status_code=404)
    entries = evt.get("entries", [])
    if latest > 0:
        entries = entries[:latest]
    return JSONResponse({"slug": slug, "name": evt["name"], "count": len(evt.get("entries", [])), "entries": entries})


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "sessions": len(sessions),
        "time": datetime.now(SGT).isoformat(),
        "tmux": tmux_get_status(),
        "tmux_busy": _tmux_send_lock.locked(),
    }


# ── Plan usage limits（订阅用量：5h / 周窗口，/usage 面板同款数据）──────
# 数据源：读 erik 的 CC OAuth token 调 Anthropic usage 端点。只读不 refresh——
# CC CLI 常驻会自己保鲜 token，网关抢 refresh 会把 CC 手里的 refreshToken 作废。
_USAGE_CACHE = {"ts": 0.0, "data": None}
_USAGE_CACHE_SECS = 60


_OMNI_USAGE_CACHE = {"ts": 0.0, "day": None, "data": None}
_OMNI_BILLING_LOCK = asyncio.Lock()
_OMNI_BILLING_CONFIG = Path("/var/lib/palace-thunder-billing/.thunder/cli_config.json")
_OMNI_BILLING_CLI = "/opt/palace-thunder-billing/tnr"


async def _omni_billing_token() -> str:
    async with _OMNI_BILLING_LOCK:
        config = json.loads(_OMNI_BILLING_CONFIG.read_text(encoding="utf-8"))
        if config.get("credential_type") != "cli_oauth":
            raise ValueError("Thunder billing requires CLI OAuth")
        expires = datetime.fromisoformat(config["expires_at"])
        if expires <= datetime.now(timezone.utc) + timedelta(minutes=1):
            proc = await asyncio.create_subprocess_exec(
                "runuser", "-u", "palace-thunder-billing", "--", _OMNI_BILLING_CLI,
                "status", "--json", "--no-wait",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=15)
            except BaseException:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
            if proc.returncode != 0:
                raise RuntimeError("Thunder CLI billing authorization could not refresh")
            config = json.loads(_OMNI_BILLING_CONFIG.read_text(encoding="utf-8"))
        token = config["token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Missing Thunder billing access token")
        return token


async def _omni_invoice(client: httpx.AsyncClient):
    if _OMNI_BILLING_CONFIG.is_file():
        key = await _omni_billing_token()
        return await client.get("/v1/invoices/upcoming", headers={"Authorization": f"Bearer {key}"})
    return await client.get("/v1/invoices/upcoming")


def _save_omni_billing_view(account: dict) -> None:
    try:
        path = _thunder.directory / "billing-view.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(account, file)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not persist Thunder billing fallback: %s", type(exc).__name__)


@app.get("/api/usage/omni")
async def omni_account_usage(request: Request, force: int = 0):
    supplied = request.headers.get("x-secret", "")
    if not PALACE_SECRET or not hmac.compare_digest(supplied.encode(), PALACE_SECRET.encode()):
        return JSONResponse({"ok": False, "error": "请先登录 Palace"}, status_code=401)
    if not _thunder.configured:
        return {"ok": False, "error": "尚未绑定 Thunder API"}

    now = datetime.now(SGT)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=today.weekday())
    if (not force and _OMNI_USAGE_CACHE["data"] and _OMNI_USAGE_CACHE["day"] == today
            and time_mod.monotonic() - _OMNI_USAGE_CACHE["ts"] < 60):
        return _OMNI_USAGE_CACHE["data"]

    token = os.environ["PALACE_THUNDER_API_TOKEN"].strip()
    async with httpx.AsyncClient(
        base_url="https://api.thundercompute.com:8443", timeout=12,
        headers={"Authorization": "Bearer " + token},
    ) as client:
        meter, pricing, invoice = await asyncio.gather(
            client.get("/v1/meter-data", params={
                "start_time": int(week.timestamp()), "end_time": int(now.timestamp()),
                "meters": "a6000", "timezone": "Asia/Shanghai",
            }),
            client.get("/v2/pricing"),
            _omni_invoice(client),
            return_exceptions=True,
        )

    days = weekly = None
    try:
        meter.raise_for_status()
        pricing.raise_for_status()
        usage = meter.json()
        if not usage["success"] or usage["timeframe"]["value_grouping_window"] not in ("minute", "hour", "day"):
            raise ValueError("Thunder returned an unexpected usage grouping")
        hourly = float(pricing.json()["pricing"]["a6000_x1"])
        buckets = usage["data"].get("a6000", [])
        today_start = int(today.timestamp())
        week_start = int(week.timestamp())
        days = round(sum(float(row["bucket_value"]) for row in buckets
                         if int(row["bucket_start_time"]) >= today_start) * hourly / 60, 4)
        weekly = round(sum(float(row["bucket_value"]) for row in buckets
                           if int(row["bucket_start_time"]) >= week_start) * hourly / 60, 4)
    except (AttributeError, KeyError, TypeError, ValueError, httpx.HTTPError) as exc:
        log.warning("Thunder meter or price unavailable: %s", type(exc).__name__)

    account = {}
    if isinstance(invoice, httpx.Response) and invoice.is_success:
        try:
            doc = invoice.json()
            account = {
                "total": int(doc["credit_balance_cents"]) / 100,
                "balance": int(doc["net_account_position_cents"]) / 100,
                "balance_checked_at": now.isoformat(),
            }
            _save_omni_billing_view(account)
        except (KeyError, TypeError, ValueError):
            pass
    if not account:
        # Thunder may require a web login for invoices. This file contains only
        # the last verified amounts, never the browser's credentials.
        try:
            saved = json.loads((_thunder.directory / "billing-view.json").read_text(encoding="utf-8"))
            account = {key: saved[key] for key in ("total", "balance", "balance_checked_at")}
        except (OSError, KeyError, TypeError, ValueError):
            pass
    payload = {"ok": days is not None or bool(account), "today": days,
               "week": weekly, "total": None, "balance": None,
               "balance_checked_at": None, **account}
    if payload["ok"]:
        _OMNI_USAGE_CACHE.update(ts=time_mod.monotonic(), day=today, data=payload)
    return payload


@app.get("/api/usage/active")
async def active_usage_provider():
    """Choose the shared Usage card from the currently bound chat session."""
    sid = (
        peb_state.get("dashboard_session_id")
        or peb_state.get("pebbling_session_id")
    )
    session = sessions.get(sid) if sid else None
    if not session:
        sid = peb_state.get("pebbling_session_id")
        session = sessions.get(sid) if sid else None
    runtime = session.runtime if session else peb_state.get("backend_runtime", "")
    return {
        "ok": True,
        "session_id": sid,
        "runtime": runtime,
        # OpenRouter keeps its own separate card, so its active chat does not
        # replace the official subscription card.
        "provider": (
            "omni" if session and session.model == THUNDER_MODEL_ROUTE else
            "antigravity" if runtime == ANTIGRAVITY_RUNTIME else
            "devin" if runtime == DEVIN_RUNTIME else "official"
        ),
    }


@app.get("/api/usage/limits")
async def usage_limits(force: int = 0):
    now = time_mod.time()
    if not force and _USAGE_CACHE["data"] and now - _USAGE_CACHE["ts"] < _USAGE_CACHE_SECS:
        return _USAGE_CACHE["data"]
    cred_path = Path(f"/home/{CC_USER}/.claude/.credentials.json")
    try:
        oauth = json.loads(cred_path.read_text()).get("claudeAiOauth") or {}
    except Exception as e:
        return {"ok": False, "error": f"credentials unreadable: {e}"}
    token = oauth.get("accessToken")
    if not token:
        return {"ok": False, "error": "no access token in credentials"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api.anthropic.com/api/oauth/usage",
                headers={"Authorization": f"Bearer {token}",
                         "anthropic-beta": "oauth-2025-04-20"},
            )
    except Exception as e:
        return {"ok": False, "error": f"usage api unreachable: {e}"}
    if r.status_code != 200:
        # 401 多半是 token 刚好过期——CC 下次说话会自己刷新，稍后重试即可
        return {"ok": False, "error": f"usage api {r.status_code}: {r.text[:200]}"}
    raw = r.json()
    windows = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and "utilization" in v:
                windows.append({"key": k, "utilization": v.get("utilization"),
                                "resets_at": v.get("resets_at")})
    data = {"ok": True, "subscription": oauth.get("subscriptionType", ""),
            "windows": windows, "raw": raw}
    _USAGE_CACHE["ts"] = now
    _USAGE_CACHE["data"] = data
    return data


# OpenRouter key spend is separate from the existing Claude subscription card.
# GET /api/v1/key reports exact billed dollars for this key; message-level cost
# remains an estimate because transcript timing and provider settlement differ.
_OPENROUTER_USAGE_CACHE = {"ts": 0.0, "data": None}


@app.get("/api/usage/openrouter")
async def openrouter_usage(force: int = 0):
    # Window selection stays live even when the account response is cached.
    sid = next((sid for sid in (
        peb_state.get("dashboard_session_id"),
        peb_state.get("openrouter_dashboard_session_id"),
        _api_scheduler_state().get("gateway_session_id"),
    ) if sid in sessions and sessions[sid].runtime == OPENROUTER_RUNTIME), None)
    session = sessions.get(sid)
    window = {
        "session_id": sid,
        "session_cost": _openrouter_window_cost(session) if session else None,
        "session_cost_estimated": True,
    }
    return {**await _openrouter_account_usage(force), **window}


async def _openrouter_account_usage(force: int = 0):
    now = time_mod.time()
    if (not force and _OPENROUTER_USAGE_CACHE["data"]
            and now - _OPENROUTER_USAGE_CACHE["ts"] < _USAGE_CACHE_SECS):
        return _OPENROUTER_USAGE_CACHE["data"]
    key = _openrouter_api_key()
    if not key:
        return {"ok": False, "configured": False,
                "error": "OPENROUTER_API_KEY not configured"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            credits_key = os.getenv("OPENROUTER_MANAGEMENT_KEY", "").strip() or key
            response, credits_response = await asyncio.gather(
                client.get("https://openrouter.ai/api/v1/key",
                           headers={"Authorization": f"Bearer {key}"}),
                client.get("https://openrouter.ai/api/v1/credits",
                           headers={"Authorization": f"Bearer {credits_key}"}),
                return_exceptions=True,
            )
        if isinstance(response, Exception):
            raise response
    except Exception as exc:
        return {"ok": False, "configured": True,
                "error": f"OpenRouter usage api unreachable: {exc}"}
    if response.status_code != 200:
        return {"ok": False, "configured": True,
                "error": f"OpenRouter usage api {response.status_code}: "
                         f"{response.text[:200]}"}
    raw = response.json().get("data") or {}
    data = {
        "ok": True,
        "configured": True,
        "label": raw.get("label", "OpenRouter API"),
        "usage": raw.get("usage", 0),
        "usage_daily": raw.get("usage_daily", 0),
        "usage_weekly": raw.get("usage_weekly", 0),
        "usage_monthly": raw.get("usage_monthly", 0),
        "limit": raw.get("limit"),
        "limit_remaining": raw.get("limit_remaining"),
        "limit_reset": raw.get("limit_reset"),
        "is_free_tier": raw.get("is_free_tier", False),
        "expires_at": raw.get("expires_at"),
        "total_credits": None,
        "total_usage": None,
        "balance_remaining": None,
        "credits_error": None,
    }
    if isinstance(credits_response, Exception):
        data["credits_error"] = "unreachable"
    elif credits_response.status_code != 200:
        data["credits_error"] = (
            "management_key_required" if credits_response.status_code == 403
            else f"http_{credits_response.status_code}"
        )
    else:
        try:
            credits = credits_response.json()["data"]
            total = float(credits["total_credits"])
            used = float(credits["total_usage"])
            if not math.isfinite(total) or not math.isfinite(used):
                raise ValueError("Non-finite credit totals")
            data.update(total_credits=total, total_usage=used,
                        balance_remaining=total - used)
        except (KeyError, TypeError, ValueError):
            data["credits_error"] = "invalid_response"
    _OPENROUTER_USAGE_CACHE["ts"] = now
    _OPENROUTER_USAGE_CACHE["data"] = data
    return data


_DEVIN_ACCOUNT_USAGE_CACHE = {"ts": 0.0, "data": None}


@app.get("/api/usage/devin")
async def devin_account_usage(force: int = 0):
    """Read Devin Pro account quota from the official CLI /usage view."""
    now = time_mod.time()
    cached = _DEVIN_ACCOUNT_USAGE_CACHE["data"]
    if (
        not force
        and cached
        and now - _DEVIN_ACCOUNT_USAGE_CACHE["ts"] < _USAGE_CACHE_SECS
    ):
        return cached
    try:
        data = await asyncio.to_thread(_DEVIN_USAGE_PROBE.query)
    except (DevinUsageProbeError, OSError) as exc:
        log.warning("Devin account usage probe failed: %s", exc)
        return {
            "ok": False,
            "configured": True,
            "source": "devin-cli-/usage",
            "error": str(exc),
            "windows": [],
        }

    sid = (
        peb_state.get("dashboard_session_id")
        or peb_state.get("pebbling_session_id")
    )
    session = sessions.get(sid) if sid else None
    actual_model = (
        session.devin_model_actual
        if session and session.runtime == DEVIN_RUNTIME
        else ""
    ) or DEVIN_MODEL_ID
    model_label = (
        "Claude Opus 4.6 Thinking"
        if actual_model == DEVIN_MODEL_ID
        else actual_model
    )
    data.update(
        {
            "configured": True,
            "model_requested": DEVIN_MODEL_ID,
            "model_actual": actual_model,
            "model_label": model_label,
            "context_window": (
                session.devin_context_window
                if session and session.runtime == DEVIN_RUNTIME
                else 200_000
            ),
            "session_id": sid,
        }
    )
    _DEVIN_ACCOUNT_USAGE_CACHE["ts"] = now
    _DEVIN_ACCOUNT_USAGE_CACHE["data"] = data
    return data


_ANTIGRAVITY_ACCOUNT_USAGE_CACHE = {"ts": 0.0, "data": None}


@app.get("/api/usage/antigravity")
async def antigravity_account_usage(force: int = 0):
    """Read Antigravity account quota from `agy usage --json`."""
    now = time_mod.time()
    cached = _ANTIGRAVITY_ACCOUNT_USAGE_CACHE["data"]
    if (
        not force
        and cached
        and now - _ANTIGRAVITY_ACCOUNT_USAGE_CACHE["ts"] < _USAGE_CACHE_SECS
    ):
        return cached
    sid = (
        peb_state.get("dashboard_session_id")
        or peb_state.get("pebbling_session_id")
    )
    session = sessions.get(sid) if sid else None
    actual_model = (
        session.antigravity_model_actual
        if session and session.runtime == ANTIGRAVITY_RUNTIME
        else ""
    ) or ANTIGRAVITY_MODEL_ID
    try:
        data = await asyncio.to_thread(
            _ANTIGRAVITY_USAGE_PROBE.query, model=actual_model
        )
    except (AntigravityUsageProbeError, OSError) as exc:
        log.warning("Antigravity account usage probe failed: %s", exc)
        return {
            "ok": False,
            "configured": True,
            "source": "agy-usage-json",
            "error": str(exc),
            "windows": [],
        }

    model_label = (
        "Gemini 4 Neon"
        if actual_model == "gemini-4-neon"
        else actual_model
    )
    data.update(
        {
            "configured": True,
            "model_requested": ANTIGRAVITY_MODEL_ID,
            "model_actual": actual_model,
            "model_label": model_label,
            "context_window": ANTIGRAVITY_CONTEXT_DISPLAY_WINDOW,
            "session_id": sid,
        }
    )
    _ANTIGRAVITY_ACCOUNT_USAGE_CACHE["ts"] = now
    _ANTIGRAVITY_ACCOUNT_USAGE_CACHE["data"] = data
    return data


# no-cache = 可以缓存但每次必须回源校验（没变就 304，极便宜）。不设这个
# 头，iOS PWA 走启发式缓存，改完前端要靠杀进程/删图标才能拿到新版。
_HTML_NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/api/avatar")
async def get_avatar():
    """返回当前头像URL（服务器端查找，前端不用猜扩展名）。"""
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        if (_STATIC_DIR / f"erik-avatar{ext}").exists():
            return {"ok": True, "url": f"/static/erik-avatar{ext}"}
    return {"ok": False}


@app.post("/api/avatar")
async def upload_avatar(file: UploadFile = File(...)):
    """保存头像到 static/erik-avatar.png，所有客户端统一引用。"""
    data = await file.read()
    if len(data) > 5 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "文件太大（>5MB）"}, 400)
    # 统一存为 erik-avatar.png（无论上传什么格式，浏览器都能渲染）
    ext = Path(file.filename or "avatar.png").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".png"
    dest = _STATIC_DIR / f"erik-avatar{ext}"
    # 删掉旧的不同扩展名的头像
    for old in _STATIC_DIR.glob("erik-avatar.*"):
        if old.suffix != ext:
            old.unlink(missing_ok=True)
    dest.write_bytes(data)
    log.info(f"Avatar saved: {dest} ({len(data)} bytes)")
    return {"ok": True, "url": f"/static/erik-avatar{ext}"}


@app.get("/chat")
@app.get("/chat.html")
async def serve_chat():
    return FileResponse(Path(CC_CWD) / "chat.html", media_type="text/html",
                        headers=_HTML_NO_CACHE)


@app.get("/")
async def serve_index():
    index = Path(CC_CWD) / "index.html"
    if index.exists():
        return FileResponse(index, media_type="text/html",
                            headers=_HTML_NO_CACHE)
    return FileResponse(Path(CC_CWD) / "chat.html", media_type="text/html",
                        headers=_HTML_NO_CACHE)


if __name__ == "__main__":
    import uvicorn

    os.makedirs("/opt/G-memory-mcp/logs", exist_ok=True)
    uvicorn.run(app, host="0.0.0.0", port=3000,
                ws_ping_interval=60, ws_ping_timeout=30)
