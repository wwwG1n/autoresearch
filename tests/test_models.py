"""开工前选模型：没选不能开工、型号核对、登记后又改要重新确认。"""
import json
from types import SimpleNamespace

import pytest

from ar import cli, models, preflight, project
from ar.common import ARError, load_yaml
from test_gate import proj  # noqa: F401

CODEX = json.dumps({"models": [{"slug": "gpt-a", "visibility": "list", "supported_reasoning_levels": [{"effort": "low"}]},
                               {"slug": "gpt-hidden", "visibility": "hide"}]})
AGY = "Fetching available models...\ngemini-x-high\tX (High)\n"


def fake(cmd, stdin, timeout, cwd):
    return SimpleNamespace(returncode=0, stdout=CODEX if cmd[0] == "codex" else AGY)


@pytest.fixture(autouse=True)
def _cli(monkeypatch):
    from ar import review
    monkeypatch.setattr(review, "_default_runner", fake)


GOOD = ["roles", "set", "--main", "claude", "--main-model", "opus", "--reviewer", "name=codex,model=gpt-a,effort=low,roles=hard",
        "--reviewer", "name=gemini,model=gemini-x-high,roles=broad", "--chores", "main", "--coder", "both"]


def test_available_parses_and_hides():
    assert models.available("codex") == {"gpt-a": ["low"]} and models.available("gemini") == {"gemini-x-high": []}
    assert models.available("codex", lambda *a: SimpleNamespace(returncode=1, stdout="")) is None
    assert models.available("codex", lambda *a: SimpleNamespace(returncode=0, stdout="坏")) is None


def test_new_project_must_choose_first(proj, capsys):  # noqa: F811
    with pytest.raises(ARError, match="还没有选定"):
        project.set_stage("0", proj)
    assert "哪个模型" in "\n".join(preflight.status(proj))
    assert not cli.main(GOOD)
    r = load_yaml(proj / "config" / "roles.yaml")
    assert r["main_model"] == "opus" and [x["cli"] for x in r["reviewers"]] == ["codex", "agy"] and r["timeouts_sec"]
    assert "已确认" in capsys.readouterr().out
    assert project.set_stage("0", proj)["stage"] == "0"


def test_manual_edit_needs_reconfirm_only_before_start(proj):  # noqa: F811
    cli.main(GOOD)
    p = proj / "config" / "roles.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("opus", "sonnet"), encoding="utf-8")
    with pytest.raises(ARError, match="改过"):
        project.set_stage("0", proj)
    cli.main(["roles", "confirm"])
    project.set_stage("0", proj)
    p.write_text(p.read_text(encoding="utf-8").replace("sonnet", "haiku"), encoding="utf-8")
    assert project.set_stage("1", proj)["stage"] == "1"                 # 已经开工：不拦


def test_claude_effort_reaches_every_command(tmp_path):
    from ar import collab, idea, models, review
    rv = {"name": "claude", "cli": "claude", "model": "opus", "effort": "medium", "roles": ["hard"]}
    f = tmp_path / "p.md"
    for r in (rv, {**rv, "effort": None}):
        cmds = [review._build(r, "x", f, None, tmp_path)[0], review._build(r, "x", f, "s1", tmp_path)[0], idea.command(r, "x")[0],
                collab.command(r, True, "x", f, None, tmp_path)[0], collab.command(r, False, "x", f, "s1", tmp_path)[0]]
        for c in cmds:
            assert (c[c.index("--effort") + 1] == "medium") if r["effort"] else "--effort" not in c
    assert models.check_model("claude", "opus", "medium") is None
    with pytest.raises(ARError, match="不支持推理强度"):
        models.check_model("claude", None, "超高")


@pytest.mark.parametrize("rv,msg", [
    ("name=codex,model=gpt-hidden,roles=hard+broad", "没有型号"), ("name=codex,model=gpt-a,effort=max,roles=hard+broad", "不支持推理强度"),
    ("name=foo,model=x,roles=hard", "name 必须是"), ("codex:gpt-a", "写成"), ("name=codex,model=gpt-a", "roles"),
])
def test_bad_choice_writes_nothing(proj, rv, msg):  # noqa: F811
    old = (proj / "config" / "roles.yaml").read_bytes()
    a = SimpleNamespace(action="set", main="claude", main_model="opus", reviewer=[rv], chores="main", coder="both")
    with pytest.raises(ARError, match=msg):
        models._cmd_roles(a)
    assert (proj / "config" / "roles.yaml").read_bytes() == old and not project.load_state(proj).get("models_confirmed")


def test_same_model_allowed_and_any_main(proj, capsys):  # noqa: F811
    assert not cli.main(["roles", "set", "--main", "gemini", "--main-model", "gemini-x-high",
                         "--reviewer", "name=gemini,model=gemini-x-high,roles=hard+broad", "--chores", "subagent", "--coder", "collab"])
    out = capsys.readouterr().out
    assert "同一家" in out and "AGENTS.md" in out
    assert not models.unconfirmed(proj, project.load_state(proj))


def test_chores_and_coder_must_be_asked(proj, capsys):  # noqa: F811
    assert cli.main(GOOD[:-4])                                          # 没选：不登记
    assert "琐事" in "".join(capsys.readouterr()) or models.unconfirmed(proj, project.load_state(proj))
    assert not cli.main(GOOD)
    cli.main(["roles", "set", "--coder", "main"])
    assert load_yaml(proj / "config" / "roles.yaml")["coder"] == "main"


def test_saved_default_used_by_new_projects(proj, tmp_path, monkeypatch, capsys):  # noqa: F811
    with pytest.raises(ARError, match="还没有选定"):                                  # 没选过不能存
        models._cmd_default(SimpleNamespace(clear=False, main=None, main_model=None, reviewer=None, chores=None, coder=None))
    cli.main(GOOD)
    assert cli.main(["roles", "default"]) == 0
    capsys.readouterr()
    assert cli.main(["init", str(tmp_path / "new"), "--name", "n"]) == 0
    out = capsys.readouterr().out
    assert "已按他的默认填好" in out and "gpt-a" in out and "要不要调整" in out
    new = tmp_path / "new"
    with pytest.raises(ARError, match="还没问用户要不要调整"):                          # 填好了也得用户点头
        project.set_stage("0", new)
    monkeypatch.chdir(new)
    assert cli.main(["roles", "confirm"]) == 0
    assert models.unconfirmed(new, project.load_state(new)) is None
    assert load_yaml(new / "config" / "roles.yaml")["timeouts_sec"]                     # 其他设置还在
    assert cli.main(["roles", "default", "--clear"]) == 0
    cli.main(["init", str(tmp_path / "new2"), "--name", "n"])
    assert models.unconfirmed(tmp_path / "new2", project.load_state(tmp_path / "new2"))


def test_default_set_outside_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["roles", "default", "--main", "gemini"]) != 0                       # 第一次要写全
    assert cli.main(["roles", "default", "--main", "gemini", "--main-model", "gemini-x-high", "--reviewer",
                     "name=claude,model=claude-opus-5-6,effort=medium,roles=hard+broad", "--chores", "subagent", "--coder", "collab"]) == 0
    assert models.load_default()["reviewers"][0]["effort"] == "medium"
    assert cli.main(["roles", "default", "--coder", "both"]) == 0 and models.load_default()["main_model"] == "gemini-x-high"
    assert cli.main(["roles", "default", "--main-model", "gemini-gone"]) != 0            # 型号不对不覆盖
    assert models.load_default()["main_model"] == "gemini-x-high"


def test_broken_default_falls_back_to_asking(tmp_path, capsys):
    from ar import sync
    sync.HOME.mkdir(parents=True, exist_ok=True)
    models.default_file().write_text("main: gemini\nmain_model: gemini-gone\nchores: main\ncoder: both\n"
                                     "reviewers: [{name: claude, cli: claude, model: opus, roles: [hard, broad]}]\n", encoding="utf-8")
    assert cli.main(["init", str(tmp_path / "x"), "--name", "n"]) == 0
    assert "现在用不了" in capsys.readouterr().out and models.unconfirmed(tmp_path / "x", project.load_state(tmp_path / "x"))
