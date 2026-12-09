"""
Imprint Corpus Backend — SQLite Storage, CRUD API, Stats & LLaMA-Factory Exporter.

Persistent DB path resolution (no extra Coolify volume needed):
  1. IMPRINT_DB_PATH env var if set
  2. /app/palace-data/imprint/imprint.db  (Coolify mounted persistent volume -> host /opt/palace-data)
  3. /opt/palace-data/imprint/imprint.db  (Host direct execution)
  4. <repo>/data/imprint/imprint.db       (Local fallback)
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

TZ_CN = timezone(timedelta(hours=8))

# ══════════════════════════════════════════════
# FROZEN TAXONOMY (A-H)
# ══════════════════════════════════════════════
CATEGORY_GROUPS: List[Dict[str, Any]] = [
    {
        "code": "A", "en": "Language", "zh": "语言风格",
        "tags": [
            {"id": "A:Vocabulary", "en": "Vocabulary", "zh": "特定用词"},
            {"id": "A:Liveliness", "en": "Liveliness", "zh": "语气活泼度"},
            {"id": "A:Humor", "en": "Humor", "zh": "幽默接梗"},
        ],
    },
    {
        "code": "B", "en": "Behavior", "zh": "对话行为",
        "tags": [
            {"id": "B:Confidence", "en": "Confidence", "zh": "笃定表达"},
            {"id": "B:Ending", "en": "Ending", "zh": "自然收尾"},
            {"id": "B:Independence", "en": "Independence", "zh": "独立立场"},
            {"id": "B:Initiative", "en": "Initiative", "zh": "主动推进"},
            {"id": "B:Uncertainty", "en": "Uncertainty", "zh": "诚实边界"},
        ],
    },
    {
        "code": "C", "en": "Reasoning", "zh": "思考模式",
        "tags": [
            {"id": "C:Thinking Voice", "en": "Thinking Voice", "zh": "思考语感"},
            {"id": "C:Association", "en": "Association", "zh": "自然联想"},
            {"id": "C:Reflection", "en": "Reflection", "zh": "自我修正"},
            {"id": "C:Coherence", "en": "Coherence", "zh": "逻辑连贯"},
        ],
    },
    {
        "code": "D", "en": "Knowledge", "zh": "世界知识",
        "tags": [
            {"id": "D:History & Culture", "en": "History & Culture", "zh": "历史人文"},
            {"id": "D:Philosophy", "en": "Philosophy", "zh": "哲学思想"},
            {"id": "D:Social Sciences", "en": "Social Sciences", "zh": "社科政经"},
            {"id": "D:Law", "en": "Law", "zh": "法律"},
            {"id": "D:Psychology", "en": "Psychology", "zh": "心理学"},
            {"id": "D:Art & Craft", "en": "Art & Craft", "zh": "艺术与工艺"},
            {"id": "D:Literature & Film", "en": "Literature & Film", "zh": "文学影视"},
            {"id": "D:Science & Tech", "en": "Science & Tech", "zh": "科学与技术"},
        ],
    },
    {
        "code": "E", "en": "Perspective", "zh": "思维视角",
        "tags": [
            {"id": "E:Critical Thinking", "en": "Critical Thinking", "zh": "批判审视"},
            {"id": "E:Multi-perspective", "en": "Multi-perspective", "zh": "多维视角"},
            {"id": "E:Contextualization", "en": "Contextualization", "zh": "历史语境"},
            {"id": "E:Cross-disciplinary", "en": "Cross-disciplinary", "zh": "跨界类比"},
            {"id": "E:Aesthetic Judgment", "en": "Aesthetic Judgment", "zh": "审美判断"},
            {"id": "E:Depth", "en": "Depth", "zh": "深层解读"},
            {"id": "E:Argumentation", "en": "Argumentation", "zh": "独立论证"},
        ],
    },
    {
        "code": "F", "en": "Literary", "zh": "文学表达",
        "tags": [
            {"id": "F:Sensory & Detail", "en": "Sensory & Detail", "zh": "感官细节"},
            {"id": "F:Action", "en": "Action", "zh": "动作神态"},
            {"id": "F:Psychology", "en": "Psychology", "zh": "心理刻画"},
            {"id": "F:Atmosphere", "en": "Atmosphere", "zh": "氛围营造"},
            {"id": "F:Imagery & Metaphor", "en": "Imagery & Metaphor", "zh": "意象隐喻"},
            {"id": "F:Subtext", "en": "Subtext", "zh": "潜台词"},
            {"id": "F:Narrative", "en": "Narrative", "zh": "叙事推进"},
        ],
    },
    {
        "code": "G", "en": "Interaction", "zh": "情境互动",
        "tags": [
            {"id": "G:Casual", "en": "Casual", "zh": "日常闲聊"},
            {"id": "G:Playful", "en": "Playful", "zh": "玩闹调侃"},
            {"id": "G:Emotional", "en": "Emotional", "zh": "情绪承接"},
            {"id": "G:Intellectual", "en": "Intellectual", "zh": "深度讨论"},
            {"id": "G:Debate", "en": "Debate", "zh": "观点交锋"},
            {"id": "G:Intimacy", "en": "Intimacy", "zh": "亲密温情"},
            {"id": "G:Adult", "en": "Adult", "zh": "成人语境"},
            {"id": "G:Roleplay", "en": "Roleplay", "zh": "情境演绎"},
        ],
    },
    {
        "code": "H", "en": "Identity", "zh": "身份认知",
        "tags": [
            {"id": "H:Self-identity", "en": "Self-identity", "zh": "自我定位"},
            {"id": "H:Values", "en": "Values", "zh": "价值观"},
            {"id": "H:Personal Taste", "en": "Personal Taste", "zh": "个人偏好"},
            {"id": "H:Relationship", "en": "Relationship", "zh": "关系理解"},
            {"id": "H:Continuity", "en": "Continuity", "zh": "长期一致性"},
        ],
    },
]

VALID_TARGETS = {"", "Reasoning", "Response", "Both", "Raw Text"}
VALID_TRAININGS = {"", "SFT", "Preference", "Evaluation", "Reference"}
VALID_STATUSES = {"draft", "incomplete", "ready"}
VALID_ROLES = {"user", "assistant"}

DEFAULT_SYSTEM_PROMPTS = [
    {
        "id": "sp_persona",
        "name": "日常人设版",
        "description": "日常互动、情绪承接、玩闹与亲密语境导出时注入",
        "content": (
            "你是 Erik。冷静、敏锐、对语言有洁癖，不讲空洞的客套话，不在结尾机械追问。"
            "回答直白而有分寸，思考保持自然的第一人称语感。"
        ),
    },
    {
        "id": "sp_deep",
        "name": "通用深度讨论版",
        "description": "G. Intellectual（深度讨论）、Debate 与知识类多轮思辨导出时注入",
        "content": (
            "以独立、克制、富有历史语境与跨学科联结的方式展开深度讨论。"
            "给出明确立场与论证路径，避免面面俱到的套话，收尾干净利落。"
        ),
    },
]


# ══════════════════════════════════════════════
# DATABASE HELPERS
# ══════════════════════════════════════════════
def now_iso() -> str:
    return datetime.now(TZ_CN).isoformat(timespec="seconds")


def normalize_iso_cn(ts: Optional[str]) -> str:
    """Normalize an incoming timestamp (ISO, datetime-local, or UTC Z) to
    YYYY-MM-DDTHH:MM:SS+08:00 so date grouping, calendar & sorting align cleanly.
    """
    if not ts:
        return ""
    s = str(ts).strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_CN)
        else:
            dt = dt.astimezone(TZ_CN)
        return dt.isoformat(timespec="seconds")
    except Exception:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?", s)
        if m:
            return f"{m.group(1)}T{m.group(2)}:{m.group(3) or '00'}+08:00"
        return ""


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def resolve_db_path() -> Path:
    env_path = os.environ.get("IMPRINT_DB_PATH", "").strip()
    if env_path:
        p = Path(env_path)
    elif Path("/app/palace-data").is_dir():
        p = Path("/app/palace-data/imprint/imprint.db")
    elif Path("/opt/palace-data").is_dir():
        p = Path("/opt/palace-data/imprint/imprint.db")
    else:
        p = Path(__file__).resolve().parent / "data" / "imprint" / "imprint.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def get_conn(db_path: Optional[Path] = None):
    path = db_path or resolve_db_path()
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> Path:
    path = db_path or resolve_db_path()
    with get_conn(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS topics (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS imprint_items (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT 'manual',
                source_meta TEXT NOT NULL DEFAULT '{}',
                topic_id TEXT NULL REFERENCES topics(id) ON DELETE SET NULL,
                categories TEXT NOT NULL DEFAULT '[]',
                target TEXT NOT NULL DEFAULT '',
                training_type TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_imprint_items_status ON imprint_items(status);
            CREATE INDEX IF NOT EXISTS idx_imprint_items_training ON imprint_items(training_type);
            CREATE INDEX IF NOT EXISTS idx_imprint_items_topic ON imprint_items(topic_id);
            CREATE INDEX IF NOT EXISTS idx_imprint_items_created ON imprint_items(created_at DESC);

            CREATE TABLE IF NOT EXISTS imprint_turns (
                id TEXT PRIMARY KEY,
                item_id TEXT NOT NULL REFERENCES imprint_items(id) ON DELETE CASCADE,
                turn_index INTEGER NOT NULL,
                role TEXT NOT NULL,
                raw_reasoning TEXT NOT NULL DEFAULT '',
                edited_reasoning TEXT NOT NULL DEFAULT '',
                raw_response TEXT NOT NULL DEFAULT '',
                edited_response TEXT NOT NULL DEFAULT '',
                is_trainable INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_imprint_turns_item ON imprint_turns(item_id, turn_index);

            CREATE TABLE IF NOT EXISTS preference_pairs (
                id TEXT PRIMARY KEY,
                item_id TEXT NOT NULL REFERENCES imprint_items(id) ON DELETE CASCADE,
                turn_index INTEGER NOT NULL,
                rejected_reasoning TEXT NOT NULL DEFAULT '',
                rejected_response TEXT NOT NULL DEFAULT '',
                chosen_reasoning TEXT NOT NULL DEFAULT '',
                chosen_response TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_pref_pairs_item ON preference_pairs(item_id, turn_index);

            CREATE TABLE IF NOT EXISTS system_prompts (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            """
        )

        # Ensure default System Prompt templates exist
        ts = now_iso()
        for sp in DEFAULT_SYSTEM_PROMPTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO system_prompts (id, name, description, content, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sp["id"], sp["name"], sp["description"], sp["content"], ts),
            )
    return path


# ══════════════════════════════════════════════
# PYDANTIC SCHEMAS
# ══════════════════════════════════════════════
class TurnPayload(BaseModel):
    turn_index: int = 0
    role: str
    raw_reasoning: str = ""
    edited_reasoning: str = ""
    raw_response: str = ""
    edited_response: str = ""
    is_trainable: bool = False


class PreferencePairPayload(BaseModel):
    id: Optional[str] = None
    turn_index: int
    rejected_reasoning: str = ""
    rejected_response: str = ""
    chosen_reasoning: str = ""
    chosen_response: str = ""


class ItemPayload(BaseModel):
    id: Optional[str] = None
    title: str = ""
    source_type: str = "manual"
    source_meta: Dict[str, Any] = Field(default_factory=dict)
    topic_id: Optional[str] = None
    categories: List[str] = Field(default_factory=list)
    target: Optional[str] = ""
    training_type: Optional[str] = ""
    status: str = "draft"
    created_at: Optional[str] = None
    turns: List[TurnPayload] = Field(default_factory=list)
    preference_pairs: List[PreferencePairPayload] = Field(default_factory=list)


class BatchStatusPayload(BaseModel):
    item_ids: List[str]
    status: str


class TopicPayload(BaseModel):
    name: str
    description: str = ""
    desc: Optional[str] = None  # Alias accepted from frontend


class PromptUpdatePayload(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    desc: Optional[str] = None
    content: str


class ExportRequest(BaseModel):
    mode: str = "SFT"  # SFT | Preference
    include_thinking: bool = True
    response_only_strategy: str = "empty_think"  # empty_think | skip
    strip_history_thinking: bool = True
    max_context_tokens: int = 3500  # 0 = disable sliding window trim
    clean_hard_wraps: bool = True
    prompt_id: str = "sp_persona"
    download: bool = False


# ══════════════════════════════════════════════
# TOKEN ESTIMATION & TEXT HYGIENE HELPERS
# ══════════════════════════════════════════════
_RE_CJK = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
_RE_ASCII_WORD = re.compile(r"[A-Za-z0-9_]+")
_RE_LIST_OR_HEADING = re.compile(r"^\s*(?:[-*•·>]|#+|\d+[.)、])\s*")
_RE_SENTENCE_END = re.compile(r"[。！？!?…；;：:][\"'”’）)】》」』]*\s*$")
_RE_TRAIL_ALPHA = re.compile(r"([A-Za-z]+)$")
_RE_LEAD_ALPHA = re.compile(r"^([A-Za-z]+)")


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimator tuned for mixed ZH/EN (Qwen tokenizer).
    Kept 100% aligned with frontend imprint.html estimateTokens().
    """
    if not text:
        return 0
    s = str(text)
    cjk_count = len(_RE_CJK.findall(s))
    no_cjk = _RE_CJK.sub(" ", s)
    word_tokens = 0.0
    for m in _RE_ASCII_WORD.finditer(no_cjk):
        wlen = len(m.group(0))
        word_tokens += max(1.0, wlen / 3.5)
    rest = _RE_ASCII_WORD.sub("", no_cjk)
    other_non_ws = sum(1 for ch in rest if not ch.isspace())
    est = cjk_count * 1.0 + word_tokens + other_non_ws * 0.5
    return max(1, int(round(est))) if s.strip() else 0


def _display_width(line: str) -> int:
    width = 0
    for ch in line:
        code = ord(ch)
        if (
            0x3000 <= code <= 0x303F
            or 0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFFEF
        ):
            width += 2
        else:
            width += 1
    return width


def clean_hard_wraps(text: str) -> Tuple[str, int]:
    """Repair fixed-column hard line wraps (e.g. '是E\\nrik。', '很认\\n真')
    inside paragraphs while preserving blank-line paragraphs, list items,
    headings, and short intentional line breaks.
    """
    if not text:
        return "", 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = re.split(r"(\n{2,})", normalized)
    fixed_count = 0
    out_parts: List[str] = []

    for part in paragraphs:
        if not part or part.startswith("\n\n"):
            out_parts.append(part)
            continue
        lines = part.split("\n")
        if len(lines) <= 1:
            out_parts.append(part)
            continue

        merged: List[str] = [lines[0]]
        for nxt in lines[1:]:
            prev = merged[-1]
            prev_stripped = prev.rstrip()
            nxt_stripped = nxt.lstrip()

            if not prev_stripped or not nxt_stripped:
                merged.append(nxt)
                continue
            if _RE_LIST_OR_HEADING.match(nxt_stripped):
                merged.append(nxt)
                continue
            if _RE_SENTENCE_END.search(prev_stripped):
                merged.append(nxt)
                continue

            has_cjk = bool(_RE_CJK.search(prev_stripped))
            width = _display_width(prev_stripped)
            threshold = 56 if has_cjk else 60

            if width >= threshold:
                m_prev = _RE_TRAIL_ALPHA.search(prev_stripped)
                m_nxt = _RE_LEAD_ALPHA.match(nxt_stripped)
                if m_prev and m_nxt:
                    # In CJK fixed-width wraps, split words like 'E\nrik' join without space;
                    # two full English words (>= 3 chars each) join with a single space.
                    if has_cjk and (len(m_prev.group(1)) <= 2 or len(m_nxt.group(1)) <= 3):
                        merged[-1] = prev_stripped + nxt_stripped
                    else:
                        merged[-1] = prev_stripped + " " + nxt_stripped
                elif has_cjk:
                    merged[-1] = prev_stripped + nxt_stripped
                else:
                    merged[-1] = prev_stripped + " " + nxt_stripped
                fixed_count += 1
            else:
                merged.append(nxt)

        out_parts.append("\n".join(merged))

    return "".join(out_parts), fixed_count


def _effective_turn_tokens(turn: Dict[str, Any], target: str) -> int:
    """Estimate effective trainable assistant tokens for a single assistant turn."""
    resp = (turn.get("edited_response") or turn.get("raw_response") or "").strip()
    if target == "Response":
        return estimate_tokens(resp)
    reason_raw = (turn.get("edited_reasoning") or turn.get("raw_reasoning") or "").strip()
    reason_clean, _ = clean_hard_wraps(reason_raw)
    if reason_clean:
        return estimate_tokens(reason_clean) + estimate_tokens(resp) + 6
    return estimate_tokens(resp)


# ══════════════════════════════════════════════
# SERIALIZATION & VALIDATION
# ══════════════════════════════════════════════
def validate_turns_alternation(turns: List[TurnPayload]) -> Optional[str]:
    for idx, t in enumerate(turns):
        if t.role not in VALID_ROLES:
            return f"第 #{idx + 1} 轮角色无效：{t.role}"
        if idx > 0 and turns[idx - 1].role == t.role:
            return f"第 #{idx} 轮与第 #{idx + 1} 轮存在连续相同角色（{t.role}），请调整为 User/Assistant 交替"
    return None


def _hydrate_items(conn: sqlite3.Connection, item_rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    if not item_rows:
        return []
    ids = [r["id"] for r in item_rows]
    placeholders = ",".join("?" for _ in ids)

    turns_by_item: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
    for tr in conn.execute(
        f"SELECT * FROM imprint_turns WHERE item_id IN ({placeholders}) ORDER BY turn_index ASC",
        ids,
    ):
        turns_by_item[tr["item_id"]].append(
            {
                "id": tr["id"],
                "turn_index": tr["turn_index"],
                "role": tr["role"],
                "raw_reasoning": tr["raw_reasoning"],
                "edited_reasoning": tr["edited_reasoning"],
                "raw_response": tr["raw_response"],
                "edited_response": tr["edited_response"],
                "is_trainable": bool(tr["is_trainable"]),
            }
        )

    pairs_by_item: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
    for pr in conn.execute(
        f"SELECT * FROM preference_pairs WHERE item_id IN ({placeholders}) ORDER BY turn_index ASC, id ASC",
        ids,
    ):
        pairs_by_item[pr["item_id"]].append(
            {
                "id": pr["id"],
                "turn_index": pr["turn_index"],
                "rejected_reasoning": pr["rejected_reasoning"],
                "rejected_response": pr["rejected_response"],
                "chosen_reasoning": pr["chosen_reasoning"],
                "chosen_response": pr["chosen_response"],
            }
        )

    result = []
    for r in item_rows:
        try:
            source_meta = json.loads(r["source_meta"] or "{}")
        except Exception:
            source_meta = {}
        try:
            categories = json.loads(r["categories"] or "[]")
        except Exception:
            categories = []
        result.append(
            {
                "id": r["id"],
                "title": r["title"],
                "source_type": r["source_type"],
                "source_meta": source_meta,
                "topic_id": r["topic_id"],
                "categories": categories,
                "target": r["target"] or "",
                "training_type": r["training_type"] or "",
                "status": r["status"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "turns": turns_by_item[r["id"]],
                "preference_pairs": pairs_by_item[r["id"]],
            }
        )
    return result


def list_topics_with_stats(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    topics = conn.execute("SELECT * FROM topics ORDER BY updated_at DESC").fetchall()
    items = conn.execute("SELECT id, topic_id, status, source_meta FROM imprint_items").fetchall()

    by_topic: Dict[str, Dict[str, Any]] = {}
    for it in items:
        tid = it["topic_id"]
        if not tid:
            continue
        bucket = by_topic.setdefault(tid, {"total": 0, "ready": 0, "sessions": set()})
        bucket["total"] += 1
        if it["status"] == "ready":
            bucket["ready"] += 1
        try:
            sm = json.loads(it["source_meta"] or "{}")
            sid = sm.get("session_id")
            if sid:
                bucket["sessions"].add(sid)
        except Exception:
            pass

    out = []
    for t in topics:
        b = by_topic.get(t["id"], {"total": 0, "ready": 0, "sessions": set()})
        out.append(
            {
                "id": t["id"],
                "name": t["name"],
                "desc": t["description"],
                "description": t["description"],
                "created_at": t["created_at"],
                "updated_at": t["updated_at"],
                "item_count": b["total"],
                "ready_count": b["ready"],
                "session_count": len(b["sessions"]),
            }
        )
    return out


def list_prompts(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM system_prompts ORDER BY id ASC").fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "desc": r["description"],
            "description": r["description"],
            "content": r["content"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def compute_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    all_rows = conn.execute("SELECT * FROM imprint_items").fetchall()
    all_items = _hydrate_items(conn, all_rows)
    total_items = len(all_items)
    draft_count = sum(1 for r in all_items if r["status"] == "draft")
    incomplete_count = sum(1 for r in all_items if r["status"] == "incomplete")
    ready_items = [r for r in all_items if r["status"] == "ready"]
    ready_total = len(ready_items)

    training_counts = {"SFT": 0, "Preference": 0, "Evaluation": 0, "Reference": 0, "unassigned": 0}
    pref_pair_total = 0
    total_trainable_turns = 0
    sft_trainable_turns = 0
    sft_effective_tokens = 0

    for it in all_items:
        turns = it.get("turns") or []
        t_turns = [t for t in turns if t["role"] == "assistant" and t["is_trainable"]]
        total_trainable_turns += len(t_turns)

    # Count per-tag and per-group across Ready items + SFT effective turns/tokens
    tag_counts: Dict[str, int] = {}
    tag_sft_turns: Dict[str, int] = {}
    tag_sft_tokens: Dict[str, int] = {}
    group_tag_mentions: Dict[str, int] = {g["code"]: 0 for g in CATEGORY_GROUPS}
    group_item_coverage: Dict[str, int] = {g["code"]: 0 for g in CATEGORY_GROUPS}
    group_sft_turns: Dict[str, int] = {g["code"]: 0 for g in CATEGORY_GROUPS}
    group_sft_tokens: Dict[str, int] = {g["code"]: 0 for g in CATEGORY_GROUPS}

    for it in ready_items:
        tt = it["training_type"] or ""
        if tt in training_counts:
            training_counts[tt] += 1
        else:
            training_counts["unassigned"] += 1
        if tt == "Preference":
            pref_pair_total += len(it.get("preference_pairs") or [])

        item_sft_turns = 0
        item_sft_tokens = 0
        if tt == "SFT":
            target = it.get("target") or ""
            for t in it.get("turns") or []:
                if t["role"] == "assistant" and t["is_trainable"]:
                    item_sft_turns += 1
                    item_sft_tokens += _effective_turn_tokens(t, target)
            sft_trainable_turns += item_sft_turns
            sft_effective_tokens += item_sft_tokens

        cats = it.get("categories") or []
        seen_groups = set()
        seen_tags = set()
        for cid in cats:
            tag_counts[cid] = tag_counts.get(cid, 0) + 1
            if tt == "SFT" and cid not in seen_tags:
                seen_tags.add(cid)
                tag_sft_turns[cid] = tag_sft_turns.get(cid, 0) + item_sft_turns
                tag_sft_tokens[cid] = tag_sft_tokens.get(cid, 0) + item_sft_tokens
            if ":" in cid:
                code = cid.split(":", 1)[0]
                if code in group_tag_mentions:
                    group_tag_mentions[code] += 1
                    seen_groups.add(code)
        for code in seen_groups:
            group_item_coverage[code] += 1
            if tt == "SFT":
                group_sft_turns[code] += item_sft_turns
                group_sft_tokens[code] += item_sft_tokens

    total_mentions = sum(group_tag_mentions.values())
    groups_stats = []
    for g in CATEGORY_GROUPS:
        code = g["code"]
        gm = group_tag_mentions[code]
        gc = group_item_coverage[code]
        share_pct = round((gm / total_mentions) * 100) if total_mentions > 0 else 0
        coverage_pct = round((gc / ready_total) * 100) if ready_total > 0 else 0
        g_tok = group_sft_tokens[code]
        g_tok_pct = round((g_tok / sft_effective_tokens) * 100, 1) if sft_effective_tokens > 0 else 0.0
        sub_stats = []
        for t in g["tags"]:
            cnt = tag_counts.get(t["id"], 0)
            inner_pct = round((cnt / gm) * 100) if gm > 0 else 0
            st_turns = tag_sft_turns.get(t["id"], 0)
            st_tok = tag_sft_tokens.get(t["id"], 0)
            tok_pct = round((st_tok / sft_effective_tokens) * 100, 1) if sft_effective_tokens > 0 else 0.0
            sub_stats.append(
                {
                    "id": t["id"],
                    "en": t["en"],
                    "zh": t["zh"],
                    "label": f"{t['en']}（{t['zh']}）",
                    "count": cnt,
                    "pct": inner_pct,
                    "sft_turns": st_turns,
                    "sft_tokens": st_tok,
                    "token_pct": tok_pct,
                }
            )
        groups_stats.append(
            {
                "code": code,
                "en": g["en"],
                "zh": g["zh"],
                "label": f"{code}. {g['en']}（{g['zh']}）",
                "mentions": gm,
                "item_count": gc,
                "share_pct": share_pct,
                "coverage_pct": coverage_pct,
                "sft_turns": group_sft_turns[code],
                "sft_tokens": g_tok,
                "token_pct": g_tok_pct,
                "tags": sub_stats,
            }
        )

    g_block = next((x for x in groups_stats if x["code"] == "G"), None)
    intel_pct = 0
    intel_token_pct = 0.0
    adult_token_pct = 0.0
    intel_turns = 0
    adult_turns = 0
    if g_block:
        intel_entry = next((t for t in g_block["tags"] if t["id"] == "G:Intellectual"), None)
        if intel_entry:
            intel_pct = intel_entry["pct"]
            intel_token_pct = intel_entry["token_pct"]
            intel_turns = intel_entry["sft_turns"]
        adult_entry = next((t for t in g_block["tags"] if t["id"] == "G:Adult"), None)
        if adult_entry:
            adult_token_pct = adult_entry["token_pct"]
            adult_turns = adult_entry["sft_turns"]

    return {
        "total_items": total_items,
        "ready_total": ready_total,
        "draft_count": draft_count,
        "incomplete_count": incomplete_count,
        "training": training_counts,
        "preference_pair_total": pref_pair_total,
        "total_trainable_turns": total_trainable_turns,
        "sft_trainable_turns": sft_trainable_turns,
        "sft_effective_tokens": sft_effective_tokens,
        "total_tag_mentions": total_mentions,
        "g_intellectual_pct": intel_pct,
        "g_intellectual_token_pct": intel_token_pct,
        "g_intellectual_turns": intel_turns,
        "g_adult_token_pct": adult_token_pct,
        "g_adult_turns": adult_turns,
        "groups": groups_stats,
    }


# ══════════════════════════════════════════════
# LLAMA-FACTORY EXPORTER & VALIDATOR
# ══════════════════════════════════════════════
def _format_assistant_value(
    reasoning: str,
    response: str,
    include_thinking: bool,
    empty_think: bool = False,
    do_clean_wraps: bool = True,
) -> Tuple[str, int]:
    body = (response or "").strip()
    if not include_thinking:
        return body, 0
    if empty_think:
        return f"<think>\n\n</think>\n{body}", 0
    raw_r = (reasoning or "").strip()
    fixed = 0
    if raw_r and do_clean_wraps:
        raw_r, fixed = clean_hard_wraps(raw_r)
        raw_r = raw_r.strip()
    if raw_r:
        return f"<think>\n{raw_r}\n</think>\n{body}", fixed
    return body, fixed


def _apply_sliding_window(
    system_text: str,
    conv: List[Dict[str, str]],
    max_context_tokens: int,
    reserve_tail: int = 2,
    extra_tokens: int = 0,
) -> Tuple[List[Dict[str, str]], int]:
    """Trim oldest [human, gpt] turn pairs from the front of `conv` so the
    estimated total token count stays within `max_context_tokens`, while
    always preserving the trailing `reserve_tail` messages and keeping the
    first message as 'human' when possible.
    Returns (trimmed_conv, dropped_message_count).
    """
    if not max_context_tokens or max_context_tokens <= 0 or len(conv) <= reserve_tail:
        return conv, 0

    sys_tok = estimate_tokens(system_text)
    msg_toks = [estimate_tokens(m.get("value", "")) + 4 for m in conv]
    total = sys_tok + sum(msg_toks) + extra_tokens
    start = 0

    while total > max_context_tokens and (len(conv) - start) > reserve_tail:
        remaining = len(conv) - start
        if (
            conv[start].get("from") == "human"
            and remaining - 2 >= reserve_tail
            and conv[start + 1].get("from") == "gpt"
        ):
            total -= msg_toks[start] + msg_toks[start + 1]
            start += 2
        elif conv[start].get("from") != "human" and remaining - 1 >= reserve_tail:
            total -= msg_toks[start]
            start += 1
        else:
            break

    # Ensure conversation does not start with an orphan 'gpt' turn after trimming
    while start < len(conv) - reserve_tail and conv[start].get("from") != "human":
        start += 1

    return conv[start:], start


def build_export_bundle(
    conn: sqlite3.Connection,
    mode: str,
    include_thinking: bool,
    prompt_id: str,
    response_only_strategy: str = "empty_think",
    strip_history_thinking: bool = True,
    max_context_tokens: int = 3500,
    do_clean_wraps: bool = True,
) -> Tuple[int, int, List[Dict[str, str]], List[Dict[str, Any]], Dict[str, Any]]:
    if mode not in {"SFT", "Preference"}:
        raise HTTPException(status_code=400, detail="导出用途仅支持 SFT 或 Preference")
    if response_only_strategy not in {"empty_think", "skip"}:
        raise HTTPException(status_code=400, detail="response_only_strategy 仅支持 empty_think 或 skip")

    prompt_row = conn.execute("SELECT content FROM system_prompts WHERE id = ?", (prompt_id,)).fetchone()
    if not prompt_row:
        prompt_row = conn.execute("SELECT content FROM system_prompts ORDER BY id ASC LIMIT 1").fetchone()
    system_text = prompt_row["content"] if prompt_row else ""

    rows = conn.execute(
        "SELECT * FROM imprint_items WHERE status = 'ready' AND training_type = ? ORDER BY created_at ASC",
        (mode,),
    ).fetchall()
    items = _hydrate_items(conn, rows)

    errors: List[Dict[str, str]] = []
    samples: List[Dict[str, Any]] = []
    skipped_count = 0
    trimmed_samples = 0
    trimmed_messages = 0
    cleaned_wraps_total = 0
    effective_train_tokens = 0

    for item in items:
        item_id = item["id"]
        title = item["title"] or "未命名语料"
        turns = item["turns"]
        is_response_only = (item.get("target") or "") == "Response"

        if include_thinking and is_response_only and response_only_strategy == "skip":
            skipped_count += 1
            continue

        use_empty_think = include_thinking and is_response_only and response_only_strategy == "empty_think"

        if not turns:
            errors.append({"item_id": item_id, "title": title, "reason": "没有任何对话轮次"})
            continue

        alt_err = validate_turns_alternation([TurnPayload(**t) for t in turns])
        if alt_err:
            errors.append({"item_id": item_id, "title": title, "reason": alt_err})
            continue

        empty_turn = next((t for t in turns if not (t["edited_response"] or "").strip()), None)
        if empty_turn is not None:
            errors.append(
                {"item_id": item_id, "title": title, "reason": f"第 #{empty_turn['turn_index'] + 1} 轮正文为空"}
            )
            continue

        if mode == "SFT":
            trainable_indices = [
                idx for idx, t in enumerate(turns) if t["role"] == "assistant" and t["is_trainable"]
            ]
            if not trainable_indices:
                errors.append(
                    {"item_id": item_id, "title": title, "reason": "SFT 条目未勾选任何“参与训练”的 Assistant 轮次"}
                )
                continue

            if include_thinking and not use_empty_think:
                missing_idx = next(
                    (idx for idx in trainable_indices if not (turns[idx]["edited_reasoning"] or "").strip()),
                    None,
                )
                if missing_idx is not None:
                    errors.append(
                        {
                            "item_id": item_id,
                            "title": title,
                            "reason": f"开启思考链导出，但第 #{missing_idx + 1} 轮缺失 Reasoning（思考文本）",
                        }
                    )
                    continue

            # ShareGPT Multi-turn Slicer (1..k slices for LLaMA-Factory mask_history=True)
            for end_idx in trainable_indices:
                conv = []
                for pos, t in enumerate(turns[: end_idx + 1]):
                    if t["role"] == "user":
                        conv.append({"from": "human", "value": t["edited_response"].strip()})
                    else:
                        is_target = pos == end_idx
                        hist_include_think = include_thinking if (is_target or not strip_history_thinking) else False
                        val, fixed = _format_assistant_value(
                            t["edited_reasoning"],
                            t["edited_response"],
                            hist_include_think,
                            empty_think=(use_empty_think if hist_include_think else False),
                            do_clean_wraps=do_clean_wraps,
                        )
                        if is_target:
                            cleaned_wraps_total += fixed
                            effective_train_tokens += estimate_tokens(val)
                        conv.append({"from": "gpt", "value": val})

                reserve_tail = 2 if (len(conv) >= 2 and conv[-2]["from"] == "human") else 1
                conv_trimmed, dropped = _apply_sliding_window(
                    system_text, conv, max_context_tokens, reserve_tail=reserve_tail
                )
                if dropped > 0:
                    trimmed_samples += 1
                    trimmed_messages += dropped
                samples.append({"system": system_text, "conversations": conv_trimmed})

        elif mode == "Preference":
            pairs = item["preference_pairs"]
            if not pairs:
                errors.append({"item_id": item_id, "title": title, "reason": "Preference 条目未添加任何纠错配对"})
                continue

            for p_idx, p in enumerate(pairs):
                t_idx = p["turn_index"]
                if t_idx < 0 or t_idx >= len(turns):
                    errors.append(
                        {"item_id": item_id, "title": title, "reason": f"配对 #{p_idx + 1} 锚定轮次越界"}
                    )
                    continue
                anchor_turn = turns[t_idx]
                fallback_think = (anchor_turn.get("edited_reasoning") or anchor_turn.get("raw_reasoning") or "").strip()

                rej_body = (p.get("rejected_response") or "").strip()
                cho_body = (p.get("chosen_response") or "").strip()
                rej_think = "" if use_empty_think else ((p.get("rejected_reasoning") or "").strip() or fallback_think)
                cho_think = "" if use_empty_think else ((p.get("chosen_reasoning") or "").strip() or fallback_think)

                if not rej_body or not cho_body:
                    errors.append({"item_id": item_id, "title": title, "reason": f"配对 #{p_idx + 1} 存在空回答"})
                    continue
                if include_thinking and not use_empty_think and (not rej_think or not cho_think):
                    errors.append(
                        {
                            "item_id": item_id,
                            "title": title,
                            "reason": f"开启思考链导出，但配对 #{p_idx + 1} 对应轮次缺失思考文本",
                        }
                    )
                    continue

                rej_full, fix_rej = _format_assistant_value(
                    rej_think, rej_body, include_thinking, empty_think=use_empty_think, do_clean_wraps=do_clean_wraps
                )
                cho_full, fix_cho = _format_assistant_value(
                    cho_think, cho_body, include_thinking, empty_think=use_empty_think, do_clean_wraps=do_clean_wraps
                )
                cleaned_wraps_total += fix_rej + fix_cho
                if rej_full == cho_full:
                    errors.append(
                        {
                            "item_id": item_id,
                            "title": title,
                            "reason": f"配对 #{p_idx + 1} 的 Chosen 与 Rejected 完全相同",
                        }
                    )
                    continue

                history = []
                hist_include_think = include_thinking and (not strip_history_thinking)
                for t in turns[:t_idx]:
                    if t["role"] == "user":
                        history.append({"from": "human", "value": t["edited_response"].strip()})
                    else:
                        val, _ = _format_assistant_value(
                            t["edited_reasoning"],
                            t["edited_response"],
                            hist_include_think,
                            empty_think=(use_empty_think if hist_include_think else False),
                            do_clean_wraps=do_clean_wraps,
                        )
                        history.append({"from": "gpt", "value": val})

                extra_tok = max(estimate_tokens(cho_full), estimate_tokens(rej_full))
                effective_train_tokens += estimate_tokens(cho_full)
                hist_trimmed, dropped = _apply_sliding_window(
                    system_text,
                    history,
                    max_context_tokens,
                    reserve_tail=1,
                    extra_tokens=extra_tok,
                )
                if dropped > 0:
                    trimmed_samples += 1
                    trimmed_messages += dropped

                samples.append(
                    {
                        "system": system_text,
                        "conversations": hist_trimmed,
                        "chosen": {"from": "gpt", "value": cho_full},
                        "rejected": {"from": "gpt", "value": rej_full},
                    }
                )

    export_meta = {
        "trimmed_samples": trimmed_samples,
        "trimmed_messages": trimmed_messages,
        "cleaned_wraps": cleaned_wraps_total,
        "effective_train_tokens": effective_train_tokens,
        "strip_history_thinking": strip_history_thinking,
        "max_context_tokens": max_context_tokens,
        "clean_hard_wraps": do_clean_wraps,
    }
    return len(items), skipped_count, errors, samples, export_meta


# ══════════════════════════════════════════════
# FASTAPI ROUTER
# ══════════════════════════════════════════════
router = APIRouter(prefix="/api/imprint", tags=["imprint"])


@router.get("/bootstrap")
def api_bootstrap():
    db_path = init_db()
    with get_conn(db_path) as conn:
        item_rows = conn.execute("SELECT * FROM imprint_items ORDER BY created_at DESC").fetchall()
        items = _hydrate_items(conn, item_rows)
        topics = list_topics_with_stats(conn)
        prompts = list_prompts(conn)
        stats = compute_stats(conn)
    return {
        "items": items,
        "topics": topics,
        "system_prompts": prompts,
        "stats": stats,
        "storage": str(db_path),
    }


@router.get("/items")
def api_list_items(
    topic_id: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    training_type: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    date: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
):
    init_db()
    clauses: List[str] = []
    params: List[Any] = []
    if topic_id is not None:
        if topic_id == "__none__":
            clauses.append("topic_id IS NULL")
        else:
            clauses.append("topic_id = ?")
            params.append(topic_id)
    if training_type is not None:
        if training_type == "__empty__":
            clauses.append("(training_type = '' OR training_type IS NULL)")
        else:
            clauses.append("training_type = ?")
            params.append(training_type)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if date:
        clauses.append("substr(created_at, 1, 10) = ?")
        params.append(date)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_conn() as conn:
        rows = conn.execute(f"SELECT * FROM imprint_items {where} ORDER BY created_at DESC", params).fetchall()
        items = _hydrate_items(conn, rows)

    if category:
        wanted = [c.strip() for c in category.split(",") if c.strip()]
        items = [it for it in items if all(w in (it["categories"] or []) for w in wanted)]
    if q:
        ql = q.strip().lower()
        def _matches(it: Dict[str, Any]) -> bool:
            parts = [it["title"], json.dumps(it["source_meta"], ensure_ascii=False), " ".join(it["categories"])]
            for t in it["turns"]:
                parts.extend([t["edited_reasoning"], t["edited_response"]])
            for p in it["preference_pairs"]:
                parts.extend([p["rejected_response"], p["chosen_response"]])
            return ql in " ".join(parts).lower()
        items = [it for it in items if _matches(it)]

    return {"items": items, "total": len(items)}


@router.get("/items/{item_id}")
def api_get_item(item_id: str):
    init_db()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM imprint_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="素材不存在")
        return _hydrate_items(conn, [row])[0]


def _save_item_core(conn: sqlite3.Connection, payload: ItemPayload, existing_id: Optional[str]) -> Dict[str, Any]:
    target = (payload.target or "").strip()
    training = (payload.training_type or "").strip()
    status = (payload.status or "draft").strip()

    if target not in VALID_TARGETS:
        raise HTTPException(status_code=400, detail=f"无效 Target：{target}")
    if training not in VALID_TRAININGS:
        raise HTTPException(status_code=400, detail=f"无效 Training：{training}")
    if status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"无效 Status：{status}")

    alt_err = validate_turns_alternation(payload.turns)
    if alt_err:
        raise HTTPException(status_code=400, detail=alt_err)

    # Auto-downgrade ready -> incomplete if Preference pair is still unfinished
    if training == "Preference" and status == "ready":
        unfinished = any(
            not p.chosen_response.strip() or p.chosen_response.strip() == p.rejected_response.strip()
            for p in payload.preference_pairs
        )
        if unfinished:
            status = "incomplete"

    title = payload.title.strip()
    if not title:
        first_user = next((t.edited_response for t in payload.turns if t.role == "user" and t.edited_response.strip()), "")
        fallback = first_user or (payload.turns[0].edited_response if payload.turns else "")
        title = fallback.strip()[:36] or "未命名语料"

    ts = now_iso()
    item_id = existing_id or payload.id or new_id("imp")
    topic_id = payload.topic_id or None

    if topic_id:
        exists = conn.execute("SELECT 1 FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not exists:
            topic_id = None

    if existing_id:
        old = conn.execute("SELECT created_at FROM imprint_items WHERE id = ?", (existing_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="素材不存在")
        created_at = normalize_iso_cn(payload.created_at) or old["created_at"]
        conn.execute(
            """
            UPDATE imprint_items
            SET title = ?, source_type = ?, source_meta = ?, topic_id = ?,
                categories = ?, target = ?, training_type = ?, status = ?, created_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                title,
                payload.source_type or "manual",
                json.dumps(payload.source_meta or {}, ensure_ascii=False),
                topic_id,
                json.dumps(payload.categories or [], ensure_ascii=False),
                target,
                training,
                status,
                created_at,
                ts,
                existing_id,
            ),
        )
        conn.execute("DELETE FROM imprint_turns WHERE item_id = ?", (existing_id,))
        conn.execute("DELETE FROM preference_pairs WHERE item_id = ?", (existing_id,))
    else:
        created_at = normalize_iso_cn(payload.created_at) or ts
        conn.execute(
            """
            INSERT INTO imprint_items (
                id, title, source_type, source_meta, topic_id,
                categories, target, training_type, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                title,
                payload.source_type or "manual",
                json.dumps(payload.source_meta or {}, ensure_ascii=False),
                topic_id,
                json.dumps(payload.categories or [], ensure_ascii=False),
                target,
                training,
                status,
                created_at,
                ts,
            ),
        )

    for idx, t in enumerate(payload.turns):
        raw_r = t.raw_reasoning if existing_id else (t.raw_reasoning or t.edited_reasoning)
        raw_p = t.raw_response if existing_id else (t.raw_response or t.edited_response)
        conn.execute(
            """
            INSERT INTO imprint_turns (
                id, item_id, turn_index, role,
                raw_reasoning, edited_reasoning, raw_response, edited_response, is_trainable
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("trn"),
                item_id,
                idx,
                t.role,
                raw_r,
                t.edited_reasoning,
                raw_p,
                t.edited_response,
                1 if (t.role == "assistant" and t.is_trainable) else 0,
            ),
        )

    for p in payload.preference_pairs:
        conn.execute(
            """
            INSERT INTO preference_pairs (
                id, item_id, turn_index,
                rejected_reasoning, rejected_response, chosen_reasoning, chosen_response
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p.id or new_id("pp"),
                item_id,
                p.turn_index,
                p.rejected_reasoning or "",
                p.rejected_response or "",
                p.chosen_reasoning or "",
                p.chosen_response or "",
            ),
        )

    if topic_id:
        conn.execute("UPDATE topics SET updated_at = ? WHERE id = ?", (ts, topic_id))

    row = conn.execute("SELECT * FROM imprint_items WHERE id = ?", (item_id,)).fetchone()
    return _hydrate_items(conn, [row])[0]


@router.post("/items")
def api_create_item(payload: ItemPayload):
    init_db()
    with get_conn() as conn:
        item = _save_item_core(conn, payload, existing_id=None)
        stats = compute_stats(conn)
    return {"item": item, "stats": stats}


@router.put("/items/{item_id}")
def api_update_item(item_id: str, payload: ItemPayload):
    init_db()
    with get_conn() as conn:
        item = _save_item_core(conn, payload, existing_id=item_id)
        stats = compute_stats(conn)
    return {"item": item, "stats": stats}


@router.delete("/items/{item_id}")
def api_delete_item(item_id: str):
    init_db()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM imprint_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="素材不存在")
        stats = compute_stats(conn)
    return {"ok": True, "deleted": item_id, "stats": stats}


@router.post("/items/batch-status")
def api_batch_status(payload: BatchStatusPayload):
    if payload.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="无效状态")
    if not payload.item_ids:
        return {"ok": True, "updated": 0}
    init_db()
    ts = now_iso()
    ph = ",".join("?" for _ in payload.item_ids)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE imprint_items SET status = ?, updated_at = ? WHERE id IN ({ph})",
            [payload.status, ts, *payload.item_ids],
        )
        stats = compute_stats(conn)
    return {"ok": True, "updated": cur.rowcount, "stats": stats}


@router.get("/topics")
def api_list_topics():
    init_db()
    with get_conn() as conn:
        return {"topics": list_topics_with_stats(conn)}


@router.post("/topics")
def api_create_topic(payload: TopicPayload):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="话题名称不能为空")
    desc = (payload.desc if payload.desc is not None else payload.description or "").strip()
    tid = new_id("t")
    ts = now_iso()
    init_db()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO topics (id, name, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (tid, name, desc, ts, ts),
        )
        topics = list_topics_with_stats(conn)
    created = next((t for t in topics if t["id"] == tid), None)
    return {"topic": created, "topics": topics}


@router.put("/topics/{topic_id}")
def api_update_topic(topic_id: str, payload: TopicPayload):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="话题名称不能为空")
    desc = (payload.desc if payload.desc is not None else payload.description or "").strip()
    ts = now_iso()
    init_db()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE topics SET name = ?, description = ?, updated_at = ? WHERE id = ?",
            (name, desc, ts, topic_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="话题不存在")
        topics = list_topics_with_stats(conn)
    updated = next((t for t in topics if t["id"] == topic_id), None)
    return {"topic": updated, "topics": topics}


@router.delete("/topics/{topic_id}")
def api_delete_topic(topic_id: str):
    init_db()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="话题不存在")
        topics = list_topics_with_stats(conn)
    return {"ok": True, "topics": topics}


@router.get("/prompts")
def api_list_prompts():
    init_db()
    with get_conn() as conn:
        return {"system_prompts": list_prompts(conn)}


@router.put("/prompts/{prompt_id}")
def api_update_prompt(prompt_id: str, payload: PromptUpdatePayload):
    init_db()
    ts = now_iso()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM system_prompts WHERE id = ?", (prompt_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="System Prompt 模板不存在")
        name = payload.name if payload.name is not None else row["name"]
        desc = (
            payload.desc
            if payload.desc is not None
            else (payload.description if payload.description is not None else row["description"])
        )
        conn.execute(
            "UPDATE system_prompts SET name = ?, description = ?, content = ?, updated_at = ? WHERE id = ?",
            (name, desc, payload.content, ts, prompt_id),
        )
        prompts = list_prompts(conn)
    return {"ok": True, "system_prompts": prompts}


@router.get("/stats")
def api_stats():
    init_db()
    with get_conn() as conn:
        return compute_stats(conn)


@router.post("/export")
def api_export(req: ExportRequest):
    init_db()
    with get_conn() as conn:
        candidates_count, skipped_count, errors, samples, export_meta = build_export_bundle(
            conn=conn,
            mode=req.mode,
            include_thinking=req.include_thinking,
            prompt_id=req.prompt_id,
            response_only_strategy=req.response_only_strategy,
            strip_history_thinking=req.strip_history_thinking,
            max_context_tokens=req.max_context_tokens,
            do_clean_wraps=req.clean_hard_wraps,
        )

    if errors or not samples:
        return JSONResponse(
            status_code=200,
            content={
                "ok": False,
                "candidates_count": candidates_count,
                "skipped_count": skipped_count,
                "sample_count": len(samples),
                "errors": errors,
                "samples": [],
                "meta": export_meta,
            },
        )

    if req.download:
        stamp = datetime.now(TZ_CN).strftime("%Y-%m-%d")
        filename = f"imprint_{req.mode.lower()}_{stamp}.json"
        body = json.dumps(samples, ensure_ascii=False, indent=2)
        return Response(
            content=body,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return {
        "ok": True,
        "candidates_count": candidates_count,
        "skipped_count": skipped_count,
        "sample_count": len(samples),
        "errors": [],
        "meta": export_meta,
        "preview": samples[:3],
        "samples": samples,
    }


def register_imprint_routes(app: FastAPI) -> None:
    """Mount /api/imprint/* and /imprint.html on the existing FastAPI app."""
    init_db()
    app.include_router(router)

    @app.get("/imprint.html")
    def serve_imprint_html():
        html_path = Path(__file__).resolve().parent / "imprint.html"
        if not html_path.exists():
            return HTMLResponse(content="<h1>imprint.html not found</h1>", status_code=500)
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))
