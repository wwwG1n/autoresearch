"""P0-2 审查桥：统一调用 Claude / Codex / Gemini(agy) 做审查。

规则（设计方案第 0 节第 1、5、7 条，P0-2）：
- 审查员可以运行终端命令（用户要求放开），但不能改项目文件：审查前后比对 git 状态，有改动判 TAMPERED（视同不通过）。
- 空输出、超时、报错、没有给出结论 → FAIL（视同不通过）。结论只认最后一行的 VERDICT，
  且 CLI 必须正常结束；CLI 出错但已给出 REVISE/BLOCKED 时按否决算，不会被当成"不可用"跳过。
- 额度用完 / 服务不可用 / CLI 不存在 → UNAVAILABLE：先不用它审，登记 reviews/SKIPPED.md，恢复后补审。
- 会话策略：long（同一阶段复用长会话，换阶段重开并带摘要）/ fresh（零上下文，关键关口用：
  不带背景摘要，也不覆盖长会话记录）。
- 每次调用的提示词、完整原始输出、退出码、CLI 版本都存档到 reviews/<gate>/。
- 多个审查员同批审查时，全部结束后才写出结论，后审的看不到先审的意见。
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Callable

from . import net
from .common import (ARError, IRON, append_text, find_project_root, load_yaml, now_iso, process_lock,
                     update_yaml)

VERDICTS = ("APPROVED", "REVISE", "BLOCKED")
PASS_STATUSES = {"APPROVED"}
BRIEF_DIR = "handoff/briefs"        # 交接时写给每个协作 agent 的提示词
SESSIONS_FILE = "reviews/sessions.yaml"
SKIPPED_FILE = "reviews/SKIPPED.md"

# 额度用完 / 服务不可用的特征（只认这类明确错误才降级）
UNAVAILABLE_PATTERNS = re.compile(
    r"quota|rate.?limit|\b429\b|RESOURCE_EXHAUSTED|usage limit|insufficient.{0,20}(credit|balance|quota)|"
    r"credits? (exhausted|depleted)|out of credits|额度|配额|limit reached|"
    r"ENOTFOUND|getaddrinfo|Could not resolve host|connection refused|ECONNREFUSED|"
    r"\b50[234]\b.{0,40}(error|unavailable)|service unavailable|overloaded|not logged in|please log ?in|"
    r"authentication (failed|required)|unauthorized|\b401\b",
    re.IGNORECASE)
# 旧对话接不上的特征（换账号、换电脑、记录被清掉）。只认明确的报错：别的失败重开对话也没用，还白丢上下文
LOST_PATTERNS = re.compile(
    r"no conversation found|no rollout found|\b(conversation|thread|trajectory|session)\b.{0,80}\bnot found|"
    r"invalid.{0,20}signature.{0,20}thinking|invalid_encrypted_content|encrypted content.{0,80}(verified|decrypted)",
    re.IGNORECASE)
LOST_NOTE = "旧对话接不上，已自动开新对话并带上背景"
_VERDICT_LINE = re.compile(r"^[\s*_`#-]*VERDICT\s*[:：][\s*_`]*(APPROVED|REVISE|BLOCKED)[\s*_`.。]*$", re.IGNORECASE)
# 内容快照里不算"被审文件"的目录：实验进程和看门狗会在审查期间持续写入
SNAPSHOT_EXCLUDE = ["runs", "queue", "night_reports"]

PROMPT_FOOTER = """

---
【审查规则】你是审查员：只提意见，不修改、创建或删除项目里的任何文件（可以运行只读命令、测试来验证判断）。
按严重程度从高到低列出问题，每条给出位置、问题、失败场景、修改建议。
""" + IRON + """最后一行必须严格写成：VERDICT: APPROVED 或 VERDICT: REVISE 或 VERDICT: BLOCKED
"""


@dataclasses.dataclass
class ReviewResult:
    reviewer: str
    gate: str
    status: str            # APPROVED / REVISE / BLOCKED / FAIL / UNAVAILABLE / TAMPERED
    text: str
    raw_path: str
    session_id: str | None
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.status in PASS_STATUSES


Runner = Callable[[list, str | None, int, Path], "subprocess.CompletedProcess"]


def _default_runner(cmd: list, stdin: str | None, timeout: int, cwd: Path):
    exe = shutil.which(cmd[0])
    if exe is None:
        raise FileNotFoundError(cmd[0])
    return subprocess.run([exe, *cmd[1:]], input=stdin, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd,
                          env=net.env(AR_REVIEWER="1"))


# ---------------- 各 CLI 的命令构造与输出解析 ----------------
def _build(reviewer: dict, prompt: str, prompt_file: Path, session_id: str | None, root: Path):
    """返回 (cmd, stdin)。"""
    cli = reviewer.get("cli") or reviewer["name"]
    model = reviewer.get("model")
    if cli == "codex":
        if session_id:
            cmd = ["codex", "exec", "-s", "read-only", "resume", session_id, "--skip-git-repo-check", "--json", "-"]
        else:
            cmd = ["codex", "exec", "-s", "read-only", "-C", str(root), "--skip-git-repo-check", "--json", "-"]
        if model:
            cmd[2:2] = ["-m", model]
        if reviewer.get("effort"):
            cmd[2:2] = ["-c", f'model_reasoning_effort="{reviewer["effort"]}"']
        return cmd, prompt
    if cli == "agy":
        # agy 的提示词只能走参数；长提示词放文件里，让它自己读
        short = f"请完整阅读文件 {prompt_file.as_posix()} ，严格按其中的要求执行审查并输出结果。"
        cmd = ["agy", "-p", short, "--mode", "plan", "--add-dir", str(root), "--output-format", "json",
               "--settings", json.dumps({"permissions": {"allow": ["command(*)", "read_file(*)"]}})]
        if model:
            cmd += ["--model", model]
        if reviewer.get("effort"):
            cmd += ["--effort", str(reviewer["effort"])]
        if session_id:
            cmd += ["--conversation", session_id]
        return cmd, None
    if cli == "claude":
        cmd = ["claude", "-p", "--output-format", "json",
               "--disallowedTools", "Edit", "Write", "MultiEdit", "NotebookEdit",
               "--allowedTools", "Bash", "Read", "Grep", "Glob"]
        if model:
            cmd += ["--model", model]
        if reviewer.get("effort"):
            cmd += ["--effort", str(reviewer["effort"])]
        if session_id:
            cmd += ["--resume", session_id]
        return cmd, prompt
    raise ARError(f"不认识的审查员 CLI：{cli}")


def _parse(cli: str, stdout: str) -> tuple[str, str | None, str]:
    """返回 (正文, session_id, 结构化错误)。错误非空表示 CLI 自己报告这次运行失败。"""
    if cli == "codex":
        texts, sid, err, notes = [], None, "", []
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "thread.started":
                sid = ev.get("thread_id")
            elif ev.get("type") == "turn.failed":
                err = json.dumps(ev.get("error") or ev, ensure_ascii=False)
            elif ev.get("type") == "error":              # 可能只是重连提示，成功结束时不算失败
                notes.append(str(ev.get("message") or ev))
            item = ev.get("item") or {}
            if ev.get("type") == "item.completed" and item.get("type") == "agent_message":
                texts.append(item.get("text", ""))
        if not err and not texts and notes:
            err = " | ".join(notes)
        return "\n".join(texts).strip(), sid, err
    start = stdout.find("{")
    try:
        data = json.loads(stdout[start:]) if start >= 0 else {}
    except json.JSONDecodeError:
        return stdout.strip(), None, ""
    if not isinstance(data, dict):
        return stdout.strip(), None, ""
    if cli == "agy":
        status = str(data.get("status") or "SUCCESS").upper()
        err = str(data.get("error") or "") or ("" if status == "SUCCESS" else f"status={status}")
        return (data.get("response") or "").strip(), data.get("conversation_id"), err
    text = (data.get("result") or "").strip()
    if data.get("is_error"):                             # claude 把错误文字放在 result 里，不是审查正文
        return "", data.get("session_id"), text or str(data.get("subtype") or "is_error")
    return text, data.get("session_id"), ""


def lost_session(cli: str, r) -> bool:
    """带着旧对话编号调用后，CLI 是不是明确说这段旧对话接不上。"""
    text, _, err = _parse(cli, r.stdout or "")
    stderr = r.stderr or ""
    if r.returncode == 0 and text and not err:
        return cli == "agy" and bool(LOST_PATTERNS.search(stderr))   # agy 有的版本只警告一句，就在没有背景的新对话里答了
    # codex 的 stdout 里有它跑过的命令的输出，不拿来判断
    return bool(LOST_PATTERNS.search("\n".join([err, stderr, "" if text or cli == "codex" else r.stdout or ""])))


def _verdict(text: str) -> str | None:
    """只认最后一个非空行（忽略代码块围栏）；正文里引用或举例的结论不算。"""
    tail = [l for l in text.splitlines() if l.strip() and not re.fullmatch(r"\s*`{3,}\s*", l)]
    m = _VERDICT_LINE.match(tail[-1]) if tail else None
    return m.group(1).upper() if m else None


def _classify(text: str, err: str, returncode: int, stdout: str, stderr: str) -> tuple[str, str]:
    """返回 (状态, 说明)。"""
    verdict = _verdict(text)
    if returncode == 0 and not err and text:
        return (verdict, "") if verdict else ("FAIL", "最后一行不是 VERDICT 结论")
    # 以下都是 CLI 没有正常完成
    why = f"退出码 {returncode}" + (f"，{err[:300]}" if err else "")
    if verdict in {"REVISE", "BLOCKED"}:
        return verdict, f"已给出否决，但 CLI 异常结束（{why}）"
    # 有结构化错误就只看它：stderr 里可能残留"限流后重试成功"的旧告警
    evidence = err or "\n".join([stderr, "" if text else stdout])
    if UNAVAILABLE_PATTERNS.search(evidence):
        return "UNAVAILABLE", _first_match(evidence)
    return "FAIL", (f"CLI 异常结束（{why}）" if text or err else f"空输出（{why}）")


def _cli_version(cli: str, runner: Runner, root: Path) -> str:
    try:
        r = runner([cli, "--version"], None, 30, root)
        return (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else "?"
    except Exception:
        return "?"


def _git_status(root: Path) -> str | None:
    """工作区内容快照：用临时 index 把整个工作区写成 tree，返回 tree 哈希。
    不用 `git status`：它会折叠未跟踪目录，已修改文件再被改也看不出来。
    从真实 index 起步，这样"已跟踪但后来被 .gitignore 匹配"的文件也在快照里。
    审查桥自己的文件都在两次快照之外写入，所以 reviews/ 也受检查。"""
    if not (root / ".git").exists():
        return None
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        idx = Path(td) / "index"
        real = root / ".git" / "index"
        if real.is_file():
            shutil.copyfile(real, idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(idx)}

        def git(*args):
            r = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if r.returncode != 0:
                raise ARError(f"工作区快照失败：git {args[0]}：{r.stderr.strip()[:300]}")
            return r.stdout.strip()
        git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *SNAPSHOT_EXCLUDE)
        git("add", "-A", "--", ".", *[f":(exclude){d}" for d in SNAPSHOT_EXCLUDE])
        return git("write-tree")


def _tree_diff(root: Path, a: str, b: str) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=false", "diff-tree", "-r", "--name-status", a, b], cwd=root,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.strip()


GUARDED = ["proposals", "config", "handoff", "STATE.yaml", "LOCKS.yaml", "CLAUDE.md", "AGENTS.md", ".claude", ".codex", ".agents"]


def _touched(root: Path, diff: str) -> tuple[list[str], list[str]]:
    """审查期间变了的文件：(算数的, 无关的)。代码、锁定的文件、立项单和框架自己的文件变了就作废；
    审查记录只许新增；新建草稿、写实验记录这类不算。"""
    from . import gate, locks
    must = [*gate.code_paths(root), *locks.locked_paths(root), *GUARDED]
    bad, other = [], []
    for line in diff.splitlines():
        st, _, f = line.partition("\t")
        hit = gate._under(f, must) or (st != "A" and gate._under(f, ["reviews"]))
        (bad if hit else other).append(line)
    return bad, other


# ---------------- 会话管理 ----------------
def _sessions(root: Path) -> dict:
    p = root / SESSIONS_FILE
    return (load_yaml(p) or {}) if p.exists() else {}


def _current_stage(root: Path) -> str:
    return str((load_yaml(root / "STATE.yaml") or {}).get("stage"))


def _session_for(root: Path, name: str, fresh: bool) -> tuple[str | None, bool]:
    """返回 (session_id 或 None, 是否新会话需要带背景摘要)。fresh 是真正的零上下文，不带摘要。"""
    if fresh:
        return None, False
    s = _sessions(root).get(name)
    if s and s.get("stage") == _current_stage(root) and s.get("session_id"):
        return s["session_id"], False
    return None, True


def _remember_session(root: Path, name: str, sid: str | None) -> None:
    if not sid:
        return
    stage = _current_stage(root)

    def f(data):
        data = data or {}
        old = data.get(name) or {}
        same = old.get("session_id") == sid
        data[name] = {"session_id": sid, "stage": stage, "turns": old.get("turns", 0) + 1 if same else 1,
                      "started": old.get("started") if same else now_iso()}
        return data
    update_yaml(root / SESSIONS_FILE, f, default={})


def compact_note(root: Path, key: str) -> Path:
    """压缩这段对话时存下的总结。key 带 #code 的是写代码那段。"""
    return root / BRIEF_DIR / f"{key.replace('#', '.')}.compact.md"


def old_notes(root: Path, name: str, key: str) -> list[tuple[str, str]]:
    """旧对话留下的东西，开新对话时带上：[(标题, 内容)]。"""
    files = (("旧对话压缩后的总结", compact_note(root, key)), ("上一段对话的交接", root / BRIEF_DIR / f"{name}.md"))
    return [(t, f.read_text(encoding="utf-8")) for t, f in files if f.is_file()]


def reset_sessions(root: Path) -> None:
    """上下文快满或换阶段时手动重开所有长会话。"""
    p = root / SESSIONS_FILE
    if p.exists():
        p.unlink()


# ---------------- 主入口 ----------------
def load_roles(root: Path) -> dict:
    return load_yaml(root / "config" / "roles.yaml")


def get_reviewer(root: Path, name: str) -> dict:
    for r in load_roles(root)["reviewers"]:
        if r["name"] == name:
            return r
    raise ARError(f"roles.yaml 里没有审查员 {name}")


def _exclusive(root: Path):
    """同一项目一次只跑一场审查：否则 A 会把 B 写的归档当成"审查员改了文件"。"""
    base = root / ".git" if (root / ".git").is_dir() else root / "queue"
    return process_lock(base / "ar-review.lock", "这个项目有另一场审查正在进行，请等它结束再审")


def run_review(root: Path, reviewer_name: str, gate: str, prompt: str, **kw) -> ReviewResult:
    """单个审查员审一次。参数见 _run_review。"""
    with _exclusive(root):
        return _run_review(root, reviewer_name, gate, prompt, **kw)


def _run_review(root: Path, reviewer_name: str, gate: str, prompt: str, *, fresh: bool = False,
               brief_file: str | None = "PROJECT_BRIEF.md", runner: Runner = _default_runner,
               timeout: int | None = None, checkpoint: bool = True,
               deferred: list | None = None) -> ReviewResult:
    """deferred 不为 None 时，归档动作追加到该列表，由调用方在整批结束后执行（保证互相看不到）。"""
    from . import quota
    reviewer = get_reviewer(root, reviewer_name)
    sub = None
    if gate not in {"preflight", "handoff"}:
        from . import compact
        snap = quota.snapshot(root, refresh=runner is _default_runner)
        compact.low(root, snap, lock=False)
        sub = quota.substitute(root, reviewer, snap)
    if sub:                                                   # 它没额度了：由当前主力开全新的子 agent 代审
        reviewer, fresh = sub, True
    cli = reviewer.get("cli") or reviewer["name"]
    roles = load_roles(root)
    timeout = timeout or int((roles.get("timeouts_sec") or {}).get(gate) or
                             (roles.get("timeouts_sec") or {}).get("default") or 900)
    sid, need_brief = _session_for(root, reviewer_name, fresh)

    def compose(brief: bool) -> str:
        full = prompt
        if brief and brief_file and (root / brief_file).exists():
            full = (f"【项目背景摘要（新会话）】\n{(root / brief_file).read_text(encoding='utf-8')}\n\n"
                    f"【本次审查任务】\n{prompt}")
        for title, note in old_notes(root, reviewer_name, reviewer_name) if brief or sub else []:
            full = f"【{title}】\n{note}\n\n{full}"
        return full + PROMPT_FOOTER
    full = compose(need_brief)

    ts = f"{now_iso().replace(':', '')}_{uuid.uuid4().hex[:6]}"
    gdir = root / "reviews" / gate
    gdir.mkdir(parents=True, exist_ok=True)
    prompt_file = gdir / f"{ts}_{reviewer_name}_prompt.md"
    prompt_file.write_text(full, encoding="utf-8")
    raw_path = gdir / f"{ts}_{reviewer_name}.md"

    # 用户要求：审查前先提交检查点，审查员即使动了文件也能回退
    if checkpoint and (root / ".git").exists():
        from .project import git_checkpoint
        git_checkpoint(root, f"checkpoint: 审查前（{gate} / {reviewer_name}）")
    before = _git_status(root)
    cmd, stdin = _build(reviewer, full, prompt_file, sid, root)
    status, text, new_sid, detail, stdout, stderr, rc = "FAIL", "", None, "", "", "", None
    reopened = False
    try:
        r = runner(cmd, stdin, timeout, root)
        if sid and lost_session(cli, r) and _git_status(root) == before:   # 它动过文件就不重试，留给下面判 TAMPERED
            sid, reopened = None, True
            prompt_file.write_text(compose(True), encoding="utf-8")
            before = _git_status(root)
            cmd, stdin = _build(reviewer, compose(True), prompt_file, None, root)
            r = runner(cmd, stdin, timeout, root)
        stdout, stderr, rc = r.stdout or "", r.stderr or "", r.returncode
        text, new_sid, err = _parse(cli, stdout)
        status, detail = _classify(text, err, rc, stdout, stderr)
    except FileNotFoundError:
        status, detail = "UNAVAILABLE", f"找不到命令 {cmd[0]}"
    except subprocess.TimeoutExpired as e:
        status, detail = "FAIL", f"超时（{timeout} 秒）"
        stdout, stderr = (x.decode("utf-8", "replace") if isinstance(x, bytes) else x or "" for x in (e.stdout, e.stderr))

    after = _git_status(root)
    if before is not None and after != before:
        bad, other = _touched(root, _tree_diff(root, before, after))
        if bad:
            status, detail = "TAMPERED", "审查期间项目文件被改动：\n" + "\n".join(bad)
        else:
            detail = "；".join(x for x in (detail, f"审查期间有 {len(other)} 个无关文件变了，不影响结论") if x)
    if reopened:
        detail = LOST_NOTE + (f"；{detail}" if detail else "")
    version = _cli_version(cmd[0], runner, root)
    finished = now_iso()

    def archive():
        if status not in {"UNAVAILABLE", "TAMPERED"} and not fresh:
            _remember_session(root, reviewer_name, new_sid or sid)
        raw_path.with_suffix(".raw.txt").write_text(
            f"退出码: {rc}\n===== stdout =====\n{stdout}\n===== stderr =====\n{stderr}\n", encoding="utf-8")
        raw_path.write_text(
            f"---\nreviewer: {reviewer_name}\ncli: {cli} ({version})\nmodel: {reviewer.get('model')}\n"
            f"gate: {gate}\ntime: {finished}\nsession: {new_sid or sid}\nfresh: {fresh}\n"
            f"status: {status}\n" + (f"substitute: {sub['by']}（{reviewer_name} 额度用到 95%，由它代审）\n" if sub else "") + f"detail: {json.dumps(detail, ensure_ascii=False)}\n---\n\n{text}\n", encoding="utf-8")
        if sub and status != "UNAVAILABLE":
            append_text(root / SKIPPED_FILE, f"| {finished} | {gate} | {reviewer_name} | 额度用到 95%，由 {sub['by']} 代审 | 待补审 |\n")
        if status == "UNAVAILABLE" and gate not in {"preflight", "handoff"}:   # 连通性测试不算欠的审查
            d = detail.replace("|", "/").replace("\n", " ")[:120]
            append_text(root / SKIPPED_FILE, f"| {finished} | {gate} | {reviewer_name} | {d} | 待补审 |\n")
    if deferred is None:
        archive()
    else:
        deferred.append(archive)
    return ReviewResult(reviewer_name, gate, status, text, str(raw_path), new_sid or sid, detail)


def _first_match(s: str) -> str:
    m = UNAVAILABLE_PATTERNS.search(s)
    if not m:
        return ""
    a = max(0, m.start() - 60)
    return s[a:m.end() + 60].replace("\n", " ").strip()


@dataclasses.dataclass
class GateOutcome:
    passed: bool
    no_external_review: bool
    results: list


def review_all(root: Path, gate: str, prompt: str, *, reviewers: list[str] | None = None,
               fresh: bool = False, runner: Runner = _default_runner, checkpoint: bool = True) -> GateOutcome:
    """让多个审查员各自独立审（互相看不到），汇总：
    - 可用的审查员必须全部 APPROVED 才通过；
    - UNAVAILABLE 的跳过（已登记待补审）；
    - 全部不可用 → 通过但标记 no_external_review（设计方案第 0 节第 7 条）；
    - 有人改了项目文件（TAMPERED）→ 立即停止，不让后面的审查员审被改过的版本。"""
    names = reviewers or [r["name"] for r in load_roles(root)["reviewers"]]
    from .project import git_checkpoint
    results, archives = [], []
    with _exclusive(root):                                 # 先拿锁再提交检查点：撞锁的那一方不动仓库
        if checkpoint and (root / ".git").exists():      # 整批共用一个检查点
            git_checkpoint(root, f"checkpoint: 审查前（{gate}）")
        try:
            for n in names:
                results.append(_run_review(root, n, gate, prompt, fresh=fresh, runner=runner,
                                           checkpoint=False, deferred=archives))
                if results[-1].status == "TAMPERED":
                    break
        finally:
            for f in archives:
                f()
    available = [r for r in results if r.status != "UNAVAILABLE"]
    no_ext = len(available) == 0
    passed = no_ext or all(r.passed for r in available)
    from .project import update_state
    update_state(lambda st: st.__setitem__("no_external_review", no_ext), root)
    return GateOutcome(passed, no_ext, results)


def pending_rereviews(root: Path) -> list[str]:
    p = root / SKIPPED_FILE
    if not p.exists():
        return []
    return [l for l in p.read_text(encoding="utf-8").splitlines() if l.rstrip().endswith("待补审 |")]


# ---------------- CLI ----------------
def _cmd_review(a):
    root = find_project_root()
    if a.action == "pending":
        rows = pending_rereviews(root)
        print(f"待补审 {len(rows)} 项")
        for r in rows:
            print(r)
        return
    if a.action == "reset-sessions":
        reset_sessions(root)
        print("已清空长会话记录，下次审查会新开会话并带背景摘要")
        return
    if not a.gate or not a.prompt_file:
        raise ARError("run/all 需要 --gate 和 --prompt-file")
    prompt = Path(a.prompt_file).read_text(encoding="utf-8")
    if a.action == "run":
        if not a.reviewer:
            raise ARError("run 需要 --reviewer")
        res = [run_review(root, a.reviewer, a.gate, prompt, fresh=a.fresh)]
        ok = res[0].passed or res[0].status == "UNAVAILABLE"
    else:
        out = review_all(root, a.gate, prompt, fresh=a.fresh)
        res, ok = out.results, out.passed
        if out.no_external_review:
            print("[警告] 所有审查员都不可用：本次无外部审查，已登记待补审")
    for r in res:
        print(f"{r.reviewer}: {r.status} {r.detail[:200]}  -> {r.raw_path}")
    return 0 if ok else 1


def register(sub):
    s = sub.add_parser("review", help="审查桥：run / all / pending / reset-sessions")
    s.add_argument("action", choices=["run", "all", "pending", "reset-sessions"])
    s.add_argument("--gate")
    s.add_argument("--prompt-file")
    s.add_argument("--reviewer")
    s.add_argument("--fresh", action="store_true", help="零上下文新会话（关键关口用）")
    s.set_defaults(func=_cmd_review)
