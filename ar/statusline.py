"""Claude Code 状态栏：顺手记下 5 小时 / 周额度，显示内容仍由用户自己配置的状态栏程序决定。任何异常都不影响会话。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


def save(d: dict) -> None:
    from . import quota
    from .hook_pretooluse import resolve_root
    rl = d.get("rate_limits") or {}
    w = {k: {"used": float(rl[s]["used_percentage"]), "reset": rl[s].get("resets_at")}
         for k, s in (("5h", "five_hour"), ("week", "seven_day")) if (rl.get(s) or {}).get("used_percentage") is not None}
    if w:
        root = resolve_root(d.get("cwd") or ".")
        old = (quota._load(root).get("claude") or {}).get("windows") or {}
        if {**old, **w} != old:                               # 数值没变就不写，状态栏刷新很频繁
            quota.record(root, "claude", {**old, **w})


def user_line(raw: str) -> str:
    try:
        conf = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8")).get("statusLine") or {}
    except (OSError, ValueError):
        return ""
    cmd = conf.get("command")
    if not cmd or "ar.statusline" in cmd:
        return ""
    bash = shutil.which("bash")
    r = subprocess.run([bash, "-c", cmd] if bash else cmd, shell=not bash, input=raw, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=10)
    return r.stdout


def main() -> int:
    from .hook_pretooluse import utf8_streams
    utf8_streams()
    raw = sys.stdin.read()
    for f in (lambda: save(json.loads(raw)), lambda: sys.stdout.write(user_line(raw))):
        try:
            f()
        except Exception:                                     # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
