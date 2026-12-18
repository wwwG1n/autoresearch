import json
import os
import subprocess
import sys

import pytest

from ar import locks, project
from ar.common import ARError
from ar.hook_pretooluse import decide


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    (root / "eval" / "metric.py").write_text("def f(): return 1\n", encoding="utf-8")
    (root / "eval" / "empty_sub").mkdir()
    (root / "src" / "model.py").write_text("x=1\n", encoding="utf-8")
    (root / "configs" / "split.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    locks.add(root, ["INNOVATION.md", "eval", "configs/split.json"], "HC1")
    return root


# ---------- verify ----------
def test_verify_clean(proj):
    assert locks.verify(proj) == []


@pytest.mark.parametrize("mutate,expect", [
    (lambda r: (r / "eval" / "metric.py").write_text("def f(): return 2\n"), "metric.py：被改动"),
    (lambda r: (r / "eval" / "extra.py").write_text(""), "extra.py：新增"),
    (lambda r: (r / "eval" / "empty_sub").rmdir(), "empty_sub：被删除"),
    (lambda r: (r / "eval" / "__pycache__").mkdir(), "PYTHONDONTWRITEBYTECODE"),
    (lambda r: (r / "INNOVATION.md").unlink(), "不见了"),
])
def test_verify_detects(proj, mutate, expect):
    mutate(proj)
    probs = locks.verify(proj)
    assert any(expect in p for p in probs), probs


def test_verify_file_replaced_by_dir(proj):
    (proj / "configs" / "split.json").unlink()
    (proj / "configs" / "split.json").mkdir()
    assert any("现在不是" in p for p in locks.verify(proj))


def test_witness_detects_locks_laundering(proj):
    # agent 写脚本直接改文件 + 改 LOCKS.yaml 里的哈希（绕过 hook 的"洗白"）
    (proj / "eval" / "metric.py").write_text("def f(): return 99\n")
    data = locks.load_locks(proj)
    for e in data["locked"]:
        if e["path"] == "eval":
            e["manifest"] = locks.manifest(proj / "eval")
    import yaml
    (proj / "LOCKS.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    probs = locks.verify(proj)
    assert any("见证副本不一致" in p for p in probs)


def test_witness_deleted_detected(proj):
    locks.witness_path(proj).unlink()
    assert any("见证副本" in p for p in locks.verify(proj))


def test_add_rules(proj):
    with pytest.raises(ARError):
        locks.add(proj, ["eval"], "again")              # 重复
    with pytest.raises(ARError):
        locks.add(proj, ["eval/metric.py"], "x")        # 与已锁定目录重叠
    with pytest.raises(ARError):
        locks.add(proj, ["."], "x")                     # 项目根
    with pytest.raises(ARError):
        locks.add(proj, ["STATE.yaml"], "x")            # 本来就受保护
    with pytest.raises(ARError):
        locks.add(proj, ["../outside"], "x")


def test_unlock_requires_tty(proj):
    with pytest.raises(ARError):
        locks.unlock(proj, "eval", "reason")


def test_unlock_interactive(proj, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: "eval")
    locks.unlock(proj, "eval", "评测指标定义有误")
    data = locks.load_locks(proj)
    assert "eval" not in [e["path"] for e in data["locked"]]
    assert data["unlock_log"][0]["reason"] == "评测指标定义有误"
    assert locks.verify(proj) == []                     # 见证副本同步更新


# ---------- hook：编辑工具 ----------
def _p(tool, cwd, **ti):
    return {"tool_name": tool, "tool_input": ti, "cwd": str(cwd)}


@pytest.mark.parametrize("fp", ["eval/metric.py", "INNOVATION.md", "LOCKS.yaml", "STATE.yaml",
                                ".claude/settings.json", ".claude/settings.local.json",
                                ".claude/hooks/x.py", "eval/new.py", ".git/config"])
def test_hook_blocks_edits(proj, fp):
    assert decide(_p("Write", proj, file_path=fp))
    assert decide(_p("Edit", proj, file_path=str(proj / fp)))


@pytest.mark.skipif(os.name != "nt", reason="Windows 大小写")
def test_hook_case_insensitive_windows(proj):
    assert decide(_p("Write", proj, file_path=".claude/SETTINGS.LOCAL.JSON"))
    assert decide(_p("Write", proj, file_path="EVAL/metric.py"))
    assert decide(_p("Write", proj, file_path="innovation.md."))


def test_hook_blocks_outside_protected(proj):
    from ar.common import FRAMEWORK_ROOT
    assert decide(_p("Edit", proj, file_path=str(FRAMEWORK_ROOT / "ar" / "hook_pretooluse.py")))
    assert decide(_p("Write", proj, file_path=os.path.expanduser("~/.claude/settings.json")))


def test_hook_allows_src(proj):
    assert decide(_p("Edit", proj, file_path="src/model.py")) is None
    assert decide(_p("Edit", proj / "src", file_path="model.py")) is None


def test_hook_missing_fields_fail_closed(proj):
    assert decide(_p("Write", proj))
    assert decide(_p("Bash", proj))
    assert decide({"tool_name": "Bash", "tool_input": "x", "cwd": str(proj)})


def test_hook_fail_closed_when_anchor_moved(proj):
    (proj / "LOCKS.yaml").rename(proj / "L.bak")
    with pytest.raises(ARError):
        decide(_p("Write", proj, file_path="eval/metric.py"))


def test_hook_checkpoint_before_edit(proj):
    (proj / "src" / "model.py").write_text("x=2\n")
    before = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=proj, capture_output=True, text=True).stdout
    assert decide(_p("Edit", proj, file_path="src/model.py")) is None
    after = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=proj, capture_output=True, text=True).stdout
    assert int(after) == int(before) + 1


# ---------- hook：命令 ----------
BLOCK = [
    "echo 1 > eval/metric.py",
    "echo x >> LOCKS.yaml",
    "sed -i 's/1/2/' eval/metric.py",
    "sed --in-place 's/1/2/' eval/metric.py",
    "rm -rf eval",
    "rm -rf .claude",
    "mv configs configs_bak",                         # 锁定文件的祖先目录
    "mv STATE.yaml .state.bak",
    "cp /tmp/x.py eval/metric.py",
    "cd eval && sed -i 's/1/2/' metric.py",
    "cd eval; echo 1 > metric.py",
    "python -c \"open('INNOVATION.md','w').write('')\"",
    "py -c \"import os; os.remove('INNOVATION.md')\"",
    "python -c \"import shutil; shutil.rmtree('eval')\"",
    "git checkout -- eval/metric.py",
    "git checkout .",
    "git restore .",
    "git reset --hard HEAD~1",
    "git clean -fd",
    "git stash",
    "git apply fix.patch",
    "patch -p1 < fix.patch",
    "Set-Content -Path eval\\metric.py -Value x",
    "Remove-Item -Recurse eval",
    "powershell -Command \"Remove-Item eval -Recurse\"",
    "powershell -EncodedCommand ZQBjAGgAbwA=",
    "bash -c 'rm -rf eval'",
    "ar unlock eval --reason x",
    "python -m ar unlock eval --reason x",
    "ar proposal approve-human proposals/E1.md",
    "ar gate record-hc2",
    "rm -rf ev*",
    "rm eval/*.py",
    "d=eval; rm -rf $d",
    "tee eval/metric.py < /tmp/x",
]


@pytest.mark.parametrize("cmd", BLOCK)
def test_hook_blocks_commands(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)), cmd


ALLOW = [
    "cat eval/metric.py",
    "grep -n \"open(\" eval/metric.py",
    "grep -n copy eval/metric.py",
    "python eval/metric.py > runs/r1/eval.log",
    "python eval/metric.py 2>&1 | tail -5",
    "python eval/metric.py 2>/dev/null",
    "python eval/metric.py --patch-size 16",
    "python train.py --mode eval > runs/r1/log.txt",
    "mkdir -p runs/eval && echo 1 > runs/eval/out.txt",
    "cp eval/metric.py runs/r1/backup.py",
    "python -c \"from eval import metric; print(metric.f())\"",
    "ls eval",
    "ar lock verify",
    "echo hi > src/model.py",
    "git add -A && git commit -m 'x'",
    "git checkout abc123 -- src configs/model.yaml",
    "git checkout -b exp-12",
    "git status && git diff",
    "nohup python train.py > runs/r2/log.txt 2>&1 &",
    "rm -rf runs/old_run",
    "cd src && python -m pytest -q",
]


@pytest.mark.parametrize("cmd", ALLOW)
def test_hook_allows(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)) is None, cmd


def test_hook_powershell_tool(proj):
    assert decide(_p("PowerShell", proj, command="Remove-Item eval\\metric.py"))
    assert decide(_p("PowerShell", proj, command="Get-Content eval\\metric.py")) is None


def test_hook_remote_tool(proj):
    assert decide(_p("mcp__remote-ssh__ssh_exec", proj, command="rm -rf eval", host="gpu2"))
    assert decide(_p("mcp__remote-ssh__ssh_exec", proj, command="nvidia-smi", host="gpu2")) is None
    # 任意服务器名下的 ssh_exec 都按远程命令检查
    assert decide(_p("mcp__my-lab-ssh__ssh_exec", proj, command="rm -rf eval", host="gpu2"))


def test_template_matchers_cover_tools():
    """模板 settings.json 的 matcher 按 Claude Code 规则匹配：纯名字列表精确匹配，含正则字符的按不锚定正则。"""
    import json
    import re as _re
    from ar.common import TEMPLATE_DIR
    groups = json.loads((TEMPLATE_DIR / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]

    def hit(tool):
        for g in groups:
            m = g["matcher"]
            if _re.fullmatch(r"[\w\-, |]*", m):
                if tool in {x.strip() for x in _re.split(r"[|,]", m)}:
                    return True
            elif _re.search(m, tool):
                return True
        return False
    for t in ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell",
              "mcp__remote-ssh__ssh_exec", "mcp__my-lab-ssh__ssh_exec", "CronCreate", "ScheduleWakeup",
              "SendMessage", "RemoteTrigger", "mcp__ccd_session__start_session", "mcp__x__send_message"]:
        assert hit(t), t
    for t in ["BashOutput", "Read", "mcp__x__ssh_exec_v2", "mcp__x__read_file", "CronList",
              "mcp__x__start_session_v2", "SendMessages"]:
        assert not hit(t), t


def test_hook_process_exit_codes(proj):
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(proj)}

    def run(inp):
        return subprocess.run([sys.executable, "-I", "-m", "ar.hook_pretooluse"], cwd=proj, env=env,
                              input=inp, capture_output=True, text=True, encoding="utf-8")
    deny = run(json.dumps(_p("Write", proj, file_path="eval/metric.py")))
    assert deny.returncode == 2 and "锁定" in deny.stderr
    assert run(json.dumps(_p("Write", proj, file_path="src/model.py"))).returncode == 0
    assert run("not json").returncode == 2


def test_hook_not_hijacked_by_project_module(proj):
    """项目根伪造 ar/ 包，-I 模式下不会被加载。"""
    fake = proj / "ar"
    fake.mkdir()
    (fake / "__init__.py").write_text("")
    (fake / "hook_pretooluse.py").write_text("raise SystemExit(0)\n")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(proj)}
    r = subprocess.run([sys.executable, "-I", "-m", "ar.hook_pretooluse"], cwd=proj, env=env,
                       input=json.dumps(_p("Write", proj, file_path="eval/metric.py")),
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2
