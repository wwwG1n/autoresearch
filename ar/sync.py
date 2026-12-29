"""档案柜：把整个项目在服务器上存一份，换电脑时取出来接着干。

- ar sync setup --ssh <主机> [--root 目录]    指定放哪台服务器（只放一台）
- ar sync push                                 传一次；巡查、提交实验、交接、睡眠模式会自动做
- ar sync release --handoff <交接单>           要换设备了：传完、交出项目、给出交接提示词
- ar sync list / clone                         新电脑上：看有哪些项目 / 拉下来接手
- ar sync take                                 这台以前用过，换回来继续
- ar sync status

git 里的内容走 git（带完整历史，只许往前加，不强推）；不进 git 的文件按内容编号存。
聊天记录不加密，同账号的人看得到；里面的密码、密钥会遮掉。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

from . import locks, project, remote
from .common import ARError, STATE_FILE, find_project_root, load_yaml, now_iso, process_lock, save_yaml, sha256_file
from .projscan import SECRET_RE, SKIP_DIRS

CONF = "config/sync.yaml"
LOCAL = ".git/ar-sync.json"
HOME = Path.home() / ".autoresearch"
BIG = 1 << 30                                                 # 单个文件或整个文件夹超过 1 GB：列出来问用户
BATCH = 64 << 20
AUTO_MIN, AUTO_BYTES = 20 * 60, 200 << 20                     # 自动传：两次至少隔 20 分钟；要传的太多就改成提醒
TRANSCRIPTS = ".claude/ar_sessions/transcripts"
PRIVATE = ("handoff/records/", ".claude/ar_sessions/")        # 聊天记录和会话状态：遮掉密码再传
MACHINE = {".claude/settings.local.json", ".claude/ar_exempt.json", ".claude/ar_grants.json"}   # 只对这台机器有效
CACHE = (SKIP_DIRS - {".git", ".idea", ".vscode"}) | {".ipynb_checkpoints", ".mypy_cache", ".ruff_cache"}


# ---------------- 配置和本机状态 ----------------
def conf(root: Path) -> dict | None:
    """档案柜在哪。项目里没写就用这台电脑的默认值；都没有返回 None（要问用户）。"""
    c = load_yaml(root / CONF, default={}) or {}
    v = c.get("vault") or load_yaml(HOME / "vault.yaml", default=None)
    if not v:
        return None
    if not isinstance(v, dict) or not v.get("ssh") or not re.fullmatch(r"[A-Za-z0-9._/~-]+", str(v.get("root") or "autoresearch")):
        raise ARError(f"{CONF}：vault 要写 ssh（主机），root 只能用字母数字和 . _ / ~ -")
    if str(v["ssh"]).startswith("-"):
        raise ARError(f"{CONF}：ssh 主机名不对：{v['ssh']}")
    return {"name": str(v["ssh"]), **v, "include": c.get("include") or [], "exclude": c.get("exclude") or []}


def _need(root: Path) -> dict:
    c = conf(root)
    if not c:
        raise ARError("还没指定档案柜放哪台服务器。先问用户，再运行 ar sync setup --ssh <主机> --root <目录>")
    return c


def device() -> dict:
    p = HOME / "device.json"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"id": uuid.uuid4().hex, "name": socket.gethostname()}, ensure_ascii=False), encoding="utf-8")
    return json.loads(p.read_text(encoding="utf-8"))


def local(root: Path) -> dict:
    try:
        return json.loads((root / LOCAL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_local(root: Path, **kw) -> dict:
    d = {**local(root), **kw}
    tmp = root / (LOCAL + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, root / LOCAL)
    return d


def inactive(root: Path) -> str | None:
    """这台设备已经把项目交出去了：返回说明。只看本机记录，不联网，hook 每次都会问。"""
    d = local(root)
    if d.get("inactive") and not d.get("merging"):            # 两边改岔后，要能在这台上合并
        return (f"项目现在在另一台设备上（{d['inactive']}），这台不能改，避免两边改岔。"
                "用户要在这台继续时，直接运行 ar sync take")
    return None


def _dir(root: Path, c: dict) -> str:
    return remote.remote_root(root, c) + ".vault"


def _call(c: dict, d: str, pid: str, op: str, *args, stdin: bytes | None = None, timeout: int = 1800) -> bytes:
    return remote.ssh(c, remote.script(c, remote.REMOTE_SRC / "vault.py", d, pid, op, *args), stdin, timeout=timeout)


def _js(x) -> bytes:
    return json.dumps(x, ensure_ascii=False).encode("utf-8")


# ---------------- git ----------------
def _git(root: Path, *args, check: bool = True) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=root, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise ARError(f"git {args[0]} 失败：{(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip() if r.returncode == 0 else ""


def _url(c: dict, d: str) -> str:
    return f"{c['ssh']}:{d}/repo.git"


def _net_git(root: Path, *args) -> None:
    """要联网的 git 命令：只在连不上时重试。"""
    env = {**os.environ, "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15", "GIT_TERMINAL_PROMPT": "0"}
    for i in range(4):
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            return
        if re.search(r"rejected|non-fast-forward", r.stderr):
            raise ARError("档案柜里有这台没有的提交，两边改岔了，没有覆盖。运行 ar sync take，会自动合并")
        if not remote.CONN_ERR.search(r.stderr) or i == 3:
            raise ARError(f"git {args[0]} 失败：{r.stderr.strip()[-400:]}")
        time.sleep(5 * (i + 1))


def _is_ancestor(root: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=root, capture_output=True).returncode == 0


def _secrets_in_git(root: Path) -> list[str]:
    """历史提交里也算：推上去的是整个历史。"""
    names = _git(root, "log", "--all", "--format=", "--name-only", "--diff-filter=AR").splitlines() + _git(root, "ls-files").splitlines()
    return sorted({n for n in names if n and SECRET_RE.match(n.rsplit("/", 1)[-1])})


# ---------------- 不进 git 的文件 ----------------
def _walk(base: Path):
    for cur, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in CACHE and not locks.is_link(Path(cur) / d)]
        for f in files:
            yield Path(cur) / f


def transcripts(root: Path) -> dict[str, Path]:
    """本项目各个会话的原始聊天记录：换设备后写交接单要靠它。"""
    from .session import SESS_DIR, SID_RE, exempt_list
    skip, out = set(exempt_list(root)), {}
    for p in (root / SESS_DIR).glob("*.json"):
        try:
            t = json.loads(p.read_text(encoding="utf-8")).get("transcript")
        except (OSError, ValueError):
            continue
        if t and Path(t).is_file():
            out[p.stem] = Path(t)
    # Claude 按项目路径分文件夹，但中文都会变成横线，不同项目可能撞在一起：逐个核对记录里写的目录
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root))
    for p in (Path.home() / ".claude" / "projects" / slug).glob("*.jsonl"):
        if SID_RE.fullmatch(p.stem) and p.stem not in out and _from_here(root, p):
            out[p.stem] = p
    return {k: v for k, v in out.items() if k not in skip}


def _from_here(root: Path, p: Path) -> bool:
    with open(p, encoding="utf-8", errors="replace") as f:
        for _, line in zip(range(50), f):
            try:
                cwd = json.loads(line).get("cwd")
            except (ValueError, AttributeError):
                continue
            if cwd:
                return locks.rel_of(root, cwd) is not None
    return False


def _raw_locked(root: Path) -> list[str]:
    """锁定的文件按字节核对。git 在另一台电脑上可能换掉换行符，这类文件要原样另存一份。"""
    fs = []
    for e in locks.load_locks(root)["locked"]:
        fs += [e["path"]] if e.get("kind") == "file" else [f"{e['path']}/{k}" for k, v in (e.get("manifest") or {}).items() if v.startswith("F:")]
    fs = [f for f in fs if (root / f).is_file()]
    if not fs:
        return []
    r = subprocess.run(["git", "check-attr", "-z", "--stdin", "text"], cwd=root, input="\0".join(fs).encode(), capture_output=True, check=True)
    x = r.stdout.decode("utf-8", "replace").split("\0")
    return [x[i] for i in range(0, len(x) - 2, 3) if x[i + 2] != "unset"]


def collect(root: Path, c: dict) -> tuple[dict[str, Path], list[tuple[str, int]], list[str]]:
    """返回 (要传的 {相对路径: 实际文件}, 太大要问用户的 [(路径, 字节)], 按规则不传的)。"""
    z = subprocess.run(["git", "ls-files", "-z", "-o", "-i", "--exclude-standard"], cwd=root, capture_output=True, check=True)
    cand: dict[str, Path] = {}
    names = [x for x in z.stdout.decode("utf-8", "surrogateescape").split("\0") if x]
    subs = [x.split("\t", 1)[1] + "/" for x in _git(root, "ls-files", "-s").splitlines() if x.startswith("160000")]
    for n in names + subs:                                    # 以 / 结尾的是套在里面的另一个 git 仓库：整个带上
        for p in _walk(root / n) if n.endswith("/") else [root / n]:
            cand[p.relative_to(root).as_posix()] = p
    never, sizes, tops = [], {}, {}
    for rel, p in list(cand.items()):
        parts = rel.split("/")
        if CACHE & set(parts[:-1]) or parts[-1].endswith((".pyc", ".pyo")) or _private(rel) and rel.endswith((".lock", ".tmp")):
            del cand[rel]
        elif SECRET_RE.match(parts[-1]) and ".git" not in parts or rel in MACHINE:
            never.append(rel)
            del cand[rel]
        elif parts[0] == "runs" and "_full" in parts or not p.is_file() or locks.is_link(p):
            del cand[rel]
        else:
            sizes[rel] = p.stat().st_size
            tops[parts[0]] = tops.get(parts[0], 0) + sizes[rel]
    hit = lambda rel, xs: any(rel == x.strip("/") or rel.startswith(x.strip("/") + "/") for x in map(str, xs))
    ask: dict[str, int] = {}
    for rel, n in sizes.items():
        top = rel.split("/")[0]
        if hit(rel, c["exclude"]):
            del cand[rel]
        elif not hit(rel, c["include"]) and (n >= BIG or tops[top] >= BIG and "/" in rel):
            k = rel if tops[top] < BIG or "/" not in rel else top + "/"
            ask[k] = ask.get(k, 0) + n
            del cand[rel]
    for f in _raw_locked(root):
        cand[f] = root / f
    for sid, p in transcripts(root).items():
        cand[f"{TRANSCRIPTS}/{sid}.jsonl"] = p
    return cand, sorted(ask.items(), key=lambda x: -x[1]), sorted(never)


# ---------------- 遮密码 ----------------
# 聊天记录不加密，同账号的人看得到；但里面常有随手写的服务器密码，明文放上去别人就能登录。只遮值，其余一字不动
MASK = "【已遮住】"
_VALUE = r"([!-~]{6,}?)(?=[\s\"'\\\\,;，。；、）)<]|[^!-~]|$)"
SECRET_TEXT = [re.compile(r"((?:密码|口令)(?:\s*(?:是|为|[:：=]))?\s*\\*[\"'`]?)" + _VALUE),
               re.compile(r"((?:password|passwd|passphrase|api[_-]?key|secret)\\*[\"'`]?\s*[:=]\s*\\*[\"'`]?)" + _VALUE, re.I),
               re.compile(r"()\b((?:sk-|gh[pousr]_|github_pat_|hf_|xox[bp]-|AKIA)[A-Za-z0-9_-]{16,})"),
               re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)(.+?)(?=-----END|$)", re.S)]


def mask(text: str) -> str:
    for rx in SECRET_TEXT:
        text = rx.sub(lambda m: m.group(1) + MASK, text)
    return text


def _private(rel: str) -> bool:
    return rel.startswith(PRIVATE)


def _content(rel: str, p: Path) -> bytes | Path:
    """要传的内容：聊天记录是遮过密码的字节，其余就是文件本身。"""
    return mask(p.read_text(encoding="utf-8", errors="replace")).encode("utf-8") if _private(rel) else p


def _sha(x: bytes | Path) -> str:
    return hashlib.sha256(x).hexdigest() if isinstance(x, bytes) else sha256_file(x)


# ---------------- 上传 ----------------
def _hashes(root: Path, files: dict[str, Path]) -> tuple[dict, dict]:
    """算每个文件的编号；大小和修改时间没变就用上次的。"""
    old, out, cache = local(root).get("cache") or {}, {}, {}
    for rel, p in files.items():
        try:
            st = p.stat()
            sig = [st.st_size, st.st_mtime_ns]
            c = old.get(rel)
            sha = c[2] if c and c[:2] == sig else _sha(_content(rel, p))
        except OSError:                                       # 正在被写或刚被删：这次跳过，下次再传
            continue
        cache[rel], out[rel] = [*sig, sha], (sha, st.st_size)
    return out, cache


def _upload(c: dict, d: str, pid: str, items: dict) -> set[str]:
    """items：{内容编号: 文件路径或字节}。小的打包，大的切块续传。返回没传成的编号：文件正在被写，内容变了，下次再传。"""
    changed: set[str] = set()
    if not items:
        return changed
    need = json.loads(_call(c, d, pid, "have", stdin=_js(list(items))))
    size = lambda x: len(x) if isinstance(x, bytes) else x.stat().st_size
    buf, n, batches = [], 0, []
    for sha, at in need.items():
        x = items[sha]
        if size(x) > BATCH:
            with io.BytesIO(x) if isinstance(x, bytes) else open(x, "rb") as f:
                f.seek(at)
                while True:
                    data = f.read(BATCH)
                    if not data:
                        break
                    _call(c, d, pid, "part", sha, at, stdin=data)
                    at += len(data)
            try:
                _call(c, d, pid, "finish", sha)
            except ARError as e:
                if "对不上" not in str(e):
                    raise
                changed.add(sha)
            continue
        if n + size(x) > BATCH:
            batches, buf, n = batches + [buf], [], 0
        buf.append(sha)
        n += size(x)
    for b in batches + [buf]:
        if not b:
            continue
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as t:
            for sha in b:
                data = items[sha] if isinstance(items[sha], bytes) else items[sha].read_bytes()
                if hashlib.sha256(data).hexdigest() != sha:
                    changed.add(sha)
                    continue
                ti = tarfile.TarInfo(sha)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
        _call(c, d, pid, "put", stdin=out.getvalue())
    return changed


def _held(st: dict) -> str:
    return f"{st.get('device')}，上次传是 {st.get('time')}"


def _busy(root: Path):
    return process_lock(root / ".git" / "ar-sync.lock", "正在同步，等它做完再试")


def push(root: Path, release: bool = False, limit: int | None = None) -> dict:
    """传一次。返回 {files, ask, never, notes}。git 历史先传，文件随后，最后才更新清单。"""
    why = inactive(root)
    if why:
        raise ARError(why)
    c, pid, me = _need(root), remote.project_id(root), device()
    d, notes = _dir(root, c), []
    with _busy(root):
        got = json.loads(_call(c, d, pid, "init"))
        st = got["state"]
        if st["rev"] and st.get("device_id") != me["id"]:
            _save_local(root, inactive=_held(st))
            raise ARError(inactive(root) or "两边改岔了还没合完：合完后运行 ar sync take")
        if st["rev"] and st.get("released"):
            raise ARError("项目已经交出去了，要在这台继续先运行 ar sync take")
        bad = [x for x in _secrets_in_git(root) if x not in c["include"]]
        if bad:
            raise ARError("git 里（包括历史提交）有像是密钥的文件，没有上传：" + "、".join(bad[:10]) +
                          f"。请用户看过：不是密钥就写进 {CONF} 的 include，是密钥就先从历史里清掉并换掉它")
        if not (load_yaml(root / CONF, default={}) or {}).get("vault"):   # 用的是这台电脑的默认值：写进项目，换了设备也知道在哪
            _write_conf(root, {k: c[k] for k in ("name", "ssh", "root", "python") if c.get(k)})
        remote.pin_name(root)
        project.git_checkpoint(root, "checkpoint: 传档案柜前")
        files, ask, never = collect(root, c)
        bad_locks = locks.verify(root)
        notes += [f"锁定不一致：{x}" for x in bad_locks]
        hs, cache = _hashes(root, files)
        man, items, late = {}, {}, 0
        for rel, (sha, size) in hs.items():
            old = st["files"].get(rel)
            if old and old["sha"] == sha:
                man[rel] = old
                continue
            if limit is not None and size > limit:            # 自动传时不拖住巡查，大的留给手动
                late += 1
                if old:
                    man[rel] = old
                continue
            try:
                x = _content(rel, files[rel])
            except OSError:
                continue
            if isinstance(x, bytes):                          # 聊天记录随时在变长，以这一刻读到的为准
                sha, size = _sha(x), len(x)
                cache[rel][2] = sha
            items[sha] = x
            if limit is not None:
                limit -= size
            man[rel] = {"sha": sha, "blob": sha, "size": size}
        if late:
            notes.append(f"还有 {late} 个较大的文件没传，请在后台运行 ar sync push")
        total = sum(len(x) if isinstance(x, bytes) else x.stat().st_size for x in items.values())
        if got["free"] - total < min(got["total"] * 0.1, 100 << 30):
            raise ARError(f"服务器磁盘不够：还剩 {got['free'] / 2**30:.0f} GB，这次要传 {total / 2**30:.1f} GB。请用户决定清理还是换地方")
        _net_git(root, "push", "-q", _url(c, d), "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*",
                 "+refs/ar/*:refs/ar/*", "+HEAD:refs/ar/head")
        moved = _upload(c, d, pid, items)
        for rel in [k for k, v in man.items() if v["blob"] in moved]:
            man.pop(rel)
            cache.pop(rel, None)
            if rel in st["files"]:
                man[rel] = st["files"][rel]
        new = {"project": project.load_state(root).get("project"), "device_id": me["id"], "device": me["name"], "time": now_iso(),
               "released": release, "head": _git(root, "rev-parse", "HEAD"), "branch": _git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False),
               "autocrlf": _git(root, "config", "core.autocrlf", check=False),
               "locks": None if bad_locks else sha256_file(root / locks.LOCKS_FILE), "ask": ask, "files": man}
        st = json.loads(_call(c, d, pid, "commit", stdin=_js({"expect": st["rev"], "nonce": uuid.uuid4().hex, "state": new})))
        _save_local(root, rev=st["rev"], files={k: v["sha"] for k, v in man.items()}, cache=cache, time=st["time"], tried=time.time(),
                    error=None, inactive="已经交出，等另一台接手" if release else None)
    return {"files": len(man), "sent": len(items), "bytes": total, "ask": ask, "never": never, "notes": notes, "time": st["time"], "name": c["name"]}


def auto(root: Path, force: bool = False) -> str | None:
    """各个环节顺手传一次。传不成只提醒，不影响正在做的事；下次自动补上。"""
    try:
        if not conf(root):
            return "还没指定档案柜，换设备接不上。请问用户放哪台服务器，再运行 ar sync setup"
        d = local(root)
        if d.get("inactive"):
            return inactive(root) or "两边改岔了还没合完：合完后运行 ar sync take"
        if not d.get("rev"):
            return "档案柜还没传过第一次，请在后台运行 ar sync push"
        if not force and time.time() - (d.get("tried") or 0) < AUTO_MIN:
            return None
        _save_local(root, tried=time.time())
        r = push(root, limit=AUTO_BYTES)
        return "；".join([f"已传到 {r['name']}"] + r["notes"])
    except (ARError, OSError, ValueError, subprocess.SubprocessError) as e:
        if (root / ".git").is_dir():
            _save_local(root, error=str(e)[:300])
        return f"这次没传成（不影响实验，下次自动补）：{e}"


# ---------------- 取回 ----------------
def _download(c: dict, d: str, pid: str, want: dict[str, int]):
    """逐个给出 (内容编号, 装着内容的临时文件)。"""
    import tempfile
    small, n, batches = [], 0, []
    with tempfile.TemporaryDirectory() as td:
        for sha, size in want.items():
            if size > BATCH:
                p = Path(td) / sha
                with open(p, "wb") as f:
                    while True:
                        data = _call(c, d, pid, "slice", sha, f.tell(), BATCH)
                        f.write(data)
                        if len(data) < BATCH:
                            break
                yield sha, p
                continue
            if n + size > BATCH:
                batches, small, n = batches + [small], [], 0
            small.append(sha)
            n += size
        for b in batches + [small]:
            if b:
                with tarfile.open(fileobj=io.BytesIO(_call(c, d, pid, "get", stdin=_js(b)))) as t:
                    for m in t:
                        p = Path(td) / "one"
                        with open(p, "wb") as f:
                            shutil.copyfileobj(t.extractfile(m), f)
                        yield m.name, p


def _restore(root: Path, c: dict, d: str, pid: str, st: dict, base: dict, tracked: bool) -> list[str]:
    """把档案柜里的文件放回本地。两边都改过的不覆盖：本地的留着，另存一份 .from-<设备>。"""
    notes, todo = [], {}
    in_git = set(_git(root, "ls-files").splitlines())
    here = transcripts(root)
    for rel, v in st["files"].items():
        dst = (root / rel).resolve()
        top = locks.key(rel.split("/")[0])
        if not dst.is_relative_to(root.resolve()) or top == ".git" or rel in MACHINE:
            raise ARError(f"档案柜里有不该出现的路径：{rel}")
        if rel in in_git and not tracked:
            continue
        src = here.get(Path(rel).stem) if rel.startswith(TRANSCRIPTS + "/") else None
        cur = next((_sha(_content(rel, p)) for p in (dst, src) if p and p.is_file()), None)
        if cur == v["sha"]:
            continue
        clash = cur is not None and rel not in in_git and cur != base.get(rel)
        if clash and base.get(rel) == v["sha"]:               # 只有本地改过
            continue
        if clash:
            dst = dst.with_name(f"{dst.name}.from-{re.sub(r'[^A-Za-z0-9_-]', '_', str(st.get('device')))}")
            notes.append(f"两边都改过，没有覆盖：本地的 {rel}，档案柜的另存为 {dst.name}")
        todo.setdefault(v["blob"], []).append((dst, v))
    sizes = {b: x[0][1]["size"] for b, x in todo.items()}
    for blob, p in _download(c, d, pid, sizes):
        for dst, v in todo[blob]:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            shutil.copyfile(p, tmp)
            if sha256_file(tmp) != v["sha"]:
                tmp.unlink()
                raise ARError(f"取回的 {dst.name} 内容和编号对不上，没有写入")
            os.replace(tmp, dst)
    return notes


def _fetch(root: Path, c: dict, d: str) -> None:
    _net_git(root, "fetch", "-q", "--no-auto-gc", _url(c, d), "+refs/heads/*:refs/ar-remote/heads/*", "refs/tags/*:refs/tags/*",
             "+refs/ar/head:refs/ar-remote/head")


def rebind(root: Path) -> None:
    """换了电脑：hook 和状态栏里写死的 python 路径换成这台的。"""
    p = root / project.SETTINGS_TEMPLATE
    d = json.loads(p.read_text(encoding="utf-8-sig"))
    if "ar.statusline" in str(d.get("statusLine")):
        d.pop("statusLine")
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    project._write_hook_settings(root)


def _missing(st: dict, me: dict) -> list[str]:
    if st.get("device_id") == me["id"] or st.get("released"):
        return []
    return [f"另一台没有先交出就接手了（{_held(st)}）。它在那之后的改动不在这里，也不会丢：下次在那台接手时会自动合并"]


def _commit_claim(root: Path, c: dict, d: str, pid: str, st: dict, me: dict) -> dict:
    new = {**{k: v for k, v in st.items() if k not in {"rev", "nonce", "gone"}}, "device_id": me["id"], "device": me["name"], "released": False,
           "taken": {"time": now_iso(), "from": st.get("device")}}
    return json.loads(_call(c, d, pid, "commit", stdin=_js({"expect": st["rev"], "nonce": uuid.uuid4().hex, "state": new})))


MACHINE_GIT = [project.SETTINGS_TEMPLATE, ".codex/hooks.json", ".agents/hooks.json"]


def _merge(root: Path, apart: list[str], cur: str, st: dict) -> list[str]:
    """两台都改过：自动合并，两边的提交都留着。只有同一处改得不一样才停下来，由 agent 自己合，不问用户。"""
    notes = []
    for b in apart:
        r = f"refs/ar-remote/heads/{b}"
        if b != cur:                                          # 没在用的分支：内容按这台的，另一台的另存成一个分支
            other = _git(root, "rev-parse", "--short", r)
            _git(root, "update-ref", f"refs/heads/{b}-other-{other}", r)
            c = _git(root, "commit-tree", f"refs/heads/{b}^{{tree}}", "-p", f"refs/heads/{b}", "-p", r, "-m", "合并两台设备的历史")
            _git(root, "update-ref", f"refs/heads/{b}", c)
            notes.append(f"分支 {b} 两台都改过：{b} 保持这台的内容，另一台的存成 {b}-other-{other}")
            continue
        before = _git(root, "rev-parse", "--short", "HEAD")
        _git(root, "update-ref", f"refs/ar/backup/merge-{before}", "HEAD")
        _git(root, "merge", "-q", "--no-commit", "--no-ff", r, check=False)
        if not (root / ".git" / "MERGE_HEAD").exists():
            raise ARError(f"合并没有开始，什么都没动。这台的内容在提交 {before}，看 git status 查原因")
        # 主线等锁定内容、项目状态以最后在用的那台为准；写死本机路径的设置随后会重写
        names = set(_git(root, "ls-tree", "-r", "--name-only", r).splitlines())
        fixed = [x for x in [STATE_FILE, locks.LOCKS_FILE, *MACHINE_GIT, *locks.locked_at(_git(root, "show", f"{r}:{locks.LOCKS_FILE}"))]
                 if x in names or any(n.startswith(x + "/") for n in names)]
        _git(root, "checkout", r, "--", *fixed)
        bad = _git(root, "diff", "--name-only", "--diff-filter=U").splitlines()
        if bad:
            _save_local(root, inactive=_held(st), merging=True, conflicts=bad)
            raise ARError("两台改了同一处，其余已自动合好。你自己合完下面这些文件，两边有用的内容都留下，不用问用户；"
                          f"合完再运行一次 ar sync take：{'、'.join(bad)}（合并前这台的内容在提交 {before}）")
        _git(root, "commit", "-q", "--no-verify", "-m", "合并两台设备的改动")
        notes.append(f"两台都改过，已自动合并，两边的提交都在。项目状态和锁定内容以另一台为准，合并前这台的内容在提交 {before}")
    return notes


def _trust_locks(root: Path, st: dict) -> None:
    """锁定清单和另一台上核对无误时的一模一样，就直接认，不用人再确认。对不上的不认，巡查会一直报。"""
    if st.get("locks") and (root / locks.LOCKS_FILE).is_file() and sha256_file(root / locks.LOCKS_FILE) == st["locks"]:
        locks.init_witness(root)


def take(root: Path) -> list[str]:
    """这台接手：先把档案柜里的新内容并进来，都成功了才登记成在这台。"""
    c, pid, me = _need(root), remote.project_id(root), device()
    d = _dir(root, c)
    with _busy(root):
        st = json.loads(_call(c, d, pid, "state"))["state"]
        if not st["rev"]:
            raise ARError("档案柜还是空的，直接运行 ar sync push")
        left = [f for f in local(root).get("conflicts") or [] if (root / f).is_file() and re.search(rb"^(<{7}|>{7}) ", (root / f).read_bytes(), re.M)]
        if left:
            raise ARError("这些文件的冲突还没合完：" + "、".join(left))
        gap = _missing(st, me)
        project.git_checkpoint(root, "checkpoint: 接手前这台的内容")
        _fetch(root, c, d)
        cur, branch = _git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False), st.get("branch")
        heads = {x.split("/", 3)[3] for x in _git(root, "for-each-ref", "--format=%(refname)", "refs/ar-remote/heads").splitlines()}
        fwd, apart = [], []
        for b in sorted(heads):
            r = f"refs/ar-remote/heads/{b}"
            if not _git(root, "rev-parse", "-q", "--verify", f"refs/heads/{b}", check=False) or _is_ancestor(root, f"refs/heads/{b}", r):
                fwd.append(b)
            elif not _is_ancestor(root, r, f"refs/heads/{b}"):
                apart.append(b)
        merged = _merge(root, apart, cur, st)
        for b in fwd:
            if b == cur:
                _git(root, "merge", "-q", "--ff-only", f"refs/ar-remote/heads/{b}")
            else:
                _git(root, "update-ref", f"refs/heads/{b}", f"refs/ar-remote/heads/{b}")
        if branch and branch != cur:
            _git(root, "checkout", "-q", branch)
        same = st.get("locks") == sha256_file(root / locks.LOCKS_FILE)   # 锁定清单一致，锁定文件才照档案柜的字节写
        notes = _restore(root, c, d, pid, st, local(root).get("files") or {}, same)
        _trust_locks(root, st)
        st = _commit_claim(root, c, d, pid, st, me)
        _save_local(root, rev=st["rev"], files={k: v["sha"] for k, v in st["files"].items()}, inactive=None, merging=None, conflicts=None, error=None, time=st["time"])
        rebind(root)
        project.git_checkpoint(root, "换设备：在这台继续")
    return gap + merged + notes + _after(root)


def clone(ssh_: str, base: str, name: str, dest: Path, python: str | None = None) -> list[str]:
    """新电脑：整个项目拉下来。失败时把没拉完的文件夹清掉，不留半套。"""
    c = {"name": ssh_, "ssh": ssh_, "root": base, "python": python, "include": [], "exclude": []}
    if not remote.ID_RE.match(name) or not re.fullmatch(r"[A-Za-z0-9._/~-]+", base) or ssh_.startswith("-"):
        raise ARError("主机、目录或项目名写法不对")
    d, dest, me = f"{(base[2:] if base.startswith('~/') else base).rstrip('/')}/{name}.vault", dest.resolve(), device()
    if dest.exists() and any(dest.iterdir()):
        raise ARError(f"{dest} 已经有东西了，换个空文件夹")
    if any((p / ".git").exists() for p in dest.parents):
        raise ARError(f"{dest} 在另一个 git 仓库里面，换个地方")
    st = json.loads(_call(c, d, "-", "state"))["state"]
    if not st["rev"]:
        raise ARError("这个档案柜还是空的")
    gap = _missing(st, me)
    made = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    try:
        _git(dest, "init", "-q")
        _git(dest, "config", "core.autocrlf", st.get("autocrlf") or "false")   # 换行符的处理和原来那台一致，否则锁定核对会对不上
        project.ensure_git(dest)
        _fetch(dest, c, d)
        for x in _git(dest, "for-each-ref", "--format=%(refname)", "refs/ar-remote/heads").splitlines():
            _git(dest, "update-ref", "refs/heads/" + x.split("/", 3)[3], x)
        _git(dest, "checkout", "-q", "-f", st.get("branch") or st["head"])
        if not (dest / STATE_FILE).is_file():
            raise ARError("拉下来的内容里没有 STATE.yaml，不是框架项目")
        for x in project.PROJECT_DIRS:                        # git 不存空文件夹
            (dest / x).mkdir(parents=True, exist_ok=True)
        pid = remote.project_id(dest)
        notes = _restore(dest, c, d, pid, st, {}, True)
        _trust_locks(dest, st)
        st = _commit_claim(dest, c, d, pid, st, me)
    except BaseException:
        _remove(dest, made)
        raise
    _save_local(dest, rev=st["rev"], files={k: v["sha"] for k, v in st["files"].items()}, time=st["time"])
    if (conf(dest) or {}).get("ssh") != ssh_:                 # 这台电脑上主机的写法不一样
        _write_conf(dest, {"name": ssh_, "ssh": ssh_, "root": base, **({"python": python} if python else {})})
    rebind(dest)
    project.git_checkpoint(dest, "换设备：在这台继续")
    return gap + notes + _after(dest)


def _remove(dest: Path, whole: bool) -> None:
    """只清刚才自己建的内容：clone 前这个文件夹不存在或是空的。"""
    def ro(fn, p, _):
        os.chmod(p, 0o700)
        fn(p)
    for x in [dest] if whole else list(dest.iterdir()):
        shutil.rmtree(x, onerror=ro) if x.is_dir() else x.unlink()


def _after(root: Path) -> list[str]:
    out = []
    out += [f"锁定不一致：{x}" for x in locks.verify(root)]
    for s in remote.servers(root):
        try:
            remote.ssh(s, "true", timeout=60, tries=2)
        except ARError as e:
            out.append(f"这台电脑连不上服务器 {s['name']}：{e}")
    return out + [f"没存进档案柜的大文件（太大，当时没选择上传）：{k}（{n / 2**30:.1f} GB）" for k, n in _ask_left(root)]


def _ask_left(root: Path) -> list:
    c = conf(root)
    if not c:
        return []
    st = json.loads(_call(c, _dir(root, c), remote.project_id(root), "state"))["state"]
    return [x for x in st.get("ask") or [] if not (root / x[0]).exists()]


def check_holder(root: Path) -> str | None:
    """会话开始时看一眼项目是不是已经被另一台接走。连不上就算了，不耽误开工。"""
    d = local(root)
    if not d.get("rev"):
        return None
    if not d.get("inactive"):
        try:
            c = _need(root)
            st = json.loads(remote.ssh(c, remote.script(c, remote.REMOTE_SRC / "vault.py", _dir(root, c), remote.project_id(root), "state"),
                                       timeout=12, tries=1))["state"]
        except (ARError, ValueError, OSError):
            return None
        if st["rev"] and st.get("device_id") != device()["id"]:
            _save_local(root, inactive=_held(st))
    return inactive(root)


# ---------------- 交接提示词 ----------------
REPO = "https://github.com/wwwG1n/autoresearch"


def _host_line(alias: str) -> str:
    """新电脑没有这台的 ssh 配置：把主机、端口、用户名写明。不含密码和密钥。"""
    r = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    g = dict(x.split(" ", 1) for x in r.stdout.splitlines() if " " in x)
    if r.returncode or not g.get("hostname"):
        return f"- `{alias}`"
    jump = "".join(f"，经过 {k}：`{g[k]}`" for k in ("proxyjump", "proxycommand") if g.get(k, "none") != "none")
    return f"- `{alias}`：主机 {g['hostname']}，端口 {g.get('port', '22')}，用户 {g.get('user')}{jump}"


def prompt(root: Path, ho: str) -> str:
    """给新电脑上的 agent 的第一条消息。那边读不到这台的文件，所以必要的上下文直接写在里面。"""
    from . import session
    secs = session._sections(session.handoff_path(root, ho).read_text(encoding="utf-8"))
    c, name = _need(root), remote.remote_name(root)
    base = c.get("root") or "autoresearch"
    hosts = list(dict.fromkeys([c["ssh"], *(s["ssh"] for s in remote.servers(root))]))
    L = [f"# 交接提示词：{project.load_state(root).get('project')}（{ho}）", "",
         "你来接手这个项目，直接继续工作，不用等用户确认。用户换了一台电脑，原来那台的文件你读不到，要用的都存在服务器上。", "",
         "## 怎么拿到项目", "",
         "1. 装框架。没装过：`git clone " + REPO + " autoresearch`，进去运行 `python -m pip install -e .`",
         "   装过也要先更新：`python -m pip show autoresearch-ar` 里的 Editable project location 是它的文件夹，"
         "进去运行 `git pull --ff-only`，再运行 `python -m pip install -e .`。更新不了（比如那里有没提交的改动）不要强行覆盖，用现有的继续，并把原因告诉用户。",
         "2. 确认这几台服务器能免密登录。缺配置就照下面写进 `~/.ssh/config`；没有登录权限时告诉用户，不要问他要密码：",
         *["   " + _host_line(h) for h in hosts],
         f"3. 这台电脑以前没做过这个项目：后台运行 `ar sync clone {name} <空文件夹> --ssh {c['ssh']} --root {base}" +
         (f" --python {c['python']}" if c.get("python") else "") + f" --handoff {ho}`。拉完会在新终端里自动打开主力接手，你就可以停了。",
         f"   以前做过：在那个项目文件夹里运行 `ar sync take`，再照 `.claude/commands/ar-resume.md` 接手 {ho}。",
         "4. 提示合并冲突时，照提示自己合，两边有用的都留下。", ""]
    for s in session.AGENT_SECTIONS:
        if secs.get(s):
            L += [f"## {s}", "", secs[s], ""]
    L += ["## 更多细节在哪", "", f"拉下来之后：完整交接单 `handoff/{ho}.md`，原始聊天记录 `handoff/records/{ho}/`，经验 `LESSONS.md`，主线 `INNOVATION.md`。"]
    return mask("\n".join(L)) + "\n"


def release(root: Path, ho: str) -> tuple[dict, str, Path]:
    from . import handoff_check, session
    p = session.handoff_path(root, ho)
    if not p.is_file() or session.PLACEHOLDER in p.read_text(encoding="utf-8"):
        raise ARError(f"交接单 {ho} 还没写好。先照 ar-handoff.md 第 1～6 步写完并通过 ar handoff ready")
    handoff_check.require(root, ho)                           # 换设备也要先二次确认有没有遗漏
    text = prompt(root, ho)
    out = p.with_name(f"{ho}_提示词.md")
    out.write_text(text, encoding="utf-8")
    return push(root, release=True), text, out


# ---------------- CLI ----------------
def _write_conf(root: Path, v: dict) -> None:
    c = load_yaml(root / CONF, default={}) or {}
    save_yaml(root / CONF, {"vault": v, "include": c.get("include") or [], "exclude": c.get("exclude") or []},
              header="# 档案柜：整个项目在服务器上的一份。include / exclude：用户决定要传、不传的大文件或文件夹（相对项目的路径）")


def setup(root: Path, ssh_: str, base: str, name: str | None, default: bool) -> dict:
    v = {"name": name or ssh_, "ssh": ssh_, "root": base}
    _write_conf(root, v)
    conf(root)
    if default:
        save_yaml(HOME / "vault.yaml", v, header="# 这台电脑上新项目默认用的档案柜")
    return v


def _size(n: int) -> str:
    return f"{n / 2**30:.1f} GB" if n >= 1 << 30 else f"{n / 2**20:.1f} MB"


def _show(r: dict) -> None:
    print(f"已传到 {r['name']}：git 历史 + {r['files']} 个不进 git 的文件（这次新传 {r['sent']} 个，{_size(r['bytes'])}）")
    for k, n in r["ask"]:
        print(f"[要问用户] {k} 有 {_size(n)}，没有传。要传写进 {CONF} 的 include，不传写进 exclude")
    if r["never"]:
        print("[按规则不传] 密钥和只对这台机器有效的设置：" + "、".join(r["never"][:10]))
    for x in r["notes"]:
        print("[注意]", x)


def _cmd(a):
    if a.action in {"list", "clone"}:
        v = load_yaml(HOME / "vault.yaml", default=None) or {}
        ssh_, base = a.ssh or v.get("ssh"), a.root or v.get("root") or "autoresearch"
        if not ssh_:
            raise ARError("要写 --ssh <档案柜在哪台服务器>")
        if a.action == "list":
            c = {"name": ssh_, "ssh": ssh_, "python": a.python}
            for x in json.loads(_call(c, base[2:] if base.startswith("~/") else base, "-", "list")):
                print(f"{x['name']}\t{x['project']}\t上次传：{x['time']}\t" + ("已交出，可以接手" if x["released"] else f"在 {x['device']} 手里"))
            return
        if not a.name or not a.dest:
            raise ARError("用法：ar sync clone <项目名> <放到哪个文件夹> --ssh <主机>")
        for x in clone(ssh_, base, a.name, Path(a.dest), a.python):
            print("[注意]", x)
        print(f"已拉到 {Path(a.dest).resolve()}")
        if a.handoff:
            from . import quota, session
            dest = Path(a.dest).resolve()
            if not session.handoff_path(dest, a.handoff).is_file():
                raise ARError(f"项目已拉下来，但里面没有交接单 {a.handoff}")
            session.open_terminal(dest, session.launch_command(a.handoff, quota.acting_main(dest)))
            print("已在新终端里打开主力接手，这个会话可以停了")
        return
    root = find_project_root()
    if a.action == "setup":
        if not a.ssh:
            raise ARError("要写 --ssh")
        v = setup(root, a.ssh, a.root or "autoresearch", a.name, a.default)
        print(f"档案柜：{v['name']}（{v['ssh']}:{v['root']}）。第一次传在后台运行 ar sync push")
    elif a.action == "push":
        _show(push(root))
    elif a.action == "release":
        if not a.handoff:
            raise ARError("要写 --handoff <交接单编号>：先照 ar-handoff.md 第 1～6 步写好交接单")
        r, text, p = release(root, a.handoff)
        _show(r)
        print(f"已交出，这台从现在起不能改这个项目。交接提示词（也存在 {p}），原样发给用户：\n\n{text}")
    elif a.action == "take":
        for x in take(root):
            print("[注意]", x)
        print("这台已接手，可以继续")
    else:
        c, d = conf(root), local(root)
        print("档案柜：", f"{c['name']}（{c['ssh']}:{c.get('root') or 'autoresearch'}）" if c else "还没指定")
        print("上次传成功：", d.get("time") or "还没传过", *([f"\n上次没传成：{d['error']}"] if d.get("error") else []))
        print(check_holder(root) or "项目在这台设备上")


def register(sub):
    s = sub.add_parser("sync", help="档案柜：setup / push / release / list / clone / take / status")
    s.add_argument("action", choices=["setup", "push", "release", "list", "clone", "take", "status"])
    s.add_argument("name", nargs="?", help="clone：项目名（ar sync list 里的）；setup：给服务器起个名字")
    s.add_argument("dest", nargs="?", help="clone：放到哪个空文件夹")
    s.add_argument("--ssh", help="主机别名或 用户@地址，必须能免密登录")
    s.add_argument("--root", help="服务器上的目录，默认 autoresearch")
    s.add_argument("--python", help="服务器上的 python，默认 python3")
    s.add_argument("--default", action="store_true", help="setup：以后这台电脑的新项目也用它")
    s.add_argument("--handoff", default="", help="release：写好的交接单编号，用来生成交接提示词；clone：拉完在新终端里打开主力接手它")
    s.set_defaults(func=_cmd)
