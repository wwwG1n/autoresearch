"""提速自查：逐位一致判定、入队关口、只用空卡、每次巡查都要交检查结果。"""
import json
import sys
from pathlib import Path

import pytest

import test_watchdog  # noqa: F401  （它把 remote/ 加进 sys.path）
import speedcheck
from ar import cli, gate, proposal, remote, speed
from ar.common import ARError
from test_gate import proj as gproj  # noqa: F401
from test_proposal_lessons import fill
from test_remote_sleep import S, base, root  # noqa: F401
from test_watchdog import ids, job, wd  # noqa: F401


# ---------- 远端判定 ----------
A, B = {"loss.txt": ("h1", 3)}, {"loss.txt": ("h2", 3)}


@pytest.mark.parametrize("outs,secs,want", [
    ((A, A, A), (10, 9, 5), "passed"), ((A, A, A), (10, 9, 9.5), "not_faster"),
    ((A, A, B), (10, 9, 5), "mismatch"), ((A, B, A), (10, 9, 5), "base_nondeterministic"),
    ((A, A, {**A, "x": ("h", 1)}), (10, 9, 5), "mismatch"),
])
def test_judge(outs, secs, want):
    assert speedcheck.judge(outs, secs)[0] == want


@pytest.fixture
def box(wd, tmp_path, monkeypatch):  # noqa: F811
    """旧代码快照 fp1，新代码目录 new；不真的起 bash，用 run_once 替身按目录写输出。"""
    import hashlib
    from pathlib import Path
    r = Path(wd.root)
    new = r / "code" / "new"
    new.mkdir()
    mh = hashlib.sha256((r / "code/fp1/manifest.json").read_bytes()).hexdigest()
    rd = r / "runs" / "V"
    rd.mkdir(parents=True)

    def go(outputs, secs=(10, 9, 5), rcs=(0, 0, 0)):
        calls = []

        def run_once(cmd, cwd, d, limit):
            i = len(calls)
            calls.append(Path(cwd).name)
            if outputs[i] is not None:
                (Path(d) / "loss.txt").write_text(outputs[i])
            return rcs[i], secs[i]
        monkeypatch.setattr(speedcheck, "run_once", run_once)
        out = speedcheck.verify(str(r), str(rd), str(new), "fp1", mh, "x", ["loss.txt"], 10)
        return out, calls, rd
    return go


def test_verify_runs_old_old_new_and_cleans(box):
    out, calls, rd = box(["1", "1", "1"])
    assert out["status"] == "passed" and calls == ["fp1", "fp1", "new"] and out["files"] == ["loss.txt"]
    assert list(rd.iterdir()) == []


@pytest.mark.parametrize("outputs,rcs,msg", [
    (["1", "1", None], (0, 0, 0), "缺少要比较的文件"), (["", "", ""], (0, 0, 0), "为空"),
    (["1", "1", "1"], (0, 0, 1), "退出码 1"), (["1", "1", "1"], (0, None, 0), "总上限"),
])
def test_verify_errors_never_pass(box, outputs, rcs, msg):
    out = box(outputs, rcs=rcs)[0]
    assert out["status"] == "error" and msg in out["detail"]


def test_verify_rejects_tampered_base(box, wd):  # noqa: F811
    from pathlib import Path
    (Path(wd.root) / "code/fp1/src/a.py").write_text("x=9\n")
    out, calls, _ = box(["1", "1", "1"])
    assert out["status"] == "error" and calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="进程组只在远端 Linux 上用")
def test_run_once_real_and_timeout(tmp_path):
    rc, _ = speedcheck.run_once('echo 1 > "$AR_RUN_DIR/a"', str(tmp_path), str(tmp_path), 10)
    assert rc == 0 and (tmp_path / "a").read_text() == "1\n"
    rc, sec = speedcheck.run_once("sleep 30", str(tmp_path), str(tmp_path), 1)
    assert rc is None and sec < 10


# ---------- 看门狗：只用空卡 ----------
def test_idle_only_waits_for_empty_card(wd):  # noqa: F811
    a, b = wd.sys.other(0, 1000), wd.sys.other(1, 1000)
    job(wd, 1, vram_gb=2, idle_only=True)
    st = wd.tick()
    assert "空卡" in st["waiting"]["J1"] and not st["idle_with_queue"]       # 在等空卡，不算"有卡没用"
    del wd.sys.procs[b]
    wd.tick()
    assert ids(wd, "running") == ["J1"] and wd.jobs("running")[0]["gpu_index"] == [1]
    assert a in wd.sys.procs


# ---------- 本地 ----------
@pytest.fixture
def env(root, monkeypatch):  # noqa: F811
    p = fill(root, "E001", gpu=2, status="approved")
    monkeypatch.setattr(gate, "prerun_passed", lambda r: True)
    monkeypatch.setattr(remote, "push_code", lambda r, s: (gate.code_fingerprint(r)[:12], "a" * 64))
    sent = []
    monkeypatch.setattr(remote, "wd", lambda r, s, args, stdin=None, **k: sent.append(json.loads(stdin)) or "")
    monkeypatch.setattr(remote, "pull", lambda r, s: [])
    monkeypatch.setattr(remote, "status", lambda r, s: base())
    ref = remote.enqueue(root, S, p, "E001", "python t.py", hours=1, seeds=[0])[0]
    return root, p, ref, sent


def change(root, text="x=2\n"):  # noqa: F811
    (root / "src" / "fast.py").write_text(text, encoding="utf-8")


def run_verify(root, ref, **kw):  # noqa: F811
    return speed.verify(root, ref["job_id"], **{"cmd": "python t.py --seed {seed} --steps 50", "compare": ["loss.txt"],
                                                "idea": "缓存预处理", **kw})


def result(root, j, status, job_result="ok"):  # noqa: F811
    rd = root / "runs" / j["run_id"]
    rd.mkdir(parents=True)
    (rd / "job.json").write_text(json.dumps({"ended_at": "2026-12-29T01:00:00+08:00", "result": job_result, "hours": 0.1}), encoding="utf-8")
    (rd / "speed_result.json").write_text(json.dumps({"status": status, "detail": "说明"}), encoding="utf-8")


def test_unverified_code_cannot_enqueue(env):
    root, p, ref, sent = env  # noqa: F811
    change(root)
    j = run_verify(root, ref)
    assert sent[-1]["idle_only"] and sent[-1]["code"] != ref["code"] and "--seed 0 --steps 50" in sent[-1]["cmd"]
    assert f"--base {ref['code']}" in j["cmd"] and "--minutes 3 " in j["cmd"]
    with pytest.raises(ARError, match="验证中"):
        remote.enqueue(root, S, p, "E001", "python t.py", hours=0.1, seeds=[0])
    result(root, j, "mismatch")
    assert "不一致" in speed.collect(root)[0] and speed.collect(root) == []
    with pytest.raises(ARError, match="不一致"):
        remote.enqueue(root, S, p, "E001", "python t.py", hours=0.1, seeds=[0])
    with pytest.raises(ARError, match="碰运气"):
        run_verify(root, ref)
    assert "缓存预处理" in (root / "SPEED_LOG.md").read_text(encoding="utf-8")
    (root / "src" / "fast.py").unlink()                                   # 退回旧代码后照常能入队
    assert remote.enqueue(root, S, p, "E001", "python t.py", hours=0.1, seeds=[0])


def test_passed_code_used_from_next_proposal(env):
    root, p, ref, _ = env  # noqa: F811
    change(root)
    result(root, run_verify(root, ref), "passed")
    speed.collect(root)
    code = gate.code_fingerprint(root)[:12]
    with pytest.raises(ARError, match="不中途换代码"):
        speed.guard(root, code, p.name)
    speed.guard(root, code, "E002.md")


def test_abnormal_job_result_is_not_trusted(env):
    root, _, ref, _ = env  # noqa: F811
    change(root)
    result(root, run_verify(root, ref), "passed", job_result="nan")
    speed.collect(root)
    assert [r["status"] for r in speed.records(root).values()] == ["error"]


def test_verify_limits(env):
    root, _, ref, _ = env  # noqa: F811
    with pytest.raises(ARError, match="没有可验证的改动"):
        run_verify(root, ref)
    change(root)
    for kw, msg in (({"minutes": 31}, "不超过 30"), ({"compare": ["../x"]}, "compare"), ({"idea": " "}, "--idea")):
        with pytest.raises(ARError, match=msg):
            run_verify(root, ref, **kw)
    assert speed.records(root) == {}
    assert [speed.default_minutes(h) for h in (0.1, 4, 100)] == [3.0, 12.0, 30.0]


def test_submit_failure_is_recorded_and_blocks(env, monkeypatch):
    root, p, ref, _ = env  # noqa: F811
    change(root)

    def down(*a, **k):
        raise ARError("连不上")
    monkeypatch.setattr(remote, "wd", down)
    with pytest.raises(ARError, match="连不上"):
        run_verify(root, ref)
    with pytest.raises(ARError, match="验证没跑成"):
        speed.guard(root, gate.code_fingerprint(root)[:12], "E002.md")


def test_verify_job_not_counted_as_experiment(env):
    root, p, ref, _ = env  # noqa: F811
    change(root)
    run_verify(root, ref)
    assert proposal._finished_jobs(root, p.name)[0] == 1


GOOD = "堵车：3 张卡都在跑，排队 0 个\n白跑：重启 0 次\n特别慢：最慢 2.1h，最快 1.9h\n重复算：没查：日志还没拉回来\n利用率低：平均 30%，在等 CPU\n做了什么：数据读取改成 8 个进程\n"


def _busy_server(monkeypatch, **kw):
    monkeypatch.setattr(remote, "status", lambda r, s: base(idle_gpus=[1], running=[
        {"job_id": "J", "gpu_index": [0], "started_ts": 10000.0 - 3 * 3600, "est_hours": 3, "util_avg": 30, "quiet_min": 1, "attempt": 3}], **kw))


def test_patrol_always_demands_speed_check(env, monkeypatch, capsys):
    root = env[0]  # noqa: F811
    cli.main(["speed"])
    assert "不用查提速" in capsys.readouterr().out
    _busy_server(monkeypatch)
    cli.main(["patrol"])
    out = capsys.readouterr().out
    assert "空卡 [1]" in out and "平均利用率 30%" in out and "重启过 2 次" in out and "[必须交]" in out and "[欠着没做]" not in out
    cli.main(["patrol"])
    assert "提速检查没交" in capsys.readouterr().out                 # 没变化也照样要查；上次没交会催
    f = root / "night_reports" / "s.md"
    f.write_text(GOOD, encoding="utf-8")
    assert cli.main(["speed", "report", "--file", str(f)]) == 0
    cli.main(["patrol"])
    out = capsys.readouterr().out
    assert "提速检查没交" not in out and "重复算（没查：日志还没拉回来）" in out


def test_report_needs_numbers(env):
    root = env[0]  # noqa: F811
    with pytest.raises(ARError, match="堵车：要写查到的数字"):
        speed.report(root, GOOD.replace("3 张卡都在跑，排队 0 个", "没有问题"))
    with pytest.raises(ARError, match="特别慢：没写"):
        speed.report(root, GOOD.replace("特别慢", "别的"))
    speed.report(root, GOOD)
    with pytest.raises(ARError, match="一字不差"):
        speed.report(root, GOOD)


def test_suspects_idle_time_and_slower_than_peers(env, monkeypatch):
    root, _, ref, _ = env  # noqa: F811
    _busy_server(monkeypatch)
    rep = speed.look(root)
    t = 1e9
    assert not any("空了" in x for x in speed.suspects(root, rep, t))
    assert any("卡 1 空了 45 分钟" in x for x in speed.suspects(root, rep, t + 2700))
    for i, h in enumerate((1.0, 1.1, 1.2)):
        (root / "queue" / f"D{i}.json").write_text(json.dumps({"job_id": f"D{i}", "run_id": f"D{i}", "proposal": "P"}), encoding="utf-8")
        (root / "runs" / f"D{i}").mkdir(parents=True)
        (root / "runs" / f"D{i}" / "job.json").write_text(json.dumps({"ended_at": "x", "result": "ok", "hours": h}), encoding="utf-8")
    (root / "queue" / "J.json").write_text(json.dumps({"job_id": "J", "run_id": "J", "proposal": "P"}), encoding="utf-8")
    assert any("同一组跑完的一般只要 1.1 小时" in x for x in speed.suspects(root, rep, t))


def test_precision_allowed_if_same_within_group():
    """精度不再是红线：审查不因为用了混合精度就打回，只看同一组是不是统一。"""
    from ar.common import TEMPLATE_DIR
    d = Path(gate.__file__).parent
    for f in ("gate.py", "proposal.py"):
        assert "不用因此打回" in (d / f).read_text(encoding="utf-8")
    for p in [*d.glob("*.py"), *TEMPLATE_DIR.rglob("*.md")]:
        assert not any("禁止" in x and "精度" in x for x in p.read_text(encoding="utf-8").splitlines()), p
