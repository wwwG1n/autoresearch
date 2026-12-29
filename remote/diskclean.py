#!/usr/bin/env python3
"""远端磁盘清理与搬运（横切规则 C）。只用标准库，兼容 Python 3.8。

  plan   生成待删清单（只看不删）。标准输入读 JSON：
         {"discard": [已判定丢弃的 run_id], "protect": [被 leaderboard/CLAIMS 引用的 run_id]}
  apply  按清单删除：删之前逐个用同一套白名单重新核对，大小或时间变了就跳过
  survey 只看不改：项目所在盘剩多少、有哪些已结束的运行能搬、同机还有哪些盘能写
  move   把某次运行的 checkpoints 目录搬到别的盘：复制 → 校验哈希 → 原位置留软链接 → 删源文件

白名单（其余一律不删）：
  ① 已判定丢弃的运行的存档；② 其他运行的中间存档（保留 best / last / final 和最新一个）；
  ③ runs/ 下的 __pycache__ 和超过 1 天的临时文件；④ 已有内容相同的 .gz 归档的日志。
正在跑或排队的运行、protect 里的运行、软链接、runs/ 以外的任何东西都不碰。
"""
import argparse
import contextlib
import datetime
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
import zlib

CKPT_EXT = (".pt", ".pth", ".ckpt", ".safetensors")
KEEP_WORDS = ("best", "last", "final")
TMP_EXT = (".tmp", ".temp", ".partial")


def iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def sha(path, opener=open):
    h = hashlib.sha256()
    with opener(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


@contextlib.contextmanager
def wd_mutex(root):
    """和看门狗的调度轮次互斥（同一个 .wd/mutex 锁）：避免"刚好在重排"时把任务当成不在跑。"""
    try:
        import fcntl
    except ImportError:                                # Windows 上的单元测试
        yield
        return
    os.makedirs(os.path.join(root, ".wd"), exist_ok=True)
    with open(os.path.join(root, ".wd", "mutex"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def active_runs(root):
    out = set()
    for s in ("pending", "running"):
        d = os.path.join(root, "queue", s)
        for fn in os.listdir(d) if os.path.isdir(d) else []:
            if not fn.endswith(".json"):                # 看门狗写到一半的 *.json.<pid>.tmp
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    out.add(json.load(f)["run_id"])
            except (OSError, ValueError, KeyError):
                raise SystemExit("队列文件 %s 读不了，无法确认哪些运行在用，停止清理" % fn)
    return out


def walk_files(base):
    """不跟随链接地列出普通文件。"""
    for dp, dns, fns in os.walk(base, followlinks=False):
        dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))]
        for fn in fns:
            p = os.path.join(dp, fn)
            if not os.path.islink(p):
                yield p


def plan(root, discard, protect):
    root = os.path.realpath(root)
    runs = os.path.join(root, "runs")
    both = set(discard) & set(protect)
    if both:
        raise SystemExit("这些运行既标了丢弃又被引用，请先理清：%s" % sorted(both))
    busy = active_runs(root)
    items = []

    def add(p, run, why):
        st = os.stat(p)
        items.append({"path": os.path.relpath(p, root), "size": st.st_size, "mtime": st.st_mtime, "run": run, "why": why})

    for run in sorted(os.listdir(runs)) if os.path.isdir(runs) else []:
        rd = os.path.join(runs, run)
        if os.path.islink(rd) or not os.path.isdir(rd) or run in busy or run in protect:
            continue                                   # 被引用的运行整个不碰（含缓存和日志）
        files = list(walk_files(rd))
        # 只认 checkpoints/ 里的存档：运行目录里别处的 .pt 可能是预测结果、特征或数据划分，删了找不回
        ckdir = os.path.join(rd, "checkpoints") + os.sep
        ck = [p for p in files if p.endswith(CKPT_EXT) and p.startswith(ckdir)]
        if run in discard:
            for p in ck:
                add(p, run, "① 已丢弃运行的存档")
        elif len(ck) > 1:
            named = [p for p in ck if any(w in os.path.basename(p).lower() for w in KEEP_WORDS)]
            # 认不出哪个是最佳存档时不删：宁可占地方，也不能删错
            if any("best" in os.path.basename(p).lower() for p in named):
                newest = max(ck, key=os.path.getmtime)
                for p in ck:
                    if p not in named and p != newest:
                        add(p, run, "② 中间存档（已保留最佳和最后一个）")
        for p in files:
            if "__pycache__" in p.split(os.sep):
                add(p, run, "③ 缓存")
            elif p.endswith(TMP_EXT) and time.time() - os.path.getmtime(p) > 86400:
                add(p, run, "③ 超过 1 天的临时文件")
            elif os.path.isfile(p + ".gz") and p.endswith((".txt", ".log")):
                try:
                    same = sha(p) == sha(p + ".gz", gzip.open)
                except (OSError, EOFError, zlib.error):   # 压缩包坏了：当成不一样，不删
                    same = False
                if same:
                    add(p, run, "④ 已归档压缩的重复日志")
    u = shutil.disk_usage(root)
    return {"root": root, "time": iso(), "discard": sorted(discard), "protect": sorted(protect), "items": items,
            "total_gb": round(sum(i["size"] for i in items) / 1e9, 3), "free_pct": round(100.0 * u.free / u.total, 1)}


REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "ntfs", "ntfs3", "fuseblk", "exfat", "nfs", "nfs4", "cifs", "lustre", "ceph", "beegfs"}
STORE = "autoresearch_store"


def _mounts():
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            rows = [x.split() for x in f]
    except OSError:
        return []
    return [r[1].encode().decode("unicode_escape") for r in rows if len(r) > 3 and r[2] in REAL_FS and "rw" in r[3].split(",")]


def survey(root, spare=None):
    root = os.path.realpath(root)
    u = shutil.disk_usage(root)
    dev, seen, disks = os.stat(root).st_dev, set(), []
    user = os.path.basename(os.path.expanduser("~"))
    for m in ([spare] if spare else _mounts()):
        if m.startswith(("/boot", "/snap", "/var/lib/docker")):
            continue
        # 只在自己写得进去的地方放：盘的根目录，或盘上以自己账号命名的文件夹
        d = next((x for x in (m, os.path.join(m, user)) if os.path.isdir(x) and os.access(x, os.W_OK | os.X_OK)), None)
        try:
            if d is None or os.stat(d).st_dev == dev or os.stat(d).st_dev in seen:
                continue
            seen.add(os.stat(d).st_dev)
            v = shutil.disk_usage(d)
        except OSError:
            continue
        disks.append({"dir": d if spare else os.path.join(d, STORE), "free": v.free, "total": v.total})
    busy, runs, movable = active_runs(root), os.path.join(root, "runs"), []
    for run in sorted(os.listdir(runs)) if os.path.isdir(runs) else []:
        ck = os.path.join(runs, run, "checkpoints")
        if run in busy or os.path.islink(os.path.join(runs, run)) or os.path.islink(ck) or not os.path.isdir(ck):
            continue
        size = sum(os.path.getsize(p) for p in walk_files(ck))
        if size:
            movable.append({"run": run, "size": size})
    return {"free": u.free, "total": u.total, "disks": sorted(disks, key=lambda x: -x["free"]),
            "movable": sorted(movable, key=lambda x: -x["size"])}


def log(root, rec):
    rec["time"] = iso()
    os.makedirs(os.path.join(root, ".wd"), exist_ok=True)
    with open(os.path.join(root, ".wd", "disk_log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def apply(root, pl, protect):
    """重新生成一遍清单，只删两次都在白名单里、且大小和时间没变的文件。"""
    root = os.path.realpath(root)
    if os.path.realpath(pl["root"]) != root:
        raise SystemExit("清单不是这个项目的")
    with wd_mutex(root):
        return _apply(root, pl, protect)


def _apply(root, pl, protect):
    fresh = {i["path"]: i for i in plan(root, pl["discard"], sorted(set(pl["protect"]) | set(protect)))["items"]}
    done, skipped = [], []
    for it in pl["items"]:
        cur = fresh.get(it["path"])
        p = os.path.join(root, it["path"])
        ok = cur and cur["size"] == it["size"] and cur["mtime"] == it["mtime"] and \
            os.path.realpath(p).startswith(os.path.join(root, "runs") + os.sep)
        if not ok:
            skipped.append(it["path"])
            continue
        os.unlink(p)
        done.append(it)
        log(root, {"action": "delete", "path": it["path"], "size": it["size"], "run": it["run"], "why": it["why"]})
    u = shutil.disk_usage(root)
    return {"deleted": done, "skipped": skipped, "freed_gb": round(sum(i["size"] for i in done) / 1e9, 3),
            "free_pct": round(100.0 * u.free / u.total, 1)}


def _finish_move(root, run, src, old, target, size):
    """把 checkpoints 换成指向副本的软链接，删掉改名后的源目录。中断后重跑会从这里接着做。"""
    if not os.path.lexists(src):
        os.symlink(target, src)
    if os.path.isdir(old) and not os.path.islink(old):
        shutil.rmtree(old)
    log(root, {"action": "move", "run": run, "to": target, "size": size})
    return {"run": run, "to": target, "gb": round(size / 1e9, 3)}


def _same_tree(a, b):
    fa = sorted(os.path.relpath(p, a) for p in walk_files(a))
    fb = sorted(os.path.relpath(p, b) for p in walk_files(b))
    return fa == fb and all(sha(os.path.join(a, r)) == sha(os.path.join(b, r)) for r in fa)


def move(root, run, dest, min_free_pct):
    """复制到临时名 → 逐文件校验 → 改成正式名 → 源目录改名 → 留软链接 → 删源。
    每一步都可以中断后重跑：源目录在 checkpoints.moved 里、正式副本已校验过时，直接补完后两步。"""
    root = os.path.realpath(root)
    runs = os.path.join(root, "runs")
    if os.sep in run or "/" in run or run in {"", ".", ".."}:
        raise SystemExit("运行名不合法：%r" % run)
    rd = os.path.join(runs, run)
    src = os.path.join(rd, "checkpoints")
    old = src + ".moved"
    # 路径上任何一级是链接都拒绝：链接可能指向项目外（别人的目录），搬运会删到那边
    for p in (runs, rd):
        if os.path.islink(p) or os.path.realpath(p) != p:
            raise SystemExit("%s 是链接或经过链接，不搬" % p)
    with wd_mutex(root):
        busy = run in active_runs(root)
    if busy:
        raise SystemExit("%s 正在跑或排队，不能搬" % run)
    dest = os.path.realpath(dest)
    if os.path.basename(dest) == STORE and os.path.isdir(os.path.dirname(dest)) and not os.path.lexists(dest):
        os.mkdir(dest)
    if not os.path.isdir(dest) or dest.startswith(root + os.sep):
        raise SystemExit("目标目录不存在，或就在项目里")
    target = os.path.join(dest, os.path.basename(root) + "__" + run + "__checkpoints")
    partial = target + ".partial"
    real_dir = lambda p: os.path.isdir(p) and not os.path.islink(p)
    if real_dir(old):                                      # 上次在"源目录改名"之后中断
        if not real_dir(target):
            raise SystemExit("上次搬运中断：%s 还在，但副本 %s 不见了。源文件没丢，请人核对后处理" % (old, target))
        if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(target):
            # 软链接已建好，只差删 .moved（可能删了一半）：副本当时已逐文件校验过，剩下的必须是副本的子集且一致
            rest = [os.path.relpath(p, old) for p in walk_files(old)]
            tq = lambda r: os.path.join(target, r)
            if any(not os.path.isfile(tq(r)) or sha(os.path.join(old, r)) != sha(tq(r)) for r in rest):
                raise SystemExit("上次搬运中断：%s 里有副本没有或不一致的文件，请人核对后处理" % old)
        elif os.path.lexists(src) or not _same_tree(old, target):
            raise SystemExit("上次搬运中断：%s 还在，但副本 %s 不完整。源文件没丢，请人核对后处理" % (old, target))
        with wd_mutex(root):
            return _finish_move(root, run, src, old, target, sum(os.path.getsize(p) for p in walk_files(target)))
    if os.path.islink(src) or not os.path.isdir(src) or os.path.realpath(src) != src:
        raise SystemExit("%s 没有可搬的 checkpoints 目录（或已经搬过）" % run)
    links = [os.path.join(dp, n) for dp, dns, fns in os.walk(src) for n in dns + fns if os.path.islink(os.path.join(dp, n))]
    if links:
        raise SystemExit("checkpoints 里有链接（如 %s），搬走后可能失效或指到项目外，不搬" % links[0])
    if os.stat(dest).st_dev == os.stat(src).st_dev:
        raise SystemExit("目标和项目在同一块盘上，搬了也腾不出空间")
    files = list(walk_files(src))
    size = sum(os.path.getsize(p) for p in files)
    if real_dir(target):
        # 上次在"副本改正式名"之后、"源目录改名"之前中断（或建软链接失败已回滚）：副本完整就接着切换
        if not _same_tree(src, target):
            raise SystemExit("%s 已存在且和源不一致，不覆盖，请人核对" % target)
    elif os.path.lexists(target):
        raise SystemExit("%s 已存在，不覆盖" % target)
    else:
        if real_dir(partial):                              # 上次复制到一半：临时副本是我们自己的，先删掉再算空间
            shutil.rmtree(partial)
        elif os.path.lexists(partial):
            raise SystemExit("%s 不是目录（可能是链接），不碰" % partial)
        u = shutil.disk_usage(dest)
        if 100.0 * (u.free - size) / u.total < min_free_pct:
            raise SystemExit("搬过去后目标盘剩余会低于 %.0f%%，不搬" % min_free_pct)
        try:
            shutil.copytree(src, partial, symlinks=True)
            bad = next((p for p in files if sha(p) != sha(os.path.join(partial, os.path.relpath(p, src)))), None)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        if bad:
            shutil.rmtree(partial)
            raise SystemExit("校验失败：%s，已删掉副本，源文件没动" % bad)
    with wd_mutex(root):                               # 复制很慢，不锁；切换这一步在锁里重查
        if run in active_runs(root):
            shutil.rmtree(partial, ignore_errors=True)
            raise SystemExit("%s 复制期间又进了队列，不搬（源文件没动）" % run)
        if not real_dir(target):
            os.rename(partial, target)
        os.rename(src, old)
        try:
            os.symlink(target, src)
        except OSError:
            os.rename(old, src)
            raise
    return _finish_move(root, run, src, old, target, size)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    sub = p.add_subparsers(dest="cmd")
    sub.required = True
    sub.add_parser("plan")
    sub.add_parser("apply")
    s = sub.add_parser("survey")
    s.add_argument("--spare")
    s = sub.add_parser("move")
    s.add_argument("run")
    s.add_argument("dest")
    s.add_argument("--min-free-pct", type=float, default=10.0)
    a = p.parse_args()
    if a.cmd == "plan":
        d = json.load(sys.stdin)
        with wd_mutex(a.root):                         # 读队列时看门狗不能正在挪任务文件
            res = plan(a.root, d.get("discard") or [], d.get("protect") or [])
    elif a.cmd == "apply":
        d = json.load(sys.stdin)
        res = apply(a.root, d["plan"], d.get("protect") or [])
    elif a.cmd == "survey":
        with wd_mutex(a.root):
            res = survey(a.root, a.spare)
    else:
        res = move(a.root, a.run, a.dest, a.min_free_pct)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
