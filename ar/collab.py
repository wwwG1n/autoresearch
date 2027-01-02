"""和协作 agent 做两类事：讨论（idea / 方法 / 实验设计 / 失败归因 / 任务绑定）和写代码。别的事不发给它，省它的额度和上下文。

- ar collab discuss --to codex --topic design --file q.md   讨论，只读
- ar collab code --to codex --file task.md                   让它写代码，直接改项目，全程不弹权限确认
- ar collab accept CW-… --note "…"                           主力逐行看过 diff 后登记；没登记就过不了跑前审查
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
from pathlib import Path

from . import locks, quota, review as rv
from .common import ARError, IRON, find_project_root, load_yaml, now_iso, rel_in_root

TOPICS = {"idea": "创新点", "method": "方法方案", "design": "实验设计", "diagnosis": "失败归因", "bind": "任务绑定检查",
          "improve": "找改进"}
INDEPENDENT = {"diagnosis", "bind", "improve", "idea", "method"}      # 先各自从头找、从头想：主力没写好自己的不许去问，也不许把自己的发过去
FIND = ("\n\n【独立完成】主力也在独立做同一件事，它的结果不给你看；你看到它刚写的文件也不要读。你不是来审它、挑它毛病的。"
        "请你自己从头读代码、数据和实验记录，自己找问题、自己想办法，给出你的清单：每条写清是什么、依据（文件、行号、数字）、打算怎么改、预计有多大用，按用处从大到小排。"
        "一条都没找到就直说，不要凑数。")
CW_RE = re.compile(r"CW-\d{8}-\d{6}")
CODE_TIMEOUT = 5400
DISCUSS_FOOTER = ("\n\n---\n你是主力的研发搭档，现在是讨论，不是盖章。直接说你的判断和理由，有不同意见就反驳，有更好的办法就提出来。\n"
                  "题目里带了主力的方案时，先自己从头想一版再看它的，把你的版本也写出来，不要只在它的方案上挑错。\n"
                  "从机制上分析，不要停在调参数；不要建议补消融、敏感性分析、多种子或只为更严谨的实验。\n"
                  "可以读项目文件、运行只读命令，不修改任何文件。分清【已验证】和【推测】。\n" + IRON)
CODE_FOOTER = ("\n\n---\n你来写这段代码，直接改项目文件，并写测试或自测脚本跑通。要求：\n"
               "- 只做任务里写的，不改 INNOVATION.md、EVAL_SPEC.md、STATE.yaml、LOCKS.yaml 和 .claude/.codex/.agents；\n"
               "- 不提交 git，不连服务器，不启动正式实验；不擅自改计算精度，要改先在回答里说明；\n"
               "- 最后用几句话说明：改了哪些文件、怎么测的、测试结果、没把握的地方。没跑过的不要说跑过。\n" + IRON)
SUMMARY = ("这段对话要结束了，之后由一个全新的你接着做，它看不到这里的内容。请凭你现在记得的，写一份交接给它，直接写成对它说的话：\n"
           "- 你负责什么；审过、讨论过、写过什么，结论各是什么；\n"
           "- 提过的意见里，哪些被接受，哪些被反驳、理由是什么，哪些还没解决；\n"
           "- 要接着盯的地方，要看哪些文件；\n"
           "- 现在用不上、可以往后放的事，单独列出来。\n"
           "只写重点。记不清的写「未确认」，不要编；不写密码和密钥。只写回答，不修改任何文件。\n")


def command(rv_: dict, write: bool, prompt: str, pf: Path, sid: str | None, root: Path) -> tuple[list, str | None]:
    """两种模式都不会停下来等人确认：写代码时放开项目内的读写和命令，讨论时不给写文件的权限。"""
    cli, model = rv_["cli"], rv_.get("model")
    if cli == "codex":
        cmd = ["codex", "-c", 'web_search="live"']
        if rv_.get("effort"):
            cmd += ["-c", f'model_reasoning_effort="{rv_["effort"]}"']
        cmd += ["-m", model] if model else []
        cmd += ["exec", "-s", "workspace-write" if write else "read-only"]
        return cmd + (["resume", sid] if sid else ["-C", str(root)]) + ["--skip-git-repo-check", "--json", "-"], prompt
    if cli == "agy":
        allow = ["command(*)", "read_file(*)", "read_url(*)"] + (["write_file(*)"] if write else [])
        cmd = ["agy", "-p", f"请完整阅读文件 {pf.as_posix()} ，按其中的要求做，结果直接写在回答里。", "--add-dir", str(root),
               "--output-format", "json", "--settings",
               json.dumps({"permissions": {"allow": allow, "deny": [] if write else ["write_file(*)"]}})]
        cmd += ["--mode", "accept-edits"] if write else []
        cmd += ["--model", model] if model else []
        cmd += ["--effort", str(rv_["effort"])] if rv_.get("effort") else []
        return cmd + (["--conversation", sid] if sid else []), None
    if cli == "claude":
        cmd = ["claude", "-p", "--output-format", "json"]
        cmd += ["--permission-mode", "acceptEdits", "--allowedTools", "Bash", "Read", "Grep", "Glob", "Edit", "Write"] if write else \
            ["--allowedTools", "Bash", "Read", "Grep", "Glob", "WebSearch", "WebFetch", "--disallowedTools", "Edit", "Write", "MultiEdit", "NotebookEdit"]
        cmd += ["--model", model] if model else []
        cmd += ["--effort", str(rv_["effort"])] if rv_.get("effort") else []
        return cmd + (["--resume", sid] if sid else []), prompt
    raise ARError(f"不认识的 CLI：{cli}")


def _call(root: Path, name: str, kind: str, text: str, *, write: bool, fresh: bool, runner, timeout: int,
          footer: str | None = None, sid: str | None = None, last: bool = False) -> tuple[str, Path, str]:
    """返回 (回答, 存档路径, 实际由谁做)。失败抛 ARError。sid：必须在这段旧对话里问，不能换人代答。last：换账号前最后问一次，额度剩一点也用掉。"""
    real = runner is None
    runner = runner or rv._default_runner
    who = rv.get_reviewer(root, name)
    snap = quota.snapshot(root, refresh=real)
    if sid and quota.is_out(snap, name) and not last:
        raise ARError(f"{name} 没额度了，旧对话问不了")
    from . import compact
    compact.low(root, snap, lock=False)
    sub = None if last else quota.substitute(root, who, snap)
    if sub:                                                   # 它没额度了：由主力的全新子 agent 顶上
        who, fresh = sub, True
    key = name + ("#code" if write else "")                   # 写代码和讨论用两个会话，互不挤占上下文
    must = bool(sid)                                          # 指定要问这段旧对话：接不上就是失败，不能让新对话代答
    sid, need_brief = (sid, False) if sid else rv._session_for(root, key, fresh)

    def compose(brief: bool) -> str:
        full = text
        if brief:
            f = root / "PROJECT_BRIEF.md"
            for title, note in ([("项目背景摘要", f.read_text(encoding="utf-8"))] if f.is_file() else []) + rv.old_notes(root, name, key):
                full = f"【{title}】\n{note}\n\n{full}"
        return full + (footer if footer is not None else CODE_FOOTER if write else DISCUSS_FOOTER)
    full = compose(need_brief)
    d = root / "reviews" / kind
    d.mkdir(parents=True, exist_ok=True)
    stem = f"{now_iso().replace(':', '')}_{name}"
    pf = d / f"{stem}_prompt.md"
    pf.write_text(full, encoding="utf-8")
    cmd, stdin = command(who, write, full, pf, sid, root)
    before, reopened = rv._git_status(root) if sid and not must else None, False
    try:
        r = runner(cmd, stdin, timeout, root)
        if sid and rv.lost_session(who["cli"], r):
            if must:
                raise ARError(f"{name} 的旧对话接不上了（换过账号、换过电脑或记录被清掉）")
            if rv._git_status(root) == before:                # 已经动过文件的不重做，免得改两遍
                sid, reopened = None, True
                full = compose(True)
                pf.write_text(full, encoding="utf-8")
                cmd, stdin = command(who, write, full, pf, None, root)
                r = runner(cmd, stdin, timeout, root)
        text_, new_sid, err = rv._parse(who["cli"], r.stdout or "")
        why = err or ("" if text_.strip() and r.returncode == 0 else (r.stderr or "").strip()[-300:] or f"没有内容（退出码 {r.returncode}）")
    except FileNotFoundError:
        text_, new_sid, why = "", None, f"找不到命令 {cmd[0]}"
    except subprocess.TimeoutExpired:
        text_, new_sid, why = "", None, f"超过 {timeout // 60} 分钟没做完"
    out = d / f"{stem}.md"
    by = sub["by"] if sub else name
    out.write_text(f"---\nreviewer: {name}\nby: {by}\ngate: {kind}\ntime: {now_iso()}\nsession: {new_sid or sid}\n"
                   f"error: {json.dumps(why, ensure_ascii=False)}\n---\n\n{text_}\n", encoding="utf-8")
    if why:
        raise ARError(f"{name} 没完成：{why[:300]}（存档 {out.relative_to(root).as_posix()}）")
    if not fresh:
        rv._remember_session(root, key, new_sid or sid)
    if reopened:
        print(f"[提醒] {name} 的{rv.LOST_NOTE}")
    return text_, out, by


def summarize(root: Path, name: str, *, runner=None) -> str:
    """交接前：让协作 agent 在它自己的旧对话里写总结（讨论、写代码是两段对话，各问一次）。"""
    out, old = [], rv._sessions(root)
    for key, title in ((name, "审查和讨论"), (name + "#code", "写代码")):
        sid = (old.get(key) or {}).get("session_id")
        if sid:
            with rv._exclusive(root):
                text, _, _ = _call(root, name, "handoff_summary", SUMMARY, write=False, fresh=True, runner=runner, timeout=1800,
                                   footer="", sid=sid)
            out.append(f"### {title}\n\n" + re.sub(r"^#{1,3}\s+", "#### ", text.strip(), flags=re.M))
    if not out:
        raise ARError(f"{name} 没有还能接着问的旧对话")
    return "\n\n".join(out)


def _leaked(ask: str, mine: str) -> list[str]:
    """问题里有没有照搬主力自己写的结论：同样的一句话（12 个字以上）就算。只比「我的结论」类内容，不比标题和路径。"""
    def parts(t):
        return [s for s in (re.sub(r"[\s*`>#\-|]+", "", x) for x in re.split(r"[。；;！!？?\n]", t)) if len(s) >= 12]
    a = re.sub(r"[\s*`>#\-|]+", "", ask)
    return [x[:60] for x in dict.fromkeys(parts(mine)) if x in a]


def _answered(root: Path, name: str, topic: str) -> bool:
    for f in sorted((root / "reviews" / f"discuss_{topic}").glob(f"*_{name}.md"), reverse=True)[:5]:
        if re.search(r'^error: ""$', f.read_text(encoding="utf-8"), re.M):
            return True
    return False


def discuss(root: Path, name: str, topic: str, text: str, *, mine: Path | None = None, fresh: bool = False, reply: bool = False, runner=None):
    if reply:                                                 # 各自的结果都有了，现在才对齐
        if topic not in INDEPENDENT or not _answered(root, name, topic):
            raise ARError(f"{name} 还没独立给过「{TOPICS[topic]}」的结果，不能直接把你的想法发给它。先不加 --reply，让它自己找一遍")
        text += "\n\n（现在是对齐：上面是双方各自独立得出的结果。逐条说同意还是不同意、为什么，并说最该先做哪几条。）"
    elif topic in INDEPENDENT:
        if mine is None or not mine.is_file() or len(mine.read_text(encoding="utf-8").strip()) < 100:
            raise ARError("这类问题要先各自独立判断：先把你自己的结论写成文件，再用 --mine 指过来（内容不会发给它）")
        same = _leaked(text, mine.read_text(encoding="utf-8"))
        if same:
            raise ARError("发给它的问题里带了你自己的结论，它就只会帮你挑错，不会自己找了。只写要查什么、范围和背景，删掉这几处：\n  - " + "\n  - ".join(same[:5]))
        text += FIND
    with rv._exclusive(root):                                 # 同一时间只有一次调用，不会重叠使用同一个会话
        return _call(root, name, "discuss_" + topic, text, write=False, fresh=fresh, runner=runner, timeout=1800)


def _git(root: Path, *args) -> str:
    from .gate import _git as g
    return g(root, *args)


def coders(roles: dict) -> str:
    return roles.get("coder") or "both"


def code(root: Path, name: str, text: str, *, runner=None) -> dict:
    from .project import git_checkpoint, update_state
    if coders(rv.load_roles(root)) == "main":
        raise ARError("开工前选的是「只由主力写代码」。要改用 ar roles set --coder both")
    with rv._exclusive(root):
        git_checkpoint(root, f"checkpoint: {name} 写代码前")
        before = _git(root, "rev-parse", "HEAD").strip()
        wid, err, out = "CW-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"), None, None
        by = name

        def put(rec):
            def f(st):
                d = {k: v for k, v in (st.get("collab_code") or {}).items() if k != wid}
                st["collab_code"] = {**d, wid: rec} if rec else d
            update_state(f, root)
        # 先登记再动手：中途被杀时，它改过的文件也必须经主力看过才能跑
        put({"who": name, "before": before, "after": None, "files": None, "time": now_iso(), "accepted": False})
        git_checkpoint(root, f"checkpoint: 登记 {wid}")       # 登记本身改了 STATE.yaml，从这之后才算它的改动
        before = _git(root, "rev-parse", "HEAD").strip()
        try:
            answer, out, by = _call(root, name, "code", text, write=True, fresh=False, runner=runner, timeout=CODE_TIMEOUT)
        except ARError as e:                                  # 半途失败也可能已经改了文件，照样登记
            answer, err = "", str(e)
        undone = _undo_locked(root, before)
        git_checkpoint(root, f"collab: {wid} {by} 写的代码")
        after = _git(root, "rev-parse", "HEAD").strip()
        files = [f for f in _git(root, "diff", "--name-only", before, after).splitlines() if not f.startswith("reviews/")]
        rec = {"who": by, "before": before, "after": after, "files": len(files), "time": now_iso(), "accepted": False}
        put(rec if files else None)
    if err and not files:
        raise ARError(err)
    return {"id": wid, "answer": answer, "files": files, "undone": undone, "error": err, "before": before, "after": after, "by": by}


def _undo_locked(root: Path, before: str) -> list[str]:
    """它要是改了锁定文件（主线、目标等），退回到它动手前的样子。之前刚提交过检查点，不会丢东西。"""
    _git(root, "add", "-A")
    bad = []
    for line in _git(root, "diff", "--no-renames", "--name-status", before).splitlines():
        st, _, f = line.partition("\t")
        if f != "LOCKS.yaml" and not any(f == p or f.startswith(p.rstrip("/") + "/") for p in locks.locked_paths(root)):
            continue
        bad.append(f)
        _git(root, "rm", "-q", "-f", "--", f) if st == "A" else _git(root, "checkout", before, "--", f)
    return bad


def accept(root: Path, wid: str, note: str) -> None:
    from .project import update_state
    if len(note.strip()) < 20:
        raise ARError("写清楚：逐行看了哪些文件、发现什么、改了什么")

    def f(st):
        r = (st.get("collab_code") or {}).get(wid)
        if not r:
            raise ARError(f"没有待审的代码 {wid}")
        r.update(accepted=True, note=note.strip(), accepted_at=now_iso())
    update_state(f, root)


def unaccepted(root: Path) -> list[str]:
    st = load_yaml(root / "STATE.yaml") or {}
    return [f"{k}（{r['who']} 写的，{'中途断了，改动不完整' if r['after'] is None else str(r['files']) + ' 个文件'}）主力还没逐行看过："
            f"git diff {r['before'][:10]} {(r['after'] or '')[:10]}，看完运行 ar collab accept {k} --note …"
            for k, r in (st.get("collab_code") or {}).items() if not r["accepted"]]


def writers(root: Path) -> set[str]:
    """上次通过跑前审查以来，写过代码的协作 agent。"""
    return {r["who"] for r in ((load_yaml(root / "STATE.yaml") or {}).get("collab_code") or {}).values()}


def _cmd(a):
    root = find_project_root()
    if a.action == "accept":
        if not CW_RE.fullmatch(a.id or ""):
            raise ARError("accept 要写代码编号 CW-…")
        accept(root, a.id, a.note or "")
        print("已登记")
        return
    if a.action == "compact":
        from . import compact
        name = a.to or next((r["name"] for r in rv.load_roles(root)["reviewers"] if r["cli"] == "claude"), None)
        if not name:
            raise ARError("协作 agent 里没有 Claude，不用压缩")
        with rv._exclusive(root):
            got = compact.compact(root, name)
        print("\n".join(got) or "没有正在用的旧对话，不用压缩")
        return
    if not a.to or not a.file:
        raise ARError("要写 --to 和 --file")
    f = root / rel_in_root(root, a.file, what="任务文件")
    if not f.is_file():
        raise ARError(f"没有这个文件：{a.file}")
    text = f.read_text(encoding="utf-8")
    if a.action == "discuss":
        if a.topic not in TOPICS:
            raise ARError("只和协作 agent 讨论这几类：" + "、".join(f"{k}（{v}）" for k, v in TOPICS.items()) +
                          "。查进度、算显存、排队顺序、清理日志这类琐事自己做")
        ans, out, by = discuss(root, a.to, a.topic, text, fresh=a.fresh, reply=a.reply,
                               mine=root / rel_in_root(root, a.mine, what="你的独立判断") if a.mine else None)
        print(f"[{by}] 存档 {out.relative_to(root).as_posix()}\n\n{ans}")
        return
    r = code(root, a.to, text)
    print(f"[{r['by']}] {r['answer']}\n")
    if r["error"]:
        print("[没做完]", r["error"])
    for f in r["undone"]:
        print("[已退回] 它改了锁定文件", f)
    print(f"改动 {len(r['files'])} 个文件" + (f"，编号 {r['id']}。主力逐行看：git diff {r['before'][:10]} {r['after'][:10]}，"
          f"看完运行 ar collab accept {r['id']} --note …" if r["files"] else ""))
    return 1 if r["error"] else 0


def register(sub):
    s = sub.add_parser("collab", help="和协作 agent 讨论（discuss）/ 让它写代码（code）/ 登记已逐行看过（accept）/ 压缩协作 agent 的对话（compact；换账号前用 ar quota switching）")
    s.add_argument("action", choices=["discuss", "code", "accept", "compact"])
    s.add_argument("id", nargs="?")
    s.add_argument("--to", help="哪个协作 agent")
    s.add_argument("--topic", help="、".join(TOPICS))
    s.add_argument("--file", help="任务或议题写在这个文件里")
    s.add_argument("--mine", help="找改进、创新点、方法、失败归因、任务绑定检查：你自己先独立写好的结果，不会发给它")
    s.add_argument("--reply", action="store_true", help="双方都独立给过结果之后，拿两份结果对齐")
    s.add_argument("--fresh", action="store_true", help="全新上下文")
    s.add_argument("--note")
    s.set_defaults(func=_cmd)
