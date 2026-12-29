#!/usr/bin/env python3
"""远端看门狗（P0-6）。只用标准库，兼容 Python 3.8；在 GPU 服务器上常驻，不用大模型。

每一轮：
  1. 读 nvidia-smi；
  2. 检查自己的任务：结束 → 归档；进程没了 → 重排；出现 NaN → 停；
     共用卡上剩余显存低于安全余量 → 停自己的任务让出来，重排；
  3. 有卡放得下就从队列取任务启动（核对代码快照哈希、磁盘余量）；
  4. 写心跳 .wd/status.json、显卡记录 .wd/gpu_log.csv、事件 .wd/events.jsonl。

**绝不动别人的进程**：服务器账号可能多人共用，所以不按用户名判断归属。只有进程环境变量里
带有本项目 AR_WD_ROOT 和对应 AR_JOB_ID 的才算"自己的"，停任务时逐个进程核对后才发信号。

目录（root 为远端项目目录）：
  code/<指纹>/        只读代码快照 + manifest.json（本地通过跑前审查后上传）
  queue/{pending,running,done,failed}/<job_id>.json
  runs/<run_id>/      日志 log_<次数>.txt、exit_code、任务自己写的指标和存档（环境变量 AR_RUN_DIR）
"""
import argparse
import contextlib
import csv
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

VERSION = 1
DEFAULTS = {
    "interval_sec": 60,
    "margin_mb": 2048,           # 共用卡安全余量（设计 2.5 节：2 GB）
    "disk_min_free_pct": 10.0,   # 剩余低于 min(总容量×这个百分比, disk_min_free_gb) 就暂停启动新任务
    "disk_min_free_gb": 100.0,   # 大盘按百分比太严时，最多只要求留这么多 GB
    "max_jobs_per_gpu": 2,
    "gpus": None,                # 允许使用的卡号列表；None = 全部
    "reserve_sec": 300,          # 刚启动的任务显存还没涨上来，这段时间按声明值预留
    "preempt_cooldown_sec": 600, # 让出某张卡后，这段时间不再往这张卡上放任务
    "stall_min": 30,             # 日志多久没更新算"疑似卡死"（只报告，不自动停）
    "max_retries": 2,
    "kill_wait_sec": 20,         # 发 SIGTERM 后等多久再发 SIGKILL
    "zero_util_min": 30,         # 利用率连续多久接近 0 算"疑似卡死"（只报告，不自动停）
    "hidden_mb": 1024,           # 卡上已用显存比进程列表多出这么多，就当成有别人在用（图形进程、[N/A]）
}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
# 左边界不用 \b：train_loss / val_loss 里的下划线是"单词字符"，\b 会让它们漏检
NAN_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_/.-])*(loss|grad[_ ]?norm)\b[^\n]{0,40}?[=:\s]\s*[-+]?(nan|inf)\b", re.I)
ERROR_KINDS = [
    ("oom", re.compile(r"CUDA out of memory|OutOfMemoryError|CUBLAS_STATUS_ALLOC_FAILED", re.I)),
    ("disk_full", re.compile(r"No space left on device|Disk quota exceeded", re.I)),
    ("gpu_error", re.compile(r"CUDA error|uncorrectable ECC|Xid|device-side assert|NVML|no CUDA-capable device", re.I)),
    ("env", re.compile(r"ModuleNotFoundError|ImportError|command not found", re.I)),
    ("nan", NAN_RE),
]


def disk_floor_gb(cfg, disk):
    """磁盘门槛（GB）：总容量×disk_min_free_pct 和 disk_min_free_gb 取小的。
    小盘按百分比；大盘（例如 3.6T 的 10% = 360G）最多只要求留 disk_min_free_gb。"""
    pct = float(cfg.get("disk_min_free_pct") if cfg.get("disk_min_free_pct") is not None else DEFAULTS["disk_min_free_pct"])
    gb = float(cfg.get("disk_min_free_gb") if cfg.get("disk_min_free_gb") is not None else DEFAULTS["disk_min_free_gb"])
    total = disk.get("total_gb")
    if total is None and disk.get("free_gb") is not None and disk.get("free_pct"):
        total = disk["free_gb"] * 100.0 / disk["free_pct"]       # 没报总容量时用剩余量反推
    if total is None:
        return None
    return round(min(total * pct / 100.0, gb), 1)


def now():
    return time.time()


def iso(t=None):
    return datetime.datetime.fromtimestamp(t or now()).astimezone().isoformat(timespec="seconds")


def write_json(path, data):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def tail(path, n=20000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


# ---------------- 系统查询（测试时可替换） ----------------
class System(object):
    """和真实机器打交道的部分。"""

    def gpus(self):
        out = self._smi("--query-gpu=index,uuid,memory.total,memory.used,memory.free,utilization.gpu")
        res = []
        for r in out:
            util = int(r[5]) if r[5].isdigit() else 0
            res.append({"index": int(r[0]), "uuid": r[1], "total": int(r[2]), "used": int(r[3]),
                        "free": int(r[4]), "util": util})
        return res

    def gpu_procs(self):
        """[(gpu_uuid, pid, 显存 MB)]；显存读不到（容器里的 [N/A]）时是 None，和"真的是 0"区分开"""
        res = []
        for r in self._smi("--query-compute-apps=gpu_uuid,pid,used_memory"):
            res.append((r[0], int(r[1]), int(r[2]) if r[2].isdigit() else None))
        return res

    @staticmethod
    def _smi(query):
        r = subprocess.run(["nvidia-smi", query, "--format=csv,noheader,nounits"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError("nvidia-smi 失败：%s" % (r.stderr or r.stdout).strip()[:300])
        return [[c.strip() for c in row] for row in csv.reader(r.stdout.splitlines()) if row]

    def proc_env(self, pid):
        try:
            with open("/proc/%d/environ" % pid, "rb") as f:
                items = f.read().split(b"\0")
        except OSError:
            return {}
        return dict(i.decode("utf-8", "replace").split("=", 1) for i in items if b"=" in i)

    def pids(self):
        return [int(p) for p in os.listdir("/proc") if p.isdigit()]

    def kill(self, pid, sig):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, sig)

    def disk(self, path):
        u = shutil.disk_usage(path)
        return {"free_gb": round(u.free / 1e9, 1), "free_pct": round(100.0 * u.free / u.total, 1),
                "total_gb": round(u.total / 1e9, 1)}

    def spawn(self, argv, env, cwd, log):
        with open(log, "ab") as f:
            return subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=f,
                                    stderr=subprocess.STDOUT, start_new_session=True).pid


# ---------------- 看门狗 ----------------
class Watchdog(object):
    def __init__(self, root, system=None):
        self.root = os.path.realpath(root)
        self.sys = system or System()
        self.wd = os.path.join(self.root, ".wd")
        for d in ("queue/pending", "queue/running", "queue/done", "queue/failed", "runs", "code", ".wd"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        self.cfg = dict(DEFAULTS)
        self.cfg.update(read_json(os.path.join(self.wd, "config.json"), {}) or {})

    # ----- 队列 -----
    def qdir(self, state):
        return os.path.join(self.root, "queue", state)

    def jobs(self, state):
        out = []
        for fn in sorted(os.listdir(self.qdir(state))):
            if fn.endswith(".json"):
                j = read_json(os.path.join(self.qdir(state), fn))
                if isinstance(j, dict) and j.get("job_id") == fn[:-5]:
                    out.append(j)
                else:
                    self.event("bad_job_file", file="%s/%s" % (state, fn))
        return out

    def put(self, job, state, old=None):
        """先写新位置再删旧位置；中途崩溃最多出现两份，由 reconcile 处理。"""
        write_json(os.path.join(self.qdir(state), job["job_id"] + ".json"), job)
        if old and old != state:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.qdir(old), job["job_id"] + ".json"))

    def find(self, job_id):
        for s in ("running", "pending", "done", "failed"):
            j = read_json(os.path.join(self.qdir(s), job_id + ".json"))
            if j:
                return s, j
        return None, None

    def event(self, kind, **kw):
        rec = {"time": iso(), "kind": kind}
        rec.update(kw)
        with open(os.path.join(self.wd, "events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def reconcile(self):
        """崩溃恢复：同一任务出现在多个状态时，保留更靠后的状态。"""
        seen = set()
        for s in ("done", "failed", "running", "pending"):
            for j in self.jobs(s):
                if j["job_id"] in seen:
                    os.unlink(os.path.join(self.qdir(s), j["job_id"] + ".json"))
                    self.event("dup_removed", job=j["job_id"], state=s)
                seen.add(j["job_id"])

    def submit(self, job):
        if not isinstance(job, dict):
            raise ValueError("任务必须是 JSON 对象")
        for k in ("job_id", "run_id", "exp_id", "code"):
            if not ID_RE.match(str(job.get(k) or "")):
                raise ValueError("%s 不合法：%r" % (k, job.get(k)))
        if not str(job.get("cmd") or "").strip():
            raise ValueError("cmd 不能为空")
        if not isinstance(job.get("vram_gb"), (int, float)) or job["vram_gb"] <= 0:
            raise ValueError("vram_gb 必须是正数")
        if not isinstance(job.get("est_hours"), (int, float)) or job["est_hours"] <= 0:
            raise ValueError("est_hours 必须是正数")
        if not re.match(r"^[0-9a-f]{64}$", str(job.get("manifest_sha256") or "")):
            raise ValueError("缺少代码快照的 manifest_sha256")
        s, old = self.find(job["job_id"])
        if old:
            raise ValueError("任务 %s 已存在（%s），不能重复提交" % (job["job_id"], s))
        for st in ("pending", "running", "done", "failed"):
            if any(j["run_id"] == job["run_id"] for j in self.jobs(st)):
                raise ValueError("run_id %s 已被占用（%s）" % (job["run_id"], st))
        err = self.check_code(job)
        if err:
            raise ValueError(err)
        job = dict(job)
        job.update(submitted_at=iso(), attempt=0, retries=0)
        job.setdefault("priority", 5)
        job.setdefault("gpus", 1)
        self.put(job, "pending")
        self.event("submitted", job=job["job_id"], exp=job["exp_id"])
        return job

    # ----- 代码快照 -----
    def check_code(self, job):
        """代码快照必须和提交时的清单完全一致（通过跑前审查的就是这一份）。"""
        d = os.path.join(self.root, "code", job["code"])
        mp = os.path.join(d, "manifest.json")
        if not os.path.isfile(mp):
            return "代码快照 %s 不存在" % job["code"]
        if sha256_file(mp) != job["manifest_sha256"]:
            return "代码快照 %s 的清单被改动" % job["code"]
        man = read_json(mp, {})
        actual = set()
        for dp, dns, fns in os.walk(d):
            dns[:] = [x for x in dns if x != "__pycache__"]
            for fn in fns:
                rel = os.path.relpath(os.path.join(dp, fn), d).replace(os.sep, "/")
                if rel != "manifest.json":
                    actual.add(rel)
        extra, missing = sorted(actual - set(man)), sorted(set(man) - actual)
        if extra or missing:
            return "代码快照 %s 文件不一致：多出 %s，缺少 %s" % (job["code"], extra[:3], missing[:3])
        bad = [p for p, h in man.items() if sha256_file(os.path.join(d, p)) != h]
        return "代码快照 %s 内容被改动：%s" % (job["code"], bad[:3]) if bad else None

    # ----- 进程归属 -----
    def is_mine(self, pid, job_id=None):
        env = self.sys.proc_env(pid)
        return env.get("AR_WD_ROOT") == self.root and (
            bool(env.get("AR_JOB_ID")) if job_id is None else env.get("AR_JOB_ID") == job_id)

    def job_pids(self, job_id):
        return [p for p in self.sys.pids() if p != os.getpid() and self.is_mine(p, job_id)]

    def kill_job(self, job_id, wait=None):
        """只给确认是本任务的进程发信号；每次发之前重新核对，避免 PID 被复用。全部退出返回 True。"""
        wait = self.cfg["kill_wait_sec"] if wait is None else wait
        for sig, limit in ((signal.SIGTERM, wait), (getattr(signal, "SIGKILL", 9), min(5.0, wait))):
            end = now() + limit
            for p in self.job_pids(job_id):
                if self.is_mine(p, job_id):
                    self.sys.kill(p, sig)
            while now() < end:
                if not self.job_pids(job_id):
                    return True
                time.sleep(0.2)
        return not self.job_pids(job_id)

    # ----- 任务生命周期 -----
    def run_dir(self, job):
        return os.path.join(self.root, "runs", job["run_id"])

    def log_path(self, job):
        return os.path.join(self.run_dir(job), "log_%d.txt" % job["attempt"])

    def start(self, job, gpus):
        rd = self.run_dir(job)
        os.makedirs(rd, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(rd, "exit_code"))
        job["attempt"] += 1
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (job.get("env") or {}).items()})
        env.update(AR_WD_ROOT=self.root, AR_JOB_ID=job["job_id"], AR_RUN_DIR=rd, AR_EXP_ID=job["exp_id"],
                   AR_ATTEMPT=str(job["attempt"]), AR_CMD=job["cmd"], PYTHONDONTWRITEBYTECODE="1",
                   PYTHONUNBUFFERED="1", CUDA_DEVICE_ORDER="PCI_BUS_ID",
                   CUDA_VISIBLE_DEVICES=",".join(str(g["index"]) for g in gpus))
        # 外层 bash 负责记录退出码：看门狗重启后也能知道任务怎么结束的
        wrapper = 'bash -c "$AR_CMD"; rc=$?; echo $rc > "$AR_RUN_DIR/exit_code.tmp"; ' \
                  'mv "$AR_RUN_DIR/exit_code.tmp" "$AR_RUN_DIR/exit_code"; exit $rc'
        job.update(gpu_index=[g["index"] for g in gpus], gpu_uuid=[g["uuid"] for g in gpus],
                   started_at=iso(), started_ts=now(), shared=any(g["others_mb"] > 200 for g in gpus),
                   others_at_start_mb=max(g["others_mb"] for g in gpus), peak_mb=0, util_sum=0, util_n=0,
                   stall_reported=False, zero_util_min=0, quiet_min=0)
        for k in ("last_error", "kill_failed", "kill_failed_action", "kill_failed_gpu", "zero_since", "zero_reported"):
            job.pop(k, None)
        self.put(job, "running", old="pending")       # 先落状态再启动：崩溃后会被当成"进程没了"重排
        pid = self.sys.spawn(["bash", "-c", wrapper], env, os.path.join(self.root, "code", job["code"]),
                             self.log_path(job))
        job["pid"] = pid
        self.put(job, "running")
        write_json(os.path.join(rd, "job.json"), job)
        self.event("started", job=job["job_id"], gpu=job["gpu_index"], attempt=job["attempt"], shared=job["shared"])

    def finish(self, job, state, kind, detail=""):
        job.update(ended_at=iso(), result=kind, detail=detail[-1500:])
        job["hours"] = round((now() - job.get("started_ts", now())) / 3600.0, 3)
        self.put(job, state, old="running")
        os.makedirs(self.run_dir(job), exist_ok=True)
        write_json(os.path.join(self.run_dir(job), "job.json"), job)
        self.event(state, job=job["job_id"], result=kind, hours=job["hours"])

    def requeue(self, job, why, count_retry=True):
        """重排。意外死亡计入重试次数；主动让卡不计。"""
        if count_retry:
            job["retries"] += 1
            if job["retries"] > job.get("max_retries", self.cfg["max_retries"]):
                self.finish(job, "failed", "too_many_retries", why)
                return
        job["last_error"] = why
        self.put(job, "pending", old="running")
        self.event("requeued", job=job["job_id"], why=why)

    @staticmethod
    def classify(text):
        for kind, rx in ERROR_KINDS:
            if rx.search(text):
                return kind
        return "error"

    def check_running(self, snap):
        for job in self.jobs("running"):
            jid, rd = job["job_id"], self.run_dir(job)
            ec = None
            with contextlib.suppress(OSError, ValueError):
                with open(os.path.join(rd, "exit_code")) as f:
                    ec = int(f.read().strip())
            log = self.log_path(job)
            if job.get("kill_failed"):
                # 上次停不掉：每轮再试；停掉（或自己退出）以后按当时要做的事结算，不能当成"进程意外消失"重排
                if self.job_pids(jid) and not self.kill_job(jid):
                    self.put(job, "running")
                    continue
                act, gpu = job.pop("kill_failed_action", ""), job.pop("kill_failed_gpu", None)
                why = job.pop("kill_failed")
                if act == "nan":
                    self.finish(job, "failed", "nan", tail(log, 1500))
                    continue
                if act == "yield":
                    self.cooldown(gpu or job["gpu_uuid"])
                    self.requeue(job, why, count_retry=False)
                    continue
                # leftover：主命令早已退出，残留进程现在停掉了，往下按退出码正常结算
            if ec is not None:
                if self.job_pids(jid) and not self.kill_job(jid):   # 主命令结束了，后台子进程还在占资源
                    self.kill_failed(job, "主命令已退出，残留子进程停不掉", "leftover")
                    continue
                text = tail(log)
                if ec == 0 and NAN_RE.search(tail(log, 4000)) and not job.get("allow_nan"):
                    self.finish(job, "failed", "nan", tail(log, 1500))
                elif ec == 0:
                    self.finish(job, "done", "ok")
                else:
                    kind = self.classify(text)
                    # 共用卡上 OOM 多半是别人涨了显存，换卡再试；独占时是配置问题，交给巡查 agent
                    if kind == "oom" and job.get("shared"):
                        self.cooldown(job["gpu_uuid"])
                        self.requeue(job, "共用卡上 OOM")
                    else:
                        self.finish(job, "failed", kind, text[-1500:])
                continue
            if not self.job_pids(jid):
                # 外层 bash 写完 exit_code 才退出：进程没了以后再读一次，避开"刚好在两步之间结束"的情况
                if os.path.exists(os.path.join(rd, "exit_code")):
                    continue                           # 下一轮按正常结束处理
                if now() - job.get("started_ts", 0) > 10:
                    self.requeue(job, "进程消失且没有退出码（被杀、机器重启或看门狗启动时崩溃）")
                continue
            mine = sum(snap["mine"].get(jid, {}).values())
            job["peak_mb"] = max(job.get("peak_mb", 0), mine)
            gs = [g for g in snap["gpus"] if g["uuid"] in job["gpu_uuid"]]
            if gs:
                u = sum(g["util"] for g in gs) / float(len(gs))
                job["util_sum"] += u
                job["util_n"] += 1
                if any(g["others_mb"] > 200 for g in gs) and not job.get("shared"):
                    job["shared"] = True
                    self.event("shared", job=jid, gpu=job["gpu_index"])
                if u <= 2:
                    job.setdefault("zero_since", now())
                else:
                    job.pop("zero_since", None)
                    job.pop("zero_reported", None)
                zm = (now() - job["zero_since"]) / 60.0 if job.get("zero_since") else 0
                job["zero_util_min"] = round(zm, 1)
                if zm > self.cfg["zero_util_min"] and now() - job.get("started_ts", now()) > 600 \
                        and not job.get("zero_reported"):
                    job["zero_reported"] = True
                    self.event("suspect_stall", job=jid, zero_util_min=round(zm), gpu=job["gpu_index"])
            if NAN_RE.search(tail(log, 4000)) and not job.get("allow_nan"):
                if not self.kill_job(jid):
                    self.kill_failed(job, "出现 NaN，但进程停不掉", "nan")
                    continue
                self.finish(job, "failed", "nan", tail(log, 1500))
                continue
            try:
                quiet = (now() - os.path.getmtime(log)) / 60.0
            except OSError:
                quiet = 0
            job["quiet_min"] = round(quiet, 1)
            if quiet > job.get("stall_min", self.cfg["stall_min"]) and not job.get("stall_reported"):
                job["stall_reported"] = True
                self.event("suspect_stall", job=jid, quiet_min=round(quiet), gpu=job["gpu_index"])
            self.put(job, "running")

    def kill_failed(self, job, why, action, gpu=None):
        """进程停不掉（例如卡在驱动调用里）：任务留在 running，不重排也不结算，
        免得新旧两次尝试共用运行目录和退出码。记下停掉之后要做什么（nan 判失败 / yield 让卡重排 /
        leftover 按退出码结算），下一轮再试，同一任务只报一次事件。"""
        if not job.get("kill_failed"):
            job.update(kill_failed=why, kill_failed_action=action, kill_failed_gpu=gpu)
            self.event("kill_failed", job=job["job_id"], why=why, gpu=job.get("gpu_index"))
        self.put(job, "running")

    def cooldown(self, uuids):
        p = os.path.join(self.wd, "cooldown.json")
        d = read_json(p, {}) or {}
        for u in uuids:
            d[u] = now() + self.cfg["preempt_cooldown_sec"]
        write_json(p, d)

    def yield_shared(self, snap):
        """卡上有别人的进程且剩余显存低于安全余量：停我们最近启动的任务让出来。每张卡每轮最多停一个。"""
        for g in snap["gpus"]:
            if g["others_mb"] <= 200 or g["free"] >= self.cfg["margin_mb"]:
                continue
            # 已经停不掉的任务由 check_running 每轮重试，这里换一个能停的让出来，不能卡在它身上
            ours = [j for j in self.jobs("running") if g["uuid"] in j["gpu_uuid"] and not j.get("kill_failed")]
            if not ours:
                continue
            job = max(ours, key=lambda j: j.get("started_ts", 0))
            mine = snap["mine"].get(job["job_id"], {}).get(g["uuid"], 0)   # vram_gb 是单卡需求
            why = "共用卡 %d 剩余显存 %d MB，低于安全余量，主动让出" % (g["index"], g["free"])
            if mine > job["vram_gb"] * 1024:           # 我们自己超了声明值：改成实测值，避免反复上车下车
                job["vram_gb"] = round(mine / 1024.0 + 0.5, 1)
                why += "（实际显存超过立项声明，已按实测改为 %s GB）" % job["vram_gb"]
            if not self.kill_job(job["job_id"]):
                self.kill_failed(job, why + "；但进程停不掉", "yield", [g["uuid"]])
                continue
            self.cooldown([g["uuid"]])
            self.requeue(job, why, count_retry=False)
            self.event("yielded", job=job["job_id"], gpu=g["index"], free_mb=g["free"])

    # ----- 调度 -----
    def snapshot(self):
        gpus = self.sys.gpus()
        mine, others, na_mine, na_other = {}, {}, {}, set()
        for uuid, pid, mb in self.sys.gpu_procs():
            env = self.sys.proc_env(pid)
            if env.get("AR_WD_ROOT") == self.root and env.get("AR_JOB_ID"):
                m = mine.setdefault(env["AR_JOB_ID"], {})
                m[uuid] = m.get(uuid, 0) + (mb or 0)
                if mb is None:
                    na_mine.setdefault(uuid, set()).add(env["AR_JOB_ID"])
            else:
                others[uuid] = others.get(uuid, 0) + (mb or 0)
                if mb is None:
                    na_other.add(uuid)
        for g in gpus:
            g["mine_mb"] = sum(m.get(g["uuid"], 0) for m in mine.values())
            g["others_mb"] = others.get(g["uuid"], 0)
            # 图形进程不在 compute-apps 里，容器里 used_memory 还可能是 [N/A]：按"已用减去看得见的"补上
            hidden = g.get("used", 0) - g["mine_mb"] - g["others_mb"]
            if hidden > self.cfg["hidden_mb"]:
                jobs = sorted(na_mine.get(g["uuid"], ()))
                if jobs and g["uuid"] not in na_other:
                    # 读不到的只有我们自己的进程：看不见的显存是我们的。算成别人的会让我们给自己让卡、反复重排
                    for jid in jobs:
                        mine[jid][g["uuid"]] += hidden // len(jobs)
                    g["mine_mb"] += hidden
                else:
                    g["others_mb"] += hidden
            elif g["uuid"] in na_other:
                # 看得见别人的进程但读不到显存：哪怕"看不见的部分"很小，也要按有人在用算（共用卡要留余量、要让卡）
                g["others_mb"] = max(g["others_mb"], hidden, 201)
        return {"gpus": gpus, "mine": mine}

    def cards(self, snap):
        """每张允许使用的卡：我们在上面的任务数、扣掉爬升期预留后的可用显存、是否在冷却期。"""
        cool = read_json(os.path.join(self.wd, "cooldown.json"), {}) or {}
        running = self.jobs("running")
        cards = []
        for g in snap["gpus"]:
            if self.cfg["gpus"] is not None and g["index"] not in self.cfg["gpus"]:
                continue
            on = [j for j in running if g["uuid"] in j["gpu_uuid"]]
            reserve = 0
            for j in on:                               # 还在爬升期的任务按声明值预留
                if now() - j.get("started_ts", 0) < self.cfg["reserve_sec"]:
                    used = snap["mine"].get(j["job_id"], {}).get(g["uuid"], 0)
                    reserve += max(0, j["vram_gb"] * 1024 - used)
            cards.append({"g": g, "n": len(on), "avail": g["free"] - reserve, "cool": cool.get(g["uuid"], 0) > now()})
        return cards

    def fits(self, card, need_mb):
        return not card["cool"] and card["n"] < self.cfg["max_jobs_per_gpu"] and card["avail"] >= need_mb

    @staticmethod
    def idle_ok(card, job):
        """idle_only 的任务（提速验证）只上没有任何人在用的卡。"""
        return not job.get("idle_only") or (card["n"] == 0 and card["g"]["others_mb"] <= 200)

    def schedule(self, snap):
        """返回 {job_id: 没启动的原因}。"""
        waiting = {}
        pending = sorted(self.jobs("pending"), key=lambda j: (j.get("priority", 5), j.get("submitted_at", "")))
        if not pending:
            return waiting
        if os.path.exists(os.path.join(self.wd, "PAUSE")):
            return {j["job_id"]: "队列已暂停：" + tail(os.path.join(self.wd, "PAUSE"), 200).strip() for j in pending}
        disk = self.sys.disk(self.root)
        floor = disk_floor_gb(self.cfg, disk)
        if floor is not None and disk["free_gb"] < floor:
            return {j["job_id"]: "磁盘剩余 %.1f GB（%.1f%%），低于门槛 %.1f GB" % (disk["free_gb"], disk["free_pct"], floor)
                    for j in pending}
        cards = self.cards(snap)
        for job in pending:
            need = job["vram_gb"] * 1024 + self.cfg["margin_mb"]
            fit = [c for c in cards if self.fits(c, need) and self.idle_ok(c, job)]
            if len(fit) < job.get("gpus", 1) and job.get("idle_only"):
                waiting[job["job_id"]] = "只用空卡的任务，在等完全空闲的卡"
                continue
            if len(fit) < job.get("gpus", 1):
                best = max([c["avail"] for c in cards] or [0])
                waiting[job["job_id"]] = "没有放得下的卡：需要 %d MB（含余量），最空的卡可用 %d MB" % (need, best)
                continue
            err = self.check_code(job)
            if err:
                job["started_ts"] = now()
                self.put(job, "running", old="pending")
                self.finish(job, "failed", "code_mismatch", err)
                continue
            # 优先没人用的卡，其次我们任务少的，再次剩余最多的
            fit.sort(key=lambda c: (c["g"]["others_mb"] > 200, c["n"], -c["avail"]))
            use = fit[:job.get("gpus", 1)]
            try:
                self.start(job, [c["g"] for c in use])
            except OSError as e:
                self.finish(job, "failed", "start_error", str(e))
                continue
            for c in use:
                c["n"] += 1
                c["avail"] -= job["vram_gb"] * 1024
        return waiting

    def tick(self):
        st = {"version": VERSION, "time": iso(), "ts": now(), "pid": os.getpid(), "root": self.root}
        try:
            snap = self.snapshot()
        except Exception as e:                         # 查不到显卡时不启动、不停任何任务
            self.event("gpu_query_failed", error=str(e)[:300])
            st["error"] = "gpu_query_failed: %s" % str(e)[:300]
            write_json(os.path.join(self.wd, "status.json"), st)
            return st
        self.check_running(snap)
        self.yield_shared(snap)
        waiting = self.schedule(snap)
        running, pending = self.jobs("running"), self.jobs("pending")
        usable = [g for g in snap["gpus"] if self.cfg["gpus"] is None or g["index"] in self.cfg["gpus"]]
        # 设计 2.5 节："可用" = 剩余显存够放任务（含 2 GB 余量），有没有别人的进程都算；
        # "能用却没用" = 某个排队任务确实放得下（卡数也够），却没在跑（暂停、磁盘满等）
        cards = self.cards(snap)
        need = lambda j: j["vram_gb"] * 1024 + self.cfg["margin_mb"]
        floor = min([4096 + self.cfg["margin_mb"]] + [need(j) for j in pending])   # 排队的都太大时也要看见空卡
        idle = [c["g"]["index"] for c in cards if self.fits(c, floor)]
        stuck = any(len([c for c in cards if self.fits(c, need(j)) and self.idle_ok(c, j)]) >= j.get("gpus", 1) for j in pending)
        st.update(gpus=snap["gpus"], disk=self.sys.disk(self.root), idle_gpus=idle,
                  idle_with_queue=stuck, waiting=waiting,
                  running=[self._brief(j) for j in running],
                  pending=[j["job_id"] for j in pending],
                  pending_hours=round(sum(j["est_hours"] * j.get("gpus", 1) for j in pending), 2),  # 卡·小时
                  n_done=len(self.jobs("done")), n_failed=len(self.jobs("failed")))
        write_json(os.path.join(self.wd, "status.json"), st)
        with open(os.path.join(self.wd, "gpu_log.csv"), "a", encoding="utf-8") as f:
            for g in usable:
                ids = "+".join(j["job_id"] for j in running if g["uuid"] in j["gpu_uuid"])
                f.write("%s,%d,%d,%d,%d,%s,%d\n" % (iso(), g["index"], g["util"], g["free"], g["others_mb"], ids,
                                                    len(pending)))
        return st

    @staticmethod
    def _brief(j):
        d = {k: j.get(k) for k in ("job_id", "run_id", "exp_id", "gpu_index", "started_at", "started_ts", "est_hours",
                                   "shared", "peak_mb", "vram_gb", "quiet_min", "attempt", "kill_failed",
                                   "zero_util_min", "reserve", "gpus")}
        d["util_avg"] = round(j["util_sum"] / j["util_n"], 1) if j.get("util_n") else None
        return d

    def loop(self):
        import fcntl
        lock = open(os.path.join(self.wd, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("已有看门狗在运行")
        os.set_inheritable(lock.fileno(), False)
        stop = os.path.join(self.wd, "STOP")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(stop)
        self.event("watchdog_started", pid=os.getpid())
        self.reconcile()
        while not os.path.exists(stop):
            try:
                with self.mutex():
                    self.tick()
            except Exception as e:                     # 单轮出错不退出，留下记录
                self.event("tick_error", error="%s: %s" % (type(e).__name__, str(e)[:300]))
            end = now() + self.cfg["interval_sec"]
            while now() < end and not os.path.exists(stop):
                time.sleep(1)
        self.event("watchdog_stopped")

    @contextlib.contextmanager
    def mutex(self):
        """一轮调度和人工/巡查命令互斥。"""
        import fcntl
        with open(os.path.join(self.wd, "mutex"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def alive(wd):
    """看门狗是否在跑（以文件锁为准，不看 PID）。"""
    import fcntl
    with open(os.path.join(wd.wd, "lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True


def main(argv=None):
    p = argparse.ArgumentParser(description="autoresearch 远端看门狗")
    p.add_argument("--root", required=True)
    sub = p.add_subparsers(dest="cmd")
    sub.required = True
    for c in ("run", "start", "stop", "status", "submit", "resume", "once"):
        sub.add_parser(c)
    s = sub.add_parser("pause")
    s.add_argument("--reason", required=True)
    s = sub.add_parser("stop-job")
    s.add_argument("job_id")
    s.add_argument("--reason", required=True)
    s.add_argument("--requeue", action="store_true")
    s = sub.add_parser("events")
    s.add_argument("--since", type=float, default=0, help="时间戳（秒）")
    s = sub.add_parser("configure")
    s.add_argument("json")
    s = sub.add_parser("check-code")
    s.add_argument("code")
    s.add_argument("manifest_sha256")
    a = p.parse_args(argv)
    w = Watchdog(a.root)
    if a.cmd == "run":
        w.loop()
    elif a.cmd == "once":
        with w.mutex():
            print(json.dumps(w.tick(), ensure_ascii=False))
    elif a.cmd == "start":
        if alive(w):
            print("看门狗已在运行")
            return 0
        with open(os.path.join(w.wd, "watchdog.log"), "ab") as f:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--root", w.root, "run"], stdin=subprocess.DEVNULL,
                             stdout=f, stderr=subprocess.STDOUT, start_new_session=True, cwd=w.root)
        for _ in range(50):
            time.sleep(0.2)
            if alive(w):
                print("看门狗已启动")
                return 0
        print("看门狗没有启动成功：\n" + tail(os.path.join(w.wd, "watchdog.log"), 2000))
        return 1
    elif a.cmd == "stop":
        with open(os.path.join(w.wd, "STOP"), "w") as f:
            f.write(iso())
        print("已通知看门狗退出（正在跑的任务不受影响）")
    elif a.cmd == "status":
        st = read_json(os.path.join(w.wd, "status.json"), {}) or {}
        st["alive"] = alive(w)
        st["age_sec"] = round(now() - st["ts"]) if st.get("ts") else None
        st["paused"] = os.path.exists(os.path.join(w.wd, "PAUSE"))
        st["failed"] = [{k: j.get(k) for k in ("job_id", "exp_id", "run_id", "result", "ended_at", "detail", "reserve",
                                               "shared", "hours")} for j in w.jobs("failed")]
        st["done"] = [{k: j.get(k) for k in ("job_id", "exp_id", "run_id", "hours", "ended_at", "reserve", "shared")}
                      for j in w.jobs("done")]
        print(json.dumps(st, ensure_ascii=False))
    elif a.cmd == "check-code":                       # 上传前核对远端已有的快照：完整一致才复用
        if not ID_RE.match(a.code):
            print("快照名不合法")
            return 1
        err = w.check_code({"code": a.code, "manifest_sha256": a.manifest_sha256})
        print(err or "OK")
        return 1 if err else 0
    elif a.cmd == "submit":
        with w.mutex():
            j = w.submit(json.load(sys.stdin))
        print("已入队 %s" % j["job_id"])
    elif a.cmd == "pause":
        with open(os.path.join(w.wd, "PAUSE"), "w", encoding="utf-8") as f:
            f.write(a.reason)
        w.event("paused", reason=a.reason)
        print("已暂停启动新任务（正在跑的不停）")
    elif a.cmd == "resume":
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(w.wd, "PAUSE"))
        w.event("resumed")
        print("已恢复")
    elif a.cmd == "stop-job":
        with w.mutex():
            s, j = w.find(a.job_id)
            if s == "pending":
                j["started_ts"] = now()
                w.put(j, "running", old="pending")
                w.finish(j, "failed", "cancelled", a.reason)
            elif s == "running":
                if not w.kill_job(a.job_id):
                    print("进程没能全部停掉，请检查")
                    return 1
                if a.requeue:
                    w.requeue(j, a.reason, count_retry=False)
                else:
                    w.finish(j, "failed", "stopped", a.reason)
            else:
                print("任务 %s 不在排队或运行中" % a.job_id)
                return 1
        print("已停止 %s" % a.job_id)
    elif a.cmd == "events":
        with contextlib.suppress(FileNotFoundError):
            with open(os.path.join(w.wd, "events.jsonl"), encoding="utf-8") as f:
                for line in f:
                    with contextlib.suppress(ValueError, KeyError):
                        t = datetime.datetime.fromisoformat(json.loads(line)["time"]).timestamp()
                        if t >= a.since:
                            print(line.rstrip())
    elif a.cmd == "configure":
        new = json.loads(a.json)
        bad = set(new) - set(DEFAULTS)
        if bad:
            raise SystemExit("不认识的配置项：%s" % sorted(bad))
        cur = read_json(os.path.join(w.wd, "config.json"), {}) or {}
        cur.update(new)
        for k in [k for k, v in cur.items() if v is None]:   # null = 恢复默认（servers.yaml 里删掉了这一项）
            del cur[k]
        write_json(os.path.join(w.wd, "config.json"), cur)
        print("配置已写入（重启看门狗后生效）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as e:
        print("错误：%s" % e, file=sys.stderr)
        sys.exit(2)
