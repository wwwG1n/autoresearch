"""找 idea：主 agent 和每个协作 agent 各出两个互相看不到的子 agent，一个自由找，一个按思维链找。

- ar idea new --field "…"   按用户填的情况生成两份提示词，建 ideas/IDEA-…/
- ar idea run <编号>        并行派出所有协作 agent（每家两份），各自在项目外的空文件夹里、用全新上下文
- ar idea status <编号>     哪几份齐了、哪几份缺、为什么
主 agent 自己的两份由它用子 agent 工具跑，原文存成 <主力>_free.md / <主力>_chain.md。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import quota
from .common import ARError, find_project_root, load_yaml, now_iso

PROMPTS = Path(__file__).resolve().parent / "prompts"
KINDS = {"free": "自由找", "chain": "按思维链找"}
FIELDS = ["field", "pain", "metric", "source", "avoid", "limits"]          # 对应模板第 1～6 项
TIMEOUT = 5400
MIN_LEN = 400
AGY_FETCH = r"command(regex:^ar fetch https?://[A-Za-z0-9._~:/?#%=+,@-]+$)"
AGY_NOTE = "\n\n（工具说明：打开网页用命令 `ar fetch <网址>`，它会打印网页正文；一次只运行这一条，不加引号和管道。其他命令不可用。报告直接写在回答里。）\n"
ID_RE = re.compile(r"IDEA-\d{8}-\d{6}")


def fill(text: str, vals: dict) -> str:
    """把「我的情况」六项里的【…】换成用户填的；没填的写"（没填）"，其余一字不动。"""
    for i, k in enumerate(FIELDS, 1):
        v = re.sub(r"\s+", " ", vals.get(k) or "").strip() or "（没填）"
        text, n = re.subn(rf"(?m)^({i}\. \*\*.+?\*\*：)【.*】$", lambda m: m.group(1) + v, text, count=1)
        if n != 1:
            raise ARError(f"提示词模板第 {i} 项的格式变了，找不到要填的位置")
    return text


def folder(root: Path, iid: str) -> Path:
    if not ID_RE.fullmatch(iid or "") or not (root / "ideas" / iid / "meta.json").is_file():
        raise ARError(f"没有找 idea 的记录 {iid!r}")
    return root / "ideas" / iid


def new(root: Path, vals: dict) -> Path:
    if not (vals.get("field") or "").strip():
        raise ARError("第 1 项「我研究什么」必填，先问用户")
    texts = {k: fill((PROMPTS / f"idea_{k}.md").read_text(encoding="utf-8"), vals) for k in KINDS}
    d = root / "ideas" / ("IDEA-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    d.mkdir(parents=True)
    for k, t in texts.items():
        (d / f"prompt_{k}.md").write_text(t, encoding="utf-8")
    roles = load_yaml(root / "config" / "roles.yaml")
    main = quota.acting_main(root)
    who = [main] + [r["name"] for r in roles["reviewers"] if r["name"] != main]
    if any(r["name"] == main for r in roles["reviewers"]):
        who.append(main + "2")                              # 协作 agent 和主力是同一家：也要单独出两份
    (d / "meta.json").write_text(json.dumps({"created": now_iso(), "main": main, "who": who, "missing": {}},
                                            ensure_ascii=False, indent=1), encoding="utf-8")
    return d


def command(rv: dict, prompt: str) -> tuple[list, str | None]:
    """全新上下文、只读、能上网。返回 (命令, stdin)。"""
    cli, model = rv["cli"], rv.get("model")
    if cli == "codex":
        cmd = ["codex", "-c", 'web_search="live"']
        if rv.get("effort"):
            cmd += ["-c", f'model_reasoning_effort="{rv["effort"]}"']
        return cmd + (["-m", model] if model else []) + ["exec", "-s", "read-only", "--skip-git-repo-check", "--json", "-"], prompt
    if cli == "agy":
        # 不能用 plan 模式：它只写一份"计划"就停下来等人确认，不会真的去查
        # 它能搜索，但没有打开网页的工具（实测），所以只放行 ar fetch 这一条命令；没放行的命令在非交互模式下会被拒绝
        cmd = ["agy", "-p", prompt + AGY_NOTE, "--new-project", "--output-format", "json",
               "--settings", json.dumps({"permissions": {"allow": ["read_url(*)", AGY_FETCH], "deny": ["write_file(*)"]}})]
        return cmd + (["--model", model] if model else []) + (["--effort", str(rv["effort"])] if rv.get("effort") else []), None
    if cli == "claude":
        cmd = ["claude", "-p", "--output-format", "json", "--allowedTools", "WebSearch", "WebFetch",
               "--disallowedTools", "Bash", "Read", "Edit", "Write", "Glob", "Grep"]
        return cmd + (["--model", model] if model else []) + (["--effort", str(rv["effort"])] if rv.get("effort") else []), prompt
    raise ARError(f"不认识的 CLI：{cli}")


def _one(d: Path, who: str, rv: dict, kind: str, runner) -> str | None:
    """跑一份；成功把原文存好返回 None，失败返回原因。"""
    from .review import UNAVAILABLE_PATTERNS, _parse
    cmd, stdin = command(rv, (d / f"prompt_{kind}.md").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="ar_idea_", ignore_cleanup_errors=True) as td:   # 项目外的空文件夹：看不到项目和别人的结果
        try:
            r = runner(cmd, stdin, TIMEOUT, Path(td))
        except FileNotFoundError:
            return f"找不到命令 {cmd[0]}"
        except subprocess.TimeoutExpired:
            return f"超过 {TIMEOUT // 60} 分钟没跑完"
    text, _, err = _parse(rv["cli"], r.stdout or "")
    (d / f"{who}_{kind}.raw.txt").write_text(f"退出码 {r.returncode}\n{r.stdout}\n===== stderr =====\n{r.stderr}\n", encoding="utf-8")
    if r.returncode != 0 or err or len(text.strip()) < MIN_LEN:
        why = err or (r.stderr or "").strip()[-300:] or f"内容太短（{len(text.strip())} 字），不像完整报告"
        return ("额度或登录问题：" if UNAVAILABLE_PATTERNS.search(why) else "") + why[:300]
    (d / f"{who}_{kind}.md").write_text(text, encoding="utf-8")
    return None


def run(root: Path, iid: str, runner=None) -> dict:
    from .review import _default_runner
    real = runner is None
    runner = runner or _default_runner
    d = folder(root, iid)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    rvs = {r["name"]: r for r in load_yaml(root / "config" / "roles.yaml")["reviewers"]}
    snap = quota.snapshot(root, refresh=real)
    todo, missing = [], {}
    for who in meta["who"][1:]:
        name = meta["main"] if who == meta["main"] + "2" else who
        for kind in KINDS:
            if (d / f"{who}_{kind}.md").exists():
                continue                                     # 重跑只补缺的
            if quota.is_out(snap, name):
                missing[f"{who}_{kind}"] = quota.describe(snap, name)
            else:
                todo.append((who, rvs[name], kind))
    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as ex:
        for (who, _, kind), why in zip(todo, ex.map(lambda t: _one(d, t[0], t[1], t[2], runner), todo)):
            if why:
                missing[f"{who}_{kind}"] = why
    meta["missing"] = missing
    (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return missing


def status(root: Path, iid: str) -> list[str]:
    d = folder(root, iid)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    out = []
    for who in meta["who"]:
        for kind, label in KINDS.items():
            k = f"{who}_{kind}"
            out.append(f"{'[有]' if (d / f'{k}.md').is_file() else '[缺]'} {k}.md（{label}）" +
                       ("" if (d / f"{k}.md").is_file() else f"：{meta['missing'].get(k, '还没跑')}"))
    return out


def bind(root: Path, task: str, plan: str) -> Path:
    """生成任务绑定检查的提示词（用户的原文，只填两处）。"""
    if not task.strip() or not plan.strip():
        raise ARError("--task（目标任务）和 --plan（写着核心思路、模块与实验设计的文件）都要给")
    d = root / "ideas" / ("BIND-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    d.mkdir(parents=True)
    t = (PROMPTS / "bind.md").read_text(encoding="utf-8")
    (d / "prompt.md").write_text(t.replace("{{TASK}}", task.strip()).replace("{{PLAN}}", "\n\n" + plan.strip() + "\n"), encoding="utf-8")
    return d


def _cmd(a):
    root = find_project_root()
    if a.action == "bind":
        from .common import rel_in_root
        d = bind(root, a.task, (root / rel_in_root(root, a.plan, what="方案文件")).read_text(encoding="utf-8") if a.plan else "")
        print(f"已生成 {d.relative_to(root).as_posix()}/prompt.md。先独立回答它，存成同目录的 main.md，再逐个发给协作 agent："
              f"ar collab discuss --topic bind --fresh --mine {d.relative_to(root).as_posix()}/main.md --file {d.relative_to(root).as_posix()}/prompt.md --to <名字>")
        return
    if a.action == "new":
        d = new(root, {k: getattr(a, k) for k in FIELDS})
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        rel = d.relative_to(root).as_posix()
        print(f"已建 {rel}/。\n主 agent：用两个全新的子 agent 分别执行 prompt_free.md 和 prompt_chain.md，"
              f"原文存成 {meta['main']}_free.md、{meta['main']}_chain.md。\n协作 agent（{'、'.join(meta['who'][1:]) or '无'}）："
              f"后台运行 ar idea run {d.name}")
        return
    if a.action == "run":
        run(root, a.id)
    print("\n".join(status(root, a.id)))


def register(sub):
    s = sub.add_parser("idea", help="找 idea：new / run（派出协作 agent）/ status / bind（任务绑定检查）")
    s.add_argument("action", choices=["new", "run", "status", "bind"])
    s.add_argument("--task", default="", help="bind：目标任务")
    s.add_argument("--plan", default="", help="bind：写着方案的文件")
    s.add_argument("id", nargs="?", default="")
    for k, h in zip(FIELDS, ["我研究什么（必填）", "现在的主流做法和痛点", "用什么衡量好坏", "想从哪个领域借", "已经做过或不想要的", "真实的条件限制"]):
        s.add_argument(f"--{k}", default="", help=h)
    s.set_defaults(func=_cmd)
