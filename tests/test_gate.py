import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ar import gate, locks, project
from ar.common import load_yaml

PLAN = """# PLAN
```yaml
budget: {total_gpu_hours: 100}
allowed_hparams:
  lr: {min: 1.0e-5, max: 1.0e-3}
  batch_size: {choices: [16, 32]}
  dataset: {fixed: cifar10}
sanity_commands:
  - SANITY
```
"""


def _runner(verdict="APPROVED"):
    def r(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        if cmd[0] == "agy":
            return SimpleNamespace(stdout=json.dumps({"conversation_id": "c", "response": f"VERDICT: {verdict}"}),
                                   stderr="", returncode=0)
        return SimpleNamespace(stdout=json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                               "text": f"VERDICT: {verdict}"}}), stderr="", returncode=0)
    return r


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    exe = sys.executable.replace("\\", "/")
    (root / "PLAN.md").write_text(PLAN.replace("SANITY", json.dumps(f'"{exe}" -c "print(1)"')), encoding="utf-8")
    (root / "configs" / "base.yaml").write_text("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\n",
                                                encoding="utf-8")
    (root / "eval" / "m.py").write_text("x=1\n", encoding="utf-8")
    project.git_checkpoint(root, "base")
    locks.add(root, ["eval", "PLAN.md", "INNOVATION.md", "EVAL_SPEC.md"], "HC")
    project.git_checkpoint(root, "locked")
    c = gate.head_commit(root)
    project.update_state(lambda s: s.__setitem__("hc2_commit", c), root)
    return root


def test_plan_spec(proj):
    assert gate.plan_spec(proj)["allowed_hparams"]["lr"]["max"] == 1e-3


def test_config_ok(proj):
    assert gate.config_diff(proj, load_yaml(proj / "STATE.yaml")["hc2_commit"]) == []


@pytest.mark.parametrize("cfg,expect", [
    ("lr: 5.0e-3\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\n", "上限"),
    ("lr: 3.0e-4\nbatch_size: 64\ndataset: cifar10\nmodel:\n  depth: 18\n", "只能取"),
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: imagenet\nmodel:\n  depth: 18\n", "固定"),
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 50\n", "不在 PLAN 允许"),
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\n  dropout: 0.5\n", "新参数"),
])
def test_config_violations(proj, cfg, expect):
    (proj / "configs" / "base.yaml").write_text(cfg, encoding="utf-8")
    probs = gate.config_diff(proj, load_yaml(proj / "STATE.yaml")["hc2_commit"])
    assert any(expect in p for p in probs), probs


def test_new_config_file_reusing_values_ok(proj):
    (proj / "configs" / "exp2.yaml").write_text("lr: 1.0e-4\nmodel:\n  depth: 18\n", encoding="utf-8")
    assert gate.config_diff(proj, load_yaml(proj / "STATE.yaml")["hc2_commit"]) == []


def test_prerun_pass_and_binding(proj):
    r = gate.prerun(proj, runner=_runner())
    assert r["passed"], r
    assert gate.prerun_passed(proj)
    (proj / "reviews" / "note.md").write_text("x", encoding="utf-8")
    project.git_checkpoint(proj, "bookkeeping")
    assert gate.prerun_passed(proj)                      # 簿记文件变化不影响
    (proj / "src" / "new.py").write_text("y=1\n", encoding="utf-8")
    assert not gate.prerun_passed(proj)                  # 代码一改（哪怕没提交）结论作废


def test_prerun_fails_on_lock_tamper(proj):
    (proj / "eval" / "m.py").write_text("x=2\n", encoding="utf-8")
    r = gate.prerun(proj, runner=_runner())
    assert not r["passed"] and r["locks"] and r["reviews"] == []   # 确定性检查不过就不送审


def test_prerun_fails_on_sanity(proj):
    bad = f'"{sys.executable.replace(chr(92), "/")}" -c "import sys; sys.exit(3)"'
    txt = (proj / "PLAN.md").read_text(encoding="utf-8")
    import re
    txt = re.sub(r"  - .*\n```", "  - " + json.dumps(bad) + "\n```", txt)
    # PLAN 被锁定，测试里模拟人解锁后修改：直接重写锁记录
    data = locks.load_locks(proj)
    data["locked"] = [e for e in data["locked"] if e["path"] != "PLAN.md"]
    locks._save_locks(proj, data)
    (proj / "PLAN.md").write_text(txt, encoding="utf-8")
    locks.add(proj, ["PLAN.md"], "HC")
    r = gate.prerun(proj, runner=_runner())
    assert not r["passed"] and not r["sanity"][0]["ok"]


def test_prerun_reviewer_revise(proj):
    r = gate.prerun(proj, runner=_runner("REVISE"))
    assert not r["passed"]
    assert {x["role"] for x in r["reviews"]} == {"hard", "broad"}


def test_record_hc2_requires_tty(proj):
    from ar.common import ARError
    with pytest.raises(ARError):
        gate.record_hc2(proj)


@pytest.mark.parametrize("path,ok", [("INNOVATION.md", False), ("EVAL_SPEC.md", False), ("PLAN.md", True), ("eval", True)])
def test_only_mainline_and_goal_must_be_locked(proj, path, ok):
    data = locks.load_locks(proj)
    data["locked"] = [e for e in data["locked"] if e["path"] != path]
    locks._save_locks(proj, data)
    r = gate.prerun(proj, runner=_runner())
    assert r["passed"] is ok and any(f"{path} 没有锁定" in x for x in r["locks"]) is not ok


def test_eval_change_allowed_but_recorded(proj):
    data = locks.load_locks(proj)
    data["locked"] = [e for e in data["locked"] if e["path"] != "eval"]
    locks._save_locks(proj, data)
    (proj / "eval" / "m.py").write_text("x=2\n", encoding="utf-8")
    seen = []

    def run(cmd, stdin, *a):
        seen.append(stdin or "")
        return _runner()(cmd, stdin, *a)
    r = gate.prerun(proj, runner=run)
    assert r["passed"] and r["eval_changed"] == ["eval/m.py"] and any("评测代码或数据划分" in s for s in seen)
    assert project.load_state(proj)["eval_changed"] == ["eval/m.py"]


def test_hc2_missing_only_blocks_by_day(proj):
    project.update_state(lambda s: s.update(hc2_commit=None), proj)
    r = gate.prerun(proj, runner=_runner())
    assert not r["passed"] and any("批准方案" in x for x in r["unreviewed"])
    project.update_state(lambda s: s.update(mode="sleep"), proj)
    assert gate.prerun(proj, runner=_runner())["passed"]


def test_prerun_main_decides_after_three_rounds(proj):
    from ar.common import ARError
    for _ in range(3):
        with pytest.raises(ARError, match="满 3 轮"):
            gate.prerun(proj, runner=_runner(), decide="审查员要求加消融，按规则不做")
        assert not gate.prerun(proj, runner=_runner("REVISE"))["passed"]
    r = gate.prerun(proj, runner=_runner("REVISE"), decide="审查员要求加消融，按规则不做")
    assert r["passed"] and gate.prerun_passed(proj)
    assert "主力决定放行" in (proj / "NIGHT_DECISIONS.md").read_text(encoding="utf-8")
    for v in ("REVISE", "REVISE", "BLOCKED"):
        gate.prerun(proj, runner=_runner(v))
    with pytest.raises(ARError, match="作弊"):
        gate.prerun(proj, runner=_runner(), decide="我认为没有问题，继续跑")


def test_later_rejection_revokes(proj):
    assert gate.prerun(proj, runner=_runner())["passed"] and gate.prerun_passed(proj)
    assert not gate.prerun(proj, runner=_runner("REVISE"))["passed"]
    assert not gate.prerun_passed(proj)


def test_new_hc2_baseline_voids(proj):
    gate.prerun(proj, runner=_runner())
    project.update_state(lambda s: s.__setitem__("hc2_commit", "other"), proj)
    assert not gate.prerun_passed(proj)


def test_missing_role_refused(proj):
    from ar.common import ARError, save_yaml
    roles = load_yaml(proj / "config" / "roles.yaml")
    roles["reviewers"] = [r for r in roles["reviewers"] if "hard" in r["roles"] and "broad" not in r["roles"]]
    save_yaml(proj / "config" / "roles.yaml", roles)
    with pytest.raises(ARError, match="broad"):
        gate.prerun(proj, runner=_runner())


def test_fingerprint_covers_ignored_tracked(proj):
    (proj / "src" / "train.py").write_text("a=1\n", encoding="utf-8")
    project.git_checkpoint(proj, "x")
    (proj / ".gitignore").write_text((proj / ".gitignore").read_text(encoding="utf-8") + "\nsrc/train.py\n", encoding="utf-8")
    a = gate.code_fingerprint(proj)
    (proj / "src" / "train.py").write_text("a=2\n", encoding="utf-8")
    assert gate.code_fingerprint(proj) != a


@pytest.mark.parametrize("cfg,expect", [
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\n", "删掉了"),
    ("lr: .nan\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\n", "有限数值"),
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\nmodel.depth: 50\n", "出现了两次"),
    ("lr: 3.0e-4\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\nsched:\n  lr: 1.0e-4\n", "新参数 sched.lr"),
])
def test_config_violations_round2(proj, cfg, expect):
    (proj / "configs" / "base.yaml").write_text(cfg, encoding="utf-8")
    r = gate.prerun(proj, runner=_runner())                  # 只记录，不拦
    if expect == "出现了两次":                               # 写法有歧义，读不准 → 照样拦
        assert not r["passed"] and any(expect in p for p in r["unreviewed"])
        return
    assert r["passed"] and any(expect in p for p in r["config"]), r["config"]


def test_broken_config_still_blocks(proj):
    (proj / "configs" / "base.yaml").write_text("lr: [1\n", encoding="utf-8")
    assert not gate.prerun(proj, runner=_runner())["passed"]


def test_new_key_cannot_borrow_from_other_config(proj):
    (proj / "configs" / "基线.yaml").write_text("aug: strong\n", encoding="utf-8")
    project.git_checkpoint(proj, "x")
    c = gate.head_commit(proj)
    assert gate.config_diff(proj, c) == []                # 中文文件名也在基线里
    b = proj / "configs" / "base.yaml"
    b.write_text(b.read_text(encoding="utf-8") + "aug: strong\n", encoding="utf-8")
    assert any("新参数 aug" in p for p in gate.config_diff(proj, c))


def test_bool_is_not_number():
    assert gate._canon([1, True]) != gate._canon([1, 1]) and gate._canon(1) == gate._canon(1.0)
    assert gate._in_range({"fixed": 1}, True)


def test_sanity_must_be_list(proj, monkeypatch):
    monkeypatch.setattr(gate, "plan_spec", lambda r: {"sanity_commands": {"echo x": "python y"}})
    assert "必须是列表" in gate.run_sanity(proj)[0]["detail"]


# ---------- 查偏离只在第一次和核心方法变了时做 ----------
def _core(proj, paths="[src/core.py]"):
    for f in ("core.py", "util.py"):
        (proj / "src" / f).write_text("a = 1\n", encoding="utf-8")
    data = locks.load_locks(proj)
    data["locked"] = [e for e in data["locked"] if e["path"] != "PLAN.md"]
    locks._save_locks(proj, data)
    p = proj / "PLAN.md"
    p.write_text(p.read_text(encoding="utf-8").replace("sanity_commands:", f"core_paths: {paths}\nsanity_commands:"), encoding="utf-8")


def _roles(r):
    return [x["role"] for x in r["reviews"]]


def test_drift_review_only_when_core_changes(proj):
    _core(proj)
    assert set(_roles(gate.prerun(proj, runner=_runner()))) == {"hard", "broad"}
    (proj / "src" / "util.py").write_text("a = 2\n", encoding="utf-8")
    r = gate.prerun(proj, runner=_runner())
    assert r["passed"] and set(_roles(r)) == {"hard"} and r["broad_skipped"] and gate.prerun_passed(proj)
    (proj / "src" / "core.py").write_text("a = 2\n", encoding="utf-8")
    (proj / "data_splits" / "s.txt").write_text("1\n", encoding="utf-8")
    assert "broad" in _roles(gate.prerun(proj, runner=_runner()))
    text = max((proj / "reviews").glob("prerun_*_broad/*_prompt.md"), key=lambda p: p.stat().st_mtime).read_text(encoding="utf-8")
    assert "自上次查偏离" in text and "data_splits/s.txt" in text        # 评测改过的提醒没丢
    project.update_state(lambda s: s.__setitem__("hc2_commit", gate.head_commit(proj)), proj)        # 重新批准了方案
    assert "broad" in _roles(gate.prerun(proj, runner=_runner()))


def test_drift_review_repeats_until_passed(proj):
    _core(proj)
    gate.prerun(proj, runner=_runner("REVISE"))
    assert "broad" in _roles(gate.prerun(proj, runner=_runner()))


@pytest.mark.parametrize("paths", ["[]", "[src/没有这个.py]", "[src/core.py, src/没有这个.py]"])
def test_no_valid_core_paths_reviews_every_time(proj, paths):
    _core(proj, paths)
    for _ in range(2):
        r = gate.prerun(proj, runner=_runner())
        assert "broad" in _roles(r) and "core_paths" in r["core_hint"]


def test_drift_review_not_counted_when_reviewer_absent(proj):
    _core(proj)

    def gone(cmd, stdin, timeout, cwd):
        raise FileNotFoundError(cmd[0])
    assert gate.prerun(proj, runner=gone)["no_external_review"]
    assert not project.load_state(proj).get("core_reviewed")
    assert "broad" in _roles(gate.prerun(proj, runner=_runner()))


# ---------- 只有会影响分数、可能泄题的改动才审 ----------
def _light(proj, paths="[src/core.py]"):
    _core(proj)
    p = proj / "PLAN.md"
    p.write_text(p.read_text(encoding="utf-8").replace("sanity_commands:", f"review_paths: {paths}\nsanity_commands:"), encoding="utf-8")
    assert _roles(gate.prerun(proj, runner=_runner()))


def test_unrelated_change_needs_no_reviewer(proj):
    _light(proj)
    (proj / "src" / "util.py").write_text("gpus = [0, 1, 2]\n", encoding="utf-8")
    assert not gate.prerun_passed(proj)
    r = gate.prerun(proj, runner=_runner("REVISE"))
    assert r["passed"] and r["light"] and r["reviews"] == [] and r["sanity"] and gate.prerun_passed(proj)
    seen = []
    (proj / "src" / "core.py").write_text("a = 3\n", encoding="utf-8")
    r = gate.prerun(proj, runner=lambda cmd, stdin, *a: seen.append(stdin or "") or _runner()(cmd, stdin, *a))
    assert r["passed"] and r["why"] == ["改了 src/core.py"] and r["reviews"]
    first = project.load_state(proj)["history"]
    assert first is not None and any("重点看自上次审过的提交" in x for x in seen)


@pytest.mark.parametrize("change,why", [
    (lambda p: (p / "eval" / "new.py").write_text("x", encoding="utf-8"), "改了 eval/new.py"),
    (lambda p: (p / "data_splits" / "s.txt").write_text("1", encoding="utf-8"), "data_splits/s.txt"),
    (lambda p: (p / "src" / "core.py").unlink(), "没写 review_paths"),
    (lambda p: (p / "configs" / "base.yaml").write_text("lr: 9.0\nbatch_size: 32\ndataset: cifar10\nmodel:\n  depth: 18\n", encoding="utf-8"), "配置超出"),
    (lambda p: (p / "PLAN.md").write_text((p / "PLAN.md").read_text(encoding="utf-8").replace("review_paths: [src/core.py]", "review_paths: [src/util.py]"), encoding="utf-8"), "review_paths 改了"),
])
def test_risky_changes_still_reviewed(proj, change, why):
    _light(proj)
    data = locks.load_locks(proj)
    data["locked"] = [e for e in data["locked"] if e["path"] != "eval"]
    locks._save_locks(proj, data)
    change(proj)
    r = gate.prerun(proj, runner=_runner())
    assert r["reviews"] and why in "；".join(r["why"])


def test_allowed_config_change_not_reviewed_and_new_plan_is(proj):
    _light(proj)
    (proj / "configs" / "base.yaml").write_text("lr: 1.0e-4\nbatch_size: 16\ndataset: cifar10\nmodel:\n  depth: 18\n", encoding="utf-8")
    assert gate.prerun(proj, runner=_runner())["light"]
    project.update_state(lambda s: s.__setitem__("hc2_commit", gate.head_commit(proj)), proj)
    assert gate.prerun(proj, runner=_runner())["reviews"]


def test_plan_prose_does_not_void(proj):
    from ar import remote
    _light(proj)
    code = remote.code_bundle(proj)[:2]
    p = proj / "PLAN.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n补一句说明\n", encoding="utf-8")
    assert gate.prerun_passed(proj) and remote.code_bundle(proj)[:2] == code        # 同一版代码，不会变成两份
    p.write_text(p.read_text(encoding="utf-8").replace("max: 1.0e-3", "max: 1.0e-2"), encoding="utf-8")
    assert not gate.prerun_passed(proj)


def test_waive_only_by_user_words(proj):
    from ar import session
    from ar.common import ARError
    _light(proj)
    (proj / "src" / "core.py").write_text("a = 9\n", encoding="utf-8")
    for said in ("继续", "为什么不用审？", "不要跳过审查", "先审一下"):
        session.on_user_prompt(proj, {"prompt": said, "session_id": "s1"})
        with pytest.raises(ARError, match="不用审"):
            gate.prerun(proj, runner=_runner(), waive="不用审")
    session.on_user_prompt(proj, {"prompt": "这根本没必要审查啊，直接上", "session_id": "s1"})
    r = gate.prerun(proj, runner=_runner("REVISE"), waive="这根本没必要审查啊，直接上")
    assert r["passed"] and r["waived"] and r["reviews"] == [] and gate.prerun_passed(proj)
    with pytest.raises(ARError):                             # 一句话只管一次
        gate.prerun(proj, runner=_runner(), waive="再来一次")
    st = project.load_state(proj)
    assert st["last_reviewed_commit"] != st["last_prerun_commit"] and st["history"][-1]["prerun_waived"]
    (proj / "src" / "core.py").write_text("a = 10\n", encoding="utf-8")
    gate.prerun(proj, runner=_runner("BLOCKED"))
    session.on_user_prompt(proj, {"prompt": "不用审", "session_id": "s1"})
    with pytest.raises(ARError, match="作弊"):
        gate.prerun(proj, runner=_runner(), waive="不用审")
