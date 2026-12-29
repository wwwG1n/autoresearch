"""待做：用户说"先不做、以后再说"的实验和要确认的事，记进 待做.md，到时候程序主动提醒。

- 用户可以直接在「随手记」下面写一行，由主力整理成条目；也可以让主力用 ar todo add 记。
- 提醒条件写了就按条件提醒，30 天还没到也问一次；没写条件的每 7 天问一次还要不要做。
- 用户说"等到……再做"，而那个时候程序看不出来（等服务器修好、等老师回复）：每天让主力判断一次到了没有，到了就主动告诉用户。
- 在用户说话时、ar status、巡查、换阶段、交接单、新会话接手时出现，不靠谁记得。睡眠模式里不打扰，早上一起说。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import time
from pathlib import Path

from .common import ARError, TEMPLATE_DIR, file_lock, find_project_root, now_iso

FILE = "待做.md"
STAMP = ".git/ar-todo.json"                                   # 上次提醒的时间，不进提交
OPEN, DONE, DROP = "待做", "已做", "不做了"
STALE_DAYS = 7                                                # 没写提醒条件的，放这么久就问一次
STALE_COND = 30                                               # 写了条件但一直没到的
KINDS = ["实验", "确认", "其他"]
HEAD = re.compile(r"^###\s+(T-\d+)\s+\[(待做|已做|不做了)\]\s*(.*?)\s*$")
WAIT = "说好等到"
NOTES, ITEMS = "## 随手记", "## 条目"


def _read(root: Path) -> str:
    p = root / FILE
    return (p if p.is_file() else TEMPLATE_DIR / FILE).read_text(encoding="utf-8-sig")


def items(root: Path) -> list[dict]:
    out, cur = [], None
    for ln in _read(root).splitlines():
        m = HEAD.match(ln)
        if m:
            cur = {"id": m[1], "state": m[2], "title": m[3]}
            out.append(cur)
        elif ln.startswith("#"):
            cur = None
        elif cur is not None:
            f = re.match(r"-\s*([^：:]+)[：:]\s*(.*?)\s*$", ln)
            if f:
                cur[f[1].strip()] = f[2]
    return out


def open_items(root: Path) -> list[dict]:
    return [x for x in items(root) if x["state"] == OPEN]


def notes(root: Path) -> list[str]:
    """「随手记」里用户写了、还没整理成条目的。"""
    out, on = [], False
    for ln in _read(root).splitlines():
        if ln.startswith("## "):
            on = ln.startswith(NOTES)
        elif on and ln.strip() and not ln.lstrip().startswith((">", "<!--")):
            out.append(ln.strip().lstrip("-*").strip())
    return [x for x in out if x]


# ---------------- 什么时候提醒 ----------------
def parse_remind(text: str) -> list[tuple[str, str]]:
    from .project import STAGES
    out = []
    for c in filter(None, (x.strip() for x in re.split(r"[,，]", text or ""))):
        k, _, v = c.partition(":")
        ok = {"date": lambda: bool(_dt.date.fromisoformat(v)), "stage": lambda: v in STAGES,
              "exp": lambda: bool(re.fullmatch(r"[A-Za-z]\w*", v)), "first-result": lambda: not v}.get(k)
        try:
            good = ok is not None and ok()
        except ValueError:
            good = False
        if not good:
            raise ARError(f"提醒条件看不懂：{c}。可以写 date:2027-01-10、stage:5、exp:E012、first-result，多个用逗号隔开")
        out.append((k, v))
    return out


def _met(root: Path, conds: list[tuple[str, str]]) -> str | None:
    from . import proposal
    from .project import STAGES, load_state
    for k, v in conds:
        if k == "date" and _dt.date.today() >= _dt.date.fromisoformat(v):
            return f"到 {v} 了"
        if k == "stage" and STAGES.index(load_state(root)["stage"]) >= STAGES.index(v):
            return f"已经到阶段 {v}"
        if k == "exp" and any(v in [p.stem, *(m.get("exp_ids") or [])] and m.get("status") in proposal.CLOSED
                                for p, m, _ in proposal.all_proposals(root)):
            return f"{v} 收尾了"
        if k == "first-result" and proposal.has_first_result(root):
            return "主线已有第一个真实结果"
    return None


def _age(x: dict) -> int:
    try:
        return (_dt.date.today() - _dt.date.fromisoformat((x.get("改期时间") or x.get("记录时间", ""))[:10])).days
    except ValueError:
        return STALE_COND                                     # 用户手写的，没有时间：当成该问了


def _until(x: dict) -> str:
    """用户说的时机，没写就是空。"""
    w = x.get("什么时候做", "")
    return "" if w in {"", "没定"} else w


def due(root: Path) -> list[tuple[dict, str, bool]]:
    """[(条目, 为什么现在提醒, 要不要天天提)]"""
    out = []
    for x in open_items(root):
        try:
            why = _met(root, parse_remind(x.get("提醒条件", "")))
        except ARError as e:
            why = str(e)
        if why:
            out.append((x, why, True))
        elif _age(x) >= (STALE_COND if x.get("提醒条件") or _until(x) else STALE_DAYS):
            out.append((x, f"放了 {_age(x)} 天，问用户还要不要做", False))
        elif _until(x) and not x.get("提醒条件"):
            out.append((x, f"{WAIT}「{_until(x)}」再做：你判断到了没有，到了就主动告诉用户，没到不用提", True))
    return out


def _line(x: dict, why: str) -> str:
    return f"{x['id']} {x['title']}（{why}）"


def reminders(root: Path, now: float | None = None) -> list[str]:
    """巡查时用，同一条不反复念：条件到了的一天一次，放久了的 7 天一次。"""
    from .project import load_state
    if load_state(root).get("mode") == "sleep":
        return []
    now, p = now or time.time(), root / STAMP
    try:
        last = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    out = []
    for x, why, hit in due(root):
        if now - last.get(x["id"], 0) >= (1 if hit else STALE_DAYS) * 86400 - 3600:
            out.append(_line(x, why))
            last[x["id"]] = now
    if out and p.parent.is_dir():
        p.write_text(json.dumps(last), encoding="utf-8")
    return out


def nudge(root: Path) -> str | None:
    """用户说话时由 hook 带给主力；同一条一天最多一次。"""
    L = reminders(root)
    return ("【autoresearch 待做提醒】先回应用户这句话，再顺带处理：" + "；".join(L) +
            "。已经到时候的，用大白话问用户：现在做、改期，还是不做了。不要自己决定") if L else None


def summary(root: Path) -> list[str]:
    """ar status、接手交接单时用：总数、到时候的、没整理的。"""
    op, no = open_items(root), notes(root)
    if not op and not no:
        return []
    L = [f"待做 {len(op)} 条（{FILE}，ar todo list 看全部）"]
    L += [f"  - {'等时机' if why.startswith(WAIT) else '该问用户要不要做了'}：{_line(x, why)}" for x, why, _ in due(root)]
    if no:
        L.append(f"  - 「随手记」里有 {len(no)} 条没整理：{'；'.join(no)[:200]}。用 ar todo add 整理成条目，再从「随手记」里删掉")
    return L


# ---------------- 增改 ----------------
def _one(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def add(root: Path, title: str, why: str, said: str = "", when: str = "", remind: str = "", kind: str = "其他") -> str:
    title, why = _one(title), _one(why)
    if not title or not why:
        raise ARError("要写清是什么事，以及 --why 为什么现在先不做，不然以后看不懂")
    parse_remind(remind)
    p = root / FILE
    with file_lock(p):
        t = _read(root)
        n = max([int(x["id"][2:]) for x in items(root)] or [0]) + 1
        tid = f"T-{n:03d}"
        body = [f"### {tid} [{OPEN}] {title}", f"- 类型：{kind}", f"- 为什么现在不做：{why}", f"- 什么时候做：{_one(when) or '没定'}",
                f"- 提醒条件：{_one(remind)}", f"- 用户原话：{_one(said) or '没记'}", f"- 记录时间：{now_iso()}"]
        if ITEMS not in t:
            t = t.rstrip() + f"\n\n{ITEMS}\n"
        p.write_text(t.rstrip() + "\n\n" + "\n".join(body) + "\n", encoding="utf-8")
    return tid


def change(root: Path, tid: str, state: str | None = None, fields: dict | None = None) -> None:
    p = root / FILE
    with file_lock(p):
        x = next((x for x in items(root) if x["id"] == tid), None)
        if not x:
            raise ARError(f"{FILE} 里没有 {tid}")
        if state and x["state"] != OPEN:
            raise ARError(f"{tid} 已经是「{x['state']}」")
        lines, out, on, left = _read(root).splitlines(), [], False, dict(fields or {})

        def flush():
            while out and not out[-1].strip():
                out.pop()
            out.extend(f"- {k}：{v}" for k, v in left.items())
            out.append("")
            left.clear()
        for ln in lines:
            m = HEAD.match(ln)
            if on and ln.startswith("#"):
                flush()
                on = False
            if m and m[1] == tid:
                on = True
                ln = f"### {tid} [{state or m[2]}] {m[3]}"
            elif on:
                f = re.match(r"-\s*([^：:]+)[：:]", ln)
                if f and f[1].strip() in left:
                    ln = f"- {f[1].strip()}：{left.pop(f[1].strip())}"
            out.append(ln)
        if on:
            flush()
        p.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")


def _cmd(a):
    root = find_project_root()
    if a.action == "add":
        if not a.what:
            raise ARError('写清是什么事：ar todo add "…" --why "…"')
        print("已记下", add(root, a.what, a.why, a.said, a.when or "", a.remind or "", a.kind))
    elif a.action == "list":
        rows = items(root) if a.all else open_items(root)
        now = {x["id"]: why for x, why, _ in due(root)}
        for x in rows:
            print(f"{x['id']} [{x['state']}] {x['title']}" + (f"  ← {now[x['id']]}" if x["id"] in now else ""))
            for k in ("为什么现在不做", "什么时候做", "提醒条件", "结果", "理由"):
                if x.get(k):
                    print(f"    {k}：{x[k]}")
        for x in notes(root):
            print("[没整理]", x)
        if not rows and not notes(root):
            print("没有待做的事")
    else:
        if not a.what:
            raise ARError(f"写明是哪一条：ar todo {a.action} T-001 …")
        need = {"done": ("result", "结果", DONE), "drop": ("reason", "理由", DROP)}.get(a.action)
        if need:
            v = _one(getattr(a, need[0]))
            if not v:
                raise ARError(f"要写 --{need[0]}（{'做成什么样、证据在哪' if a.action == 'done' else '用户为什么不做了，写他的原话'}）")
            change(root, a.what, need[2], {need[1]: v, "结束时间": now_iso()})
            print(f"{a.what} 已标成「{need[2]}」")
        else:
            f = {k: _one(v) for k, v in (("什么时候做", a.when), ("提醒条件", a.remind)) if v is not None}
            if not f:
                raise ARError("要写 --when 或 --remind")
            parse_remind(a.remind or "")
            change(root, a.what, None, {**f, "改期时间": now_iso()})
            print(f"{a.what} 已改期")


def register(sub):
    s = sub.add_parser("todo", help="待做：先不做、以后再做的事。add / list / done / drop / later")
    s.add_argument("action", nargs="?", default="list", choices=["add", "list", "done", "drop", "later"])
    s.add_argument("what", nargs="?", help="add 写是什么事；其余写编号 T-001")
    s.add_argument("--why", default="", help="为什么现在先不做")
    s.add_argument("--said", default="", help="用户的原话")
    s.add_argument("--when", help="等到什么时候做：照用户的话写。程序看不出来的时机只写这个就行，每天会让你判断一次到了没有")
    s.add_argument("--remind", help="提醒条件：date:2027-01-10、stage:5、exp:E012、first-result，逗号隔开，满足任一就提醒")
    s.add_argument("--kind", default="其他", choices=KINDS)
    s.add_argument("--result", default="")
    s.add_argument("--reason", default="")
    s.add_argument("--all", action="store_true", help="连已做、不做了的一起列")
    s.set_defaults(func=_cmd)
