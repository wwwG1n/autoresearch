"""把本机一个文件夹当服务器：命令真的用 bash 执行，python 脚本真的跑，git 真的推。"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

from ar import remote, sync


def _bash():
    git = shutil.which("git")                                 # Windows 自带的 bash.exe 是 WSL，要用 git 附带的
    for p in (Path(git).parents[1] / "bin" / "bash.exe", Path(git).parents[2] / "bin" / "bash.exe") if git else ():
        if p.exists():
            return str(p)
    return shutil.which("bash")


def install(monkeypatch, home: Path):
    home.mkdir()
    calls = []

    def run(argv, input=b"", capture_output=True, timeout=None):
        calls.append(argv[-1])
        return subprocess.run([_bash(), "-c", argv[-1]], input=input, capture_output=True, cwd=home, timeout=timeout)
    real = remote.ssh
    monkeypatch.setattr(remote, "ssh", lambda s, cmd, stdin=None, timeout=120, tries=4, **k: real(
        {"python": Path(sys.executable).as_posix(), **s}, cmd, stdin, timeout, tries, run=run))
    monkeypatch.setattr(sync, "_url", lambda c, d: (home / d / "repo.git").as_posix())
    real_script, real_call = remote.script, sync._call
    monkeypatch.setattr(remote, "script", lambda s, p, *a: real_script({**s, "python": Path(sys.executable).as_posix()}, p, *a))

    def call(c, d, pid, op, *a, **k):                         # 测试机磁盘满不满不该影响结果
        out = real_call(c, d, pid, op, *a, **k)
        return json.dumps({**json.loads(out), "free": 1 << 40, "total": 2 << 40}).encode() if op in {"init", "state"} else out
    monkeypatch.setattr(sync, "_call", call)
    return calls
