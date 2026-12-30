"""ar wait：给没有定时循环功能的主力（Codex、Gemini）用。最多等几分钟就返回，告诉它现在该做哪件定时的事。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .common import ARError, find_project_root, load_yaml

FILE = ".git/ar-wait.json"
WHAT = {"ar-patrol": "巡查", "ar-speed": "提速自查"}


def busy(root: Path) -> bool:
    """有实验在跑或排队，包括登记过的、项目自己调度的程序。"""
    from . import external, session
    from .remote import local_jobs
    return external.active(root) or any(not session._ended(root, j) for j in local_jobs(root))


def _every(root: Path) -> dict:
    """睡眠模式，或白天有实验在跑、排队：20 分钟巡查一次；白天没有实验：一小时一次。"""
    try:
        often = (load_yaml(root / "STATE.yaml") or {}).get("mode") == "sleep" or busy(root)
    except ARError:                                           # 队列文件坏了由别处报；看不清时宁可勤一点
        often = True
    return {"ar-patrol": 20 if often else 60, "ar-speed": 30}


def interval_note(root: Path) -> str:
    """巡查完、提交实验后告诉主力现在该用哪个间隔。"""
    from . import quota
    from .selfcheck import TIMERS
    m = _every(root)["ar-patrol"]
    return (f"[巡查间隔] 现在应该每 {m} 分钟一次" + ("" if m == 20 else "（没有实验在跑或排队）") +
            f"。你挂的定时不是这个间隔就取消旧的、换成新的，已经是就不动。{TIMERS[quota.acting_main(root)]}")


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
    """巡查、提速自查真的运行了：记下时间。"""
    _save(root, {name: time.time()})


def overdue(root: Path, now: float | None = None) -> list[str]:
    """有实验在跑或排队，却超过 1.5 个周期没巡查 / 自查：多半是定时没挂上。"""
    now, last = now or time.time(), _last(root)
    try:
        if not busy(root):
            return []
    except ARError:                                           # 队列文件坏了由别处报
        return []
    out = []
    for k, m in _every(root).items():
        if k not in last:
            out.append(f"有实验在跑或排队，但从没做过{WHAT[k]}")
        elif now - last[k] > m * 90:
            out.append(f"已经 {(now - last[k]) / 60:.0f} 分钟没做{WHAT[k]}，应该每 {m} 分钟一次")
    return out


def nag(root: Path) -> str | None:
    """给 agy 的 hook 用：该做的定时没做，就提醒一次；半小时内不重复。"""
    if time.time() - _last(root).get("nag", 0) < 1800:
        return None
    late = overdue(root)
    if not late:
        return None
    from .selfcheck import TIMERS
    _save(root, {"nag": time.time()})
    return f"【autoresearch】{'；'.join(late)}。做完手头这一步就补做，并把定时挂上：{TIMERS['gemini']}"


def due(root: Path, now: float) -> list[str]:
    last = _last(root)
    out = [k for k, m in _every(root).items() if now - last.get(k, 0) >= m * 60]
    if out:
        _save(root, {k: now for k in out})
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
    from .todo import reminders
    for x in reminders(root):
        print("[待做]", x)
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
