"""Gemini（Antigravity CLI）的 PreInvocation hook：每次调用模型前数一下压缩了几次，满了就插一条交接提醒；定时巡查漏了也提醒。

agy 没有"压缩后"这个事件，但每压缩一次会在聊天记录里写一条 type 为 CHECKPOINT 的记录，数它就行。
只记录和提醒，出任何问题都放过，不能影响会话本身。输出格式不能多任何字段，否则 agy 整条不认。"""
from __future__ import annotations

import json
import os
import sys

from . import session


def handle(p: dict) -> dict:
    from .hook_pretooluse import resolve_root
    root = resolve_root(p.get("cwd") or (p.get("workspacePaths") or ["."])[0])
    if not session.agy_is_main(root, p):
        session.agy_hooked(root, p.get("conversationId"))
        return {}
    if session.is_reviewer(root, p.get("conversationId"), p.get("lastUserInput")):
        return {}
    sid = p.get("conversationId")
    session.agy_mark(root, sid)
    # 这时聊天记录可能还没写进用户这句话，所以只提示；真正核对是不是用户说的，在执行 ar exempt 时做
    text = (session.exempt_hint(p.get("lastUserInput"), sid) if p.get("invocationNum") == 0 else None) or \
        (session.heir_hint(root, sid) if p.get("invocationNum") == 0 else None) or \
        session.on_agy_invocation(root, sid, p.get("transcriptPath"))
    if not text and not session.is_exempt(root, sid) and not session.retired_reason(root, sid):
        from .wait import nag
        from . import intro
        from .todo import nudge
        text = nag(root, "gemini") or (intro.nudge(root) or nudge(root) if p.get("invocationNum") == 0 else None)     # 介绍和待做只在用户刚说完话时带上
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}


def main() -> int:
    try:
        out = handle(json.loads(sys.stdin.buffer.read().decode("utf-8", "replace")))
    except Exception:                                         # noqa: BLE001
        out = {}
    print(json.dumps(out))                                    # 全用 ASCII，不受终端编码影响
    return 0


if __name__ == "__main__":
    sys.exit(main())
