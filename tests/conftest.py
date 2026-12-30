import pytest

from ar import intro, locks, quota, rules, selfcheck, sync


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """测试不碰真实环境：清掉 AR_PROJECT / CLAUDE_PROJECT_DIR，见证副本写到临时目录。"""
    monkeypatch.delenv("AR_PROJECT", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("AR_REVIEWER", raising=False)
    monkeypatch.setattr(locks, "WITNESS_DIR", tmp_path / "_witness")
    monkeypatch.setattr(sync, "HOME", tmp_path / "_arhome")
    monkeypatch.setattr(rules, "HOME", tmp_path / "_rulehome")
    monkeypatch.setattr(rules, "_parents", lambda root: [root.resolve().parent])
    monkeypatch.setattr(intro, "pending", lambda: None)                   # 只在 test_intro.py 里测真的
    monkeypatch.setattr(selfcheck, "pending", lambda root, st: None)      # 只在 test_selfcheck.py 里测真的
    monkeypatch.setattr(quota, "read_codex", lambda: None)
    monkeypatch.setattr(quota, "read_gemini", lambda *a: None)
    monkeypatch.setattr(quota, "read_claude", lambda *a: None)
