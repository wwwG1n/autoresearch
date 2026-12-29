#!/usr/bin/env python3
"""提速改动的逐位一致验证（在远端作为一个普通任务由看门狗启动，工作目录是新代码快照）。

同一条短跑命令依次执行三遍：旧代码、旧代码、新代码，比较指定输出文件的 SHA256。
- 旧代码两遍自己都对不上：这个设置本来就不可复现，无法证明新代码一致 → 不通过。
- 新代码有任何一个字节不同 → 不通过。
结论写到 $AR_RUN_DIR/speed_result.json；三遍的输出比较完就删，不占磁盘。只用标准库，兼容 Python 3.8。
"""
import argparse
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watchdog  # noqa: E402

RUNS = ("base1", "base2", "new")


def collect(d, patterns):
    """{相对路径: (sha256, 字节数)}；每个模式都必须至少匹配一个文件。"""
    out, missing = {}, []
    for pat in patterns:
        hit = [p for p in glob.glob(os.path.join(glob.escape(d), pat), recursive=True) if os.path.isfile(p)]
        if not hit:
            missing.append(pat)
        for p in hit:
            out[os.path.relpath(p, d).replace(os.sep, "/")] = (watchdog.sha256_file(p), os.path.getsize(p))
    return out, missing


def diff(a, b):
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def judge(outs, secs):
    """outs/secs：三遍的 {文件: (哈希, 大小)} 和耗时 → (状态, 说明)。"""
    b1, b2, new = outs
    d = diff(b1, b2)
    if d:
        return "base_nondeterministic", "旧代码自己跑两遍都不一致，无法证明新代码一致：%s" % ", ".join(d[:10])
    d = diff(b1, new)
    if d:
        return "mismatch", "新旧代码输出不一致：%s" % ", ".join(d[:10])
    if secs[2] >= min(secs[:2]):
        return "not_faster", "输出逐位一致，但没有变快（旧 %.1f / %.1f 秒，新 %.1f 秒）" % tuple(secs)
    return "passed", "输出逐位一致，耗时 %.1f → %.1f 秒" % (min(secs[:2]), secs[2])


def run_once(cmd, cwd, rd, limit):
    """返回 (退出码, 秒数)；超时停掉整个进程组，退出码记 None。"""
    env = dict(os.environ, AR_RUN_DIR=rd)
    t = time.time()
    p = subprocess.Popen(["bash", "-c", cmd], cwd=cwd, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        rc = p.wait(timeout=max(1.0, limit))
    except subprocess.TimeoutExpired:
        rc = None
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)      # 主命令结束后残留的子进程也要停，否则会拖慢下一遍
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
    return rc, time.time() - t


def verify(root, rd, new_dir, base, base_manifest, cmd, patterns, minutes):
    err = watchdog.Watchdog(root).check_code({"code": base, "manifest_sha256": base_manifest})
    if err:
        return {"status": "error", "detail": err}
    end = time.time() + minutes * 60
    outs, secs = [], []
    try:
        for name in RUNS:
            d = os.path.join(rd, name)
            shutil.rmtree(d, ignore_errors=True)  # 被让卡后重跑时，清掉上一次的半截输出
            os.makedirs(d)
            print("== speedcheck %s ==" % name, flush=True)
            cwd = new_dir if name == "new" else os.path.join(root, "code", base)
            rc, sec = run_once(cmd, cwd, d, end - time.time())
            if rc is None:
                return {"status": "error", "detail": "%s 没跑完就到了 %g 分钟总上限，请缩短短跑命令" % (name, minutes)}
            if rc != 0:
                return {"status": "error", "detail": "%s 退出码 %s，看日志" % (name, rc)}
            got, missing = collect(d, patterns)
            if missing or any(s == 0 for _, s in got.values()):
                return {"status": "error", "detail": "%s 缺少要比较的文件或文件为空：%s" % (
                    name, missing or [k for k, v in got.items() if v[1] == 0])}
            outs.append(got)
            secs.append(round(sec, 2))
        status, detail = judge(outs, secs)
        return {"status": status, "detail": detail, "seconds": secs, "files": sorted(outs[0])}
    finally:
        for name in RUNS:
            shutil.rmtree(os.path.join(rd, name), ignore_errors=True)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--base", required=True)
    p.add_argument("--base-manifest", required=True)
    p.add_argument("--minutes", type=float, required=True)
    p.add_argument("--cmd", required=True)
    p.add_argument("--compare", nargs="+", required=True)
    a = p.parse_args(argv)
    rd = os.environ["AR_RUN_DIR"]
    r = verify(os.environ["AR_WD_ROOT"], rd, os.getcwd(), a.base, a.base_manifest, a.cmd, a.compare, a.minutes)
    r["time"] = watchdog.iso()
    watchdog.write_json(os.path.join(rd, "speed_result.json"), r)
    print(json.dumps(r, ensure_ascii=False), flush=True)
    return 0                                      # 不一致也是正常结论，不算任务失败


if __name__ == "__main__":
    sys.exit(main())
