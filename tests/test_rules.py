"""规则冲突：找全别处的规则，由用户判断，没判断完不开工。"""
import json

import pytest

from ar import hook_session, project, rules
from ar.common import ARError, load_yaml, save_yaml
from ar.models import summary


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    project.update_state(lambda s: s.update(models_confirmed={"choice": summary(load_yaml(root / "config" / "roles.yaml"))}), root)
    return root


def put(p, text="总是先写测试\n"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


ONE = {"framework": "消融没要求就不跑", "other": "每个实验都要做消融", "where": "~/.claude/CLAUDE.md", "difference": "要不要做消融"}


def test_nothing_elsewhere_no_check(proj):
    assert rules.sources(proj) == {} and project.set_stage("0", proj)["stage"] == "0"


def test_finds_all_places(proj):
    slug = rules.re.sub(r"[^A-Za-z0-9]", "-", str(proj.resolve()))
    for f in (".claude/CLAUDE.md", ".claude/rules/a/b.md", ".codex/AGENTS.md", ".gemini/GEMINI.md", f".claude/projects/{slug}/memory/x.md",
              ".claude/projects/别的项目/memory/y.md"):
        put(rules.HOME / f)
    put(proj.parent / "CLAUDE.md")
    put(proj / "CLAUDE.local.md")
    put(proj / ".claude" / "rules" / "r.md")
    t = (proj / "CLAUDE.md").read_text(encoding="utf-8")
    put(proj / "CLAUDE.md", f"老规则\n\n{project.AR_MARK}\n{t}")
    got = rules.sources(proj)
    assert set(got) == {"~/.claude/CLAUDE.md", "~/.claude/rules/a/b.md", "~/.codex/AGENTS.md", "~/.gemini/GEMINI.md",
                        f"~/.claude/projects/{slug}/memory/x.md", (proj.parent.resolve() / "CLAUDE.md").as_posix(),
                        "CLAUDE.local.md", ".claude/rules/r.md", "CLAUDE.md"}
    assert got["CLAUDE.md"].decode() == "老规则"               # 框架自己的部分不算


def test_blocks_start_until_user_decides(proj):
    put(rules.HOME / ".claude" / "CLAUDE.md")
    with pytest.raises(ARError, match="没比对"):
        project.set_stage("0", proj)
    with pytest.raises(ARError, match="--none"):
        rules.confirm(proj)                                    # 空表不能糊里糊涂地登记
    save_yaml(proj / rules.FILE, {"conflicts": [ONE]})
    with pytest.raises(ARError, match="decision"):
        rules.confirm(proj)
    save_yaml(proj / rules.FILE, {"conflicts": [{**ONE, "decision": "按框架的来"}]})
    with pytest.raises(ARError, match="不要写 --none"):
        rules.confirm(proj, none=True)
    assert rules.confirm(proj) == 1
    assert project.set_stage("0", proj)["stage"] == "0"


def test_new_undecided_conflict_blocks_start(proj):
    put(rules.HOME / ".claude" / "CLAUDE.md")
    rules.confirm(proj, none=True)
    save_yaml(proj / rules.FILE, {"conflicts": [ONE]})
    with pytest.raises(ARError, match="没判断完"):
        project.set_stage("0", proj)


def test_later_change_reminds_but_not_blocks(proj):
    from ar.preflight import status
    g = rules.HOME / ".claude" / "CLAUDE.md"
    put(g)
    rules.confirm(proj, none=True)
    project.set_stage("0", proj)

    def start():
        return hook_session.handle({"hook_event_name": "SessionStart", "source": "startup", "session_id": "11111111-2222", "cwd": str(proj)})
    assert not start()
    put(g, "改过了\n")
    assert "~/.claude/CLAUDE.md" in json.loads(start())["hookSpecificOutput"]["additionalContext"]
    assert any(x.startswith("规则：") for x in status(proj))
    assert project.set_stage("1", proj)["stage"] == "1"
    g.unlink()                                                 # 换了设备，这台没有那个文件：不算改过
    assert not start()


def test_scan_changes_no_rule_files(proj, capsys):
    from ar import cli
    g = rules.HOME / ".claude" / "CLAUDE.md"
    put(g)
    assert cli.main(["rules", "scan"]) == 0
    out = capsys.readouterr().out
    assert "[要比对] ~/.claude/CLAUDE.md" in out and g.read_text(encoding="utf-8") == "总是先写测试\n"
    assert rules.conflicts(proj) == [] and (proj / rules.FILE).exists()


def test_rules_are_equal_in_template(proj):
    t = (proj / "CLAUDE.md").read_text(encoding="utf-8")
    assert "平级" in t and "以这五条为准" not in t
