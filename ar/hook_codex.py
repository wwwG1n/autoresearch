"""Codex 的 PreToolUse hook：把 Codex 的输入换成统一格式，交给 hook_pretooluse 判断。退出码 2 = 拦截。"""
from __future__ import annotations

import json
import os
import re
import sys

from . import hook_pretooluse as base

PATCH = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)


def decide(p: dict) -> str | None:
    p = {**p, "ar_agent": "codex"}
    tool, tin = p.get("tool_name"), p.get("tool_input")
    if tool == "apply_patch":
        files = PATCH.findall(str((tin or {}).get("command") or "")) if isinstance(tin, dict) else []
        if not files:
            return "看不出 apply_patch 要改哪个文件，保守拒绝。"
        for f in files:
            why = base.decide({**p, "tool_name": "Write", "tool_input": {"file_path": f}})
            if why:
                return why
        return None
    why = base.decide(p)
    if not why and tool == "Bash" and os.name == "nt":        # Windows 上 Codex 的命令可能由 PowerShell 执行，两种写法都查
        why = base.decide({**p, "tool_name": "PowerShell"})
    return why


def main() -> int:
    base.utf8_streams()
    try:
        why = decide(json.load(sys.stdin))
    except Exception as e:                                    # noqa: BLE001
        why = f"锁定 hook 出错，保守拒绝：{type(e).__name__}: {e}"
    if why:
        print(why, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
