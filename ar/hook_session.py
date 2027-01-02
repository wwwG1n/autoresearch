"""PostCompact / SessionStart / UserPromptSubmit hook：统计自动压缩次数并提醒交接；登记用户亲口要求的豁免授权。
这两个 hook 只记录和提醒，出任何问题都静默放过（退出码 0），不能影响会话本身。"""
from __future__ import annotations

import json
import os
import sys

from . import session


def handle(payload: dict) -> str | None:
    if os.environ.get("AR_REVIEWER"):                         # 协作 agent 的会话不计压缩次数：只看主 agent
        return None
    from .hook_pretooluse import resolve_root
    root = resolve_root(payload.get("cwd") or ".")
    event = payload.get("hook_event_name")
    if event == "PostCompact":
        session.on_compact(root, payload)
        return None
    if event == "UserPromptSubmit":
        said = session.on_user_prompt(root, payload)
        sid = payload.get("session_id")
        if session.is_exempt(root, sid) or session.retired_reason(root, sid):
            text = said
        else:
            from . import intro
            from .todo import nudge
            from .wait import nag
            text = "\n".join(x for x in (said, intro.nudge(root), nag(root), nudge(root)) if x)
        return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                  "additionalContext": text}}, ensure_ascii=False) if text else None
    if event == "SessionStart":
        text = session.on_session_start(root, payload)
        if text:
            return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                      "additionalContext": text}}, ensure_ascii=False)
    return None


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        out = handle(json.load(sys.stdin))
    except Exception as e:
        print(f"autoresearch 会话 hook 出错（已忽略）：{type(e).__name__}: {e}", file=sys.stderr)
        return 0
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
