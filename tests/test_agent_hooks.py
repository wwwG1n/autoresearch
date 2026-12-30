import json
import os
import subprocess
import sys

import pytest

from ar import hook_agy, hook_codex, locks, project
from ar.common import FRAMEWORK_ROOT


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    (root / "eval" / "metric.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    locks.add(root, ["eval"], "HC1")
    return root


def _run(mod, payload, root):
    return subprocess.run([sys.executable, "-m", f"ar.{mod}"], input=payload if isinstance(payload, str) else json.dumps(payload),
                          capture_output=True, text=True, encoding="utf-8", cwd=root,
                          env={**os.environ, "PYTHONPATH": str(FRAMEWORK_ROOT), "PYTHONIOENCODING": "utf-8"})


def _codex(root, tool, cmd):
    return {"tool_name": tool, "tool_input": {"command": cmd}, "cwd": str(root), "session_id": "11111111-2222-3333-4444-555555555555"}


@pytest.mark.parametrize("patch,blocked", [
    ("*** Begin Patch\n*** Update File: eval/metric.py\n@@\n-x=1\n+x=2\n*** End Patch", True),
    ("*** Begin Patch\n*** Update File: src/a.py\n*** Move to: eval/b.py\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: src/a.txt\n+1\n*** Delete File: eval/metric.py\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: .codex/hooks.json\n+{}\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: src/a.log\n+1\n*** End Patch", False),
    ("看不懂的内容", True)])
def test_codex_patch(proj, patch, blocked):
    assert bool(hook_codex.decide(_codex(proj, "apply_patch", patch))) is blocked


def test_codex_shell(proj):
    assert hook_codex.decide(_codex(proj, "Bash", "rm eval/metric.py"))
    assert hook_codex.decide(_codex(proj, "Bash", "ls src")) is None
    if os.name == "nt":
        assert hook_codex.decide(_codex(proj, "Bash", "Remove-Item eval\\metric.py"))


def test_codex_exit_codes(proj):
    assert _run("hook_codex", _codex(proj, "Bash", "rm eval/metric.py"), proj).returncode == 2
    assert _run("hook_codex", "不是 json", proj).returncode == 2


def _agy(root, name, **args):
    return {"toolCall": {"id": "1", "name": name, "args": args}, "cwd": str(root), "conversationId": "abcdef12"}


def test_agy(proj):
    assert hook_agy.decide(_agy(proj, "edit_file", Path="eval/metric.py", Target="1", Replacement="2"))
    assert hook_agy.decide(_agy(proj, "write_to_file", TargetFile=str(proj / "eval" / "metric.py")))
    assert hook_agy.decide(_agy(proj, "write_file", Path=".agents/hooks.json", Content="{}"))
    assert hook_agy.decide(_agy(proj, "write_file", Content="没写路径"))
    assert hook_agy.decide(_agy(proj, "run_command", CommandLine="rm eval/metric.py"))
    assert hook_agy.decide(_agy(proj, "run_command", CommandLine="ls src")) is None


def test_agy_always_exit_zero_with_json(proj):
    for payload, deny in ((_agy(proj, "edit_file", Path="eval/metric.py"), True), ("坏 json", True),
                          (_agy(proj, "run_command", CommandLine="ls src"), False)):
        r = _run("hook_agy", payload, proj)
        assert r.returncode == 0 and (json.loads(r.stdout).get("decision") == "deny") is deny     # 非 0 退出会被 agy 放行


# ---------- agy 当主力：数压缩次数，满 3 次提醒交接 ----------
AGY = "99999999-2222-3333-4444-555555555555"


def _chat(tmp_path, n):
    f = tmp_path / "transcript.jsonl"
    rows = [{"step_index": 0, "type": "USER_INPUT", "content": '聊到 "type":"CHECKPOINT" 这个词不算'}] + \
        [{"step_index": i + 1, "type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction"} for i in range(n)]
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n半行{CHECKPOINT", encoding="utf-8")
    return str(f)


def _inv(proj, tmp_path, n, sid=AGY, **kw):
    return {"conversationId": sid, "workspacePaths": [str(proj)], "cwd": str(proj), "transcriptPath": _chat(tmp_path, n),
            "invocationNum": 0, "hookEventName": "PreInvocation", "lastUserInput": "继续", **kw}


def _msg(out):
    assert set(out) <= {"injectSteps"}                         # 多一个字段 agy 就整条不认
    return out["injectSteps"][0]["systemMessage"]["systemMessage"] if out else None


def test_agy_handoff_after_three_compactions(proj, tmp_path):
    from ar import hook_agy_session as h, session
    assert h.handle(_inv(proj, tmp_path, 2)) == {} and session.load_state(proj, AGY)["compactions"] == 2
    t = _msg(h.handle(_inv(proj, tmp_path, 3)))
    assert "压缩 3 次" in t and AGY in t and "ar-handoff.md" in t
    assert h.handle(_inv(proj, tmp_path, 3)) == {}             # 同一次不反复说
    assert "压缩 4 次" in _msg(h.handle(_inv(proj, tmp_path, 4)))
    session.update_state(proj, AGY, lambda s: s.update(handed_off="HO-1"))
    assert h.handle(_inv(proj, tmp_path, 5)) == {}


def test_agy_reviewer_not_reminded(proj, tmp_path, monkeypatch):
    from ar import collab, hook_agy_session as h, review, session
    monkeypatch.setattr(session, "exempt_list", lambda r: {"77777777-aaaa": {}})
    assert h.handle(_inv(proj, tmp_path, 3, sid="77777777-aaaa")) == {}
    review._remember_session(proj, "gemini", "88888888-bbbb")
    assert h.handle(_inv(proj, tmp_path, 3, sid="88888888-bbbb")) == {}
    rv = {"cli": "agy", "name": "gemini"}
    for cmd in (collab.command(rv, False, "x", tmp_path / "p.md", None, proj)[0], review._build(rv, "x", tmp_path / "p.md", None, proj)[0]):
        said = next(x for x in cmd if str(x).startswith(session.AGY_PROMPT))       # 开头的话改了，这里会报错
        assert h.handle(_inv(proj, tmp_path, 3, lastUserInput=said)) == {}
    assert h.handle(_inv(proj, tmp_path, 3, rootConversationId="66666666-cccc")) == {}      # 主对话派出的子对话
    monkeypatch.setenv("AR_REVIEWER", "1")
    assert h.handle(_inv(proj, tmp_path, 3)) == {}
    monkeypatch.delenv("AR_REVIEWER")
    assert h.handle(_inv(proj, tmp_path, 3, rootConversationId=AGY))


def test_agy_session_hook_never_fails(proj, tmp_path):
    project.update_state(lambda s: s.__setitem__("stage", "4"), proj)            # 子进程读真实的用户目录：避开「第一次使用」的介绍提醒
    for payload in ("坏 json", {}, _inv(proj, tmp_path, 3, transcriptPath=None), _inv(tmp_path, tmp_path, 3)):
        r = _run("hook_agy_session", payload, proj)
        assert r.returncode == 0 and json.loads(r.stdout) == {}, r
    r = _run("hook_agy_session", _inv(proj, tmp_path, 3), proj)
    assert "压缩 3 次" in _msg(json.loads(r.stdout)) and r.stdout.isascii()


def test_agy_hook_registered(proj):
    g = json.loads((proj / ".agents" / "hooks.json").read_text(encoding="utf-8"))["autoresearch-lock"]
    assert "ar.hook_agy_session" in g["PreInvocation"][0]["command"] and "PreToolUse" in g
