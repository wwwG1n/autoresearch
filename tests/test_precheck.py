import json
import types

import pytest

from ar import gate, locks, precheck, preflight, project, quota
from ar.common import ARError
from tests_fake import Fake

TWO = ["INNOVATION.md", "EVAL_SPEC.md"]


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    return root


def _mine(root, n, verdict="APPROVED", files=precheck.FILES):
    p = root / "reviews" / f"mine_{n}.md"
    p.write_text("\n".join(f"{f}：第 {n} 轮从头逐节读过，核对了数据集、指标、划分和命令，写明了看到的情况。" for f in files) + "\n" + "补充说明" * 10 +
                 f"\nVERDICT: {verdict}\n", encoding="utf-8")
    return p


def _think(root, n, files=precheck.FILES, runner=None):
    p = root / "reviews" / f"think_{n}.md"
    p.write_text("\n".join(f"{f}：第 {n} 次反思。放开：损失函数的具体形式 ｜ 可能找到更好的 ｜ 最坏分数变差。" for f in files) + "\n继续锁：数据划分", encoding="utf-8")
    return precheck.reflect(root, p, runner=runner or Fake("放开：模块怎么搭"))


def _run(root, n, reply="APPROVED", mine="APPROVED", files=precheck.FILES, think=True):
    r = precheck.run(root, files, _mine(root, n, mine, files), runner=Fake(f"看过了\nVERDICT: {reply}"))
    if think and precheck._unreflected(precheck._rounds(root)):
        _think(root, n, files)
    return r


def test_two_rounds_then_lock(proj, capsys):
    a = types.SimpleNamespace(action="add", paths=TWO, reason="")
    with pytest.raises(ARError, match="还没有各自独立检查"):
        locks._cmd_lock(a)
    f = Fake()
    precheck.run(proj, TWO, _mine(proj, 1, files=TWO), runner=f)
    assert len(f.calls) == 2 and not any("resume" in str(c[0]) for c in f.calls)     # 两个协作 agent，都是全新对话
    sent = "".join(p.read_text(encoding="utf-8") for p in (proj / "reviews" / "precheck").glob("*_prompt.md"))
    assert "从头逐节读过" not in sent                                                  # 主力的结果不发给它们
    with pytest.raises(ARError, match="还没反思"):
        precheck.run(proj, TWO, _mine(proj, 2, files=TWO), runner=Fake())
    _think(proj, 1, TWO)
    with pytest.raises(ARError, match="要 2 轮"):
        locks._cmd_lock(a)
    _run(proj, 2, files=TWO)
    locks._cmd_lock(a)
    assert set(TWO) <= set(locks.locked_paths(proj))
    assert "PLAN.md" in precheck.pending(proj, precheck.FILES)                         # 方案还得三份一起查


def test_problem_or_edit_needs_another_round(proj):
    _run(proj, 1, mine="REVISE")
    _run(proj, 2, reply="REVISE")
    assert "还有问题" in precheck.pending(proj, precheck.FILES)
    _run(proj, 3)
    assert precheck.pending(proj, precheck.FILES) is None
    (proj / "PLAN.md").write_text("改了", encoding="utf-8")
    assert "又改过 PLAN.md" in precheck.pending(proj, precheck.FILES)


def test_three_rounds_unresolved_goes_to_user(proj):
    for n in (1, 2, 3):
        _run(proj, n, reply="REVISE")
    assert precheck.pending(proj, precheck.FILES) is None
    assert any("由他判断" in x for x in precheck.notes(proj))
    assert any("由他判断" in x for x in preflight.status(proj))
    assert _run(proj, 4)["n"] == 1                                                     # 再查就重新开始数


def test_mine_must_be_own_and_new(proj):
    p = proj / "reviews" / "short.md"
    p.write_text("没问题\nVERDICT: APPROVED", encoding="utf-8")
    with pytest.raises(ARError, match="先自己独立查"):
        precheck.run(proj, precheck.FILES, p, runner=Fake())
    with pytest.raises(ARError, match="还没写到：PLAN.md"):
        precheck.run(proj, precheck.FILES, _mine(proj, 1, files=TWO), runner=Fake())
    _run(proj, 1)
    with pytest.raises(ARError, match="上一轮用过"):
        _run(proj, 1)


def test_no_verdict_does_not_count_and_missing_is_told(proj):
    with pytest.raises(ARError, match="这一轮不算"):
        precheck.run(proj, precheck.FILES, _mine(proj, 1), runner=Fake("看起来不错"))
    assert precheck._rounds(proj) == []

    def down(cmd, stdin, timeout, cwd):
        return types.SimpleNamespace(stdout="", stderr="rate limit", returncode=1)
    for n in (1, 2):
        precheck.run(proj, precheck.FILES, _mine(proj, n), runner=down)
        _think(proj, n, runner=down)
    assert precheck.pending(proj, precheck.FILES) is None
    assert any("没查成" in x and "codex" in x for x in precheck.notes(proj))


def test_human_can_skip_and_relock(proj, monkeypatch):
    tty = types.SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(precheck, "sys", types.SimpleNamespace(stdin=tty, stdout=tty))
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    with pytest.raises(ARError, match="已取消"):
        precheck.require(proj, TWO, "锁定")
    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    precheck.require(proj, TWO, "锁定")
    monkeypatch.undo()
    monkeypatch.setattr(locks, "load_locks", lambda root: {"unlock_log": [{"path": "INNOVATION.md"}]})
    precheck.require(proj, ["INNOVATION.md"], "锁定")                                   # 用户解锁过：是他自己要改的


def test_approve_plan_asks_precheck(proj, monkeypatch):
    seen = []
    monkeypatch.setattr("sys.stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("sys.stdout", types.SimpleNamespace(isatty=lambda: True, write=lambda s: None, flush=lambda: None))
    monkeypatch.setattr("builtins.input", lambda q: seen.append(q) or "no")
    locks.add(proj, TWO, "")
    with pytest.raises(ARError, match="已取消"):
        gate.record_hc2(proj)
    assert "还没有各自独立检查" in seen[0]


def _usage(*limits):
    return "\n".join(["不是 json", json.dumps({"type": "system"}), json.dumps({"type": "assistant", "usage_report": {"rate_limits": {"limits": [
        {"kind": k, "percent": p, "resets_at": "2026-12-29T08:00:00Z", "scope": {"model": {"display_name": m}} if m else None} for k, p, m in limits]}}})])


def test_parse_claude_usage():
    out = _usage(("session", 12, None), ("weekly_all", 40, None), ("weekly_scoped", 97, "Fable"))
    assert quota.parse_claude(out) == {"5h": {"used": 12.0, "reset": quota._ts("2026-12-29T08:00:00Z")},
                                       "week": {"used": 40.0, "reset": quota._ts("2026-12-29T08:00:00Z")}}
    assert quota.parse_claude(out, ["claude-fable-5-2"])["week"]["used"] == 97.0
    assert quota.parse_claude(json.dumps({"type": "assistant", "usage_report": {"rate_limits": None}})) is None


def test_claude_quota_read_automatically(proj, monkeypatch):
    n = []
    monkeypatch.setattr(quota, "read_claude", lambda models: n.append(1))
    quota.snapshot(proj)
    quota.snapshot(proj)
    assert len(n) == 1                                                                 # 没读到，15 分钟内不重复试
    (proj / quota.TRY).unlink()
    monkeypatch.setattr(quota, "read_claude", lambda models: {"5h": {"used": 96.0, "reset": None}})
    assert quota.is_out(quota.snapshot(proj), "claude")


def test_early_work_is_pointed_out(proj, capsys):
    p = proj / "PLAN.md"
    assert precheck.early(proj) == []                                                  # 模板自己的字不算
    old = p.read_text(encoding="utf-8")
    p.write_text(old.replace("## 以后再做", "- 微调现成模型，和现成的基线分数比\n- 公平对照：老模型多练一样的步数，免得审稿人质疑\n\n## 以后再做", 1), encoding="utf-8")
    assert [x[:6] for x in precheck.early(proj)] == ["- 公平对照"]
    f = Fake()
    precheck.run(proj, precheck.FILES, _mine(proj, 1), runner=f)
    sent = "".join(x.read_text(encoding="utf-8") for x in (proj / "reviews" / "precheck").glob("*_prompt.md"))
    assert "该留还是该挪" in sent and "老模型多练一样的步数" in sent and "多余的" in sent
    precheck._cmd(types.SimpleNamespace(action="status", files=[], mine=None))
    assert "像是收尾活" in capsys.readouterr().out
    p.write_text(old.replace("## 方案线", "- 公平对照：等主线赢了基线再做\n\n## 方案线", 1), encoding="utf-8")
    assert precheck.early(proj) == []                                                  # 已经写在「以后再做」里


def test_reflect_after_each_round(proj):
    with pytest.raises(ARError, match="没有要反思的"):
        _think(proj, 0)
    _run(proj, 1, think=False)
    bad = proj / "reviews" / "bad.md"
    bad.write_text("、".join(precheck.FILES) + "都看过了，觉得没什么要改的。" * 10, encoding="utf-8")
    with pytest.raises(ARError, match="继续锁"):
        precheck.reflect(proj, bad, runner=Fake())
    f = Fake("放开：模块怎么搭")
    got = _think(proj, 1, runner=f)
    assert got["n"] == 1 and "放开：模块" in got["said"]["codex"]
    assert len(f.calls) == 2 and any("x-1" in c[0] for c in f.calls) and any("g-1" in c[0] for c in f.calls)                                  # 接着它刚才检查的那段对话
    sent = "".join(p.read_text(encoding="utf-8") for p in (proj / "reviews" / "precheck_reflect").glob("*_prompt.md"))
    assert "自由探索" in sent and "第 1 次反思" not in sent                                  # 主力的反思不发给它们
    _run(proj, 2, think=False)
    assert "第 2 轮查完还没反思" in precheck.pending(proj, precheck.FILES)
    with pytest.raises(ARError, match="上一轮用过"):
        precheck.reflect(proj, proj / "reviews" / "think_1.md", runner=Fake())

    def down(cmd, stdin, timeout, cwd):
        return types.SimpleNamespace(stdout="", stderr="rate limit", returncode=1)
    _think(proj, 2, runner=down)                                                         # 协作 agent 没额度：不卡住，但要说明
    assert precheck.pending(proj, precheck.FILES) is None
    assert any("反思" in x for x in precheck.notes(proj)) and any("没查成" in x for x in precheck.notes(proj))


def test_old_records_need_no_reflection(proj):
    _run(proj, 1, think=False)
    _run_old = lambda st: [r.pop("reflect") for r in st["precheck"]]
    project.update_state(_run_old, proj)
    _run(proj, 2)
    assert precheck.pending(proj, precheck.FILES) is None
