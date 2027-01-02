"""额度：读三家的 5 小时 / 周额度，用到 95% 就换人，恢复后换回。

- Codex：codex app-server 的 account/rateLimits/read；Gemini：agy usage --json。都不消耗模型额度。
- Claude：后台运行一次 claude 的 /usage，读结果里的 usage_report，不消耗模型额度。
  在终端里用 Claude 时，状态栏程序 ar.statusline 也会记；在桌面 app 里由 agent 自己用 get_usage 工具读出后 ar quota report 登记。
- 协作 agent 用完：审查改由当前主力开全新的子 agent 做，并登记待补审（review.py）。
- 主力用完：按 claude → gemini → codex 的顺序选一个还有额度的接手；原主力恢复后换回。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import net
from .common import ARError, file_lock, find_project_root, load_yaml

LIMIT = 95.0
PREFILL = 85.0          # 能接手的都用到这么多时，先把队列排满，免得额度断了卡空着
ORDER = ["claude", "gemini", "codex"]
FILE = ".git/ar-quota.json"           # 放 .git 里：不进提交，也不会被审查前后的快照当成"有人改了文件"
TRY = ".git/ar-quota-claude.try"
TTL = 300
CLAUDE_TTL = 900        # Claude 的额度接口问得太勤会被停一小时
LABEL = {"5h": "5 小时额度", "week": "周额度"}


def _ts(x) -> float | None:
    if x in (None, ""):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    return _dt.datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()


def read_codex(timeout: int = 30) -> dict | None:
    exe = shutil.which("codex")
    if not exe:
        return None
    p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=net.env())

    def stop():                                               # 只停自己刚开的这个进程（Windows 上 codex 是 .cmd，要连同子进程）
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        else:
            p.kill()
    t = threading.Timer(timeout, stop)
    t.start()
    try:
        def send(o):
            p.stdin.write((json.dumps(o) + "\n").encode())
            p.stdin.flush()
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "autoresearch", "version": "0"}}})
        for line in p.stdout:
            d = json.loads(line)
            if d.get("id") == 1:
                send({"method": "initialized"})
                send({"id": 2, "method": "account/rateLimits/read"})
            elif d.get("id") == 2:
                return parse_codex(d.get("result") or {})
        return None
    finally:
        t.cancel()
        try:
            p.stdin.close()                                   # 输入关掉后它会自己退出
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            stop()
            p.wait()


def parse_codex(res: dict) -> dict | None:
    out = {}
    for w in ((res.get("rateLimits") or {}).get(k) for k in ("primary", "secondary")):
        if w and w.get("usedPercent") is not None:
            out["5h" if (w.get("windowDurationMins") or 0) <= 1440 else "week"] = {"used": float(w["usedPercent"]), "reset": _ts(w.get("resetsAt"))}
    return out or None


def read_gemini(model: str | None = None) -> dict | None:
    exe = shutil.which("agy")
    if not exe:
        return None
    r = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, env=net.env())
    return parse_gemini(json.loads(r.stdout), model) if r.returncode == 0 else None


def read_claude(models: list[str] = ()) -> dict | None:
    """/usage 是 Claude Code 自己的命令。放在项目外运行，免得触发项目的 hook、留下多余的对话。"""
    exe = shutil.which("claude")
    if not exe:
        return None
    r = subprocess.run([exe, "-p", "/usage", "--output-format", "stream-json", "--verbose", "--no-session-persistence"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                       cwd=tempfile.gettempdir(), env=net.env())
    return parse_claude(r.stdout, models)


def parse_claude(out: str, models: list[str] = ()) -> dict | None:
    """limits 每行一种额度：session 是 5 小时，weekly_all 是周；weekly_scoped 只管某个型号，用到这个型号时才算进周额度。"""
    res: dict = {}
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        for x in ((d.get("usage_report") or {}).get("rate_limits") or {}).get("limits") or [] if isinstance(d, dict) else []:
            k = {"session": "5h", "weekly_all": "week", "weekly_scoped": "week"}.get(x.get("kind"))
            if x.get("kind") == "weekly_scoped":
                name = (((x.get("scope") or {}).get("model") or {}).get("display_name") or "").lower().split()
                if not name or not any(name[0] in (m or "").lower() for m in models):
                    continue
            if k and x.get("percent") is not None and (k not in res or x["percent"] > res[k]["used"]):
                res[k] = {"used": float(x["percent"]), "reset": _ts(x.get("resets_at"))}
    return res or None


def parse_gemini(d: dict, model: str | None = None) -> dict | None:
    """agy 里 Gemini 模型和第三方模型（Claude / GPT）是两组额度，按实际用的型号取。"""
    want = "gemini" if not model or model.startswith("gemini") else "claude"
    out = {}
    for g in d["command"]["data"]["groups"]:
        if want in g["name"].lower():
            for b in g["buckets"]:
                k = {"5h": "5h", "weekly": "week"}.get(b.get("window"))
                if k and b.get("remaining_fraction") is not None:
                    out[k] = {"used": round(100 * (1 - float(b["remaining_fraction"])), 1), "reset": _ts(b.get("reset_time"))}
    return out or None


# ---------------- 快照 ----------------
def _load(root: Path) -> dict:
    p = root / FILE
    if not p.is_file():
        return {}
    with file_lock(p):
        return _read(p)


def _read(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(root: Path, name: str, windows: dict) -> None:
    p = root / FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p):
        d = _read(p)
        d[name] = {"at": time.time(), "windows": windows}
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _names(root: Path) -> list[str]:
    roles = load_yaml(root / "config" / "roles.yaml")
    return list(dict.fromkeys([roles["main"], acting_main(root)] + [r["name"] for r in roles["reviewers"]]))


def snapshot(root: Path, refresh: bool = True) -> dict:
    """{名字: {at, windows}}。读不到的保留旧记录；从来没读到过的不出现（不当成"有额度"）。"""
    if refresh:
        old, names, roles = _load(root), _names(root), load_yaml(root / "config" / "roles.yaml")
        models = {r["name"]: r.get("model") for r in roles["reviewers"]}
        mine = [m for m in (roles.get("main_model") if roles["main"] == "claude" else None, models.get("claude")) if m]
        jobs = {"codex": read_codex, "gemini": lambda: read_gemini(models.get("gemini")), "claude": lambda: read_claude(mine)}
        jobs = {n: f for n, f in jobs.items() if n in names and time.time() - (old.get(n) or {}).get("at", 0) > (CLAUDE_TTL if n == "claude" else TTL)}

        stamp = root / TRY                                    # 刚试过没读到就先不再试，免得每次送审都多等一次
        if "claude" in jobs:
            if stamp.is_file() and time.time() - stamp.stat().st_mtime < CLAUDE_TTL:
                del jobs["claude"]
            else:
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.touch()

        def safe(f):
            try:
                return f()
            except Exception:                                # noqa: BLE001  读额度失败不能影响正事
                return None
        with ThreadPoolExecutor(max_workers=3) as ex:
            for n, w in zip(jobs, ex.map(safe, jobs.values())):
                if w:
                    record(root, n, w)
    return _load(root)


def used(snap: dict, name: str) -> dict | None:
    """{窗口: 已用百分比}；过了恢复时间的窗口算 0。没有记录返回 None。"""
    s = snap.get(name)
    if not s or not s.get("windows"):
        return None
    return {k: 0.0 if w.get("reset") and w["reset"] <= time.time() else float(w["used"]) for k, w in s["windows"].items()}


def is_out(snap: dict, name: str) -> bool:
    return any(v >= LIMIT for v in (used(snap, name) or {}).values())


def describe(snap: dict, name: str) -> str:
    u = used(snap, name)
    if u is None:
        return f"{name}：额度未知"
    out = []
    for k, v in u.items():
        rs = snap[name]["windows"][k].get("reset")
        out.append(f"{LABEL[k]}已用 {v:g}%" + (f"（{_dt.datetime.fromtimestamp(rs):%m-%d %H:%M} 恢复）" if v >= LIMIT and rs else ""))
    return f"{name}：" + "，".join(out)


# ---------------- 谁来干 ----------------
def acting_main(root: Path) -> str:
    st = load_yaml(root / "STATE.yaml") or {}
    return st.get("acting_main") or load_yaml(root / "config" / "roles.yaml")["main"]


def next_main(root: Path, snap: dict) -> str | None:
    """主力该换成谁；不用换返回 None；该换但没人有额度时抛 ARError。"""
    roles = load_yaml(root / "config" / "roles.yaml")
    now, home = acting_main(root), roles["main"]
    if now != home and not is_out(snap, home) and used(snap, home) is not None:
        return home
    if not is_out(snap, now):
        return None
    pool = {home} | {r["name"] for r in roles["reviewers"]}
    left = [n for n in ORDER if n != now and n in pool and not is_out(snap, n)]
    for n in sorted(left, key=lambda n: used(snap, n) is None):   # 读到有额度的优先，读不到的放后面
        return n
    raise ARError("主力和所有协作 agent 的额度都用到 95% 了")


def substitute(root: Path, reviewer: dict, snap: dict) -> dict | None:
    """协作 agent 没额度时，由当前主力开全新子 agent 代审；代不了返回 None。"""
    from .models import CLI_OF
    main = acting_main(root)
    if not is_out(snap, reviewer["name"]) or main == reviewer["name"] or is_out(snap, main):
        return None
    roles = load_yaml(root / "config" / "roles.yaml")
    same = next((r for r in roles["reviewers"] if r["name"] == main), None)
    model = roles.get("main_model") if main == roles["main"] else (same or {}).get("model")
    return {"name": reviewer["name"], "cli": CLI_OF[main], "model": model, "roles": reviewer["roles"],
            "effort": (same or {}).get("effort") if main != roles["main"] else None, "by": main}


def _first_back(snap: dict) -> str:
    ts = [max(w["reset"] for w in s["windows"].values() if w.get("reset") and w["used"] >= PREFILL)
          for s in snap.values() if any(w.get("reset") and w["used"] >= PREFILL for w in s["windows"].values())]
    return f"（{_dt.datetime.fromtimestamp(min(ts)):%m-%d %H:%M}）" if ts else ""


def advise(root: Path) -> list[str]:
    """每次巡查、提速自查、ar quota 时打印：现状和该做的动作。"""
    snap = snapshot(root)
    L = [describe(snap, n) for n in _names(root)]
    roles = load_yaml(root / "config" / "roles.yaml")
    now = acting_main(root)
    if now != roles["main"]:
        L.append(f"当前由 {now} 代替主力 {roles['main']}")
    for r in roles["reviewers"]:
        if r["name"] != now and is_out(snap, r["name"]):
            from . import compact
            L += compact.low(root, snap)
            L.append(f"{r['name']} 没额度：它的审查暂由 {now} 的全新子 agent 代做，恢复后自动换回并补审")
    try:
        to = next_main(root, snap)
    except ARError as e:
        L.append(f"[额度快断] {e}。实验不停：趁还能动，把已经审过的实验全部排进队列，够跑到最早恢复的时间" + _first_back(snap) +
                 "；远端看门狗会自己接着跑，先恢复的那个接手")
        return L
    known = [max(u.values()) for u in (used(snap, n) for n in _names(root)) if u]
    if known and min(known) >= PREFILL:
        L.append(f"[先排满队列] 所有 agent 的额度都用到 {PREFILL:g}% 以上了：先设计并审好足够的实验排进队列，够跑到最早恢复的时间" + _first_back(snap))
    if to:
        L.append(f"[需要换主力] {now} → {to}（{'原主力已恢复' if to == roles['main'] else now + ' 额度已到 95%'}）。"
                 f"做完手头这一步，读 .claude/commands/ar-handoff.md 自行交接，第 5 步用 ar handoff launch <编号> --to {to}")
    return L


def _cmd(a):
    root = find_project_root()
    if a.action == "report":
        w = {}
        for k, u, r in (("5h", a.five, a.five_reset), ("week", a.week, a.week_reset)):
            if u is not None:
                if not 0 <= u <= 100:
                    raise ARError("百分比写已用的，0 到 100")
                w[k] = {"used": u, "reset": _ts(r)}
        if not w:
            raise ARError("至少要写 --five 或 --week")
        record(root, "claude", w)
    elif a.action == "switching":
        from . import compact
        print("\n".join(compact.switching(root, a.who)))
        return
    elif a.action == "switched":                              # 旧账号的额度记录作废，马上重读
        (root / FILE).parent.mkdir(parents=True, exist_ok=True)
        with file_lock(root / FILE):
            d = {k: v for k, v in _read(root / FILE).items() if a.who and k != a.who}
            (root / FILE).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        (root / TRY).unlink(missing_ok=True)
    print("\n".join(advise(root)))


def register(sub):
    s = sub.add_parser("quota", help="看额度、该不该换人；report 登记 Claude 的额度；switching 用户要换账号，先把对话都压缩；switched 换好了，重新读")
    s.add_argument("action", nargs="?", default="show", choices=["show", "report", "switching", "switched"])
    s.add_argument("--who", choices=ORDER, help="switching / switched：换哪一家的账号，不写就是都换")
    s.add_argument("--five", type=float, help="Claude 5 小时额度已用百分比")
    s.add_argument("--five-reset", help="恢复时间（ISO 格式）")
    s.add_argument("--week", type=float, help="Claude 周额度已用百分比")
    s.add_argument("--week-reset")
    s.set_defaults(func=_cmd)
