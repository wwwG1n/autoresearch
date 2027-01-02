"""看一眼这台服务器上真实在跑的东西。只读：不写文件、不发信号。只看本账号的进程内容，别的账号只数个数。

随 ssh 命令发过去执行，不用部署。stdin 是 JSON：{"watch": [{"id", "match", "log", "news"}]}；stdout 是 JSON。Python 3.6+，只用标准库。"""
import csv
import glob
import json
import os
import re
import subprocess
import sys
import time


def smi(query):
    r = subprocess.run(["nvidia-smi", query, "--format=csv,noheader,nounits"], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return [[c.strip() for c in row] for row in csv.reader(r.stdout.splitlines()) if row]


def num(x):
    try:
        return int(float(x))
    except ValueError:
        return None


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def uptime():
    return float(read("/proc/uptime").split()[0] or 0)


def proc(pid):
    """本账号进程的信息；别人的或已经没了返回 None。"""
    try:
        if os.stat("/proc/%d" % pid).st_uid != os.getuid():
            return None
        cwd = os.readlink("/proc/%d/cwd" % pid)
    except OSError:
        return None
    cmd = read("/proc/%d/cmdline" % pid).replace(b"\0", b" ").decode("utf-8", "replace").strip()
    try:
        start = int(read("/proc/%d/stat" % pid).rsplit(b")", 1)[1].split()[19]) / float(os.sysconf("SC_CLK_TCK"))
        mins = int((uptime() - start) / 60)
    except (IndexError, ValueError):
        mins = None
    return {"pid": pid, "cmd": cmd, "cwd": cwd, "min": mins,
            "framework": b"AR_JOB_ID=" in read("/proc/%d/environ" % pid)}


def last_log(pattern, news=None):
    fs = [f for f in glob.glob(os.path.expanduser(pattern), recursive=True) if os.path.isfile(f)]
    if not fs:
        return None
    f = max(fs, key=os.path.getmtime)
    with open(f, "rb") as h:
        h.seek(0, 2)
        h.seek(max(0, h.tell() - (400000 if news else 4000)))
        text = h.read().decode("utf-8", "replace")
    lines = [x for x in text.replace("\r", "\n").splitlines() if x.strip()]
    return {"file": f, "hits": [x[:200] for x in lines if re.search(news, x)][-30:] if news else [], "min": int((time.time() - os.path.getmtime(f)) / 60),
            "tail": [x[-200:] for x in lines[-3:]]}


def main():
    watch = json.loads(sys.stdin.read() or "{}").get("watch") or []
    out = {"gpus": [], "watch": {}, "unknown": [], "gpu_error": ""}
    on = {}                                                   # pid -> [卡号]
    try:
        uuid = {}
        for r in smi("--query-gpu=index,uuid,memory.used,memory.total,utilization.gpu"):
            uuid[r[1]] = int(r[0])
            out["gpus"].append({"index": int(r[0]), "used": num(r[2]), "total": num(r[3]), "util": num(r[4]), "others": 0})
        for r in smi("--query-compute-apps=gpu_uuid,pid"):
            on.setdefault(int(r[1]), []).append(uuid.get(r[0]))
    except (OSError, RuntimeError, ValueError, IndexError, subprocess.SubprocessError) as e:
        out["gpu_error"] = str(e)[:200]
    procs = [p for p in (proc(int(x)) for x in os.listdir("/proc") if x.isdigit()) if p and p["pid"] != os.getpid()]
    mine = set(p["pid"] for p in procs)
    for pid, cards in on.items():
        for g in out["gpus"]:
            if g["index"] in cards and pid not in mine:
                g["others"] += 1
    taken = set()
    for w in watch:
        hit = [p for p in procs if not p["framework"] and (w["match"] in p["cmd"] or w["match"] in p["cwd"])]
        taken.update(p["pid"] for p in hit)
        hit.sort(key=lambda p: (p["pid"] not in on, -(p["min"] or 0)))
        out["watch"][w["id"]] = {"n": len(hit), "procs": [dict(p, cmd=p["cmd"][:160], gpu=on.get(p["pid"], [])) for p in hit[:12]],
                                 "log": last_log(w["log"], w.get("news")) if w.get("log") else None}
    out["unknown"] = [dict(p, cmd=p["cmd"][:160], gpu=on[p["pid"]]) for p in procs
                      if p["pid"] in on and p["pid"] not in taken and not p["framework"]]
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
