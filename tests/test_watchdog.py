"""看门狗和磁盘清理的逻辑测试（用假的显卡和进程表，不碰真实机器）。"""
import gzip
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "remote"))
import diskclean  # noqa: E402
import watchdog  # noqa: E402


class FakeSystem:
    """procs: pid -> {env, gpu, mb}；显存按进程累加。"""

    def __init__(self, n=2, total=11000):
        self.n, self.total, self.procs, self.next, self.killed = n, total, {}, 100, []
        self.free_pct, self.util, self.spawn_mb, self.fail = 50.0, 80, 4000, False

    def gpus(self):
        if self.fail:
            raise RuntimeError("nvidia-smi 挂了")
        out = []
        for i in range(self.n):
            used = sum(p["mb"] for p in self.procs.values() if p["gpu"] == i)
            out.append({"index": i, "uuid": f"U{i}", "total": self.total, "used": used,
                        "free": self.total - used, "util": self.util})
        return out

    def gpu_procs(self):
        return [(f"U{p['gpu']}", pid, p["mb"]) for pid, p in self.procs.items() if p["mb"]]

    def proc_env(self, pid):
        return self.procs.get(pid, {}).get("env", {})

    def pids(self):
        return list(self.procs)

    def kill(self, pid, sig):
        self.killed.append(pid)
        self.procs.pop(pid, None)

    def disk(self, path):
        return {"free_gb": round(4000 * self.free_pct / 100, 1), "free_pct": self.free_pct, "total_gb": 4000}   # 4 TB 的盘

    def spawn(self, argv, env, cwd, log):
        Path(log).write_text("start\n")
        self.next += 1
        self.procs[self.next] = {"env": env, "gpu": int(env["CUDA_VISIBLE_DEVICES"].split(",")[0]), "mb": self.spawn_mb}
        return self.next

    def other(self, gpu, mb, env=None):
        self.next += 1
        self.procs[self.next] = {"env": env or {}, "gpu": gpu, "mb": mb}
        return self.next


@pytest.fixture
def wd(tmp_path):
    root = tmp_path / "proj"
    code = root / "code" / "fp1"
    (code / "src").mkdir(parents=True)
    (code / "src" / "a.py").write_bytes(b"x=1\n")
    man = {"src/a.py": hashlib.sha256(b"x=1\n").hexdigest()}
    (code / "manifest.json").write_text(json.dumps(man))
    return watchdog.Watchdog(str(root), FakeSystem())


def job(wd, n=1, **kw):
    m = hashlib.sha256((Path(wd.root) / "code/fp1/manifest.json").read_bytes()).hexdigest()
    return wd.submit({"job_id": f"J{n}", "run_id": f"R{n}", "exp_id": "E1", "code": "fp1", "manifest_sha256": m,
                      "cmd": "python src/a.py", "vram_gb": 5, "est_hours": 1, **kw})


def end(wd, n, rc, text="", attempt=1):
    """模拟任务结束：进程退出并写下退出码。"""
    for pid, p in list(wd.sys.procs.items()):
        if p["env"].get("AR_JOB_ID") == f"J{n}":
            del wd.sys.procs[pid]
    rd = Path(wd.root) / "runs" / f"R{n}"
    (rd / f"log_{attempt}.txt").write_text(text)
    (rd / "exit_code").write_text(str(rc))


def ids(wd, s):
    return [j["job_id"] for j in wd.jobs(s)]


def test_spreads_over_empty_cards(wd):
    job(wd, 1), job(wd, 2)
    st = wd.tick()
    assert sorted(j["gpu_index"][0] for j in st["running"]) == [0, 1] and not st["idle_with_queue"]


def test_done_and_next_starts(wd):
    for i in (1, 2, 3):
        job(wd, i, vram_gb=8)
    wd.tick()
    assert ids(wd, "pending") == ["J3"]
    end(wd, 1, 0)
    wd.tick()
    assert ids(wd, "done") == ["J1"] and ids(wd, "pending") == []


def test_submit_rejects_duplicates_and_bad(wd):
    job(wd, 1)
    with pytest.raises(ValueError):
        job(wd, 1)
    with pytest.raises(ValueError):
        job(wd, 2, run_id="R1")
    with pytest.raises(ValueError):
        job(wd, 3, run_id="../x")
    with pytest.raises(ValueError):
        job(wd, 4, vram_gb=0)


def test_code_change_blocks(wd):
    job(wd, 1)
    (Path(wd.root) / "code/fp1/src/a.py").write_text("x=2\n")
    wd.tick()
    assert wd.jobs("failed")[0]["result"] == "code_mismatch" and not wd.sys.procs


def test_share_with_others_needs_margin(wd):
    wd.sys.other(0, 5000), wd.sys.other(1, 4000)         # 剩 6000 / 7000；需要 5*1024+2048=7168
    job(wd, 1)
    st = wd.tick()
    assert "没有放得下的卡" in st["waiting"]["J1"] and not st["idle_with_queue"]
    wd2 = job(wd, 2, vram_gb=4)                           # 需要 6144 → 只能上 1 号卡
    assert wd2
    st = wd.tick()
    assert [j["gpu_index"] for j in st["running"]] == [[1]] and st["running"][0]["shared"]


def test_yields_when_others_grow_and_never_touches_them(wd):
    o = wd.sys.other(0, 1000)
    wd.sys.other(1, 10500)
    job(wd, 1)
    wd.tick()
    assert ids(wd, "running") == ["J1"]
    wd.sys.procs[o]["mb"] = 6000                          # 别人涨显存
    wd.tick()
    assert ids(wd, "pending") == ["J1"]
    assert o in wd.sys.procs and o not in wd.sys.killed   # 别人的进程没被碰
    assert wd.jobs("pending")[0]["retries"] == 0          # 让卡不计重试
    wd.sys.procs[o]["mb"] = 0
    wd.tick()
    assert ids(wd, "pending") == ["J1"]                   # 冷却期内不反复上同一张卡


def test_same_account_other_project_is_not_mine(wd):
    """同一个系统账号、甚至同名任务号，但项目不同 → 不是自己的。"""
    o = wd.sys.other(0, 1000, env={"AR_JOB_ID": "J1", "AR_WD_ROOT": "/other/project"})
    job(wd, 1)
    wd.tick()
    wd.kill_job("J1", wait=1)
    assert o in wd.sys.procs


def test_own_overuse_updates_vram(wd):
    wd.sys.other(0, 1000), wd.sys.other(1, 10500)
    wd.sys.spawn_mb = 8500                                # 声明 5GB，实际 8.3GB
    job(wd, 1)
    wd.tick(), wd.tick()
    assert wd.jobs("pending")[0]["vram_gb"] > 8


def test_vanished_process_requeued_then_fails(wd):
    job(wd, 1)
    for _ in range(3):
        wd.tick()
        j = wd.jobs("running")[0]
        j["started_ts"] -= 60
        wd.put(j, "running")
        wd.sys.procs.clear()
    wd.tick()
    assert wd.jobs("failed")[0]["result"] == "too_many_retries"


@pytest.mark.parametrize("text,kind", [
    ("RuntimeError: CUDA out of memory.", "oom"), ("OSError: No space left on device", "disk_full"),
    ("ModuleNotFoundError: No module named 'x'", "env"), ("Traceback: boom", "error")])
def test_failure_kinds(wd, text, kind):
    job(wd, 1)
    wd.tick()
    end(wd, 1, 1, text)
    wd.tick()
    assert wd.jobs("failed")[0]["result"] == kind


def test_oom_on_shared_card_requeued(wd):
    wd.sys.other(0, 1000), wd.sys.other(1, 1000)
    job(wd, 1)
    wd.tick()
    end(wd, 1, 1, "CUDA out of memory")
    wd.tick()
    assert ids(wd, "failed") == [] and ids(wd, "pending") + ids(wd, "running") == ["J1"]


def test_nan_stopped(wd):
    job(wd, 1)
    wd.tick()
    (Path(wd.root) / "runs/R1/log_1.txt").write_text("step 10 loss: nan\n")
    wd.tick()
    assert wd.jobs("failed")[0]["result"] == "nan" and not wd.sys.procs


@pytest.mark.parametrize("line", ["loss: 0.5 nanoseconds 3", "loss_info: name=x", "loss 0.31 inference 2ms"])
def test_nan_false_positive(line):
    assert not watchdog.NAN_RE.search(line)


def test_pause_disk_and_query_failure(wd):
    job(wd, 1)
    Path(wd.wd, "PAUSE").write_text("测试")
    assert "暂停" in wd.tick()["waiting"]["J1"]
    Path(wd.wd, "PAUSE").unlink()
    wd.sys.free_pct = 2                                   # 剩 80 GB：门槛 min(400, 100) = 100 GB，暂停
    st = wd.tick()
    assert "低于门槛 100.0 GB" in st["waiting"]["J1"] and st["idle_with_queue"]
    wd.sys.free_pct, wd.sys.fail = 50, True
    assert "error" in wd.tick() and ids(wd, "pending") == ["J1"]


def test_disk_floor_rule(wd):
    import watchdog as W
    assert W.disk_floor_gb({}, {"total_gb": 4000}) == 100.0              # 大盘：10% 是 400 GB，只要求 100 GB
    assert W.disk_floor_gb({}, {"total_gb": 500}) == 50.0                # 小盘：按 10%
    assert W.disk_floor_gb({"disk_min_free_gb": 30}, {"total_gb": 4000}) == 30.0
    assert W.disk_floor_gb({}, {"free_gb": 10, "free_pct": 5}) == 20.0    # 没报总容量：反推出 200 GB
    assert W.disk_floor_gb({}, {}) is None
    job(wd, 1)
    wd.sys.free_pct = 5                                   # 4 TB 剩 200 GB（5%）：旧规则会停，新规则照常启动
    assert "J1" not in wd.tick()["waiting"] and ids(wd, "running") == ["J1"]


def test_stall_reported_once_not_killed(wd):
    job(wd, 1)
    wd.tick()
    old = time.time() - 3600
    os.utime(Path(wd.root) / "runs/R1/log_1.txt", (old, old))
    wd.tick(), wd.tick()
    ev = Path(wd.wd, "events.jsonl").read_text(encoding="utf-8")
    assert ev.count("suspect_stall") == 1 and ids(wd, "running") == ["J1"]


def test_reconcile_duplicates(wd):
    j = job(wd, 1)
    wd.put(j, "done")
    wd.reconcile()
    assert ids(wd, "pending") == [] and ids(wd, "done") == ["J1"]


# ---------- 磁盘 ----------
@pytest.fixture
def disk(tmp_path):
    root = tmp_path / "proj"
    for r, names in {"keep": ["best.pt", "last.pt", "e1.pt", "e2.pt"], "bad": ["best.pt", "e1.pt"],
                     "unknown": ["e1.pt", "e2.pt"], "cited": ["best.pt", "e1.pt", "e2.pt"],
                     "live": ["best.pt", "e1.pt", "e2.pt"]}.items():
        d = root / "runs" / r / "checkpoints"
        d.mkdir(parents=True)
        for i, n in enumerate(names):
            (d / n).write_text(n)
            os.utime(d / n, (1000 + i, 1000 + i))
        (root / "runs" / r / "log_1.txt").write_text("log")
    (root / "data").mkdir()
    (root / "data" / "x.pt").write_text("原始数据")
    (root / "queue" / "running").mkdir(parents=True)
    (root / "queue" / "running" / "J.json").write_text(json.dumps({"run_id": "live"}))
    with gzip.open(root / "runs" / "keep" / "log_1.txt.gz", "wt") as f:
        f.write("log")
    return root


def paths(pl):
    return {i["path"].replace("\\", "/") for i in pl["items"]}


def test_disk_plan_whitelist(disk):
    got = paths(diskclean.plan(str(disk), ["bad"], ["cited"]))
    assert got == {"runs/bad/checkpoints/best.pt", "runs/bad/checkpoints/e1.pt",
                   "runs/keep/checkpoints/e1.pt", "runs/keep/log_1.txt"}


def test_disk_apply_rechecks(disk):
    pl = diskclean.plan(str(disk), ["bad"], ["cited"])
    pl["items"].append({"path": "data/x.pt", "size": 1, "mtime": 1, "run": "-", "why": "伪造"})
    (disk / "runs/bad/checkpoints/e1.pt").write_text("变了变了")
    res = diskclean.apply(str(disk), pl, ["keep"])        # 删之前 keep 又被引用了
    # keep 在删之前被引用了：它的东西一个都不删（包括重复日志）
    assert {i["path"].replace("\\", "/") for i in res["deleted"]} == {"runs/bad/checkpoints/best.pt"}
    assert (disk / "data/x.pt").exists() and (disk / "runs/keep/checkpoints/e1.pt").exists()


def test_disk_conflict_refused(disk):
    with pytest.raises(SystemExit):
        diskclean.plan(str(disk), ["bad"], ["bad"])


def test_move_same_disk_or_live_refused(disk, tmp_path):
    (tmp_path / "other").mkdir()
    with pytest.raises(SystemExit, match="同一块盘"):
        diskclean.move(str(disk), "keep", str(tmp_path / "other"), 10)
    with pytest.raises(SystemExit, match="正在跑"):
        diskclean.move(str(disk), "live", str(tmp_path / "other"), 10)


# ---------- 第三轮审查补充 ----------
def test_nan_then_clean_exit_is_failure(wd):
    job(wd, 1)
    wd.tick()
    end(wd, 1, 0, "step 9 loss: nan\n")                   # 两轮采样之间写了 NaN 又正常退出
    wd.tick()
    assert wd.jobs("failed")[0]["result"] == "nan" and ids(wd, "done") == []


def test_unkillable_job_is_not_requeued(wd):
    wd.cfg["kill_wait_sec"] = 0.2
    o = wd.sys.other(0, 1000)
    wd.sys.other(1, 10500)                                  # 1 号卡占满，任务只能上 0 号卡
    job(wd, 1)
    wd.tick()
    wd.sys.kill = lambda pid, sig: wd.sys.killed.append(pid)   # 信号发出去了，进程没退（卡在驱动里）
    wd.sys.procs[o]["mb"] = 6000
    wd.tick()
    assert ids(wd, "running") == ["J1"] and ids(wd, "pending") == []
    assert wd.jobs("running")[0]["kill_failed"] and o in wd.sys.procs
    wd.tick()
    ev = Path(wd.wd, "events.jsonl").read_text(encoding="utf-8")
    assert ev.count("kill_failed") == 1                      # 同一任务只报一次


def test_pending_hours_counts_gpus(wd):
    wd.sys.n = 1
    job(wd, 1, gpus=2, est_hours=9)                         # 只有一张卡，放不下，留在队列
    assert wd.tick()["pending_hours"] == 18


def _can_symlink(tmp_path):
    try:
        os.symlink(tmp_path, tmp_path / "_probe")
        return True
    except (OSError, NotImplementedError):
        return False


def test_protected_run_untouched(disk):
    (disk / "runs/cited/x.tmp").write_text("t")
    os.utime(disk / "runs/cited/x.tmp", (1000, 1000))
    assert not any(p.startswith("runs/cited/") for p in paths(diskclean.plan(str(disk), [], ["cited"])))


def test_move_refuses_linked_run_dir(disk, tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("本机不能建软链接")
    other = tmp_path / "someone_else"
    (other / "checkpoints").mkdir(parents=True)
    (other / "checkpoints" / "m.pt").write_text("别人的")
    os.symlink(other, disk / "runs" / "linked")
    (tmp_path / "dest").mkdir()
    with pytest.raises(SystemExit, match="链接"):
        diskclean.move(str(disk), "linked", str(tmp_path / "dest"), 0)
    assert (other / "checkpoints" / "m.pt").exists()


def test_move_resumes_after_interrupt(disk, tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("本机不能建软链接")
    dest = tmp_path / "dest"
    dest.mkdir()
    src = disk / "runs" / "keep" / "checkpoints"
    target = dest / ("proj__keep__checkpoints")
    import shutil
    shutil.copytree(src, target)
    os.rename(src, str(src) + ".moved")                     # 模拟：改名之后、建链接之前中断
    res = diskclean.move(str(disk), "keep", str(dest), 0)
    assert res["to"] == os.path.realpath(target) and os.path.islink(src)
    assert not os.path.exists(str(src) + ".moved") and (src / "best.pt").read_text() == "best.pt"


# ---------- Gemini 第三轮审查补充 ----------
@pytest.mark.parametrize("line", ["train_loss=nan", "val_loss: NaN", "total_loss = inf", "ce_loss: nan",
                                  "loss/train: nan", "grad_norm=inf"])
def test_nan_prefixed(line):
    assert watchdog.NAN_RE.search(line)


def test_exit_between_reads_not_requeued(wd):
    job(wd, 1)
    wd.tick()
    rd = Path(wd.root) / "runs/R1"
    orig = wd.job_pids

    def pids(jid):                                         # 读退出码时还没写，查进程时已经写完退出了
        for p in [p for p, v in wd.sys.procs.items() if v["env"].get("AR_JOB_ID") == jid]:
            del wd.sys.procs[p]
        (rd / "exit_code").write_text("0")
        return orig(jid)
    wd.job_pids = pids
    wd.jobs("running")[0]["started_ts"] = 0
    wd.check_running(wd.snapshot())
    wd.job_pids = orig
    assert ids(wd, "pending") == [] and wd.jobs("running")[0]["retries"] == 0
    wd.tick()
    assert ids(wd, "done") == ["J1"]


def test_multi_gpu_yield_keeps_per_card_vram(wd):
    o = wd.sys.other(0, 500)
    job(wd, 1, gpus=2, vram_gb=4)
    wd.tick()
    assert ids(wd, "running") == ["J1"]
    env = next(v["env"] for v in wd.sys.procs.values() if v["env"].get("AR_JOB_ID") == "J1")
    wd.sys.procs[999] = {"env": env, "gpu": 0, "mb": 4000}   # 两张卡上各占 4000 MB，没超单卡声明
    wd.sys.procs[o]["mb"] = 6000                          # 0 号卡剩余 11000-4000-6000 < 2048
    wd.tick()
    assert ids(wd, "pending") == ["J1"] and wd.jobs("pending")[0]["vram_gb"] == 4


def test_hidden_usage_counts_as_others(wd):
    gp = wd.sys.gpus
    wd.sys.gpus = lambda: [{**g, "used": g["used"] + (8000 if g["index"] == 0 else 0),
                            "free": g["free"] - (8000 if g["index"] == 0 else 0)} for g in gp()]
    snap = wd.snapshot()
    assert snap["gpus"][0]["others_mb"] >= 8000 and snap["gpus"][1]["others_mb"] == 0


def test_idle_follows_design_definition(wd):
    wd.sys.other(0, 1000)                                  # 别人占一点：剩 10000，仍然"可用"
    wd.sys.other(1, 10500)
    st = wd.tick()
    assert st["idle_gpus"] == [0] and not st["idle_with_queue"]
    job(wd, 1, vram_gb=20)                                 # 放不下的任务：不算"能用却没用"
    st = wd.tick()
    assert ids(wd, "pending") == ["J1"] and not st["idle_with_queue"]


def test_zero_util_and_late_sharing(wd):
    wd.cfg["zero_util_min"] = 0
    job(wd, 1)
    wd.tick()
    j = wd.jobs("running")[0]
    j["started_ts"] -= 3600
    j["zero_since"] = time.time() - 120
    wd.put(j, "running")
    wd.sys.util = 0
    wd.sys.other(0, 300)
    wd.sys.other(1, 300)
    wd.tick()
    j = wd.jobs("running")[0]
    ev = Path(wd.wd, "events.jsonl").read_text(encoding="utf-8")
    assert j["zero_util_min"] > 0 and "zero_util_min" in ev and j["shared"] and '"shared"' in ev



# ---------- 第四轮审查补充 ----------
def _na_for(wd, mine):
    """容器里 used_memory 读成 [N/A]：mine=True 只遮我们的进程，False 只遮别人的。"""
    real = wd.sys.gpu_procs
    wd.sys.gpu_procs = lambda: [(u, pid, None if bool(wd.sys.procs[pid]["env"].get("AR_JOB_ID")) == mine else mb)
                                for u, pid, mb in real()]


def test_own_na_memory_is_not_others(wd):
    wd.sys.n, wd.sys.total, wd.sys.spawn_mb = 1, 24000, 22000
    _na_for(wd, mine=True)
    job(wd, 1, vram_gb=5)
    for _ in range(3):
        st = wd.tick()
    assert ids(wd, "running") == ["J1"] and not wd.sys.killed
    assert st["gpus"][0]["others_mb"] == 0 and st["gpus"][0]["mine_mb"] >= 22000
    assert not wd.jobs("running")[0]["shared"]


def test_others_na_memory_counts_as_others(wd):
    wd.sys.other(0, 8000)
    _na_for(wd, mine=False)
    snap = wd.snapshot()
    assert snap["gpus"][0]["others_mb"] >= 8000


def test_unkillable_nan_settles_as_nan_after_exit(wd):
    wd.cfg["kill_wait_sec"] = 0.2
    job(wd, 1)
    wd.tick()
    kill = wd.sys.kill
    wd.sys.kill = lambda pid, sig: wd.sys.killed.append(pid)
    (Path(wd.root) / "runs/R1/log_1.txt").write_text("step 3 train_loss=nan\n")
    wd.tick()
    assert wd.jobs("running")[0]["kill_failed"]
    for pid in list(wd.sys.procs):                          # SIGKILL 迟到生效：进程没了，也没写退出码
        del wd.sys.procs[pid]
    wd.sys.kill = kill
    wd.tick()
    assert [j["result"] for j in wd.jobs("failed")] == ["nan"] and ids(wd, "pending") == ids(wd, "running") == []


def test_unkillable_yield_requeues_without_retry(wd):
    wd.cfg["kill_wait_sec"] = 0.2
    o = wd.sys.other(0, 1000)
    wd.sys.other(1, 10500)
    job(wd, 1)
    wd.tick()
    wd.sys.kill = lambda pid, sig: wd.sys.killed.append(pid)
    wd.sys.procs[o]["mb"] = 6000
    wd.tick()
    wd.sys.procs[o]["mb"] = 1000                            # 别人又降下来了：看门狗仍要把这次让卡做完
    for pid, pr in list(wd.sys.procs.items()):
        if pr["env"].get("AR_JOB_ID"):
            del wd.sys.procs[pid]
    wd.tick()
    j = wd.jobs("pending")[0]
    assert j["retries"] == 0 and "kill_failed" not in j and ids(wd, "failed") == []


def test_restart_clears_zero_util(wd):
    job(wd, 1)
    wd.tick()
    j = wd.jobs("running")[0]
    j.update(zero_since=time.time() - 2400, zero_reported=True, zero_util_min=40, quiet_min=40)
    j["started_ts"] -= 60
    wd.put(j, "running")
    for pid in list(wd.sys.procs):
        del wd.sys.procs[pid]
    wd.sys.util = 0
    wd.tick()                                               # 进程消失 → 重排
    wd.tick()                                               # 重新启动
    j = wd.jobs("running")[0]
    assert j["attempt"] == 2 and j["zero_util_min"] < 1 and not j.get("zero_reported") and j["quiet_min"] < 1


def test_idle_card_visible_when_queue_too_big(wd):
    job(wd, 1, vram_gb=20)                                  # 队列里只有放不下的大任务：两张空卡仍要报出来
    st = wd.tick()
    assert st["idle_gpus"] == [0, 1] and not st["idle_with_queue"] and ids(wd, "pending") == ["J1"]

def test_corrupt_gz_does_not_crash(disk):
    (disk / "runs/bad/log_1.txt.gz").write_bytes(b"\x1f\x8b\x08\x00garbage")
    diskclean.plan(str(disk), ["bad"], ["cited"])


def test_move_refuses_links_inside(disk, tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("本机不能建软链接")
    os.symlink("../log_1.txt", disk / "runs/keep/checkpoints/latest.pt")
    (tmp_path / "dest").mkdir()
    with pytest.raises(SystemExit, match="链接"):
        diskclean.move(str(disk), "keep", str(tmp_path / "dest"), 0)


def test_plan_only_touches_checkpoints_dir(disk):
    for n in ("eval_predictions.pt", "features.pt", "best.pt"):    # 运行目录顶层的 .pt：可能是结果，不是存档
        (disk / "runs/keep" / n).write_text(n)
    (disk / "runs/bad/split.pt").write_text("数据划分")
    got = paths(diskclean.plan(str(disk), ["bad"], ["cited"]))
    assert not any(p.endswith(("eval_predictions.pt", "features.pt", "split.pt")) for p in got)
    assert "runs/keep/best.pt" not in got and "runs/keep/checkpoints/e1.pt" in got


def test_queue_tmp_files_ignored(disk):
    (disk / "queue/running/J2.json.123.tmp").write_text("{半个")
    assert "runs/keep/checkpoints/e1.pt" in paths(diskclean.plan(str(disk), ["bad"], ["cited"]))


# ---------- Gemini 第五轮 ----------
def test_yield_skips_unkillable_and_stops_another(wd):
    wd.cfg["kill_wait_sec"] = 0.2
    wd.sys.n = 1
    o = wd.sys.other(0, 500)
    job(wd, 1, vram_gb=2)
    wd.tick()
    job(wd, 2, vram_gb=2)
    wd.tick()
    assert sorted(ids(wd, "running")) == ["J1", "J2"]
    j2 = wd.jobs("running")[[j["job_id"] for j in wd.jobs("running")].index("J2")]
    j2["kill_failed"], j2["kill_failed_action"] = "停不掉", "yield"
    wd.put(j2, "running")
    real = wd.sys.kill
    wd.sys.kill = lambda pid, sig: (wd.sys.killed.append(pid) if wd.sys.procs[pid]["env"].get("AR_JOB_ID") == "J2"
                                    else real(pid, sig))
    wd.sys.procs[o]["mb"] = 2500                          # 别人涨了：剩余低于余量
    wd.tick()
    assert "J1" in ids(wd, "pending") and "J2" in ids(wd, "running")


def test_others_small_na_still_shared(wd):
    wd.sys.other(0, 600)
    _na_for(wd, mine=False)
    snap = wd.snapshot()
    assert snap["gpus"][0]["others_mb"] > 200 and snap["gpus"][1]["others_mb"] == 0
