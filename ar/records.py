"""交接用：把原始聊天记录导出成 agent 能分段读的文本。

原始记录（Claude Code / Codex / Gemini 写在本机的 jsonl）在上下文压缩后仍然完整；压缩生成的摘要会剔除，
所以交接总结依据的是真实对话，不是压缩后的内容。
导出放在 handoff/records/<交接单>/，自带 .gitignore，不进 git（聊天里可能有敏感内容）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .common import ARError

CHUNK = 18000                  # 每段字数：保证一次能读完一整段
TOOL_IN, TOOL_OUT = 600, 400   # 工具调用和结果只留开头，正文一字不删
NOISE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _short(x, n: int) -> str:
    s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
    s = s.strip()
    return s if len(s) <= n else s[:n] + f"…（共 {len(s)} 字，已截断）"


def _claude(d: dict) -> list[str]:
    if d.get("type") not in {"user", "assistant"} or d.get("isCompactSummary") or d.get("isSidechain"):
        return []
    c, who = (d.get("message") or {}).get("content"), "用户" if d["type"] == "user" else "agent"
    out = []
    for b in [{"type": "text", "text": c}] if isinstance(c, str) else c or []:
        if b.get("type") == "text":
            t = NOISE.sub("", b.get("text") or "").strip()
            if t:
                out.append(f"### {who} {(d.get('timestamp') or '')[:16]}\n{t}")
        elif b.get("type") == "tool_use":
            out.append(f"[调用 {b.get('name')}] {_short(b.get('input'), TOOL_IN)}")
        elif b.get("type") == "tool_result":
            r = b.get("content")
            if isinstance(r, list):
                r = "\n".join(x.get("text") or f"（{x.get('type')}）" for x in r if isinstance(x, dict))
            out.append(f"[结果] {_short(NOISE.sub('', r or ''), TOOL_OUT)}")
    return out


def _codex(d: dict) -> list[str]:
    p = d.get("payload") or {}
    if d.get("type") != "response_item":                      # compacted 等记录不要
        return []
    if p.get("type") == "message" and p.get("role") in {"user", "assistant"}:
        t = "\n".join(x.get("text") or "" for x in p.get("content") or [] if isinstance(x, dict)).strip()
        return [f"### {'用户' if p['role'] == 'user' else 'agent'} {(d.get('timestamp') or '')[:16]}\n{t}"] if t else []
    if str(p.get("type")).endswith("_call"):
        return [f"[调用 {p.get('name') or p['type']}] {_short(p.get('arguments') or p.get('input') or p.get('action') or '', TOOL_IN)}"]
    if str(p.get("type")).endswith("_output"):
        return [f"[结果] {_short(p.get('output') or '', TOOL_OUT)}"]
    return []


def _agy(d: dict) -> list[str]:
    who = {"USER_INPUT": "用户", "PLANNER_RESPONSE": "agent"}.get(d.get("type"))
    c, out = d.get("content"), []
    if who and isinstance(c, str) and c.strip():
        m = re.search(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", c, re.S)
        out.append(f"### {who} {(d.get('created_at') or '')[:16]}\n{(m.group(1) if m else c).strip()}")
    elif c:
        out.append(f"[{d.get('type')}] {_short(c, TOOL_OUT)}")
    return out + [f"[调用 {t.get('name')}] {_short(t.get('args'), TOOL_IN)}" for t in d.get("tool_calls") or []]


def parse(path: Path) -> list[str]:
    """认不出格式时原样保留每一行，不丢内容，也不假装看懂。"""
    out, known, raw = [], 0, []
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            got = _codex(d) if "payload" in d else _agy(d) if "step_index" in d else _claude(d)
            known += bool(got)
            out += got
            raw.append(line.strip())
    return out if known else ["（没认出记录格式，以下是原始行）", *raw] if raw else []


def write_chunks(items: list[str], d: Path, prefix: str) -> list[str]:
    d.mkdir(parents=True, exist_ok=True)
    (d.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    names, buf, size = [], [], 0

    def flush():
        nonlocal buf, size
        if buf:
            n = f"{prefix}_{len(names) + 1:03d}.md"
            (d / n).write_text("\n\n".join(buf) + "\n", encoding="utf-8")
            names.append(n)
        buf, size = [], 0
    for x in items:
        for i in range(0, len(x), CHUNK):                     # 单条就超长的也切开，不截断
            part = x[i:i + CHUNK]
            if size + len(part) > CHUNK:
                flush()
            buf.append(part)
            size += len(part)
    flush()
    return names


def find_transcript(sid: str, hint: str | None, root: Path) -> Path:
    from .sync import TRANSCRIPTS
    if hint and Path(hint).is_file():
        return Path(hint)
    hit = [*(Path.home() / ".claude" / "projects").glob(f"*/{sid}.jsonl"),
           *(Path.home() / ".codex" / "sessions").glob(f"*/*/*/*{sid}.jsonl"),
           *([root / TRANSCRIPTS / f"{sid}.jsonl"] if (root / TRANSCRIPTS / f"{sid}.jsonl").is_file() else [])]   # 换设备后从档案柜取回的
    if not hit:
        raise ARError(f"找不到会话 {sid} 的原始聊天记录，不能只凭压缩后的内容写交接单")
    return max(hit, key=lambda p: p.stat().st_size)


def reviewer_items(root: Path, name: str, since: str | None) -> list[str]:
    """协作 agent 的完整往来：每次发给它的提示词 + 它的回复，按时间排。since 是上次交接的时间。"""
    out = []
    for p in sorted((root / "reviews").glob(f"*/*_{name}.md"), key=lambda p: p.name):
        t = p.read_text(encoding="utf-8")
        m = re.search(r"^time: (.+)$", t, re.M)
        if since and m and m.group(1) <= since:
            continue
        q = p.with_name(p.stem + "_prompt.md")
        out.append(f"### 发给 {name}（{p.parent.name}）\n{q.read_text(encoding='utf-8') if q.exists() else '（提示词缺失）'}")
        out.append(f"### {name} 的回复\n{t}")
    return out
