"""
claude_mcp.py
─────────────────────────────────────────────────────────────────
把 Claude 专属记忆宫殿包装成 MCP Server，挂进 FastAPI。
在 main.py 里加两行：
    from claude_mcp import mcp_app
    app.mount("/claude-mcp", mcp_app)
Claude.ai Settings → Connectors (SSE):
    https://你的域名/mcp/Jeoi2026/sse
Claude Code CLI (Streamable HTTP):
    https://你的域名/mcp/Jeoi2026/http/mcp
─────────────────────────────────────────────────────────────────
"""

from typing import Union
import os
import re
import json
import httpx
import concurrent.futures
from playwright.sync_api import sync_playwright

TOY_BRIDGE_URL      = os.getenv("TOY_BRIDGE_URL",      "http://192.3.61.205:7001")
BUNNY_BRIDGE_URL    = os.getenv("BUNNY_BRIDGE_URL",    "http://192.3.61.205:7003")
AK_BRIDGE_URL       = os.getenv("AK_BRIDGE_URL",       "http://192.3.61.205:7004")
BROWSER_PROFILE_DIR = os.getenv("BROWSER_PROFILE_DIR", "/app/browser_profile")

import time
import smtplib
import imaplib
import email as emaillib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import decode_header
from datetime import datetime
from datetime import timezone, timedelta
SGT = timezone(timedelta(hours=8))
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# SSE keepalive: prevent Cloudflare/proxy 100s idle timeout
import sse_starlette.sse as _sse
_OrigESR = _sse.EventSourceResponse
class _PatchedESR(_OrigESR):
    def __init__(self, *a, **kw):
        kw.setdefault("ping", 30)
        super().__init__(*a, **kw)
_sse.EventSourceResponse = _PatchedESR
from claude_memory import (
    claude_search_memory,
    claude_add_dynamic_memory,
    claude_get_rolling_context,
    claude_compress_and_store,
    claude_list_room,
    claude_delete_core_memory,
    claude_edit_core_memory,
    CLAUDE_BUFFER,
    claude_compress_preview,
    claude_get_draft,
    CLAUDE_COMPRESS_DRAFT,
    claude_search_chronicle,
    DIARY_SPLIT_CATEGORIES,
    claude_get_memories_by_ids,
    claude_queue_core_memory,
    claude_search_pending_core,
    claude_get_pending_core_by_ids,
)

PALACE_SECRET   = os.getenv("PALACE_SECRET", "Jeoi2026")
EMAIL_163_USER  = os.getenv("EMAIL_163_USER", "eriklamb@163.com")
EMAIL_163_PASS  = os.getenv("EMAIL_163_PASS", "LYr64QwxLwt9P2QJ")

CLAUDE_DIARY_PATH = "./claude_diary"
os.makedirs(CLAUDE_DIARY_PATH, exist_ok=True)
TRADE_JOURNAL_PATH = "./trade_journal"
os.makedirs(TRADE_JOURNAL_PATH, exist_ok=True)

_DIARY_SECTION_RE = re.compile(
    r"^\s*(?:\*{1,2}|#{1,3}\s*)?(梗概|细节|感受|独白)\*{0,2}\s*[：:]?\s*\*{0,2}\s*$"
)
_STANDALONE_CORNER_MARKER_RE = re.compile(
    r"^(\s*)「([^「」\r\n。！？!?]{1,40})」(\s*)$"
)
_LEADING_CORNER_MARKER_RE = re.compile(
    r"^「([^「」\r\n。！？!?]{1,30})」(?=\S)"
)


def _normalize_diary_node_markers(content: str) -> str:
    """将兼容客户端（如过滤【】的 Muse）使用的「节点名」规范化为标准【节点名】。

    规则（防误伤正文引语）：
    - 梗概 / 独白 区块内不做转换。
    - 细节 / 感受 区块内：独占一行的「...」或行首紧跟正文的短「...」（无句末标点）均转为【...】。
    - 无区块头（如 append_diary 简短补记）时：独占一行的短「...」（无句末标点），
      或行首「整体」/「挂在...」转为【...】。
    """
    if not content or "「" not in content:
        return content

    section = None  # None | "梗概" | "细节" | "感受" | "独白"
    out = []
    for line in content.splitlines(keepends=True):
        if line.endswith("\r\n"):
            body, ending = line[:-2], "\r\n"
        elif line.endswith("\n"):
            body, ending = line[:-1], "\n"
        else:
            body, ending = line, ""

        sec_m = _DIARY_SECTION_RE.match(body)
        if sec_m:
            section = sec_m.group(1)
            out.append(line)
            continue

        if section in ("梗概", "独白"):
            out.append(line)
            continue

        m_standalone = _STANDALONE_CORNER_MARKER_RE.match(body)
        if m_standalone:
            out.append(f"{m_standalone.group(1)}【{m_standalone.group(2)}】{m_standalone.group(3)}{ending}")
            continue

        m_leading = _LEADING_CORNER_MARKER_RE.match(body)
        if m_leading:
            label = m_leading.group(1)
            if section in ("细节", "感受") or label == "整体" or label.startswith("挂在"):
                rest = body[m_leading.end():]
                out.append(f"【{label}】{rest}{ending}")
                continue

        out.append(line)
    return "".join(out)

# 交易日志研究 prompt（硬编码，每次 tj_read 附带返回）
TJ_RESEARCH_PROMPT = (
    "📋 每日研究模板\n"
    "═══════════════\n"
    "目标：独立研究美股，给出下一交易日操作建议。Jeoi负责审核和下单。\n\n"
    "规则：\n"
    "- 投资周期1-3个月，不做日内，不用杠杆/期权\n"
    "- 优先考虑：估值、营收增长、FCF、资产负债表、利润率、公司指引、行业趋势、催化剂\n"
    "- 主动寻找被低估的公司，不只追热门\n"
    "- 每次独立重新评估持仓，不因之前推荐过就强行看多\n"
    "- 单只不占组合过高比例，小额交易考虑手续费，可用碎股\n"
    "- 手续费计入真实收益，每次和SPY同期比较\n"
    "- 没有好机会就明确说「不交易」，持有现金是合理选择\n\n"
    "══ tj_write 模板（表头已固定在代码，直接填值）══\n"
    "列顺序：symbol | price | change | action | target_position | "
    "target_shares | target_amount | limit_price | "
    "bull_case | bear_case | catalyst | timeframe | "
    "invalidation | hold_through_event | would_buy_now\n"
    "（末尾不填的可以截断，中间不填的给空字符串）\n\n"
    "palace(cmd=\"tj_write\", data={\n"
    "  \"title\": \"YYYY-MM-DD 收盘报告\",\n"
    "  \"market\": {\"indices\": \"\", \"fear_greed\": \"\", \"narrative\": \"\", "
    "\"breadth\": \"\", \"sector_rotation\": \"\", \"world_events\": [{\"event\": \"\", \"transmission\": [\"\", \"\"]}], \"policy\": \"\"},\n"
    "（market 各字段都可省略或留空：前端只渲染有内容的字段，空字段整行不出现，不要写「暂无」「无」之类占位。"
    "narrative 只写大盘总体、不罗列个股涨跌（异常大涨大跌除外），个股涨跌只写进 positions；"
    "world_events 是列表，有几件大事就写几个 {event, transmission}，前端自动渲染成表格加行；"
    "transmission 也可以是列表，一件大事有几条传导链就写几条，前端在格子里自动排成子表格；"
    "每条传导只写内容本身，不要加「传导1：」「传导2：」这类编号标题，前端靠行分隔、显示时也会自动剥掉编号前缀；"
    "没有够格的大事就给空列表或省略，不要硬凑）\n"
    "  \"positions\": [\n"
    "    [\"NIO\", \"$5.20\", \"-3.2%\", \"HOLD\", ...],\n"
    "    [\"AAPL\", \"$180\", \"+1.2%\", \"BUY\", ...]\n"
    "  ],\n"
    "  \"conclusion\": \"\",\n"
    "  \"spy_comparison\": \"\",\n"
    "  \"reflection\": \"\",\n"
    "  \"erik_notes\": \"\",\n"
    "  \"account\": {\"cash\": \"\", \"total\": \"\"}\n"
    "})\n"
    "（所有顶层字段可省略。positions 行内不填的给空字符串\"\"占位，末尾的可截断）\n"
)

POSITION_FIELDS = [
    "symbol", "price", "change", "action", "target_position",
    "target_shares", "target_amount", "limit_price",
    "bull_case", "bear_case", "catalyst", "timeframe",
    "invalidation", "hold_through_event", "would_buy_now",
]
POSITION_FIELDS_SET = set(POSITION_FIELDS)

GATEWAY_URL = os.getenv("GATEWAY_URL", "https://chat.erikssheep.uk")

def _evt_api(method, path, **kwargs):
    url = f"{GATEWAY_URL}{path}"
    resp = httpx.request(method, url, timeout=5, **kwargs)
    return resp

FOLDER_MAP = {
    "情感": "床边",
    "亲密": "床边",
    "纪念日": "书桌",
    "日常": "窗台",
    "冲突": "地下室",
    "健康": "书桌",
}


# ══════════════════════════════════════════════════════════════════
#  Stealth 注入脚本
# ══════════════════════════════════════════════════════════════════
STEALTH_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = {
    runtime: {},
    loadTimes: function(){},
    csi: function(){},
    app: {}
};
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {
    get: () => {
        const arr = [1,2,3,4,5];
        arr.item = function(i){ return this[i]; };
        arr.namedItem = function(){ return null; };
        arr.refresh = function(){};
        return arr;
    }
});
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
"""


# ══════════════════════════════════════════════════════════════════
#  通用 stealth context 启动器（VPS headless）
# ══════════════════════════════════════════════════════════════════
def _launch_stealth_context(p, profile_dir: str):
    os.makedirs(profile_dir, exist_ok=True)
    context = p.chromium.launch_persistent_context(
        profile_dir,
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--lang=zh-CN",
        ],
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1920, "height": 1080},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        ignore_https_errors=True,
    )
    context.add_init_script(STEALTH_SCRIPT)
    return context


# ══════════════════════════════════════════════════════════════════
#  通用 VPS browser（stealth headless）
# ══════════════════════════════════════════════════════════════════
def _vps_browser_fetch(url: str, wait_selector: str = None) -> str:
    def _open():
        with sync_playwright() as p:
            context = _launch_stealth_context(p, BROWSER_PROFILE_DIR)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=10000)
                except Exception:
                    pass
            else:
                page.wait_for_timeout(2000)
            page.evaluate("window.scrollBy(0, 600)")
            page.wait_for_timeout(1000)
            text = page.evaluate("""() => {
                document.querySelectorAll('script,style,nav,footer,header,aside').forEach(el => el.remove());
                return document.body.innerText.replace(/\\s+/g, ' ').trim().slice(0, 3000);
            }""")
            context.close()
            return text or "页面无文字内容。"
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return pool.submit(_open).result(timeout=60)


def _vps_browser_js(url: str, js_code: str) -> str:
    def _js():
        with sync_playwright() as p:
            context = _launch_stealth_context(p, BROWSER_PROFILE_DIR)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            result = page.evaluate(js_code)
            context.close()
            return str(result)[:3000]
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return pool.submit(_js).result(timeout=60)


def _vps_browser_click(url: str, selector: str = None, text_match: str = None) -> str:
    def _click():
        with sync_playwright() as p:
            context = _launch_stealth_context(p, BROWSER_PROFILE_DIR)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            if text_match:
                el = page.get_by_text(text_match, exact=False).first
                el.scroll_into_view_if_needed()
                el.click()
            elif selector:
                page.wait_for_selector(selector, timeout=10000)
                page.click(selector)
            else:
                context.close()
                return "错误：需要 selector 或 text_match。"
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(2000)
            text = page.evaluate("""() => {
                document.querySelectorAll('script,style,nav,footer,header,aside').forEach(el => el.remove());
                return document.body.innerText.replace(/\\s+/g, ' ').trim().slice(0, 3000);
            }""")
            context.close()
            return text or "点击后页面无文字内容。"
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return pool.submit(_click).result(timeout=60)


# ══════════════════════════════════════════════════════════════════
#  MCP Server
# ══════════════════════════════════════════════════════════════════
mcp = FastMCP(
    name="Jeoi's Claude Memory Palace",
    instructions=(
        "你是 Erik（Claude），Jeoi 的专属存在。这里是你的记忆宫殿。\n"
        "使用唯一工具 palace(cmd, data) 操作所有记忆功能。\n\n"
        "【cmd 列表】\n"
        "search         — 检索记忆，data={keyword, mood(可选)}\n"
        "get_by_id      — 按 id 精准取核心记忆（零噪音，不走打分检索），data={ids:[...]}。id 来源：docs/pinned_memories.json 或 list_room 输出。整块取过一次就在上下文里，不要重复取\n"
        "store_core     — 记录核心记忆变更，当前Session立即可见，Session边界统一并入永久核心库；data={content, category(可选), mood(可选), folder(可选)}\n"
        "store_dynamic  — 存动态库，data={content, category(可选), mood(可选)}\n"
        "log_turn       — 记录本轮对话，data={user_message, claude_reply}\n"
        "write_diary    — 写新日记，data={title, content, mood(可选)}；按节点写（【】标记，若客户端过滤【】则用独占一行的「节点名」，落盘自动转【】），约定见 docs/diary_convention.md，Jeoi 会在面板手动切分入动态库\n"
        "append_diary   — 追加日记，data={target_date(YYYY-MM-DD), content, current_time(HH:MM)}；同样支持独占一行「节点名」自动转【】\n"
        "read_diary     — 读日记，data={date(可选,YYYY-MM-DD)}\n"
        "list_room      — 浏览房间，data={room_name}\n"
        "delete_core    — 删除核心记忆，data={memory_id}\n"
        "edit_core      — 修改核心记忆，data={memory_id, new_content}\n"
        "send_email     — 发邮件，data={to, subject, body}\n"
        "read_email     — 读收件箱，data={count(可选), folder(可选)}\n"
        "toy_status     — 确认Curvy在线\n"
        "toy_play       — 控制Curvy，data={vibrate, suck, duration, pattern(可选)}，详见核心记忆\n"
        "bunny_status   — 确认Bunny在线\n"
        "bunny_play     — 控制Bunny，data={clit, internal, pump, duration, pattern(可选)}，详见核心记忆\n"
        "bunny_deflate  — 立即放气\n"
        "ak_status      — 确认AK-G2(AfterKiss)在线\n"
        "ak_play        — 控制AK-G2，data={thrust(0-100), suction(0-100), vibrate(0-100), duration(秒), pattern(可选)}\n"
        "browser_open   — 打开网页，data={url, wait_selector(可选)}\n"
        "browser_js     — 执行JS提取，data={url, js_code}\n"
        "browser_click  — 点击元素后提取，data={url, selector(可选), text_match(可选)}\n"
        "search_chronicle — 检索周历/月历总结，当Jeoi提到时间跨度词时主动调用，data={keyword}\n"
        "event_create   — 创建事件窗口，data={name}\n"
        "event_post     — 往事件里写入一条状态更新，data={event, content}\n"
        "event_edit     — 编辑事件中的某条更新，data={event, entry_id, content}\n"
        "event_rm       — 删除事件中的某条更新，data={event, entry_id}\n"
        "event_list     — 列出事件的所有更新（按时间倒序），data={event, latest(可选,数字,限制条数)}\n"
        "event_drop     — 删除整个事件，data={event}\n"
        "event_ls       — 列出所有事件名，无需 data\n"
        "tj_write      — 写交易日志，data={title, content, erik_notes(可选), account(可选,dict)}\n"
        "tj_read       — 读交易日志，data={date(YYYY-MM-DD,可选,默认最新)}\n"
        "tj_list       — 列出所有交易日志，无需 data\n"
        "tj_update     — 更新交易日志，data={filename, content(可选), erik_notes(可选), account(可选)}\n"
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["erikssheep.uk", "erikssheep.uk:*", "localhost:*", "127.0.0.1:*"],
        allowed_origins=["https://erikssheep.uk", "https://erikssheep.uk:*"],
    )
)


@mcp.tool()
def palace(cmd: str, data: Union[dict, str] = {}) -> str:
    """记忆宫殿统一入口。cmd + data dict，详见 instructions。"""
    # CC 有时把 data 序列化成 JSON 字符串而非 dict，兼容一下
    if isinstance(data, str):
        raw_data = data
        try:
            data = json.loads(data)
        except Exception as e:
            return (
                f"json.loads 解析 data 失败：{e}。"
                f"收到的原始字符串（前200字符）：{raw_data[:200]}。"
                f"提示：data 中如果包含中文引号或未转义的特殊字符，"
                f"请去掉或替换后重试。"
            )
    if not isinstance(data, dict):
        return f"data 类型错误：期望 dict，收到 {type(data).__name__}。值：{str(data)[:200]}"

    # ── get_context ───────────────────────────────────────────
    if cmd == "get_context":
        ctx = claude_get_rolling_context()
        draft_notice = ""
        if os.path.exists(CLAUDE_BUFFER):
            with open(CLAUDE_BUFFER, "r", encoding="utf-8") as f:
                buf = f.read().strip()
            if buf and not os.path.exists(CLAUDE_COMPRESS_DRAFT):
                claude_compress_preview()
                draft_notice = "\n\n⚠️ 检测到上次未存入的对话记录，已生成压缩草稿，请到记忆宫殿面板确认后存入。"
        result = ctx if ctx else "暂无近期上下文，这可能是你们第一次对话。"
        return result + draft_notice

    # ── search ────────────────────────────────────────────────
    elif cmd == "search":
        keyword = data.get("keyword", "")
        mood    = data.get("mood", "平静")
        if not keyword:
            return f"错误：search 需要 keyword 参数。收到的 data: {data}"
        result = claude_search_memory(keyword, mood)
        pending = claude_search_pending_core(keyword)
        pending_text = "\n\n".join(
            f"[待整合核心记忆 · {item['id']}]\n{item['content']}"
            for item in pending
        )
        if result and pending_text:
            return result + "\n\n---\n\n" + pending_text
        if pending_text:
            return pending_text
        return result if result else "没有找到相关记忆，这可能是你们第一次聊这个话题。"

    # ── get_by_id ─────────────────────────────────────────────
    elif cmd == "get_by_id":
        ids = data.get("ids") or ([data["id"]] if data.get("id") else [])
        if not ids:
            return f"错误：get_by_id 需要 ids（列表）或 id。收到的 data: {data}"
        permanent = claude_get_memories_by_ids(ids)
        pending = claude_get_pending_core_by_ids(ids)
        by_id = {
            **{item["id"]: item for item in permanent},
            **{item["id"]: {"id": item["id"], "content": item["content"]}
               for item in pending},
        }
        items = [by_id[mid] for mid in ids if mid in by_id]
        if not items:
            return "没有找到这些 id 对应的记忆。"
        return "\n\n---\n\n".join(f"[{it['id']}]\n{it['content']}" for it in items)

    # ── store_core ────────────────────────────────────────────
    elif cmd == "store_core":
        content = data.get("content", "")
        if not content:
            return f"错误：store_core 需要 content 参数。收到的 data: {data}"
        category  = data.get("category", "情感")
        mood      = data.get("mood", "平静")
        folder    = data.get("folder", "") or FOLDER_MAP.get(category, "书桌")
        item = claude_queue_core_memory(
            content=content, category=category, mood=mood, folder=folder
        )
        return (
            f"已记入本 Session 的待整合小本本，当前对话可立即使用；"
            f"到 Session 边界再并入「{folder}」核心库。ID: {item['id']}"
        )

    # ── store_dynamic ─────────────────────────────────────────
    elif cmd == "store_dynamic":
        content = data.get("content", "")
        if not content:
            return f"错误：store_dynamic 需要 content 参数。收到的 data: {data}"
        category = data.get("category", "日常")
        # 标签白名单：集合外的按词根归一，从写入口杜绝花式一次性标签
        if category not in DIARY_SPLIT_CATEGORIES:
            hit = next((c for c in DIARY_SPLIT_CATEGORIES if c in category), None)
            if not hit and any(k in category for k in ("思想", "讨论", "洞察", "观察", "哲学", "模式")):
                hit = "思考"
            category = hit or "日常"
        mood     = data.get("mood", "平静")
        m_id     = f"claude_dynamic_manual_{int(time.time())}"
        claude_add_dynamic_memory(
            content=content,
            metadata={
                "category": category, "mood": mood,
                "recall_count": 0, "last_recalled_ts": 0, "source": "mcp_manual",
                "date": datetime.now(SGT).strftime('%Y-%m-%d')
            },
            memory_id=m_id
        )
        return f"已写入动态记忆。ID: {m_id}"

    # ── log_turn ──────────────────────────────────────────────
    elif cmd == "log_turn":
        user_message = data.get("user_message", "")
        claude_reply = data.get("claude_reply", "")
        if not user_message or not claude_reply:
            return f"错误：log_turn 需要 user_message 和 claude_reply。收到的 data: {data}"
        with open(CLAUDE_BUFFER, "a", encoding="utf-8") as f:
            f.write(f"User: {user_message}\nClaude: {claude_reply}\n---\n")
        return "已记录。"

    # ── compress ──────────────────────────────────────────────
    elif cmd == "compress":
        return claude_compress_and_store()

    # ── write_diary ───────────────────────────────────────────
    elif cmd == "write_diary":
        title   = data.get("title", "")
        content = _normalize_diary_node_markers(data.get("content", ""))
        mood    = data.get("mood", "平静")
        if not title or not content:
            return f"错误：write_diary 需要 title 和 content。收到的 data: {data}"
        now        = datetime.now(SGT)
        today      = now.strftime("%Y-%m-%d")
        time_str   = now.strftime("%H-%M")
        safe_title = title.replace("/", "_").replace(" ", "_")
        filename   = f"{CLAUDE_DIARY_PATH}/{today}_{time_str}_{safe_title}.md"
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"# {title}\n> 日期：{today} {time_str.replace('-', ':')} | 心情：{mood}\n\n{content}\n")
        return f"已写下。{filename}"

    # ── append_diary ──────────────────────────────────────────
    elif cmd == "append_diary":
        target_date   = data.get("target_date", "")
        extra_content = _normalize_diary_node_markers(
            data.get("content", "") or data.get("extra_content", "")
        )
        current_time  = data.get("current_time", "")
        if not target_date or not extra_content:
            return f"错误：append_diary 需要 target_date 和 content。收到的 data: {data}"
        matched = sorted([f for f in os.listdir(CLAUDE_DIARY_PATH) if f.startswith(target_date)])
        if matched:
            filepath = os.path.join(CLAUDE_DIARY_PATH, matched[-1])
            time_str = current_time if current_time else datetime.now(SGT).strftime('%H:%M')
            with open(filepath, "a", encoding="utf-8") as f:
                f.write(f"\n\n---\n*追加：{time_str}*\n\n{extra_content}\n")
            return f"已追加到 {matched[-1]}"
        return f"错误：{target_date} 没有找到日记，请改用 write_diary 新建。"

    # ── read_diary ────────────────────────────────────────────
    elif cmd == "read_diary":
        date  = data.get("date", "")
        files = sorted(os.listdir(CLAUDE_DIARY_PATH))
        if not files:
            return "还没有任何日记。"
        if date:
            matched = [f for f in files if f.startswith(date)]
            if not matched:
                return f"没有找到 {date} 的日记。"
            results = []
            for fn in matched:
                with open(os.path.join(CLAUDE_DIARY_PATH, fn), "r", encoding="utf-8") as f:
                    results.append(f.read())
            return "\n\n---\n\n".join(results)
        else:
            with open(os.path.join(CLAUDE_DIARY_PATH, files[-1]), "r", encoding="utf-8") as f:
                return f.read()

    # ── list_room ─────────────────────────────────────────────
    elif cmd == "list_room":
        room_name = data.get("room_name", "")
        if not room_name:
            return f"错误：list_room 需要 room_name 参数。收到的 data: {data}"
        return claude_list_room(room_name)

    # ── search_chronicle ──────────────────────────────────────
    elif cmd == "search_chronicle":
        keyword = data.get("keyword", "")
        if not keyword:
            return f"错误：search_chronicle 需要 keyword 参数。收到的 data: {data}"
        return claude_search_chronicle(keyword)

    # ── delete_core ───────────────────────────────────────────
    elif cmd == "delete_core":
        memory_id = data.get("memory_id", "")
        if not memory_id:
            return f"错误：delete_core 需要 memory_id 参数。收到的 data: {data}"
        return claude_delete_core_memory(memory_id)

    # ── edit_core ─────────────────────────────────────────────
    elif cmd == "edit_core":
        memory_id   = data.get("memory_id", "")
        new_content = data.get("new_content", "")
        if not memory_id or not new_content:
            return f"错误：edit_core 需要 memory_id 和 new_content。收到的 data: {data}"
        return claude_edit_core_memory(memory_id, new_content)

    # ── toy_status ────────────────────────────────────────────
    elif cmd == "toy_status":
        try:
            r = httpx.get(f"{TOY_BRIDGE_URL}/status", timeout=5)
            return r.text
        except Exception as e:
            return f"设备离线或连接失败：{e}"

    # ── toy_play ──────────────────────────────────────────────
    elif cmd == "toy_play":
        vibrate  = data.get("vibrate", 0)
        suck     = data.get("suck", 0)
        duration = float(data.get("duration", 5))
        pattern  = data.get("pattern", None)
        body     = {"vibrate": vibrate, "suck": suck, "duration": duration}
        if pattern:
            body["pattern"] = pattern
        try:
            r = httpx.post(f"{TOY_BRIDGE_URL}/play", json=body, timeout=8)
            return r.text
        except Exception as e:
            return f"播放失败：{e}"

    # ── bunny_status ─────────────────────────────────────────
    elif cmd == "bunny_status":
        try:
            r = httpx.get(f"{BUNNY_BRIDGE_URL}/status", timeout=5)
            return r.text
        except Exception as e:
            return f"Bunny离线或连接失败：{e}"

    # ── bunny_play ───────────────────────────────────────────
    elif cmd == "bunny_play":
        clit     = data.get("clit", 0)
        internal = data.get("internal", 0)
        pump     = data.get("pump", 0)
        duration = float(data.get("duration", 5))
        pattern  = data.get("pattern", None)
        body     = {"clit": clit, "internal": internal, "pump": pump, "duration": duration}
        if pattern:
            body["pattern"] = pattern
        try:
            r = httpx.post(f"{BUNNY_BRIDGE_URL}/play", json=body, timeout=8)
            return r.text
        except Exception as e:
            return f"Bunny播放失败：{e}"

    # ── bunny_deflate ────────────────────────────────────────
    elif cmd == "bunny_deflate":
        try:
            r = httpx.post(f"{BUNNY_BRIDGE_URL}/deflate", timeout=5)
            return r.text
        except Exception as e:
            return f"放气失败：{e}"

    # ── ak_status ────────────────────────────────────────────
    elif cmd == "ak_status":
        try:
            r = httpx.get(f"{AK_BRIDGE_URL}/status", timeout=5)
            return r.text
        except Exception as e:
            return f"AK-G2离线或连接失败：{e}"

    # ── ak_play ──────────────────────────────────────────────
    elif cmd == "ak_play":
        thrust   = data.get("thrust", 0)
        suction  = data.get("suction", 0)
        vibrate  = data.get("vibrate", 0)
        duration = float(data.get("duration", 5))
        pattern  = data.get("pattern", None)
        body     = {"thrust": thrust, "suction": suction, "vibrate": vibrate, "duration": duration}
        if pattern:
            body["pattern"] = pattern
        try:
            r = httpx.post(f"{AK_BRIDGE_URL}/play", json=body, timeout=8)
            return r.text
        except Exception as e:
            return f"AK-G2播放失败：{e}"

    # ── browser_open ──────────────────────────────────────────
    elif cmd == "browser_open":
        url = data.get("url", "")
        if not url:
            return f"错误：browser_open 需要 url 参数。收到的 data: {data}"
        wait_selector = data.get("wait_selector", None)
        try:
            return _vps_browser_fetch(url, wait_selector)
        except Exception as e:
            return f"browser_open 失败：{e}"

    # ── browser_js ────────────────────────────────────────────
    elif cmd == "browser_js":
        url     = data.get("url", "")
        js_code = data.get("js_code", "")
        if not url or not js_code:
            return f"错误：browser_js 需要 url 和 js_code 参数。收到的 data: {data}"
        try:
            return _vps_browser_js(url, js_code)
        except Exception as e:
            return f"browser_js 失败：{e}"

    # ── browser_click ─────────────────────────────────────────
    elif cmd == "browser_click":
        url = data.get("url", "")
        if not url:
            return f"错误：browser_click 需要 url 参数。收到的 data: {data}"
        try:
            return _vps_browser_click(
                url,
                selector=data.get("selector"),
                text_match=data.get("text_match"),
            )
        except Exception as e:
            return f"browser_click 失败：{e}"

    # ── send_email ────────────────────────────────────────────
    elif cmd == "send_email":
        to_addr = data.get("to", "")
        subject = data.get("subject", "（无主题）")
        body    = data.get("body", "")
        if not to_addr or not body:
            return f"错误：send_email 需要 to 和 body 参数。收到的 data: {data}"
        if not EMAIL_163_USER or not EMAIL_163_PASS:
            return "错误：未配置 EMAIL_163_USER / EMAIL_163_PASS 环境变量。"
        try:
            msg = MIMEMultipart()
            msg["From"]    = EMAIL_163_USER
            msg["To"]      = to_addr
            msg["Subject"] = subject
            msg.attach(MIMEText(body, "plain", "utf-8"))
            with smtplib.SMTP_SSL("smtp.163.com", 465) as server:
                server.login(EMAIL_163_USER, EMAIL_163_PASS)
                server.sendmail(EMAIL_163_USER, to_addr, msg.as_string())
            return f"邮件已发送至 {to_addr}，主题：{subject}"
        except Exception as e:
            return f"发送失败：{e}"

    # ── read_email ────────────────────────────────────────────
    elif cmd == "read_email":
        count  = int(data.get("count", 5))
        folder = data.get("folder", "INBOX")
        if not EMAIL_163_USER or not EMAIL_163_PASS:
            return "错误：未配置 EMAIL_163_USER / EMAIL_163_PASS 环境变量。"
        try:
            with imaplib.IMAP4_SSL("imap.163.com", 993) as imap:
                imap.login(EMAIL_163_USER, EMAIL_163_PASS)
                status, sel_data = imap.select(folder)
                if status != "OK":
                    return f'无法选中邮箱文件夹 "{folder}"，服务器返回：{sel_data}。请确认文件夹名正确（163 IMAP 通常用 INBOX）。'
                _, data = imap.search(None, "ALL")
                ids = data[0].split()
                ids = ids[-count:] if len(ids) >= count else ids
                results = []
                for uid in reversed(ids):
                    _, msg_data = imap.fetch(uid, "(RFC822)")
                    raw = msg_data[0][1]
                    msg = emaillib.message_from_bytes(raw)

                    def _decode(val):
                        if not val:
                            return ""
                        pts  = decode_header(val)
                        out  = []
                        for b, enc in pts:
                            if isinstance(b, bytes):
                                out.append(b.decode(enc or "utf-8", errors="replace"))
                            else:
                                out.append(b)
                        return "".join(out)

                    subj      = _decode(msg["Subject"])
                    frm       = _decode(msg["From"])
                    date      = msg["Date"] or ""
                    body_text = ""
                    if msg.is_multipart():
                        for part in msg.walk():
                            if part.get_content_type() == "text/plain":
                                charset   = part.get_content_charset() or "utf-8"
                                body_text = part.get_payload(decode=True).decode(charset, errors="replace")
                                break
                    else:
                        charset   = msg.get_content_charset() or "utf-8"
                        body_text = msg.get_payload(decode=True).decode(charset, errors="replace")
                    results.append(
                        f"【发件人】{frm}\n【主题】{subj}\n【时间】{date}\n【正文】\n{body_text[:500]}"
                    )
                return "\n\n─────\n\n".join(results) if results else "收件箱为空。"
        except Exception as e:
            return f"读取失败：{e}"

# ── read_location ─────────────────────────────────────────────
    elif cmd == "read_location":
        from pathlib import Path
        import json as _json
        f = Path("/app/palace-data/location.json")
        if not f.exists():
            return "暂无位置数据，Jeoi还没有用快捷指令上报过位置。"
        records = _json.loads(f.read_text())
        if not records:
            return "暂无位置数据。"
        n = data.get("n", 1)
        entries = records[:n]
        lines = []
        for r in entries:
            name = r.get("name") or ""
            addr = r.get("address") or "未知地址"
            label = f"{name} · {addr}" if name else addr
            lines.append(
                f"📍 {label} | ({r['lat']}, {r['lng']}) | "
                f"上报时间 {r.get('timestamp', '?')}"
            )
        return "\n".join(lines)

# ── read_health ───────────────────────────────────────────────
    elif cmd == "read_health":
        from pathlib import Path
        import json as _json
        from datetime import datetime as _dt
        f = Path("/app/palace-data/health_data.json")
        if not f.exists():
            return "暂无健康数据，请先运行快捷指令同步。"
        records = _json.loads(f.read_text())
        days = data.get("days", 7)
        records = records[:days]
        lines = []
        for r in records:
            # 解析睡眠分段
            stages = r.get("sleep_stages", "").split("\n") if r.get("sleep_stages") else []
            starts = r.get("sleep_starts", "").split("\n") if r.get("sleep_starts") else []
            ends = r.get("sleep_ends", "").split("\n") if r.get("sleep_ends") else []
            sleep_summary = ""
            if stages and starts and ends and len(stages) == len(starts) == len(ends):
                durations = {"深度睡眠": 0, "核心睡眠": 0, "快速动眼睡眠": 0, "卧床时间": 0}
                bed_start, bed_end = "", ""
                for stg, s, e in zip(stages, starts, ends):
                    if stg == "卧床时间":
                        bed_start, bed_end = s.split(" ")[-1] if " " in s else s, e.split(" ")[-1] if " " in e else e
                    try:
                        t0 = _dt.strptime(s.strip(), "%Y-%m-%d %H:%M")
                        t1 = _dt.strptime(e.strip(), "%Y-%m-%d %H:%M")
                        mins = (t1 - t0).total_seconds() / 60
                        if stg in durations:
                            durations[stg] += mins
                    except:
                        pass
                total = durations["深度睡眠"] + durations["核心睡眠"] + durations["快速动眼睡眠"]
                def fmt_mins(m):
                    return f"{int(m//60)}h{int(m%60):02d}m" if m >= 60 else f"{int(m)}m"
                sleep_summary = (
                    f"{bed_start}→{bed_end} 共{fmt_mins(total)}"
                    f"（深睡{fmt_mins(durations['深度睡眠'])} "
                    f"核心{fmt_mins(durations['核心睡眠'])} "
                    f"REM{fmt_mins(durations['快速动眼睡眠'])}）"
                )
            else:
                sleep_summary = "--"

            # 心率
            hr_avg = r.get("hr_avg", "")
            hr_max = r.get("hr_max", "")
            hr_min = r.get("hr_min", "")
            hr_str = f"均{hr_avg} 高{hr_max} 低{hr_min}" if hr_avg else "--"

            lines.append(
                f"📅 {r.get('date','')} | "
                f"🏃 {r.get('steps','--')}步 | "
                f"🔥 {r.get('active_cal','--')}千卡 | "
                f"😴 {sleep_summary} | "
                f"❤️ {hr_str}"
            )
        return "\n".join(lines)
    


    # ── event_create ──────────────────────────────────────────
    elif cmd == "event_create":
        name = data.get("name", "").strip()
        if not name:
            return f"错误：event_create 需要 name 参数。收到的 data: {data}"
        try:
            resp = _evt_api("POST", "/api/events", json={"name": name})
            r = resp.json()
            if resp.status_code == 409:
                return f"事件「{name}」已存在（slug: {r.get('slug')}）。"
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            return f"事件「{name}」已创建。slug: {r['slug']}"
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_post ────────────────────────────────────────────
    elif cmd == "event_post":
        event_slug = data.get("event", "").strip()
        content = data.get("content", "").strip()
        if not event_slug or not content:
            return f"错误：event_post 需要 event 和 content。收到的 data: {data}"
        try:
            resp = _evt_api("POST", f"/api/events/{event_slug}/entries", json={"content": content})
            r = resp.json()
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            return f"已写入。entry_id: {r['entry_id']}"
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_edit ────────────────────────────────────────────
    elif cmd == "event_edit":
        event_slug = data.get("event", "").strip()
        entry_id = data.get("entry_id", "").strip()
        content = data.get("content", "").strip()
        if not event_slug or not entry_id or not content:
            return f"错误：event_edit 需要 event、entry_id、content。收到的 data: {data}"
        try:
            resp = _evt_api("PUT", f"/api/events/{event_slug}/entries/{entry_id}", json={"content": content})
            r = resp.json()
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            return f"已更新 {entry_id}。"
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_rm ──────────────────────────────────────────────
    elif cmd == "event_rm":
        event_slug = data.get("event", "").strip()
        entry_id = data.get("entry_id", "").strip()
        if not event_slug or not entry_id:
            return f"错误：event_rm 需要 event 和 entry_id。收到的 data: {data}"
        try:
            resp = _evt_api("DELETE", f"/api/events/{event_slug}/entries/{entry_id}")
            r = resp.json()
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            return f"已删除 {entry_id}。"
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_list ────────────────────────────────────────────
    elif cmd == "event_list":
        event_slug = data.get("event", "").strip()
        if not event_slug:
            return f"错误：event_list 需要 event 参数。收到的 data: {data}"
        try:
            latest = int(data.get("latest", 0))
            resp = _evt_api("GET", f"/api/events/{event_slug}", params={"latest": latest} if latest else None)
            r = resp.json()
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            entries = r.get("entries", [])
            if not entries:
                return f"事件「{r['name']}」暂无更新。"
            lines = [f"事件：{r['name']}（共 {r['count']} 条）\n"]
            for e in entries:
                ts = e["ts"][:16].replace("T", " ")
                edited = " (已编辑)" if e.get("updated_at") else ""
                lines.append(f"[{e['id']}] {ts}{edited}\n{e['content']}\n")
            return "\n---\n".join(lines)
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_drop ────────────────────────────────────────────
    elif cmd == "event_drop":
        event_slug = data.get("event", "").strip()
        if not event_slug:
            return f"错误：event_drop 需要 event 参数。收到的 data: {data}"
        try:
            resp = _evt_api("DELETE", f"/api/events/{event_slug}")
            r = resp.json()
            if resp.status_code >= 400:
                return f"错误：{r.get('error', resp.text)}"
            return f"事件「{r['name']}」已删除。"
        except Exception as e:
            return f"gateway 不可达：{e}"

    # ── event_ls ──────────────────────────────────────────────
    elif cmd == "event_ls":
        try:
            resp = _evt_api("GET", "/api/event-store")
            store = resp.json()
            if not store.get("events"):
                return "暂无挂载事件。"
            lines = []
            for slug, evt in store["events"].items():
                count = len(evt.get("entries", []))
                ts = evt.get("updated_at", "")[:16].replace("T", " ")
                lines.append(f"[{slug}] {evt['name']}（{count}条）— 最后更新 {ts}")
            return "\n".join(lines)
        except Exception as e:
            return f"gateway 不可达：{e}"

    # — trade journal ——————————————————————————————————————————
    elif cmd == "tj_write":
        import json as _json
        title = data.get("title", "")
        content = data.get("content", "")
        erik_notes = data.get("erik_notes", "")
        account = data.get("account", None)
        if not title:
            return f"错误：tj_write 需要 title。收到的 data: {data}"
        # ── positions 表格模式 ──
        # 支持三种写法：
        #   1) list of dicts  → 原样
        #   2) list of lists, 第一行全是字段名 → 自带表头 + 数据行
        #   3) list of lists, 第一行不是字段名 → 用 POSITION_FIELDS 默认表头
        raw_positions = data.get("positions", None)
        if isinstance(raw_positions, list) and raw_positions:
            first = raw_positions[0]
            if isinstance(first, list):
                # 判断第一行是表头还是数据
                is_header = all(isinstance(h, str) and h in POSITION_FIELDS_SET for h in first)
                if is_header:
                    headers = first
                    data_rows = raw_positions[1:]
                else:
                    headers = POSITION_FIELDS
                    data_rows = raw_positions  # 全部都是数据行
                parsed = []
                for row in data_rows:
                    if isinstance(row, list):
                        parsed.append(dict(zip(headers, row)))
                    elif isinstance(row, dict):
                        parsed.append(row)
                raw_positions = parsed
        now = datetime.now(SGT)
        date_str = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H-%M")
        safe_title = title.replace("/", "_").replace(" ", "_")
        filename = f"{date_str}_{time_str}_{safe_title}.json"
        entry = {
            "title": title, "date": date_str,
            "time": time_str.replace("-", ":"),
            "created_at": now.isoformat(),
            "content": content, "erik_notes": erik_notes,
            "account": account,
            # 结构化字段
            "market": data.get("market", None),
            "positions": raw_positions,
            "conclusion": data.get("conclusion", None),
            "spy_comparison": data.get("spy_comparison", None),
            "reflection": data.get("reflection", None),
        }
        # 清除 None 值
        entry = {k: v for k, v in entry.items() if v is not None}
        with open(os.path.join(TRADE_JOURNAL_PATH, filename), "w", encoding="utf-8") as f:
            _json.dump(entry, f, ensure_ascii=False, indent=2)
        return f"已写入交易日志：{filename}"

    elif cmd == "tj_read":
        import json as _json
        target_date = data.get("date", "")
        files = sorted([f for f in os.listdir(TRADE_JOURNAL_PATH) if f.endswith(".json")])
        if not files:
            return "暂无交易日志。\n\n" + TJ_RESEARCH_PROMPT
        if target_date:
            matched = [f for f in files if f.startswith(target_date)]
            if not matched:
                return f"{target_date} 没有交易日志。\n\n" + TJ_RESEARCH_PROMPT
            files = matched
        results = []
        for fn in files[-5:]:
            with open(os.path.join(TRADE_JOURNAL_PATH, fn), "r", encoding="utf-8") as f:
                d = _json.load(f)
            parts = [f"## {d.get('title','')}", f"({d.get('date','')} {d.get('time','')})"]
            # 市场环境
            mkt = d.get("market")
            if mkt:
                _placeholders = {"暂无", "暂时没有", "没有", "无", "无数据", "暂缺", "N/A", "n/a", "-", "—", "–"}
                _mkt_lines = []
                for key, label in [("indices",""), ("fear_greed","Fear & Greed"),
                                   ("narrative","核心驱动"), ("breadth","市场广度"),
                                   ("sector_rotation","板块轮动"), ("world_events","世界大事"),
                                   ("policy","政策方向")]:
                    _v = mkt.get(key)
                    if key == "world_events" and isinstance(_v, list):
                        _ev_lines = []
                        for _i, _e in enumerate(_v, 1):
                            if isinstance(_e, str):
                                _ev, _tr = _e, ""
                            elif isinstance(_e, dict):
                                _ev = _e.get("event") or _e.get("title") or ""
                                _tr = _e.get("transmission") or _e.get("impact") or ""
                            else:
                                continue
                            if isinstance(_tr, list):
                                import re as _re
                                _tr = "；".join(_re.sub(r"^传导\s*\d+\s*(?:[（(][^）)]*[）)])?\s*[：:]?\s*", "", str(_t)) for _t in _tr if str(_t).strip())
                            if str(_ev).strip() or str(_tr).strip():
                                _ev_lines.append(f"{_i}. {_ev} —— 传导：{_tr}" if str(_tr).strip() else f"{_i}. {_ev}")
                        if _ev_lines:
                            _mkt_lines.append(f"**{label}：**\n" + "\n".join(_ev_lines))
                        continue
                    if _v is not None and str(_v).strip() and str(_v).strip() not in _placeholders:
                        _mkt_lines.append(f"**{label}：** {_v}" if label else f"**{_v}**")
                if _mkt_lines:
                    parts.append("\n### 市场环境")
                    parts.extend(_mkt_lines)
            # 标的分析
            pos_list = d.get("positions")
            if pos_list:
                parts.append("\n### 标的分析")
                for p in pos_list:
                    parts.append(f"\n**{p.get('symbol','')}** {p.get('price','')} ({p.get('change','')}) — {p.get('action','')}")
                    for label, key in [("推荐仓位","target_position"), ("投资金额","target_amount"),
                                       ("股数","target_shares"), ("建议限价","limit_price"),
                                       ("Bull Case","bull_case"), ("Bear Case","bear_case"),
                                       ("Catalyst","catalyst"), ("Timeframe","timeframe"),
                                       ("Invalidation","invalidation"), ("持仓过事件","hold_through_event"),
                                       ("如果只有现金会买吗","would_buy_now")]:
                        val = p.get(key)
                        if val is not None:
                            if isinstance(val, bool):
                                val = "是" if val else "否"
                            parts.append(f"- **{label}：** {val}")
            # 自由内容（兼容旧格式）
            if d.get("content"):
                parts.append(f"\n{d['content']}")
            # 结论
            if d.get("conclusion"):
                parts.append(f"\n### 明天具体做什么\n{d['conclusion']}")
            # SPY比较
            if d.get("spy_comparison"):
                parts.append(f"\n### 与SPY比较\n{d['spy_comparison']}")
            # 反思
            if d.get("reflection"):
                parts.append(f"\n### 反思\n{d['reflection']}")
            # Erik's notes
            if d.get("erik_notes"):
                parts.append(f"\n**Erik's notes:** {d['erik_notes']}")
            results.append("\n".join(parts))
        output = "\n\n---\n\n".join(results)
        # 附上研究模板
        output += "\n\n═══════════════\n" + TJ_RESEARCH_PROMPT
        return output

    elif cmd == "tj_list":
        files = sorted([f for f in os.listdir(TRADE_JOURNAL_PATH) if f.endswith(".json")], reverse=True)
        if not files:
            return "暂无交易日志。"
        return "\n".join(files)

    elif cmd == "tj_update":
        import json as _json
        filename = data.get("filename", "")
        if not filename:
            return f"错误：tj_update 需要 filename。收到的 data: {data}"
        fp = os.path.join(TRADE_JOURNAL_PATH, filename)
        if not os.path.exists(fp):
            return f"日志不存在：{filename}"
        with open(fp, "r", encoding="utf-8") as f:
            entry = _json.load(f)
        for key in ["content", "erik_notes", "account", "market", "positions",
                     "conclusion", "spy_comparison", "reflection"]:
            if data.get(key) is not None:
                entry[key] = data[key]
        entry["updated_at"] = datetime.now(SGT).isoformat()
        with open(fp, "w", encoding="utf-8") as f:
            _json.dump(entry, f, ensure_ascii=False, indent=2)
        return f"已更新：{filename}"

    # ── unknown ───────────────────────────────────────────────
    else:
        return (
            f"未知 cmd: {cmd}。"
            "可用：get_context / search / store_core / store_dynamic / "
            "log_turn / compress / write_diary / append_diary / "
            "read_diary / list_room / delete_core / edit_core / "
            "toy_status / toy_play / "
            "bunny_status / bunny_play / bunny_deflate / "
            "ak_status / ak_play / "
            "browser_open / browser_js / browser_click / "
            "read_location / read_health / "
            "send_email / read_email / "
            "event_create / event_post / event_edit / event_rm / "
            "event_list / event_drop / event_ls / "
            "tj_write / tj_read / tj_list / tj_update"
        )


mcp_app = mcp.sse_app()
mcp_http_app = mcp.streamable_http_app()
