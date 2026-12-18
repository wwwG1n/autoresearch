import subprocess
from types import SimpleNamespace

import pytest
import yaml

from ar import lessons, project, proposal
from ar.common import ARError, load_yaml

GOOD_ENTRY = """
### [❌] L-001  学习率 1e-3 发散
- 实验：E001，2026-12-10，方案线 A
- 改了什么：lr 从 3e-4 提到 1e-3
- 结果：loss 在 2k 步后 NaN（基线 71.0，噪声带 ±0.4）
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
                           "seed_rule": seed_rule, "status": status, **meta})
    if status in {"approved", "running"}:
        proposal._record_approval(root, p, "review", proposal.digest(p))
    return p


def entry(root, lid, exp):
    f = root / "LESSONS.md"
    f.write_text(f.read_text(encoding="utf-8") + GOOD_ENTRY.replace("L-001", lid).replace("E002", "E999").replace("E001", exp),
                 encoding="utf-8")


def finish(root, p, lid, progress=False, hit=False):
    p.write_text(p.read_text(encoding="utf-8") + "\n结果\n", encoding="utf-8")
    proposal._set_meta(p, {"result": {"lesson_ids": [lid], "progress": progress, "prediction_hit": hit}})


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


def test_tiers(proj):
    (proj / "PLAN.md").write_text("```yaml\nbudget:\n  total_gpu_hours: 10\n  big_experiment_gpu_hours: 20\n```\n",
                                  encoding="utf-8")
    assert proposal.tier(proj, {"gpu_hours": 0.5}) == "small"
    assert proposal.tier(proj, {"gpu_hours": 5}) == "medium"
    assert proposal.tier(proj, {"gpu_hours": 25}) == "big"
    fill(proj, "E009", gpu=8, status="approved")
    assert proposal.tier(proj, {"gpu_hours": 5}) == "big"      # 累计超预算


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

def test_review_big_awaits_human(proj):
    p = fill(proj, gpu=30)
    st, _ = proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
    assert st == "awaiting_human"
    assert proposal.can_enqueue(proj, p)                        # 没人批不能进队列
    with pytest.raises(ARError):
        proposal.approve_human(proj, p, "ok")                   # 非交互终端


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
    proposal._set_meta(p1, {"result": {"lesson_ids": ["L-001"], "progress": False, "prediction_hit": False}})
    assert proposal.can_enqueue(proj, p2) == []
    # 其他方案线不受影响
    assert proposal.unclosed_lessons(proj, "B") == []


def test_close_updates_line_and_blocks_until_reviewed(proj):
    import datetime as dt
    alerts = []
    for i in range(5):
        p = fill(proj, f"E1{i}", status="running")
        entry(proj, f"L-10{i}", f"E1{i}")
        finish(proj, p, f"L-10{i}")
        alerts = proposal.close(proj, p, "done", today=dt.date(2026, 12, 10 + i))
    ln = load_yaml(proj / "STATE.yaml")["lines"]["A"]
    assert ln["no_progress_streak"] == 5 and len(ln["active_dates"]) == 5
    assert any("外环复盘" in a and "预测落空" in a for a in alerts)
    nxt = fill(proj, "E020", status="approved")
    assert any("先复盘" in x for x in proposal.can_enqueue(proj, nxt))
    with pytest.raises(ARError):
        proposal.reviewed(proj, "A", "diagnosis/none.md")
    (proj / "diagnosis" / "r.md").write_text("复盘" * 60, encoding="utf-8")
    proposal.reviewed(proj, "A", "diagnosis/r.md")
    assert proposal.can_enqueue(proj, nxt) == []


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


def test_budget_rechecked_at_enqueue(proj):
    (proj / "PLAN.md").write_text("```yaml\nbudget:\n  total_gpu_hours: 10\n```\n", encoding="utf-8")
    p = fill(proj, "E001", gpu=0.5, status="approved")
    assert proposal.can_enqueue(proj, p) == []
    fill(proj, "E002", gpu=9.8, status="approved")
    assert any("总预算" in x for x in proposal.can_enqueue(proj, p))


def test_missing_role_refused(proj):
    from ar.common import save_yaml
    roles = load_yaml(proj / "config" / "roles.yaml")
    roles["reviewers"] = [r for r in roles["reviewers"] if "broad" in r["roles"]]
    save_yaml(proj / "config" / "roles.yaml", roles)
    with pytest.raises(ARError, match="hard"):
        proposal.review(proj, fill(proj), runner=_runner({"agy": "APPROVED"}))


def test_many_seeds_need_human(proj):
    p = fill(proj, seeds=5, seed_rule="B2")
    st, _ = proposal.review(proj, p, runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
    assert st == "awaiting_human"


@pytest.mark.parametrize("aligned,total,expect", [(True, 100, "approved"), (False, 100, "awaiting_human"),
                                                  (True, 20, "awaiting_human")])
def test_night_big_experiment(proj, aligned, total, expect):
    """夜里：对齐过且不超预算 → 主力可批并记账；否则等人。"""
    (proj / "PLAN.md").write_text(f"```yaml\nbudget:\n  total_gpu_hours: {total}\n```\n", encoding="utf-8")
    project.update_state(lambda s: s.update(mode="sleep", sleep={"aligned": aligned}), proj)
    st, _ = proposal.review(proj, fill(proj, gpu=30), runner=_runner({"codex": "APPROVED", "agy": "APPROVED"}))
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


def test_success_needs_noise_band():
    s = GOOD_ENTRY.replace("[❌]", "[✅]")
    assert any("噪声带" in p for p in lessons.check_text(s, noise_band_known=False))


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
