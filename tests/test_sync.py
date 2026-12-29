"""档案柜和换设备：两台"电脑"（两个家目录）共用一台假服务器，服务器端脚本和 git 都真的跑。"""
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import fake_server
from ar import cli, hook_pretooluse, locks, project, records, remote, session, sync
from ar.common import ARError, load_yaml
from tests_fake import checked

SID = "11111111-2222-3333-4444-555555555555"


class World:
    def __init__(self, tmp, mp):
        self.tmp, self.mp, self.home = tmp, mp, tmp / "server"
        self.calls = fake_server.install(mp, self.home)

    def at(self, who):
        """换到另一台电脑：家目录、设备编号、见证副本都不一样。"""
        h = self.tmp / f"home_{who}"
        h.mkdir(exist_ok=True)
        self.mp.setattr(Path, "home", classmethod(lambda c: h))
        self.mp.setattr(sync, "HOME", h / ".autoresearch")
        self.mp.setattr(locks, "WITNESS_DIR", h / ".autoresearch" / "witness")
        self.mp.setattr(sync.socket, "gethostname", lambda: who)

    def vault(self):
        return self.home / "ar" / "demo.vault"

    def state(self):
        return json.loads((self.vault() / "state.json").read_text(encoding="utf-8"))

    def raw(self):
        return b"".join(p.read_bytes() for p in self.vault().rglob("*") if p.is_file())


def git(p, *a):
    return subprocess.run(["git", *a], cwd=p, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.at("A")
    root = w.root = project.init_project(tmp_path / "a" / "demo", "演示")
    (root / "src" / "train.py").write_text("lr = 1\n", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "小.csv").write_text("1,2\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=abc", encoding="utf-8")
    with open(root / ".gitignore", "a", encoding="utf-8") as f:
        f.write(".env\n")
    (root / "INNOVATION.md").write_bytes("主线\r\n目标\n".encode())   # 换行符混用，换电脑后字节也不能变
    (root / "plain.md").write_bytes("锁\r\n住\n".encode())
    locks.add(root, ["INNOVATION.md", "plain.md"], "HC1")
    log = tmp_path / "chat.jsonl"
    log.write_text(json.dumps({"type": "user", "message": {"content": "服务器密码Abc123XY，记得XYZZY"}}, ensure_ascii=False), encoding="utf-8")
    session.update_state(root, SID, lambda st: st.update(transcript=str(log)))
    (root / "handoff" / "records" / "HO-1").mkdir(parents=True)
    (root / "handoff" / "records" / ".gitignore").write_text("*\n")
    (root / "handoff" / "records" / "HO-1" / "main_001.md").write_text("私密交接PLUGH", encoding="utf-8")
    sync.setup(root, "srv", "ar", "柜子", True)
    monkeypatch.chdir(root)
    return w


def test_push_covers_everything_and_masks_passwords(w):
    r = sync.push(w.root)
    st = w.state()
    assert r["never"] == [".env"] and not r["ask"] and not r["notes"]
    assert {"data/小.csv", "handoff/records/HO-1/main_001.md", f"{sync.TRANSCRIPTS}/{SID}.jsonl"} <= set(st["files"])
    assert git(w.vault() / "repo.git", "rev-parse", "refs/ar/head") == git(w.root, "rev-parse", "HEAD") == st["head"]
    raw = w.raw()
    assert b"XYZZY" in raw and b"PLUGH" in raw and b"TOKEN=abc" not in raw and b"Abc123XY" not in raw
    again = sync.push(w.root)
    assert again["sent"] == 0 and w.state()["rev"] == 2


def test_switch_there_and_back(w):
    sync.push(w.root, release=True)
    with pytest.raises(ARError, match="另一台设备"):
        sync.push(w.root)
    w.at("B")
    b = w.tmp / "b" / "demo"
    notes = sync.clone("srv", "ar", "demo", b)
    assert notes == [] and locks.verify(b) == []              # 不用人确认
    for f in ("INNOVATION.md", "plain.md", "data/小.csv", "src/train.py", "handoff/records/HO-1/main_001.md"):
        assert (b / f).read_bytes() == (w.root / f).read_bytes(), f
    assert not (b / ".env").exists()
    assert "XYZZY" in "".join(records.parse(records.find_transcript(SID, "A 上的路径", b)))
    assert json.loads((b / ".claude/settings.json").read_text(encoding="utf-8"))["statusLine"]["command"].count(sys.executable.replace("\\", "/")) == 1
    (b / "src" / "train.py").write_text("lr = 2\n", encoding="utf-8")
    (b / "data" / "小.csv").write_text("3,4\n", encoding="utf-8")
    sync.push(b, release=True)
    w.at("A")
    assert sync.take(w.root) == []
    assert (w.root / "src" / "train.py").read_text(encoding="utf-8") == "lr = 2\n"
    assert (w.root / "data" / "小.csv").read_text(encoding="utf-8") == "3,4\n"
    assert sync.inactive(w.root) is None and git(w.root, "status", "--porcelain") == ""
    sync.push(w.root)


def test_changed_lock_list_is_not_trusted(w):
    """锁定清单被绕过工具改了：传上去也不会在另一台变成合法的。"""
    p = w.root / "LOCKS.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("HC1", "HC9"), encoding="utf-8")
    assert any("锁定不一致" in x for x in sync.push(w.root, release=True)["notes"])
    w.at("B")
    assert any("锁定不一致" in x for x in sync.clone("srv", "ar", "demo", w.tmp / "b"))


def test_takeover_without_release_just_works(w):
    sync.push(w.root)
    w.at("B")
    b = w.tmp / "b"
    assert any("没有先交出" in x for x in sync.clone("srv", "ar", "demo", b))
    w.at("A")
    assert "另一台设备" in sync.check_holder(w.root)
    for p in ({"tool_name": "Edit", "tool_input": {"file_path": str(w.root / "src/train.py")}},
              {"tool_name": "Bash", "tool_input": {"command": "echo 1 > src/train.py"}}):
        assert "另一台设备" in hook_pretooluse.decide({**p, "cwd": str(w.root), "session_id": SID})
    assert hook_pretooluse.decide({"tool_name": "Bash", "tool_input": {"command": "cat src/train.py"}, "cwd": str(w.root), "session_id": SID}) is None
    assert cli.main(["patrol"]) == 2 and cli.main(["sync", "status"]) == 0
    assert "另一台设备" in session.on_session_start(w.root, {"session_id": SID, "source": "startup"})


def _apart(w):
    """A 没交出，B 接走并改了；A 之后又改了。"""
    sync.push(w.root)
    w.at("B")
    b = w.tmp / "b"
    sync.clone("srv", "ar", "demo", b)
    return b


def test_diverged_merges_by_itself(w):
    b = _apart(w)
    (b / "b.txt").write_text("B", encoding="utf-8")
    project.update_state(lambda s: s["history"].append({"x": "B"}), b)
    sync.push(b, release=True)
    w.at("A")
    (w.root / "a.txt").write_text("A", encoding="utf-8")
    project.update_state(lambda s: s["history"].append({"x": "A"}), w.root)
    (w.root / "data" / "小.csv").write_text("A改的\n", encoding="utf-8")
    assert any("自动合并" in x for x in sync.take(w.root))
    assert (w.root / "a.txt").exists() and (w.root / "b.txt").exists() and locks.verify(w.root) == []
    assert (w.root / "data" / "小.csv").read_text(encoding="utf-8") == "A改的\n"
    assert project.load_state(w.root)["history"][-1] == {"x": "B"}
    sync.push(w.root)


def test_same_line_changed_agent_merges(w):
    b = _apart(w)
    (b / "src" / "train.py").write_text("lr = 2\n", encoding="utf-8")
    sync.push(b, release=True)
    w.at("A")
    (w.root / "src" / "train.py").write_text("lr = 3\n", encoding="utf-8")
    rev = w.state()["rev"]
    for _ in range(2):                                        # 没合完再运行也不会把冲突标记当成结果
        with pytest.raises(ARError, match="src/train.py"):
            sync.take(w.root)
    assert w.state()["rev"] == rev and sync.inactive(w.root) is None
    assert "还没合完" in sync.auto(w.root, force=True)
    assert hook_pretooluse.decide({"tool_name": "Edit", "tool_input": {"file_path": str(w.root / "src/train.py")}, "cwd": str(w.root), "session_id": SID}) is None
    with pytest.raises(ARError, match="冲突还没合完"):         # 改代码前的自动提交也不会蒙混过去
        sync.take(w.root)
    (w.root / "src" / "train.py").write_text("lr = 2.5\n", encoding="utf-8")
    sync.take(w.root)
    sync.push(w.root)
    assert git(w.vault() / "repo.git", "show", "refs/ar/head:src/train.py") == "lr = 2.5"


def test_unused_branch_changed_on_both(w):
    git(w.root, "branch", "side")
    b = _apart(w)
    for r, who in ((b, "B"), (w.root, "A")):
        c = git(r, "commit-tree", "side^{tree}", "-p", "side", "-m", who)
        git(r, "update-ref", "refs/heads/side", c)
    sync.push(b, release=True)
    w.at("A")
    assert any("side-other-" in x for x in sync.take(w.root))
    sync.push(w.root)


def test_both_changed_file_keeps_both(w):
    sync.push(w.root)
    w.at("B")
    b = w.tmp / "b"
    sync.clone("srv", "ar", "demo", b)
    (b / "data" / "小.csv").write_text("B\n", encoding="utf-8")
    sync.push(b, release=True)
    w.at("A")
    (w.root / "data" / "小.csv").write_text("A\n", encoding="utf-8")
    assert any("两边都改过" in x for x in sync.take(w.root))
    assert (w.root / "data" / "小.csv").read_text(encoding="utf-8") == "A\n" and (w.root / "data" / "小.csv.from-B").read_text(encoding="utf-8") == "B\n"


def test_big_things_are_asked(w, monkeypatch):
    monkeypatch.setattr(sync, "BIG", 1000)
    (w.root / "data" / "img").mkdir()
    for i in range(3):
        (w.root / "data" / "img" / f"{i}.bin").write_bytes(b"x" * 400)
    r = sync.push(w.root)
    assert [k for k, _ in r["ask"]] == ["data/"] and "data/img/0.bin" not in w.state()["files"]
    c = load_yaml(w.root / sync.CONF)
    c["include"] = ["data/img"]
    sync.save_yaml(w.root / sync.CONF, c)
    r = sync.push(w.root)
    assert "data/img/0.bin" in w.state()["files"] and "data/小.csv" not in w.state()["files"] and [k for k, _ in r["ask"]] == ["data/"]


def test_large_file_in_chunks_and_resume(w, monkeypatch):
    monkeypatch.setattr(sync, "BATCH", 1000)
    big = bytes(range(256)) * 10
    (w.root / "data" / "big.bin").write_bytes(big)
    real, n = sync._call, []

    def flaky(c, d, pid, op, *a, **k):
        if op == "part":
            n.append(a[1])
            if len(n) == 2:
                raise ARError("断线")
        return real(c, d, pid, op, *a, **k)
    monkeypatch.setattr(sync, "_call", flaky)
    with pytest.raises(ARError, match="断线"):
        sync.push(w.root)
    assert not (w.vault() / "state.json").exists()            # 半套不算数
    sync.push(w.root, release=True)
    assert n == [0, 1000, 1000, 2000]                         # 接着传，不重头来
    w.at("B")
    sync.clone("srv", "ar", "demo", w.tmp / "b")
    assert (w.tmp / "b" / "data" / "big.bin").read_bytes() == big


def test_file_changing_while_uploading(w, monkeypatch):
    p, real = w.root / "data" / "小.csv", sync._upload

    def grow(*a):
        p.write_text("变了\n", encoding="utf-8")
        return real(*a)
    monkeypatch.setattr(sync, "_upload", grow)
    sync.push(w.root)
    assert "data/小.csv" not in w.state()["files"]
    monkeypatch.setattr(sync, "_upload", real)
    sync.push(w.root)
    assert "data/小.csv" in w.state()["files"]


def test_secret_in_history_blocks(w):
    (w.root / "id_rsa").write_text("k", encoding="utf-8")
    project.git_checkpoint(w.root, "x")
    (w.root / "id_rsa").unlink()
    project.git_checkpoint(w.root, "y")
    with pytest.raises(ARError, match="密钥"):
        sync.push(w.root)
    assert not (w.vault() / "state.json").exists() and b"id_rsa" not in w.raw()


def test_other_projects_vault_untouched(w):
    sync.push(w.root)
    other = project.init_project(w.tmp / "x" / "demo", "另一个")
    sync.setup(other, "srv", "ar", None, False)
    before = w.state()
    with pytest.raises(ARError, match="另一个项目"):
        sync.push(other)
    assert w.state() == before


def test_not_enough_disk(w, monkeypatch):
    real = sync._call
    monkeypatch.setattr(sync, "_call", lambda c, d, p, op, *a, **k: json.dumps({**json.loads(real(c, d, p, op, *a, **k)), "free": 1}).encode()
                        if op == "init" else real(c, d, p, op, *a, **k))
    with pytest.raises(ARError, match="磁盘不够"):
        sync.push(w.root)


def test_auto_never_raises_and_reminds(w, monkeypatch):
    assert "第一次" in sync.auto(w.root)
    sync.push(w.root)
    assert sync.auto(w.root) is None                          # 刚传过
    assert "已传到" in sync.auto(w.root, force=True)
    (w.root / "data" / "b.bin").write_bytes(b"x" * 5000)
    monkeypatch.setattr(sync, "AUTO_BYTES", 1000)
    assert "较大的文件没传" in sync.auto(w.root, force=True)
    monkeypatch.setattr(remote, "ssh", lambda *a, **k: (_ for _ in ()).throw(ARError("连不上")))
    assert "没传成" in sync.auto(w.root, force=True)
    (w.root / sync.CONF).unlink()
    (sync.HOME / "vault.yaml").unlink()
    assert "还没指定" in sync.auto(w.root)


def test_deleted_kept_for_a_while_and_garbage_cleaned(w):
    sync.push(w.root)
    sha = w.state()["files"]["data/小.csv"]["blob"]
    (w.root / "data" / "小.csv").unlink()
    sync.push(w.root)
    sync.push(w.root)
    assert (w.vault() / "blobs" / sha[:2] / sha).exists() and "data/小.csv" in w.state()["gone"]


def test_exempt_and_foreign_chats_not_uploaded(w):
    d = Path.home() / ".claude" / "projects" / sync.re.sub(r"[^A-Za-z0-9]", "-", str(w.root))
    d.mkdir(parents=True)
    for sid, cwd in (("aaaaaa", w.root), ("bbbbbb", w.tmp / "别的项目"), ("cccccc", w.root)):
        (d / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(cwd)}), encoding="utf-8")
    (w.root / ".claude" / "ar_exempt.json").write_text('{"cccccc": {}}', encoding="utf-8")
    assert set(sync.transcripts(w.root)) == {SID, "aaaaaa"}


def _handoff(w):
    p = session.handoff_new(w.root, SID)
    x = p.read_text(encoding="utf-8")
    for s in session.AGENT_SECTIONS:
        x = x.replace(f"## {s}\n\n{session.PLACEHOLDER}", f"## {s}\n\n内容：{s}")
    x = x.replace("内容：卡点", "登录密码: Zxc456vv 内容：卡点")
    p.write_text(x.replace(session.PLACEHOLDER, "概要，密码Qwe789zz"), encoding="utf-8")
    assert cli.main(["sync", "release", "--handoff", p.stem]) == 2      # 没二次确认有没有遗漏，不能换设备
    checked(w.root, p.stem)
    session.handoff_ready(w.root, SID, p.stem)
    return p.stem


def test_release_gives_prompt(w, capsys, monkeypatch):
    assert cli.main(["sync", "release"]) == 2                 # 没写交接单不能交出
    ho = _handoff(w)
    capsys.readouterr()
    assert cli.main(["sync", "release", "--handoff", ho]) == 0
    out = capsys.readouterr().out
    for s in session.AGENT_SECTIONS:
        assert f"内容：{s}" in out
    assert "ar sync clone demo" in out and "--ssh srv --root ar" in out and f"--handoff {ho}" in out and "Zxc456vv" not in out
    assert "git pull --ff-only" in out and "autoresearch-ar" in out and "装过就跳过" not in out      # 装过旧版也要先更新
    assert str(w.root) not in out.split("# 交接提示词", 1)[1]    # 新电脑上没有的本机路径不出现
    w.at("B")
    opened = []
    monkeypatch.setattr(session, "open_terminal", lambda root, cmd, *a: opened.append((root, cmd)))
    monkeypatch.setattr(session, "shutil", types.SimpleNamespace(which=lambda x: x))
    assert cli.main(["sync", "clone", "demo", str(w.tmp / "c"), "--ssh", "srv", "--root", "ar", "--handoff", ho]) == 0
    assert opened == [((w.tmp / "c").resolve(), ["claude", f"/ar-resume {ho}"])]
    assert ho in session.handoff_resume(w.tmp / "c", ho).name


@pytest.mark.parametrize("text,gone", [("u@h密码Rnd0mTest55，从", "Rnd0mTest55"), ('\\"password\\": \\"abc123456\\"', "abc123456"), ("口令是 q1w2e3r4", "q1w2e3r4"),
                                       ("key sk-abcdefghijklmnop1234", "sk-abcdefghijklmnop1234"), ("API_KEY=zzzzzzzz9", "zzzzzzzz9")])
def test_mask(text, gone):
    assert gone not in sync.mask(text) and sync.MASK in sync.mask(text)


@pytest.mark.parametrize("text", ["密码不要问用户", "password authentication failed", "max_tokens=1000", "lr = 0.0001"])
def test_mask_leaves_normal_text(text):
    assert sync.mask(text) == text


def test_cli_walk(w, capsys):
    assert cli.main(["sync", "push"]) == 0
    sync.push(w.root, release=True)
    assert cli.main(["sync", "list"]) == 0
    out = capsys.readouterr().out
    assert "已交出，可以接手" in out and "演示" in out
    w.at("B")
    assert cli.main(["sync", "clone", "demo", str(w.tmp / "c"), "--ssh", "srv", "--root", "ar"]) == 0
    w.mp.chdir(w.tmp / "c")
    assert cli.main(["sync", "status"]) == 0
