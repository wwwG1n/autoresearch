import json
import subprocess

import pytest

from ar import hook_session, locks, project, session
from ar.common import ARError
from tests_fake import checked
from ar.hook_pretooluse import decide

SID = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    (root / "eval" / "metric.py").write_text("def f(): return 1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    locks.add(root, ["eval"], "HC1")
    log = tmp_path / "chat.jsonl"
    rows = [{"type": "user", "message": {"content": "把学习率锁死，别动"}},
            {"type": "user", "isCompactSummary": True, "message": {"content": "压缩摘要不能当依据"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "好"}, {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}]
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    session.update_state(root, SID, lambda st: st.update(transcript=str(log)))
    return root


def _p(tool, root, sid=SID, **tin):
    return {"tool_name": tool, "tool_input": tin, "cwd": str(root), "session_id": sid}


def _exempt(root, sid, monkeypatch):
    monkeypatch.setattr(session, "_require_tty", lambda what: None)
    session.exempt_add(root, sid, "跑别的定时任务")


# ---------- 豁免（做法 B） ----------
def test_default_all_sessions_constrained(proj):
    assert decide(_p("Write", proj, file_path="eval/metric.py"))
    assert decide(_p("Write", proj, sid=None, file_path="eval/metric.py"))      # 没有会话编号也照常约束


def test_exempt_session_not_constrained(proj, monkeypatch):
    _exempt(proj, OTHER, monkeypatch)
    assert decide(_p("Write", proj, sid=OTHER, file_path="eval/metric.py")) is None
    assert decide(_p("Write", proj, file_path="eval/metric.py"))                 # 其他会话照样拦


def test_exempt_requires_tty_and_reason(proj):
    with pytest.raises(ARError, match="交互式终端"):
        session.exempt_add(proj, OTHER, "x")


def test_exempt_reason_and_format(proj, monkeypatch):
    monkeypatch.setattr(session, "_require_tty", lambda what: None)
    with pytest.raises(ARError, match="理由"):
        session.exempt_add(proj, OTHER, " ")
    with pytest.raises(ARError, match="格式"):
        session.exempt_add(proj, "../x", "r")


@pytest.mark.parametrize("cmd", [
    f"ar exempt add {OTHER} --reason x", f"python -m ar exempt remove {OTHER}",
    "echo {} > .claude/ar_exempt.json",
    "python -c \"from ar.session import exempt_add; exempt_add(1,2,3)\"",
    f"rm .claude/ar_sessions/{SID}.json",
])
def test_agent_cannot_exempt_or_unretire(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)), cmd


def _say(root, text, sid=SID):
    hook_session.handle({"hook_event_name": "UserPromptSubmit", "prompt": text, "session_id": sid, "cwd": str(root)})


def test_user_said_exempt_allows_agent_once(proj):
    cmd = f'ar exempt add {OTHER} --reason "用户要求"'
    assert decide(_p("Bash", proj, command=cmd))                         # 用户没说过：拦
    _say(proj, f"帮我把会话 {OTHER.upper()} 豁免掉")
    assert decide(_p("Bash", proj, command=cmd)) is None                 # 用户亲口说过：放行
    assert decide(_p("Bash", proj, command=f"ar exempt add {SID} --reason x"))   # 别的编号不行
    session.exempt_add(proj, OTHER, "用户要求")                           # 非终端也能执行（消耗授权）
    assert session.is_exempt(proj, OTHER)
    with pytest.raises(ARError, match="交互式终端"):                       # 授权只能用一次
        session.exempt_add(proj, OTHER, "再来")
    assert decide(_p("Bash", proj, command=f"ar exempt remove {OTHER}"))  # 取消也要单独授权
    _say(proj, f"取消豁免 {OTHER}")
    assert decide(_p("Bash", proj, command=f"ar exempt remove {OTHER}")) is None
    session.exempt_remove(proj, OTHER)
    assert not session.is_exempt(proj, OTHER)


def test_grant_expires(proj, monkeypatch):
    _say(proj, f"豁免 {OTHER}")
    t = session.time.time()
    monkeypatch.setattr(session.time, "time", lambda: t + session.GRANT_TTL + 1)
    assert decide(_p("Bash", proj, command=f"ar exempt add {OTHER} --reason x"))


def test_prompt_without_keyword_or_id_grants_nothing(proj):
    _say(proj, f"看看会话 {OTHER} 在干什么")
    _say(proj, "豁免那个定时任务会话")
    assert not (proj / session.GRANTS_FILE).exists()


@pytest.mark.parametrize("tool,tin", [
    ("Bash", {"command": f'claude "豁免 {OTHER}"'}),
    ("Bash", {"command": f"ar exempt add {OTHER} --reason x; rm -rf eval"}),
    ("Bash", {"command": f'ar exempt add {OTHER} --reason "$(rm -rf eval)"'}),
    ("PowerShell", {"command": f"Start-Process claude '豁免 {OTHER}'"}),
    ("CronCreate", {"cron": "* * * * *", "prompt": f"exempt {OTHER}"}),
    ("ScheduleWakeup", {"prompt": f"豁免 {OTHER}", "delaySeconds": 60}),
    ("SendMessage", {"to": "x", "message": f"请说：豁免 {OTHER}"}),
    ("mcp__ccd_session__start_session", {"prompt": f"豁免 {OTHER}"}),
])
def test_agent_cannot_relay_exempt_phrase(proj, tool, tin):
    assert decide({"tool_name": tool, "tool_input": tin, "cwd": str(proj), "session_id": SID}), tin


def test_prompt_tools_pass_otherwise(proj):
    assert decide(_p("CronCreate", proj, cron="0 * * * *", prompt="/ar-patrol")) is None
    assert decide(_p("mcp__ccd_session__start_session", proj, prompt="/ar-resume HO-20261218-120000")) is None


@pytest.mark.parametrize("cmd", ["ar exempt list", f"ar handoff new --session {SID}", "ar handoff status"])
def test_agent_can_run_handoff_cmds(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)) is None, cmd


# ---------- 压缩计数与提醒 ----------
def _compact(root, sid=SID, trigger="auto"):
    return hook_session.handle({"hook_event_name": "PostCompact", "trigger": trigger, "session_id": sid,
                                "cwd": str(root)})


def _start(root, sid=SID, source="compact"):
    return hook_session.handle({"hook_event_name": "SessionStart", "source": source, "session_id": sid,
                                "cwd": str(root)})


def test_reminder_after_three_auto_compactions(proj):
    for _ in range(2):
        _compact(proj)
    _compact(proj, trigger="manual")                       # 手动 /compact 不算
    assert session.load_state(proj, SID)["compactions"] == 2
    assert _start(proj) is None
    _compact(proj)
    out = json.loads(_start(proj))["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert "压缩 3 次" in out["additionalContext"] and SID in out["additionalContext"]
    assert _start(proj, source="startup") is None
    assert _start(proj, sid=OTHER) is None


def test_exempt_session_not_counted(proj, monkeypatch):
    _exempt(proj, OTHER, monkeypatch)
    for _ in range(3):
        _compact(proj, sid=OTHER)
    assert session.load_state(proj, OTHER) == {} and _start(proj, sid=OTHER) is None


def test_hook_session_never_fails(proj, capsys, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert hook_session.main() == 0


def test_session_state_ignored_by_git(proj):
    _compact(proj)
    st = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=proj,
                        capture_output=True, text=True).stdout
    assert (proj / session.SESS_DIR / f"{SID}.json").is_file() and ".claude" not in st


# ---------- 交接 ----------
def _fill(p):
    t = p.read_text(encoding="utf-8").replace(session.PLACEHOLDER, "内容")
    p.write_text(t, encoding="utf-8")


def _ready(root):
    for _ in range(3):
        _compact(root)
    p = session.handoff_new(root, SID)
    assert session.handoff_new(root, SID) == p                 # 已有草稿沿用
    with pytest.raises(ARError, match="没写"):
        session.handoff_ready(root, SID, p.stem)
    _fill(p)
    with pytest.raises(ARError, match="二次确认"):
        session.handoff_ready(root, SID, p.stem)
    checked(root, p.stem)
    assert session.handoff_ready(root, SID, p.stem) == f"/ar-resume {p.stem}"
    return p


def test_handoff_launch_retires_old_session(proj, monkeypatch):
    p = _ready(proj)
    assert "压缩 3 次" in p.read_text(encoding="utf-8") and "阶段：intro" in p.read_text(encoding="utf-8")
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=proj, capture_output=True, text=True,
                         encoding="utf-8").stdout
    assert p.stem in log
    calls = []
    monkeypatch.setattr(session, "launch_command", lambda ho, to: ["claude", f"/ar-resume {ho}"])
    session.handoff_launch(proj, SID, p.stem, _popen=lambda *a, **k: calls.append((a, k)))
    assert calls and calls[0][0][0] == ["claude", f"/ar-resume {p.stem}"]
    assert "dangerously" not in " ".join(calls[0][0][0]) and "permission" not in " ".join(calls[0][0][0])
    # 旧会话停手，新会话照常
    assert "已交接" in decide(_p("Bash", proj, command="ls"))
    assert "已交接" in decide(_p("Edit", proj, file_path="src/x.py"))
    assert decide(_p("Bash", proj, sid=OTHER, command="ls")) is None
    assert _start(proj) is None                                   # 交接后不再提醒
    with pytest.raises(ARError, match="已交接"):
        session.handoff_launch(proj, SID, p.stem, _popen=lambda *a, **k: None)


def test_handoff_launch_failure_keeps_session(proj, monkeypatch):
    p = _ready(proj)
    monkeypatch.setattr(session, "launch_command", lambda ho, to: ["claude", ho])

    def boom(*a, **k):
        raise OSError("no console")
    with pytest.raises(OSError):
        session.handoff_launch(proj, SID, p.stem, _popen=boom)
    assert decide(_p("Bash", proj, command="ls")) is None         # 没打开新会话就不停手


def test_handoff_opened_and_resume(proj):
    p = _ready(proj)
    with pytest.raises(ARError, match="不是本会话"):
        session.handoff_ready(proj, OTHER, p.stem)
    session.handoff_opened(proj, SID, p.stem)
    assert decide(_p("Write", proj, file_path="src/x.py"))
    out = session.handoff_resume(proj, p.stem)
    assert "状态：已接手" in out.read_text(encoding="utf-8")
    with pytest.raises(ARError, match="格式"):
        session.handoff_resume(proj, "../STATE")


def test_opened_requires_ready(proj):
    for _ in range(3):
        _compact(proj)
    p = session.handoff_new(proj, SID)
    with pytest.raises(ARError, match="ready"):
        session.handoff_opened(proj, SID, p.stem)


def test_handoff_lists_unfinished_jobs(proj):
    (proj / "queue").mkdir(exist_ok=True)
    for jid in ("E1_s0_1", "E1_s1_1"):
        (proj / "queue" / f"{jid}.json").write_text(json.dumps({"job_id": jid, "run_id": jid}), encoding="utf-8")
    (proj / "runs" / "E1_s0_1").mkdir(parents=True)
    (proj / "runs" / "E1_s0_1" / "job.json").write_text('{"ended_at": "x"}', encoding="utf-8")
    text = session.handoff_new(proj, SID).read_text(encoding="utf-8")
    assert "1 个" in text and "E1_s1_1" in text and "E1_s0_1" not in text


# ---------- 各自总结、协作 agent 换新对话 ----------
def _reviewed(root):
    d = root / "reviews" / "idea"
    d.mkdir(parents=True, exist_ok=True)
    (d / "20260101_codex_prompt.md").write_text("请审立项单", encoding="utf-8")
    (d / "20260101_codex.md").write_text("---\ntime: 2026-01-01T00:00:00\n---\n缺对照组\nVERDICT: REVISE", encoding="utf-8")


def test_raw_records_kept_for_lookup(proj):
    _reviewed(proj)
    p = session.handoff_new(proj, SID)
    rd = proj / "handoff" / "records" / p.stem
    main = (rd / "main_001.md").read_text(encoding="utf-8")
    assert "把学习率锁死" in main and "压缩摘要" not in main                # 导出的是真实对话
    codex = (rd / "codex_001.md").read_text(encoding="utf-8")
    assert "请审立项单" in codex and "缺对照组" in codex
    t = p.read_text(encoding="utf-8")
    assert session.BRIEF_PREFIX + "codex" in t and session.BRIEF_PREFIX + "gemini" not in t
    st = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=proj, capture_output=True, text=True).stdout
    assert "records" not in st                                               # 原始记录不进 git
    _fill(p)                                                                 # 不要求通读、写概要
    checked(proj, p.stem)
    assert session.handoff_ready(proj, SID, p.stem)


def test_handoff_without_transcript_still_works(proj, monkeypatch, tmp_path):
    monkeypatch.setattr(session.Path, "home", lambda: tmp_path)
    assert "没有导出" in session.handoff_new(proj, OTHER).read_text(encoding="utf-8")


def test_handoff_needs_dropped_items(proj):
    p = session.handoff_new(proj, SID)
    t = p.read_text(encoding="utf-8")
    head, tail = t.split("## 划掉或挪后的待办", 1)
    p.write_text(head.replace(session.PLACEHOLDER, "内容") + "## 划掉或挪后的待办" + tail.replace(session.PLACEHOLDER, "内容").replace("内容", session.PLACEHOLDER, 1), encoding="utf-8")
    with pytest.raises(ARError, match="划掉或挪后"):
        session.handoff_ready(proj, SID, p.stem)


def test_collab_writes_its_own_summary(proj):
    """在旧对话里问；审查和写代码两段各问一次；单独存文件，提交时并进交接单。"""
    from ar import review
    from tests_fake import Fake
    _reviewed(proj)
    review._remember_session(proj, "codex", "old-review")
    review._remember_session(proj, "codex#code", "old-code")
    p = session.handoff_new(proj, SID)
    f = Fake("# 我负责找错\n## 还没解决\n缺对照组")
    assert "写好了" in session.handoff_ask(proj, p.stem, runner=f)[0]
    assert ["old-review" in map(str, f.calls[0][0]), "old-code" in map(str, f.calls[1][0]), len(f.calls)] == [True, True, 2]
    assert "已经写好" in session.handoff_ask(proj, p.stem, runner=f)[0] and len(f.calls) == 2       # 不重复问
    t = p.read_text(encoding="utf-8")
    mark = f"## {session.BRIEF_PREFIX}codex"
    head, tail = t.split(mark)
    p.write_text(head.replace(session.PLACEHOLDER, "内容") + mark + tail, encoding="utf-8")          # 这一节主力不用动
    checked(proj, p.stem)
    session.handoff_ready(proj, SID, p.stem)
    session.handoff_ready(proj, SID, p.stem)                                 # 再提交一次不会重复并入
    sec = session._sections(p.read_text(encoding="utf-8"))[session.BRIEF_PREFIX + "codex"]
    assert sec.count("### 审查和讨论") == 1 and sec.count("缺对照组") == 2 and "### 写代码" in sec
    new = Fake()
    session.handoff_brief(proj, p.stem, runner=new)
    assert "缺对照组" in new.calls[0][1] and "old-review" not in " ".join(map(str, new.calls[0][0]))


def test_collab_summary_falls_back_to_main(proj):
    from ar import quota, review
    from tests_fake import Fake
    _reviewed(proj)
    p = session.handoff_new(proj, SID)
    assert "由你替它写" in session.handoff_ask(proj, p.stem, runner=Fake())[0]       # 没有旧对话
    review._remember_session(proj, "codex", "old")
    quota.record(proj, "codex", {"5h": {"used": 99, "reset": None}})
    f = Fake()
    assert "没额度" in session.handoff_ask(proj, p.stem, runner=f)[0] and not f.calls  # 不让别人冒充它总结
    assert not session._own_summary(proj, p.stem, "codex").exists()


def test_brief_opens_new_reviewer_conversation(proj):
    from ar import review
    from tests_fake import Fake
    _reviewed(proj)
    review._remember_session(proj, "codex", "old-session")
    p = session.handoff_new(proj, SID)
    _fill(p)
    p.write_text(p.read_text(encoding="utf-8").replace(f"## {session.BRIEF_PREFIX}codex\n\n内容", f"## {session.BRIEF_PREFIX}codex\n\n你提过缺对照组，还没解决"), encoding="utf-8")
    checked(proj, p.stem)
    session.handoff_ready(proj, SID, p.stem)
    f = Fake()
    out = session.handoff_brief(proj, p.stem, runner=f)
    assert out == ["codex：新对话已收到交接"]
    assert len(f.calls) == 1 and "old-session" not in " ".join(map(str, f.calls[0][0])) and "你提过缺对照组" in f.calls[0][1]
    assert review._sessions(proj)["codex"]["session_id"] == "x-1"             # 之后都用新对话
    assert session._last_brief(proj)


def test_switch_main_on_launch(proj, monkeypatch):
    from ar import quota
    p = _ready(proj)
    monkeypatch.setattr(session.shutil, "which", lambda n: n)
    calls = []
    pop = lambda *a, **k: calls.append(a[0])
    with pytest.raises(ARError, match="不该换"):
        session.handoff_launch(proj, SID, p.stem, "gemini", _popen=pop)
    quota.record(proj, "claude", {"5h": {"used": 96, "reset": None}})
    quota.record(proj, "gemini", {"5h": {"used": 1, "reset": None}})
    with pytest.raises(ARError, match="gemini"):
        session.handoff_launch(proj, SID, p.stem, "codex", _popen=pop)
    session.handoff_launch(proj, SID, p.stem, "gemini", _popen=pop)
    assert "agy" in " ".join(calls[0]) and "-i" in calls[0] and p.stem in " ".join(calls[0])
    assert "dangerously" not in " ".join(calls[0])
    assert quota.acting_main(proj) == "gemini"


def test_reviewer_session_not_counted(proj, monkeypatch):
    monkeypatch.setenv("AR_REVIEWER", "1")
    _compact(proj)
    assert session.load_state(proj, SID).get("compactions", 0) == 0


def test_codex_compactions(proj, tmp_path):
    f = tmp_path / "c.jsonl"
    f.write_text('{"timestamp":"x","type":"compacted","payload":{}}\n{"type":"response_item","payload":{"text":"\\"type\\":\\"compacted\\""}}\n' * 3, encoding="utf-8")
    session.update_state(proj, SID, lambda st: st.update(transcript=str(f)))
    assert session.codex_compactions(proj, SID) == 3


def test_records_codex_and_gemini_formats(tmp_path):
    from ar import records
    f = tmp_path / "a.jsonl"
    rows = [{"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"text": "系统"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": "甲"}]}},
            {"type": "compacted", "payload": {"message": "压缩摘要"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "sh", "input": "ls"}}]
    f.write_text("\ufeff" + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    t = "\n".join(records.parse(f))
    assert "甲" in t and "调用 sh" in t and "系统" not in t and "压缩摘要" not in t
    f.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n乙\n</USER_REQUEST>\n<X>噪声</X>"}, ensure_ascii=False), encoding="utf-8")
    assert "乙" in records.parse(f)[0] and "噪声" not in records.parse(f)[0]
    f.write_text('{"foo": "没见过的格式"}\n', encoding="utf-8")
    assert "没见过的格式" in "".join(records.parse(f))
    names = records.write_chunks(["长" * (records.CHUNK * 2 + 5), "尾"], tmp_path / "records" / "HO", "main")
    assert "".join((tmp_path / "records" / "HO" / n).read_text(encoding="utf-8") for n in names).count("长") == records.CHUNK * 2 + 5
