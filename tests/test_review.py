import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ar import project, review
from ar.common import ARError, load_yaml


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    return root


def fake(stdout="", stderr="", rc=0, exc=None, side=None):
    calls = []

    def runner(cmd, stdin, timeout, cwd):
        calls.append((cmd, stdin))
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="x 1.0", stderr="", returncode=0)
        if exc:
            raise exc
        if side:
            side(cwd)
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=rc)
    runner.calls = calls
    return runner


def agy_out(text, cid="c1"):
    return json.dumps({"conversation_id": cid, "status": "SUCCESS", "response": text})


def codex_out(text, tid="t1"):
    return "\n".join([json.dumps({"type": "thread.started", "thread_id": tid}),
                      json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}})])


def test_approved_and_session_reuse(proj):
    r = fake(agy_out("没问题\nVERDICT: APPROVED"))
    res = review.run_review(proj, "gemini", "plan", "审这个", runner=r)
    assert res.status == "APPROVED" and res.session_id == "c1"
    res2 = review.run_review(proj, "gemini", "plan", "再审", runner=r)
    assert "--conversation" in r.calls[-2][0]          # 同阶段复用长会话
    assert load_yaml(proj / review.SESSIONS_FILE)["gemini"]["turns"] == 2


def test_new_stage_new_session(proj):
    r = fake(agy_out("VERDICT: APPROVED"))
    review.run_review(proj, "gemini", "plan", "x", runner=r)
    project.update_state(lambda st: st.__setitem__("stage", "2"), proj)    # 已开工的项目
    project.set_stage("3")
    review.run_review(proj, "gemini", "plan", "x", runner=r)
    assert "--conversation" not in r.calls[-2][0]


def test_fresh_never_resumes(proj):
    r = fake(agy_out("VERDICT: APPROVED"))
    review.run_review(proj, "gemini", "plan", "x", runner=r)
    review.run_review(proj, "gemini", "plan", "x", fresh=True, runner=r)
    assert "--conversation" not in r.calls[-2][0]


def test_codex_parse_and_revise(proj):
    r = fake(codex_out("有 bug\nVERDICT: REVISE"))
    res = review.run_review(proj, "codex", "prerun", "x", runner=r)
    assert res.status == "REVISE" and res.session_id == "t1" and not res.passed
    assert r.calls[0][1].startswith("x")                   # codex 走 stdin


def test_missing_verdict_is_fail(proj):
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out("看起来不错")))
    assert res.status == "FAIL"


def test_empty_output_fail(proj):
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake("", "", rc=1))
    assert res.status == "FAIL"


def test_timeout_fail(proj):
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake(exc=subprocess.TimeoutExpired("agy", 1)))
    assert res.status == "FAIL" and "超时" in res.detail


def test_quota_unavailable_logged(proj):
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake("", "Error: RESOURCE_EXHAUSTED quota exceeded", rc=1))
    assert res.status == "UNAVAILABLE"
    assert len(review.pending_rereviews(proj)) == 1


def test_missing_cli_unavailable(proj):
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(exc=FileNotFoundError("agy")))
    assert res.status == "UNAVAILABLE"


def test_review_text_mentioning_429_not_unavailable(proj):
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake(agy_out("处理 429 重试的代码有 bug\nVERDICT: REVISE"), rc=0))
    assert res.status == "REVISE"


def test_tamper_detected(proj):
    subprocess.run(["git", "init", "-q"], cwd=proj)
    (proj / "src" / "a.py").write_text("x", encoding="utf-8")
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake(agy_out("VERDICT: APPROVED"), side=lambda cwd: (cwd / "src" / "b.py").write_text("y")))
    assert res.status == "TAMPERED" and not res.passed


def test_review_all_degrades(proj):
    def runner(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        if cmd[0] == "agy":
            return SimpleNamespace(stdout="", stderr="quota exceeded", returncode=1)
        return SimpleNamespace(stdout=codex_out("VERDICT: APPROVED"), stderr="", returncode=0)
    out = review.review_all(proj, "prerun", "x", runner=runner)
    assert out.passed and not out.no_external_review
    assert [r.status for r in out.results] == ["UNAVAILABLE", "APPROVED"]


def test_review_all_none_available_passes_with_flag(proj):
    out = review.review_all(proj, "prerun", "x", runner=fake("", "rate limit", rc=1))
    assert out.passed and out.no_external_review
    assert load_yaml(proj / "STATE.yaml")["no_external_review"] is True


def test_review_all_one_revise_fails(proj):
    def runner(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        if cmd[0] == "agy":
            return SimpleNamespace(stdout=agy_out("VERDICT: REVISE"), stderr="", returncode=0)
        return SimpleNamespace(stdout=codex_out("VERDICT: APPROVED"), stderr="", returncode=0)
    assert not review.review_all(proj, "prerun", "x", runner=runner).passed


def test_brief_included_on_new_session(proj):
    (proj / "PROJECT_BRIEF.md").write_text("项目背景ABC", encoding="utf-8")
    r = fake(codex_out("VERDICT: APPROVED"))
    review.run_review(proj, "codex", "plan", "x", runner=r)
    assert "项目背景ABC" in r.calls[0][1]
    review.run_review(proj, "codex", "plan", "x", runner=r)
    assert "项目背景ABC" not in r.calls[-2][1]           # 复用会话时不重复带背景


def test_tamper_on_already_modified_file(proj):
    subprocess.run(["git", "init", "-q"], cwd=proj)
    (proj / "src" / "a.py").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=proj)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], cwd=proj)
    (proj / "src" / "a.py").write_text("modified", encoding="utf-8")   # 审查前已是 M 状态
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake(agy_out("VERDICT: APPROVED"),
                                        side=lambda cwd: (cwd / "src" / "a.py").write_text("again")))
    assert res.status == "TAMPERED"


# ---------- step3 审查意见的回归用例 ----------
def claude_proj(proj):
    from ar.common import save_yaml
    roles = load_yaml(proj / "config" / "roles.yaml")
    roles["reviewers"] = [{"name": "claude", "cli": "claude", "model": None, "roles": ["hard", "broad"]}]
    save_yaml(proj / "config" / "roles.yaml", roles)
    return proj


def test_approved_but_cli_failed_is_not_pass(proj):
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out("VERDICT: APPROVED"), rc=1))
    assert res.status == "FAIL"


def test_quoted_verdict_is_not_conclusion(proj):
    body = "格式应为 VERDICT: APPROVED 这样。\n" + "\n".join(f"问题 {i}" for i in range(6)) + "\n没能审完"
    assert review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out(body))).status == "FAIL"


@pytest.mark.parametrize("line", ["**VERDICT: REVISE**", "VERDICT：REVISE", "## VERDICT: **REVISE**"])
def test_verdict_markdown_variants(line):
    assert review._verdict("问题\n" + line) == "REVISE"


def test_revise_with_quota_noise_is_kept(proj):
    res = review.run_review(proj, "gemini", "plan", "x",
                            runner=fake(agy_out("有 bug\nVERDICT: REVISE"), "quota warning", rc=1))
    assert res.status == "REVISE"


def test_claude_structured_rate_limit_unavailable(proj):
    out = json.dumps({"is_error": True, "result": "API Error: 429 rate limit", "session_id": "s"})
    assert review.run_review(claude_proj(proj), "claude", "plan", "x", runner=fake(out, rc=1)).status == "UNAVAILABLE"


def test_codex_turn_failed_unavailable_and_raw_kept(proj):
    out = json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}})
    res = review.run_review(proj, "codex", "plan", "x", runner=fake(out, rc=1))
    assert res.status == "UNAVAILABLE"
    from pathlib import Path
    assert "turn.failed" in Path(res.raw_path).with_suffix(".raw.txt").read_text(encoding="utf-8")


def test_review_all_stops_on_tamper(proj):
    r = fake(agy_out("VERDICT: APPROVED"), side=lambda cwd: (cwd / "src" / "b.py").write_text("y"))
    out = review.review_all(proj, "plan", "x", runner=r)
    assert [x.status for x in out.results] == ["TAMPERED"] and not out.passed
    log = subprocess.run(["git", "log", "--name-only", "--format="], cwd=proj, capture_output=True, text=True)
    assert "src/b.py" not in log.stdout                  # 被改的文件没有被提交进历史


def test_tamper_in_reviews_and_ignored_tracked(proj):
    (proj / "reviews" / "old.md").write_text("原结论", encoding="utf-8")
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(
        agy_out("VERDICT: APPROVED"), side=lambda cwd: (cwd / "reviews" / "old.md").write_text("改了", encoding="utf-8")))
    assert res.status == "TAMPERED"


def test_running_experiment_output_is_not_tamper(proj):
    (proj / "runs" / "r1").mkdir(parents=True)
    (proj / "runs" / "r1" / "log.txt").write_text("1")
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(
        agy_out("VERDICT: APPROVED"), side=lambda cwd: (cwd / "runs" / "r1" / "log.txt").write_text("2")))
    assert res.status == "APPROVED"


def test_reviewers_cannot_see_each_other(proj):
    seen = []

    def runner(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        seen.append([p.name for p in (cwd / "reviews" / "g").glob("*") if "_prompt" not in p.name])
        out = agy_out("VERDICT: APPROVED") if cmd[0] == "agy" else codex_out("VERDICT: APPROVED")
        return SimpleNamespace(stdout=out, stderr="", returncode=0)
    out = review.review_all(proj, "g", "x", runner=runner)
    assert out.passed and seen == [[], []]
    assert len(list((proj / "reviews" / "g").glob("*.raw.txt"))) == 2


def test_fresh_has_no_brief_and_keeps_long_session(proj):
    (proj / "PROJECT_BRIEF.md").write_text("背景ABC", encoding="utf-8")
    review.run_review(proj, "codex", "plan", "x", runner=fake(codex_out("VERDICT: APPROVED", "long1")))
    r = fake(codex_out("VERDICT: APPROVED", "fresh1"))
    review.run_review(proj, "codex", "plan", "x", fresh=True, runner=r)
    assert "背景ABC" not in r.calls[0][1]
    assert load_yaml(proj / review.SESSIONS_FILE)["codex"]["session_id"] == "long1"


@pytest.mark.parametrize("text", ["> VERDICT: APPROVED\n审查未完成", "VERDICT: APPROVED\n以上是格式示例", "> VERDICT: APPROVED"])
def test_verdict_must_be_last_line(text):
    assert review._verdict(text) is None


def test_stale_rate_limit_warning_is_not_unavailable():
    assert review._classify("", "response parse error", 1, "", "rate limit, retrying...")[0] == "FAIL"


def test_timeout_keeps_partial_output(proj):
    def r(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        raise subprocess.TimeoutExpired(cmd, timeout, output="半截意见".encode(), stderr=b"e")
    res = review.run_review(proj, "gemini", "plan", "x", runner=r)
    assert res.status == "FAIL"
    assert "半截意见" in Path(res.raw_path).with_suffix(".raw.txt").read_text(encoding="utf-8")


def test_concurrent_review_refused(proj):
    with review._exclusive(proj):
        with pytest.raises(ARError, match="另一场审查"):
            review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out("VERDICT: APPROVED")))
    assert review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out("VERDICT: APPROVED"))).passed


# ---------------- 旧对话接不上（换账号、换电脑）自动开新对话 ----------------
LOST = {"claude": ("", "No conversation found with session ID: old"),
        "codex": ("", "Error: no rollout found for thread id old"),
        "agy": (json.dumps({"status": "ERROR", "error": "conversation old not found"}), "")}


def switching(cli, good, lost=None, side=None):
    """带着旧对话编号来就报接不上，不带就正常回答。"""
    calls = []

    def run(cmd, stdin, timeout, cwd):
        if cmd[-1] == "--version":
            return SimpleNamespace(stdout="1", stderr="", returncode=0)
        old = "old" in cmd
        pf = next((Path(w) for c in cmd for w in str(c).split() if w.endswith("_prompt.md")), None)
        calls.append((cmd, stdin or pf.read_text(encoding="utf-8")))
        if old:
            if side:
                side(cwd)
            out, err = lost or LOST[cli]
            return SimpleNamespace(stdout=out, stderr=err, returncode=1)
        return SimpleNamespace(stdout=good, stderr="", returncode=0)
    run.calls = calls
    return run


def remembered(root, key, **reviewer):
    from ar.common import save_yaml
    if reviewer:
        p = root / "config" / "roles.yaml"
        roles = load_yaml(p)
        roles["reviewers"] = [{"roles": ["hard", "broad"], "model": None, "effort": None, **reviewer}]
        save_yaml(p, roles)
    (root / "PROJECT_BRIEF.md").write_text("背景甲", encoding="utf-8")
    review._remember_session(root, key, "old")


@pytest.mark.parametrize("name,cli,good", [
    ("claude", "claude", json.dumps({"result": "VERDICT: APPROVED", "session_id": "new"})),
    ("codex", "codex", codex_out("VERDICT: APPROVED", "new")), ("gemini", "agy", agy_out("VERDICT: APPROVED", "new"))])
def test_lost_session_reopens_with_brief(proj, name, cli, good):
    remembered(proj, name, name=name, cli=cli)
    r = switching(cli, good)
    res = review.run_review(proj, name, "plan", "审这个", runner=r)
    assert res.status == "APPROVED" and "已自动开新对话" in res.detail and len(r.calls) == 2
    assert "背景甲" not in r.calls[0][1] and "背景甲" in r.calls[1][1] and "审这个" in r.calls[1][1]
    s = load_yaml(proj / review.SESSIONS_FILE)[name]
    assert s["session_id"] == "new" and s["turns"] == 1


def test_other_failures_or_edits_do_not_reopen(proj):
    remembered(proj, "claude", name="claude", cli="claude")
    good = json.dumps({"result": "VERDICT: APPROVED", "session_id": "new"})
    r = switching("claude", good, lost=("", "boom"))
    assert review.run_review(proj, "claude", "plan", "x", runner=r).status == "FAIL" and len(r.calls) == 1
    r = switching("claude", good, lost=("", "usage limit reached"))
    assert review.run_review(proj, "claude", "plan", "x", runner=r).status == "UNAVAILABLE" and len(r.calls) == 1
    r = switching("claude", good, side=lambda cwd: (Path(cwd) / "src" / "hack.py").write_text("1", encoding="utf-8"))
    assert review.run_review(proj, "claude", "plan", "x", runner=r).status == "TAMPERED" and len(r.calls) == 1


def test_agy_silent_new_conversation_is_redone():
    ok = SimpleNamespace(stdout=agy_out("VERDICT: APPROVED"), stderr='warning: conversation "old" not found', returncode=0)
    assert review.lost_session("agy", ok)
    said = SimpleNamespace(stdout=json.dumps({"result": "日志里有 session not found\nVERDICT: REVISE"}), stderr="", returncode=0)
    assert not review.lost_session("claude", said)                                     # 正文里提到不算


def test_lost_session_when_writing_code_and_summarizing(proj, capsys):
    from ar import collab
    remembered(proj, "claude#code", name="claude", cli="claude")
    review._remember_session(proj, "claude", "old")
    good = json.dumps({"result": "写完了", "session_id": "new"})
    r = switching("claude", good)
    collab.code(proj, "claude", "加个函数", runner=r)
    assert len(r.calls) == 2 and "背景甲" in r.calls[1][1] and "已自动开新对话" in capsys.readouterr().out
    r = switching("claude", good)
    with pytest.raises(ARError, match="接不上"):                                        # 交接总结必须由旧对话自己写
        collab.summarize(proj, "claude", runner=r)
    assert len(r.calls) == 1


def test_unrelated_files_do_not_void_review(proj):
    (proj / "LESSONS.md").write_text("旧\n", encoding="utf-8")

    def side(cwd):
        (cwd / "草稿.md").write_text("随手记", encoding="utf-8")
        (cwd / "LESSONS.md").write_text("新实验记录\n", encoding="utf-8")
    res = review.run_review(proj, "gemini", "plan", "x", runner=fake(agy_out("VERDICT: APPROVED"), side=side))
    assert res.status == "APPROVED" and "2 个无关文件" in res.detail
    for f in ("PLAN.md", "proposals/E001.md", "STATE.yaml"):
        res = review.run_review(proj, "gemini", "plan", "x", runner=fake(
            agy_out("VERDICT: APPROVED"), side=lambda cwd, f=f: (cwd / f).open("a", encoding="utf-8").write("\n# x\n")))
        assert res.status == "TAMPERED"
