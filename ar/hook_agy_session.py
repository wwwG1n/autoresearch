"""Gemini（Antigravity CLI）的 PreInvocation hook：每次调用模型前数一下压缩了几次，满了就插一条交接提醒。

agy 没有"压缩后"这个事件，但每压缩一次会在聊天记录里写一条 type 为 CHECKPOINT 的记录，数它就行。
只记录和提醒，出任何问题都放过，不能影响会话本身。输出格式不能多任何字段，否则 agy 整条不认。"""
from __future__ import annotations

import json
import os
import sys

from . import session


def handle(p: dict) -> dict:
    if p.get("rootConversationId") not in (None, "", p.get("conversationId")):     # agy 自己派出的子对话，不是主 agent
        return {}
    from .hook_pretooluse import resolve_root
    root = resolve_root(p.get("cwd") or (p.get("workspacePaths") or ["."])[0])
    if session.is_reviewer(root, p.get("conversationId"), p.get("lastUserInput")):
        return {}
    text = session.on_agy_invocation(root, p.get("conversationId"), p.get("transcriptPath"))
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
