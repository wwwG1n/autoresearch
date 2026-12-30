"""开工前选模型：列出本机各 CLI 可用的型号，确认主力和协作 agent（审查员）用哪个。

主力是"你在哪个 agent 里用这个框架"就是哪个；型号由人自己切换，这里只登记。
没确认过就不能离开 intro 阶段（project.set_stage 检查）。
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import project
from .common import ARError, find_project_root, load_yaml, now_iso, save_yaml

CLI_OF = {"claude": "claude", "codex": "codex", "gemini": "agy"}
CLAUDE_ALIAS = ["opus", "sonnet", "haiku", "fable"]
CLAUDE_EFFORT = ["low", "medium", "high", "xhigh", "max"]       # claude --help 里 --effort 的可选值
ROLES_FILE = "config/roles.yaml"
CHOICES = {"chores": {"main": "主力自己做", "subagent": "主力派自己的轻量子 agent 做，拿主意的还是主力"},
           "coder": {"both": "主力和协作 agent 都写", "main": "只由主力写", "collab": "协作 agent 写，主力逐行审"}}
HEADER = ("# 主力和审查员（协作 agent）。用 ar roles set 修改，会核对型号并登记；直接改文件后要再 ar roles confirm\n"
          "# name: claude | codex | gemini；cli: claude | codex | agy；effort: 推理强度（agy 的型号名已含强度，留空）\n"
          "# roles：hard = 代码 bug、实验设计严谨性、数字一致性；broad = 查新、和创新点是否一致、结论是否说过头")


def available(name: str, run=None) -> dict[str, list[str]] | None:
    """{型号: 可选推理强度}；查不到（没安装、没登录、输出看不懂）返回 None，不猜。"""
    from .review import _default_runner
    run = run or _default_runner
    if name == "claude":                                      # Claude Code 没有列型号的命令
        return None
    cmd = {"codex": ["codex", "debug", "models"], "gemini": ["agy", "models"]}[name]
    try:
        r = run(cmd, None, 60, Path.cwd())
        if r.returncode != 0:
            return None
        if name == "codex":
            out = {m["slug"]: [e["effort"] for e in m.get("supported_reasoning_levels") or []]
                   for m in json.loads(r.stdout)["models"] if m.get("visibility") == "list"}
        else:
            out = {x.split("\t")[0].strip(): [] for x in r.stdout.splitlines() if "\t" in x}
    except Exception:                                         # noqa: BLE001  外部命令的任何异常都按"查不到"处理
        return None
    return out or None


def check_model(name: str, model: str | None, effort: str | None, run=None) -> str | None:
    """型号或强度不在可用列表里就报错；核对不了时返回一句提醒。"""
    if name == "claude" and effort and effort not in CLAUDE_EFFORT:
        raise ARError(f"Claude 不支持推理强度 {effort}。可选：{', '.join(CLAUDE_EFFORT)}")
    if not model:
        return f"{name} 没写型号，会用它自己的默认模型"
    got = available(name, run)
    if name == "claude":
        if model not in CLAUDE_ALIAS and not model.startswith("claude-"):
            raise ARError(f"Claude 的型号写简称 {CLAUDE_ALIAS} 或 claude- 开头的全名，当前 {model!r}")
        return None
    if got is None:
        return f"没能从 {CLI_OF[name]} 读到可用型号（没安装或没登录？），{model} 没有核对"
    if model not in got:
        raise ARError(f"{name} 没有型号 {model}。可选：{', '.join(got)}")
    if effort and got[model] and effort not in got[model]:
        raise ARError(f"{model} 不支持推理强度 {effort}。可选：{', '.join(got[model])}")
    return None


def summary(roles: dict) -> dict:
    extra = {k: roles.get(k) for k in CHOICES if k in roles}  # 老项目没有这两项，不因此算"没确认"
    return {**extra, "main": roles.get("main"), "main_model": roles.get("main_model"),
            "reviewers": [{k: r.get(k) for k in ("name", "model", "effort", "roles")} for r in roles.get("reviewers") or []]}


def unconfirmed(root: Path, st: dict) -> str | None:
    """还没确认过模型，或确认后 roles.yaml 又被改了，返回原因。"""
    c = st.get("models_confirmed")
    if not c:
        return "还没有选定主力和协作 agent 的模型"
    if c.get("choice") != summary(load_yaml(root / ROLES_FILE)):
        return "roles.yaml 在上次确认之后改过"
    return None


def parse_reviewer(text: str) -> dict:
    """name=codex,model=gpt-x,effort=medium,roles=hard+broad"""
    kv = {}
    for part in text.split(","):
        k, sep, v = part.partition("=")
        if not sep or k.strip() not in {"name", "model", "effort", "roles"} or k.strip() in kv:
            raise ARError(f"--reviewer 写成 name=codex,model=型号,effort=medium,roles=hard+broad，当前 {text!r}")
        kv[k.strip()] = v.strip()
    if kv.get("name") not in CLI_OF:
        raise ARError(f"协作 agent 的 name 必须是 {sorted(CLI_OF)} 之一，当前 {kv.get('name')!r}")
    return {"name": kv["name"], "cli": CLI_OF[kv["name"]], "model": kv.get("model") or None,
            "effort": kv.get("effort") or None, "roles": [x for x in (kv.get("roles") or "").split("+") if x]}


def confirm(root: Path, roles: dict, run=None) -> list[str]:
    """校验、写 roles.yaml、登记到 STATE；返回提醒。校验不过什么都不写。"""
    warns = project.validate_roles(roles)
    miss = [k for k in CHOICES if roles.get(k) not in CHOICES[k]]
    if miss:
        raise ARError("还没选：" + "；".join(f"--{k} " + " / ".join(f"{v}（{t}）" for v, t in CHOICES[k].items()) for k in miss) + "。先问用户")
    todo = [(roles["main"], roles.get("main_model"), None)] + \
        [(r["name"], r.get("model"), r.get("effort")) for r in roles["reviewers"]]
    with ThreadPoolExecutor() as ex:
        warns += [w for w in ex.map(lambda t: check_model(*t, run=run), todo) if w]
    if roles["main"] != "claude":
        warns.append(f"主力是 {roles['main']}：没有 /ar-… 命令和定时循环，按 AGENTS.md 的说明做；" +
                     ("锁定拦截要你在 Codex 里运行 /hooks 信任一次才生效" if roles["main"] == "codex" else
                      "锁定拦截程序万一自己启动失败会放行，靠巡查核对兜底"))
    if roles != load_yaml(root / ROLES_FILE):
        save_yaml(root / ROLES_FILE, roles, HEADER)
    ch = summary(roles)

    def f(st):
        if (st.get("models_confirmed") or {}).get("choice") != ch:
            st["history"].append({"time": now_iso(), "models": f"主力 {ch['main']}/{ch['main_model'] or '默认'}；协作 " +
                                  "、".join(f"{r['name']}/{r['model'] or '默认'}" for r in ch["reviewers"])})
        st["models_confirmed"] = {"time": now_iso(), "choice": ch}
    project.update_state(f, root)
    return warns


def _cmd_models(a):
    with ThreadPoolExecutor() as ex:
        got = dict(zip(CLI_OF, ex.map(available, CLI_OF)))
    print(f"claude：{', '.join(CLAUDE_ALIAS)}（简称，指向各系列最新版），或 claude- 开头的全名。本机没有列型号的命令，以 /model 里看到的为准")
    for n in ("codex", "gemini"):
        print(f"{n}：" + ("没读到（没安装或没登录？）" if got[n] is None else ""))
        for m, e in (got[n] or {}).items():
            print(f"  {m}" + (f"（强度 {'/'.join(e)}）" if e else ""))


def _show(root: Path) -> None:
    roles = load_yaml(root / ROLES_FILE)
    warns = project.validate_roles(roles)
    print(f"主力：{roles['main']} / {roles.get('main_model') or '没登记型号'}")
    for r in roles["reviewers"]:
        print(f"协作 agent：{r['name']}（{r.get('cli')} / {r.get('model') or '默认模型'} / 强度 {r.get('effort') or '默认'} / "
              f"负责 {'、'.join(r['roles'])}）")
    for k, title in (("chores", "琐事"), ("coder", "写代码")):
        print(f"{title}：{CHOICES[k].get(roles.get(k), '还没选')}")
    for w in warns:
        print("[提醒]", w)
    why = unconfirmed(root, project.load_state(root))
    print(f"[未确认] {why}，要先问用户再用 ar roles set 或 ar roles confirm" if why else "模型已确认")


def _cmd_roles(a):
    root = find_project_root()
    if a.action == "show":
        if a.main or a.main_model or a.reviewer or a.chores or a.coder:
            raise ARError("要修改请用 ar roles set")
        return _show(root)
    roles = load_yaml(root / ROLES_FILE)
    if not isinstance(roles, dict):
        raise ARError("roles.yaml 必须是映射")
    if a.action == "set":
        if not (a.main or a.main_model or a.reviewer or a.chores or a.coder):
            raise ARError("ar roles set 至少要写 --main、--main-model、--reviewer、--chores、--coder 之一；都用现有配置就用 ar roles confirm")
        roles = dict(roles)
        if a.main and a.main != roles.get("main"):
            roles["main_model"] = None                        # 换了家，旧型号不再适用
        roles["main"] = a.main or roles.get("main")
        if a.main_model:
            roles["main_model"] = a.main_model
        for k in CHOICES:
            if getattr(a, k):
                roles[k] = getattr(a, k)
        if a.reviewer:
            roles["reviewers"] = [parse_reviewer(x) for x in a.reviewer]
    elif a.main or a.main_model or a.reviewer or a.chores or a.coder:
        raise ARError("ar roles confirm 不带参数；要修改请用 ar roles set")
    for w in confirm(root, roles):
        print("[提醒]", w)
    _show(root)


def register(sub):
    s = sub.add_parser("models", help="列出本机各 agent 可用的型号")
    s.set_defaults(func=_cmd_models)
    s = sub.add_parser("roles", help="主力和协作 agent：show（默认）/ set（修改并确认）/ confirm（按现有配置确认）")
    s.add_argument("action", nargs="?", default="show", choices=["show", "set", "confirm"])
    s.add_argument("--main", choices=sorted(CLI_OF), help="你正在用哪个 agent 跑这个框架")
    s.add_argument("--main-model", help="主力型号（只登记，切换由你自己做）")
    s.add_argument("--chores", choices=list(CHOICES["chores"]), help="查进度、算显存、排队、清日志这些琐事谁做")
    s.add_argument("--coder", choices=list(CHOICES["coder"]), help="代码谁写")
    s.add_argument("--reviewer", action="append",
                   help="协作 agent，可写多次，写了就整体替换：name=codex,model=型号,effort=medium,roles=hard+broad")
    s.set_defaults(func=_cmd_roles)
