"""ar wait：给没有定时循环功能的主力（Codex、Gemini）用。最多等几分钟就返回，告诉它现在该做哪件定时的事。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .common import ARError, find_project_root, load_yaml

FILE = ".git/ar-wait.json"


def due(root: Path, now: float) -> list[str]:
    mode = (load_yaml(root / "STATE.yaml") or {}).get("mode")
    every = {"ar-patrol": 20 if mode == "sleep" else 60, "ar-speed": 30}
    p = root / FILE
    try:
        last = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    out = [k for k, m in every.items() if now - last.get(k, 0) >= m * 60]
    if out:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({**last, **{k: now for k in out}}), encoding="utf-8")
    return out


def _cmd(a):
    if not 0 < a.minutes <= 60:
        raise ARError("--minutes 要在 0 到 60 之间")
    root = find_project_root()
    from . import session
    try:
        sid = session.current_sid(root)
        n = session.codex_compactions(root, sid)
        if n >= session.THRESHOLD and not session.load_state(root, sid).get("handed_off"):
            print(f"本会话已自动压缩 {n} 次。做完手头这一步后，读 .claude/commands/ar-handoff.md 自行交接，不需要询问用户。")
            return
    except ARError:
        pass
    end = time.time() + a.minutes * 60
    while True:
        got = due(root, time.time())
        if got:
            print("到点了，依次执行：" + "、".join(f".claude/commands/{x}.md" for x in got))
            return
        if time.time() >= end:
            print("还没到点。没有别的事就再运行一次 ar wait")
            return
        time.sleep(min(20, max(0.1, end - time.time())))


def register(sub):
    s = sub.add_parser("wait", help="等到该巡查或提速自查时返回（没有定时循环的 agent 用）")
    s.add_argument("--minutes", type=float, default=5, help="最多等几分钟就返回，默认 5")
    s.set_defaults(func=_cmd)
