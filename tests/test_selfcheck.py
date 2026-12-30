import json
import subprocess
import sys
import time
import types

import pytest

from ar import cli, hook_agy, hook_agy_session, hook_codex, hook_pretooluse, preflight, project, quota, selfcheck, session, wait
from ar.common import ARError

REAL = selfcheck.pending                                      # conftest 会把它换掉，这里要测真的
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    monkeypatch.setattr(selfcheck, "pending", REAL)
    monkeypatch.setattr(preflight, "check_power", lambda: [(preflight.OK, "本机不休眠", "")])
    monkeypatch.setattr(selfcheck.shutil, "which", lambda x: x)
    return root


def _main(root, name):
    project.update_state(lambda st: st.__setitem__("acting_main", name), root)


def _rows(root):
    return {n: (s, d) for s, n, d in selfcheck.run(root)[1]}


def test_hook_not_loaded_is_reported(proj):
    """对话开错文件夹：配置文件都在，但本对话没经过 hook，不能报成正常。"""
    r = _rows(proj)
    assert r["锁定拦截"][0] == selfcheck.FIX and "没有加载" in r["锁定拦截"][1]
    assert r["压缩满 3 次自动交接"][0] == selfcheck.FIX


@pytest.mark.parametrize("who", ["claude", "gemini", "codex"])
def test_hook_evidence(proj, who):
    _main(proj, who)
    if who == "gemini":
        hook_agy_session.handle({"conversationId": SID, "cwd": str(proj), "lastUserInput": "开工"})
        assert hook_agy.decide({"toolCall": {"name": "run_command", "args": {"CommandLine": "ar selfcheck"}}, "conversationId": SID, "cwd": str(proj)}) is None
    else:
        p = {"tool_name": "Bash", "tool_input": {"command": "python -m ar selfcheck"}, "session_id": SID, "cwd": str(proj)}
        assert (hook_codex if who == "codex" else hook_pretooluse).decide(p) is None
    r = _rows(proj)
    assert r["锁定拦截"][0] == r["压缩满 3 次自动交接"][0] == selfcheck.YES
    assert "主力登记" not in r
    assert r["在对话里说一声就豁免某个会话"][0] == (selfcheck.NO if who == "codex" else selfcheck.YES)
    assert _rows(proj)["锁定拦截"][0] == selfcheck.FIX          # 凭据只用一次，别的对话不能冒用


def test_agy_counter_missing_and_wrong_main(proj):
    hook_agy.decide({"toolCall": {"name": "run_command", "args": {"CommandLine": "ar selfcheck"}}, "conversationId": SID, "cwd": str(proj)})
    r = _rows(proj)                                           # 登记的主力是 claude，实际是 gemini
    assert "gemini" in r["主力登记"][1] and r["压缩满 3 次自动交接"][0] == selfcheck.FIX


def test_gate_and_recheck(proj, monkeypatch):
    from ar import models
    monkeypatch.setattr(models, "unconfirmed", lambda *a: None)
    with pytest.raises(ARError, match="selfcheck"):
        project.set_stage("0", proj)
    selfcheck.run(proj)
    assert project.set_stage("0", proj)["stage"] == "0"
    assert REAL(proj, project.load_state(proj)) is None
    _main(proj, "gemini")
    assert "换了" in REAL(proj, project.load_state(proj))
    assert any("功能检测" in x for x in preflight.status(proj))


def test_refresh_old_project(proj):
    """老项目：没有 agy 命令入口、没有数压缩次数的 hook、没有新命令。补上，但不动用户的内容。"""
    import shutil
    shutil.rmtree(proj / ".agents" / "skills")
    (proj / ".claude" / "commands" / "ar-todo.md").unlink()
    (proj / "待做.md").unlink()
    h = proj / ".agents" / "hooks.json"
    h.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
    c = proj / ".claude" / "commands" / "ar-status.md"
    c.write_text("---\ndescription: 用户改过\n---\n我的版本\n", encoding="utf-8")
    new = selfcheck.refresh(proj)
    assert {".agents/hooks.json", "/ar-todo", "待做.md", ".claude/commands/ar-todo.md"} <= set(new)
    d = json.loads(h.read_text(encoding="utf-8"))
    assert "mine" in d and "hook_agy_session" in str(d) and "我的版本" in c.read_text(encoding="utf-8")
    assert selfcheck.refresh(proj) == []


def test_agy_skills_match_commands(proj):
    import yaml
    cmds = {p.stem for p in (proj / ".claude" / "commands").glob("ar-*.md")}
    for n in cmds:
        t = (proj / ".agents" / "skills" / n / "SKILL.md").read_text(encoding="utf-8")
        m = yaml.safe_load(t.split("---")[1])
        assert m["name"] == n and m["description"] and f".claude/commands/{n}.md" in t


def test_quota_unknown_claude(proj):
    s, d = _rows(proj)["看 claude 的额度"]
    assert s == selfcheck.FIX and "自动读" in d
    quota.record(proj, "claude", {"5h": {"used": 10.0, "reset": None}})
    assert _rows(proj)["看 claude 的额度"][0] == selfcheck.YES


def _job(proj, run="R1"):
    (proj / "queue" / f"{run}.json").write_text(json.dumps({"job_id": run, "run_id": run}), encoding="utf-8")


def test_overdue_timers(proj):
    now = time.time()
    assert wait.overdue(proj) == []                           # 没实验在跑，不催
    _job(proj)
    assert len(wait.overdue(proj)) == 2
    wait.mark(proj, "ar-patrol")
    wait.mark(proj, "ar-speed")
    assert wait.overdue(proj) == [] and wait.overdue(proj, now + 29 * 60) == []
    late = wait.overdue(proj, now + 40 * 60)                  # 白天有实验在跑：20 分钟一次，超过 30 分钟就催
    assert len(late) == 1 and "应该每 20 分钟" in late[0] and len(wait.overdue(proj, now + 50 * 60)) == 2
    (proj / "runs" / "R1").mkdir(parents=True)
    (proj / "runs" / "R1" / "job.json").write_text('{"ended_at": "x"}', encoding="utf-8")
    assert wait.overdue(proj, now + 95 * 60) == []


def test_patrol_interval_follows_experiments(proj, capsys):
    from ar import cli, project
    t = time.time()
    assert "每 60 分钟" in wait.interval_note(proj)            # 白天没有实验
    wait.due(proj, t)
    assert "ar-patrol" not in wait.due(proj, t + 21 * 60)
    _job(proj)
    assert "每 20 分钟" in wait.interval_note(proj)            # 白天有实验在跑或排队
    assert "ar-patrol" in wait.due(proj, t + 22 * 60)
    cli.main(["patrol"])
    assert "[巡查间隔] 现在应该每 20 分钟" in capsys.readouterr().out
    (proj / "runs" / "R1").mkdir(parents=True, exist_ok=True)
    (proj / "runs" / "R1" / "job.json").write_text('{"ended_at": "x"}', encoding="utf-8")
    assert "每 60 分钟" in wait.interval_note(proj)            # 都跑完了
    project.update_state(lambda s: s.__setitem__("mode", "sleep"), proj)
    assert "每 20 分钟" in wait.interval_note(proj)
    (proj / "queue" / "bad.json").write_text("{", encoding="utf-8")
    assert "每 20 分钟" in wait.interval_note(proj)            # 队列文件坏了也不报错


def test_agy_is_nagged_once(proj):
    _job(proj)
    p = {"conversationId": SID, "cwd": str(proj), "lastUserInput": "继续"}
    t = hook_agy_session.handle(p)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "schedule" in t and "巡查" in t
    assert hook_agy_session.handle(p) == {}


def test_patrol_and_speed_mark(proj):
    assert cli.main(["patrol"]) == 0 and cli.main(["speed"]) == 0
    assert {"ar-patrol", "ar-speed"} <= set(wait._last(proj))


def test_mac_open_failure_is_reported(proj):
    ran = []
    ok = lambda c, **k: ran.append(c) or types.SimpleNamespace(returncode=0, stderr="")
    session._open_mac(proj, ["/x/agy", "-i", "it's 接手"], "gemini", "HO-1", _run=ok)
    p = proj / session.SESS_DIR / "open.command"
    assert ran == [["open", str(p)]] and p.read_bytes().startswith(b"#!/bin/bash\ncd ") and b"\r" not in p.read_bytes()
    with pytest.raises(ARError, match="HO-1"):                # 没打开要报错，旧会话才不会停手
        session._open_mac(proj, ["agy"], "gemini", "HO-1", _run=lambda c, **k: types.SimpleNamespace(returncode=1, stderr="denied"))


def test_mac_power(monkeypatch):
    monkeypatch.setattr(preflight, "sys", types.SimpleNamespace(platform="darwin"))
    def run(n):
        t = f"Battery Power:\n sleep   1\nAC Power:\n displaysleep 10\n sleep                {n} (sleep prevented by x)\n"
        return lambda *a, **k: types.SimpleNamespace(stdout=t.encode())
    assert preflight.check_power(run(0))[0][0] == preflight.OK
    s, _, d = preflight.check_power(run(15))[0]
    assert s == preflight.WARN and "15 分钟" in d
    assert preflight.check_power(lambda *a, **k: types.SimpleNamespace(stdout=b""))[0][0] == preflight.WARN


def test_gpu_why():
    d = preflight._gpu_why("PY_OK=True\nFailed to initialize NVML: Driver/library version mismatch\nDISK 1 1")
    assert "mismatch" in d and "管理员" in d and "enabled" in d
    assert "管理员" not in preflight._gpu_why("PY_OK=True")


def test_reviewer_cannot_run(proj, monkeypatch):
    monkeypatch.setenv("AR_REVIEWER", "1")
    assert cli.main(["selfcheck"]) == 2


def test_hook_process_end_to_end(proj):
    """真起 hook 进程，再真跑命令。"""
    p = {"tool_name": "Bash", "tool_input": {"command": "ar selfcheck"}, "session_id": SID, "cwd": str(proj)}
    r = subprocess.run([sys.executable, "-m", "ar.hook_pretooluse"], input=json.dumps(p), text=True, capture_output=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert _rows(proj)["锁定拦截"][0] == selfcheck.YES
