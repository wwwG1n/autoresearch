import pytest

from ar import locks


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """测试不碰真实环境：清掉 AR_PROJECT / CLAUDE_PROJECT_DIR，见证副本写到临时目录。"""
    monkeypatch.delenv("AR_PROJECT", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr(locks, "WITNESS_DIR", tmp_path / "_witness")
