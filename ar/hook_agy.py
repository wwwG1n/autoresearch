"""Gemini（Antigravity CLI）的 PreToolUse hook。

agy 只认"退出码 0 + JSON"的拒绝；hook 自己崩溃或超时会放行，所以这里把所有异常都转成拒绝。
解释器启动失败这类情况拦不住，靠巡查时的锁定哈希核对兜底。"""
from __future__ import annotations

import json
import os
import re
import sys

from . import hook_pretooluse as base, session

EDIT = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}   # 后三个是旧名字


def decide(p: dict) -> str | None:
    call = p.get("toolCall") or {}
    name, args = call.get("name"), call.get("args")
    if not isinstance(args, dict):
        return "hook 收到的参数格式异常，保守拒绝。"
    q = {"ar_agent": "gemini", "session_id": p.get("conversationId"), "transcript_path": p.get("transcriptPath"),
         "cwd": p.get("cwd") or (p.get("workspacePaths") or [os.getcwd()])[0]}
    if name in EDIT:
        return base.decide({**q, "tool_name": "Write", "tool_input": {"file_path": args.get("Path") or args.get("TargetFile")}})
    if name == "run_command":
        if re.search(r"exempt|--waive", str(args.get("CommandLine"))) and session.agy_is_main(base.resolve_root(q["cwd"]), p):
            session.agy_user_said(base.resolve_root(q["cwd"]), q["session_id"], q["transcript_path"])   # 用户在对话里说过豁免没有
        tin = {"command": args.get("CommandLine")}
        why = base.decide({**q, "tool_name": "Bash", "tool_input": tin})
        if not why and os.name == "nt":
            why = base.decide({**q, "tool_name": "PowerShell", "tool_input": tin})
        return why
    return None


def main() -> int:
    base.utf8_streams()
    try:
        why = decide(json.load(sys.stdin))
    except Exception as e:                                    # noqa: BLE001
        why = f"锁定 hook 出错，保守拒绝：{type(e).__name__}: {e}"
    print(json.dumps({"decision": "deny", "reason": why} if why else {}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
