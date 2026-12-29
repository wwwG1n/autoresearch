import datetime as dt
import time

import pytest

from ar import cli, preflight, project, proposal, session, todo
from ar.common import ARError


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = project.init_project(tmp_path / "p", "demo")
    monkeypatch.chdir(root)
    return root


def _age(root, tid, days):
    d = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    todo.change(root, tid, None, {"记录时间": d})


def test_add_list_done_drop(proj, capsys):
    assert todo.summary(proj) == [] and todo.reminders(proj) == []
    assert cli.main(["todo", "add", "和 PatchCore 比一次", "--why", "主线还没跑通", "--said", "这个以后再做", "--kind", "实验"]) == 0
    assert cli.main(["todo", "add", "确认数据能不能公开"]) == 2                          # 没写为什么
    todo.add(proj, "确认数据能不能公开", "要问甲方")
    assert [x["id"] for x in todo.open_items(proj)] == ["T-001", "T-002"]
    assert todo.items(proj)[0]["用户原话"] == "这个以后再做"
    assert cli.main(["todo", "done", "T-001"]) == 2 and cli.main(["todo", "drop", "T-002"]) == 2
    assert cli.main(["todo", "done", "T-001", "--result", "赢 2 个点，见 E020"]) == 0
    assert cli.main(["todo", "drop", "T-002", "--reason", "不公开了"]) == 0
    x, y = todo.items(proj)
    assert (x["state"], x["结果"], y["state"], y["理由"]) == ("已做", "赢 2 个点，见 E020", "不做了", "不公开了")
    assert cli.main(["todo", "done", "T-001", "--result", "x"]) == 2 and cli.main(["todo", "drop", "T-009", "--reason", "x"]) == 2
    assert todo.add(proj, "第三件", "x") == "T-003"            # 编号不重用
    capsys.readouterr()
    cli.main(["todo"])
    out = capsys.readouterr().out
    assert "T-003" in out and "T-001" not in out


def test_no_condition_reminds_weekly(proj):
    t = todo.add(proj, "补消融", "用户没要求")
    assert todo.due(proj) == []
    _age(proj, t, 8)
    now = time.time()
    assert "放了 8 天" in todo.reminders(proj, now)[0]
    assert todo.reminders(proj, now + 86400) == []            # 不天天念
    assert todo.reminders(proj, now + 7 * 86400)
    todo.change(proj, t, None, {"改期时间": dt.date.today().isoformat()})
    assert todo.due(proj) == []


def test_conditions(proj, monkeypatch):
    today = dt.date.today()
    a = todo.add(proj, "a", "x", remind=f"date:{today}")
    b = todo.add(proj, "b", "x", remind=f"date:{today + dt.timedelta(3)}")
    c = todo.add(proj, "c", "x", remind="stage:4")
    d = todo.add(proj, "d", "x", remind="exp:E012, first-result")
    assert [x["id"] for x, _, _ in todo.due(proj)] == [a]
    now = time.time()
    assert len(todo.reminders(proj, now)) == 1 and todo.reminders(proj, now + 3600) == [] and todo.reminders(proj, now + 86400)
    _age(proj, b, 10)
    assert b not in [x["id"] for x, _, _ in todo.due(proj)]   # 有条件的不按 7 天催
    _age(proj, b, 31)
    project.update_state(lambda st: st.__setitem__("stage", "4"), proj)
    monkeypatch.setattr(proposal, "all_proposals", lambda r: [(proj / "proposals" / "E012.md", {"status": "failed"}, {})])
    assert [x["id"] for x, _, _ in todo.due(proj)] == [a, b, c, d]


@pytest.mark.parametrize("bad", ["下周", "date:2027-13-01", "stage:9", "exp:", "first-result:1"])
def test_bad_condition(proj, bad):
    with pytest.raises(ARError):
        todo.add(proj, "a", "b", remind=bad)
    assert todo.items(proj) == []


def test_user_edits_by_hand(proj):
    p = proj / todo.FILE
    p.write_text(p.read_text(encoding="utf-8").replace("## 条目", "- 换个骨干网络试试\n\n## 条目"), encoding="utf-8")
    assert todo.notes(proj) == ["换个骨干网络试试"]
    assert any("没整理" in x for x in todo.summary(proj))
    p.write_text(p.read_text(encoding="utf-8") + "\n### T-001 [待做] 手写的\n我随便写的一段\n- 提醒条件：等老师回来\n", encoding="utf-8")
    assert "看不懂" in todo.due(proj)[0][1]                    # 写错条件也要提醒，不能悄悄漏掉
    todo.change(proj, "T-001", todo.DONE, {"结果": "好了"})
    t = p.read_text(encoding="utf-8")
    assert "我随便写的一段" in t and "- 结果：好了" in t and "换个骨干网络试试" in t


def test_shown_everywhere(proj, capsys):
    t = todo.add(proj, "确认许可证", "先跑主线", remind="stage:intro")
    assert any("确认许可证" in x for x in preflight.status(proj))
    assert cli.main(["patrol"]) == 0
    assert "[待做] " + t in capsys.readouterr().out
    ho = session.handoff_new(proj, "11111111-2222-3333-4444-555555555555")
    assert "确认许可证" in ho.read_text(encoding="utf-8")
    assert cli.main(["handoff", "resume", ho.stem]) == 0
    assert "该问用户要不要做了：" + t in capsys.readouterr().out


def test_wait_for_moment_program_cannot_see(proj, capsys):
    """用户说"等服务器修好再做"：程序看不出来，每天让主力判断一次。"""
    t = todo.add(proj, "在大卡上跑大模型版", "显卡查询坏了", said="等服务器修好再跑", when="服务器修好")
    now = time.time()
    r = todo.reminders(proj, now)
    assert len(r) == 1 and "说好等到「服务器修好」" in r[0]
    assert todo.reminders(proj, now + 3600) == [] and todo.reminders(proj, now + 86400)
    assert any("等时机" in x for x in todo.summary(proj))
    _age(proj, t, 31)
    assert "还要不要做" in todo.due(proj)[0][1]
    todo.change(proj, t, None, {"提醒条件": "stage:5", "改期时间": dt.date.today().isoformat()})
    assert todo.due(proj) == []                               # 程序能看出来的，没到就不提


def test_nudge_when_user_talks(proj):
    import json
    from ar import hook_agy_session, hook_session
    sid = "11111111-2222-3333-4444-555555555555"
    p = {"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(proj), "prompt": "继续"}
    assert hook_session.handle(p) is None
    t = todo.add(proj, "问老师要数据", "他出差", when="老师回来")
    project.update_state(lambda st: st.__setitem__("mode", "sleep"), proj)
    assert hook_session.handle(p) is None                     # 夜里不打扰，也不占掉当天那一次
    project.update_state(lambda st: st.__setitem__("mode", "day"), proj)
    d = json.loads(hook_session.handle(p))["hookSpecificOutput"]
    assert d["hookEventName"] == "UserPromptSubmit" and t in d["additionalContext"]
    assert hook_session.handle(p) is None                     # 一天一次
    (proj / todo.STAMP).unlink()
    q = {"conversationId": sid, "cwd": str(proj), "lastUserInput": "继续"}
    assert hook_agy_session.handle({**q, "invocationNum": 3}) == {}
    assert t in str(hook_agy_session.handle({**q, "invocationNum": 0}))
