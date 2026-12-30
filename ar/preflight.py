"""P0-7 启动检查：ar preflight（准备项逐项检查）、ar status（当前进度）、ar help（使用说明）。

结果分三种：[通过]；[不通过] 必须先修好才能开工；[提醒] 不影响开工，但你应该知道。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import locks, net, project, remote
from .common import ARError, FRAMEWORK_ROOT, find_project_root, load_yaml, now_iso

OK, FAIL, WARN = "通过", "不通过", "提醒"
USAGE = FRAMEWORK_ROOT / "docs" / "autoresearch使用说明.md"


def check_project(root: Path) -> list[tuple]:
    out = []
    miss = [d for d in project.PROJECT_DIRS if not (root / d).is_dir()]
    out.append((FAIL if miss else OK, "项目目录", f"缺少 {miss}" if miss else str(root)))
    out.append((OK if (root / ".git").is_dir() else FAIL, "git 仓库", "" if (root / ".git").is_dir() else "项目必须是独立的 git 仓库"))
    probs = locks.verify(root)
    out.append((FAIL if probs else OK, "锁定校验", "；".join(probs[:3])))
    return out


def check_hook(root: Path, run=subprocess.run) -> list[tuple]:
    """用 settings.json 里登记的命令真跑一遍 hook：该拦的要拦，该放的要放。"""
    name = "锁定 hook"
    try:
        cfg = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
        groups = cfg["hooks"]["PreToolUse"]
        g = next(g for g in groups if any("ar.hook_pretooluse" in h.get("args", []) for h in g["hooks"]))
        h = next(h for h in g["hooks"] if "ar.hook_pretooluse" in h.get("args", []))
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return [(FAIL, name, ".claude/settings.json 里没有登记锁定 hook")]
    need = {"Edit", "Write", "NotebookEdit", "Bash", "PowerShell"} - set(str(g.get("matcher", "")).split("|"))
    if need or h.get("onFailure") != "block" or cfg.get("disableAllHooks"):
        return [(FAIL, name, f"配置不完整（漏了工具 {sorted(need)}、没有 onFailure: block，或 hook 被整体关闭）")]

    def call(tool, tin):
        return run([h["command"], *h["args"]], input=json.dumps({"tool_name": tool, "tool_input": tin, "cwd": str(root)}),
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, cwd=root,
                   env={**os.environ, "CLAUDE_PROJECT_DIR": str(root)}).returncode
    try:
        a = call("Write", {"file_path": str(root / "LOCKS.yaml"), "content": "x"})
        b = call("Bash", {"command": "ls src"})
    except (OSError, subprocess.SubprocessError) as e:
        return [(FAIL, name, f"hook 跑不起来：{e}")]
    if (a, b) == (2, 0):
        return [(OK, name, "改锁定清单被拦住，普通命令放行")]
    return [(FAIL, name, f"行为不对：改锁定清单退出码 {a}（应为 2），普通命令退出码 {b}（应为 0）")]


PERM_SUGGEST = ["Bash(ar:*)", "Bash(python -m ar:*)"]


def check_permissions(root: Path, home: Path | None = None) -> list[tuple]:
    """夜里巡查靠定时循环调用 ar 命令，每次弹授权确认就会停在那里。只检查、只提醒：权限由你自己写入。"""
    name = "巡查命令免确认"
    files = [root / ".claude" / "settings.json", root / ".claude" / "settings.local.json",
             (home or Path.home()) / ".claude" / "settings.json"]
    for f in files:
        try:
            perm = json.loads(f.read_text(encoding="utf-8")).get("permissions") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if perm.get("defaultMode") == "bypassPermissions" or any(
                str(r).replace(" ", "").startswith(("Bash(ar:", "Bash(ar*", "Bash(python-mar")) for r in perm.get("allow") or []):
            return [(OK, name, f"已在 {f.name} 里允许")]
    snippet = json.dumps({"permissions": {"allow": PERM_SUGGEST}}, ensure_ascii=False)
    full = json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}, ensure_ascii=False)
    return [(WARN, name, "没找到 ar 命令的允许规则，夜里巡查会停在授权确认上。"
                         f"如同意，请你自己把这段并入 .claude/settings.local.json：{snippet}；"
                         f"要全自动（自动交接的新会话也免确认）则并入 {full}")]


def check_reviewers(root: Path, live: bool = False) -> list[tuple]:
    roles = load_yaml(root / "config" / "roles.yaml")
    try:
        warns = project.validate_roles(roles)
    except ARError as e:
        return [(FAIL, "角色配置", str(e))]
    out = [(OK, "角色配置", f"主力 {roles['main']}（{roles.get('main_model') or '没登记型号'}）；审查员 " +
            "、".join(f"{r['name']}（{r.get('model') or '默认模型'}，{'/'.join(r['roles'])}）" for r in roles["reviewers"]))]
    out += [(FAIL if "没有审查员负责" in w else WARN, "角色配置", w) for w in warns]
    from . import review
    for r in roles["reviewers"]:
        if shutil.which(r["cli"]) is None:
            out.append((WARN, f"审查员 {r['name']}", f"找不到命令 {r['cli']}。可以先开工，但它的审查会被跳过并登记待补审"))
        elif live:
            res = review.run_review(root, r["name"], "preflight", "这是连通性测试，不用审查任何东西。请直接给出 APPROVED 结论。",
                                    fresh=True, timeout=300, checkpoint=False)
            out.append((OK if res.passed else WARN, f"审查员 {r['name']}",
                        "实际调用成功" if res.passed else f"实际调用结果 {res.status}：{res.detail[:150]}"))
        else:
            out.append((OK, f"审查员 {r['name']}", f"命令 {r['cli']} 已安装（没测登录和额度，加 --live 会真调用一次）"))
    return out


def check_vault(root: Path) -> list[tuple]:
    from . import sync
    try:
        c = sync.conf(root)
    except ARError as e:
        return [(FAIL, "档案柜", str(e))]
    if not c:
        return [(WARN, "档案柜", "还没指定放哪台服务器，换电脑时接不上。问用户后运行 ar sync setup")]
    t = sync.local(root).get("time")
    return [(OK if t else WARN, "档案柜", f"{c['name']}，" + (f"上次传是 {t}" if t else "还没传过，请在后台运行 ar sync push"))]


def _gpu_why(text: str) -> str:
    m = re.search(r"^.*(?:NVIDIA-SMI|NVML|nvidia-smi).*$", text, re.M)
    why = "nvidia-smi 查不到显卡" + (f"（{m[0].strip()[:200]}）" if m else "")
    if m and "mismatch" in m[0].lower():
        why += "。显卡驱动更新过但没重启，要请管理员重启或重装驱动"
    return why + "。修好前看门狗和自动排队用不了这台：把它的 enabled 写成 false，其余服务器照常用"


def check_servers(root: Path) -> list[tuple]:
    try:
        ss = remote.servers(root)
        remote.remote_name(root)
    except ARError as e:
        return [(FAIL, "服务器配置", str(e))]
    if not ss:
        return [(FAIL, "服务器", f"{remote.SERVERS_FILE} 里没有启用的服务器")]
    out = []
    for s in ss:
        n = f"服务器 {s['name']}"
        py = str(s.get("python") or "python3")
        try:
            rr = remote.remote_root(root, s)
            # 磁盘看项目目录所在的盘（root 可能配在家目录以外的大盘上）；目录还没建就看最近的已存在的上级
            t = remote.ssh(s, f"{shlex.quote(py)} -c 'import sys; print(\"PY_OK=\" + str(sys.version_info >= (3, 8)))'; "
                              "command -v setsid; "
                              "nvidia-smi --query-gpu=index,memory.total,memory.free --format=csv,noheader,nounits 2>&1; "
                              f"d={rr}; while [ ! -e \"$d\" ] && [ \"$d\" != / ] && [ \"$d\" != . ]; do d=$(dirname \"$d\"); done; "
                              "echo DISK $(df -Pk \"$d\" | tail -1 | awk '{print $2, $4}')", timeout=90).decode("utf-8", "replace")
        except ARError as e:
            out.append((FAIL, n, str(e)))
            continue
        gpus = re.findall(r"^(\d+), (\d+), (\d+)$", t, re.M)
        bad = [m for ok, m in ((re.search(r"^PY_OK=True$", t, re.M), f"{py} 不存在或低于 3.8"), ("setsid" in t, "没有 setsid"),
                               (gpus, _gpu_why(t))) if not ok]
        unknown = set(map(str, s.get("gpus") or [])) - {g[0] for g in gpus}
        if unknown:
            bad.append(f"配置的显卡 {sorted(unknown)} 不存在")
        out.append((FAIL if bad else OK, n, "；".join(bad) or "、".join(f"{i} 号卡空闲 {int(f) / 1024:.0f}/{int(a) / 1024:.0f} GB" for i, a, f in gpus)))
        m = re.search(r"^DISK (\d+) (\d+)$", t, re.M)                 # 总量、可用量，单位 KB
        if m and int(m[1]) > 0:
            from .sleep import disk_low
            total, free = int(m[1]) * 1024 / 1e9, int(m[2]) * 1024 / 1e9
            low = disk_low(s, {"total_gb": round(total, 1), "free_gb": round(free, 1), "free_pct": round(100 * free / total, 1)})
            if low:
                out.append((WARN, n, f"项目目录所在{low}，看门狗不会启动新任务。先清理，或调 disk_min_free_pct / disk_min_free_gb"))
    return out


def check_power(run=subprocess.run) -> list[tuple]:
    name = "本机不休眠"
    if sys.platform == "darwin":
        try:
            t = run(["pmset", "-g", "custom"], capture_output=True, timeout=20).stdout.decode("utf-8", "replace")
            ac = int(re.search(r"^\s*sleep\s+(\d+)", t.split("AC Power:", 1)[1], re.M)[1])
        except (OSError, subprocess.SubprocessError, IndexError, TypeError):
            return [(WARN, name, "查不到电源设置，请自行确认不会休眠")]
        if ac == 0:
            return [(OK, name, "接电源时从不休眠（合上盖子仍会睡）")]
        return [(WARN, name, f"接电源时 {ac} 分钟后会休眠，定时巡查会停。请用户在系统设置里打开「接电源时防止自动休眠」，"
                             "或开一个终端运行 caffeinate -s 并保持开着")]
    if os.name != "nt":
        return [(WARN, name, "请自行确认本机不会休眠（睡着后巡查会停，远端看门狗不受影响）")]
    try:
        r = run(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"], capture_output=True, timeout=20)
        vals = re.findall(rb"0x([0-9a-fA-F]{8})\s*$", r.stdout.replace(b"\r", b""), re.M)
        ac = int(vals[-2], 16)                               # 最后两个值依次是接电源、用电池
    except (OSError, subprocess.SubprocessError, IndexError):
        return [(WARN, name, "查不到电源设置，请自行确认不会休眠")]
    if ac == 0:
        return [(OK, name, "接电源时从不休眠")]
    return [(WARN, name, f"接电源时 {ac // 60} 分钟后会休眠，巡查会停。请在系统电源设置里改成从不")]


def check_proxy() -> list[tuple]:
    ok, d = net.check()
    return [(OK if ok else WARN, "调用模型走系统代理", d)]


def preflight(root: Path, live: bool = False) -> list[tuple]:
    res = [*check_project(root), *check_hook(root), *check_permissions(root), *check_reviewers(root, live),
           *check_servers(root), *check_vault(root), *check_proxy(), *check_power()]
    p = root / "checks" / "preflight.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"time": now_iso(), "passed": not any(r[0] == FAIL for r in res),
                             "items": [list(r) for r in res]}, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


# ---------------- 当前进度 ----------------
def status(root: Path) -> list[str]:
    from . import gate, proposal, review
    st = project.load_state(root)
    L = [f"项目 {st.get('project')}：阶段 {st['stage']}，{'睡眠' if st['mode'] == 'sleep' else '白天'}模式"]
    if st["skipped_stages"]:
        L.append(f"跳过的阶段：{st['skipped_stages']}")
    if st.get("no_external_review"):
        L.append("[注意] 当前无外部审查（上次审查时审查员都不可用）")
    n = len(review.pending_rereviews(root))
    if n:
        L.append(f"待补审 {n} 项（ar review pending）")
    L += [f"[锁定不一致] {p}" for p in locks.verify(root)]
    try:
        L.append("跑前审查：" + ("当前代码已通过" if gate.prerun_passed(root) else "当前代码没有通过，不能入队"))
    except ARError as e:
        L.append(f"跑前审查：{e}")
    wait = []
    from .models import unconfirmed
    try:
        why = unconfirmed(root, st)
    except ARError as e:
        why = str(e)
    if why:
        wait.append(f"{why}：告诉 agent 主力和协作 agent 各用哪个模型")
    from . import rules
    try:
        why = rules.pending(root, st)
        wait += [f"判断规则冲突：{x}" for x in rules.undecided(root)]
    except ARError as e:
        why = str(e)
    if why:
        L.append(f"规则：{why}（agent 运行 ar rules scan，有冲突列给你判断）")
    if st.get("pending_human_checkpoint"):
        wait.append(str(st["pending_human_checkpoint"]))
    if not st.get("hc2_commit"):
        from . import precheck
        why = precheck.pending(root, precheck.FILES)
        if why:
            L.append(f"主线、评测标准、方案：{why}（agent 照 ar-precheck.md 查完再请你确认）")
        else:
            wait.append("等你批准实验方案（同意后由你运行 ar gate record-hc2）")
            L += [f"主线、评测标准、方案：{x}" for x in precheck.notes(root)]
    count: dict = {}
    for p, m, _ in proposal.all_proposals(root):
        count[m.get("status")] = count.get(m.get("status"), 0) + 1
        if m.get("status") == "awaiting_human":
            wait.append(f"{p.stem} 等你批准（ar proposal approve-human proposals/{p.name}）")
    L.append(f"立项单：{count or '还没有'}")
    for k, ln in (st["lines"] or {}).items():
        if ln.get("review_required"):
            L.append(f"方案线 {k} 要复盘（不拦实验）：{ln['review_required']}")
    from . import adopt
    if adopt.old_exps(root):
        L.append(f"接手的项目：已登记旧实验 {len(adopt.old_exps(root))} 个，新实验从 {adopt.next_exp(root)} 开始编号")
    L += [f"接手前的旧任务：{x}" for x in adopt.reminders(root)]
    from . import external
    L += [f"项目自己调度的任务 {k}（{x['server']}）：{x['what']}，看实时情况用 ar external look" for k, x in external.items(root).items() if x["mine"]]
    if st.get("eval_changed"):
        L.append("评测或数据划分和批准时相比改过：" + "、".join(st["eval_changed"][:10]))
    from . import selfcheck, todo, wait as timer
    why = selfcheck.pending(root, st)
    if why:
        L.append(f"功能检测：{why}（agent 运行 ar selfcheck）")
    L += [f"[定时没按时跑] {x}" for x in timer.overdue(root)]
    L += todo.summary(root)
    L += ["在等你做的事："] + [f"  - {w}" for w in wait or ["无"]]
    for s in remote.servers(root):
        try:
            x = remote.status(root, s)
            L.append(f"{s['name']}：看门狗{'在跑' if x.get('alive') else '没在跑'}，在跑 {len(x.get('running') or [])}，"
                     f"排队 {len(x.get('pending') or [])}，空闲卡 {x.get('idle_gpus')}，磁盘剩 {(x.get('disk') or {}).get('free_pct')}%")
        except (ARError, ValueError) as e:
            L.append(f"{s['name']}：查不到状态（{str(e)[:150]}）")
    return L


# ---------------- CLI ----------------
def _cmd_preflight(a):
    res = preflight(find_project_root(), a.live)
    for s, n, d in res:
        print(f"[{s}] {n}" + (f"：{d}" if d else ""))
    bad = sum(r[0] == FAIL for r in res)
    print(f"\n{'可以开工' if not bad else f'有 {bad} 项不通过，先修好再开工'}")
    return 1 if bad else 0


def register(sub):
    s = sub.add_parser("preflight", help="开工前逐项检查准备工作")
    s.add_argument("--live", action="store_true", help="真的调用一次每个审查员（会用一点额度）")
    s.set_defaults(func=_cmd_preflight)
    s = sub.add_parser("status", help="当前进度、在等你做什么、显卡情况")
    s.set_defaults(func=lambda a: print("\n".join(status(find_project_root()))))
    s = sub.add_parser("help", help="使用说明")
    s.set_defaults(func=lambda a: print(USAGE.read_text(encoding="utf-8")))
