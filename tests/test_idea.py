import json
import re
import types

import pytest

from ar import fetch, idea, project, quota
from ar.common import ARError
from ar.idea import AGY_FETCH


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    return root


def _runner(calls, bad=()):
    def run(cmd, stdin, timeout, cwd):
        calls.append((cmd, stdin, cwd, list(cwd.iterdir())))
        text = "报告" * 400
        if "agy" in cmd[0]:
            out = json.dumps({"status": "SUCCESS", "response": "太短" if "agy" in bad else text, "conversation_id": "g"})
        else:
            out = "\n".join(json.dumps(x, ensure_ascii=False) for x in (
                {"type": "thread.started", "thread_id": "x"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": text}}, {"type": "turn.completed"}))
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)
    return run


def test_prompts_filled_verbatim(proj):
    with pytest.raises(ARError, match="必填"):
        idea.new(proj, {"field": " "})
    d = idea.new(proj, {"field": "工业异常检测 \\1", "avoid": "CFG"})
    for k in idea.KINDS:
        src = (idea.PROMPTS / f"idea_{k}.md").read_text(encoding="utf-8").splitlines()
        out = (d / f"prompt_{k}.md").read_text(encoding="utf-8").splitlines()
        diff = [(a, b) for a, b in zip(src, out) if a != b]
        assert len(src) == len(out) and len(diff) == 6                       # 只动了六个填空
        assert "工业异常检测 \\1" in diff[0][1] and "（没填）" in diff[1][1] and "CFG" in diff[4][1]
    free = (d / "prompt_free.md").read_text(encoding="utf-8")
    assert "骨架" not in free and "思维链" not in free                       # 自由版不透露另一种找法


def test_run_isolated_and_status(proj):
    d = idea.new(proj, {"field": "x"})
    calls = []
    assert idea.run(proj, d.name, runner=_runner(calls)) == {}
    assert len(calls) == 4 and len({c[2] for c in calls}) == 4               # 每份一个空文件夹
    for cmd, stdin, cwd, files in calls:
        assert files == [] and proj not in cwd.parents and "resume" not in " ".join(map(str, cmd))
    s = idea.status(proj, d.name)
    assert sum(x.startswith("[有]") for x in s) == 4 and sum(x.startswith("[缺]") for x in s) == 2
    calls.clear()
    idea.run(proj, d.name, runner=_runner(calls))
    assert calls == []                                                       # 重跑只补缺的


def test_run_reports_missing(proj):
    quota.record(proj, "codex", {"5h": {"used": 99, "reset": None}})
    d = idea.new(proj, {"field": "x"})
    m = idea.run(proj, d.name, runner=_runner([], bad=("agy",)))
    assert "95" in m["codex_free"] or "99" in m["codex_free"]
    assert "太短" in m["gemini_free"] and not (d / "gemini_free.md").exists()


def test_agy_only_fetch_allowed():
    rx = re.compile(re.search(r"regex:(.*)\)$", AGY_FETCH).group(1))
    assert rx.search("ar fetch https://arxiv.org/abs/2207.12598")
    for bad in ("ar fetch https://a.b; rm x", "ar fetch https://a.b | sh", "ar fetch file:///etc/passwd",
                "ar lock", "ar fetch https://a.b && x", "echo ar fetch https://a.b", "ar fetch https://a.b $(x)"):
        assert not rx.search(bad), bad


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://10.0.0.1/", "file:///c:/x", "http://[::1]/",
                                 "http://169.254.169.254/latest", "ftp://a.b/"])
def test_fetch_refuses_local(url):
    with pytest.raises(ARError):
        fetch.check(url)


def test_text_of():
    t = fetch.text_of("<head><title>a</title></head><script>bad()</script><p>x &amp; y</p><p>z</p>")
    assert "bad" not in t and "x & y" in t and "z" in t
