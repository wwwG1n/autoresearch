"""接手半成品项目：旧文件不丢、代码不搬、旧实验核对后登记、旧任务不碰。"""
import json
import subprocess

import pytest
import yaml

from ar import adopt, cli, gate, lessons, locks, preflight, project, proposal, remote
from ar.common import ARError, load_yaml
from test_gate import PLAN, _runner


def git(p, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=p, capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


@pytest.fixture
def old(tmp_path):
    p = tmp_path / "old"
    for f, t in {"code/train.py": "print(1)\n", "code/conf.yaml": "lr: 1\n", "code/data/loader.py": "x=1\n", "my_eval/score.py": "s=1\n",
                 "results/exp1.txt": "acc: 72.9\n", "CLAUDE.md": "# 旧规则\n只用中文\n", "PLAN.md": "# 旧方案\n先做甲\n",
                 ".gitignore": "*.tmp\n", ".claude/settings.json": json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}, "hooks": {
                     "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]}})}.items():
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_text(t, encoding="utf-8")
    git(p, "init", "-q")
    git(p, "add", "-A")
    git(p, "commit", "-qm", "old")
    (p / "wip.py").write_text("没提交\n", encoding="utf-8")
    (p / "best.pt").write_bytes(b"0" * (adopt.BIG_FILE + 1))
    (p / ".env").write_text("KEY=1", encoding="utf-8")
    return p


@pytest.fixture
def proj(old, monkeypatch):
    root, warns = adopt.adopt(old, "demo", ["code"], ["my_eval"])
    assert warns == []
    monkeypatch.chdir(root)
    return root


def test_scan_changes_nothing(old):
    before = {p: p.stat().st_mtime_ns for p in old.rglob("*") if ".git" not in p.parts}
    r = adopt.scan(old)
    assert {p: p.stat().st_mtime_ns for p in old.rglob("*") if ".git" not in p.parts} == before
    assert "code" in r["code"] and "results/exp1.txt" in r["results"] and [k for k, _ in r["big"]] == ["best.pt"] and r["secrets"] == [".env"]


def test_scan_groups_heavy_data(old, monkeypatch):
    monkeypatch.setattr(adopt, "MANY_FILES", 5)
    for i in range(6):
        (old / "imgs" / "a").mkdir(parents=True, exist_ok=True)
        (old / "imgs" / "a" / f"{i}.png").write_bytes(b"x")
    assert [k for k, *_ in adopt.scan(old)["heavy"]] == ["imgs"]


def test_adopt_keeps_everything(proj):
    c = (proj / "CLAUDE.md").read_text(encoding="utf-8")
    assert c.startswith("# 旧规则\n只用中文") and "autoresearch 项目" in c and "列给用户决定" in c
    assert "先做甲" in (proj / "PLAN.md").read_text(encoding="utf-8") and gate.plan_spec(proj)
    s = json.loads((proj / ".claude/settings.json").read_text(encoding="utf-8"))
    cmds = [h["command"] for g in s["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert cmds[0] == "mine" and len(cmds) == 4 and s["permissions"]["allow"] == ["Bash(ls:*)"] and s["hooks"]["PostCompact"]
    assert preflight.check_hook(proj)[0][0] == preflight.OK                      # 锁定真的拦得住
    base = load_yaml(proj / "STATE.yaml")["adopted"]["base_commit"]
    files = git(proj, "ls-tree", "-r", "--name-only", base).split()
    assert "wip.py" in files and "STATE.yaml" not in files and "code/data/loader.py" in files
    assert not {"best.pt", ".env"} & set(git(proj, "ls-files").split()) and (proj / "best.pt").exists()


def test_blockers_stop_before_any_change(old):
    (old / "CLAUDE.md").write_bytes("旧规则".encode("gbk"))
    (old / "CLAIMS.yaml").write_text("x: 1", encoding="utf-8")
    head = git(old, "rev-parse", "HEAD")
    with pytest.raises(ARError) as e:
        adopt.adopt(old, "demo", ["code"], [])
    assert "UTF-8" in str(e.value) and "CLAIMS.yaml" in str(e.value)
    assert git(old, "rev-parse", "HEAD") == head and not (old / "STATE.yaml").exists()
    with pytest.raises(ARError, match="UTF-8"):
        project.init_project(old, "demo")


def test_inside_other_repo_and_bad_code_path(old):
    with pytest.raises(ARError, match="另一个 git 仓库里"):
        adopt.adopt(old / "code", "x", ["train.py"], [])
    (old / "code" / "sub" / ".git").mkdir(parents=True)
    for c, m in ((["."], "逐个写"), (["nope"], "没有"), (["code"], "另一个 git 仓库")):
        with pytest.raises(ARError, match=m):
            adopt.adopt(old, "x", c, [])
    assert not (old / "STATE.yaml").exists()


def test_ignored_code_is_reported(old):
    (old / ".gitignore").write_text("code/secret_model.py\n", encoding="utf-8")
    (old / "code" / "secret_model.py").write_text("x", encoding="utf-8")
    assert any("secret_model.py" in w for w in adopt.adopt(old, "demo", ["code"], [])[1])


def test_code_in_place_is_reviewed_and_shipped(proj):
    import sys
    plan = PLAN.replace("SANITY", json.dumps(f'"{sys.executable}" -c "print(1)"'.replace("\\", "/")))
    (proj / "PLAN.md").write_text(plan, encoding="utf-8")
    project.git_checkpoint(proj, "x")
    locks.add(proj, ["INNOVATION.md", "EVAL_SPEC.md"], "HC1")
    c = gate.head_commit(proj)
    project.update_state(lambda s: s.__setitem__("hc2_commit", c), proj)
    a = gate.code_fingerprint(proj)
    (proj / "code" / "train.py").write_text("print(2)\n", encoding="utf-8")
    (proj / "code" / "conf.yaml").write_text("lr: 2\n", encoding="utf-8")
    (proj / "my_eval" / "score.py").write_text("s=2\n", encoding="utf-8")
    assert gate.code_fingerprint(proj) != a
    r = gate.prerun(proj, runner=_runner())
    assert r["passed"] and r["eval_changed"] == ["my_eval/score.py"] and any("lr" in x for x in r["config"])
    import io
    import tarfile
    names = tarfile.open(fileobj=io.BytesIO(remote.code_bundle(proj)[2])).getnames()
    assert {"code/train.py", "code/data/loader.py", "my_eval/score.py"} <= set(names) and "best.pt" not in names


def exp(i=1, **k):
    return {"id": f"E00{i}", "old_name": "旧名", "line": "A", "date": "2026-12-01", "status": "verified", "verdict": "✅", "title": f"有效{i}",
            "what": "加模块", "result": "acc 从 71.2 到 72.9", "reason": "特征更好【推测：需要换数据集看】", "next": "保留",
            "evidence": ["results/exp1.txt"], "check": {"file": "results/exp1.txt", "text": "72.9"}, **k}


def put(root, exps, **k):
    (root / adopt.HISTORY).write_text(yaml.safe_dump({"context": {x: "写了" for x in adopt.CONTEXT}, "confirmed_by_user": "对",
                                                      "experiments": exps, **k}, allow_unicode=True), encoding="utf-8")


REC = {"status": "recorded", "evidence": [], "check": None, "source": "用户口述"}


def test_import_then_continue(proj):
    put(proj, [exp(1), exp(2, **REC)], running=[{"id": "E003", "server": "gpu-a", "what": "大模型", "where": "/x/log"}],
        baseline={"metric": "acc", "value": 71.2}, claims=[{"id": "C1", "text": "模块有用", "status": "supported", "evidence": ["E001", "E002"]}])
    adopt.import_history(proj)
    t = (proj / "LESSONS.md").read_text(encoding="utf-8")
    assert lessons.check(proj) == [] and "没找到原始结果" in t and len(lessons.load(proj)[0]) == 2
    assert "| E001 |" in (proj / "leaderboard.md").read_text(encoding="utf-8")
    assert "E002 没有原始结果" in load_yaml(proj / "CLAIMS.yaml")["claims"][0]["note"]
    assert load_yaml(proj / "STATE.yaml")["baseline"]["value"] == 71.2
    assert adopt.next_exp(proj) == "E004" and "E003" in adopt.reminders(proj)[0] and any("E003" in x for x in preflight.status(proj))
    for x in ("E001", "E003"):
        with pytest.raises(ARError, match="从 E004 开始"):
            proposal.new(proj, x, "A")
    assert proposal.new(proj, "E004", "A").exists() and "E002" in adopt.review_hint(proj) and "E001" not in adopt.review_hint(proj).split("\n")[1]
    # 旧任务跑完：补进去再登记一次，前面的不重复
    put(proj, [exp(1), exp(2, **REC), exp(3)])
    assert [e["id"] for e in adopt.import_history(proj)["new"]] == ["E003"]
    assert not adopt.reminders(proj) and len(lessons.load(proj)[0]) == 3 and lessons.check(proj) == []


@pytest.mark.parametrize("change,msg", [
    ({"check": {"file": "results/exp1.txt", "text": "2.9"}}, "数字对不上"), ({"check": {"file": "results/exp1.txt", "text": "73.0"}}, "数字对不上"),
    ({"evidence": ["results/none.txt"]}, "不存在"), ({"evidence": []}, "改成 recorded"), ({"status": "recorded", "source": ""}, "source"),
    ({"status": "unfinished", "source": "x"}, "只能写"), ({"reason": "就是好"}, "必须标"), ({"verdict": "🔧"}, "weak_point"), ({"id": "exp1"}, "E001"),
])
def test_one_bad_entry_writes_nothing(proj, change, msg):
    old_text = (proj / "LESSONS.md").read_bytes()
    put(proj, [exp(1), {**exp(2), **change}])
    with pytest.raises(ARError, match=msg):
        adopt.import_history(proj)
    assert (proj / "LESSONS.md").read_bytes() == old_text and not adopt.old_exps(proj)


def test_needs_context_and_user_words(proj):
    put(proj, [exp(1)], confirmed_by_user="", context={"goal": "x"})
    with pytest.raises(ARError) as e:
        adopt.import_history(proj)
    assert "confirmed_by_user" in str(e.value) and "主线" in str(e.value)


def test_cli_walk(old, monkeypatch, capsys):
    assert not cli.main(["adopt", "scan", str(old)])
    assert "ar-adopt.md" in capsys.readouterr().out
    assert cli.main(["adopt", "init", str(old), "--name", "x"]) == 2                 # 没说代码在哪
    assert not cli.main(["adopt", "init", str(old), "--name", "x", "--code", "code", "wip.py"])
    assert cli.main(["adopt", "scan", str(old)]) == 1 and "已经接入" in capsys.readouterr().out
    monkeypatch.chdir(old)
    assert not cli.main(["adopt", "code", "--eval", "my_eval"])
    assert load_yaml(old / "STATE.yaml")["code_paths"] == ["code", "wip.py", "my_eval"]
