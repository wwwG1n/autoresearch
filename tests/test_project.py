import pytest

from ar import project
from ar.common import ARError, load_yaml


def test_init_creates_structure(tmp_path):
    root = project.init_project(tmp_path / "p", "demo")
    for f in ["STATE.yaml", "LOCKS.yaml", "INNOVATION.md", "EVAL_SPEC.md", "PLAN.md",
              "LESSONS.md", "proposals/_TEMPLATE.md", "config/roles.yaml", "reviews/SKIPPED.md"]:
        assert (root / f).is_file(), f
    for d in project.PROJECT_DIRS:
        assert (root / d).is_dir(), d
    st = load_yaml(root / "STATE.yaml")
    assert st["project"] == "demo" and st["stage"] == "intro" and st["mode"] == "day"


def test_init_refuses_existing(tmp_path):
    project.init_project(tmp_path / "p", "demo")
    with pytest.raises(ARError):
        project.init_project(tmp_path / "p", "demo")


def test_skip_rules(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    with pytest.raises(ARError):
        project.skip_stage("0", "INNOVATION.md")   # 阶段 0 不能跳过
    for bad in ["missing.md", ".", "ideas", "../x.md"]:
        with pytest.raises(ARError):
            project.skip_stage("1", bad)
    (root / "ideas" / "empty.md").write_text("", encoding="utf-8")
    with pytest.raises(ARError):
        project.skip_stage("1", "ideas/empty.md")  # 空文件不算材料
    (root / "ideas" / "mine.md").write_text("x", encoding="utf-8")
    st = project.skip_stage(1, "ideas\\mine.md" if __import__("os").name == "nt" else "ideas/mine.md")
    assert st["skipped_stages"] == ["1"]
    assert st["history"][-1]["material"] == "ideas/mine.md"


def test_int_stage_normalized(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    (root / "STATE.yaml").write_text(
        (root / "STATE.yaml").read_text(encoding="utf-8").replace("stage: intro", "stage: 2")
        .replace("history: []", "history:"), encoding="utf-8")
    st = project.load_state()
    assert st["stage"] == "2" and st["history"] == []
    project.set_stage("3")


def test_find_root_precedence(tmp_path, monkeypatch):
    from ar.common import find_project_root
    a = project.init_project(tmp_path / "a", "a")
    b = project.init_project(tmp_path / "b", "b")
    monkeypatch.setenv("AR_PROJECT", str(a))
    assert find_project_root() == a
    assert find_project_root(b / "src") == b     # 显式 start 不被环境变量带偏


def test_init_is_git_repo_and_hook_absolute(tmp_path):
    import json, sys
    root = project.init_project(tmp_path / "p", "demo")
    assert (root / ".git").is_dir()
    groups = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(groups) == 3                              # 本地工具、能生成"用户消息"的工具、远程 ssh_exec 各一组，都要换成绝对路径
    for g in groups:
        h = g["hooks"][0]
        assert h["args"] == ["-I", "-m", "ar.hook_pretooluse"] and h["onFailure"] == "block"
        assert h["command"].lower().endswith(("python.exe", "python", "python3")) and h["command"] != "python"
    hooks = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    for ev, m in (("PostCompact", "auto"), ("SessionStart", "compact"), ("UserPromptSubmit", None)):
        (g,) = hooks[ev]
        assert g.get("matcher") == m and g["hooks"][0]["args"] == ["-I", "-m", "ar.hook_session"]
        assert g["hooks"][0]["command"] == groups[0]["hooks"][0]["command"]


def test_state_header_and_atomic(tmp_path):
    root = project.init_project(tmp_path / "p", "demo")
    assert (root / "STATE.yaml").read_text(encoding="utf-8").startswith("# 项目状态")
    assert not list(root.glob(".STATE.yaml.*.tmp"))


def _rv(name="gemini", cli="agy", roles=("broad",)):
    return {"name": name, "cli": cli, "roles": list(roles)}


def test_roles_validation():
    ok = {"main": "claude", "reviewers": [_rv(), _rv("codex", "codex", ["hard"])]}
    assert project.validate_roles(ok) == []
    w = project.validate_roles({"main": "claude", "reviewers": [_rv("claude", "claude", ["hard", "broad"])]})
    assert any("同一家" in x for x in w)
    assert any("hard" in x for x in project.validate_roles({"main": "claude", "reviewers": [_rv()]}))
    bad = [
        {"main": "gpt", "reviewers": [_rv()]},
        {"main": "claude", "reviewers": []},
        {"main": "claude", "reviewers": ["gemini"]},
        {"main": "claude", "reviewers": [_rv(cli="gemini-cli")]},
        {"main": "claude", "reviewers": [_rv(roles=["other"])]},
        {"main": "claude", "reviewers": [_rv(), _rv()]},
        {"main": "claude", "reviewers": [_rv()], "timeouts_sec": {"default": -1}},
        ["not", "a", "dict"],
    ]
    for r in bad:
        with pytest.raises(ARError):
            project.validate_roles(r)


def test_reviewers_for_role():
    roles = {"main": "claude", "reviewers": [_rv(), _rv("codex", "codex", ["hard"])]}
    assert [r["name"] for r in project.reviewers_for(roles, "hard")] == ["codex"]


def test_invalid_stage_rejected(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    st = project.load_state()
    st["stage"] = "9"
    with pytest.raises(ARError):
        project.save_state(st)


def test_iron_rules_in_every_channel(tmp_path):
    from ar import collab, review
    from ar.common import IRON
    t = (project.init_project(tmp_path / "p", "demo") / "CLAUDE.md").read_text(encoding="utf-8")
    assert t.index("铁律") < t.index("怎么干活") and all(f"{i}. **" in t for i in range(1, 6))
    assert all(IRON in x for x in (collab.CODE_FOOTER, collab.DISCUSS_FOOTER, review.PROMPT_FOOTER))
