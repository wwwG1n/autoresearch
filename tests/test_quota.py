import json
import time

import pytest

from ar import project, quota, remote, review, statusline, wait
from ar.common import ARError
from tests_fake import Fake

LATER = time.time() + 3600


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    return root


def _set(root, name, five=0.0, week=0.0, reset=LATER):
    quota.record(root, name, {"5h": {"used": five, "reset": reset}, "week": {"used": week, "reset": reset}})


def test_parse_real_shapes():
    c = quota.parse_codex({"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 10},
                                          "secondary": {"usedPercent": 16, "windowDurationMins": 10080, "resetsAt": 20}}})
    assert c == {"5h": {"used": 100.0, "reset": 10.0}, "week": {"used": 16.0, "reset": 20.0}}
    b = lambda w, f: {"window": w, "remaining_fraction": f, "reset_time": "2026-12-29T08:00:00Z"}
    d = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [b("weekly", 0.04), b("5h", 1)]},
                                         {"name": "Claude and GPT models", "buckets": [b("weekly", 0.5)]}]}}}
    assert quota.parse_gemini(d)["week"]["used"] == 96 and quota.parse_gemini(d)["5h"]["used"] == 0
    assert quota.parse_gemini(d, "claude-x") == {"week": {"used": 50.0, "reset": quota._ts("2026-12-29T08:00:00Z")}}


def test_threshold_and_reset(proj):
    _set(proj, "codex", five=94.9)
    assert not quota.is_out(quota._load(proj), "codex")
    _set(proj, "codex", week=95)
    assert quota.is_out(quota._load(proj), "codex")
    _set(proj, "codex", five=100, reset=time.time() - 1)          # 过了恢复时间就算有额度
    assert not quota.is_out(quota._load(proj), "codex")


def test_next_main_order_and_return(proj):
    for n in ("claude", "gemini", "codex"):
        _set(proj, n)
    snap = lambda: quota._load(proj)
    assert quota.next_main(proj, snap()) is None
    _set(proj, "claude", five=95)
    assert quota.next_main(proj, snap()) == "gemini"              # gpt 排最后
    _set(proj, "gemini", week=99)
    assert quota.next_main(proj, snap()) == "codex"
    _set(proj, "codex", five=100)
    with pytest.raises(ARError, match="95%"):
        quota.next_main(proj, snap())
    assert any("实验不停" in x for x in quota.advise(proj))
    project.update_state(lambda st: st.__setitem__("acting_main", "gemini"), proj)
    _set(proj, "claude")
    assert quota.next_main(proj, snap()) == "claude"              # 原主力恢复就换回


def test_prefill_before_all_run_out(proj):
    for n in ("claude", "gemini", "codex"):
        _set(proj, n, five=80)
    assert not any("先排满队列" in x for x in quota.advise(proj))
    for n in ("claude", "gemini", "codex"):
        _set(proj, n, five=88)
    assert any("先排满队列" in x for x in quota.advise(proj))


def test_unknown_quota_is_last_choice(proj):
    _set(proj, "claude", five=99)
    _set(proj, "codex")
    assert quota.next_main(proj, quota._load(proj)) == "codex"    # gemini 读不到额度，排在读得到的后面


def test_reviewer_substituted_and_owed(proj):
    _set(proj, "codex", five=97)
    f = Fake()
    r = review.run_review(proj, "codex", "idea", "审一下", runner=f)
    assert r.status == "APPROVED" and "claude" in str(f.calls[0][0][0])          # 主力的全新子 agent 代审
    assert "--resume" not in f.calls[0][0]
    t = open(r.raw_path if hasattr(r, "raw_path") else list((proj / "reviews" / "idea").glob("*_codex.md"))[0], encoding="utf-8").read()
    assert "substitute: claude" in t
    assert len(review.pending_rereviews(proj)) == 1                              # 恢复后要补审
    _set(proj, "codex")
    f = Fake()
    review.run_review(proj, "codex", "idea", "审一下", runner=f)
    assert "codex" in str(f.calls[0][0][0])                                       # 恢复后换回


def test_no_substitute_when_main_out_too(proj):
    _set(proj, "codex", five=97)
    _set(proj, "claude", five=97)
    f = Fake()
    review.run_review(proj, "codex", "idea", "审", runner=f)
    assert "codex" in str(f.calls[0][0][0])


def test_quota_file_not_seen_as_tamper(proj):
    before = review._git_status(proj)
    _set(proj, "claude", five=50)
    wait.due(proj, time.time())
    assert review._git_status(proj) == before


def test_statusline_records_and_keeps_user_line(proj, monkeypatch, tmp_path):
    monkeypatch.setattr(statusline.Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"statusLine": {"type": "command", "command": "echo mine"}}), encoding="utf-8")
    statusline.save({"cwd": str(proj), "rate_limits": {"five_hour": {"used_percentage": 96, "resets_at": LATER}}})
    assert quota.is_out(quota._load(proj), "claude")
    assert "mine" in statusline.user_line("{}")


def test_report_validation(proj):
    from ar.cli import main
    assert main(["quota", "report", "--five", "120"]) != 0
    assert main(["quota", "report", "--five", "96", "--five-reset", "2099-01-01T00:00:00+08:00"]) == 0
    assert quota.is_out(quota._load(proj), "claude")


def test_wait_due(proj):
    t = time.time()
    assert wait.due(proj, t) == ["ar-patrol", "ar-speed"]
    assert wait.due(proj, t + 60) == []
    assert wait.due(proj, t + 31 * 60) == ["ar-speed"]


def test_new_project_has_three_hooks(proj):
    c = json.loads((proj / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    g = json.loads((proj / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    assert "ar.hook_codex" in c["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "ar.hook_agy" in g["autoresearch-lock"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "VERDICT" in (proj / "AGENTS.md").read_text(encoding="utf-8")
