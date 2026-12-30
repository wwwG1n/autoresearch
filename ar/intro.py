"""第一次用这个框架时，主力先给用户介绍一遍。每台电脑只主动介绍一次；用户想再听，说「介绍一下框架」。

内容固定写在 docs/框架介绍.md，不靠 agent 临场发挥。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import sync
from .common import ARError, FRAMEWORK_ROOT, load_yaml, now_iso

DOC = FRAMEWORK_ROOT / "docs" / "框架介绍.md"
SEEN = "intro.json"
HOW = ("用户第一次在这台电脑上用这个框架。先单独运行 ar intro，把内容完整、好懂地讲给他听（可以直接贴原文），问他有没有疑问，"
       "再接着办他的事。他说不用听就跳过，不勉强")


def pending() -> str | None:
    return None if (sync.HOME / SEEN).is_file() else HOW


def nudge(root: Path) -> str | None:
    """用户说话时由 hook 带给主力。只在还没开工的项目里提，不打断正在做的项目。"""
    if (load_yaml(root / "STATE.yaml", default={}) or {}).get("stage") != "intro" or not pending():
        return None
    return f"【autoresearch】{HOW}。"


def _cmd(a):
    if os.environ.get("AR_REVIEWER"):
        raise ARError("这是主力用的，协作 agent 不用运行")
    print(DOC.read_text(encoding="utf-8"))
    print("---\n[给 agent] 把上面的内容讲给用户，不要只说「已介绍」，也不要自己加没有的功能。讲完问他有没有疑问。")
    sync.HOME.mkdir(parents=True, exist_ok=True)
    (sync.HOME / SEEN).write_text(json.dumps({"time": now_iso()}), encoding="utf-8")


def register(sub):
    s = sub.add_parser("intro", help="介绍这个框架：是什么、怎么走、你要做什么")
    s.set_defaults(func=_cmd)
