"""不是用 ar enqueue 提交的任务：项目自己的调度程序、手动开的训练等。

框架的队列里看不到它们，只看队列就会误判成"没有任务在跑"，提速自查和巡查全都落空。所以：
- 每次自查、巡查直接去服务器上看真实的显卡进程（只读，remote/gpuscan.py）；
- 项目自己的程序登记一次（ar external add），之后一直盯着它；
- 看到没登记的，提醒主力去认，不当成没有。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import remote
from .common import ARError, find_project_root, now_iso

SCAN = remote.REMOTE_SRC / "gpuscan.py"
SEEN = ".git/ar-external.json"
STALE_MIN = 15
SECRET_ARG = re.compile(r"((?:--?|\b)[\w-]*(?:token|password|passwd|secret|api[_-]?key)[\w-]*(?:=|\s+))\S+", re.I)     # 命令行参数里的密钥


def _line(x) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip()


def _safe(text: str) -> str:
    from .sync import MASK, mask
    return SECRET_ARG.sub(lambda m: m.group(1) + MASK, mask(text))


def items(root: Path) -> dict:
    from .project import load_state
    return load_state(root).get("external") or {}


def add(root: Path, server: str, match: str, what: str, log: str = "", mine: bool = True, news: str = "", wait: float | None = None) -> str:
    """登记一个程序；同一台服务器上同样的 --match 已经登记过，就改那一条。"""
    from .project import update_state
    remote.server(root, server)
    match, what = match.strip(), _line(what)
    if len(match) < 4 or not what:
        raise ARError("要写 --match（命令或所在文件夹里的一段文字，至少 4 个字，别写 python 这种到处都有的）和 --what（它是什么）")
    if match.lower() in {"python", "python3", "bash", "/home", "train", "main.py"}:
        raise ARError(f"--match {match!r} 太宽了，会把别的进程也算进来。写项目文件夹的路径或调度脚本的名字")
    try:
        re.compile(news)
    except re.error as e:
        raise ARError(f"--news 不是正确的正则表达式：{e}")
    if wait is not None and not 0 < wait <= 1440:
        raise ARError("--wait 写分钟数，大于 0、不超过 1440")
    new = {}

    def f(st):
        ext = st.setdefault("external", {})
        new["id"] = next((k for k, x in ext.items() if x["server"] == server and x["match"] == match), None) or \
            next(f"X{n:02d}" for n in range(1, len(ext) + 2) if f"X{n:02d}" not in ext)
        old = ext.get(new["id"]) or {}
        ext[new["id"]] = {"server": server, "match": match, "what": what, "log": log.strip() or old.get("log", ""), "mine": mine, "news": news or old.get("news", ""),
                          "wait": wait if wait is not None else old.get("wait"), "added": old.get("added") or now_iso()}
    update_state(f, root)
    if mine:
        _save(root, True)
    return new["id"]


def own(root: Path) -> set[str]:
    """由项目自己的程序派活的服务器：框架的队列本来就是空的，不能因此说"队列空了"。"""
    return {x["server"] for x in items(root).values() if x["mine"]}


def remove(root: Path, xid: str) -> None:
    from .project import update_state
    if xid not in items(root):
        raise ARError(f"没有登记过 {xid}")
    update_state(lambda st: st["external"].pop(xid), root)


def _save(root: Path, active: bool) -> None:
    p = root / SEEN
    if p.parent.is_dir():
        p.write_text(json.dumps({"active": active}), encoding="utf-8")


def active(root: Path) -> bool:
    """登记过的项目程序是不是在跑，按上次查看的结果，不连服务器。没查过就当在跑。"""
    if not any(x["mine"] for x in items(root).values()):
        return False
    try:
        return bool(json.loads((root / SEEN).read_text(encoding="utf-8"))["active"])
    except (OSError, ValueError, KeyError):
        return True


def probe(root: Path, s: dict) -> dict:
    """只读地看一台服务器。不需要先部署看门狗。"""
    w = [{"id": k, "match": x["match"], "log": x.get("log"), "news": x.get("news")} for k, x in items(root).items() if x["server"] == s["name"]]
    return json.loads(remote.ssh(s, remote.script(s, SCAN), json.dumps({"watch": w}).encode(), timeout=90, tries=2))


def look(root: Path) -> dict:
    """{"active": 登记过的在跑, "unknown": 有没登记的, "failed": 有服务器没查到, "lines": 给主力看的内容,
    "jobs" / "cards" / "strange": 给 ar watch 判断用的同一份事实}"""
    ext, L = items(root), []
    rep = {"active": False, "unknown": False, "failed": False, "lines": L, "jobs": [], "cards": [], "strange": []}
    for s in remote.servers(root):
        n = s["name"]
        try:
            d = probe(root, s)
        except (ARError, ValueError) as e:
            rep["failed"] = True
            L.append(f"[{n}] 没查到真实进程（{_line(e)[:150]}），不能当成没有任务")
            continue
        if d.get("gpu_error"):
            rep["failed"] = True
            L.append(f"[{n}] 显卡信息读不到（{d['gpu_error']}），不能当成没有任务")
        body = []
        for k, r in d["watch"].items():
            x = ext[k]
            if not x["mine"]:
                continue
            rep["active"] |= r["n"] > 0
            body.append(f"  {k} {x['what']}：" + (f"在跑 {r['n']} 个进程" if r["n"] else "没有进程在跑，确认是跑完了还是挂了"))
            body += [f"    卡 {p['gpu'] or '（没占卡）'}，已跑 {p['min']} 分钟：{_safe(p['cmd'])[:120]}" for p in r["procs"] if p["gpu"]]
            g = r.get("log")
            rep["jobs"].append({"id": k, "what": x["what"], "server": n, "n": r["n"], "wait": x.get("wait"), "log_min": g["min"] if g else None,
                                "gpu": sorted({c for p in r["procs"] for c in p["gpu"] if c is not None}),
                                "tail": [_safe(t) for t in (g or {}).get("tail") or []], "hits": [_safe(t) for t in (g or {}).get("hits") or []]})
            if g:
                body.append(f"    最新日志 {g['file']}，{g['min']} 分钟前更新" + (f"  [超过 {STALE_MIN} 分钟没动静]" if r["n"] and g["min"] > STALE_MIN else ""))
                body += [f"      {_safe(t)}" for t in g["tail"]]
            elif x.get("log") and r["n"]:
                body.append(f"    找不到日志 {x['log']}")
        for p in d["unknown"]:
            rep["unknown"] = True
            body.append(f"  [没登记] 卡 {p['gpu']}，已跑 {p['min']} 分钟，在 {p['cwd']}：{_safe(p['cmd'])[:120]}")
            rep["strange"].append(f"{n}：在 {p['cwd']}：{_safe(p['cmd'])[:100]}")
        use = [g for g in d["gpus"] if not s.get("gpus") or g["index"] in s["gpus"]]
        rep["cards"] += [{"server": n, "gpu": g["index"], "used": g["used"], "util": g["util"], "others": g["others"]} for g in use]
        if body:
            L.append(f"[{n}] " + "；".join(f"卡 {g['index']} 显存 {(g['used'] or 0) / 1024:.0f}/{(g['total'] or 0) / 1024:.0f}G 利用率 {g['util']}%"
                                          + (f"（别的账号 {g['others']} 个）" if g["others"] else "") for g in use))
            L += body
    if rep["unknown"]:
        L.append("有没登记的显卡任务（同一个账号）。看所在文件夹认一下：是这个项目的，运行 ar external add --server <名字> --match <项目文件夹或调度脚本名> "
                 "--what <是什么> --log <日志路径，可用通配符>；是别人的或别的项目的，加 --not-mine，以后不再提。拿不准问用户。只看，不动这些进程")
    if not rep["failed"]:
        _save(root, rep["active"])
    elif rep["active"]:
        _save(root, True)
    return rep


# ---------------- CLI ----------------
def _cmd(a):
    root = find_project_root()
    if a.action == "add":
        if not (a.server and a.match and a.what):
            raise ARError("要写 --server、--match、--what")
        print(f"已登记 {add(root, a.server, a.match, a.what, a.log, not a.not_mine, a.news, a.wait)}")
    elif a.action == "remove":
        remove(root, a.id or "")
        print(f"已删掉登记 {a.id}（只是不再盯着，进程没有动）")
    for k, x in items(root).items():
        print(f"{k}（{x['server']}{'' if x['mine'] else '，不是本项目的'}）{x['what']}：认 {x['match']}" + (f"，日志 {x['log']}" if x.get("log") else ""))
    if a.action == "look":
        print("\n".join(look(root)["lines"]) or "服务器上没有看到框架之外的显卡任务")


def register(sub):
    s = sub.add_parser("external", help="不是用 ar enqueue 提交的任务（项目自己的调度程序）：add 登记 / look 去服务器上看 / list / remove")
    s.add_argument("action", choices=["add", "look", "list", "remove"])
    s.add_argument("id", nargs="?")
    s.add_argument("--server")
    s.add_argument("--match", help="命令或所在文件夹里的一段文字，用来认出它的进程；最好写项目文件夹的路径")
    s.add_argument("--what", help="它是什么")
    s.add_argument("--log", default="", help="服务器上的日志路径，可用通配符")
    s.add_argument("--news", default="", help="正则表达式：日志里出现这样的新一行就叫醒主力，例如一个节点考完时打印的那句话")
    s.add_argument("--wait", type=float, help="这个程序正常情况下最久会空多少分钟（例如在想下一版代码）。进程没了、日志不动、卡空着，都超过它才叫醒主力。不写按默认：10、60、120 分钟")
    s.add_argument("--not-mine", action="store_true", help="不是本项目的：以后不再提醒")
    s.set_defaults(func=_cmd)
