"""P0-6 本地侧：通过 ssh 部署看门狗、上传代码快照、提交任务、查状态、拉结果。

服务器写在 config/servers.yaml，用 ~/.ssh/config 里已有的主机别名（必须免密）。框架不保存也不询问密码。
任务只能从"已批准的立项单 + 已通过跑前审查的代码"生成；远端跑的是带清单的只读代码快照，
看门狗每次启动任务前都会重新核对快照，所以"本地审过、远端跑旧代码"不会发生。
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import io
import json
import re
import shlex
import subprocess
import tarfile
import time
import zlib
from pathlib import Path

from .common import ARError, FRAMEWORK_ROOT, find_project_root, load_yaml, now_iso, rel_in_root

REMOTE_SRC = FRAMEWORK_ROOT / "remote"
SERVERS_FILE = "config/servers.yaml"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
CONN_ERR = re.compile(r"Connection (closed|reset|refused|timed out)|timed out|kex_exchange|Broken pipe", re.I)
WD_OPTS = ("gpus", "disk_min_free_pct", "disk_min_free_gb", "max_jobs_per_gpu", "interval_sec")
FETCH_CHUNK = 64 << 20


# ---------------- 服务器配置 ----------------
def servers(root: Path) -> list[dict]:
    data = load_yaml(root / SERVERS_FILE, default={}) or {}
    out = []
    for s in data.get("servers") or []:
        if not isinstance(s, dict) or not ID_RE.match(str(s.get("name") or "")) or not s.get("ssh"):
            raise ARError(f"{SERVERS_FILE}：每台服务器要写 name 和 ssh（主机别名），当前 {s!r}")
        if not re.match(r"^[A-Za-z0-9._/~-]+$", str(s.get("root") or "autoresearch")):
            raise ARError(f"{SERVERS_FILE}：{s['name']} 的 root 只能用字母数字和 . _ / ~ -")
        if s.get("enabled", True):
            out.append(s)
    return out


def server(root: Path, name: str) -> dict:
    for s in servers(root):
        if s["name"] == name:
            return s
    raise ARError(f"{SERVERS_FILE} 里没有启用的服务器 {name}")


def remote_name(root: Path) -> str:
    data = load_yaml(root / SERVERS_FILE, default={}) or {}
    n = str(data.get("remote_name") or root.name)
    if not ID_RE.match(n):
        raise ARError(f"远端目录名 {n!r} 含中文或特殊字符，请在 {SERVERS_FILE} 里写 remote_name（字母数字）")
    return n


def pin_name(root: Path) -> None:
    """远端目录名默认取本地文件夹名；换了电脑文件夹可能改名，所以固定写进配置，否则会指到另一个目录去。"""
    p, n = root / SERVERS_FILE, remote_name(root)
    if not (load_yaml(p, default={}) or {}).get("remote_name"):
        old = p.read_text(encoding="utf-8") if p.exists() else ""
        p.write_text(f"{old.rstrip()}\nremote_name: {n}           # 服务器上的目录名，固定下来，换设备、改文件夹名都不变\n".lstrip(), encoding="utf-8")


def remote_root(root: Path, s: dict) -> str:
    base = str(s.get("root") or "autoresearch")
    base = base[2:] if base.startswith("~/") else base      # 相对路径就是相对远端家目录
    return f"{base.rstrip('/')}/{remote_name(root)}"


# ---------------- ssh ----------------
def ssh(s: dict, command: str, stdin: bytes | None = None, timeout: int = 120, tries: int = 4, run=subprocess.run) -> bytes:
    """执行远端命令，返回 stdout。只在"连不上"时重试；命令本身失败直接报错。"""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", s["ssh"], command]
    for i in range(tries):
        try:
            r = run(argv, input=stdin if stdin is not None else b"", capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ARError(f"{s['name']}：命令超过 {timeout} 秒没有返回")
        err = r.stderr.decode("utf-8", "replace")
        if r.returncode == 0:
            return r.stdout
        if r.returncode == 255 and "Permission denied" in err:
            raise ARError(f"{s['name']}：ssh {s['ssh']} 没有免密登录权限。请你自己把本机公钥加到服务器上")
        if r.returncode == 255 and CONN_ERR.search(err) and i < tries - 1:
            time.sleep(5 * (i + 1))
            continue
        out = r.stdout.decode("utf-8", "replace")
        lines = [l for l in err.splitlines() if l.strip() and not l.startswith("**")]
        raise ARError(f"{s['name']}：远端命令失败（退出码 {r.returncode}）：{' '.join(lines)[-600:] or out[-600:]}")
    raise ARError(f"{s['name']}：连不上")


def script(s: dict, path: Path, *args) -> str:
    """把一个只用标准库的脚本随命令发过去执行：服务器上不留文件，stdin 留给数据。"""
    src = base64.b64encode(zlib.compress(path.read_bytes().replace(b"\r\n", b"\n"), 9)).decode()
    return " ".join([shlex.quote(str(s.get("python") or "python3")), "-c",
                     f"\"import zlib,base64;exec(zlib.decompress(base64.b64decode('{src}')))\"", *(shlex.quote(str(a)) for a in args)])


def project_id(root: Path) -> str:
    """项目的固定标识：同一账号下两个同名项目（或别人的同名目录）不会被当成同一个。"""
    from .project import load_state
    st = load_state(root)
    return hashlib.sha256(f"{st.get('project')}|{st.get('created')}".encode("utf-8")).hexdigest()[:16]


def _guard(root: Path, s: dict) -> str:
    """远端命令前缀：远端目录登记的项目标识和本项目一致才往下执行。不多一次 ssh。"""
    rr = remote_root(root, s)
    return (f'o="$(cat {rr}/.wd/owner 2>/dev/null)"; '
            f'if [ -z "$o" ]; then echo "AR_NOT_DEPLOYED: {rr} 还没有部署（先 ar server deploy {s["name"]}）" >&2; exit 3; fi; '
            f'if [ "$o" != "{project_id(root)}" ]; then echo "AR_OWNER_MISMATCH: {rr} 属于另一个项目，不碰。'
            f'请在 config/servers.yaml 里换一个 remote_name" >&2; exit 3; fi; ')


def rsh(root: Path, s: dict, command: str, stdin: bytes | None = None, **kw) -> bytes:
    """在本项目的远端目录上执行命令（先核对归属）。"""
    return ssh(s, _guard(root, s) + command, stdin, **kw)


def _py(root: Path, s: dict, script: str, args: str) -> str:
    rr = remote_root(root, s)
    return f"{shlex.quote(str(s.get('python') or 'python3'))} {rr}/.bin/{script} --root {rr} {args}"


def _tool(root: Path, s: dict, script: str, args: str) -> str:
    return _guard(root, s) + _py(root, s, script, args)


def wd(root: Path, s: dict, args: str, stdin: bytes | None = None, **kw) -> str:
    return ssh(s, _tool(root, s, "watchdog.py", args), stdin, **kw).decode("utf-8", "replace")


def status(root: Path, s: dict) -> dict:
    return json.loads(wd(root, s, "status"))


def deploy(root: Path, s: dict) -> str:
    """上传看门狗脚本、写配置、启动（已在跑就重启以加载新版本；正在跑的任务不受影响）。"""
    rr, pid = remote_root(root, s), project_id(root)
    # 认领远端目录：空目录或已是本项目的才继续；属于别的项目就拒绝（不覆盖它的脚本和队列）
    # 先判断、后建目录：拒绝时不能在别人的目录里留下任何东西
    ssh(s, f'o="$(cat {rr}/.wd/owner 2>/dev/null)"; '
           f'if [ -n "$o" ] && [ "$o" != "{pid}" ]; then echo "AR_OWNER_MISMATCH: {rr} 属于另一个项目，不部署。'
           f'请在 config/servers.yaml 里换一个 remote_name" >&2; exit 3; fi; '
           f'if [ -z "$o" ] && [ -d {rr} ] && [ -n "$(ls -A {rr} | grep -vxF .wd)" ]; then echo "AR_OWNER_MISMATCH: {rr} 已有别的内容，'
           f'不是本项目建的，不部署" >&2; exit 3; fi; mkdir -p {rr}/.wd && echo {pid} > {rr}/.wd/owner')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for n in ("watchdog.py", "diskclean.py", "speedcheck.py"):
            data = (REMOTE_SRC / n).read_bytes().replace(b"\r\n", b"\n")
            ti = tarfile.TarInfo(n)
            ti.size, ti.mode = len(data), 0o644
            t.addfile(ti, io.BytesIO(data))
    ssh(s, f"mkdir -p {rr}/.bin && tar xf - -C {rr}/.bin", buf.getvalue())
    cfg = {k: s.get(k) for k in WD_OPTS}                     # 没写的项传 null：远端恢复默认，不留旧限制
    wd(root, s, "configure " + shlex.quote(json.dumps(cfg)))
    if status(root, s)["alive"]:
        wd(root, s, "stop")
        for _ in range(30):
            time.sleep(2)
            if not status(root, s)["alive"]:
                break
        else:
            raise ARError(f"{s['name']}：旧看门狗没有退出")
    return wd(root, s, "start").strip()


# ---------------- 代码快照 ----------------
def code_bundle(root: Path) -> tuple[str, str, bytes]:
    """把通过跑前审查的代码打包，返回 (代码编号, 清单哈希, tar 内容)。"""
    from . import gate
    from .project import git_checkpoint
    if not gate.prerun_passed(root):
        raise ARError("当前代码没有通过跑前审查（或锁定不一致），不能上传。先运行 ar gate prerun")
    git_checkpoint(root, "checkpoint: 上传代码前")
    fp = gate.code_fingerprint(root)
    if not gate.prerun_passed(root):                         # 检查和提交之间代码又变了
        raise ARError("提交检查点后代码内容和审查通过的不一致（期间有改动），不上传。重新运行 ar gate prerun")
    paths = [p for p in gate.code_paths(root) if gate._git(root, "ls-tree", "HEAD", "--", p).strip()]
    # 直接取提交内容并固定 LF：Windows 工作区里的 CRLF 会让远端 shell 脚本跑不起来
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=tar", "HEAD",
                        "--", *paths], cwd=root, capture_output=True)
    if r.returncode != 0:
        raise ARError(f"打包代码失败：{r.stderr.decode('utf-8', 'replace')[:300]}")
    out, man = io.BytesIO(), {}
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as src, tarfile.open(fileobj=out, mode="w") as dst:
        for m in src.getmembers():
            if m.issym() or m.islnk():
                raise ARError(f"代码里有链接 {m.name}，远端无法核对内容，请换成真实文件")
            if m.isfile():
                data = src.extractfile(m).read()
                if m.name == "PLAN.md":                      # 只带设置：改说明文字不该让同一版代码变成两份
                    data = (gate.plan_settings(data.decode("utf-8")) or data.decode("utf-8")).encode("utf-8")
                    m.size = len(data)
                man[m.name] = hashlib.sha256(data).hexdigest()
                dst.addfile(m, io.BytesIO(data))
        mb = json.dumps(dict(sorted(man.items())), ensure_ascii=False, indent=0).encode("utf-8")
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(mb)
        dst.addfile(ti, io.BytesIO(mb))
    return fp[:12], hashlib.sha256(mb).hexdigest(), out.getvalue()


def push_code(root: Path, s: dict) -> tuple[str, str]:
    code, mh, data = code_bundle(root)
    d = f"{remote_root(root, s)}/code"
    # 临时目录用 mktemp，失败时清掉；先在临时目录里设只读再改名，改名用 mv -T（目标已存在就失败，不会套进去）。
    # 远端已有同名快照但和清单不一致（被改坏）：挪到 .bad_* 再重传。挪而不删，正在用它的进程不受影响
    check = _py(root, s, "watchdog.py", f"check-code {code} {mh}")
    rsh(root, s, f"if [ -e {d}/{code} ] && {check} >/dev/null 2>&1; "
           f"then cat >/dev/null; else mkdir -p {d} && "
           f"{{ [ ! -e {d}/{code} ] || {{ chmod u+w {d}/{code} && mv -T {d}/{code} {d}/.bad_{code}_$(date +%s); }}; }} && "
           f"tmp=$(mktemp -d {d}/.up_{code}_XXXXXX) && trap 'chmod -R u+w \"$tmp\" 2>/dev/null; rm -rf \"$tmp\"' EXIT && "
           f"tar xf - -C \"$tmp\" && chmod -R a-w \"$tmp\" && chmod u+w \"$tmp\" && "
           f"{{ mv -T \"$tmp\" {d}/{code} || [ -f {d}/{code}/manifest.json ]; }} && chmod a-w {d}/{code}; fi", data, timeout=600)
    return code, mh


# ---------------- 提交任务 ----------------
def make_jobs(root: Path, proposal_path: Path, exp_id: str, cmd: str, *, hours: float, seeds: list[int],
              gpus: int = 1, code: str = "", manifest: str = "", priority: int | None = None) -> list[dict]:
    """从立项单生成任务（每个 seed 一个），只做检查和拼装，不联网。"""
    from . import proposal
    probs = proposal.can_enqueue(root, proposal_path)
    if probs:
        raise ARError("立项单不能进队列：\n  - " + "\n  - ".join(probs))
    meta, _, _ = proposal.load(proposal_path)
    if exp_id not in meta["exp_ids"]:
        raise ARError(f"{exp_id} 不在立项单的 exp_ids {meta['exp_ids']} 里")
    if len(seeds) != len(set(seeds)) or not 1 <= len(seeds) <= meta["seeds"]:
        raise ARError(f"立项单批准了 {meta['seeds']} 个 seed，这次给了 {seeds}")
    mine = [j for j in local_jobs(root) if j["proposal"] == proposal_path.name]
    # 分几次入队也不能超过批准的 seed 数（横切规则 B）；同一个 seed 失败后重跑不算新的
    all_seeds = {j.get("seed") for j in mine if j.get("exp_id") == exp_id} | set(seeds)
    if len(all_seeds) > meta["seeds"]:
        raise ARError(f"立项单批准了 {meta['seeds']} 个 seed，{exp_id} 累计会用到 {sorted(all_seeds)}")
    if len(seeds) > 1 and "{seed}" not in cmd:
        raise ARError("多个 seed 时，命令里要用 {seed} 占位")
    if hours <= 0 or gpus < 1:
        raise ARError("hours 必须大于 0，gpus 至少为 1")
    st = load_yaml(root / "STATE.yaml")
    if st.get("mode") == "sleep" and not (st.get("sleep") or {}).get("aligned"):
        if not re.search(rf"(?<![A-Za-z0-9]){re.escape(exp_id)}(?![A-Za-z0-9])", (root / "PLAN.md").read_text(encoding="utf-8")):
            raise ARError(f"睡前没有对齐，夜里只能补 PLAN.md 里早已计划好的实验，{exp_id} 不在其中")
    ts = _dt.datetime.now().strftime("%m%d%H%M%S")
    prio = priority if priority is not None else (8 if meta.get("reserve") else 5)
    return [{"job_id": f"{exp_id}_s{sd}_{ts}", "run_id": f"{exp_id}_s{sd}_{ts}", "exp_id": exp_id,
             "proposal": proposal_path.name, "line": meta["line"], "seed": sd, "reserve": bool(meta.get("reserve")),
             "cmd": cmd.replace("{seed}", str(sd)), "vram_gb": meta["vram_gb"], "est_hours": hours, "gpus": gpus,
             "priority": prio, "code": code, "manifest_sha256": manifest, "disk_gb": meta.get("disk_gb")} for sd in seeds]


def local_jobs(root: Path) -> list[dict]:
    out = []
    for p in sorted((root / "queue").glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except ValueError:
            raise ARError(f"{p} 不是合法 JSON")
    return out


def enqueue(root: Path, s: dict, proposal_path: Path, exp_id: str, cmd: str, **kw) -> list[dict]:
    from . import gate, proposal, speed
    make_jobs(root, proposal_path, exp_id, cmd, **kw)        # 先做本地检查，不合格就不上传
    speed.guard(root, gate.code_fingerprint(root)[:12], proposal_path.name)
    code, mh = push_code(root, s)
    speed.guard(root, code, proposal_path.name)              # 上传期间代码可能又变了，以实际上传的为准
    jobs = make_jobs(root, proposal_path, exp_id, cmd, code=code, manifest=mh, **kw)
    submit_jobs(root, s, jobs)
    proposal.mark_running(root, proposal_path)
    return jobs


def submit_jobs(root: Path, s: dict, jobs: list[dict]) -> None:
    for j in jobs:
        try:
            wd(root, s, "submit", json.dumps(j, ensure_ascii=False).encode("utf-8"))
        except ARError as e:
            # 断线重试时上一次可能已经成功：同名任务已存在就视为成功
            if f"任务 {j['job_id']} 已存在" not in str(e):
                raise
        (root / "queue" / f"{j['job_id']}.json").write_text(
            json.dumps({**j, "server": s["name"], "submitted_at": now_iso()}, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------- 拉结果 ----------------
def pull(root: Path, s: dict) -> list[str]:
    """大的结果留在服务器：本地 runs/ 只拿任务状态、小的指标文件、日志末尾一段，REMOTE.json 写明其余的在哪、多大。"""
    st = status(root, s)
    got = []
    known = {j["run_id"] for j in local_jobs(root)}
    for j in (st.get("done") or []) + (st.get("failed") or []):
        rid = str(j["run_id"])
        if rid not in known or not ID_RE.match(rid) or (root / "runs" / rid / "job.json").exists():
            continue
        try:                                                  # 一个运行拉失败不影响其他的，下次巡查再拉
            data = rsh(root, s, script(s, REMOTE_SRC / "digest.py", f"{remote_root(root, s)}/runs", rid), timeout=600)
        except ARError:
            continue
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in t.getmembers():
                dst = (root / "runs" / m.name).resolve()
                if m.isfile() and dst.is_relative_to((root / "runs" / rid).resolve()):
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(t.extractfile(m).read())
        if (root / "runs" / rid / "job.json").exists():      # 远端目录缺了或是空的：不算拉到，下次再试
            got.append(rid)
            idx = root / "runs" / rid / "REMOTE.json"
            if idx.exists():                                 # 记下在哪台服务器，换了设备也找得到
                d = json.loads(idx.read_text(encoding="utf-8"))
                idx.write_text(json.dumps({"server": s["name"], **d}, ensure_ascii=False, indent=1), encoding="utf-8")
    return got


def fetch(root: Path, s: dict, rid: str, name: str) -> Path:
    """单独取一个完整文件，放在 runs/<运行>/_full/：不进 git，也不传档案柜（原件就在服务器上）。"""
    from .project import append_lines
    base = (root / "runs" / rid / "_full").resolve()
    dst = (base / name).resolve()
    if not ID_RE.match(rid) or not dst.is_relative_to(base) or dst == base:
        raise ARError(f"路径不对：{rid} {name}")
    src = shlex.quote(f"{remote_root(root, s)}/runs/{rid}/{name}")
    size = int(rsh(root, s, f"stat -c %s {src}").strip())
    append_lines(root / ".gitignore", ["runs/*/_full/"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    with open(tmp, "wb") as f:
        while f.tell() < size:
            data = rsh(root, s, f"tail -c +{f.tell() + 1} {src} | head -c {FETCH_CHUNK}", timeout=1800)
            if not data:
                raise ARError(f"{name} 没取完整（{f.tell()} / {size} 字节）")
            f.write(data)
    tmp.replace(dst)
    return dst


# ---------------- CLI ----------------
def _cmd_server(a):
    root = find_project_root()
    if a.action == "list":
        for s in servers(root):
            print(f"{s['name']}\tssh {s['ssh']}\t{remote_root(root, s)}")
        return
    if not a.name:
        raise ARError("需要写服务器名")
    s = server(root, a.name)
    if a.action == "deploy":
        print(deploy(root, s))
    elif a.action == "status":
        print(json.dumps(status(root, s), ensure_ascii=False, indent=1))
    elif a.action == "pull":
        print("已拉取：", pull(root, s) or "没有新结果")
    elif a.action == "fetch":
        if not a.run or not a.file:
            raise ARError("要写 --run 和 --file（有哪些文件看 runs/<运行>/REMOTE.json）")
        print("已取回：", fetch(root, s, a.run, a.file).relative_to(root.resolve()).as_posix())
    elif a.action in {"pause", "stop-job"}:
        if not a.reason:
            raise ARError("需要 --reason")
        arg = "pause" if a.action == "pause" else f"stop-job {shlex.quote(a.job or '')}" + (" --requeue" if a.requeue else "")
        print(wd(root, s, f"{arg} --reason {shlex.quote(a.reason)}").strip())
    else:
        print(wd(root, s, {"resume": "resume", "stop-watchdog": "stop"}[a.action]).strip())


def _cmd_enqueue(a):
    root = find_project_root()
    s = server(root, a.server)
    p = root / rel_in_root(root, a.proposal, what="立项单")
    jobs = enqueue(root, s, p, a.exp, a.cmd, hours=a.hours, seeds=a.seeds, gpus=a.gpus, priority=a.priority)
    for j in jobs:
        print(f"已入队 {s['name']}：{j['job_id']}")
    from . import sync, wait
    print(wait.interval_note(root))
    note = sync.auto(root)
    if note:
        print("[档案柜]", note)


def register(sub):
    s = sub.add_parser("server", help="远端：list / deploy / status / pull / fetch / pause / resume / stop-job / stop-watchdog")
    s.add_argument("action", choices=["list", "deploy", "status", "pull", "fetch", "pause", "resume", "stop-job", "stop-watchdog"])
    s.add_argument("name", nargs="?")
    s.add_argument("--job")
    s.add_argument("--run", help="fetch：运行编号")
    s.add_argument("--file", help="fetch：取哪个文件")
    s.add_argument("--reason")
    s.add_argument("--requeue", action="store_true")
    s.set_defaults(func=_cmd_server)
    s = sub.add_parser("enqueue", help="把已批准的立项单提交到某台服务器的队列")
    s.add_argument("proposal")
    s.add_argument("--server", required=True)
    s.add_argument("--exp", required=True, help="实验编号，例如 E012")
    s.add_argument("--cmd", required=True, help="在代码快照目录里执行的命令；结果写到 $AR_RUN_DIR；多 seed 用 {seed}")
    s.add_argument("--hours", type=float, required=True, help="单个任务预计耗时（小时）")
    s.add_argument("--seeds", type=int, nargs="+", default=[0])
    s.add_argument("--gpus", type=int, default=1)
    s.add_argument("--priority", type=int, help="越小越先跑，默认 5")
    s.set_defaults(func=_cmd_enqueue)
