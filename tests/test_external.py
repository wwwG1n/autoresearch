"""不是用 ar enqueue 提交的任务：自查和巡查不能当成没有。"""
import pytest

from ar import cli, external, remote, wait
from ar.common import ARError
from test_gate import proj as gproj  # noqa: F401
from test_remote_sleep import base, root  # noqa: F401

P = {"pid": 7, "cmd": "python my_runner.py --token=abcdefgh12345", "cwd": "/data/proj", "min": 59, "gpu": [0], "framework": False}


def _scan(watch=None, unknown=(), err=""):
    return lambda r, s: {"gpus": [{"index": 0, "used": 20480, "total": 24576, "util": 97, "others": 0},
                                  {"index": 1, "used": 0, "total": 49152, "util": 0, "others": 0}],
                         "watch": watch or {}, "unknown": list(unknown), "gpu_error": err}


@pytest.fixture
def env(root, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote, "status", lambda r, s: base())
    monkeypatch.setattr(remote, "pull", lambda r, s: [])
    (root / ".git").mkdir(exist_ok=True)
    return root


def _speed(capsys):
    capsys.readouterr()
    cli.main(["speed"])
    return capsys.readouterr().out


def test_unregistered_gpu_job_is_not_ignored(env, monkeypatch, capsys):
    assert "不用自查" in _speed(capsys)                                          # 真的什么都没有
    monkeypatch.setattr(external, "probe", _scan(unknown=[P]))
    out = _speed(capsys)
    assert "不用自查" not in out and "没登记" in out and "/data/proj" in out and "ar external add" in out
    assert "abcdefgh12345" not in out                                           # 命令里的密钥要遮掉


def test_registered_job_checked_every_time(env, monkeypatch, capsys):
    name = remote.servers(env)[0]["name"]
    x = external.add(env, name, "/data/proj", "自己的调度", "/data/proj/worker.log")
    assert wait.busy(env) and wait._every(env)["ar-patrol"] == 20
    w = {x: {"n": 3, "procs": [P], "log": {"file": "/data/proj/worker.log", "min": 40, "tail": ["step 3 50 min"]}}}
    monkeypatch.setattr(external, "probe", _scan(w))
    for _ in range(2):                                                          # 第二次也不能说"没有变化"
        out = _speed(capsys)
        assert "自己的调度" in out and "step 3 50 min" in out and "没动静" in out and "利用率 0%" in out and "没有变化" not in out
    cli.main(["patrol"])
    assert "自己的调度" in capsys.readouterr().out
    monkeypatch.setattr(external, "probe", _scan({x: {"n": 0, "procs": [], "log": None}}))
    assert "跑完了还是挂了" in "\n".join(external.look(env)["lines"]) and not wait.busy(env)
    external.remove(env, x)
    assert external.items(env) == {}


def test_failed_scan_is_not_nothing(env, monkeypatch, capsys):
    def down(r, s):
        raise ARError("连不上")
    for f in (down, _scan(err="nvidia-smi 坏了")):
        monkeypatch.setattr(external, "probe", f)
        out = _speed(capsys)
        assert "不能当成没有任务" in out and "不用自查" not in out


def test_not_mine_and_too_wide(env):
    name = remote.servers(env)[0]["name"]
    external.add(env, name, "/home/someone", "同事的", mine=False)
    assert not external.active(env)
    for bad in ("python", "ab"):
        with pytest.raises(ARError):
            external.add(env, name, bad, "x")


def test_secrets_in_command_hidden():
    assert "abc12345" not in external._safe("run.py --hf-token abc12345 --lr 0.1") and "--lr 0.1" in external._safe("run.py --hf-token abc12345 --lr 0.1")
    assert external._safe("train.py --max_len 512 epoch 3") == "train.py --max_len 512 epoch 3"
