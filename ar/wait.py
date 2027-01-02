"""ar wait：给收不到后台通知的主力（Codex）用。和 ar watch 看的是同样的事，在前台等，有事或到时间就返回。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .common import ARError, find_project_root

FILE = ".git/ar-wait.json"
EVERY = 50                           # 分钟。白天和睡眠模式一样，隔这么久叫醒主力全面巡检一次


def busy(root: Path) -> bool:
    """有实验在跑或排队，包括登记过的、项目自己调度的程序。"""
    from . import external, session
    from .remote import local_jobs
    return external.active(root) or any(not session._ended(root, j) for j in local_jobs(root))


def interval_note(root: Path) -> str:
    """巡查完、提交实验后，没有程序在盯就提醒主力开。"""
    from . import quota, watch
    from .selfcheck import TIMERS
    return "[盯守] 后台程序在盯，有事会叫醒你。还挂着巡查定时就取消，别重复花额度" if watch.on(root) else f"[盯守] 没有程序在盯。{TIMERS[quota.acting_main(root)]}"


def _last(root: Path) -> dict:
    try:
        return json.loads((root / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(root: Path, new: dict) -> None:
    p = root / FILE
    if p.parent.is_dir():
        p.write_text(json.dumps({**_last(root), **new}), encoding="utf-8")


def mark(root: Path, name: str) -> None:
    """巡查运行了、提速检查交了：记下时间。"""
    _save(root, {name: time.time()})


def overdue(root: Path, now: float | None = None) -> list[str]:
    """有实验在跑或排队，却没有程序在盯，或很久没交提速检查。"""
    from . import watch
    now = now or time.time()
    try:
        if not busy(root):
            return []
    except ARError:                                           # 队列文件坏了由别处报
        return []
    out, st = [], watch.load(root)
    if not watch.on(root, now):
        out.append("有实验在跑或排队，但没有程序在盯")
    since = max(_last(root).get("ar-speed", 0), st.get("busy_since", now))
    if now - since > watch.DEEP * 4:
        out.append(f"已经 {(now - since) / 60:.0f} 分钟没交提速检查。最久 {EVERY * 3} 分钟就该做一次全面检查")
    return out


def nag(root: Path, who: str | None = None) -> str | None:
    """给 hook 用：该做的定时没做，就提醒一次；半小时内不重复。"""
    if time.time() - _last(root).get("nag", 0) < 1800:
        return None
    late = overdue(root)
    if not late:
        return None
    from . import quota
    from .selfcheck import TIMERS
    _save(root, {"nag": time.time()})
    return f"【autoresearch】{'；'.join(late)}。做完手头这一步就补上：{TIMERS[who or quota.acting_main(root)]}"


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
    from .todo import reminders
    for x in reminders(root):
        print("[待做]", x)
    from . import watch
    got = watch.run(root, a.minutes)
    print(watch.show(got).replace("再把 ar watch 放后台运行，不然没人盯", "再运行 ar wait") if got else
          "还没有要处理的事。没有别的活就再运行一次 ar wait" if got is None else "[不用管] 已经由别的对话或别的电脑在盯，不要再运行")


def register(sub):
    s = sub.add_parser("wait", help="在前台等实验的动静，有事就返回（收不到后台通知的 agent 用）")
    s.add_argument("--minutes", type=float, default=30, help="最多等几分钟就返回，默认 30")
    s.set_defaults(func=_cmd)
