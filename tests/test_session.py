import json
import subprocess

import pytest

from ar import hook_session, locks, project, session
from ar.common import ARError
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
    assert session.handoff_ready(root, SID, p.stem) == f"/ar-resume {p.stem}"
    return p


def test_handoff_launch_retires_old_session(proj, monkeypatch):
    p = _ready(proj)
    assert "压缩 3 次" in p.read_text(encoding="utf-8") and "阶段：intro" in p.read_text(encoding="utf-8")
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=proj, capture_output=True, text=True,
                         encoding="utf-8").stdout
    assert p.stem in log
    calls = []
    monkeypatch.setattr(session, "launch_command", lambda ho: ["claude", f"/ar-resume {ho}"])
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
    monkeypatch.setattr(session, "launch_command", lambda ho: ["claude", ho])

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
