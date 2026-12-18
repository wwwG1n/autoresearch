"""审查（step2b）里实测出的绕过和误杀，逐条固化成回归用例。"""
import os
import subprocess
import sys

import pytest

from ar import locks, project
from ar.common import ARError
from ar.hook_pretooluse import decide
from test_locks import _p, proj  # noqa: F401  复用同一个项目夹具

BLOCK = [
    # 多行、控制流、标点粘连、命令替换
    "echo hi\nrm -rf eval",
    "cd eval\necho 1 > metric.py",
    "echo bad > LOCKS.yaml\necho done",
    "git status\ngit reset --hard HEAD~1",
    "echo hi\nar unlock eval --reason x",
    "if true; then rm -rf eval; fi",
    "for i in 1; do rm -rf eval; done",
    "{ rm -rf eval; }",
    "! rm -rf eval",
    "(echo hi); rm -rf eval",
    "(echo hi)|tee eval/metric.py",
    "(echo hi)>eval/metric.py",
    "echo hi;>eval/metric.py",
    'echo "$(rm -rf eval)"',
    "echo `rm -rf eval`",
    # 参数变体
    "cp src/model.py eval/metric.py 2>&1",
    "cp src/model.py eval/metric.py 1>/dev/null",
    "cp -t eval src/model.py",
    "cp -T src/model.py eval/metric.py",
    "cp --target-directory=eval src/model.py",
    "cp /tmp/b/split.json configs/",
    "cp -r backup/. configs",
    "perl -pi -e 's/1/2/' eval/metric.py",
    "sed --in-place=.bak 's/1/2/' eval/metric.py",
    "sed -i -e 's/1/2/' -e 's/3/4/' eval/metric.py",
    "patch -p1 -i fix.patch",
    "exec 3<> eval/metric.py",
    "env -u FOO rm -rf eval",
    "echo eval/metric.py | xargs rm",
    "rm -rf {eval,runs}",
    "rm -rf ev*/*.py",
    "rm -rf ..",
    "echo x > configs/$f",
    "ln -s ../eval/metric.py src/alias.py",
    "ln eval/metric.py src/alias.py",
    "find . -name '*.py' -delete",
    "find eval -exec rm {} +",
    "black .",
    "python -m black eval",
    # git
    "git checkout -b exp2 HEAD~1",
    "git checkout HEAD -- :/eval/metric.py",
    "git --work-tree . reset --hard HEAD~1",
    "cd eval && git -C .. status && echo bad > metric.py",
    # 嵌套 shell 和内联代码
    "bash -lc 'rm -rf eval'",
    'powershell "Remove-Item -Recurse eval"',
    "bash <<EOF\nrm -rf eval\nEOF",
    "cd eval && python -c \"open('metric.py','w').write('x')\"",
    "python -c \"import shutil; shutil.rmtree('configs')\"",
    "python -c \"from pathlib import Path; Path('eval/metric.py').write_text('x')\"",
    "python -c \"p='eval/metric.py'; open(p,'w').write('x')\"",
    "python -c \"import os; os.system('rm -rf eval')\"",
    "python - <<'EOF'\nopen('eval/metric.py','w').write('x')\nEOF",
    "python -u -m ar unlock eval --reason x",
    "ar lock rewitness",
]

ALLOW = [
    # 注释、引号、heredoc、条件表达式
    "# don't overwrite\npython train.py",
    "git status # don't commit yet",
    'grep "foo\\\\" src/model.py',
    "git commit -m 'don'\\''t break'",
    "echo don\\'t",
    "cat << 'EOF' > src/note.md\nIt's fine\nEOF",
    "cat << 'EOF' > src/a.py\nif x > $y:\n    rm -rf eval\nEOF",
    '[[ "$a" > "$b" ]] && echo yes',
    "(( i > n )) && echo yes",
    "echo '>' eval/metric.py",
    # 目录作用域、循环变量
    "(cd eval && python metric.py) > runs/eval.log",
    "git -C eval status && echo ok > runs/out.txt",
    "for seed in 0 1 2; do python train.py --seed $seed > runs/s_${seed}.log 2>&1; done",
    "CUDA_VISIBLE_DEVICES=0 timeout 10 python train.py",
    # 内联 Python：读锁定、写别处
    "python -c \"s = open('eval/metric.py').read(); print(s.replace('1', '2'))\"",
    "python -c \"d = {'eval': 1}; print(d.copy())\"",
    "python -c \"open('runs/eval/out.txt', 'w').write('ok')\"",
    "python -c \"from eval import metric; open('runs/out.txt', 'w').write(str(metric.f()))\"",
    "python - <<'EOF'\nprint(open('eval/metric.py').read())\nEOF",
    # 普通文件操作
    "mkdir -p configs",
    "cp /tmp/new.yaml configs/",
    "mv runs/a runs/b",
    "rm -f $TEMP/ar_x.txt",
    "sed -i -e 's/^a/b/' -e 's/c$/d/' src/model.py",
    "find . -name '*.py' | xargs grep foo",
    "find runs/old -name '*.tmp' -delete",
    "black src",
    "black --check .",
    "git clean -n",
    "git restore --staged .",
]


def run(proj, cmd, tool="Bash"):
    return decide(_p(tool, proj, command=cmd))


@pytest.mark.parametrize("cmd", BLOCK)
def test_blocks(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)), cmd


@pytest.mark.parametrize("cmd", ALLOW)
def test_allows(proj, cmd):
    assert decide(_p("Bash", proj, command=cmd)) is None, cmd


@pytest.mark.parametrize("cmd", [
    "[IO.File]::WriteAllText('eval/metric.py', 'bad')",
    r"Copy-Item -Destination eval\metric.py -Path src\model.py",
    r"Remove-Item src\a.py, eval",
    "if (Test-Path eval) { Remove-Item -Recurse eval }",
    r"'x' | Out-File eval\metric.py",
    "robocopy src eval metric.py",
    r"New-Item -ItemType Junction -Path src\a -Target eval",
    r"Get-Content src\a.py | Tee-Object eval\metric.py",
    "powershell -enco ZQBj",
])
def test_powershell_blocks(proj, cmd):
    assert decide(_p("PowerShell", proj, command=cmd)), cmd


@pytest.mark.parametrize("cmd", [
    r'Set-Content src\note.txt "loss=$x"',
    r"Set-Content src\note.txt eval",
    r"Set-Content runs\note.txt STATE.yaml",
    "Get-ChildItem eval 2>$null",
    r"$x = Get-Content eval\metric.py; $x.Length",
    "Get-ChildItem runs | ForEach-Object { $_.Name }",
    r"New-Item -ItemType Directory -Force runs\r9 | Out-Null",
])
def test_powershell_allows(proj, cmd):
    assert decide(_p("PowerShell", proj, command=cmd)) is None, cmd


@pytest.mark.parametrize("cmd,ok", [
    ("cd eval && rm -f metric.py", False),
    ("rm -rf /workspace/proj/eval", False),
    ("cd ~/autoresearch/demo && echo 1 > eval/metric.py", False),
    ("cd ~/autoresearch/demo && python train.py > runs/r1/log.txt 2>&1", True),
])
def test_remote(proj, cmd, ok):
    res = decide(_p("mcp__remote-ssh__ssh_exec", proj, command=cmd, host="gpu2"))
    assert (res is None) == ok, res


# ---------- 链接和特殊路径 ----------
def _link_dir(link, target):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link)


def test_links_resolved(proj, monkeypatch):
    _link_dir(proj / "src" / "alias", proj / "eval")
    assert decide(_p("Write", proj, file_path="src/alias/metric.py"))
    assert decide(_p("Bash", proj, command="echo bad > src/alias/metric.py"))
    j = proj.parent / "junc"
    _link_dir(j, proj)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(j))
    assert decide(_p("Write", j, file_path=str(j / "eval" / "metric.py")))
    assert decide(_p("Bash", j, command="rm -rf eval"))


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径")
def test_extended_prefix(proj):
    assert decide(_p("Write", proj, file_path="\\\\?\\" + str(proj / "eval" / "metric.py")))


def test_home_expanded(proj):
    assert decide(_p("Write", proj, file_path="~/.claude/settings.json"))


# ---------- 检查点 ----------
@pytest.mark.parametrize("cmd", [
    'D=eval; cd $D; echo x > m.py',                     # 目录不确定，相对写入要拦
    "cd runs | cat; echo x > eval/metric.py",
    "python -c \"import shutil; shutil.copy('runs/metric.py', 'eval')\"",
    "python -c \"import shutil; shutil.copy(src, 'eval')\"",
    "cd runs && cd - && rm eval/metric.py",
    "pushd runs; popd; rm eval/metric.py",
])
def test_blocks_round3(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert run(proj, cmd), cmd


@pytest.mark.parametrize("cmd", [
    "Get-ChildItem eval | Remove-Item -Recurse",
    "'eval/metric.py' | Set-Content",
    "Set-Content -Path runs/a.txt,eval/metric.py -Value x",
    "Set-Content runs/a.txt, eval/metric.py x",
    "Push-Location runs; Pop-Location; Remove-Item eval/metric.py",
])
def test_powershell_blocks_round3(proj, cmd):
    assert run(proj, cmd, "PowerShell"), cmd


@pytest.mark.parametrize("cmd", [
    'cd "$D" && python train.py && cat log.txt',        # 只读或不写相对路径
    'cd "$D"; echo x > /tmp/out.txt',
    "cd runs && echo x > a.log && cd .. && echo y > runs/b.log",
    "python -c \"import shutil; shutil.copy('a.txt', 'runs')\"",
])
def test_allows_round3(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert not run(proj, cmd), run(proj, cmd)


@pytest.mark.parametrize("cmd,expect", [
    ("black src", True), ("echo '{}' > configs/a.json", True), ("rm src/*.py", True), ("rm -rf src/old", True),
    ("echo '{}' > runs/a.json", False), ("rm -rf runs/old", False), ("ls src", False)])
def test_checkpoint_scope(proj, monkeypatch, cmd, expect):
    (proj / "src" / "old").mkdir(parents=True, exist_ok=True)
    calls = []
    monkeypatch.setattr(project, "git_checkpoint", lambda *a, **k: calls.append(a))
    assert not run(proj, cmd)
    assert bool(calls) == expect


def test_command_writing_code_checkpoints(proj):
    (proj / "src" / "model.py").write_text("x=5\n")
    assert decide(_p("Bash", proj, command="sed -i 's/5/6/' src/model.py")) is None
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=proj, capture_output=True,
                         text=True, encoding="utf-8")
    assert "用命令改代码前" in log.stdout


def test_checkpoint_failure_denies(proj, monkeypatch):
    def boom(*a):
        raise ARError("x")
    monkeypatch.setattr(project, "git_checkpoint", boom)
    assert "检查点" in decide(_p("Edit", proj, file_path="src/model.py"))


def test_parallel_checkpoints(proj):
    from concurrent.futures import ThreadPoolExecutor
    (proj / "src" / "model.py").write_text("x=7\n")
    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda _: decide(_p("Edit", proj, file_path="src/model.py")), range(4)))
    assert res == [None] * 4


# ---------- locks ----------
def _tty(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)


def test_unlock_refuses_when_suspicious(proj, monkeypatch):
    with open(proj / "LOCKS.yaml", "a", encoding="utf-8") as f:
        f.write("# x\n")
    _tty(monkeypatch)
    with pytest.raises(ARError, match="可疑"):
        locks.unlock(proj, "eval", "r")


def test_rewitness_by_human(proj, monkeypatch):
    locks.witness_path(proj).unlink()
    with pytest.raises(ARError):
        locks.rewitness(proj)
    _tty(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    locks.rewitness(proj)
    assert locks.verify(proj) == []


def test_verify_survives_broken_files(proj):
    locks.witness_path(proj).write_text("")
    assert any("见证" in p for p in locks.verify(proj))
    (proj / "LOCKS.yaml").unlink()
    assert any("不见了" in p for p in locks.verify(proj))


def test_new_project_missing_witness_is_reported(tmp_path):
    root = project.init_project(tmp_path / "q", "demo")
    assert locks.verify(root) == []
    locks.witness_path(root).unlink()
    assert locks.verify(root)


def test_verify_detects_dir_swapped_for_link(proj):
    (proj / "eval").rename(proj.parent / "eval_real")
    _link_dir(proj / "eval", proj.parent / "eval_real")
    assert any("链接" in p for p in locks.verify(proj))


def test_lock_dir_with_dir_link_refused(proj):
    _link_dir(proj / "data_splits" / "shared", proj / "src")
    with pytest.raises(ARError, match="链接"):
        locks.add(proj, ["data_splits"], "x")


@pytest.mark.skipif(os.name != "nt", reason="Windows 大小写")
def test_add_uses_disk_case(proj):
    locks.add(proj, ["DATA_SPLITS"], "x")
    assert "data_splits" in locks.locked_paths(proj) and locks.verify(proj) == []


# ---------- Gemini 第三轮（step2c）实测出的问题 ----------
def _git(root, *a):
    return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, encoding="utf-8", check=True).stdout


@pytest.mark.parametrize("cmd,expect", [
    ("git checkout -- src/model.py", "v2"), ("git restore src/model.py", "v2"),
    ("git checkout HEAD~1 -- src/model.py", "v1")])
def test_rollback_not_broken_by_checkpoint(proj, cmd, expect):
    f = proj / "src" / "model.py"
    for v in ("v1", "v2"):
        f.write_text(v, encoding="utf-8")
        project.git_checkpoint(proj, v)
    head = _git(proj, "rev-parse", "HEAD")
    f.write_text("dirty", encoding="utf-8")
    assert run(proj, cmd) is None
    subprocess.run(cmd.split(), cwd=proj, check=True, capture_output=True)
    assert f.read_text(encoding="utf-8") == expect and _git(proj, "rev-parse", "HEAD") == head
    ref = _git(proj, "for-each-ref", "--format=%(refname)", "refs/ar/backup").split()[-1]
    assert _git(proj, "show", f"{ref}:src/model.py") == "dirty"     # 脏改动有备份


def py(code):
    return f'python -c "{code}"'


@pytest.mark.parametrize("cmd", [
    "git commit -m \"$(cat <<'EOF'\nFix lr\n\nDon't decay (before warmup.\n1) a\nEOF\n)\"",
    py("from eval import metric; seed = 42; open(f'runs/s_{seed}.txt', 'w').write(str(metric.f()))"),
    py("import json, os; d = json.load(open('eval/metric.py')); open(os.path.join('runs', 'a.json'), 'w')"),
    py("from pathlib import Path; p = Path('runs/r1'); p.mkdir(); (p / 'a.txt').write_text('eval=0.9')"),
    py("df = df.rename(columns={'eval': 'score'}); s = s.replace('eval/metric.py', 'x')"),
    "tar -czf runs/b.tar.gz -C eval .", "git restore -S .", "tar -tf a.tar", "unzip -l a.zip",
    "mkdir -p runs/x && tar -xf a.tar -C runs/x",
    "cat <<'EOF' > runs/note.txt\n$(rm -rf eval)\nEOF",
])
def test_allows_gemini3(proj, cmd):
    assert run(proj, cmd) is None, run(proj, cmd)


@pytest.mark.parametrize("cmd", [
    "echo \"$(cat <<'EOF'\n1)\nEOF\nrm -rf eval)\"",
    "cat <<EOF > runs/note.txt\n$(rm -rf eval)\nEOF",
    "bash -euo pipefail <<'EOF'\nrm -rf eval\nEOF",
    py("import os; os.chdir('eval'); open('metric.py', 'w').write('x')"),
    py("import subprocess; subprocess.run(['rm', '-f', 'metric.py'], cwd='eval')"),
    py("from os import remove; remove('eval/metric.py')"),
    py("from subprocess import run; run(['rm', '-rf', 'eval'])"),
    py("from pathlib import Path; p = Path('src/model.py'); p.replace('eval/metric.py')"),
    py("from pathlib import Path; p = Path('eval/metric.py'); p.replace('runs/x.py')"),
    py("import numpy as np; np.save('eval/x.npy', [1])"), py("import torch; torch.save({}, 'eval/x.pt')"),
    py("import tarfile; tarfile.open('eval/a.tar', 'w:gz')"),
    "tar -xf backup.tar", "unzip backup.zip", "tar -xf b.tar -C eval", "tar -czf eval/b.tar.gz src",
    "curl --output=eval/metric.py http://x", "patch -p1 -d eval -i ../f.patch metric.py",
    "patch -o eval/metric.py src/model.py", "env -C eval rm -f metric.py", "conda run --cwd eval rm -f metric.py",
    "rm -rf ../*", "rm -rf ~/.cl*",
])
def test_blocks_gemini3(proj, cmd):
    assert run(proj, cmd), cmd


def test_powershell_outfile_case(proj):
    assert run(proj, "iwr https://example.com -outfile eval/metric.py", "PowerShell")


@pytest.mark.parametrize("cmd,ok", [
    ("cd /data/proj && mkdir -p runs/eval && echo 1 > runs/eval/out.txt", True),
    ("cd /data/proj && rm -rf runs/old", True),
    ("cd /data/proj && rm -rf .", False), ("cd /data/proj && rm -rf .git", False),
    ("cd /data/proj && rm -rf ev*", False), ("cd /data/proj && echo x > eval/metric.py", False),
    ("cd /data/proj/eval && echo x > metric.py", False)])
def test_remote_after_cd(proj, cmd, ok):
    assert (run(proj, cmd, "mcp__remote-ssh__ssh_exec") is None) == ok, cmd


# ---------- Gemini 第三轮（step6）实测出的绕过 ----------
@pytest.mark.parametrize("cmd", [
    "echo bad > e\\val/metric.py",                        # bash 去掉反斜杠 → eval/metric.py
    "rm -rf e\\val",
    "echo bad > LOCKS.\\yaml",
    "echo $(( $(rm -rf eval) ))",
    "[[ $(rm -rf eval) == '' ]]",
    "(( $(rm -rf eval) ))",
    "cd runs && (cd foo); cd - && echo bad > eval/metric.py",
    "pushd runs && (pushd foo); popd && echo bad > eval/metric.py",
    "pushd runs; pushd; echo bad > eval/metric.py",
    "false && cd runs; echo bad > eval/metric.py",
    "cd nonexistent_dir; echo bad > eval/metric.py",
    "D=eval; git -C $D checkout -- metric.py",
    "cd runs && git --work-tree=.. checkout -- eval/metric.py",
    "cd eval && wget http://x/metric.py",
    "cd eval && curl -O http://x/metric.py",
    "wget -P configs http://x/split.json",
    "wget -Pconfigs http://x/split.json",
    "curl --output-dir . -O http://x/INNOVATION.md",
    "curl -oeval/metric.py http://x",
    "patch --output=eval/metric.py src/model.py",
    "patch -d eval -o metric.py src/model.py",
    "tar -cfeval/metric.py src",
    "tar xfC a.tar eval",
    "find . -exec echo {} \\; -exec rm -rf {} \\;",
    "find . -okdir rm {} \\;",
    "python -c \"import zipfile; zipfile.ZipFile('a.zip').extractall()\"",
    "python -c \"import tarfile; tarfile.open('a.tar').extractall('eval')\"",
])
def test_blocks_step6(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert decide(_p("Bash", proj, command=cmd)), cmd


def test_powershell_herestring_subexpression(proj):
    assert decide(_p("PowerShell", proj, command='$x = @"\n$(Remove-Item -Recurse eval)\n"@'))


@pytest.mark.parametrize("cmd", [
    "mkdir -p runs/x && cd runs/x && echo 1 > a.txt",    # 目录还不存在也不误杀
    "cd runs && echo 1 > a.txt",
    "python -c \"import pandas as pd; df = pd.read_csv('eval/metric.py'); df.rename({'a': 'b'})\"",
    "echo $((1+2)) > runs/n.txt",
    "wget -O runs/x.json http://x/y",
    "wget -P runs http://x/y.json",
    "tar -xf a.tar -C runs/new",
    "find runs -name '*.tmp' -exec rm {} \\;",
    "cd runs; pushd; echo 1 > a.txt",
])
def test_allows_step6(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert decide(_p("Bash", proj, command=cmd)) is None or "checkpoint" in str(decide(_p("Bash", proj, command=cmd))), cmd


# ---------- Gemini 第四轮（step7）实测出的绕过 ----------
@pytest.mark.parametrize("cmd", [
    "echo $((rm -rf eval); (echo 1))",
    "((rm -rf eval); (echo 1))",
    "cat <<EOF\n$(( $(rm -rf eval) ))\nEOF",
    "echo ${x:-$(rm -rf eval)}",
    "echo ${x:-`rm -rf eval`}",
    "[[ -r <(rm -rf eval) ]]",
    "if false; then true; cd runs; fi; echo bad > eval/metric.py",
    "for x in; do true; cd runs; done; echo bad > eval/metric.py",
    "false && { cd runs; }; echo bad > eval/metric.py",
    "false && { true; cd runs; }; echo bad > eval/metric.py",
    "false && cd runs; pushd; echo bad > eval/metric.py",
    "false && pushd runs; pushd src; popd; echo bad > eval/metric.py",
    "cd runs; cd nonexistent_dir; cd -; echo bad > eval/metric.py",
    "cd runs && false && cd src; cd -; echo bad > eval/metric.py",
    "cd eval && curl -sO http://x/metric.py",
    "cd eval && curl -LO http://x/metric.py",
    "curl -sLo eval/metric.py http://x/y",
    "wget -qO eval/metric.py http://x/y",
    "wget -qP eval http://x/metric.py",
    "wget -o eval/metric.py http://x/y",
    "curl --output-dir eval -o metric.py http://x/y",
    "find runs -maxdepth 0 -exec rm -rf eval \\;",
    "find . -exec perl -pi -e 's/1/2/' {} \\;",
    "patch -oeval/metric.py src/model.py",
    "patch -deval metric.py",
    "tar cbf 20 eval/metric.py src",
    "tar -cb 20 -f eval/metric.py src",
])
def test_blocks_step7(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert decide(_p("Bash", proj, command=cmd)), cmd


def test_remote_pushd_swap(proj):
    assert decide(_p("mcp__remote-ssh__ssh_exec", proj,
                     command="cd /data/proj/runs; pushd /data/proj; pushd; echo bad > ../eval/metric.py", host="gpu2"))


@pytest.mark.parametrize("cmd", [
    "echo $((1<<2)) > runs/n.txt",
    "echo $((a+b)) $((3*4))",
    "echo ${HOME:-/tmp} > runs/h.txt",
    "curl -sLo runs/x.json http://x/y",
    "curl -fsSL http://x/y | head",
    "curl -H 'Accept: x' -o runs/y.json http://x/y",
    "wget -qO- http://x/y | head",
    "if [ -d runs ]; then cd runs; fi; echo 1 > a.txt",
    "for f in runs/*.txt; do wc -l $f; done",
    "find runs -name '*.pyc' -exec rm {} \\;",
    "tar czf runs/a.tgz src",
    "patch -p1 --dry-run -i fix.diff",
])
def test_allows_step7(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    r = decide(_p("Bash", proj, command=cmd))
    assert r is None or "checkpoint" in str(r), (cmd, r)


# ---------- Gemini 第五轮（step8）：保守规则的误拦，以及嵌套块 ----------
@pytest.mark.parametrize("cmd", [
    "pushd runs && echo hi > log.txt && popd && echo done > runs/ok.txt",
    "pushd runs && popd && echo 1 > runs/a.txt",
    "mkdir -p runs/r1 && cd runs/r1 && echo hi > log.txt && cd - && echo done > runs/ok.txt",
    "mkdir -p runs/r1 && pushd runs/r1 && echo hi > log.txt && popd && echo done > runs/ok.txt",
    "if [ -d runs ]; then pushd runs; ls; popd; fi; echo ok > runs/a.txt",
    "if [ -d runs ]; then cd runs && ls && cd -; fi; echo done > runs/ok.txt",
    "for d in a b; do pushd runs; ls; popd; done; echo ok > runs/a.txt",
    "grep { src/train.py; pushd runs; popd; echo ok > runs/a.txt",
    "if (( n > $m )); then echo ok; fi",
    "for ((i=5; i>$k; i--)); do echo $i; done",
    "echo $((a > $b ? a : $b))",
    "echo $((100 >> $n))",
    "if (( n >=$m )); then echo ok; fi",
    "cd eval && if (( x > 0 )); then cat metric.py; fi",
    "(( rd = $n ))",
    'echo ${x:-"a\\"b"}',
])
def test_allows_step8(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    r = decide(_p("Bash", proj, command=cmd))
    assert r is None or "checkpoint" in str(r), (cmd, r)


def test_allows_step8_powershell(proj):
    (proj / "runs").mkdir(exist_ok=True)
    cmd = "if (Test-Path runs) { mkdir runs/x }; Push-Location runs; Pop-Location; Set-Content runs/a.txt ok"
    r = decide(_p("PowerShell", proj, command=cmd))
    assert r is None or "checkpoint" in str(r), r


def test_arith_readonly_no_checkpoint(proj):
    assert decide(_p("Bash", proj, command="echo $((a > src ? 1 : 0))")) is None


@pytest.mark.parametrize("cmd", [
    "if false; then if true; then true; fi; cd runs; fi; echo bad > eval/metric.py",
    "! if false; then true; cd runs; fi; echo bad > eval/metric.py",
    "echo $(( (rm -rf eval) ))x; echo $((rm -rf eval); (echo 1))",
    "true || { cd runs; }; echo bad > eval/metric.py",
])
def test_blocks_step8(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert decide(_p("Bash", proj, command=cmd)), cmd


# ---------- Gemini 第六轮（step9）：保留字后的命令组、候选目录覆盖所有检查、算术里的 <( >( ----------
@pytest.mark.parametrize("cmd", [
    "if true; then { rm -rf eval; }; fi",
    "for x in 1; do { rm -rf eval; }; done",
    "if false; then true; else { cp src/model.py eval/metric.py; }; fi",
    "! { rm -rf eval; }",
    "time { rm -rf eval; }",
    "time -p { rm -rf eval; }",
    "function f { rm -rf eval; }; f",
    "if true; then { ar unlock eval --reason x; }; fi",
    "if false; then { true; }; cd runs; fi; echo bad > eval/metric.py",
    "false && cd runs; git -C eval checkout -- metric.py",
    "false && cd runs; cp /tmp/split.json configs",
    "false && cd runs; python -c \"import os; os.chdir('eval'); open('metric.py','w').write('x')\"",
    "cd eval; false && cd ..; python -c \"x='metric'; open(x+'.py','w').write('x')\"",
])
def test_blocks_step9(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    assert decide(_p("Bash", proj, command=cmd)), cmd


@pytest.mark.parametrize("cmd", [
    "for ((i=0; i<(n>>$k); i++)); do echo $i; done",
    "if (( x>(n>>$k) )); then echo ok; fi",
    "if (( x<(a > $b ? a : $b) )); then echo ok; fi",
    "cd eval && for ((i=0; i<(n>>1); i++)); do cat metric.py; done",
    "grep } src/train.py; pushd runs; popd; echo ok > runs/a.txt",
    "f() { echo hi > runs/a.txt; }; f",
    "if true; then { echo hi > runs/a.txt; }; fi",
    "[ -d runs ] && cd runs; git status; cp ../src/model.py backup.py",
])
def test_allows_step9(proj, cmd):
    (proj / "runs").mkdir(exist_ok=True)
    r = decide(_p("Bash", proj, command=cmd))
    assert r is None or "checkpoint" in str(r), (cmd, r)
