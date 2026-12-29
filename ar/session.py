"""会话管理：按会话编号豁免 hook（做法 B）、统计自动压缩次数、上下文交接。

- 默认所有会话都受 hook 约束；人用 `ar exempt add <会话编号>` 豁免指定会话：人在自己终端执行，
  或用户在对话里亲口说"豁免 <会话编号>"后由 agent 代为执行（UserPromptSubmit 登记一次性授权）。
- 自动压缩满 THRESHOLD 次后，压缩后的新上下文里会提醒 agent 到安全位置自行交接（见 ar-handoff 命令）。
- 交接后旧会话被 hook 禁止继续操作，避免两个会话同时改项目。
会话状态放在 .claude/ 下（agent 的编辑工具改不了 .claude），不进 git。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .common import ARError, file_lock, find_project_root, load_yaml, now_iso

THRESHOLD = 3                       # 自动压缩满几次后交接
SESS_DIR = Path(".claude") / "ar_sessions"
EXEMPT_FILE = Path(".claude") / "ar_exempt.json"
GRANTS_FILE = Path(".claude") / "ar_grants.json"   # 用户在对话里亲口要求的豁免授权（一次性，限时）
GRANT_TTL = 1800                                     # 授权 30 分钟内有效
UUID_RE = re.compile(r"(?<![0-9A-Za-z-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9A-Za-z-])")
HANDOFF_DIR = "handoff"
PLACEHOLDER = "（待填写）"
SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,127}")
HO_RE = re.compile(r"HO-\d{8}-\d{6}")
# 交接单里 agent 必须写的部分
AGENT_SECTIONS = ["项目是做什么的", "当前目标与完成标准", "用户的要求与偏好（逐条，附原话）", "已确认的决定与限制", "进展", "必要文件（路径、用途、改到哪一步）",
                  "现在在做什么、运行中的任务", "卡点（卡在哪、试过什么）", "目前的想法与没定的问题", "划掉或挪后的待办（是什么、为什么）", "下一步（第一步与验收方法）"]
BRIEF_PREFIX = "发给协作 agent 的交接提示词："


def _sid(sid: str) -> str:
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        raise ARError(f"会话编号格式不对：{sid!r}")
    return sid


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise ARError(f"{path} 不是合法 JSON：{e}")


# ---------------- 每个会话的状态 ----------------
def state_path(root: Path, sid: str) -> Path:
    return root / SESS_DIR / f"{_sid(sid)}.json"


def load_state(root: Path, sid: str) -> dict:
    return _read_json(state_path(root, sid), {})


def update_state(root: Path, sid: str, fn) -> dict:
    p = state_path(root, sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p):
        st = _read_json(p, {})
        fn(st)
        _write_json(p, st)
    return st


# ---------------- 豁免 ----------------
def exempt_list(root: Path) -> dict:
    data = _read_json(root / EXEMPT_FILE, {})
    return data if isinstance(data, dict) else {}


def is_exempt(root: Path, sid) -> bool:
    return isinstance(sid, str) and sid in exempt_list(root)


def _require_tty(what: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError(f"{what}只能由人在交互式终端里执行（当前不是交互式终端）")


# ---------------- 用户口令授权 ----------------
def on_user_prompt(root: Path, payload: dict) -> None:
    """UserPromptSubmit：只有用户真正发出的消息会触发它（agent 伪造不了）。
    消息里同时出现"豁免/exempt"和会话编号（UUID）时，登记一次性授权，agent 才能替用户执行 ar exempt。"""
    text = payload.get("prompt")
    if not isinstance(text, str):
        return
    if re.search(r"取消豁免|exempt\s+remove", text, re.IGNORECASE):
        action = "remove"
    elif re.search(r"豁免|exempt", text, re.IGNORECASE):
        action = "add"
    else:
        return
    ids = UUID_RE.findall(text)
    if not ids:
        return
    p = root / GRANTS_FILE
    with file_lock(p):
        data = _read_json(p, {})
        now = time.time()
        data = {k: v for k, v in data.items() if now - float(v.get("at", 0)) < GRANT_TTL}
        for sid in ids:
            data[f"{action}:{sid.lower()}"] = {"at": now, "from_session": payload.get("session_id")}
        _write_json(p, data)


def has_grant(root: Path, action: str, sid) -> bool:
    if not isinstance(sid, str):
        return False
    g = _read_json(root / GRANTS_FILE, {}).get(f"{action}:{sid.lower()}")
    return bool(g) and time.time() - float(g.get("at", 0)) < GRANT_TTL


def _consume_grant(root: Path, action: str, sid: str) -> bool:
    p = root / GRANTS_FILE
    with file_lock(p):
        data = _read_json(p, {})
        g = data.pop(f"{action}:{sid.lower()}", None)
        if g is None or time.time() - float(g.get("at", 0)) >= GRANT_TTL:
            return False
        _write_json(p, data)
    return True


def _authorize(root: Path, action: str, sid: str, what: str) -> None:
    """用户在对话里亲口要求过（一次性授权）就放行；否则只能由人在交互式终端执行。"""
    if not _consume_grant(root, action, sid):
        _require_tty(what)


def exempt_add(root: Path, sid: str, reason: str) -> None:
    _sid(sid)
    if not reason.strip():
        raise ARError("豁免必须写明理由")
    _authorize(root, "add", sid, "豁免会话")
    p = root / EXEMPT_FILE
    with file_lock(p):
        data = exempt_list(root)
        data[sid] = {"reason": reason.strip(), "at": now_iso()}
        _write_json(p, data)


def exempt_remove(root: Path, sid: str) -> None:
    _sid(sid)
    if sid not in exempt_list(root):
        raise ARError(f"{sid} 不在豁免名单里")
    _authorize(root, "remove", sid, "取消豁免")
    p = root / EXEMPT_FILE
    with file_lock(p):
        data = exempt_list(root)
        if data.pop(sid, None) is None:
            raise ARError(f"{sid} 不在豁免名单里")
        _write_json(p, data)


# ---------------- hook 用 ----------------
def retired_reason(root: Path, sid) -> str | None:
    """已交接的旧会话：返回拒绝理由。"""
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        return None
    ho = load_state(root, sid).get("handed_off")
    if ho:
        return (f"本会话已交接给新会话（交接单 {HANDOFF_DIR}/{ho}.md），不能再操作项目，"
                f"避免两个会话同时修改。请停止工作，告诉用户新会话已接手。")
    return None


def on_compact(root: Path, payload: dict) -> None:
    sid = payload.get("session_id")
    if payload.get("trigger") != "auto" or not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        return
    if is_exempt(root, sid):
        return
    update_state(root, sid, lambda st: st.update(compactions=int(st.get("compactions", 0)) + 1,
                                                 last_compaction=now_iso()))


def on_session_start(root: Path, payload: dict) -> str | None:
    """压缩后的新上下文开始时，满次数就返回给 agent 的提醒文字。"""
    sid = payload.get("session_id")
    if payload.get("source") in {"startup", "resume"} and not is_exempt(root, sid):
        from .sync import check_holder
        why = check_holder(root)
        if why:
            return f"【autoresearch】{why}。换设备的步骤见 .claude/commands/ar-device.md"
        from . import rules
        from .project import load_state as load_project
        st = load_project(root)
        new = rules.pending(root, st) if st.get("rules_checked") else None      # 没开工的由开工关口管
        return f"【autoresearch】{new}。运行 ar rules scan，只比对改过的；有冲突列给用户判断，不自己挑" if new else None
    if payload.get("source") != "compact" or not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        return None
    if is_exempt(root, sid):
        return None
    st = load_state(root, sid)
    n = int(st.get("compactions", 0))
    if n < THRESHOLD or st.get("handed_off"):
        return None
    return _reminder(sid, st, n)


def _reminder(sid: str, st: dict, n: int) -> str:
    draft = f"已有未完成的交接单 {st['handoff']}，接着完成它。" if st.get("handoff") else ""
    return (f"【autoresearch 交接提醒】本会话已自动压缩 {n} 次（会话编号 {sid}），早期细节已明显丢失。"
            f"做完手头这一步、到安全位置（没有写到一半的文件，刚启动的任务已登记）后，"
            f"读 .claude/commands/ar-handoff.md，按步骤自行交接到新会话，不需要询问用户。{draft}")


def codex_compactions(root: Path, sid: str) -> int:
    """Codex 没有能数压缩次数的 hook，从它的原始记录里数。读不到算 0。"""
    f = load_state(root, sid).get("transcript")
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            return sum(1 for x in fh if re.search(r'"type"\s*:\s*"compacted"', x[:300]))
    except (OSError, TypeError):
        return 0


AGY_PROMPT = "请完整阅读文件 "                                # 框架用 agy 派活时，发过去的话都这样开头


def is_reviewer(root: Path, sid, last_input=None) -> bool:
    """协作 agent 的会话：压缩次数不算。环境变量之外再认两样，因为 agy 的 hook 可能由共用的后台进程启动。"""
    from . import review
    return bool(os.environ.get("AR_REVIEWER")) or str(last_input or "").startswith(AGY_PROMPT) or \
        any(sid and (s or {}).get("session_id") == sid for s in review._sessions(root).values())


def agy_compactions(path) -> int:
    """agy 每压缩一次，就在聊天记录里写一条 CHECKPOINT。读不到算 0。"""
    n = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for x in fh:
                if "CHECKPOINT" in x:                         # 对话里也可能提到这个词，要看记录类型
                    try:
                        n += json.loads(x).get("type") == "CHECKPOINT"
                    except (ValueError, AttributeError):
                        continue
    except (OSError, TypeError):
        return 0
    return n


def on_agy_invocation(root: Path, sid, transcript) -> str | None:
    """每次调用模型前。同一个次数只提醒一遍，再压缩一次才再提醒。"""
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid) or is_exempt(root, sid):
        return None
    n, st = agy_compactions(transcript), load_state(root, sid)
    if n != int(st.get("compactions", 0)):
        update_state(root, sid, lambda x: x.update(compactions=n, last_compaction=now_iso(), transcript=str(transcript)))
    if n < THRESHOLD or st.get("handed_off") or st.get("reminded") == n:
        return None
    update_state(root, sid, lambda x: x.update(reminded=n))
    return _reminder(sid, st, n)


# ---------------- 交接单 ----------------
def note(root: Path, payload: dict) -> None:
    """hook 调用：记下正在做交接的会话编号、它的原始聊天记录在哪。"""
    sid = payload.get("session_id")
    if isinstance(sid, str) and SID_RE.fullmatch(sid):
        update_state(root, sid, lambda st: st.update(transcript=payload.get("transcript_path") or st.get("transcript")))
        (root / SESS_DIR / "_last.txt").write_text(sid, encoding="utf-8")


def current_sid(root: Path) -> str:
    try:
        return _sid((root / SESS_DIR / "_last.txt").read_text(encoding="utf-8").strip())
    except OSError:
        raise ARError("不知道本会话的编号，请加 --session <会话编号>")


def _git(root: Path, *args) -> str:
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.strip() if r.returncode == 0 else ""


def _auto_facts(root: Path) -> str:
    st = load_yaml(root / "STATE.yaml", {}) or {}
    lines = [f"- 项目：{st.get('project')}；阶段：{st.get('stage')}；模式：{st.get('mode')}；"
             f"跳过的阶段：{st.get('skipped_stages') or '无'}",
             f"- 待人处理的检查点：{st.get('pending_human_checkpoint') or '无'}",
             f"- git：HEAD {_git(root, 'rev-parse', '--short', 'HEAD') or '未知'}；"
             f"未提交改动 {len([x for x in _git(root, 'status', '--porcelain').splitlines() if x])} 个文件"]
    try:
        from .remote import local_jobs
        jobs = [j for j in local_jobs(root) if not _ended(root, j)]   # 已拉回且有结束时间的算结束
    except Exception as e:                                    # 交接单不能因为读任务失败就写不出来
        jobs, lines = [], lines + [f"- 读取任务队列失败：{e}"]
    lines.append(f"- 队列里还没拉回结束结果的任务：{len(jobs)} 个（用 ar server status 查实际状态）" +
                 "".join(f"\n  - {j.get('job_id')}" for j in jobs[:20]))
    return "\n".join(lines)


def _ended(root: Path, j: dict) -> bool:
    try:
        return bool(json.loads((root / "runs" / j["run_id"] / "job.json").read_text(encoding="utf-8")).get("ended_at"))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def handoff_path(root: Path, ho: str) -> Path:
    if not HO_RE.fullmatch(ho or ""):
        raise ARError(f"交接单编号格式不对：{ho!r}（应为 HO-年月日-时分秒）")
    return root / HANDOFF_DIR / f"{ho}.md"


def handoff_new(root: Path, sid: str) -> Path:
    _sid(sid)
    st = load_state(root, sid)
    if st.get("handed_off"):
        raise ARError(f"本会话已交接（{st['handed_off']}），不能再建交接单")
    if st.get("handoff") and handoff_path(root, st["handoff"]).exists():
        return handoff_path(root, st["handoff"])        # 已有草稿就沿用，不重复建
    ho = "HO-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    p = handoff_path(root, ho)
    from . import records
    p.parent.mkdir(parents=True, exist_ok=True)
    prev = sorted(x.stem for x in p.parent.glob("HO-*.md") if HO_RE.fullmatch(x.stem))
    rd = root / HANDOFF_DIR / "records" / ho
    try:                                                      # 只留着备查，不要求读；导不出来不耽误交接
        records.write_chunks(records.parse(records.find_transcript(sid, st.get("transcript"), root)), rd, "main")
        note_ = f"原始聊天记录在 {HANDOFF_DIR}/records/{ho}/，只备查，不用通读"
    except (ARError, OSError) as e:
        note_ = f"没有导出（{e}）"
    briefs = []
    for r in load_yaml(root / "config" / "roles.yaml")["reviewers"]:
        got = records.reviewer_items(root, r["name"], _last_brief(root))
        if got:
            records.write_chunks(got, rd, r["name"])
            briefs.append(r["name"])
    body = [f"# 交接单 {ho}", "",
            f"- 来源会话：{sid}（已自动压缩 {st.get('compactions', 0)} 次）",
            f"- 创建时间：{now_iso()}",
            f"- 上一张交接单：{f'{HANDOFF_DIR}/{prev[-1]}.md（里面仍然有效的内容要并进本单；待办先重审再并）' if prev else '无'}",
            f"- 备查：{note_}",
            "- 状态：草稿", "",
            "## 自动采集（ar 生成，接手时再核对一遍）", "", _auto_facts(root), ""]
    for s in AGENT_SECTIONS + [BRIEF_PREFIX + n for n in briefs]:
        body += [f"## {s}", "", PLACEHOLDER, ""]
    p.write_text("\n".join(body), encoding="utf-8")
    update_state(root, sid, lambda x: x.update(handoff=ho))
    return p


def _sections(text: str) -> dict:
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"##\s+(.+?)\s*$", line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _own_summary(root: Path, ho: str, name: str) -> Path:
    return root / HANDOFF_DIR / f"{ho}_{name}.md"


def handoff_ask(root: Path, ho: str, runner=None) -> list[str]:
    """请每个协作 agent 在旧对话里写自己的总结。单独存文件，不和正在写交接单的主力抢同一个文件。"""
    from . import collab
    out = []
    for s in _sections(handoff_path(root, ho).read_text(encoding="utf-8")):
        if not s.startswith(BRIEF_PREFIX):
            continue
        name = s[len(BRIEF_PREFIX):]
        f = _own_summary(root, ho, name)
        if f.is_file():
            out.append(f"{name}：已经写好 {f.relative_to(root).as_posix()}")
            continue
        try:
            f.write_text(collab.summarize(root, name, runner=runner) + "\n", encoding="utf-8")
            out.append(f"{name}：写好了，{f.relative_to(root).as_posix()}")
        except ARError as e:
            out.append(f"{name}：没写成（{e}）。由你替它写进交接单的「{s}」一节")
    return out


def _merge_summaries(root: Path, ho: str) -> None:
    """协作 agent 自己写的总结并进交接单；主力已经写了的那节，接在后面补充。"""
    p = handoff_path(root, ho)
    text = p.read_text(encoding="utf-8")
    for s, body in _sections(text).items():
        f = _own_summary(root, ho, s[len(BRIEF_PREFIX):])
        if not s.startswith(BRIEF_PREFIX) or not f.is_file():
            continue
        own = f.read_text(encoding="utf-8").strip()
        if own in body:
            continue
        new = own if body == PLACEHOLDER else f"{body}\n\n{own}"
        text = re.sub(rf"^## +{re.escape(s)}[ \t]*\n.*?(?=^## |\Z)", lambda _: f"## {s}\n\n{new}\n\n", text, count=1, flags=re.M | re.S)
    p.write_text(text, encoding="utf-8")


def handoff_ready(root: Path, sid: str, ho: str) -> str:
    """检查交接单填写完整，提交 git，返回新会话的开场命令。"""
    st = load_state(root, _sid(sid))
    if st.get("handoff") != ho:
        raise ARError(f"{ho} 不是本会话（{sid}）的交接单")
    p = handoff_path(root, ho)
    if not p.is_file():
        raise ARError(f"找不到交接单 {p}")
    _merge_summaries(root, ho)
    secs = _sections(p.read_text(encoding="utf-8"))
    want = AGENT_SECTIONS + [k for k in secs if k.startswith(BRIEF_PREFIX)]
    missing = [s for s in want if not secs.get(s) or PLACEHOLDER in secs.get(s, "")]
    if missing:
        raise ARError("交接单还有没写的部分：" + "、".join(missing))
    from .project import git_checkpoint
    git_checkpoint(root, f"handoff: {ho} 交接单")
    update_state(root, sid, lambda x: x.update(ready=now_iso()))
    return f"/ar-resume {ho}"


def _need_ready(root: Path, sid: str, ho: str) -> None:
    st = load_state(root, _sid(sid))
    if st.get("handoff") != ho or not st.get("ready"):
        raise ARError(f"{ho} 还没通过 ar handoff ready，不能打开新会话")
    if st.get("handed_off"):
        raise ARError(f"本会话已交接（{st['handed_off']}），不要重复打开新会话")


def _retire(root: Path, sid: str, ho: str, via: str) -> None:
    update_state(root, sid, lambda x: x.update(handed_off=ho, via=via, handed_off_at=now_iso()))


def handoff_opened(root: Path, sid: str, ho: str) -> None:
    """桌面 app 里已经用开会话工具打开了新会话：登记并让旧会话停手。"""
    _need_ready(root, sid, ho)
    _retire(root, sid, ho, "desktop")


def launch_command(ho: str, to: str = "claude") -> list[str]:
    from .models import CLI_OF
    exe = shutil.which(CLI_OF[to])
    if not exe:
        raise ARError(f"找不到 {CLI_OF[to]} 命令，无法在新终端里打开会话")
    if to == "claude":
        return [exe, f"/ar-resume {ho}"]
    text = f"先读 AGENTS.md，再读 .claude/commands/ar-resume.md，按步骤接手交接单 {ho}，直接继续工作。"
    return [exe, "-i", text] if to == "gemini" else [exe, text]


def open_terminal(root: Path, cmd: list[str], to: str = "主力", ho: str = "", _popen=subprocess.Popen) -> None:
    """在新的终端窗口里打开，权限模式按用户自己的设置。"""
    if os.name == "nt":
        _popen(cmd, cwd=root, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        sh = " ".join("'" + c.replace("'", "'\\''") + "'" for c in ["cd", str(root)]) + " && " + \
             " ".join("'" + c.replace("'", "'\\''") + "'" for c in cmd)
        script = 'tell application "Terminal" to do script ' + json.dumps(sh)
        _popen(["osascript", "-e", script])
    else:
        term = shutil.which("x-terminal-emulator") or shutil.which("gnome-terminal")
        if not term:
            raise ARError("没有找到可用的终端程序。请手动在项目目录打开 " + to + "，发送：接手交接单 " + ho)
        _popen([term, "--", *cmd], cwd=root)


def handoff_launch(root: Path, sid: str, ho: str, to: str | None = None, _popen=subprocess.Popen) -> None:
    """在新的终端窗口里打开交互式会话（不是无头模式），权限模式按用户自己的设置。to：换主力时交给哪一家。"""
    from . import quota
    from .project import update_state as update_project
    _need_ready(root, sid, ho)
    now = quota.acting_main(root)
    if to and to != now:
        want = quota.next_main(root, quota.snapshot(root))
        if to != want:
            raise ARError(f"现在不该换成 {to}（按额度该换成 {want or '谁都不用换'}）")
    to = to or now
    cmd = launch_command(ho, to)
    open_terminal(root, cmd, to, ho, _popen)
    if to != now:
        home = load_yaml(root / "config" / "roles.yaml")["main"]

        def f(st):
            st["acting_main"] = None if to == home else to
            st["history"].append({"time": now_iso(), "main_switch": f"{now} → {to}", "handoff": ho})
        update_project(f, root)
    _retire(root, sid, ho, "terminal")


def handoff_resume(root: Path, ho: str) -> Path:
    """新会话接手：返回交接单路径，并在交接单里登记已接手。"""
    p = handoff_path(root, ho)
    if not p.is_file():
        raise ARError(f"找不到交接单 {p}")
    text = p.read_text(encoding="utf-8")
    if "- 状态：已接手" not in text:
        p.write_text(text.replace("- 状态：草稿", f"- 状态：已接手（{now_iso()}）", 1), encoding="utf-8")
    return p


def _last_brief(root: Path) -> str | None:
    from .project import load_state as load_project
    return load_project(root).get("last_brief")


def handoff_brief(root: Path, ho: str, runner=None) -> list[str]:
    """新主力接手后执行：给每个协作 agent 开新对话，把交接单里写给它的提示词发过去。"""
    from . import review
    from .project import update_state as update_project
    secs = _sections(handoff_path(root, ho).read_text(encoding="utf-8"))
    todo = {k[len(BRIEF_PREFIX):]: v for k, v in secs.items() if k.startswith(BRIEF_PREFIX)}
    out, kw = [], {"runner": runner} if runner else {}
    review.reset_sessions(root)
    names = {r["name"] for r in review.load_roles(root)["reviewers"]}
    for name, text in todo.items():
        if name not in names:
            out.append(f"{name}：已不是协作 agent，没有发")
            continue
        (root / review.BRIEF_DIR).mkdir(parents=True, exist_ok=True)
        (root / review.BRIEF_DIR / f"{name}.md").write_text(text + "\n", encoding="utf-8")   # 发不出去时，下次开新对话自动带上
        r = review.run_review(root, name, "handoff", "这是一次交接，不是审查：上一段对话太长，现在换成新对话。请读完上面的交接内容，"
                              "用几句话复述你要接着关注什么、哪些问题还没解决；有和项目文件对不上的地方请指出。"
                              "能接着审就以 VERDICT: APPROVED 结尾。", **kw)
        out.append(f"{name}：" + ("新对话已收到交接" if r.session_id and r.status not in {"UNAVAILABLE", "FAIL", "TAMPERED"} else
                                 f"没发成（{r.status} {r.detail[:120]}），已存好，它下次开新对话时自动带上"))
    update_project(lambda st: st.__setitem__("last_brief", now_iso()), root)
    return out


# ---------------- 命令行 ----------------
def _cmd_exempt(a):
    root = find_project_root()
    if a.action == "list":
        data = exempt_list(root)
        for k, v in data.items():
            print(f"{k}\t{v.get('at')}\t{v.get('reason')}")
        if not data:
            print("豁免名单为空：所有会话都受 hook 约束")
    elif a.action == "add":
        if not a.session:
            raise ARError("请给出会话编号")
        exempt_add(root, a.session, a.reason)
        print(f"已豁免会话 {a.session}：它不再受锁定 hook 约束，也不计压缩次数")
    else:
        if not a.session:
            raise ARError("请给出会话编号")
        exempt_remove(root, a.session)
        print(f"已取消豁免 {a.session}")


def _cmd_handoff(a):
    root = find_project_root()
    if a.action in {"new", "ready", "opened", "launch"} and not a.session:
        a.session = current_sid(root)
    if a.action == "new":
        p = handoff_new(root, a.session)
        print(f"交接单：{p.relative_to(root).as_posix()}。把每个「{PLACEHOLDER}」换成实际内容，然后运行 "
              f"ar handoff ready {p.stem} --session {a.session}")
    elif a.action == "ask":
        print("\n".join(handoff_ask(root, a.id)) or "协作 agent 没参与过，不用它们写")
    elif a.action == "ready":
        print(f"交接单已提交。新会话的开场命令：{handoff_ready(root, a.session, a.id)}")
        from .sync import auto
        print("[档案柜]", auto(root, force=True))
    elif a.action == "opened":
        handoff_opened(root, a.session, a.id)
        print("已登记：新会话已打开，本会话停止操作项目。")
    elif a.action == "launch":
        handoff_launch(root, a.session, a.id, a.to)
        print("已在新终端窗口打开新会话，本会话停止操作项目。")
    elif a.action == "brief":
        print("\n".join(handoff_brief(root, a.id)) or "交接单里没有要发给协作 agent 的内容")
    elif a.action == "resume":
        p = handoff_resume(root, a.id)
        print(p.read_text(encoding="utf-8"))
    else:
        for f in sorted((root / SESS_DIR).glob("*.json")):
            st = _read_json(f, {})
            print(f"{f.stem}\t压缩 {st.get('compactions', 0)} 次\t交接单 {st.get('handoff') or '-'}\t"
                  f"{'已交接' if st.get('handed_off') else ''}")


def register(sub):
    s = sub.add_parser("exempt", help="会话豁免：add / remove（只能由人执行）/ list")
    s.add_argument("action", choices=["add", "remove", "list"])
    s.add_argument("session", nargs="?")
    s.add_argument("--reason", default="")
    s.set_defaults(func=_cmd_exempt)
    s = sub.add_parser("handoff", help="上下文交接：new / ask / ready / opened / launch / resume / status")
    s.add_argument("action", choices=["new", "ask", "ready", "opened", "launch", "resume", "brief", "status"])
    s.add_argument("id", nargs="?", default="")
    s.add_argument("--session", default="", help="不写就用正在执行这条命令的会话")
    s.add_argument("--to", choices=["claude", "codex", "gemini"], help="换主力时交给哪一家（只有 ar quota 提示需要换时才行）")
    s.set_defaults(func=_cmd_handoff)
