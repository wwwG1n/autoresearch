"""压缩旧对话：用户要换账号之前（哪一家都压），或协作 Claude 的额度用到 95% 时。

- 换账号后第一次接着聊，要把整段旧对话重新读一遍；先压缩，新账号就少花额度。
- 压缩出来的总结同时存进项目（handoff/briefs/），万一旧对话接不上，新开的对话会带上它。
- Claude 用它后台的 /compact。别家没有确认过能在后台压缩的命令：让它在旧对话里写一份总结，存好后下次开新对话接着，效果一样。
- 主力压缩不了自己正在用的对话，只能由用户在对话里发一句 /compact。
- 审查讨论、写代码是两段对话，各压一次。
- 有没有真的压缩，只看它返回的 compact_boundary：内容太少时它也报成功，但没有这个标记。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import quota, review as rv
from .common import ARError, load_yaml, update_yaml

ASK = ("/compact 保留：你负责什么；审过、讨论过、写过什么，结论各是什么；提过的意见哪些被接受、哪些被反驳和理由；"
       "还没解决的问题；要接着盯的地方和文件。")
TIMEOUT = 900
TITLES = {"": "审查和讨论", "#code": "写代码"}
_runner = None                       # 测试里换成假的


def _summary(sid: str) -> str:
    """从 Claude 存在本机的聊天记录里取最近一次压缩的总结；取不到返回空。"""
    from .sync import mask
    out = ""
    for p in (Path.home() / ".claude" / "projects").glob(f"*/{sid}.jsonl"):
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"isCompactSummary"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                c = (d.get("message") or {}).get("content") if d.get("isCompactSummary") else None
                if isinstance(c, list):
                    c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                out = c or out
    return mask(out)


def _one(root: Path, who: dict, key: str, sid: str, runner) -> tuple[bool, str]:
    """压一段对话。返回 (不用再压了, 说明)。"""
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    cmd += ["--model", who["model"]] if who.get("model") else []
    try:
        r = runner(cmd + ["--resume", sid], ASK, TIMEOUT, root)
    except FileNotFoundError:
        return False, "没压成：找不到 claude 命令"
    except subprocess.TimeoutExpired:
        return False, f"没压成：超过 {TIMEOUT // 60} 分钟"
    done, err = False, ""
    for line in (r.stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        done = done or ev.get("subtype") == "compact_boundary"
        if ev.get("type") == "result" and ev.get("is_error"):
            err = str(ev.get("result") or ev.get("subtype"))
    if not done:
        if r.returncode or err:
            return False, "没压成：" + (err or (r.stderr or "").strip()[-200:] or f"退出码 {r.returncode}")
        return True, "内容太少，不用压"
    text = _summary(sid)
    if not text:
        return True, "已压缩，但没取到总结，没能另存一份"
    p = rv.compact_note(root, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text + "\n", encoding="utf-8")
    return True, f"已压缩，总结存在 {p.relative_to(root).as_posix()}"


def _by_summary(root: Path, name: str, key: str, runner) -> tuple[bool, str]:
    from . import collab
    sid = rv._sessions(root)[key]["session_id"]
    try:
        text, _, _ = collab._call(root, name, "handoff_summary", collab.SUMMARY, write=False, fresh=True, runner=runner, timeout=1800,
                                  footer="", sid=sid, last=True)
    except ARError as e:
        return False, f"没压成：{e}"
    from .sync import mask
    p = rv.compact_note(root, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(mask(text) + "\n", encoding="utf-8")
    return True, f"已写好总结，存在 {p.relative_to(root).as_posix()}，下次开新对话带上它接着做"


def compact(root: Path, name: str, *, runner=None, auto: bool = False) -> list[str]:
    """压缩这个协作 agent 的两段对话。调用方要先拿到审查锁。auto：同样的内容试过一次没成，就不再反复试。"""
    who = rv.get_reviewer(root, name)
    claude = (who.get("cli") or name) == "claude"
    runner, out = runner or _runner or rv._default_runner, []
    for tail, title in TITLES.items():
        key = name + tail
        s = rv._sessions(root).get(key) or {}
        sid, turns = s.get("session_id"), s.get("turns", 0)
        if not sid or s.get("stage") != rv._current_stage(root):
            continue
        if s.get("compacted") == turns:
            out += [] if auto else [f"{title}：上次压缩后没有新内容，不用再压"]
            continue
        if auto and s.get("compact_tried") == turns:
            continue
        ok, why = _one(root, who, key, sid, runner) if claude else _by_summary(root, name, key, runner)

        def f(d):
            if ok and not claude:
                return {k: v for k, v in d.items() if k != key}
            d[key] = {**d[key], "compacted" if ok else "compact_tried": turns}
            return d
        update_yaml(root / rv.SESSIONS_FILE, f, default={})
        out.append(f"{title}：{why}")
    return out


def low(root: Path, snap: dict, *, runner=None, lock: bool = True) -> list[str]:
    """协作 Claude 用到 95% 时自动压缩。压不成不影响正事，只说明。"""
    out = []
    for r in load_yaml(root / "config" / "roles.yaml")["reviewers"]:
        if (r.get("cli") or r["name"]) != "claude" or not quota.is_out(snap, r["name"]):
            continue
        try:
            if lock:
                with rv._exclusive(root):
                    got = compact(root, r["name"], runner=runner, auto=True)
            else:
                got = compact(root, r["name"], runner=runner, auto=True)
        except ARError:                                       # 它正在审查或写代码：下次巡查再压
            continue
        out += [f"[已自动压缩] {r['name']} 额度到 95%，{x}" for x in got]
    return out


def switching(root: Path, who: str | None = None, *, runner=None) -> list[str]:
    """用户要换账号：这一家的协作 agent 全部先压缩，主力也是这一家时请用户压缩主力的对话。who 不写就都算。"""
    from .models import CLI_OF
    out, failed = [], False
    for r in rv.load_roles(root)["reviewers"]:
        if who and (r.get("cli") or r["name"]) != CLI_OF[who]:
            continue
        with rv._exclusive(root):
            got = compact(root, r["name"], runner=runner)
        failed |= any("没压成" in x for x in got)
        out += [f"协作 {r['name']} {x}" for x in got] or [f"协作 {r['name']}：没有正在用的旧对话，不用压缩"]
    if failed:
        out.append("没压成的也不影响换：之后先接着旧对话聊，接不上就自动开新对话")
    main = quota.acting_main(root)
    if who in (None, main):
        out.append("[告诉用户] 先别换。你（主力）自己的对话也要压缩，你压缩不了自己，请他在这个对话里发一句 /compact，等显示压缩完再换账号。"
                   "换好后在这里说「换好了」，你就运行 ar quota switched" + (f" --who {who}" if who else "") + "，接着做。"
                   "他说这里发不了 /compact 的，你照 ar-handoff.md 写好交接单，换完账号再打开新对话接手")
    else:
        out.append(f"[告诉用户] 可以换 {who} 的账号了。他说换好了，就运行 ar quota switched --who {who}")
    return out
