"""P0-6 本地侧和 P0-7：不联网，用假的 ssh。"""
import datetime as dt
import io
import json
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from ar import gate, locks, preflight, project, proposal, remote, sleep
from ar.common import ARError, load_yaml, save_yaml
from test_gate import _runner, proj as gproj  # noqa: F401
from test_proposal_lessons import fill

S = {"name": "s1", "ssh": "h", "gpus": [0, 1]}


@pytest.fixture
def root(gproj):  # noqa: F811
    save_yaml(gproj / "config" / "servers.yaml", {"remote_name": "demo", "servers": [S]})
    (gproj / "CLAIMS.yaml").write_text("claims:\n- id: C1\n", encoding="utf-8")
    return gproj


# ---------- ssh ----------
def _ssh(results):
    it = iter(results)
    return lambda *a, **k: next(it)


def R(rc, out=b"", err=b""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def test_ssh_retries_only_connection_errors(monkeypatch):
    monkeypatch.setattr(remote.time, "sleep", lambda s: None)
    assert remote.ssh(S, "x", run=_ssh([R(255, err=b"Connection closed by h"), R(0, b"ok")])) == b"ok"
    with pytest.raises(ARError, match="免密"):
        remote.ssh(S, "x", run=_ssh([R(255, err=b"Permission denied (publickey)")]))
    with pytest.raises(ARError, match="boom"):
        remote.ssh(S, "x", run=_ssh([R(1, err=b"boom")]))


def test_chinese_project_needs_remote_name(root):
    save_yaml(root / "config" / "servers.yaml", {"remote_name": "项目", "servers": [S]})
    with pytest.raises(ARError, match="remote_name"):
        remote.remote_name(root)


# ---------- 代码快照 ----------
def test_bundle_needs_prerun_and_has_manifest(root):
    with pytest.raises(ARError, match="跑前审查"):
        remote.code_bundle(root)
    (root / "src" / "run.sh").write_bytes(b"echo 1\r\necho 2\r\n")
    assert gate.prerun(root, runner=_runner())["passed"]
    code, mh, data = remote.code_bundle(root)
    import hashlib
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        files = {m.name: t.extractfile(m).read() for m in t.getmembers()}
    man = files.pop("manifest.json")
    assert hashlib.sha256(man).hexdigest() == mh
    assert json.loads(man) == {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    assert b"\r" not in files["src/run.sh"] and "STATE.yaml" not in files


# ---------- 入队 ----------
def jobs(root, p, **kw):
    return remote.make_jobs(root, p, "E001", kw.pop("cmd", "python t.py --seed {seed}"), **{"hours": 1, "seeds": [0], **kw})


def test_make_jobs_limits(root):
    p = fill(root, "E001", gpu=2, status="approved", seeds=2, seed_rule="B3")
    assert [j["seed"] for j in jobs(root, p, seeds=[0, 1])] == [0, 1]
    for kw, msg in (({"seeds": [0, 1, 2]}, "批准了 2"), ({"seeds": [0, 1], "cmd": "x"}, "占位")):
        with pytest.raises(ARError, match=msg):
            jobs(root, p, **kw)
    with pytest.raises(ARError, match="不在立项单"):
        remote.make_jobs(root, p, "E009", "x", hours=1, seeds=[0])
    assert jobs(root, p, hours=500)                                # 不设算力预算


def test_unaligned_night_only_planned(root):
    p = fill(root, "E001", gpu=2, status="approved")
    project.update_state(lambda s: s.update(mode="sleep", sleep={"aligned": False}), root)
    with pytest.raises(ARError, match="没有对齐"):
        jobs(root, p)


def test_enqueue_tolerates_retry_duplicate(root, monkeypatch):
    p = fill(root, "E001", gpu=2, status="approved")
    monkeypatch.setattr(remote, "push_code", lambda r, s: ("fp", "mh"))

    def wd(r, s, args, stdin=None, **k):
        raise ARError(f"错误：任务 {json.loads(stdin)['job_id']} 已存在（pending），不能重复提交")
    monkeypatch.setattr(remote, "wd", wd)
    js = remote.enqueue(root, S, p, "E001", "python t.py", hours=1, seeds=[0])
    assert (root / "queue" / f"{js[0]['job_id']}.json").exists() and js[0]["disk_gb"] == 2
    assert proposal.load(p)[0]["status"] == "running" and proposal.can_enqueue(root, p) == []


def test_pull_rejects_escaping_paths(root, monkeypatch):
    (root / "queue" / "J.json").write_text(json.dumps({"run_id": "R1", "proposal": "E001.md"}), encoding="utf-8")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for n in ("R1/job.json", "R1/../../evil.txt"):
            ti = tarfile.TarInfo(n)
            ti.size = 2
            t.addfile(ti, io.BytesIO(b"{}"))
    monkeypatch.setattr(remote, "status", lambda r, s: {"done": [{"run_id": "R1"}, {"run_id": "别人的"}], "failed": []})
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: buf.getvalue())
    assert remote.pull(root, S) == ["R1"]
    assert (root / "runs" / "R1" / "job.json").exists() and not (root / "evil.txt").exists()


# ---------- 巡查判断 ----------
def base(**kw):
    return {"alive": True, "age_sec": 5, "ts": 10000.0, "gpus": [{}], "idle_gpus": [], "pending": [], "running": [],
            "failed": [], "disk": {"free_pct": 50, "free_gb": 900, "total_gb": 1800}, "pending_hours": 0, **kw}


def kinds(st, **kw):
    return {f["kind"] for f in sleep.analyse(st, **{"seen_failed": set(), "sleep_hours": None, **kw})}


JOB = {"job_id": "J", "gpu_index": [0], "started_ts": 10000.0 - 7200, "est_hours": 1, "util_avg": 30, "quiet_min": 40}


@pytest.mark.parametrize("st,want", [
    (base(running=[{**JOB, "util_avg": 90, "est_hours": 3, "quiet_min": 1}]), set()),
    (base(alive=False), {"watchdog_dead"}), (base(age_sec=9999), {"watchdog_stale"}),
    (base(running=[JOB]), {"low_util", "overtime", "stall"}),
    (base(idle_gpus=[1], idle_with_queue=True, pending=["a"], waiting={"a": "磁盘"}), {"idle_with_queue"}),
    (base(idle_gpus=[1]), {"queue_empty"}),
    (base(failed=[{"job_id": "F", "result": "oom"}]), {"failed"}),
    (base(failed=[{"job_id": "F", "result": "stopped"}]), set()),
    (base(disk={"free_pct": 3, "free_gb": 1}), {"disk_low"}),
    (base(disk={"free_pct": 1.7, "free_gb": 60, "total_gb": 3600}), {"disk_low"}),     # 3.6 TB 剩 60 GB
    (base(disk={"free_pct": 5.6, "free_gb": 200, "total_gb": 3600}), set()),           # 剩 200 GB：只要求 100 GB
])
def test_analyse(st, want):
    assert kinds(st) == want


def test_analyse_seen_and_short_queue():
    assert kinds(base(failed=[{"job_id": "F", "result": "oom"}]), seen_failed={"F"}) == set()
    assert "queue_short" in kinds(base(running=[{**JOB, "est_hours": 3, "util_avg": 90, "quiet_min": 0}]), sleep_hours=8)


def test_patrol_restarts_dead_watchdog_and_survives_unreachable(root, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "status", lambda r, s: base(alive=False))
    monkeypatch.setattr(remote, "wd", lambda r, s, a, *x, **k: calls.append(a) or "看门狗已启动")
    monkeypatch.setattr(remote, "pull", lambda r, s: [])
    assert "restarted" in sleep.patrol(root)["servers"]["s1"] and calls == ["start"]

    def down(r, s):
        raise ARError("连不上")
    monkeypatch.setattr(remote, "status", down)
    assert sleep.patrol(root)["servers"]["s1"]["findings"][0]["kind"] == "unreachable"


# ---------- 睡眠 ----------
def _brief(root):
    p = sleep.new_brief(root)
    t = p.read_text(encoding="utf-8")
    for x in sleep.BRIEF_SECTIONS:
        t = t.replace(f"## {x}\n", f"## {x}\n写好的内容\n")
    t = t.replace("- 我的理解：", "- 我的理解：主线不变").replace("- 人的确认：", "- 人的确认：对")
    p.write_text(t, encoding="utf-8")
    sleep.put_disk_section(p, "- s1：结论：够\n\n总结论：够")


def test_sleep_needs_brief_then_report(root, monkeypatch):
    with pytest.raises(ARError, match="睡前对齐"):
        sleep.enter(root, "08:00", True)
    sleep.new_brief(root)
    with pytest.raises(ARError, match="主线和目标"):
        sleep.enter(root, "08:00", True)
    p = sleep.new_brief(root)
    t = p.read_text(encoding="utf-8")
    for x in sleep.BRIEF_SECTIONS:
        t = t.replace(f"## {x}\n", f"## {x}\n写好的内容\n")
    t = t.replace("- 我的理解：", "- 我的理解：主线不变").replace("- 人的确认：", "- 人的确认：对")
    p.write_text(t, encoding="utf-8")
    with pytest.raises(ARError, match="磁盘"):                       # 没生成磁盘一节不能睡
        sleep.enter(root, "08:00", True)
    _brief(root)
    sl = sleep.enter(root, "08:00", True)
    assert 0 < sleep.hours_until(sl["wake_at"]) <= 24
    sleep.decide(root, "F1 失败", "重跑", "日志 OOM")
    now = dt.datetime.now().astimezone()
    monkeypatch.setattr(remote, "status", lambda r, s: base(done=[{"job_id": "D1", "ended_at": (now + dt.timedelta(minutes=1)).isoformat(), "hours": 1}],
                                                            failed=[{"job_id": "OLD", "ended_at": "2020-01-01T00:00:00+08:00", "result": "oom"}]))
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: b"")
    monkeypatch.setattr(remote, "wd", lambda *a, **k: "")
    txt = sleep.wake(root).read_text(encoding="utf-8")
    assert "D1" in txt and "OLD" not in txt and "重跑" in txt
    assert load_yaml(root / "STATE.yaml")["mode"] == "day"


def test_gpu_table():
    t0 = dt.datetime(2026, 12, 17, 0, 0).astimezone()
    rows = []
    for i, (util, mb, job, pend) in enumerate([(90, 5000, "J", 1)] * 6 + [(0, 0, "", 2)] * 6 + [(0, 0, "", 0)]):
        rows.append(f"{(t0 + dt.timedelta(minutes=10 * i)).isoformat()},0,{util},11000,{mb},{job},{pend}")
    o = sleep.gpu_table("\n".join(["表头", *rows, "坏行"]), t0.timestamp(), t0.timestamp() + 1e6)[0]
    assert o["ours_h"] == 1.0 and o["idle_queued_h"] == 1.0 and o["idle_h"] == 0 and o["util"] == 45


def test_disk_sets_never_drop_cited(root):
    p = fill(root, "E001", status="killed")
    for r in ("R1", "R2"):
        (root / "queue" / f"{r}.json").write_text(json.dumps({"run_id": r, "proposal": p.name}), encoding="utf-8")
    (root / "leaderboard.md").write_text("| R2 |", encoding="utf-8")
    assert sleep.disk_sets(root) == (["R1"], ["R2"])


# ---------- P0-7 ----------
def test_hook_selfcheck(root):
    assert preflight.check_hook(root)[0][0] == preflight.OK
    p = root / ".claude" / "settings.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "no-such-python"
    p.write_text(json.dumps(d), encoding="utf-8")
    assert preflight.check_hook(root)[0][0] == preflight.FAIL


def test_preflight_servers(root, monkeypatch):
    # 3.6 TB 的盘剩 60 GB：门槛 min(360, 100) = 100 GB，要警告
    good = b"Welcome to Ubuntu\nPY_OK=True\n/usr/bin/setsid\n0, 24576, 4000\n1, 24576, 24000\nDISK 3515625000 58593750\n"   # 带登录欢迎语
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: good)
    r = preflight.check_servers(root)
    assert [x[0] for x in r] == [preflight.OK, preflight.WARN] and "低于门槛 100.0 GB" in r[1][2]
    # 同一块盘剩 200 GB（只占 5.6%）：按旧的 10% 规则会报警，新规则只要求 100 GB，不报
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: good.replace(b"58593750", b"195312500"))
    assert [x[0] for x in preflight.check_servers(root)] == [preflight.OK]
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: good.replace(b"1, 24576, 24000\n", b""))
    assert preflight.check_servers(root)[0][0] == preflight.FAIL


def test_power():
    r = lambda ac: lambda *a, **k: SimpleNamespace(stdout=b"min: 0x00000000\r\nAC: 0x%08x\r\nDC: 0x00000384\r\n" % ac)
    import os
    if os.name == "nt":
        assert preflight.check_power(r(0))[0][0] == preflight.OK
        assert preflight.check_power(r(1800))[0][0] == preflight.WARN


def test_status_and_commands(root, monkeypatch):
    monkeypatch.setattr(remote, "status", lambda r, s: base())
    fill(root, "E001", gpu=30, status="awaiting_human")
    txt = "\n".join(preflight.status(root))
    assert "E001 等你批准" in txt and "看门狗在跑" in txt
    for c in ("start", "status", "sleep", "wake", "help", "patrol"):
        assert (root / ".claude" / "commands" / f"ar-{c}.md").exists()


# ---------- 第三轮审查补充 ----------
def test_failed_reported_even_when_gpu_query_fails():
    assert {"gpu_query", "failed"} <= kinds(base(error="gpu_query_failed: x", failed=[{"job_id": "F", "result": "disk_full"}]))


def test_short_queue_counts_multi_gpu_jobs():
    two = {**JOB, "gpu_index": [0, 1], "est_hours": 9, "started_ts": 10000.0, "util_avg": 90, "quiet_min": 0}
    assert "queue_short" not in kinds(base(running=[two]), sleep_hours=8.5)


def test_kill_failed_reported():
    calc = {**JOB, "util_avg": 90, "est_hours": 3, "zero_util_min": 0}
    assert "stall" not in kinds(base(running=[calc]))         # 卡还在算，只是隔很久才写日志
    assert "stall" in kinds(base(running=[{**calc, "shared": True}])) and "stall" in kinds(base(running=[{**calc, "quiet_min": 130}]))
    assert "kill_failed" in kinds(base(running=[{**JOB, "util_avg": 90, "est_hours": 3, "quiet_min": 0, "kill_failed": "停不掉"}]))


def test_remote_commands_check_owner(root, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "ssh", lambda s, cmd, *a, **k: seen.append(cmd) or b"{}")
    remote.status(root, S)
    pid = remote.project_id(root)
    assert "AR_OWNER_MISMATCH" in seen[-1] and pid in seen[-1] and seen[-1].index(pid) < seen[-1].index("watchdog.py")
    other = project.update_state(lambda s: s.__setitem__("created", "2000-01-01T00:00:00+08:00"), root)
    assert other and remote.project_id(root) != pid


def test_deploy_claims_directory_first(root, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "ssh", lambda s, cmd, *a, **k: seen.append(cmd) or b'{"alive": false}')
    remote.deploy(root, S)
    assert "/.wd/owner" in seen[0] and "AR_OWNER_MISMATCH" in seen[0] and "tar xf" in seen[1]


def test_permissions_check(root, tmp_path):
    home = tmp_path / "home"
    assert preflight.check_permissions(root, home)[0][0] == preflight.WARN
    (root / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {"allow": ["Bash(ar:*)"]}}), encoding="utf-8")
    assert preflight.check_permissions(root, home)[0][0] == preflight.OK


def test_gpu_table_counts_edge_gaps():
    since = dt.datetime(2026, 1, 1, 0, 0).timestamp()
    rows = "\n".join(f"2026-01-01T00:{m:02d}:00+00:00,0,90,1000,0,J,0" for m in range(0, 60))
    rows = "\n".join(f"{dt.datetime.fromtimestamp(since + 60 * m).astimezone().isoformat()},0,90,1000,0,J,0" for m in range(60))
    o = sleep.gpu_table(rows, since, since + 8 * 3600)[0]
    assert 6.9 < o["gap_h"] < 7.1 and 0.9 < o["ours_h"] < 1.1


def test_low_util_needs_warmup():
    fresh = {**JOB, "started_ts": 10000.0 - 60, "util_avg": 0, "quiet_min": 0, "est_hours": 3}
    assert "low_util" not in kinds(base(running=[fresh]))
    assert "stall" in kinds(base(running=[{**fresh, "zero_util_min": 45}]))


# ---------- Gemini 第三轮审查补充（第二批） ----------
def test_seeds_counted_across_enqueues(root, monkeypatch):
    p = fill(root, "E001", gpu=4, status="approved", seeds=2, seed_rule="B3")
    monkeypatch.setattr(remote, "local_jobs", lambda r: [{"proposal": "E001.md", "exp_id": "E001", "seed": 0, "run_id": "a",
                                                          "gpus": 1, "est_hours": 0.1},
                                                         {"proposal": "E001.md", "exp_id": "E001", "seed": 1, "run_id": "b",
                                                          "gpus": 1, "est_hours": 0.1}])
    remote.make_jobs(root, p, "E001", "run {seed}", hours=0.1, seeds=[1])       # 重跑已有的 seed：可以
    with pytest.raises(ARError, match="累计"):
        remote.make_jobs(root, p, "E001", "run {seed}", hours=0.1, seeds=[2])


def test_unaligned_night_plan_id_next_to_chinese(root):
    (root / "PLAN.md").write_text((root / "PLAN.md").read_text(encoding="utf-8") + "\n实验E001验证消融\n", encoding="utf-8")
    p = fill(root, "E001", gpu=1, status="approved")
    project.update_state(lambda s: (s.__setitem__("mode", "sleep"), s.__setitem__("sleep", {"aligned": False})), root)
    remote.make_jobs(root, p, "E001", "run", hours=0.1, seeds=[0])


def test_deploy_resets_removed_options(root, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "ssh", lambda s, cmd, *a, **k: seen.append(cmd) or b'{"alive": false}')
    remote.deploy(root, S)
    conf = next(c for c in seen if " configure " in c)
    assert '"disk_min_free_pct": null' in conf and '"gpus": [0, 1]' in conf


def test_status_hint_is_runnable(root, monkeypatch):
    monkeypatch.setattr(remote, "status", lambda r, s: base())
    fill(root, "E001", gpu=30, status="awaiting_human")
    assert "approve-human proposals/E001.md" in "\n".join(preflight.status(root))


def test_protect_by_exp_id(root, monkeypatch):
    (root / "leaderboard.md").write_text("| E001 | 0.9 |\n", encoding="utf-8")
    monkeypatch.setattr(remote, "local_jobs", lambda r: [{"proposal": "E001.md", "exp_id": "E001", "run_id": "E001_s0_1"},
                                                         {"proposal": "E002.md", "exp_id": "E002", "run_id": "E002_s0_1"}])
    assert sleep.disk_sets(root)[1] == ["E001_s0_1"]


def test_analyse_idle_card_with_unfit_queue():
    st = {"alive": True, "age_sec": 5, "idle_gpus": [1], "idle_with_queue": False, "pending": ["J1"],
          "running": [], "gpus": [{}], "waiting": {"J1": "没有放得下的卡"}}
    kinds = [h["kind"] for h in sleep.analyse(st, seen_failed=set(), sleep_hours=None)]
    assert kinds == ["idle_unmatched"]


def test_gpu_table_card_without_records():
    o = sleep.gpu_table("", 0, 8 * 3600, [0, 1])
    assert sorted(o) == [0, 1] and o[1]["gap_h"] == 8.0 and o[0]["ours_h"] == 0


def test_deploy_checks_before_creating(root, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "ssh", lambda s, cmd, *a, **k: seen.append(cmd) or b'{"alive": false}')
    remote.deploy(root, S)
    c = seen[0]
    assert c.index("AR_OWNER_MISMATCH") < c.index("mkdir -p") and "grep -vxF .wd" in c


# ---------- Gemini 第五轮 ----------
def test_report_skips_disabled_cards(root, monkeypatch):
    save_yaml(root / "config" / "servers.yaml", {"remote_name": "demo", "servers": [{**S, "gpus": [0]}]})
    _brief(root)
    sleep.enter(root, "08:00", True)
    monkeypatch.setattr(remote, "status", lambda r, s: base(gpus=[{"index": 0}, {"index": 1}]))
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: b"")
    monkeypatch.setattr(remote, "wd", lambda *a, **k: "")
    txt = sleep.wake(root).read_text(encoding="utf-8")
    assert "\n| 0 |" in txt and "\n| 1 |" not in txt


def test_queue_still_filled_after_wake_time(root, monkeypatch):
    past = (dt.datetime.now().astimezone() - dt.timedelta(hours=1)).isoformat()
    project.update_state(lambda s: s.update(mode="sleep", sleep={"aligned": True, "wake_at": past}), root)
    seen = []
    monkeypatch.setattr(remote, "status", lambda r, s: base())
    monkeypatch.setattr(sleep, "analyse", lambda st, **k: seen.append(k["sleep_hours"]) or [])
    sleep.patrol(root)
    assert seen == [sleep.MIN_AHEAD_H]


def test_sleep_must_ask_three_things(root):
    _brief(root)
    p = sleep.current_brief(root)
    t = p.read_text(encoding="utf-8")
    p.write_text(t.replace("- 人的确认：对", "- 人的确认：", 1), encoding="utf-8")
    with pytest.raises(ARError, match="要问人，不能替他写"):
        sleep.enter(root, "08:00", True)
    p.write_text(t, encoding="utf-8")
    save_yaml(root / "config" / "servers.yaml", {"remote_name": "demo", "servers": [{**S, "gpus": None}]})
    with pytest.raises(ARError, match="能用哪些卡"):
        sleep.enter(root, "08:00", True)


# ---------- 睡前磁盘提醒 ----------
@pytest.mark.parametrize("disk,need,unknown,want", [
    ({"free_gb": 900, "free_pct": 50, "total_gb": 1800}, 100, 0, "够"),
    ({"free_gb": 150, "free_pct": 4.2, "total_gb": 3600}, 80, 0, "紧张"),    # 跑完剩 70 < 100
    ({"free_gb": 60, "free_pct": 1.7, "total_gb": 3600}, 80, 0, "不够"),
    ({"free_gb": 60, "free_pct": 1.7, "total_gb": 3600}, 10, 0, "不够"),     # 现在就低于门槛
    ({"free_gb": 900, "free_pct": 50, "total_gb": 1800}, 100, 2, "说不准"),  # 有任务没填 disk_gb
    ({}, 0, 0, "说不准"),
])
def test_disk_verdict(disk, need, unknown, want):
    assert sleep.disk_verdict({}, disk, need, unknown)[0] == want


def test_brief_disk_section(root, monkeypatch):
    save_yaml(root / "config" / "servers.yaml", {"remote_name": "demo", "servers": [S, {**S, "name": "s2"}]})
    monkeypatch.setattr(remote, "local_jobs", lambda r: [{"job_id": "P1", "disk_gb": 30}, {"job_id": "R1", "disk_gb": 50},
                                                         {"job_id": "X", "proposal": "不存在.md"}])

    def status(r, s):
        if s["name"] == "s2":
            raise ARError("Connection timed out")
        return base(disk={"free_gb": 150, "free_pct": 4.2, "total_gb": 3600}, pending=["P1", "X"], running=[{"job_id": "R1"}])
    monkeypatch.setattr(remote, "status", status)
    body = sleep.disk_section(root)
    assert "s1：结论：说不准" not in body and "s1：结论：紧张" in body and "约需 80.0 GB" in body
    assert "没填 disk_gb 的任务：X" in body and "s2：结论：说不准（连不上" in body
    assert "总结论：紧张（先自己处理" in body and "再问人怎么办" in body
    p = sleep.new_brief(root)
    sleep.put_disk_section(p, body)
    sleep.put_disk_section(p, "- s1：结论：够\n\n总结论：够")               # 再生成一次：替换，不叠加
    t = p.read_text(encoding="utf-8")
    assert t.count(sleep.DISK_HEAD) == 1 and "紧张" not in t and t.index(sleep.DISK_HEAD) < t.index("人类的纠正")


def test_job_disk_gb_falls_back_to_proposal(root):
    fill(root, "E001", status="running")
    assert sleep.job_disk_gb(root, {"proposal": "E001.md"}) == 2.0
    assert sleep.job_disk_gb(root, {"proposal": "E001.md", "disk_gb": 7}) == 7.0


def test_make_jobs_and_deploy_carry_disk_fields():
    assert "disk_min_free_gb" in remote.WD_OPTS


def test_idle_cards_before_first_result():
    def advice(**k):
        return [f["advice"] for f in sleep.analyse(base(idle_gpus=[1]), seen_failed=set(), sleep_hours=8, **k)]
    assert all("让卡空着" in x and "3～5" not in x for x in advice(first=True)) and len(advice(first=True)) == 2
    assert all("3～5" in x for x in advice())
