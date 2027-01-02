"""后台盯守：没事不叫、同一件事只叫一次、没额度时不白叫。"""
import json
import time

import pytest

from ar import cli, external, remote, selfcheck, session, wait, watch
from ar.common import ARError
from test_external import P, _scan, env  # noqa: F401
from test_gate import proj as gproj  # noqa: F401
from test_guard import C_OK, c_limit, write
from test_remote_sleep import base, root  # noqa: F401

QUIET = {"idle_gpus": [], "pending": [], "idle_with_queue": False}


@pytest.fixture
def calm(env, monkeypatch):  # noqa: F811
    """一切正常：没有空卡、没有排队。"""
    now = {**base(), **QUIET}
    monkeypatch.setattr(remote, "status", lambda r, s: now)
    monkeypatch.setattr(watch, "_me", lambda r: "sess-0001")
    return env, now


def test_quiet_then_one_wake_per_event(calm):
    r, now = calm
    st, t = {}, time.time()
    assert watch.scan(r, st, t) == [] and watch.scan(r, st, t + 300) == []
    now["failed"] = [{"job_id": "E1_s0", "result": "oom", "detail": "x"}]
    got = watch.scan(r, st, t + 600)
    assert len(got) == 1 and "E1_s0 失败" in got[0] and "→" in got[0]
    assert watch.scan(r, st, t + 900) == []


def test_same_problem_with_new_numbers_is_not_news(calm):
    r, now = calm
    st, t = {}, now["ts"]

    def run(h):
        now["running"] = [{"job_id": "E2_s0", "gpu_index": [0], "started_ts": t - h * 3600, "est_hours": 1, "util_avg": 90}]
        return watch.scan(r, st, t + h)
    assert any("E2_s0 已跑" in x for x in run(2))
    assert run(2.5) == []
    st["told"] = {k: v - watch.FORGET - 9 for k, v in st["told"].items()}
    now["running"] = []
    watch.scan(r, st, t + 3)
    assert st["told"] == {}                                   # 消失很久的忘掉，再出现算新的


def test_flaky_needs_three_strikes(calm, monkeypatch):
    r, _ = calm

    def down(*a):
        raise ARError("连不上")
    monkeypatch.setattr(remote, "status", down)
    st, t = {}, time.time()
    assert [len(watch.scan(r, st, t + i)) for i in range(4)] == [0, 0, 1, 0]


def test_external_events(calm, monkeypatch):
    r, _ = calm
    x = external.add(r, remote.servers(r)[0]["name"], "/data/proj", "自己的调度", "/w.log", news="考完")
    with pytest.raises(ARError, match="正则"):
        external.add(r, remote.servers(r)[0]["name"], "/data/proj", "x", news="(")

    def see(n=3, tail=(), hits=(), mins=1):
        monkeypatch.setattr(external, "probe", _scan({x: {"n": n, "procs": [P], "log": {"file": "/w.log", "min": mins, "tail": list(tail), "hits": list(hits)}}}))
        return watch.scan(r, st, t)
    st, t = {}, time.time()
    assert see(hits=["N001 考完"]) == []                       # 第一次看到的是旧消息
    got = see(hits=["N001 考完", "N002 考完"])
    assert len(got) == 1 and "N002" in got[0]
    assert "报错" in see(hits=["N002 考完"], tail=["RuntimeError: boom"])[0]
    assert "跑完了还是挂了" in see(n=0)[0] and see(n=0) == []


def test_idle_card_of_external_scheduler(calm, monkeypatch):
    r, _ = calm
    x = external.add(r, remote.servers(r)[0]["name"], "/data/proj", "自己的调度")

    def down(*a):
        raise ARError("没部署")
    monkeypatch.setattr(remote, "status", down)
    monkeypatch.setattr(external, "probe", _scan({x: {"n": 1, "procs": [P], "log": None}}))
    st, t = {}, time.time()
    assert watch.scan(r, st, t) == []
    assert ["卡 1 空了" in y for y in watch.scan(r, st, t + 1900)] == [True]


def test_deep_check_every_50_minutes(calm, monkeypatch):
    r, _ = calm
    monkeypatch.setattr(wait, "busy", lambda root: True)
    st, t = {}, time.time()
    assert watch.scan(r, st, t) == [] and watch.scan(r, st, t + 49 * 60) == []
    assert "全面检查" in watch.scan(r, st, t + 51 * 60)[0] and watch.scan(r, st, t + 60 * 60) == []
    assert "全面检查" in watch.scan(r, st, t + 102 * 60)[0]


def test_deep_check_in_sleep_even_without_jobs(calm):
    from ar import project
    r, _ = calm
    st, t = {}, time.time()
    watch.scan(r, st, t)
    assert not any("全面检查" in x for x in watch.scan(r, st, t + 51 * 60))      # 白天没有实验，不白叫
    project.update_state(lambda s: s.update(mode="sleep"), r)
    watch.scan(r, st, t + 60 * 60)
    assert any("全面检查" in x for x in watch.scan(r, st, t + 111 * 60))


def test_run_holds_while_out_of_quota(calm, monkeypatch, tmp_path):
    r, _ = calm
    f, t = tmp_path / "t.jsonl", time.time()
    write(f, C_OK, c_limit(t, t + 3600))
    session.update_state(r, "sess-0001", lambda s: s.update(transcript=str(f)))
    monkeypatch.setattr(watch, "scan", lambda root, st, now: [] if st.get("x") else st.update(x=1) or ["卡空了"])
    naps = []

    def nap(s):
        naps.append(s)
        if len(naps) == 2:
            write(f, C_OK, c_limit(t - 9999, t - 100))        # 到了恢复时间
    got = watch.run(r, sleep=nap)
    assert len(naps) == 2 and "恢复了" in got[0] and got[1] == "卡空了"
    assert not watch.on(r)                                    # 结束了就不能说还在盯


def test_only_one_watcher_and_handover(calm, monkeypatch):
    r, _ = calm
    monkeypatch.setattr(watch, "scan", lambda *a: [])
    assert watch.run(r, minutes=0.001, sleep=lambda s: time.sleep(0.1)) is None and watch.on(r)
    d = watch.load(r)
    watch._save(r, {**d, "pid": 1, "born": "b"})
    from ar import guard
    monkeypatch.setattr(guard, "_born", lambda pid: "b")
    with pytest.raises(ARError, match="已经有一个"):
        watch.run(r)

    def other(s):
        watch._save(r, {**watch.load(r), "token": "别的对话"})
    monkeypatch.setattr(watch, "_me", lambda root: "sess-0002")       # 新对话可以直接接过来
    assert watch.run(r, sleep=other) == []


def test_broken_scan_is_reported(calm, monkeypatch):
    r, _ = calm

    def boom(*a):
        raise ValueError("坏了")
    monkeypatch.setattr(watch, "scan", boom)
    naps = []
    assert "连续 3 次" in watch.run(r, sleep=naps.append)[0] and len(naps) == 2


def test_commands_and_reminder(calm, monkeypatch, capsys):
    r, _ = calm
    assert "没有程序在盯" in wait.interval_note(r) and "ar watch" in selfcheck.TIMERS["claude"]
    monkeypatch.setattr(watch, "scan", lambda *a: ["卡空了"])
    for c, again in (["watch"], "ar watch 放后台"), (["wait", "--minutes", "1"], "再运行 ar wait"):
        assert cli.main(c) == 0
        out = capsys.readouterr().out
        assert "卡空了" in out and again in out
    monkeypatch.setattr(watch, "scan", lambda *a: [])
    assert cli.main(["wait", "--minutes", "0.001"]) == 0 and "还没有要处理的事" in capsys.readouterr().out
    assert "后台程序在盯" in wait.interval_note(r)


def test_remote_log_scan(tmp_path):
    """服务器上的脚本：挑出日志里符合要求的行。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("gpuscan", external.SCAN)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    f = tmp_path / "a.log"
    f.write_text("N1 done\n" + "step\n" * 3000 + "N2 done\nend\n", encoding="utf-8")
    assert m.last_log(str(f), "N\\d+ done")["hits"] == ["N1 done", "N2 done"]
    assert m.last_log(str(f))["hits"] == [] and m.last_log(str(f))["tail"][-1] == "end"
