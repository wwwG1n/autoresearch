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
        down.n = getattr(down, "n", 0) + 1
        raise ARError(f"连不上 {'abcdefgh'[down.n % 8]}")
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
        return watch.scan(r, st, t + late)
    st, t, late = {}, time.time(), 0
    assert see(hits=["N001 考完"]) == []                       # 第一次看到的是旧消息
    got = see(hits=["N001 考完", "N002 考完"])
    assert len(got) == 1 and "N002" in got[0]
    assert see(hits=["N009 考完"]) != [] and see(hits=["N001 考完", "N002 考完"]) == []       # 几份日志轮流更新，看过的不再叫
    assert see(tail=["RuntimeError: boom"]) == [] and see(tail=["接着算"]) == []              # 自己处理了的报错不叫
    assert see(tail=["RuntimeError: boom"]) == [] and "停在报错" in see(tail=["RuntimeError: boom"])[0]
    assert see(n=0) == []                                     # 两个任务之间断一下很正常
    late = 660
    assert "跑完了还是挂了" in see(n=0)[0] and see(n=0) == []


def test_quiet_log_is_fine_while_card_is_busy(calm, monkeypatch):
    r, _ = calm
    s = remote.servers(r)[0]["name"]
    x = external.add(r, s, "/data/proj", "自己的调度", "/w.log")

    def see(util, mins):
        job = {"id": x, "what": "自己的调度", "server": s, "n": 1, "wait": None, "log_min": mins, "gpu": [1], "tail": [], "hits": []}
        card = {"server": s, "gpu": 1, "util": util, "used": 9000, "others": False}
        monkeypatch.setattr(external, "look", lambda root: {"jobs": [job], "strange": [], "failed": [], "cards": [card], "active": True})
        st = {}
        return watch.scan(r, st, 1e9) + watch.scan(r, st, 1e9 + 300)
    assert see(90, 300) == [] and see(0, 50) == []
    assert "卡也没在算" in see(0, 61)[0]


def test_own_scheduler_never_reports_empty_queue(calm):
    """项目自己派活：框架的队列永远是空的，不能一见空卡就叫。没登记的照样叫，卡号变了不再叫。"""
    r, now = calm
    s, t = remote.servers(r)[0]["name"], now["ts"]
    now["idle_gpus"] = [0, 1]
    st = {}
    assert watch.scan(r, st, t) == []                         # 任务交接的空当，再看一次
    got = watch.scan(r, st, t + 300)
    assert len(got) == 1 and "队列空了" in got[0] and "ar external add" in got[0]
    now["idle_gpus"] = [1]
    assert watch.scan(r, st, t + 600) == [] and watch.scan(r, st, t + 2100) == []
    external.add(r, s, "/data/proj", "自己的调度")
    st = {}
    assert not any("空" in y for i in (0, 300, 2400) for y in watch.scan(r, st, t + i))


def test_soft_ones_ride_along_with_another_wake(calm):
    r, now = calm
    st, t = {}, now["ts"]
    now.update(idle_gpus=[0], failed=[{"job_id": "E1_s0", "result": "oom", "detail": "x"}])
    got = watch.scan(r, st, t)
    assert len(got) == 2 and "失败" in "".join(got) and "队列空了" in "".join(got)
    assert watch.scan(r, st, t + 300) == []


def test_one_wake_for_slow_jobs_of_the_same_group(calm):
    r, now = calm
    for i in (0, 1):
        (r / "queue" / f"E5_s{i}.json").write_text(json.dumps({"job_id": f"E5_s{i}", "run_id": f"E5_s{i}", "proposal": "E5.md"}), encoding="utf-8")
    st, t = {}, now["ts"]

    def run(i, at):
        now["running"] = [{"job_id": f"E5_s{i}", "gpu_index": [0], "started_ts": t - 7200, "est_hours": 1, "util_avg": 90, "attempt": 2}]
        return watch.scan(r, st, t + at)
    assert len(run(0, 0)) == 2                                # 超时、重启过
    assert run(1, 300) == [] and run(1, 600) == []


def test_old_jobs_of_adopted_project_do_not_wake(calm, monkeypatch):
    from ar import adopt
    r, _ = calm
    monkeypatch.setattr(adopt, "reminders", lambda root: ["旧任务"])
    assert watch.scan(r, {}, time.time()) == []


def test_results_of_failed_or_stopped_jobs_are_not_new_results(calm, monkeypatch):
    r, now = calm
    now["failed"] = [{"job_id": "E1_s0", "run_id": "E1_s0", "result": "stopped"}]
    monkeypatch.setattr(remote, "pull", lambda root, s: ["E1_s0"])
    assert watch.scan(r, {}, time.time()) == []
    monkeypatch.setattr(remote, "pull", lambda root, s: ["E1_s0", "E1_s1"])
    got = watch.scan(r, {}, time.time())
    assert len(got) == 1 and "新结果 E1_s1，" in got[0]


def test_unregistered_folder_asked_once_a_day(calm, monkeypatch):
    r, _ = calm
    st, t = {}, time.time()

    def see(cmd, at):
        monkeypatch.setattr(external, "probe", _scan(unknown=[{**P, "cmd": cmd}]))
        return watch.scan(r, st, t + at)
    assert see("python a.py --lr 1", 0) == [] and "--not-mine" in see("python a.py --lr 2", 300)[0]
    assert see("python a.py --lr 3", 600) == [] and see("python b.py", 4 * 3600) == [] and see("python b.py", 4 * 3600 + 300) == []


def test_register_again_updates_the_same_entry(calm):
    r, _ = calm
    s = remote.servers(r)[0]["name"]
    x = external.add(r, s, "/data/proj", "调度", "/w.log", news="考完")
    assert external.add(r, s, "/data/proj", "调度", wait=180) == x
    got = external.items(r)
    assert len(got) == 1 and got[x]["wait"] == 180 and got[x]["log"] == "/w.log" and got[x]["news"] == "考完"
    with pytest.raises(ARError, match="--wait"):
        external.add(r, s, "/data/proj", "调度", wait=0)


def test_idle_card_of_external_scheduler(calm, monkeypatch):
    r, _ = calm
    x = external.add(r, remote.servers(r)[0]["name"], "/data/proj", "自己的调度")

    def down(*a):
        raise ARError("没部署")
    monkeypatch.setattr(remote, "status", down)
    monkeypatch.setattr(external, "probe", _scan({x: {"n": 1, "procs": [P], "log": None}}))
    st, t = {}, time.time()
    assert watch.scan(r, st, t) == []
    got = {m: watch.scan(r, st, t + m * 60) for m in range(25, 126, 25)}
    assert [m for m, x in got.items() if any("的卡 1 空了" in y for y in x)] == [125]      # 它在想下一步，空一会儿正常
    assert not any("空了" in y for y in watch.scan(r, st, t + 7600))
    assert not any("空了" in y for y in watch.scan(r, {"idle": {f"{remote.servers(r)[0]['name']} 1": t}, "looked": t}, t + 9000))      # 中间没看过，不能说一直空着


def test_deep_check_every_50_minutes(calm, monkeypatch):
    r, _ = calm
    monkeypatch.setattr(wait, "busy", lambda root: True)
    st, t = {}, time.time()
    assert watch.scan(r, st, t) == [] and watch.scan(r, st, t + 49 * 60) == []
    assert "全面检查" in watch.scan(r, st, t + 51 * 60)[0] and watch.scan(r, st, t + 60 * 60) == []
    assert "全面检查" in watch.scan(r, st, t + 102 * 60)[0]


def test_other_wake_postpones_deep_check(calm, monkeypatch):
    r, _ = calm
    monkeypatch.setattr(wait, "busy", lambda root: True)
    t = time.time()
    st = {"busy_since": t, "woke": t + 40 * 60}
    assert watch.scan(r, st, t + 51 * 60) == []
    assert "全面检查" in watch.scan(r, st, t + 91 * 60)[0]
    st = {"busy_since": t, "woke": t + 149 * 60}
    assert "全面检查" in watch.scan(r, st, t + 151 * 60)[0]    # 一直有别的事也不能总不查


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
