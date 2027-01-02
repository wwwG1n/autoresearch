"""交接后新打开的对话撞上额度上限：发现、等恢复、叫醒。聊天记录的格式取自真机。"""
import datetime as dt
import json
import time

import pytest

from ar import guard, quota, review, session
from ar.common import ARError
from ar.hook_pretooluse import decide
from test_session import OTHER, SID, _p, _ready, proj  # noqa: F401


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def c_limit(t, reset):
    return {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "timestamp": iso(t), "quotaLimits": {"resetsAt": reset}}


C_OK = {"type": "assistant", "message": {"content": [{"type": "text", "text": "好"}]}}
TAIL = {"type": "last-prompt"}


def write(p, *rows):
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return p


def test_limit_hit_formats(tmp_path):
    f, t = tmp_path / "t.jsonl", 1.8e9
    assert guard.limit_hit(write(f, C_OK, c_limit(t, t + 99), TAIL)) == {"at": t, "reset": t + 99}
    assert guard.limit_hit(write(f, c_limit(t, t + 99), C_OK)) is None                          # 之后又正常回答过
    assert guard.limit_hit(write(f, C_OK, {**C_OK, "isSidechain": True, "error": "rate_limit"})) is None
    err = "transport error (ResourceExhausted, HTTP 429): Individual quota reached. Resets in 4h41m23s.: RESOURCE_EXHAUSTED (code 429)"
    agy = {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "ERROR", "error": err, "created_at": iso(t)}
    assert guard.limit_hit(write(f, agy, {"type": "ERROR_MESSAGE", "source": "SYSTEM", "status": "DONE"})) == {"at": t, "reset": t + 16883}
    assert guard.limit_hit(write(f, {**agy, "error": "tool failed"})) is None
    assert guard.limit_hit(write(f, {"type": "event_msg", "timestamp": iso(t), "payload": {"type": "error", "codex_error_info": "usage_limit_exceeded"}}))["at"] == t
    assert guard.limit_hit(tmp_path / "none") is None and guard.limit_hit(None) is None


@pytest.fixture
def ho(proj, monkeypatch, tmp_path):  # noqa: F811
    p = _ready(proj)
    opened = []
    monkeypatch.setattr(session, "launch_command", lambda h, to: [to, h])
    monkeypatch.setattr(guard.shutil, "which", lambda x: x)
    monkeypatch.setattr(session, "open_terminal", lambda root, cmd, *a: opened.append(cmd) or 1)
    monkeypatch.setattr(guard, "_close", lambda g: opened.append("close"))
    monkeypatch.setattr(guard, "_gone", lambda g: False)
    main = quota.acting_main(proj)
    session.handoff_launch(proj, SID, p.stem)
    opened.clear()
    f = write(tmp_path / "new.jsonl", C_OK)

    def take():
        session.handoff_resume(proj, p.stem, OTHER)
        session.update_state(proj, OTHER, lambda st: st.update(transcript=str(f)))
    return type("H", (), {"root": proj, "id": p.stem, "opened": opened, "f": f, "take": staticmethod(take), "main": main})


def full(h, name=None, used=100.0, **kw):
    quota.record(h.root, name or h.main, {"5h": {"used": used, "reset": time.time() + 3600, **kw}})


def look(h, now=None):
    return guard.look(h.root, h.id, quota._load(h.root), now)


def test_taken_then_stuck_then_woken(ho):
    ho.take()
    now = time.time()
    assert look(ho)[0] == guard.OK
    write(ho.f, C_OK, c_limit(now - 7200, now + 3600))
    session.handoff_path(ho.root, ho.id).write_text(session.handoff_path(ho.root, ho.id).read_text(encoding="utf-8").replace(
        session.taken(ho.root, ho.id).split("，")[0], "2026-01-01T00:00:00+08:00"), encoding="utf-8")   # 早就接手了：不换别家，等
    full(ho)
    assert look(ho)[0] == guard.WAIT
    assert look(ho, now + 3601)[0] == guard.WAKE                                                # 到了恢复时间
    full(ho, used=3.0)
    assert look(ho)[0] == guard.WAKE                                                            # 换了账号，提前有额度了
    guard._put(ho.root, ho=ho.id, token="T")
    with review._exclusive(ho.root):                                                            # 它派出去的活还在跑：先不关窗口
        guard.run(ho.root, ho.id, "T", sleep=lambda s: guard._put(ho.root, token="X"))
        assert not ho.opened
    guard._put(ho.root, token="T")
    guard.run(ho.root, ho.id, "T", sleep=lambda s: pytest.fail("应该叫醒后就退出"))
    assert ho.opened[0] == "close" and ho.opened[1][:3] == ["claude", "--resume", OTHER] and "有额度了" in ho.opened[1][3]
    assert guard.load(ho.root)["wakes"] == 1
    guard.run(ho.root, ho.id, "T", sleep=lambda s: guard._put(ho.root, token="X"))               # 半小时内不重复叫
    assert len(ho.opened) == 2


def test_just_taken_switches_to_other(ho):
    ho.take()
    write(ho.f, C_OK, c_limit(time.time(), time.time() + 3600))
    full(ho)
    full(ho, "gemini", 5.0)
    what, _, to = look(ho)
    assert (what, to) == (guard.REOPEN, "gemini")
    guard._put(ho.root, ho=ho.id, token="T")
    guard.run(ho.root, ho.id, "T")
    assert ho.opened == ["close", ["gemini", ho.id]] and quota.acting_main(ho.root) == "gemini"
    assert not session.taken(ho.root, ho.id) and "已交接" in decide(_p("Bash", ho.root, sid=OTHER, command="ls"))
    session.handoff_resume(ho.root, ho.id, "77777777-2222-3333-4444-555555555555")


def test_never_taken(ho):
    now = time.time()
    assert look(ho)[0] == guard.OK
    full(ho)
    for n in ("codex", "gemini"):
        full(ho, n)
    assert look(ho, now + 900)[0] == guard.WAIT
    full(ho, used=1.0)
    assert look(ho, now + 900)[0] == guard.REOPEN
    guard._put(ho.root, ho=ho.id, wakes=2)
    assert look(ho, now + 900)[0] == guard.ASK                                                  # 不没完没了地开窗口


def test_hung_without_error_record(ho):
    ho.take()
    full(ho)
    guard._put(ho.root, ho=ho.id)
    now = time.time() + 60
    assert look(ho, now)[0] == guard.OK
    full(ho, used=1.0)
    assert look(ho, now + 600)[0] == guard.OK and look(ho, now + 3000)[0] == guard.WAKE


def test_stops_when_done_closed_or_replaced(ho, monkeypatch):
    never = lambda s: pytest.fail("应该已经退出")
    ho.take()
    guard._put(ho.root, ho=ho.id, token="T")
    guard.run(ho.root, ho.id, "别的", sleep=never)
    monkeypatch.setattr(guard, "_gone", lambda g: True)                                         # 用户自己关的，不再打开
    guard.run(ho.root, ho.id, "T", sleep=never)
    monkeypatch.setattr(guard, "_gone", lambda g: False)
    session.update_state(ho.root, OTHER, lambda st: st.update(handed_off="HO-20270101-000000"))
    guard.run(ho.root, ho.id, "T", sleep=never)
    session.update_state(ho.root, OTHER, lambda st: st.pop("handed_off"))
    monkeypatch.setattr(guard.sync, "inactive", lambda root: "在另一台电脑上")
    guard.run(ho.root, ho.id, "T", sleep=never)
    assert not ho.opened


def test_old_chat_can_watch_and_wake(ho):
    run = lambda c: decide(_p("Bash", ho.root, command=c))
    assert run(f"ar handoff alive {ho.id}") is None and run(f"ar handoff launch {ho.id} --again --to gemini") is None
    assert run(f"ar handoff alive {ho.id}; ls") and run("ls")
    assert decide(_p("SendMessage", ho.root, to="x", message="接着干")) is None
    assert decide(_p("SendMessage", ho.root, to="x", message=f"豁免 {OTHER}"))
    assert "再等等" in guard.alive(ho.root, ho.id)
    ho.take()
    assert "取消这个定时" in guard.alive(ho.root, ho.id)
    write(ho.f, c_limit(time.time() - 7200, time.time() - 60))
    assert "[叫醒它]" in guard.alive(ho.root, ho.id)


def test_close_only_own_window():
    import subprocess
    import sys
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        born = guard._born(p.pid)
        assert born and not guard._gone({"pid": p.pid, "born": born})
        guard._close({"pid": p.pid, "born": "另一个时间"})                                      # 编号被别的程序用了：不动它
        assert p.poll() is None
        with pytest.raises(ARError):
            guard._close({"pid": None})
        guard._close({"pid": p.pid, "born": born})
        assert p.wait(10) is not None
    finally:
        p.kill()
