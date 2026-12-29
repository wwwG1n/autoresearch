"""交接单写好后，主力和协作 agent 二次确认有没有遗漏。"""
import pytest

from ar import handoff_check as hc, project, quota, review, session
from ar.common import ARError
from tests_fake import Fake, checked

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def ho(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    p = session.handoff_new(root, SID)
    p.write_text(p.read_text(encoding="utf-8").replace(session.PLACEHOLDER, "内容"), encoding="utf-8")
    return root, p


def _edit(p, s="补上漏的"):
    p.write_text(p.read_text(encoding="utf-8") + s + "\n", encoding="utf-8")


def test_helpers_check_in_their_old_conversation(ho):
    root, p = ho
    review._remember_session(root, "codex", "old-codex")
    r, f = checked(root, p.stem)
    names = [x["name"] for x in review.load_roles(root)["reviewers"]]
    assert list(r["said"]) == names and len(f.calls) == len(names)
    assert ["old-codex" in map(str, c[0]) for c in f.calls].count(True) == 1           # 记得以前做过什么的那段对话
    sent = "".join(x.read_text(encoding="utf-8") for x in (root / "reviews" / hc.KIND).glob("*_prompt.md"))
    assert p.name in sent and "从头重读了交接单" not in sent                              # 主力自己的结果不发给它们
    assert review._sessions(root)["codex"]["session_id"] == "old-codex"
    assert hc.pending(root, p.stem) is None and session.handoff_ready(root, SID, p.stem)


def test_omission_must_be_fixed_and_confirmed_again(ho):
    root, p = ho
    checked(root, p.stem, reply="漏了用户说的不许混合精度\nVERDICT: REVISE")
    with pytest.raises(ARError, match="补上后再确认一次"):
        session.handoff_ready(root, SID, p.stem)
    _edit(p)
    with pytest.raises(ARError, match="上一次用过"):
        checked(root, p.stem)
    r, _ = checked(root, p.stem, n=2)
    assert r["n"] == 2 and session.handoff_ready(root, SID, p.stem) and hc.note(root, p.stem) is None


def test_edit_after_check_needs_another(ho):
    root, p = ho
    checked(root, p.stem)
    _edit(p)
    assert "又改过" in hc.pending(root, p.stem)
    checked(root, p.stem, reply="还漏一条\nVERDICT: REVISE", n=2)                       # 最多两次：补上就交，不来回扯
    _edit(p)
    assert hc.pending(root, p.stem) is None and "仍有人提出遗漏" in hc.note(root, p.stem)


def test_main_finds_omission_itself(ho):
    root, p = ho
    checked(root, p.stem, mine="REVISE")
    assert "指出了遗漏" in hc.pending(root, p.stem)


def test_unavailable_helper_does_not_block(ho, capsys):
    root, p = ho

    class Down(Fake):
        def __call__(self, cmd, *a):
            if "codex" in str(cmd[0]):
                raise FileNotFoundError(cmd[0])
            return super().__call__(cmd, *a)
    mine = root / "reviews" / "m.md"
    mine.write_text("从头重读了交接单，逐节核对。" * 12 + "\nVERDICT: APPROVED", encoding="utf-8")
    r = hc.run(root, p.stem, mine, runner=Down())
    assert r["said"]["codex"][0] == "UNAVAILABLE" and hc.pending(root, p.stem) is None
    assert "没能确认的协作 agent：codex" in hc.note(root, p.stem) and "没查成" in hc.show(root, p.stem, r)


def test_incomplete_or_lazy_check_refused(ho):
    root, p = ho
    m = root / "reviews" / "m.md"
    m.write_text("没问题\nVERDICT: APPROVED", encoding="utf-8")
    with pytest.raises(ARError, match="从头重查"):
        hc.run(root, p.stem, m, runner=Fake())
    r, _ = checked(root, p.stem, reply="我看了，还行")
    assert "REVISE" in r["rec"]["results"].values()                                     # 没给结论的不当作通过
    _edit(p, session.PLACEHOLDER)
    p.write_text(p.read_text(encoding="utf-8").replace("内容", session.PLACEHOLDER), encoding="utf-8")
    with pytest.raises(ARError, match="没写的部分"):
        checked(root, p.stem, n=2)


def test_new_handoff_starts_over(ho):
    root, p = ho
    checked(root, p.stem)
    q = p.with_name("HO-20300101-000000.md")
    q.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    assert "还没有和协作 agent" in hc.pending(root, q.stem)


def test_cli(ho, monkeypatch, capsys):
    from ar import cli
    root, p = ho
    monkeypatch.setattr(review, "_default_runner", Fake("漏了结果存在哪\nVERDICT: REVISE"))
    assert cli.main(["handoff", "check", p.stem]) == 2                                  # 要先有自己的结果
    for n in (1, 2):
        (root / "reviews" / f"m{n}.md").write_text(f"第 {n} 次从头重读了交接单，逐节核对。" * 12 + "\nVERDICT: APPROVED", encoding="utf-8")
        assert cli.main(["handoff", "check", p.stem, "--mine", f"reviews/m{n}.md"]) == 0
    out = capsys.readouterr().out
    assert "漏了结果存在哪" in out and "[还不能交接]" in out and "不用再确认" in out
    assert cli.main(["handoff", "resume", p.stem]) == 0
    assert "仍有人提出遗漏" in capsys.readouterr().out
