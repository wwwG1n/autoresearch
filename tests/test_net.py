"""调用各家模型默认走系统代理，不直连。"""
import json
import os
import sys
import types

import pytest

from ar import net, preflight, quota, review, session

URL = "http://127.0.0.1:7897"


@pytest.fixture
def system(monkeypatch):
    monkeypatch.setattr(net, "_system", lambda: {"http": URL, "https": URL, "ftp": URL})


def test_system_proxy_filled_in(system, monkeypatch):
    v = net.proxy_vars()
    assert v["HTTPS_PROXY"] == v["HTTP_PROXY"] == URL and "127.0.0.1" in v["NO_PROXY"]
    assert ("https_proxy" in v) is (os.name != "nt")
    monkeypatch.setenv("NO_PROXY", "a.com,localhost")
    assert net.proxy_vars()["NO_PROXY"] == "a.com,localhost,127.0.0.1,::1"
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:1")                       # 用户专门指定的优先
    assert net.proxies() == {"http": URL, "https": "http://10.0.0.1:1"}


def test_no_proxy_changes_nothing():
    assert net.proxy_vars() == {} and net.env() == dict(os.environ)
    assert net.check()[0] is False and "没有检测到" in net.check()[1]


def test_reviewer_process_gets_it(system, tmp_path):
    r = review._default_runner([sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"], None, 30, tmp_path)
    got = json.loads(r.stdout)
    assert got["HTTPS_PROXY"] == URL and got["AR_REVIEWER"] == "1"


def test_quota_and_new_terminal_get_it(system, tmp_path, monkeypatch):
    envs = []
    monkeypatch.setattr(quota.shutil, "which", lambda x: x)
    monkeypatch.setattr(quota.subprocess, "run", lambda *a, **k: envs.append(k["env"]) or types.SimpleNamespace(returncode=1, stdout=""))
    REAL["gemini"]()
    REAL["claude"]()
    if sys.platform != "darwin":
        session.open_terminal(tmp_path, ["claude"], _popen=lambda *a, **k: envs.append(k["env"]))
    assert len(envs) >= 2 and all(e["HTTPS_PROXY"] == URL for e in envs)


def test_mac_window(system, tmp_path, monkeypatch):
    ok = lambda c, **k: types.SimpleNamespace(returncode=0, stderr="")
    session._open_mac(tmp_path, ["claude"], "claude", "HO-1", _run=ok)
    f = tmp_path / session.SESS_DIR / "open.command"
    assert f"export HTTPS_PROXY={URL}\n" in f.read_text(encoding="utf-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://me:secret@10.0.0.1:1")
    session._open_mac(tmp_path, ["claude"], "claude", "HO-1", _run=ok)
    assert "secret" not in f.read_text(encoding="utf-8")                         # 账号密码不写进文件


def test_check(system, monkeypatch):
    def refuse(*a):
        raise OSError
    assert net.check(lambda *a: types.SimpleNamespace(close=lambda: None))[0]
    assert "连不上" in net.check(refuse)[1]
    monkeypatch.setenv("HTTPS_PROXY", "http://me:secret@10.0.0.1:1")
    assert "secret" not in net.check(refuse)[1]
    monkeypatch.setattr(net, "check", lambda: (False, "x"))
    assert preflight.check_proxy()[0][0] == preflight.WARN                       # 只提醒，不拦开工


REAL = {"gemini": quota.read_gemini, "claude": quota.read_claude}
