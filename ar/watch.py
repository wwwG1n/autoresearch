"""ar watch：普通程序在后台盯实验，不调用模型、不花额度。有事要处理才结束，由此叫醒主力。

以前每 40 分钟叫醒一次主力，没事也要把整段对话重读一遍，很贵。现在：
- 程序每 5 分钟看一次：新结果、失败、空卡、排队、变慢、重启、磁盘、额度、项目自己调度的程序、到期的待做；
- 同一件事只叫一次；连不上、看门狗没更新这类常常自己会好的，连续三次才叫；
- 50 分钟没叫过，就叫一次（白天和睡眠模式一样；刚因为别的事叫过的重新计时，最久 150 分钟必做一次）做全面检查，因为重复计算、数据读取慢这类问题程序看不出来；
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

from .common import ARError, append_text, find_project_root, now_iso
from .wait import EVERY

FILE = ".git/ar-watch.json"
LOG = "night_reports/wakes.log"       # 每次为什么叫醒，嫌叫得多时拿它数
TICK = 300
DEEP = EVERY * 60                    # 隔这么久做一次全面检查
FORGET = 2 * 3600                    # 一件事消失这么久以后又出现，算新的
STRIKES = 3
SOFT = 2                             # 再看一次（5 分钟后）还在才算；正好有别的事要叫时，一起说，不再单独叫一次
GAP = 1800                           # 隔这么久没看过（主力在忙、电脑睡眠），"持续了多久"重新算
FLAKY = {"unreachable", "watchdog_dead", "watchdog_stale", "gpu_query"}
PASSING = {"queue_empty", "idle_with_queue", "idle_unmatched", "queue_short", "low_util"}     # 任务交接的空当里常常闪一下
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


def _key(text: str, of: dict | None = None) -> str:
    """同一件事只是时长、百分比、空着的是哪几张卡、同一组里的哪个任务变了，不算新的。of：{任务: 立项单}"""
    m = re.match(r"(\S+?：)(\S+) (所在卡平均利用率|已跑|已经重启过)", text)
    if m and (of or {}).get(m.group(2)):                      # 同一组的任务一个慢往往个个慢，说一次就够
        return f"{m.group(1)}{of[m.group(2)]} {m.group(3)}"
    text = re.sub(r"：.*(?=\n    → 远端看门狗会继续跑队列)", "：连不上", text, flags=re.S)                 # 连不上的报错每次写法可能不同
    text = re.sub(r"(?<=（没登记的).*|（\d\d-\d\d \d\d:\d\d）", "", text, flags=re.S)        # 同一个文件夹换了参数再跑；额度恢复时间变了
    text = re.sub(r"\d+(?:\.\d+)?\s*(?=分钟|小时|秒|%|个|GB|G\b)", "#", text)
    return re.sub(r"(?:、?卡 \d+ 空了 # ?分钟)+|空闲卡 \[[\d, ]*\]", "空卡", re.sub(r"(?<=的卡 )[\d、]+", "#", text))


# ---------------- 看一遍 ----------------
GONE, STALE = 10, 60                 # 分钟。项目自己的程序：进程没了、日志不动多久才算事；登记时写了 --wait 就按它
IDLE = 120                           # 它想下一步时卡空着是正常的，空这么久才算事


def _external(root: Path, st: dict, now: float, skip: set) -> tuple[list, list[str]]:
    """项目自己调度的程序。返回 (持续存在的问题 [(文字, 要连续几次)], 只发生一次的事)。skip：框架自己也在排任务的服务器，空卡由框架看。"""
    from . import external
    rep, state, once = external.look(root), [], []
    util = {(c["server"], c["gpu"]): c["util"] or 0 for c in rep["cards"]}
    gone, old_gone, limit, alive = {}, st.get("gone") or {}, {}, set()
    for j in rep["jobs"]:
        who, n = f"{j['id']} {j['what']}", j["server"]
        limit[n] = max(limit.get(n, 0), j["wait"] or IDLE)
        old = st.setdefault("hits", {}).get(j["id"])
        new = [x for x in j["hits"] if x not in (old or [])]
        once += [f"{who}：{x[:160]}" for x in new if old is not None]                             # 第一次看只记住，不当成新消息
        st["hits"][j["id"]] = [*(old or []), *new][-1000:]                                       # 几份日志轮流更新时，看过的不能忘
        err = next((x for x in reversed(j["tail"]) if ERR_RE.search(x)), None)                   # 报错后又接着往下打印的，是它自己处理了
        if not j["n"]:
            gone[j["id"]] = old_gone.get(j["id"], now)
            if err:
                state.append((f"{who}：没有进程在跑了，日志最后是报错：{err[:160]}", SOFT))
            elif now - gone[j["id"]] >= (j["wait"] or GONE) * 60:
                state.append((f"{who}：没有进程在跑了，确认是跑完了还是挂了。以后不再用它，就 ar external remove {j['id']}，不然这台空着不会提醒", 1))
            continue
        alive.add(n)
        if err:
            state.append((f"{who}：日志停在报错上：{err[:160]}", SOFT))
        if j["log_min"] is not None and j["log_min"] >= (j["wait"] or STALE) and not any(util.get((n, g), 0) >= 20 for g in j["gpu"]):    # 卡还在忙，只是没写日志
            state.append((f"{who}：日志 {j['log_min']} 分钟没更新，卡也没在算", SOFT))
    st["gone"] = gone
    for x in rep["strange"]:
        where, _, cmd = x.partition("：在 ")[2].partition("：")
        state.append((f"{x.partition('：')[0]}：在 {where}（没登记的显卡任务，认一下：ar external add，别人的加 --not-mine）：{cmd}", SOFT))
    if rep["failed"]:
        state.append(("有服务器的真实进程看不到，查连接和显卡", STRIKES))
    idle, old, long = {}, st.get("idle") or {}, {}
    for c in rep["cards"]:
        n = c["server"]
        if n in limit and n not in skip and not c["others"] and (c["used"] or 0) < 1000 and (c["util"] or 0) <= 5:
            k = f"{n} {c['gpu']}"
            idle[k] = old.get(k, now)
            if n in alive and now - idle[k] >= limit[n] * 60:       # 进程都没了的，上面已经报过
                long.setdefault(n, []).append(c["gpu"])
    st["idle"] = idle
    state += [(f"{n} 的卡 {'、'.join(map(str, g))} 空了 {limit[n]:g} 分钟以上，{n} 上项目自己的程序没用上", 1) for n, g in long.items()]
    return state, once


def scan(root: Path, st: dict, now: float | None = None) -> list[str]:
    """看一遍，返回新出现的、需要主力处理的事。st 是跨次保留的记录。"""
    from . import quota, remote, sleep, speed, sync, todo, wait
    from .project import load_state
    now, seen = now or time.time(), {}
    if now - st.get("looked", now) > GAP:
        for k in ("gone", "idle", "strikes"):
            st.pop(k, None)
    st["looked"] = now
    log = now - st.get("logged", 0) >= wait.EVERY * 60
    rep = sleep.patrol(root, seen, log=log)
    if log:
        st["logged"] = now
    state, once = [(f"锁定不一致：{p}", 1) for p in rep["locks"]], []
    for n, r in rep["servers"].items():
        bad = {str(j.get("run_id")) for j in (seen.get(n) or {}).get("failed") or []} if isinstance(seen.get(n), dict) else set()
        good = [x for x in r["pulled"] if x not in bad]       # 失败的下面会报；自己停掉的不用报
        if good:
            once.append(f"{n}：新结果 {'、'.join(good)}，回填立项单和 LESSONS.md，再排下一批")
        state += [(f"{n}：{f['text']}\n    → {f['advice']}", STRIKES if f["kind"] in FLAKY else SOFT if f["kind"] in PASSING else 1) for f in r["findings"]]
    sp = speed.look(root, seen)
    known = "\n".join(t for t, _ in state)
    told_idle = tuple(f"{n}：卡 " for n, r in rep["servers"].items() if any(f["kind"] in {"queue_empty", "idle_with_queue", "idle_unmatched"} for f in r["findings"]))
    state += [(x, SOFT) for x in speed.suspects(root, sp, now) if x not in known and not x.startswith(told_idle)]     # 空卡已经说过一次
    once += [f"提速验证有结果：{x}" for x in sp["new_results"]]
    a, b = _external(root, st, now, {n for n, x in sp["servers"].items() if x.get("running") or x.get("pending")})
    state, once = state + a, once + b
    state += [(x, 1) for x in quota.advise(root) if x.startswith("[")]
    once += [f"[待做] {x}" for x in todo.reminders(root)]                 # 接手前的旧任务全面检查时会列，这里不叫
    sync.auto(root)
    of = {j["job_id"]: j.get("proposal") for j in remote.local_jobs(root)}
    told, strikes, out, wait_more = st.get("told") or {}, {}, [], {}
    for text, need in state:
        k = _key(text, of)
        strikes[k] = (st.get("strikes") or {}).get(k, 0) + 1
        if k in told:
            told[k] = now
        elif strikes[k] >= need:
            told[k] = now
            out.append(text)
        elif need == SOFT:
            wait_more[k] = text
    if not wait.busy(root) and load_state(root).get("mode") != "sleep":     # 睡眠模式下没有实验更要叫，卡不能空着
        st.pop("busy_since", None)
    else:
        full = max(st.setdefault("busy_since", now), wait._last(root).get("ar-patrol", 0), st.get("deep", 0))
        if now - max(full, st.get("woke", 0)) >= DEEP or now - full >= DEEP * 3:     # 刚因为别的事叫过，就不再单独叫一次
            st["deep"] = now
            once.append(f"该做一次全面检查了（{EVERY} 分钟没别的事就做一次）：照 .claude/commands/ar-patrol.md 从头做，重点查程序看不出来的——重复计算、数据读取慢、代码本身慢")
    if once or out:                                           # 反正要叫，拿不准的一起说
        out += [x for k, x in wait_more.items() if k not in told]
        told.update(dict.fromkeys(wait_more, now))
    st["told"], st["strikes"] = {k: t for k, t in told.items() if now - t < (86400 if "（没登记的" in k else FORGET)}, strikes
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
        if ready:
            st["woke"] = now
            append_text(root / LOG, "".join(f"{now_iso()} {x.splitlines()[0]}\n" for x in due))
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
