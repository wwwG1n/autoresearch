"""ar watch：普通程序在后台盯实验，不调用模型、不花额度。有事要处理才结束，由此叫醒主力。

以前每 40 分钟叫醒一次主力，没事也要把整段对话重读一遍，很贵。现在：
- 程序每 5 分钟看一次：新结果、失败、空卡、排队、变慢、重启、磁盘、额度、项目自己调度的程序、到期的待做；
- 同一件事只叫一次；连不上、看门狗没更新这类常常自己会好的，连续三次才叫；
- 一直没事，每 50 分钟也叫一次（白天和睡眠模式一样）做全面检查，因为重复计算、数据读取慢这类问题程序看不出来；
- 主力自己没额度停住时先不叫，恢复后再叫，免得白叫一次就没人盯了。
Claude 和 Gemini 放后台运行，它结束时会自动收到通知。Codex 收不到通知，用 ar wait 在前台等。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

from .common import ARError, find_project_root, now_iso
from .wait import EVERY

FILE = ".git/ar-watch.json"
TICK = 300
DEEP = EVERY * 60                    # 隔这么久做一次全面检查
IDLE = 1800
FORGET = 2 * 3600                    # 一件事消失这么久以后又出现，算新的
STRIKES = 3
FLAKY = {"unreachable", "watchdog_dead", "watchdog_stale", "gpu_query"}
ERR_RE = re.compile(r"Traceback \(most recent|\b\w*(?:Error|Exception)\b:|out of memory|No space left|Segmentation fault|\bKilled\b|\bloss[=: ]+nan\b", re.I)


def load(root: Path) -> dict:
    try:
        d = json.loads((root / FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root: Path, st: dict) -> None:
    p = root / FILE
    if p.parent.is_dir():
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)


def on(root: Path, now: float | None = None) -> bool:
    """有没有程序在盯。"""
    return (now or time.time()) - load(root).get("beat", 0) < TICK * 4


def _key(text: str) -> str:
    """同一件事只是时长、百分比变了，不算新的。"""
    return re.sub(r"\d+(?:\.\d+)?\s*(?=分钟|小时|秒|%|个|GB|G\b)", "#", text)


# ---------------- 看一遍 ----------------
def _external(root: Path, st: dict, now: float, covered: set) -> tuple[list, list[str]]:
    """项目自己调度的程序。返回 (持续存在的问题 [(文字, 要连续几次)], 只发生一次的事)。"""
    from . import external
    rep, state, once = external.look(root), [], []
    for j in rep["jobs"]:
        who = f"{j['id']} {j['what']}"
        if not j["n"]:
            state.append((f"{who}：没有进程在跑了，确认是跑完了还是挂了", 1))
            continue
        if j["stale"]:
            state.append((f"{who}：日志超过 {external.STALE_MIN} 分钟没更新", 2))
        state += [(f"{who}：日志里有报错：{x[:160]}", 1) for x in j["tail"] if ERR_RE.search(x)]
        old = st.setdefault("hits", {}).get(j["id"])
        once += [f"{who}：{x[:160]}" for x in j["hits"] if old is not None and x not in old]      # 第一次看只记住，不当成新消息
        st["hits"][j["id"]] = j["hits"]
    state += [(f"{x}（没登记的显卡任务，认一下：ar external add）", 1) for x in rep["strange"]]
    if rep["failed"]:
        state.append(("有服务器的真实进程看不到，查连接和显卡", STRIKES))
    idle, old = {}, st.get("idle") or {}
    for c in rep["cards"] if rep["active"] else []:
        if c["server"] not in covered and not c["others"] and (c["used"] or 0) < 1000 and (c["util"] or 0) <= 5:
            k = f"{c['server']} 卡 {c['gpu']}"
            idle[k] = old.get(k, now)
            if now - idle[k] >= IDLE:
                state.append((f"{k} 空了 {(now - idle[k]) / 60:.0f} 分钟，项目自己的调度程序没用上它", 1))
    st["idle"] = idle
    return state, once


def scan(root: Path, st: dict, now: float | None = None) -> list[str]:
    """看一遍，返回新出现的、需要主力处理的事。st 是跨次保留的记录。"""
    from . import adopt, quota, sleep, speed, sync, todo, wait
    from .project import load_state
    now, seen = now or time.time(), {}
    log = now - st.get("logged", 0) >= wait.EVERY * 60
    rep = sleep.patrol(root, seen, log=log)
    if log:
        st["logged"] = now
    state, once = [(f"锁定不一致：{p}", 1) for p in rep["locks"]], []
    for n, r in rep["servers"].items():
        if r["pulled"]:
            once.append(f"{n}：新结果 {'、'.join(r['pulled'])}，回填立项单和 LESSONS.md，再排下一批")
        state += [(f"{n}：{f['text']}\n    → {f['advice']}", STRIKES if f["kind"] in FLAKY else 1) for f in r["findings"]]
    sp = speed.look(root, seen)
    known = "\n".join(t for t, _ in state)
    state += [(x, 1) for x in speed.suspects(root, sp, now) if x not in known]
    once += [f"提速验证有结果：{x}" for x in sp["new_results"]]
    a, b = _external(root, st, now, {n for n, x in sp["servers"].items() if "error" not in x})
    state, once = state + a, once + b
    state += [(x, 1) for x in quota.advise(root) if x.startswith("[")]
    once += [f"[待做] {x}" for x in todo.reminders(root)] + [f"[接手前的旧任务] {x}" for x in adopt.reminders(root)]
    sync.auto(root)
    told, strikes, out = st.get("told") or {}, {}, []
    for text, need in state:
        k = _key(text)
        strikes[k] = (st.get("strikes") or {}).get(k, 0) + 1
        if k in told:
            told[k] = now
        elif strikes[k] >= need:
            told[k] = now
            out.append(text)
    st["told"], st["strikes"] = {k: t for k, t in told.items() if now - t < FORGET}, strikes
    if not wait.busy(root) and load_state(root).get("mode") != "sleep":     # 睡眠模式下没有实验更要叫，卡不能空着
        st.pop("busy_since", None)
    else:
        since = max(st.setdefault("busy_since", now), wait._last(root).get("ar-patrol", 0), st.get("deep", 0))
        if now - since >= DEEP:
            st["deep"] = now
            once.append(f"该做一次全面检查了（每 {EVERY} 分钟一次）：照 .claude/commands/ar-patrol.md 从头做，重点查程序看不出来的——重复计算、数据读取慢、代码本身慢")
    return once + out


# ---------------- 一直盯 ----------------
def _limited(root: Path, sid: str | None, now: float) -> bool | None:
    """主力停在没额度上：True 还没恢复，False 已恢复，None 没停住。"""
    from . import guard, session
    hit = guard.limit_hit(session.load_state(root, sid).get("transcript")) if sid else None
    return None if not hit else now < (hit["reset"] or (hit["at"] or 0) + guard.RETRY) + 60


def _me(root: Path) -> str | None:
    from . import session
    try:
        return session.current_sid(root)
    except ARError:
        return None


def run(root: Path, minutes: float | None = None, sleep=time.sleep) -> list[str] | None:
    """有事返回要处理的事；到 minutes 还没事、或不该由这一份盯了，返回 None 或空列表。"""
    from . import guard, session, sync
    sid, old, end = _me(root), load(root), time.time() + minutes * 60 if minutes else None
    if old.get("pid") and old.get("pid") != os.getpid() and old.get("sid") == sid and on(root) and guard._born(old["pid"]) == old.get("born"):
        raise ARError("已经有一个在盯了，不用再开")
    token = uuid.uuid4().hex
    _save(root, {**old, "token": token, "pid": os.getpid(), "born": guard._born(os.getpid()), "sid": sid, "beat": time.time()})
    while True:
        st, now = load(root), time.time()
        if st.get("token") != token or sync.inactive(root) or (sid and session.load_state(root, sid).get("handed_off")):
            return []                                         # 换了别的对话或电脑在盯
        try:
            due = [*(st.get("due") or []), *scan(root, st, now)]
        except Exception as e:                                # noqa: BLE001  一次没看成，下次再看；一直不成就要说
            st["errors"] = st.get("errors", 0) + 1
            due = [*(st.get("due") or [])] + ([f"盯守程序连续 {st['errors']} 次没看成：{type(e).__name__}: {e}"] if st["errors"] == STRIKES else [])
        else:
            st["errors"] = 0
        lim = _limited(root, sid, now)
        if lim is False:
            due.insert(0, "刚才额度用完停住了，现在恢复了：接着做没做完的")
        ready = bool(due) and not lim
        if load(root).get("token") != token:
            return []
        _save(root, {**st, "due": [] if ready else due, "beat": 0 if ready else time.time()})
        if ready:
            return due
        left = end - time.time() if end else TICK
        if left <= 0:
            return None
        sleep(min(TICK, left))


def show(due: list[str]) -> str:
    return (f"[叫醒] {now_iso()} 有 {len(due)} 件事要处理：\n" + "\n".join(f"- {x}" for x in due) +
            "\n只处理这几件，做法见 .claude/commands/ar-patrol.md，不用把整套巡查重做一遍。处理完马上再把 ar watch 放后台运行，不然没人盯。")


def _cmd(a):
    due = run(find_project_root())
    print(show(due) if due else "[不用管] 已经由别的对话或别的电脑在盯，这个结束了。不要再开。")


def register(sub):
    s = sub.add_parser("watch", help="在后台盯实验：不花额度，有事才结束并叫醒主力（放后台运行）")
    s.set_defaults(func=_cmd)
