"""协作 Claude 的对话：换账号前、额度到 95% 时压缩；总结存进项目，开新对话时带上。"""
import json
import time
from types import SimpleNamespace

import pytest

from ar import cli, collab, compact, project, quota, review
from ar.common import ARError, load_yaml, save_yaml
from tests_fake import Fake


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    monkeypatch.setattr(compact.Path, "home", lambda: tmp_path / "home")
    p = root / "config" / "roles.yaml"
    save_yaml(p, {**load_yaml(p), "main": "gemini", "reviewers": [
        {"name": "claude", "cli": "claude", "model": "opus", "effort": "medium", "roles": ["hard", "broad"]}]})
    d = tmp_path / "home" / ".claude" / "projects" / "x"
    d.mkdir(parents=True)
    for sid in ("s1", "s2"):
        rows = [{"isCompactSummary": True, "message": {"content": "旧的总结"}}, {"message": {"content": "提到 isCompactSummary"}},
                {"isCompactSummary": True, "message": {"content": f"{sid} 的总结，密码：hunter2abc"}}]
        (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows), encoding="utf-8")
    review._remember_session(root, "claude", "s1")
    review._remember_session(root, "claude#code", "s2")
    return root


def claude(boundary=True, rc=0, err=""):
    calls = []

    def run(cmd, stdin, timeout, cwd):
        calls.append((cmd, stdin))
        ev = [{"type": "system", "subtype": "init"}] + ([{"type": "system", "subtype": "compact_boundary"}] if boundary else []) + \
            [{"type": "result", "is_error": bool(err), "result": err}]
        return SimpleNamespace(stdout="\n".join(map(json.dumps, ev)), stderr="", returncode=rc)
    run.calls = calls
    return run


def out_of_quota(root, used=95.0):
    quota.record(root, "claude", {"5h": {"used": used, "reset": time.time() + 3600}})


def test_before_switching_account(proj, monkeypatch, capsys):
    r = claude()
    monkeypatch.setattr(compact, "_runner", r)
    assert not cli.main(["quota", "switching", "--who", "claude"])
    out = capsys.readouterr().out
    assert "可以换 claude 的账号了" in out and [c[0][-1] for c in r.calls] == ["s1", "s2"] and r.calls[0][1].startswith("/compact ")
    note = (proj / "handoff" / "briefs" / "claude.code.compact.md").read_text(encoding="utf-8")
    assert "s2 的总结" in note and "旧的总结" not in note and "hunter2abc" not in note
    cli.main(["collab", "compact"])
    assert "没有新内容" in capsys.readouterr().out and len(r.calls) == 2
    review._remember_session(proj, "claude", "s1")                                      # 又聊过了：可以再压
    compact.compact(proj, "claude", runner=r)
    assert len(r.calls) == 3


def test_summary_goes_into_new_conversation(proj):
    compact.compact(proj, "claude", runner=claude())
    review.reset_sessions(proj)
    f = Fake()
    review.run_review(proj, "claude", "plan", "审这个", runner=f)
    collab.discuss(proj, "claude", "design", "聊聊", fresh=False, runner=f)
    collab.code(proj, "claude", "写函数", runner=f)
    assert "s1 的总结" in f.calls[0][1] and "s1 的总结" not in f.calls[1][1]             # 第二次是接着聊
    assert "s2 的总结" in f.calls[2][1] and "s1 的总结" not in f.calls[2][1]


def test_auto_only_at_95_and_once(proj, monkeypatch):
    r = claude()
    monkeypatch.setattr(compact, "_runner", r)
    out_of_quota(proj, 94.0)
    quota.advise(proj)
    assert not r.calls
    out_of_quota(proj)
    assert sum("已自动压缩" in x for x in quota.advise(proj)) == 2 and len(r.calls) == 2
    assert not any("已自动压缩" in x for x in quota.advise(proj)) and len(r.calls) == 2


def test_auto_before_substitute_review(proj, monkeypatch):
    r = claude()
    monkeypatch.setattr(compact, "_runner", r)
    out_of_quota(proj)
    f = Fake()
    assert review.run_review(proj, "claude", "plan", "x", runner=f).passed
    assert len(r.calls) == 2 and "agy" in f.calls[0][0][0]


def test_failure_does_not_block_and_is_not_repeated(proj, monkeypatch, capsys):
    r = claude(boundary=False, rc=1, err="usage limit reached")
    monkeypatch.setattr(compact, "_runner", r)
    out_of_quota(proj)
    assert any("没压成" in x for x in quota.advise(proj))
    quota.advise(proj)
    assert len(r.calls) == 2
    cli.main(["quota", "switching", "--who", "claude"])                                 # 用户要换账号：再试一次，不成也能换
    out = capsys.readouterr().out
    assert len(r.calls) == 4 and "可以换 claude 的账号了" in out and "不影响换" in out
    assert "内容太少" in compact.compact(proj, "claude", runner=claude(boundary=False))[0]


def test_busy_skips(proj):
    out_of_quota(proj)
    with review._exclusive(proj):
        assert compact.low(proj, quota._load(proj), runner=claude()) == []


def test_other_cli_writes_summary_then_reopens(proj):
    p = proj / "config" / "roles.yaml"
    save_yaml(p, {**load_yaml(p), "main": "claude", "reviewers": [{"name": "codex", "cli": "codex", "model": None, "roles": ["hard"]}]})
    review._remember_session(proj, "codex", "x-old")
    quota.record(proj, "codex", {"5h": {"used": 97.0, "reset": time.time() + 3600}})       # 只剩一点也用来写总结
    f = Fake("我负责找错，第 3 条还没解决")
    out = "\n".join(compact.switching(proj, "codex", runner=f))
    assert "x-old" in f.calls[0][0] and "已写好总结" in out and "可以换 codex" in out
    assert "codex" not in review._sessions(proj)
    quota.record(proj, "codex", {"5h": {"used": 1.0, "reset": time.time() + 3600}})
    g = Fake()
    review.run_review(proj, "codex", "plan", "审这个", runner=g)
    assert "第 3 条还没解决" in g.calls[0][1] and "x-old" not in g.calls[0][0]


def test_main_account_also_compacts_first(proj):
    out = "\n".join(compact.switching(proj, "gemini", runner=claude()))
    assert "先别换" in out and "/compact" in out and "协作 claude" not in out              # 主力是 gemini，协作 claude 不受影响
    both = "\n".join(compact.switching(proj, runner=claude()))
    assert "协作 claude 审查和讨论：已压缩" in both and "先别换" in both


def test_switched_forgets_old_quota(proj):
    out_of_quota(proj)
    (proj / quota.TRY).touch()
    assert not cli.main(["quota", "switched"])
    assert not quota.is_out(quota._load(proj), "claude")
