#!/usr/bin/env python3
"""
SFT 思维标杆语料抓取与分组脚本（SHP-2 + GAIR/lima）

用法示例：
  # 仅抓 SHP-2（40 组 × 8 题 = 320 条）
  python3 docs/fetch_sft_corpus.py --source shp2

  # 仅抓 GAIR/lima（80 条，需 HF_TOKEN 或本地 --lima-file）
  HF_TOKEN=hf_xxx python3 docs/fetch_sft_corpus.py --source lima
  python3 docs/fetch_sft_corpus.py --source lima --lima-file /path/to/train.jsonl

  # 全部抓取
  HF_TOKEN=hf_xxx python3 docs/fetch_sft_corpus.py --source all
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# 6 个主力思辨板块（每组固定各 1 题）
CORE_SUBS = [
    "changemyview",
    "askphilosophy",
    "askeconomics",
    "askhistorians",
    "asksocialscience",
    "asklinguistics",
]

# 4 个风味混合池板块（共 80 题：writing 28 / etymology 24 / stack_workplace 20 / musictheory 8，每组抽 2 题且同组不重复）
MIX_SUBS = [
    "writing",
    "etymology",
    "stack_workplace",
    "musictheory",
]

# 非 reddit 路径的 SHP-2 子集映射（默认走 reddit/{sub}）
SHP2_PATH_BY_SUB = {
    "stack_workplace": "stackexchange/stack_workplace",
}

# 流式读取上限（MB）：大板块扫足够多独立帖子挑头部，小板块扫全量
STREAM_MB_BY_SUB = {
    "changemyview": 45,
    "askphilosophy": 45,
    "askeconomics": 25,
    "askhistorians": 75,
    "asksocialscience": 30,
    "asklinguistics": 20,
    "writing": 45,
    "etymology": 15,
    "stack_workplace": 40,
    "musictheory": 25,
}

# 各板块最高赞最低门槛
MIN_SCORE_BY_SUB = {
    "changemyview": 50,
    "askphilosophy": 20,
    "askeconomics": 20,
    "askhistorians": 30,
    "asksocialscience": 15,
    "asklinguistics": 10,
    "writing": 20,
    "etymology": 6,
    "stack_workplace": 25,
    "musictheory": 20,
}

# 版务/删评/置顶公告/指路假高赞/纯追问过滤词
MOD_BLACKLIST = [
    "mod-team",
    "modmail",
    "removed by",
    "remind me bot",
    "remindmebot",
    "automoderator",
    "wiki/rules",
    "strict rules here",
    "meta thread",
    "as a reminder, this subreddit",
    "please read our rules",
    "this thread has been locked",
    "welcome to r/",
    "sunday digest",
    "monthly \"best of\"",
    "now-removed comments",
    "comments have been removed",
    "[deleted]",
    "[removed]",
    "below standard",
    "accumulating multiple",
    "while we're waiting",
    "while you wait",
    "similar question by /u/",
    "similar questions",
    "answered a similar question",
    "previously answered",
    "can i expand this question",
    "as a relevant follow up",
    "follow-up question",
    "follow up question",
    "more can always be said on this",
    "i am sure more will comment on this",
]

# 帖子标题/正文版务水贴过滤词
POST_META_BLACKLIST = [
    "[meta]",
    "hey mods",
    "thank you mods",
    "clear your weekend",
    "ringing in the new",
    "fair game!",
    "weekly thread",
    "monthly thread",
    "megathread",
    "ama announcement",
]

# asksciencefiction 过滤掉漫威/星战/DC/超英细节考据
SCIFI_EXCLUDE_KEYWORDS = [
    "marvel",
    "mcu",
    "avengers",
    "spider-man",
    "spiderman",
    "iron man",
    "tony stark",
    "captain america",
    "steve rogers",
    "thor",
    "mjolnir",
    "mjolnr",
    "thanos",
    "deadpool",
    "x-men",
    "wolverine",
    "magneto",
    "hulk",
    "loki",
    "doctor strange",
    "black panther",
    "ant-man",
    "batman",
    "bruce wayne",
    "superman",
    "clark kent",
    "joker",
    "justice league",
    "gotham",
    "[dc]",
    "[dc ",
    "dc comics",
    "star wars",
    "jedi",
    "sith",
    "vader",
    "skywalker",
    "palpatine",
    "death star",
    "lightsaber",
    "mandalorian",
    "clone wars",
    "stormtrooper",
    "yoda",
    "obi-wan",
    "dragon ball",
    "goku",
    "naruto",
]

# writing 过滤纯打卡/自我推销/合同杂务贴，保留叙事、人物、世界观与创作思辨
WRITING_EXCLUDE_KEYWORDS = [
    "word count",
    "nanowrimo",
    "self-publish",
    "kdp",
    "amazon kindle",
    "literary agent",
    "query letter",
    "copyright",
    "royalties",
    "beta reader",
    "critique partner",
    "i just finished my first draft",
]


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def token_set(text: str) -> set:
    words = re.findall(r"[a-zA-Z]{4,}", text.lower())
    stop = {"that", "this", "with", "from", "have", "what", "when", "where", "which", "about", "would", "could", "should", "there", "their", "they", "your", "people", "change", "view", "think", "really", "just", "like", "more", "some", "into", "than", "because"}
    return {w for w in words if w not in stop}


def is_similar_topic(q1: str, q2: str, threshold: float = 0.55) -> bool:
    s1, s2 = token_set(q1[:220]), token_set(q2[:220])
    if not s1 or not s2:
        return False
    inter = len(s1 & s2)
    denom = min(len(s1), len(s2))
    return (inter / denom) >= threshold if denom > 0 else False


def fetch_shp2_subreddit(sub: str, target_count: int) -> List[Dict]:
    sub_path = SHP2_PATH_BY_SUB.get(sub, f"reddit/{sub}")
    url = f"https://huggingface.co/datasets/stanfordnlp/SHP-2/resolve/main/{sub_path}/train.json"
    max_bytes = STREAM_MB_BY_SUB.get(sub, 30) * 1024 * 1024
    min_score = MIN_SCORE_BY_SUB.get(sub, 15)

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (G-memory-mcp SFT fetcher)"})
    posts: Dict[str, Dict] = {}
    read_bytes = 0

    print(f"[SHP-2] Streaming {sub_path} (up to {STREAM_MB_BY_SUB.get(sub, 30)} MB)...", flush=True)
    with urllib.request.urlopen(req, timeout=60) as resp:
        for raw_line in resp:
            read_bytes += len(raw_line)
            if read_bytes > max_bytes:
                break
            try:
                row = json.loads(raw_line.decode("utf-8"))
            except Exception:
                continue

            pid = row.get("post_id")
            if not pid:
                continue
            hist = normalize_text((row.get("history") or "").replace(" <sep> ", "\n\n").replace("<sep>", "\n\n"))
            if pid not in posts:
                posts[pid] = {
                    "sub": sub,
                    "post_id": pid,
                    "history": hist,
                    "upvote_ratio": float(row.get("upvote_ratio") or 0.0),
                    "comments": {},
                }
            for side in ("A", "B"):
                cid = row.get(f"c_root_id_{side}")
                text = normalize_text(row.get(f"human_ref_{side}") or "")
                score = int(row.get(f"score_{side}") or 0)
                if cid and text:
                    prev = posts[pid]["comments"].get(cid)
                    if prev is None or score > prev["score"]:
                        posts[pid]["comments"][cid] = {"cid": cid, "score": score, "text": text}

    cmv_extra_exclude = ["pixar", "toy story", "disney", "harry potter", "game of thrones", "lord of the rings", "anime", "manga"]
    candidates = []
    for pid, p in posts.items():
        hist = p["history"]
        hl = hist.lower()
        if not (45 <= len(hist) <= 1300):
            continue
        if hl.count("http") > 1:
            continue
        if any(bad in hl for bad in POST_META_BLACKLIST):
            continue
        if sub in ("asksciencefiction", "changemyview") and any(kw in hl for kw in SCIFI_EXCLUDE_KEYWORDS + cmv_extra_exclude):
            continue
        if sub == "writing" and any(kw in hl for kw in WRITING_EXCLUDE_KEYWORDS):
            continue

        valid_cmts = []
        for c in p["comments"].values():
            t = c["text"]
            tl = t.lower()
            if not (320 <= len(t) <= 2600):
                continue
            if tl.count("http") > 2:
                continue
            if any(bad in tl for bad in MOD_BLACKLIST):
                continue
            # 过滤纯指路贴/追问短评（带 /u/ 或 reddit 链接且偏短）
            if ("/u/" in tl or "reddit.com/r/" in tl) and len(t) < 750:
                continue
            valid_cmts.append(c)

        if not valid_cmts:
            continue

        valid_cmts.sort(key=lambda x: x["score"], reverse=True)
        top1 = valid_cmts[0]
        if top1["score"] < min_score:
            continue

        # 弹性双视角：第二条高赞至少达到最高赞的 30% 且绝对赞数 >= max(6, min_score//2)
        top2 = None
        min_second = max(6, min_score // 2)
        for c in valid_cmts[1:]:
            if c["score"] >= max(min_second, int(0.30 * top1["score"])):
                # 确保不是几乎重复的复读评论
                if not is_similar_topic(top1["text"][:300], c["text"][:300], threshold=0.80):
                    top2 = c
                    break

        has_dual = 1 if top2 else 0
        rank_score = (
            has_dual * 10000
            + min(top1["score"], 800) * 5
            + (min(top2["score"], 500) * 3 if top2 else 0)
            + p["upvote_ratio"] * 100
        )
        candidates.append({
            "sub": sub,
            "post_id": pid,
            "history": hist,
            "upvote_ratio": p["upvote_ratio"],
            "top1": top1,
            "top2": top2,
            "has_dual": bool(has_dual),
            "rank_score": rank_score,
        })

    candidates.sort(key=lambda x: x["rank_score"], reverse=True)

    # 主题去重挑选
    selected = []
    for cand in candidates:
        if any(is_similar_topic(cand["history"], s["history"]) for s in selected):
            continue
        selected.append(cand)
        if len(selected) >= target_count:
            break

    dual_cnt = sum(1 for x in selected if x["has_dual"])
    print(
        f"[SHP-2] reddit/{sub}: scanned {len(posts)} posts -> {len(candidates)} qualified -> picked {len(selected)} (dual={dual_cnt})",
        flush=True,
    )
    return selected


def build_shp2_groups(num_groups: int = 40) -> Tuple[List[List[Dict]], Dict[str, int]]:
    core_pools: Dict[str, List[Dict]] = {}
    for sub in CORE_SUBS:
        core_pools[sub] = fetch_shp2_subreddit(sub, target_count=num_groups)

    # 混合池目标（40 组共 80 题）：writing 28, etymology 24, stack_workplace 20, musictheory 8
    total_mix = num_groups * 2
    if num_groups == 40:
        mix_targets = {
            "writing": 28,
            "etymology": 24,
            "stack_workplace": 20,
            "musictheory": 8,
        }
    else:
        w_cnt = round(total_mix * 28 / 80)
        e_cnt = round(total_mix * 24 / 80)
        s_cnt = round(total_mix * 20 / 80)
        m_cnt = max(0, total_mix - w_cnt - e_cnt - s_cnt)
        mix_targets = {
            "writing": w_cnt,
            "etymology": e_cnt,
            "stack_workplace": s_cnt,
            "musictheory": m_cnt,
        }

    mix_pools: Dict[str, List[Dict]] = {}
    for sub in MIX_SUBS:
        mix_pools[sub] = fetch_shp2_subreddit(sub, target_count=mix_targets[sub])

    mix_idx = {s: 0 for s in MIX_SUBS}
    rem_quota = {s: min(mix_targets[s], len(mix_pools[s])) for s in MIX_SUBS}

    groups: List[List[Dict]] = []
    counts: Dict[str, int] = {s: 0 for s in CORE_SUBS + MIX_SUBS}

    for g in range(num_groups):
        group_items: List[Dict] = []
        for sub in CORE_SUBS:
            if g < len(core_pools[sub]):
                item = core_pools[sub][g]
                group_items.append(item)
                counts[sub] += 1

        # 每次选剩余配额最多的两个不同风味板块，保证均匀分布且同组不重复
        avail = [s for s in MIX_SUBS if rem_quota[s] > 0 and mix_idx[s] < len(mix_pools[s])]
        avail.sort(key=lambda s: (rem_quota[s], -MIX_SUBS.index(s)), reverse=True)
        picked_subs = avail[:2]
        for s in picked_subs:
            item = mix_pools[s][mix_idx[s]]
            mix_idx[s] += 1
            rem_quota[s] -= 1
            group_items.append(item)
            counts[s] += 1

        groups.append(group_items)

    return groups, counts


def render_shp2_markdown(groups: List[List[Dict]], counts: Dict[str, int]) -> str:
    total_items = sum(len(g) for g in groups)
    dual_items = sum(1 for g in groups for x in g if x.get("has_dual"))

    lines = [
        f"# SHP-2 思维标杆语料底稿（{len(groups)} 组 · {total_items} 条）",
        "",
        "> 来源：`stanfordnlp/SHP-2`（Reddit & StackExchange 高赞人类思辨语料）",
        f"> 总计：**{len(groups)} 组 / {total_items} 条**（其中双高赞视角：**{dual_items} 条**，占比 {dual_items * 100 // max(1, total_items)}%）",
        "> 分组结构：每组 8 题 = 6 主力思辨板块（`changemyview` / `askphilosophy` / `askeconomics` / `askhistorians` / `asksocialscience` / `asklinguistics`）各 1 题 + 风味混合池（`writing` / `etymology` / `stack_workplace` 情商与边界 / `musictheory` 音乐审美）轮换 2 题。",
        "> 使用说明：每条作为幕后参考底稿，由承载目标语域与身份认同的模型消化核心切入点后直接重答提问，入库时移除原回答与任何无意义句末反问。",
        "",
        "## 板块分布统计",
        "",
        "| 板块 | 类型 | 条数 |",
        "| :--- | :--- | :---: |",
    ]
    for s in CORE_SUBS:
        lines.append(f"| `{s}` | 主力思辨 | {counts.get(s, 0)} |")
    for s in MIX_SUBS:
        lines.append(f"| `{s}` | 风味混合池 | {counts.get(s, 0)} |")
    lines.append("")

    for gi, group in enumerate(groups, start=1):
        lines.append("---")
        lines.append("")
        lines.append(f"## 第 {gi:02d} 组")
        lines.append("")
        for ii, item in enumerate(group, start=1):
            lines.append(f"### {gi:02d}-{ii} `[{item['sub']}]` (`{item['post_id']}`)")
            lines.append("")
            lines.append("**讨论的话题：**")
            lines.append("")
            for para in item["history"].split("\n"):
                lines.append(f"> {para}" if para.strip() else ">")
            lines.append("")
            lines.append(f"**高赞 1（{item['top1']['score']} 赞）：**")
            lines.append("")
            lines.append(item["top1"]["text"])
            lines.append("")
            if item.get("top2"):
                lines.append(f"**高赞 2（{item['top2']['score']} 赞）：**")
                lines.append("")
                lines.append(item["top2"]["text"])
                lines.append("")
            else:
                lines.append("**高赞 2：**（本帖无符合门槛的第二高赞长评）")
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def load_hf_token(cli_token: Optional[str]) -> Optional[str]:
    if cli_token:
        return cli_token.strip()
    for env_key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACE_TOKEN"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return val.strip()
    for p in (
        Path.home() / ".cache" / "huggingface" / "token",
        Path("/home/erik/.cache/huggingface/token"),
    ):
        if p.exists():
            tok = p.read_text(encoding="utf-8").strip()
            if tok:
                return tok
    return None


def fetch_lima_rows(lima_file: Optional[str], hf_token: Optional[str]) -> List[Dict]:
    if lima_file:
        p = Path(lima_file)
        if not p.exists():
            raise FileNotFoundError(f"LIMA file not found: {lima_file}")
        raw_lines = p.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in raw_lines if line.strip()]

    tok = load_hf_token(hf_token)
    if not tok:
        raise PermissionError(
            "GAIR/lima 为 Hugging Face 门禁数据集（auto gated）。"
            "请先在 https://huggingface.co/datasets/GAIR/lima 登录同意协议，然后通过以下任一方式运行：\n"
            "  1) HF_TOKEN=hf_xxx python3 docs/fetch_sft_corpus.py --source lima\n"
            "  2) 从网页下载 train.jsonl 后运行：python3 docs/fetch_sft_corpus.py --source lima --lima-file /path/to/train.jsonl"
        )

    url = "https://huggingface.co/datasets/GAIR/lima/resolve/main/train.jsonl"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (G-memory-mcp SFT fetcher)",
            "Authorization": f"Bearer {tok}",
        },
    )
    print("[LIMA] Downloading GAIR/lima train.jsonl with HF token...", flush=True)
    with urllib.request.urlopen(req, timeout=60) as resp:
        content = resp.read().decode("utf-8")
    return [json.loads(line) for line in content.splitlines() if line.strip()]


CODE_HEAVY_RE = re.compile(
    r"(```|<code>|def\s+\w+\(|class\s+\w+[:(]|#include|SELECT\s+.+\s+FROM|import\s+\w+|console\.log|public\s+static\s+void|\bpython\b|\bjavascript\b|\bjava\b|\bc\+\+\b|\bhtml\b|\bcss\b|\bsql\b|\bregex\b|\bgit\b|\bdocker\b|\bkubernetes\b|\bffmpeg\b|\bnumpy\b|\bpandas\b|\bseaborn\b|\bpytorch\b|\btensorflow\b|\bexcel\b|\blatex\b|\bgoogle docs\b|\bgoogle documents\b|\bsketchup\b|\bphotoshop\b|\bwordpress\b|\bwindows\b|\bmac os\b|\bmacos\b|\blinux\b|\bubuntu\b|\bbash\b|\bcommand line\b|\bterminal\b|\bapi\b|\bjson\b|\bxml\b|\bcsv\b|\bhttp\b|\btcp\b|\budp\b|\bdns\b|\bmd5\b|\bsha256\b|\bapex\b|\bsalesforce\b|\baws\b|\bazure\b|\bnginx\b|\bapache\b|\bmysql\b|\bpostgres\b|\bandroid\b|\bios\b|\bxcode\b|\bvisual studio\b|\bvs code\b)",
    re.IGNORECASE,
)

# LIMA 过滤影视/游戏/桌游/动漫/同人剧情考据与设定讨论
LIMA_FICTION_LORE_KEYWORDS = SCIFI_EXCLUDE_KEYWORDS + [
    "harry potter",
    "voldemort",
    "dumbledore",
    "hogwarts",
    "hermione",
    "snape",
    "sirius",
    "horcrux",
    "d&d",
    "dnd",
    "dungeons and dragons",
    "dungeons & dragons",
    "5th level",
    "two-weapon fighting",
    "spell slot",
    "dungeon master",
    "lord of the rings",
    "lotr",
    "tolkien",
    "gandalf",
    "frodo",
    "sauron",
    "middle-earth",
    "game of thrones",
    "westeros",
    "pokemon",
    "pokémon",
    "minecraft",
    "zelda",
    "skyrim",
    "witcher",
    "world of warcraft",
    "elden ring",
    "dark souls",
    "final fantasy",
    "anime",
    "manga",
    "one piece",
    "bleach",
    "attack on titan",
    "star trek",
    "doctor who",
    "breaking bad",
    "stranger things",
    "simpsons",
    "south park",
    "disney",
    "pixar",
    "xbox",
    "playstation",
    "nintendo",
    "video game",
    "honor of kings",
    "league of legends",
    "dota",
    "fortnite",
    "valorant",
    "superhero",
    "villain",
    "rap battle",
    "faster than light",
    "ftl:",
]

# LIMA 过滤机械杂务/工具教程/模板文案/旅游菜谱/家电维修
LIMA_CHORE_KEYWORDS = [
    "plan my vacation",
    "vacation plan",
    "planning a trip",
    "itinerary",
    "surprise party",
    "lesson plan",
    "training plan",
    "workout plan",
    "meal plan",
    "food plan",
    "compelling ad",
    "cocktail bar",
    "recipe",
    "write an email",
    "write a email",
    "by email",
    "response email",
    "customer service",
    "customer's request",
    "get refunded",
    "thesis acknowledgement",
    "team night out",
    "budget estimate",
    "illuminating serum",
    "work with influencers",
    "elevate my brand",
    "cover letter",
    "resume",
    "resumé",
    "facebook group",
    "instagram",
    "tiktok",
    "tweet",
    "nespresso",
    "romex",
    "conduit",
    "circuit breaker",
    "plumbing",
    "drywall",
    "dishwasher",
    "washing machine",
    "word count",
    "landscape in google",
    "recommend me 10",
    "box office",
    "20 questions",
    "im them something",
    "mba program",
    "north ridge of mount",
    "boulder training",
    "picking up girls",
    "iclr",
    "cmu natural language",
    "kmp algorithm",
    "naming conventions",
    "fft",
    "nyquist",
    "mips processor",
    "slater type orbitals",
    "dos games",
    "pci graphics",
]


def select_lima_80(rows: List[Dict], target: int = 80) -> List[Dict]:
    """过滤掉纯编程、NLP机械题、wikiHow步骤指南、影视/游戏/桌游剧情讨论与生活杂务，挑出高质量思维与开放问答样本。"""
    buckets: Dict[str, List[Dict]] = {}
    for idx, r in enumerate(rows):
        convs = r.get("conversations") or []
        if len(convs) < 2:
            continue
        prompt = normalize_text(convs[0])
        response = normalize_text(convs[1])
        source = str(r.get("source") or "unknown").lower()

        # 排除纯机械任务（nlp 基准题）与步骤攻略（wikihow）
        if source in ("nlp", "wikihow"):
            continue

        # 过滤过短或过长样本
        if not (35 <= len(prompt) <= 1200):
            continue
        if not (350 <= len(response) <= 2800):
            continue

        pl = prompt.lower()
        rl = response.lower()
        combined = pl + "\n" + rl

        # 过滤编程/软件/系统运维
        if CODE_HEAVY_RE.search(prompt) or len(CODE_HEAVY_RE.findall(response)) >= 2:
            continue
        # 过滤影视/游戏/星战/超英/桌游等剧情与设定讨论
        if any(kw in combined for kw in LIMA_FICTION_LORE_KEYWORDS):
            continue
        # 过滤机械生活杂务/教程/模板文案
        if any(kw in pl for kw in LIMA_CHORE_KEYWORDS):
            continue
        # 过滤纯指令改写/摘要/翻译/抽信息类
        if re.match(r"^(translate|summarize|extract|rewrite|edit this|pretend to be|act as)\b", pl):
            continue
        # 过滤过多链接
        if rl.count("http") > 3:
            continue

        # 质量分：偏好有段落思考密度、少机械列表的回复
        para_cnt = len([p for p in response.split("\n\n") if len(p.strip()) > 60])
        bullet_cnt = len(re.findall(r"(?m)^\s*([-*]|\d+\.)\s+", response))
        score = min(len(response), 2000) / 10.0 + para_cnt * 18.0 - max(0, bullet_cnt - 4) * 8.0
        if source in ("stackexchange", "multi_turn"):
            score += 35.0
        elif source == "authors":
            score += 20.0

        buckets.setdefault(source, []).append({
            "id": f"lima_{idx:04d}",
            "source": source,
            "prompt": prompt,
            "response": response,
            "turns": len(convs),
            "score": score,
        })

    for b in buckets.values():
        b.sort(key=lambda x: x["score"], reverse=True)

    # 配额上限：控制 writingprompts 占比（最多 10 条做风味调剂），其余主吃 stackexchange / authors / multi_turn
    max_by_source = {
        "writingprompts": min(10, max(4, target // 8)),
    }
    picked_by_source: Dict[str, int] = {k: 0 for k in buckets}

    selected: List[Dict] = []
    source_keys = [k for k in ("stackexchange", "authors", "multi_turn", "writingprompts") if k in buckets]
    for k in buckets:
        if k not in source_keys:
            source_keys.append(k)
    ptrs = {k: 0 for k in source_keys}

    while len(selected) < target:
        progressed = False
        for k in source_keys:
            cap = max_by_source.get(k, target)
            if picked_by_source[k] >= cap:
                continue
            while ptrs[k] < len(buckets[k]):
                cand = buckets[k][ptrs[k]]
                ptrs[k] += 1
                if any(is_similar_topic(cand["prompt"], s["prompt"]) for s in selected):
                    continue
                selected.append(cand)
                picked_by_source[k] += 1
                progressed = True
                break
            if len(selected) >= target:
                break
        if not progressed:
            break

    return selected


def render_lima_markdown(items: List[Dict], group_size: int = 8) -> str:
    src_counts: Dict[str, int] = {}
    for x in items:
        src_counts[x["source"]] = src_counts.get(x["source"], 0) + 1

    num_groups = (len(items) + group_size - 1) // group_size
    lines = [
        f"# GAIR/lima 思维标杆语料底稿（{num_groups} 组 · {len(items)} 条）",
        "",
        "> 来源：`GAIR/lima`（人工精选高质量对齐数据集，已滤除纯代码题与机械步骤清单）",
        f"> 总计：**{num_groups} 组 / {len(items)} 条**（每组 {group_size} 条）",
        "> 使用说明：每条作为幕后参考底稿，由承载目标语域与身份认同的模型消化拆解逻辑后直接重答提问，入库时移除原回答与任何无意义句末反问。",
        "",
        "## 来源分布统计",
        "",
        "| 来源 | 条数 |",
        "| :--- | :---: |",
    ]
    for src, cnt in sorted(src_counts.items(), key=lambda kv: kv[1], reverse=True):
        lines.append(f"| `{src}` | {cnt} |")
    lines.append("")

    for gi in range(num_groups):
        chunk = items[gi * group_size : (gi + 1) * group_size]
        lines.append("---")
        lines.append("")
        lines.append(f"## 第 {gi + 1:02d} 组")
        lines.append("")
        for ii, item in enumerate(chunk, start=1):
            lines.append(f"### {gi + 1:02d}-{ii} `[{item['source']}]` (`{item['id']}`)")
            lines.append("")
            lines.append("**讨论的话题：**")
            lines.append("")
            for para in item["prompt"].split("\n"):
                lines.append(f"> {para}" if para.strip() else ">")
            lines.append("")
            lines.append("**精选参考回答：**")
            lines.append("")
            lines.append(item["response"])
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main():
    parser = argparse.ArgumentParser(description="Fetch and group SHP-2 and LIMA SFT reference corpora.")
    parser.add_argument("--source", choices=["shp2", "lima", "all"], default="all")
    parser.add_argument("--shp2-groups", type=int, default=40, help="Number of 8-item groups for SHP-2 (default: 40 -> 320 items)")
    parser.add_argument("--lima-count", type=int, default=80, help="Number of items for GAIR/lima (default: 80)")
    parser.add_argument("--lima-file", type=str, default=None, help="Optional local path to GAIR/lima train.jsonl")
    parser.add_argument("--hf-token", type=str, default=None, help="Optional Hugging Face token for gated GAIR/lima")
    parser.add_argument("--out-dir", type=str, default=str(Path(__file__).resolve().parent), help="Output directory for markdown files")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.source in ("shp2", "all"):
        groups, counts = build_shp2_groups(num_groups=args.shp2_groups)
        md = render_shp2_markdown(groups, counts)
        out_md = out_dir / f"sft_shp2_{args.shp2_groups}groups.md"
        out_md.write_text(md, encoding="utf-8")
        print(f"[DONE] Wrote SHP-2 markdown to {out_md} ({out_md.stat().st_size / 1024:.1f} KB)")

    if args.source in ("lima", "all"):
        try:
            rows = fetch_lima_rows(args.lima_file, args.hf_token)
            picked = select_lima_80(rows, target=args.lima_count)
            md = render_lima_markdown(picked, group_size=8)
            out_md = out_dir / f"sft_lima_{args.lima_count}.md"
            out_md.write_text(md, encoding="utf-8")
            print(f"[DONE] Wrote LIMA markdown to {out_md} ({out_md.stat().st_size / 1024:.1f} KB)")
        except PermissionError as e:
            print(f"[LIMA SKIPPED] {e}", file=sys.stderr)
            if args.source == "lima":
                sys.exit(2)
        except urllib.error.HTTPError as e:
            print(f"[LIMA HTTP ERROR] {e.code} {e.reason} (请确认已在网页端点击同意 GAIR/lima 协议且 Token 有效)", file=sys.stderr)
            if args.source == "lima":
                sys.exit(2)


if __name__ == "__main__":
    main()
