"""ar selfcheck：当前这个 agent、这个对话、这台电脑上，框架哪些功能能自动运行，哪些不行、拿什么代替。

由主力在开工前自己运行，结果讲给用户听；没运行过不能开工。只看真凭据：
锁定拦截在不在，看本对话的 hook 刚才有没有真的被调用，而不是只看配置文件写了没有。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from .common import ARError, TEMPLATE_DIR, find_project_root, now_iso

YES, FIX, NO = "能自动", "要处理", "做不到"
OUT = Path("checks") / "selfcheck.json"
SEEN_TTL = 1800                                               # hook 记下之后，可能要等用户点确认才真的执行
NAME = {"claude": "Claude Code", "gemini": "Gemini（agy / Antigravity）", "codex": "Codex"}

TIMERS = {
    "claude": "巡查：有实验在跑或排队、或睡眠模式时用 /loop 20m /ar-patrol，白天没有实验时用 /loop 1h /ar-patrol；提速自查用 /loop 30m /ar-speed",
    "gemini": "用你自带的 schedule 工具，IsDaemon 设 true：巡查 CronExpression 在有实验在跑或排队、或睡眠模式时用 \"*/20 * * * *\"，白天没有实验时用 \"0 * * * *\"，"
              "Prompt=\"照 .claude/commands/ar-patrol.md 巡查一次\"；提速自查 \"*/30 * * * *\"，Prompt=\"照 .claude/commands/ar-speed.md 自查一次\"。"
              "换间隔时先取消旧的再开新的。只在这个窗口开着时有效；没有 schedule 工具时改用 ar wait",
    "codex": "没有定时工具：手头没事就运行 ar wait，到点它会告诉你该做哪件",
}


def refresh(root: Path) -> list[str]:
    """老项目补上新版框架的接入文件：hook 登记、agy 的命令入口、缺的命令说明。只加不改用户写的内容。"""
    from . import project
    if project.merge_problems(root):
        return []                                             # 设置文件读不懂：由下面的检查报出来
    links = [project.SETTINGS_TEMPLATE, ".codex/hooks.json", ".agents/hooks.json"]

    def look():
        out = {}
        for f in links:
            try:
                out[f] = json.loads((root / f).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                out[f] = None
        d = root / ".agents" / "skills"
        return {**out, **{f"/{p.parent.name}": p.read_bytes() for p in d.glob("ar-*/SKILL.md")}}
    old, new = look(), []
    for src in sorted((TEMPLATE_DIR / ".claude" / "commands").glob("*.md")) + [TEMPLATE_DIR / "待做.md"]:
        dst = root / src.relative_to(TEMPLATE_DIR)
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            new.append(dst.relative_to(root).as_posix())
    if not (root / project.SETTINGS_TEMPLATE).exists():
        (root / project.SETTINGS_TEMPLATE).write_text("{}", encoding="utf-8")
    project._write_hook_settings(root)
    return new + [k for k, v in look().items() if old.get(k) != v]


def _hook(root: Path) -> dict | None:
    """本对话的 hook 刚才为这条命令留下的记录；用一次就清掉，免得别的对话冒用。"""
    from . import session
    p = root / session.SESS_DIR / "_selfcheck.txt"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        p.unlink()
    except (OSError, ValueError):
        return None
    return d if time.time() - d.get("at", 0) < SEEN_TTL else None


def check(root: Path) -> tuple[str, list[tuple]]:
    """返回 (当前 agent, [(状态, 功能, 说明或代替办法)])。"""
    from . import preflight, quota, session, wait
    from .models import CLI_OF
    seen = _hook(root)
    main = quota.acting_main(root)
    who = (seen or {}).get("agent") or main
    out = []
    if who != main:
        out.append((FIX, "主力登记", f"现在干活的是 {who}，登记的主力是 {main}。问用户以谁为准，再用 ar roles set 改"))
    # 锁定拦截、压缩计数
    how = {"claude": "让用户在这个文件夹里重新打开对话（桌面 app 选这个文件夹，终端里 cd 过来再运行 claude）",
           "gemini": "让用户用这个文件夹重新打开对话（Antigravity 里打开这个文件夹，终端里 cd 过来再运行 agy），问是否信任时选信任",
           "codex": "让用户在这个文件夹里打开 Codex，运行一次 /hooks 信任它"}[who]
    if seen:
        out.append((YES, "锁定拦截", "刚才这条命令确实经过了拦截程序"))
    else:
        out.append((FIX, "锁定拦截", f"这个对话没有加载拦截程序，改锁定文件不会被自动拦下。多半是对话打开的不是 {root}。{how}。"
                                 "在那之前：锁定文件一律不碰，每次改完文件后运行 ar lock verify 核对"))
    if who == "codex":
        out.append((YES, "压缩满 3 次自动交接", "在运行 ar wait 时检查，所以手头没事就要运行它"))
    elif not seen:
        out.append((FIX, "压缩满 3 次自动交接", "和锁定拦截同一个原因，数不到次数。换到正确的文件夹后就有；在那之前，觉得早期细节记不清了就照 ar-handoff.md 交接"))
    elif who == "gemini" and not session.agy_seen(root, seen.get("sid")):
        out.append((FIX, "压缩满 3 次自动交接", "拦截程序有了，但数次数的程序没被调用。重新打开一次对话再运行 ar selfcheck"))
    else:
        out.append((YES, "压缩满 3 次自动交接", "程序会数，满了提醒你"))
    # 定时
    late = wait.overdue(root)
    out.append((FIX if late or who == "codex" else YES, "定时巡查和提速自查", ("；".join(late) + "。现在就补做并挂上定时。" if late else
               "有实验在跑或排队时，由你自己挂上，不用等用户提醒。") + TIMERS[who]))
    # /ar-xxx
    cmds = {p.stem for p in (root / ".claude" / "commands").glob("ar-*.md")}
    if who == "gemini":
        lack = cmds - {p.parent.name for p in (root / ".agents" / "skills").glob("ar-*/SKILL.md")}
        out.append((FIX if lack else YES, "/ar-xxx 命令", f"缺 {sorted(lack)}" if lack else "已接到 agy 的命令菜单；菜单里看不到时重新打开一次对话"))
    elif who == "codex":
        out.append((NO, "/ar-xxx 命令", "用户用大白话说要做什么，你打开 .claude/commands/ 里对应的文件照做，效果一样"))
    else:
        out.append((YES, "/ar-xxx 命令", ""))
    # 额度
    snap = quota.snapshot(root)
    for n in quota._names(root):
        if quota.used(snap, n) is not None:
            out.append((YES, f"看 {n} 的额度", quota.describe(snap, n)))
        elif n == "claude":
            out.append((FIX, "看 claude 的额度", "程序会自动读，这次没读到。你有 get_usage 工具就自己读一次，用 ar quota report 登记。"
                                             "没有的话，多半是终端里的 claude 登录失效了（ar preflight --live 能试出来）：请用户在终端打开 claude，输入 /login 重新登录，"
                                             "只要这一次，之后都自动读，15 分钟内不重复试。也可能是版本太旧（claude update），或用的是按量付费的密钥（没有这种额度）。"
                                             "读到之前照常干活：真用完时能发现，那次审查由程序记成待补审"))
        else:
            out.append((FIX, f"看 {n} 的额度", f"读不到。确认命令 {CLI_OF[n]} 装了、登录了，再运行 ar quota"))
    # 自动开新对话
    exe = shutil.which(CLI_OF[main])
    if not exe:
        out.append((FIX, "自动打开新对话交接", f"找不到命令 {CLI_OF[main]}，到时候只能写好交接单，由用户手动开新对话"))
    else:
        more = "" if who == "claude" else "你有 invoke_subagent 工具时，在客户端里开子 agent 接手；没有就开终端窗口。" if who == "gemini" else f"打开的是终端窗口里的 {CLI_OF[main]}，不是桌面窗口。"
        more += "Mac 上第一次用请留意窗口有没有真的弹出来。" if sys.platform == "darwin" else ""
        out.append((YES, "自动打开新对话交接", more))
    if who != "codex":
        out.append((YES if seen else FIX, "在对话里说一声就豁免某个会话", "用户说「豁免这个对话」或「豁免 <会话编号>」，你替他执行" if seen else "和锁定拦截同一个原因，换到正确的文件夹后就能用"))
    else:
        out.append((NO, "在对话里说一声就豁免某个会话", '框架在这里没法确认那句话是用户本人说的。代替：用户自己在终端运行 ar exempt add <会话编号> --reason "理由"'))
    s, n, d = preflight.check_power()[0]
    out.append((YES if s == preflight.OK else FIX, n, d))
    out += _servers(root)
    return who, out


def _servers(root: Path) -> list[tuple]:
    """服务器的结果直接用 ar preflight 的，不再连一遍。"""
    try:
        d = json.loads((root / "checks" / "preflight.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [(FIX, "服务器自动排队", "还没检查过，先运行 ar preflight")]
    bad = [(n, x) for s, n, x in d.get("items", []) if n.startswith("服务器") and s == "不通过"]
    return [(FIX, f"{n} 自动排队", x) for n, x in bad] or [(YES, "服务器自动排队", f"按 {d.get('time')} 的检查")]


def pending(root: Path, st: dict) -> str | None:
    """要不要（重新）检测；不用就返回 None。"""
    from . import quota, sync
    r = st.get("selfcheck")
    if not r:
        return "还没检测这里有哪些功能用不了"
    if r.get("main") != quota.acting_main(root):
        return f"上次检测时主力是 {r.get('main')}，现在换了"
    if r.get("device") != sync.device()["id"]:
        return "换了电脑，还没重新检测"
    return None


def run(root: Path) -> tuple[str, list[tuple], list[str]]:
    from . import quota, sync
    from .project import update_state
    new = refresh(root)
    who, rows = check(root)
    p = root / OUT
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"time": now_iso(), "agent": who, "items": [list(r) for r in rows]}, ensure_ascii=False, indent=1), encoding="utf-8")
    rec = {"time": now_iso(), "main": quota.acting_main(root), "agent": who, "device": sync.device()["id"],
           "limits": [n for s, n, _ in rows if s != YES]}
    update_state(lambda st: st.__setitem__("selfcheck", rec), root)
    return who, rows, new


def _cmd(a):
    if os.environ.get("AR_REVIEWER"):
        raise ARError("这是主力用的，协作 agent 不用运行")
    who, rows, new = run(find_project_root())
    print(f"当前主力：{NAME[who]}")
    if new:
        print("已补上新版框架的接入文件：" + "、".join(new[:20]) + "。要重新打开一次对话才会生效，之后再运行一次 ar selfcheck")
    for s in (FIX, NO, YES):
        for t, n, d in rows:
            if t == s:
                print(f"[{t}] {n}" + (f"：{d}" if d else ""))
    print("\n把「要处理」和「做不到」的逐条用大白话告诉用户：影响什么、你打算怎么代替。你自己能处理的现在就处理，不等用户来问。")


def register(sub):
    s = sub.add_parser("selfcheck", help="检测当前 agent 和对话里哪些功能不能自动运行、怎么代替")
    s.set_defaults(func=_cmd)
