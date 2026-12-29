"""档案柜的服务器端：只用标准库（Python 3.8+），不安装，每次随命令一起发过来执行。

用法：vault.py <柜子目录> <操作> [参数…]，数据走 stdin/stdout。
  repo.git/          项目的 git 仓库（裸仓库）
  blobs/ab/<sha256>  不进 git 的文件，按内容编号存
  parts/             大文件传到一半的部分，可续传
  state.json         当前是哪台设备在用、文件清单、版本号；state.prev.json 是上一版
内容先传完、核对过编号，最后才换 state.json，所以中途断线不会留下半套档案。
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

SHA = re.compile(r"[0-9a-f]{64}")
KEEP_GONE = 30 * 86400          # 本地删掉的文件，柜子里再留 30 天


def die(msg):
    sys.stderr.write(msg + "\n")
    sys.exit(3)


def read(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write(p, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def digest(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


class Vault:
    def __init__(self, d):
        self.d = d

    def p(self, *a):
        return os.path.join(self.d, *a)

    def blob(self, sha):
        if not SHA.fullmatch(sha):
            die("文件编号不对：%r" % sha)
        return self.p("blobs", sha[:2], sha)

    def own(self, pid):
        o = read(self.p("owner.json"), None)
        if o is None:
            die("AR_NO_VAULT: 服务器上没有这个档案柜：%s" % self.d)
        if pid != "-" and o["project_id"] != pid:
            die("AR_OWNER_MISMATCH: %s 是另一个项目的档案柜，不碰。请换一个 remote_name" % self.d)

    @contextlib.contextmanager
    def lock(self):
        with open(self.p("lock"), "a") as f:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX)
            except ImportError:
                pass
            yield

    def init(self, pid):
        if os.path.isdir(self.d) and os.listdir(self.d) and not os.path.exists(self.p("owner.json")):
            die("AR_OWNER_MISMATCH: %s 已有别的内容，不是档案柜，不碰" % self.d)
        for x in ("blobs", "parts"):
            os.makedirs(self.p(x), exist_ok=True)
        os.chmod(self.d, 0o700)
        if not os.path.exists(self.p("owner.json")):
            write(self.p("owner.json"), {"project_id": pid})
        self.own(pid)
        if not os.path.exists(self.p("repo.git", "HEAD")):
            subprocess.run(["git", "init", "-q", "--bare", self.p("repo.git")], check=True, stdout=subprocess.DEVNULL)

    def state(self):
        u = shutil.disk_usage(self.d)
        return {"state": read(self.p("state.json"), {"rev": 0, "files": {}}), "free": u.free, "total": u.total}

    def have(self, shas):
        out = {}
        for s in shas:
            if not os.path.exists(self.blob(s)):
                part = self.p("parts", s)
                out[s] = os.path.getsize(part) if os.path.exists(part) else 0
        return out

    def keep(self, tmp, sha):
        if digest(tmp) != sha:
            os.unlink(tmp)
            die("传过来的内容和编号对不上，已丢弃：%s" % sha)
        os.makedirs(os.path.dirname(self.blob(sha)), exist_ok=True)
        os.replace(tmp, self.blob(sha))

    def put(self):
        n = 0
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as t:
            for m in t:
                self.blob(m.name)
                fd, tmp = tempfile.mkstemp(dir=self.p("parts"))
                with os.fdopen(fd, "wb") as f:
                    shutil.copyfileobj(t.extractfile(m), f)
                self.keep(tmp, m.name)
                n += 1
        return n

    def part(self, sha, offset):
        """接着往后写一块。断线重发同一块时，按位置覆盖，不会写重。"""
        self.blob(sha)
        data, p = sys.stdin.buffer.read(), self.p("parts", sha)
        size = os.path.getsize(p) if os.path.exists(p) else 0
        if size < offset:
            die("接不上：服务器上只有 %d 字节" % size)
        with open(p, "r+b" if size else "wb") as f:
            f.seek(offset)
            f.write(data)
            f.truncate()
        return os.path.getsize(p)

    def commit(self, req):
        with self.lock():
            old = read(self.p("state.json"), {"rev": 0, "files": {}})
            if old.get("nonce") == req["nonce"]:                   # 上次其实成功了，只是回话丢了
                return old
            if old["rev"] != req["expect"]:
                die("AR_CHANGED: 档案柜在这期间被别的设备更新过")
            new = req["state"]
            missing = [k for k, v in new["files"].items() if not os.path.exists(self.blob(v["blob"]))]
            if missing:
                die("还有内容没传到：%s" % "、".join(missing[:5]))
            now = time.time()
            gone = {k: v for k, v in (old.get("gone") or {}).items() if k not in new["files"] and now - v["gone_at"] < KEEP_GONE}
            for k, v in old["files"].items():
                if k not in new["files"]:
                    gone[k] = dict(v, gone_at=now)
            new.update(rev=old["rev"] + 1, nonce=req["nonce"], gone=gone)
            if old["rev"]:
                write(self.p("state.prev.json"), old)
            write(self.p("state.json"), new)
            self.clean([new, old])
            return new

    def clean(self, states):
        """只清本柜子里没有任何一版用到的内容。"""
        used = {v["blob"] for s in states for g in ("files", "gone") for v in (s.get(g) or {}).values()}
        for d, _, fs in os.walk(self.p("blobs")):
            for f in fs:
                if SHA.fullmatch(f) and f not in used:
                    os.unlink(os.path.join(d, f))
        for f in os.listdir(self.p("parts")):
            p = self.p("parts", f)
            if f in used or time.time() - os.path.getmtime(p) > 7 * 86400:
                os.unlink(p)

    def get(self, shas):
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as t:
            for s in shas:
                t.add(self.blob(s), arcname=s)

    def slice(self, sha, offset, n):
        with open(self.blob(sha), "rb") as f:
            f.seek(offset)
            sys.stdout.buffer.write(f.read(n))


def listing(base):
    out = []
    for n in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        d = os.path.join(base, n)
        if n.endswith(".vault") and os.path.exists(os.path.join(d, "owner.json")):
            s = read(os.path.join(d, "state.json"), {})
            out.append({"name": n[:-6], **{k: s.get(k) for k in ("project", "device", "time", "released")}})
    return out


def main():
    os.umask(0o077)
    d, pid, op, a = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
    v = Vault(d)
    if op == "list":
        out = listing(d)
    else:
        v.init(pid) if op == "init" else v.own(pid)
        if op in ("get", "slice"):
            v.get(json.load(sys.stdin)) if op == "get" else v.slice(a[0], int(a[1]), int(a[2]))
            return
        out = (v.state() if op in ("init", "state") else v.have(json.load(sys.stdin)) if op == "have" else v.put() if op == "put"
               else v.part(a[0], int(a[1])) if op == "part" else v.keep(v.p("parts", a[0]), a[0]) if op == "finish"
               else v.commit(json.load(sys.stdin)) if op == "commit" else die("不认识的操作 " + op))
    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
