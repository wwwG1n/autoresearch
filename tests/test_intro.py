"""第一次使用时介绍框架。"""
import pytest

from ar import cli, hook_agy_session, hook_session, intro, project
from ar.common import ARError

REAL = intro.pending
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def proj(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(intro, "pending", REAL)
    assert cli.main(["init", str(tmp_path / "p"), "--name", "demo"]) == 0
    assert "ar intro" in capsys.readouterr().out                                # 新建项目时就提醒
    monkeypatch.chdir(tmp_path / "p")
    return tmp_path / "p"


def _claude(root):
    return hook_session.handle({"hook_event_name": "UserPromptSubmit", "cwd": str(root), "session_id": SID, "prompt": "你好"}) or ""


def _agy(root, n=0):
    return str(hook_agy_session.handle({"conversationId": SID, "cwd": str(root), "invocationNum": n, "lastUserInput": "你好"}))


def test_first_use_is_introduced_once(proj, tmp_path, capsys):
    assert "ar intro" in _claude(proj) and "ar intro" in _agy(proj) and "ar intro" not in _agy(proj, 1)
    with pytest.raises(ARError, match="介绍完才能开工"):
        project.set_stage("0", proj)
    assert cli.main(["intro"]) == 0
    out = capsys.readouterr().out
    assert "你只要做三件事" in out and "不要只说「已介绍」" in out and "想多了解再看" not in out     # 只讲重点
    assert "ar intro" not in _claude(proj) and "ar intro" not in _agy(proj)
    with pytest.raises(ARError, match="模型"):                                   # 轮到下一道关卡
        project.set_stage("0", proj)
    assert cli.main(["init", str(tmp_path / "q"), "--name", "demo2"]) == 0       # 同一台电脑的下一个项目不再重复
    assert "ar intro" not in capsys.readouterr().out
    assert cli.main(["intro"]) == 0                                              # 想再听随时可以


def test_adopt_scan_mentions_it(proj, tmp_path, capsys):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "train.py").write_text("x = 1\n", encoding="utf-8")
    cli.main(["adopt", "scan", str(tmp_path / "old")])
    assert "ar intro" in capsys.readouterr().out


def test_running_project_not_interrupted(proj):
    project.update_state(lambda s: s.__setitem__("stage", "4"), proj)
    assert "ar intro" not in _claude(proj) and "ar intro" not in _agy(proj)
    assert project.set_stage("5", proj)["stage"] == "5"


def test_doc_in_plain_words():
    t = intro.DOC.read_text(encoding="utf-8")
    first = t.split(intro.CUT)[0]
    assert intro.CUT in t and len(first) < 700 and "|" not in first             # 一屏看得完
    assert not any(w in t for w in ("HC1", "HC2", "hook", "sanity", "STATE.yaml", "broad"))
