"""协作 agent：只做讨论和写代码；写完主力要逐行看过；锁定文件会被退回。"""
import json
import subprocess
from types import SimpleNamespace

import pytest

from ar import collab, gate, idea, project, review
from ar.common import ARError, load_yaml, save_yaml
from test_gate import _runner, proj  # noqa: F401


def agent(edit=None, text="写完了", rc=0, seen=None):
    def run(cmd, stdin, timeout, cwd):
        if seen is not None:
            seen.append((cmd, stdin))
        if edit:
            edit(cwd)
        out = json.dumps({"type": "thread.started", "thread_id": "T1"}) + "\n" + \
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        return SimpleNamespace(stdout=out if not rc else "", stderr="boom" if rc else "", returncode=rc)
    return run


def write(root):
    (root / "src" / "new.py").write_text("a = 1\n", encoding="utf-8")


def test_code_must_be_read_before_prerun(proj):  # noqa: F811
    r = collab.code(proj, "codex", "实现 new.py", runner=agent(write))
    assert r["files"] == ["src/new.py"] and r["by"] == "codex"
    bad = gate.prerun(proj, runner=_runner())
    assert not bad["passed"] and any("逐行看过" in x for x in bad["unreviewed"]) and not bad["reviews"]
    with pytest.raises(ARError, match="逐行"):
        collab.accept(proj, r["id"], "看过了")
    collab.accept(proj, r["id"], "逐行看了 src/new.py，只有一处赋值，没有问题，自测通过")
    ok = gate.prerun(proj, runner=_runner())
    assert ok["passed"] and {x["reviewer"] for x in ok["reviews"]} == {"gemini"}          # 谁写的谁不审
    assert project.load_state(proj)["collab_code"] == {}


def test_locked_files_are_restored(proj):  # noqa: F811
    old = (proj / "INNOVATION.md").read_bytes()

    def edit(root):
        write(root)
        (root / "INNOVATION.md").write_text("换了主线", encoding="utf-8")
        (root / "eval" / "hack.py").write_text("x", encoding="utf-8")
        (root / "eval" / "m.py").unlink()
    r = collab.code(proj, "codex", "实现", runner=agent(edit))
    assert sorted(r["undone"]) == ["INNOVATION.md", "eval/hack.py", "eval/m.py"] and r["files"] == ["src/new.py"]
    assert (proj / "INNOVATION.md").read_bytes() == old and (proj / "eval" / "m.py").is_file()
    assert not (proj / "eval" / "hack.py").exists()


def test_failed_run_still_registers_changes(proj):  # noqa: F811
    r = collab.code(proj, "codex", "实现", runner=agent(write, rc=1))
    assert r["error"] and collab.unaccepted(proj)
    with pytest.raises(ARError, match="没完成"):
        collab.code(proj, "codex", "什么都没做", runner=agent(rc=1))


def test_killed_midway_still_needs_reading(proj):  # noqa: F811
    """主力的命令超时被杀：它已经改的文件不能悄悄跑出去。"""
    def killed(root):
        write(root)
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        collab.code(proj, "codex", "实现", runner=agent(killed))
    bad = gate.prerun(proj, runner=_runner())
    assert not bad["passed"] and any("中途断了" in x for x in bad["unreviewed"])
    wid = next(iter(project.load_state(proj)["collab_code"]))
    collab.accept(proj, wid, "逐行看了 src/new.py，只写了一半，已补完并自测通过")
    assert gate.prerun(proj, runner=_runner())["passed"]


def test_nothing_changed_needs_no_reading(proj):  # noqa: F811
    collab.code(proj, "codex", "看看", runner=agent())
    assert not collab.unaccepted(proj)


def test_handoff_carries_collab_talks_and_reopens_both_sessions(proj):  # noqa: F811
    from ar import records
    seen = []
    collab.discuss(proj, "codex", "design", "三个机制怎么选", runner=agent(text="选第二个", seen=seen))
    collab.code(proj, "codex", "实现 new.py", runner=agent(write, seen=seen))
    t = "\n".join(records.reviewer_items(proj, "codex", None))
    assert "三个机制怎么选" in t and "选第二个" in t and "实现 new.py" in t
    review.reset_sessions(proj)
    (proj / "handoff" / "briefs").mkdir(parents=True, exist_ok=True)
    (proj / "handoff" / "briefs" / "codex.md").write_text("交接：主线是甲", encoding="utf-8")
    collab.code(proj, "codex", "继续", runner=agent(seen=seen))
    assert "resume" not in seen[-1][0] and "交接：主线是甲" in seen[-1][1]


def test_coder_main_refuses(proj):  # noqa: F811
    p = proj / "config" / "roles.yaml"
    save_yaml(p, {**load_yaml(p), "coder": "main"})
    with pytest.raises(ARError, match="只由主力写"):
        collab.code(proj, "codex", "x", runner=agent())


def test_discuss_needs_own_view_first_and_hides_it(proj):  # noqa: F811
    seen = []
    with pytest.raises(ARError, match="各自独立"):
        collab.discuss(proj, "codex", "diagnosis", "E001 为什么没涨", runner=agent(seen=seen))
    mine = proj / "diagnosis" / "mine.md"
    mine.write_text("我猜是梯度被截断" * 20, encoding="utf-8")
    ans, out, _ = collab.discuss(proj, "codex", "diagnosis", "E001 为什么没涨", mine=mine, runner=agent(seen=seen, text="独立看法"))
    assert ans == "独立看法" and out.is_file() and "梯度被截断" not in seen[0][1] and "read-only" in seen[0][0]
    collab.discuss(proj, "codex", "design", "三个机制", runner=agent(seen=seen))
    assert "resume" in seen[1][0]                                                          # 接着同一段对话谈


def test_code_and_discuss_use_separate_sessions(proj):  # noqa: F811
    seen = []
    collab.discuss(proj, "codex", "design", "x", runner=agent(seen=seen))
    collab.code(proj, "codex", "y", runner=agent(seen=seen))
    assert "resume" not in seen[1][0] and "workspace-write" in seen[1][0]


def test_no_overlapping_calls(proj):  # noqa: F811
    with review._exclusive(proj):
        with pytest.raises(ARError):
            collab.discuss(proj, "codex", "design", "x", runner=agent())


@pytest.mark.parametrize("cli", ["codex", "agy", "claude"])
def test_commands_never_wait_for_confirmation(tmp_path, cli):
    w, _ = collab.command({"cli": cli, "model": "m"}, True, "p", tmp_path / "p.md", None, tmp_path)
    r, _ = collab.command({"cli": cli, "model": "m"}, False, "p", tmp_path / "p.md", "S", tmp_path)
    assert not any("dangerous" in x for x in w + r) and "S" in r
    if cli == "agy":
        allow = json.loads(w[w.index("--settings") + 1])["permissions"]["allow"]
        assert "write_file(*)" in allow and "plan" not in w + r


def test_bind_prompt_is_users_words(proj):  # noqa: F811
    with pytest.raises(ARError):
        idea.bind(proj, "", "x")
    t = (idea.bind(proj, "医学影像分割", "核心思路甲") / "prompt.md").read_text(encoding="utf-8")
    assert "医学影像分割" in t and "核心思路甲" in t and "{{" not in t and "【强绑定 / 偏弱 / 明显套壳】" in t


@pytest.mark.parametrize("topic", ["improve", "idea", "method"])
def test_both_sides_look_on_their_own(proj, topic):  # noqa: F811
    """找改进是各找各的，不是主力想、它挑错。"""
    seen, mine = [], proj / "reviews" / "mine.md"
    mine.write_text("- 选下一组参数时只看分数，没有看提升空间，容易一直在同一处打转。\n" * 5, encoding="utf-8")
    ask = "范围：选参数的代码和已有的实验记录。"
    with pytest.raises(ARError, match="还没独立给过"):
        collab.discuss(proj, "codex", topic, "对一下", mine=mine, reply=True, runner=agent(seen=seen))
    with pytest.raises(ARError, match="只会帮你挑错"):
        collab.discuss(proj, "codex", topic, ask + "我发现：选下一组参数时只看分数，没有看提升空间，容易一直在同一处打转。你看对不对", mine=mine, runner=agent(seen=seen))
    assert seen == []
    collab.discuss(proj, "codex", topic, ask, mine=mine, runner=agent(seen=seen))
    assert "你不是来审它" in seen[0][1] and "提升空间" not in seen[0][1]
    collab.discuss(proj, "codex", topic, mine.read_text(encoding="utf-8"), reply=True, runner=agent(seen=seen))
    assert "提升空间" in seen[1][1] and "现在是对齐" in seen[1][1]
