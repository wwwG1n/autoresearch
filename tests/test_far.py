"""项目在服务器上：远端体检、只拉必要的、证据在原处核对；运行结果留在服务器，本地只拿摘要。"""
import json
import os
import subprocess

import pytest

import fake_server
from ar import adopt, cli, project, projscan, remote
from ar.common import ARError, load_yaml
from test_adopt import exp, put

S = {"name": "s1", "ssh": "srv", "root": "ar"}


def git(p, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *a], cwd=p,
                          capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


@pytest.fixture
def far(tmp_path, monkeypatch):
    fake_server.install(monkeypatch, tmp_path / "server")
    p = tmp_path / "server" / "旧 项目"
    for f, t in {"code/train.py": b"print(1)\r\n", "code/old.py": b"x\n", "results/e1.json": b'{"acc": 72.9}', "README.md": b"hi",
                 "logs/run1.log": b"line\n" * 300000 + b"final acc 81.25\n", "net.pt": b"0" * (projscan.BIG_FILE + 1), ".env": b"K=1"}.items():
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_bytes(t)
    git(p, "init", "-q", "-b", "dev")
    git(p, "add", "code", "README.md", "logs")
    git(p, "commit", "-qm", "old")
    (p / "code" / "old.py").unlink()
    (p / "code" / "wip.py").write_bytes(b"new\n")
    return p


def snap(p):
    return {x.relative_to(p).as_posix(): (x.stat().st_mtime_ns, x.stat().st_size) for x in p.rglob("*") if x.is_file()}


def test_pull_takes_needed_and_leaves_server_alone(far, tmp_path, capsys):
    before = snap(far)
    assert cli.main(["adopt", "scan", "srv:旧 项目"]) == 0
    assert "net.pt" in capsys.readouterr().out
    dest = tmp_path / "local"
    assert cli.main(["adopt", "pull", "srv:旧 项目", str(dest)]) == 0
    assert snap(far) == before
    assert (dest / "code/train.py").read_bytes() == b"print(1)\r\n" and (dest / "results/e1.json").exists()
    assert not (dest / "net.pt").exists() and not (dest / ".env").exists()
    assert git(dest, "log", "--format=%s") == "old" and git(dest, "branch", "--show-current") == "dev"
    st = set(git(dest, "status", "--porcelain", "-uall").splitlines())
    assert {"D code/old.py", " D code/old.py"} & st and "?? code/wip.py" in st
    assert not any("run1.log" in x or "README" in x or "train.py" in x for x in st)   # 没拉的大日志不能当成被删
    left = {x["path"]: x["bytes"] for x in load_yaml(dest / adopt.ORIGIN)["left"]}
    assert left["net.pt"] > projscan.BIG_FILE and "logs/" in left
    assert not [x for x in tmp_path.iterdir() if x.name.startswith(".ar_pull_")]


def test_include_skip_and_no_git(far, tmp_path):
    import shutil
    shutil.rmtree(far / ".git", onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    r = adopt.pull_remote("srv", "旧 项目", tmp_path / "l", include=["logs"], skip=["results"])
    assert not r["with_git"] and (tmp_path / "l/logs/run1.log").exists() and not (tmp_path / "l/results").exists()
    with pytest.raises(ARError, match="已经有东西"):
        adopt.pull_remote("srv", "旧 项目", tmp_path / "l")
    with pytest.raises(ARError, match="没有这个文件夹"):
        adopt.pull_remote("srv", "没有", tmp_path / "m")
    assert not (tmp_path / "m").exists()


def test_broken_history_still_pulled(far, tmp_path, monkeypatch):
    real = adopt._there
    monkeypatch.setattr(adopt, "_there", lambda s, p, op, *a, **k: (_ for _ in ()).throw(ARError("浅克隆")) if op == "bundle" else real(s, p, op, *a, **k))
    assert not adopt.pull_remote("srv", "旧 项目", tmp_path / "l")["with_git"] and (tmp_path / "l/code/train.py").exists()


def test_evidence_checked_in_place(far, tmp_path):
    dest = tmp_path / "local"
    adopt.pull_remote("srv", "旧 项目", dest)
    root, _ = adopt.adopt(dest, "demo", ["code"], [])
    log = "remote:logs/run1.log"
    put(root, [exp(1, evidence=[log], check={"file": log, "text": "81.52"})])
    with pytest.raises(ARError, match="数字对不上"):
        adopt.import_history(root)
    put(root, [exp(1, evidence=["remote:../../etc"], check={"file": "remote:没有.log", "text": "1"})])
    with pytest.raises(ARError) as e:
        adopt.import_history(root)
    assert "不在项目文件夹里" in str(e.value) and "不存在" in str(e.value)
    put(root, [exp(1, evidence=[log, "results/e1.json"], check={"file": log, "text": "81.25"})])
    assert len(adopt.import_history(root)["new"]) == 1
    assert log in (root / "LESSONS.md").read_text(encoding="utf-8")


def test_windows_drive_is_not_a_host():
    assert not adopt.REMOTE_AT.fullmatch("D:/x/y") and not adopt.REMOTE_AT.fullmatch("-oProxy:/x")
    assert adopt.REMOTE_AT.fullmatch("u@10.0.0.1:/data/x").groups() == ("u@10.0.0.1", "/data/x")


@pytest.fixture
def ran(tmp_path, monkeypatch):
    fake_server.install(monkeypatch, tmp_path / "server")
    root = project.init_project(tmp_path / "demo", "demo")
    rr = tmp_path / "server" / "ar" / "demo"
    (rr / ".wd").mkdir(parents=True)
    (rr / ".wd" / "owner").write_text(remote.project_id(root))
    d = rr / "runs" / "R1"
    for f, t in {"job.json": b"{}", "metrics.json": b'{"acc": 1}', "log_1.txt": b"a\n" * 100000 + "结尾\n".encode(), "pred.npy": b"0" * 9000,
                 "sub/result.csv": b"1,2", "checkpoints/best.pt": b"0" * 5000, **{f"many/{i}.json": b"1" * 900000 for i in range(8)}}.items():
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_bytes(t)
    (root / "queue" / "J.json").write_text(json.dumps({"job_id": "J", "run_id": "R1", "proposal": "E001.md"}), encoding="utf-8")
    monkeypatch.setattr(remote, "status", lambda r, s: {"done": [{"run_id": "R1"}], "failed": []})
    return root, d


def test_only_digest_comes_back(ran):
    root, d = ran
    assert remote.pull(root, S) == ["R1"] and remote.pull(root, S) == []
    out = root / "runs" / "R1"
    assert (out / "metrics.json").exists() and (out / "sub/result.csv").exists()
    t = (out / "log_1.txt.tail.txt").read_bytes()
    assert len(t) == 65536 and t.endswith("结尾\n".encode()) and not (out / "log_1.txt").exists()
    assert not (out / "pred.npy").exists() and not (out / "checkpoints").exists()
    assert sum(p.stat().st_size for p in out.rglob("*") if p.is_file()) < 6 << 20
    idx = json.loads((out / "REMOTE.json").read_text(encoding="utf-8"))
    how = {x["path"]: x["local"] for x in idx["files"]}
    assert idx["server"] == "s1" and how["log_1.txt"] == "tail" and how["pred.npy"] == "no" and "no" in {how[f"many/{i}.json"] for i in range(8)}


def test_fetch_one_full_file(ran, monkeypatch):
    root, d = ran
    monkeypatch.setattr(remote, "FETCH_CHUNK", 70000)
    p = remote.fetch(root, S, "R1", "log_1.txt")
    assert p.read_bytes() == (d / "log_1.txt").read_bytes()
    assert git(root, "check-ignore", p.relative_to(root).as_posix())
    from ar import sync
    assert not [x for x in sync.collect(root, {"include": [], "exclude": []})[0] if "_full" in x]
    for rid, f in (("R1", "../../x"), ("../R1", "a"), ("R1", ".")):
        with pytest.raises(ARError):
            remote.fetch(root, S, rid, f)
