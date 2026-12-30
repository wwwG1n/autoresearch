import subprocess
from types import SimpleNamespace

import pytest
import yaml

from ar import lessons, project, proposal
from ar.common import ARError, load_yaml

GOOD_ENTRY = """
### [❌] L-001  学习率 1e-3 发散
- 实验：E001，2026-12-10，方案线 A
- 目的：看大学习率能不能更快收敛
- 在哪个实验的基础上：无
- 改了什么：lr 从 3e-4 提到 1e-3
- 结果：loss 在 2k 步后 NaN（基线 71.0，噪声带 ±0.4）
- 能证明什么：这个设置下 1e-3 太大
- 还不能证明什么：换模型后是否也这样
- 原因：梯度爆炸【推测：需要做 E002 梯度裁剪对照验证】
- 下次怎么用 / 怎么避开：lr 不超过 5e-4
- 证据：runs/r1/metrics.json，proposals/E001.md
"""

GOOD_ENTRY2 = GOOD_ENTRY.replace("L-001", "L-002").replace("E001", "E003").replace("E002", "E004")


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    (root / "CLAIMS.yaml").write_text(yaml.safe_dump({"claims": [{"id": "C1", "text": "x", "status": "planned"}]}),
                                      encoding="utf-8")
    return root


def fill(root, exp="E001", line="A", gpu=0.5, seeds=1, seed_rule=None, status="draft", **meta):
    p = proposal.new(root, exp, line)
    text = p.read_text(encoding="utf-8")
    body = {
        1: "验证 C1", 2: "x 能提升 y", 3: "提升 1 个点，把握：中", 4: "涨了就推进，不涨就排查数据",
        5: "预期提升超过噪声带", 6: "- 方案甲\n- 方案乙", 7: "无更便宜的", 8: "0.5 GPU 小时",
        9: "用了 A 档并行", 10: "现有结果推不出",
    }
    for n, v in body.items():
        text = text.replace(f"## {n}. {proposal.SECTIONS[n]}\n", f"## {n}. {proposal.SECTIONS[n]}\n{v}\n", 1)
    p.write_text(text, encoding="utf-8")
    proposal._set_meta(p, {"gpu_hours": gpu, "steps": 1000, "vram_gb": 8, "disk_gb": 2, "seeds": seeds,
                           "seed_rule": seed_rule, "status": status, "kind": "mechanism", "based_on": "无", "primary": ["acc 比基线高 1 个点"],
                           "guard": "总体准确率不低于基线", **meta})
    if status in {"approved", "running"}:
        proposal._record_approval(root, p, "review", proposal.digest(p))
    return p


def entry(root, lid, exp):
    f = root / "LESSONS.md"
    f.write_text(f.read_text(encoding="utf-8") + GOOD_ENTRY.replace("L-001", lid).replace("E002", "E999").replace("E001", exp),
                 encoding="utf-8")


def finish(root, p, lid, outcome="failed", **kw):
    p.write_text(p.read_text(encoding="utf-8") + "\n结果\n", encoding="utf-8")
    proposal._set_meta(p, {"result": {"lesson_ids": [lid], "outcome": outcome, "hope_main": "中", "hope_collab": "中", **kw}})


# ---------- 立项单 ----------
def test_check_ok(proj):
    assert proposal.check(proj, fill(proj)) == []


def test_check_missing_sections(proj):
    p = proposal.new(proj, "E001", "A")
    probs = proposal.check(proj, p)
    assert any("第 4 节" in x for x in probs) and any("gpu_hours" in x for x in probs)


@pytest.mark.parametrize("kw,expect", [
    ({"seeds": 3}, "seed_rule"),
    ({"seeds": True}, "seeds 必须"),
    ({"gpu": float("nan")}, "gpu_hours"),
])
def test_seed_rules(proj, kw, expect):
    assert any(expect in x for x in proposal.check(proj, fill(proj, **kw)))


def test_claim_must_exist(proj):
    p = fill(proj)
    p.write_text(p.read_text(encoding="utf-8").replace("验证 C1", "验证 C9"), encoding="utf-8")
    assert any("C9" in x for x in proposal.check(proj, p))


def test_one_candidate_rejected(proj):
    p = fill(proj)
    p.write_text(p.read_text(encoding="utf-8").replace("- 方案甲\n- 方案乙", "只有一个"), encoding="utf-8")
    assert any("第 6 节" in x for x in proposal.check(proj, p))


def test_tiers():
    assert [proposal.tier({"gpu_hours": h}) for h in (0.5, 5, 500)] == ["small", "medium", "medium"]     # 没有预算档


@pytest.mark.parametrize("meta,msg", [
    ({"kind": "ablation"}, "没要求就不跑"), ({"kind": "sensitivity"}, "没要求就不跑"), ({"kind": "multiseed"}, "没要求就不跑"),
    ({"kind": "tuning"}, "tuning_reason"), ({"kind": None}, "kind"), ({"primary": ["a", "b", "c"]}, "1～2 个主判据"),
    ({"primary": []}, "1～2 个主判据"), ({"guard": ["a", "b"]}, "1 条底线"), ({"seeds": 2, "seed_rule": "B2"}, "B1/B3/USER"),
    ({"seeds": 2, "seed_rule": "B3"}, "seed_reason"), ({"seeds": 2, "seed_rule": "USER"}, "原话"),
])
def test_low_value_or_harsh_refused(proj, meta, msg):
    p = fill(proj, **meta)
    assert any(msg in x for x in proposal.check(proj, p)), proposal.check(proj, p)
    with pytest.raises(ARError, match="字段检查"):
        proposal.review(proj, p, runner=_runner({}))


def test_low_value_ok_when_user_asked(proj):
    assert any("公平对照" in x and "不跑" in x for x in proposal.check(proj, fill(proj, "E003", kind="control")))
    assert proposal.check(proj, fill(proj, kind="ablation", user_request="补一下去掉模块 A 的消融")) == []
    assert proposal.check(proj, fill(proj, "E002", seeds=2, seed_rule="B3", seed_reason="涨幅只有 0.2，决定要不要换方向")) == []


def test_noise_band_run_not_at_night(proj):
    p = fill(proj, seeds=3, seed_rule="B1", seed_reason="只高 0.3，分不清是不是运气")
    assert proposal.check(proj, p) == []
    project.update_state(lambda s: s.update(mode="sleep"), proj)
    assert any("不在夜里" in x for x in proposal.check(proj, p))


def test_old_approved_proposal_still_runs(proj):
    """升级前批准的立项单没有新字段，照常入队。"""
    p = fill(proj, status="approved", kind=None, primary=None, guard=None)
    assert proposal.can_enqueue(proj, p) == []


def _runner(verdicts):
    def r(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        import json
        v = verdicts[cmd[0]]
        if cmd[0] == "agy":
            return SimpleNamespace(stdout=json.dumps({"conversation_id": "c", "response": f"VERDICT: {v}"}), stderr="", returncode=0)
        return SimpleNamespace(stdout=json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"VERDICT: {v}"}}),
                               stderr="", returncode=0)
    return r


def test_review_small_uses_hard_only(proj):
    p = fill(proj, gpu=0.5)
    calls = []
    base = _runner({"codex": "APPROVED", "agy": "APPROVED"})

    def r(cmd, *a):
        calls.append(cmd[0])
        return base(cmd, *a)
    st, res = proposal.review(proj, p, runner=r)
    assert st == "approved" and [x.reviewer for x in res] == ["codex"]


def test_review_medium_revise(proj):
    p = fill(proj, gpu=5)
    st, res = proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "REVISE"}))
    assert st == "revise" and len(res) == 2



def test_running_proposal_can_be_rereviewed(proj):
    p = fill(proj, gpu=0.5, status="running")              # 跑失败后按巡查建议改了 vram_gb
    proposal._set_meta(p, {"vram_gb": 12})
    st, _ = proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
    assert st == "approved" and proposal.approval(proj, p)

def test_big_experiment_needs_no_human(proj):
    p = fill(proj, gpu=3000)
    assert proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))[0] == "approved"
    assert proposal.can_enqueue(proj, p) == []


def test_batch_review_one_call_each(proj):
    a, b = fill(proj, "E001", gpu=5), fill(proj, "E002", gpu=5)
    calls = []

    def r(cmd, stdin, *_):
        if cmd[-1] != "--version":
            calls.append(cmd[0])
        return _runner({"codex": "x\nE001: APPROVED\n- **E002**：REVISE\nVERDICT: REVISE", "agy": "APPROVED"})(cmd, stdin, *_)
    out = proposal.review_many(proj, [a, b], runner=r)
    assert out["states"] == {"E001.md": "approved", "E002.md": "revise"} and sorted(calls) == ["agy", "codex"]
    assert project.load_state(proj)["review_rounds"] == {"E002.md": {"n": 1, "blocked": False}}


def test_three_rounds_then_main_decides(proj):
    p = fill(proj)
    for i in range(3):
        with pytest.raises(ARError, match="满 3 轮"):
            proposal.decide(proj, p, "审查员要求补消融，按规则不做")
        proposal.review(proj, p, runner=_runner({"codex": "REVISE"}))
    with pytest.raises(ARError, match="理由"):
        proposal.decide(proj, p, "不")
    proposal.decide(proj, p, "审查员要求补消融，按规则不做")
    assert proposal.can_enqueue(proj, p) == [] and "补消融" in (proj / "NIGHT_DECISIONS.md").read_text(encoding="utf-8")


def test_blocked_cannot_be_overridden(proj):
    p = fill(proj)
    for v in ("REVISE", "REVISE", "REVISE", "BLOCKED"):
        proposal.review(proj, p, runner=_runner({"codex": v}))
    with pytest.raises(ARError, match="作弊"):
        proposal.decide(proj, p, "我认为没有问题，继续跑")


# ---------- 经验库放行 ----------
def test_enqueue_blocked_until_lessons_written(proj):
    p1 = fill(proj, "E001", status="approved")
    assert proposal.can_enqueue(proj, p1) == []
    proposal._set_meta(p1, {"status": "done"})                 # 跑完但没记经验
    p2 = fill(proj, "E002", status="approved")
    probs = proposal.can_enqueue(proj, p2)
    assert any("lesson_ids" in x for x in probs) and any("结果回填" in x for x in probs)
    # 记上经验
    (proj / "LESSONS.md").write_text((proj / "LESSONS.md").read_text(encoding="utf-8") + GOOD_ENTRY, encoding="utf-8")
    p1.write_text(p1.read_text(encoding="utf-8") + "\n实际 NaN，预测落空\n", encoding="utf-8")
    proposal._set_meta(p1, {"result": {"lesson_ids": ["L-001"], "outcome": "failed", "hope_main": "高", "hope_collab": "未知"}})
    assert proposal.can_enqueue(proj, p2) == []
    # 其他方案线不受影响
    assert proposal.unclosed_lessons(proj, "B") == []


def test_low_hope_asks_for_review_but_never_blocks(proj):
    import datetime as dt
    for i in range(6):                                            # 连着没进展也不靠次数触发
        p = fill(proj, f"E1{i}", status="running")
        entry(proj, f"L-10{i}", f"E1{i}")
        finish(proj, p, f"L-10{i}")
        assert not any("复盘" in a for a in proposal.close(proj, p, "done", today=dt.date(2026, 12, 10)))
    p = fill(proj, "E019", status="running")
    entry(proj, "L-119", "E019")
    finish(proj, p, "L-119", hope_collab="低")
    assert any("各自独立找原因" in a for a in proposal.close(proj, p, "done"))
    nxt = fill(proj, "E020", status="approved")
    assert proposal.can_enqueue(proj, nxt) == []
    with pytest.raises(ARError):
        proposal.reviewed(proj, "A", "diagnosis/none.md")
    (proj / "diagnosis" / "r.md").write_text("复盘" * 60, encoding="utf-8")
    proposal.reviewed(proj, "A", "diagnosis/r.md")
    assert not load_yaml(proj / "STATE.yaml")["lines"]["A"]["review_required"]


def test_promising_needs_weak_point(proj):
    p = fill(proj, status="running")
    entry(proj, "L-001", "E001")
    finish(proj, p, "L-001", "promising")
    with pytest.raises(ARError, match="weak_point"):
        proposal.close(proj, p, "done")
    finish(proj, p, "L-001", "promising", weak_point="小类召回掉 2 个点，下一轮给小类单独阈值")
    proposal.close(proj, p, "done")


def test_night_unclosed_lessons_do_not_block(proj):
    proposal._set_meta(fill(proj, "E001", status="approved"), {"status": "done"})
    p2 = fill(proj, "E002", status="approved")
    assert proposal.can_enqueue(proj, p2)
    project.update_state(lambda s: s.update(mode="sleep"), proj)
    assert proposal.can_enqueue(proj, p2) == []


def test_close_twice_refused(proj):
    p = fill(proj, "E001", status="running")
    entry(proj, "L-001", "E001")
    finish(proj, p, "L-001")
    proposal.close(proj, p, "done")
    with pytest.raises(ARError, match="已经收尾"):
        proposal.close(proj, p, "done")
    assert load_yaml(proj / "STATE.yaml")["lines"]["A"]["no_progress_streak"] == 1


def test_lesson_must_belong_to_experiment(proj):
    entry(proj, "L-001", "E001")
    p = fill(proj, "E002", status="running")
    finish(proj, p, "L-001")
    with pytest.raises(ARError, match="E002 没有对应的经验"):
        proposal.close(proj, p, "done")


def test_hand_edited_status_not_enough(proj):
    p = fill(proj, "E001", gpu=30)
    proposal._set_meta(p, {"status": "approved"})
    assert any("批准记录" in x for x in proposal.can_enqueue(proj, p))


def test_content_change_voids_approval(proj):
    p = fill(proj, "E001", status="approved")
    assert proposal.can_enqueue(proj, p) == []
    p.write_text(p.read_text(encoding="utf-8").replace("x 能提升 y", "换个假设"), encoding="utf-8")
    assert any("批准记录" in x for x in proposal.can_enqueue(proj, p))


def test_broken_proposal_is_reported_not_skipped(proj):
    p = fill(proj, "E001", status="approved")
    (proj / "proposals" / "E000.md").write_text("<<<<<<< HEAD\n", encoding="utf-8")
    with pytest.raises(ARError, match="E000.md"):
        proposal.can_enqueue(proj, p)


def test_missing_role_refused(proj):
    from ar.common import save_yaml
    roles = load_yaml(proj / "config" / "roles.yaml")
    roles["reviewers"] = [r for r in roles["reviewers"] if "broad" in r["roles"]]
    save_yaml(proj / "config" / "roles.yaml", roles)
    with pytest.raises(ARError, match="hard"):
        proposal.review(proj, fill(proj), runner=_runner({"agy": "APPROVED"}))


def test_many_seeds_need_human(proj):
    p = fill(proj, seeds=5, seed_rule="B3", seed_reason="怀疑是运气，决定要不要换方向")
    st, _ = proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
    assert st == "awaiting_human" and proposal.can_enqueue(proj, p)
    with pytest.raises(ARError):
        proposal.approve_human(proj, p, "ok")                   # 非交互终端


@pytest.mark.parametrize("aligned,expect", [(True, "approved"), (False, "awaiting_human")])
def test_night_many_seeds(proj, aligned, expect):
    project.update_state(lambda s: s.update(mode="sleep", sleep={"aligned": aligned}), proj)
    st, _ = proposal.review(proj, fill(proj, seeds=5, seed_rule="B3", seed_reason="怀疑是运气，决定要不要换方向"),
                            runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
    assert st == expect
    assert ("夜间由主力批准" in (proj / "NIGHT_DECISIONS.md").read_text(encoding="utf-8")) == (expect == "approved")


def test_chinese_adjacent_ids(proj):
    p = fill(proj)
    p.write_text(p.read_text(encoding="utf-8").replace("验证 C1", "验证C1的增益"), encoding="utf-8")
    assert proposal.check(proj, p) == []


def test_close_requires_lesson(proj):
    p = fill(proj, status="running")
    with pytest.raises(ARError):
        proposal.close(proj, p, "done")


# ---------- LESSONS 格式 ----------
def test_lessons_good():
    assert lessons.check_text(GOOD_ENTRY) == []


@pytest.mark.parametrize("mut,expect", [
    (lambda s: s.replace("- 改了什么：lr 从 3e-4 提到 1e-3\n", ""), "改了什么"),
    (lambda s: s.replace("【推测：需要做 E002 梯度裁剪对照验证】", ""), "必须标"),
    (lambda s: s.replace("【推测：需要做 E002 梯度裁剪对照验证】", "【已验证】"), "验证用的实验"),
    (lambda s: s.replace("E001，", "实验一，"), "实验编号"),
])
def test_lessons_bad(mut, expect):
    assert any(expect in p for p in lessons.check_text(mut(GOOD_ENTRY)))


def test_promising_entry_type():
    s = GOOD_ENTRY.replace("[❌]", "[🔧]")
    assert any("赢在哪" in p for p in lessons.check_text(s))
    ok = s.replace("- 证据：", "- 赢在哪 / 输在哪：总体涨 2 点，小类掉 1 点\n- 证据：")
    assert lessons.check_text(ok) == [] and lessons.check_history(GOOD_ENTRY.replace("[❌]", "[❓]"), ok) == []


def test_rules_need_two_experiments():
    one = GOOD_ENTRY + "\n### R-1  lr 太大会发散\n- 依据：L-001\n- 适用范围：本任务\n- 状态：有效\n"
    assert any("2 条" in p for p in lessons.check_text(one))
    two = GOOD_ENTRY + GOOD_ENTRY2 + "\n### R-1  lr 太大会发散\n- 依据：L-001、L-002\n- 适用范围：本任务\n- 状态：有效\n"
    assert lessons.check_text(two) == []


def test_history_no_rewrite():
    new = GOOD_ENTRY.replace("学习率 1e-3 发散", "学习率 1e-3 其实没问题")
    assert any("一句话结论" in p for p in lessons.check_history(GOOD_ENTRY, new))
    assert any("被删除" in p for p in lessons.check_history(GOOD_ENTRY, ""))
    verified = GOOD_ENTRY.replace("梯度爆炸【推测：需要做 E002 梯度裁剪对照验证】", "梯度爆炸【已验证：E002】")
    assert lessons.check_history(GOOD_ENTRY, verified) == []
    rewritten = GOOD_ENTRY.replace("梯度爆炸【推测：需要做 E002 梯度裁剪对照验证】", "数据有坏样本【推测：查 E005】")
    assert any("原先推测" in p for p in lessons.check_history(GOOD_ENTRY, rewritten))
    merged = GOOD_ENTRY + "- 已并入规律 R-1\n"
    assert lessons.check_history(GOOD_ENTRY, merged) == []


def test_lessons_check_uses_git_history(proj):
    (proj / "LESSONS.md").write_text((proj / "LESSONS.md").read_text(encoding="utf-8") + GOOD_ENTRY, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=proj)
    subprocess.run(["git", "commit", "-qm", "l"], cwd=proj)
    t = (proj / "LESSONS.md").read_text(encoding="utf-8").replace("学习率 1e-3 发散", "改了")
    (proj / "LESSONS.md").write_text(t, encoding="utf-8")
    assert any("一句话结论" in p for p in lessons.check(proj))


def test_weekly_digest(proj):
    import datetime as dt
    (proj / "LESSONS.md").write_text((proj / "LESSONS.md").read_text(encoding="utf-8") + GOOD_ENTRY, encoding="utf-8")
    d = lessons.weekly_digest(proj, today=dt.date(2026, 12, 12))
    assert "L-001" in d and "❌ 1" in d


def test_noise_run_needs_reason(proj):
    assert any("seed_reason" in x for x in proposal.check(proj, fill(proj, seeds=3, seed_rule="B1")))


def test_first_result(proj):
    fill(proj, "E001", kind="baseline", status="done")
    fill(proj, "E002", status="running")
    assert not proposal.has_first_result(proj)                # 基线和没跑完的都不算
    fill(proj, "E003", status="done")
    assert proposal.has_first_result(proj)


# ---------- 每个实验一条完整记录 ----------
def _entry_text(root, exp):
    t = (root / "LESSONS.md").read_text(encoding="utf-8")
    return next("### " + x for x in t.split("### ") if f"- 实验：{exp}，" in x)


@pytest.mark.parametrize("kw,msg", [({"based_on": ""}, "based_on"), ({"based_on": ["E009"], "changes": "x"}, "已有的"),
                                    ({"based_on": ["E001"], "changes": "x"}, "已有的"), ({"based_on": ["随便"]}, "based_on")])
def test_based_on_required(proj, kw, msg):
    assert any(msg in x for x in proposal.check(proj, fill(proj, **kw)))


def test_changes_required_with_base(proj):
    fill(proj, "E001", status="done")
    assert any("changes" in x for x in proposal.check(proj, fill(proj, "E002", based_on=["E001"])))


@pytest.mark.parametrize("line", ["目的", "能证明什么", "还不能证明什么"])
def test_close_refuses_incomplete_record(proj, line):
    p = fill(proj, status="running")
    entry(proj, "L-001", "E001")
    f = proj / "LESSONS.md"
    f.write_text("\n".join(x for x in f.read_text(encoding="utf-8").split("\n") if not x.startswith(f"- {line}：") or "（" in x), encoding="utf-8")
    finish(proj, p, "L-001")
    with pytest.raises(ARError, match=f"缺少「{line}」"):
        proposal.close(proj, p, "done")


@pytest.mark.parametrize("status", ["failed", "killed"])
def test_stopped_experiment_recorded_too(proj, status):
    p = fill(proj, status="running")
    entry(proj, "L-001", "E001")
    finish(proj, p, "L-001")
    with pytest.raises(ARError, match="停在哪"):
        proposal.close(proj, p, status)
    lessons.add_fields(proj, "E001", {"停在哪、为什么停": "2k 步，loss 变成 NaN"})
    proposal.close(proj, p, status)


def test_auto_run_info_and_followups(proj):
    import json
    for d in ("queue", "runs/R1"):
        (proj / d).mkdir(parents=True, exist_ok=True)
    (proj / "queue" / "R1.json").write_text(json.dumps({"job_id": "R1", "run_id": "R1", "exp_id": "E001", "proposal": "E001.md", "code": "abc123", "server": "gpu-a"}), encoding="utf-8")
    (proj / "runs" / "R1" / "job.json").write_text(json.dumps({"run_id": "R1", "exp_id": "E001", "started_at": "2026-12-10T01:02:03", "ended_at": "2026-12-10T05:00:00", "result": "done"}), encoding="utf-8")
    (proj / "runs" / "R1" / "REMOTE.json").write_text(json.dumps({"server": "gpu-a", "dir": "/data/ar/demo/runs/R1", "count": 7, "bytes": 2500000000}), encoding="utf-8")
    p = fill(proj, "E001", status="running")
    follow = fill(proj, "E002", status="approved", based_on=["E001"], changes="lr 改回 3e-4，加梯度裁剪")
    proposal.mark_running(proj, follow)                       # E001 的记录还没写：不报错，收尾时再补
    entry(proj, "L-001", "E001")
    entry(proj, "L-002", "E003")
    finish(proj, p, "L-001")
    with pytest.raises(ARError, match="证据"):                 # 结果要写明在哪个运行里
        proposal.close(proj, p, "done")
    f = proj / "LESSONS.md"
    f.write_text(f.read_text(encoding="utf-8").replace("runs/r1/", "runs/R1/", 1), encoding="utf-8")
    proposal.close(proj, p, "done")
    proposal.link_followups(proj)                             # 再跑一次不重复
    t = _entry_text(proj, "E001")
    assert t.count("- 后续改动 E002：lr 改回 3e-4，加梯度裁剪") == 1
    assert "- 运行信息 E001：R1（代码 abc123，gpu-a，2026-12-10T01:02 到 2026-12-10T05:00，done）" in t
    assert "- 结果存在哪 E001：gpu-a:/data/ar/demo/runs/R1（7 个文件，2.50 GB），本地摘要 runs/R1/" in t
    (proj / "runs" / "R1" / "REMOTE.json").unlink()
    assert "没查到" in proposal._where(proj, {"run_id": "R1"})
    assert "后续改动" not in _entry_text(proj, "E003") and lessons.check(proj) == []


def test_old_entries_not_forced(proj):
    f = proj / "LESSONS.md"
    old = "\n".join(x for x in GOOD_ENTRY.split("\n") if not x.startswith(("- 目的", "- 能证明", "- 还不能", "- 在哪个")))
    f.write_text(f.read_text(encoding="utf-8") + old, encoding="utf-8")
    assert lessons.check(proj) == []
