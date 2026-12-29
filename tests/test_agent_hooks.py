import json
import os
import subprocess
import sys

import pytest

from ar import hook_agy, hook_codex, locks, project
from ar.common import FRAMEWORK_ROOT


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    (root / "eval" / "metric.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    locks.add(root, ["eval"], "HC1")
    return root


def _run(mod, payload, root):
    return subprocess.run([sys.executable, "-m", f"ar.{mod}"], input=payload if isinstance(payload, str) else json.dumps(payload),
                          capture_output=True, text=True, encoding="utf-8", cwd=root,
                          env={**os.environ, "PYTHONPATH": str(FRAMEWORK_ROOT), "PYTHONIOENCODING": "utf-8"})


def _codex(root, tool, cmd):
    return {"tool_name": tool, "tool_input": {"command": cmd}, "cwd": str(root), "session_id": "11111111-2222-3333-4444-555555555555"}


@pytest.mark.parametrize("patch,blocked", [
    ("*** Begin Patch\n*** Update File: eval/metric.py\n@@\n-x=1\n+x=2\n*** End Patch", True),
    ("*** Begin Patch\n*** Update File: src/a.py\n*** Move to: eval/b.py\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: src/a.txt\n+1\n*** Delete File: eval/metric.py\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: .codex/hooks.json\n+{}\n*** End Patch", True),
    ("*** Begin Patch\n*** Add File: src/a.log\n+1\n*** End Patch", False),
    ("看不懂的内容", True)])
def test_codex_patch(proj, patch, blocked):
    assert bool(hook_codex.decide(_codex(proj, "apply_patch", patch))) is blocked


def test_codex_shell(proj):
    assert hook_codex.decide(_codex(proj, "Bash", "rm eval/metric.py"))
    assert hook_codex.decide(_codex(proj, "Bash", "ls src")) is None
    if os.name == "nt":
        assert hook_codex.decide(_codex(proj, "Bash", "Remove-Item eval\\metric.py"))


def test_codex_exit_codes(proj):
    assert _run("hook_codex", _codex(proj, "Bash", "rm eval/metric.py"), proj).returncode == 2
    assert _run("hook_codex", "不是 json", proj).returncode == 2


def _agy(root, name, **args):
    return {"toolCall": {"id": "1", "name": name, "args": args}, "cwd": str(root), "conversationId": "abcdef12"}


def test_agy(proj):
    assert hook_agy.decide(_agy(proj, "edit_file", Path="eval/metric.py", Target="1", Replacement="2"))
    assert hook_agy.decide(_agy(proj, "write_to_file", TargetFile=str(proj / "eval" / "metric.py")))
    assert hook_agy.decide(_agy(proj, "write_file", Path=".agents/hooks.json", Content="{}"))
    assert hook_agy.decide(_agy(proj, "write_file", Content="没写路径"))
    assert hook_agy.decide(_agy(proj, "run_command", CommandLine="rm eval/metric.py"))
    assert hook_agy.decide(_agy(proj, "run_command", CommandLine="ls src")) is None


def test_agy_always_exit_zero_with_json(proj):
    for payload, deny in ((_agy(proj, "edit_file", Path="eval/metric.py"), True), ("坏 json", True),
                          (_agy(proj, "run_command", CommandLine="ls src"), False)):
        r = _run("hook_agy", payload, proj)
        assert r.returncode == 0 and (json.loads(r.stdout).get("decision") == "deny") is deny     # 非 0 退出会被 agy 放行
