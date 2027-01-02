"""盯着交接后新打开的对话：它撞上额度上限停住了，等额度恢复（或换了账号）就把它叫醒。

- 卡住的那个对话自己醒不过来，旧对话往往也用同一份额度，所以由一个不调用模型的小程序来盯（ar handoff launch 时自动启动）。
- 有没有撞上限，看它的聊天记录最后是不是额度报错：三家都会写进去，Claude 和 agy 还写了什么时候恢复。
- 终端窗口里的对话：关掉自己开的那个旧窗口，用同一个对话编号接着聊。没接手过的直接重开；别家还有额度就换别家。
- Antigravity 客户端里的独立对话：用客户端自带的命令发一句话叫醒。
- Claude 桌面 app 里的对话，程序碰不到：由旧对话留一个定时运行 ar handoff alive，按它说的发消息叫醒。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import net, quota, review as rv, session, sync
from .common import ARError, now_iso

FILE = session.SESS_DIR / "_guard.txt"
LOG = session.SESS_DIR / "_guard.log"
TICK = 300
GRACE = 600                          # 刚打开的窗口给这么久启动
RETRY = 1800                         # 两次叫醒至少隔这么久；不知道何时恢复时也隔这么久试一次
QUIET = 2700                         # 额度用完期间起就没动静、恢复后又过了这么久还没动：当成卡住
FRESH = 3600                         # 接手不到这么久就撞上限：交接单还新，可以直接换别家重新接手
LIFE = 7 * 86400
DONE, OK, WAIT, WAKE, REOPEN, ASK = "done", "ok", "wait", "wake", "reopen", "ask"
LIMIT_RE = re.compile(r"RESOURCE_EXHAUSTED|quota (?:limit )?reached|usage.limit", re.I)
LEFT_RE = re.compile(r"resets in (?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.I)


# ---------------- 聊天记录 ----------------
def _row(d: dict):
    """这条记录说明什么：{"at", "reset"} 撞上限；"ok" 模型正常回答了；None 无关。"""
    if d.get("isSidechain"):
        return None
    if d.get("type") == "assistant":                          # Claude
        if d.get("error") == "rate_limit":
            return {"at": quota._ts(d.get("timestamp")), "reset": (d.get("quotaLimits") or {}).get("resetsAt")}
        return None if d.get("isApiErrorMessage") else "ok"
    if d.get("source") == "MODEL":                            # agy
        if d.get("status") != "ERROR":
            return "ok"
        err, at = str(d.get("error") or ""), quota._ts(d.get("created_at"))
        if not LIMIT_RE.search(err):
            return None
        m = LEFT_RE.search(err)
        sec = sum(int(x or 0) * k for x, k in zip(m.groups(), (86400, 3600, 60, 1))) if m else 0
        return {"at": at, "reset": at + sec if at and sec else None}
    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}      # Codex
    if d.get("type") == "event_msg" and p.get("type") == "error" and LIMIT_RE.search(json.dumps(p)):
        return {"at": quota._ts(d.get("timestamp")), "reset": None}
    return "ok" if d.get("type") == "response_item" and (p.get("role") == "assistant" or p.get("type") == "function_call") else None


def limit_hit(path) -> dict | None:
    """聊天记录最后是不是停在额度报错上；之后又正常回答过就不算。"""
    hit = None
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - (2 << 20)))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return None
    for x in lines:
        try:
            d = json.loads(x)
            got = _row(d) if isinstance(d, dict) else None
        except (ValueError, AttributeError):
            continue
        hit = None if got == "ok" else got or hit
    return hit


# ---------------- 自己开的窗口 ----------------
def _born(pid) -> str | None:
    """进程的启动时间，用来确认这个编号还是当初那个窗口。"""
    cmd = ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {int(pid)}).StartTime.Ticks"] if os.name == "nt" else \
        ["ps", "-o", "lstart=", "-p", str(int(pid))]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _window(root: Path, g: dict) -> dict:
    """Mac、Linux 上窗口编号由它自己启动后写进文件，晚一点才读得到。"""
    if not g.get("pid"):
        try:
            pid = int((root / session.PID_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return g
        g = _put(root, pid=pid, born=_born(pid))
    return g


def _gone(g: dict) -> bool:
    return bool(g.get("pid") and g.get("born")) and _born(g["pid"]) != g["born"]


def _close(g: dict) -> None:
    """只关框架自己开的那个窗口：编号和启动时间都对得上才关。"""
    if not g.get("pid") or not g.get("born"):
        raise ARError("认不准原来的窗口，不另开一个，免得两个对话同时改项目")
    if _gone(g):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(g["pid"])], capture_output=True)
    else:
        import signal
        os.kill(g["pid"], signal.SIGTERM)
    for _ in range(20):
        if _gone(g):
            return
        time.sleep(0.5)
    raise ARError("原来的窗口关不掉")


# ---------------- 登记 ----------------
def load(root: Path) -> dict:
    try:
        return json.loads((root / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _put(root: Path, **kw) -> dict:
    g = {**load(root), **kw}
    session._write_json(root / FILE, g)
    return g


def _log(root: Path, text: str) -> None:
    with open(root / LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{now_iso()} {text}\n")


def start(root: Path, ho: str, pid: int | None = None) -> None:
    """窗口打开后调用：登记它，启动后台程序盯着。上一个盯着的发现登记换了会自己退出。"""
    old = load(root)
    same = old.get("ho") == ho
    token = uuid.uuid4().hex
    session._write_json(root / FILE, {"ho": ho, "token": token, "pid": pid, "born": _born(pid) if pid else None, "out_at": None,
                                      "wakes": old.get("wakes", 0) if same else 0, "last_wake": old.get("last_wake") if same else None})
    cmd = [sys.executable, "-I", "-m", "ar", "handoff", "guard", ho, "--token", token]
    flags = [subprocess.CREATE_NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB, subprocess.CREATE_NO_WINDOW] if os.name == "nt" else [0]
    for i, f in enumerate(flags):                             # 尽量不跟着打开它的那个程序一起被关掉
        try:
            subprocess.Popen(cmd, cwd=root, env=net.env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, **({"creationflags": f} if os.name == "nt" else {"start_new_session": True}))
            return
        except OSError:
            if i == len(flags) - 1:
                raise


# ---------------- 判断 ----------------
def _source(root: Path, ho: str) -> str:
    m = re.search(r"^- 来源会话：([\w.-]+)", session.handoff_path(root, ho).read_text(encoding="utf-8"), re.M)
    if not m:
        raise ARError(f"{ho} 里没写来源会话")
    return m.group(1)


def _other(root: Path, snap: dict, who: str) -> str | None:
    try:
        to = quota.next_main(root, snap)
    except ARError:
        return None
    return to if to != who else None


def _when(t) -> str:
    return f"，{time.strftime('%m-%d %H:%M', time.localtime(t))} 恢复" if t else ""


def look(root: Path, ho: str, snap: dict, now: float | None = None) -> tuple[str, str, str | None]:
    """返回 (该做什么, 说明, 换给哪家或 None)。"""
    now = now or time.time()
    who, g = quota.acting_main(root), load(root)
    g = g if g.get("ho") == ho else {}
    by = session.taken(root, ho)
    if not by:
        at = quota._ts(session.load_state(root, _source(root, ho)).get("handed_off_at"))
        if at and now - at < GRACE:
            return OK, "刚打开，还在启动", None
        if quota.is_out(snap, who):
            to = _other(root, snap, who)
            return (REOPEN, f"{who} 没额度，新对话没能接手，换 {to}", to) if to else (WAIT, f"没额度了：{quota.describe(snap, who)}", None)
        if g.get("wakes", 0) >= 2:
            return ASK, "重开了两次都没接手，看看新窗口停在哪（可能在等人点「信任」）", None
        return REOPEN, "新对话一直没接手", None
    m = re.search(r"会话 ([\w.-]+)$", by)
    if not m:
        return DONE, "已经接手，但没登记会话编号，看不到它的情况", None
    st = session.load_state(root, m.group(1))
    if st.get("handed_off"):
        return DONE, "它已经交接给下一个对话", None
    hit, out = limit_hit(st.get("transcript")), quota.is_out(snap, who)
    if not hit:
        try:
            mt = os.path.getmtime(st.get("transcript"))
        except (OSError, TypeError):
            return OK, "已经接手", None
        if out and g:
            _put(root, out_at=now)
        if out or not (g.get("out_at") or 0) > mt or now - mt < QUIET:
            return OK, "已经接手，在干活", None
        hit = {"at": mt, "reset": None}                       # 没留下报错，但从额度用完起就没动过
    at, u = hit["at"] or 0, quota.used(snap, who)
    fresh = u is not None and snap[who]["at"] > at            # 报错之后重新读到的额度才算数
    back = hit["reset"] or at + RETRY
    if now >= back or (fresh and not out and g.get("wakes", 0) < 3):
        return WAKE, "额度恢复了", None
    took = quota._ts(by.split("，")[0])
    to = _other(root, snap, who)
    if to and took and at - took < FRESH:
        return REOPEN, f"{who} 刚接手就没额度了，换 {to}", to
    return WAIT, f"{who} 没额度，停住了{_when(hit['reset'])}", None


def wake_text(ho: str) -> str:
    return (f"刚才额度用完，你停在了半路，现在有额度了。先看定时巡查还在不在，没有就重新挂上；"
            f"再接着做交接单 {ho} 里没做完的，不用从头来。")


def wake_command(who: str, sid: str, ho: str) -> list[str]:
    from .models import CLI_OF
    exe, text = shutil.which(CLI_OF[who]), wake_text(ho)
    if not exe:
        raise ARError(f"找不到 {CLI_OF[who]} 命令")
    return {"claude": [exe, "--resume", sid, text], "gemini": [exe, "--conversation", sid, "-i", text], "codex": [exe, "resume", sid, text]}[who]


def _busy(root: Path) -> bool:
    """它派出去的审查或写代码还没跑完：这时关窗口会把活打断。"""
    try:
        with rv._exclusive(root):
            return False
    except ARError:
        return True


def _tell(sid: str, text: str) -> None:
    """用 Antigravity 客户端给 agent 的命令，给那个对话发一句话。客户端重启过就发不了。"""
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    r = subprocess.run([exe, "agentapi", "send-message", sid, text], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90) if exe else None
    if not r or r.returncode:
        raise ARError(f"没能叫醒客户端里的新对话：{((r.stderr or r.stdout) if r else '没有客户端接口').strip()[:200]}")


def act(root: Path, ho: str, what: str, to: str | None) -> None:
    src = session.load_state(root, _source(root, ho))
    app = src.get("via") == "app" and src.get("handed_off") == ho     # 客户端里的独立对话：没有窗口可关，发消息叫醒
    g = load(root) if app else _window(root, load(root))
    if not app:
        _close(g)
    m = re.search(r"会话 ([\w.-]+)$", session.taken(root, ho) or "")
    if what == WAKE:
        who, pid = quota.acting_main(root), None
        if app:
            _tell(m.group(1), wake_text(ho))
        else:
            pid = session.open_terminal(root, wake_command(who, m.group(1), ho), who, ho)
    else:
        if m:                                                 # 换别家接手：原来那个对话不许再动，交接单重新开放
            session.release(root, ho, m.group(1))
        pid = session.handoff_launch(root, _source(root, ho), ho, to, again=True, guard_=False)
    _put(root, wakes=g.get("wakes", 0) + 1, last_wake=time.time())
    start(root, ho, pid)


def run(root: Path, ho: str, token: str, sleep=time.sleep) -> None:
    end = time.time() + LIFE
    while time.time() < end:
        g = load(root)
        if g.get("token") != token:                           # 有新的在盯了
            return
        try:
            if sync.inactive(root):                           # 项目已经交给另一台电脑
                return
            g = _window(root, g)
            if session.taken(root, ho) and _gone(g):          # 用户自己关掉的窗口，不替他再打开
                _log(root, "窗口已经关了，不再盯")
                return
            what, why, to = look(root, ho, quota.snapshot(root))
            if what != g.get("state"):
                _log(root, f"{ho} {what}：{why}")
                _put(root, state=what, why=why)
            if what == DONE:
                return
            if what == OK and session.taken(root, ho) and g.get("wakes") and time.time() - (g.get("last_wake") or 0) > RETRY:
                _put(root, wakes=0)
            if what in (WAKE, REOPEN) and time.time() - (g.get("last_wake") or 0) >= RETRY and not _busy(root):
                act(root, ho, what, to)
                return                                        # 重新打开后由新的一份接着盯
        except Exception as e:                                # noqa: BLE001  这一轮没成，下一轮再试
            _log(root, f"出错：{type(e).__name__}: {e}")
        sleep(TICK)


def alive(root: Path, ho: str) -> str:
    """给桌面 app、Antigravity 客户端里的旧对话用：程序打不开那边的对话，告诉它该做什么。"""
    what, why, to = look(root, ho, quota.snapshot(root))
    took = bool(session.taken(root, ho))
    if what == REOPEN and took:
        what, why = WAIT, "新对话没额度，停住了"
    if what == DONE or (what == OK and took):
        return f"[正常] {why}。取消这个定时，不用再盯"
    if what in (OK, WAIT):
        return f"[再等等] {why}。什么都不用做，留着定时"
    if what == ASK:
        return f"[告诉用户] {why}"
    if what == WAKE:
        return f"[叫醒它] {why}。给新对话发这句话（Claude 用给会话发消息的工具，Gemini 用 send_message），留着定时：\n{wake_text(ho)}"
    return (f"[重新打开] {why}。" + ("" if to else f"先给新对话发「接手交接单 {ho}」叫醒它，发不了或下次还没接手，") +
            f"就单独运行 ar handoff launch {ho} --again" + (f" --to {to}" if to else ""))
