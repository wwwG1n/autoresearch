"""主线、评测标准、方案拿给用户确认之前，主力和每个协作 agent 先各自独立查两轮。

- 每一轮：主力先写好自己的检查结果（--mine），再由每个协作 agent 用全新上下文各查一遍，互相看不到。
- 前两轮每轮查完都要反思一次：哪些东西放开、让 agent 自由探索，效果会不会更好。主力和协作 agent 各写各的。没反思不能进下一轮，也不能拿给用户。
- 至少两轮，而且最后一轮所有人都没有问题、之后文件没再改过，才能拿给用户。
- 第 3 轮还有问题就不再查：把没谈拢的列给用户判断（讨论最多 3 轮）。
- 用户自己在终端里可以跳过；用户解锁后重新锁上的文件是用户自己要改的，不用再查。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from . import locks, review as rv
from .common import ARError, find_project_root, load_yaml, now_iso, rel_in_root, sha256_file

FILES = ["INNOVATION.md", "EVAL_SPEC.md", "PLAN.md"]
ROUNDS, MAX_ROUNDS = 2, 3
GATE = "precheck"
PROMPT = """这个项目的下面几份文件马上要拿给用户确认，确认后就按它们做。请完整读一遍，独立检查有没有问题和缺漏：
{files}

逐份、逐节查：
1. 缺漏：该写没写的、留空的、写得含糊到两个人会做出两种结果的；用户说过的要求有没有漏掉或写走样（对照 PROJECT_BRIEF.md 和用户给的材料，有就看）。
2. 自相矛盾：同一份文件前后不一致，或几份文件之间对不上（创新点、不可变清单、数据集、指标、方案、失败判据）。
3. 做不成或会毁掉结论的：数据泄漏、算分方法有错、划分不清、方案验证不了核心假设、方案偏离了主线。
4. 方案里写了命令、路径、参数的，核对它们存在、写对了。
5. 多余的：「现在做」里的每一项都问一句"现在不做它，主线能不能开干"。能开干的（和对手对比、多种子、消融、防审稿人质疑的公平对照等）必须挪到「以后再做」，写 REVISE。不要因为想更严谨，就建议现在多跑实验。
没写完的地方不要替用户猜，指出来该问用户什么。已经写进「以后再做」的、写明「放开，由 agent 自己探索」的，都不算缺漏，也不要因为它没写死就要求写死。
不要看 reviews/ 文件夹：别人的检查结果在里面，这次要你独立判断。
有必须改的问题写 REVISE；只有可改可不改的小建议写 APPROVED。
"""


REFLECT = """你刚检查过这几份文件（没有印象就先完整读一遍），它们马上要锁定，锁了 agent 在实验里就不能改：
{files}

现在换个角度反思：**这里面有没有锁得太死的？如果把其中一些放开，让 agent 在实验里自由探索，会不会有更好的效果？**
1. 把写死的东西逐条列出来：创新点的具体实现、模块怎么搭、损失函数、训练办法、超参范围、数据处理、评测里非关键的部分、方案的步骤和判据……
2. 每条写一行，二选一：
   - 放开：<什么> ｜ 放开后可能找到什么更好的做法 ｜ 最坏会怎样、怎么发现
   - 继续锁：<什么> ｜ 为什么放开反而会毁掉结论或偏离主线
3. 最后说一句：如果只能放开一样，放开哪样最可能提高效果。
判断标准是"哪个更可能做出好结果"，不是"哪个更稳妥"。拿不准的写拿不准，不要为了凑数硬放开。
不能放开的底线：训练和测试不能有重叠、算分方法要对、事先定的判据不能看完结果再改、用户亲口定下的主线、目标和要求（觉得用户定的也该放开，可以写出来，标「要问用户」）。
不要看 reviews/ 文件夹，这次要你独立判断。不修改任何文件。
"""
EARLY = re.compile(r"对照|消融|多种子|多个种子|敏感性|对比对手|和对手|审稿|审查人|公平|更严谨|对账")


def early(root: Path) -> list[str]:
    """PLAN.md「现在做」里看着像收尾活的行。只提醒去判断，不拦：字面上分不清是不是真的多余。"""
    p = root / "PLAN.md"
    text = re.sub(r"<!--.*?-->", "", p.read_text(encoding="utf-8"), flags=re.S) if p.is_file() else ""
    m = re.search(r"^## 现在做[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return [x.strip() for x in (m[1].splitlines() if m else []) if EARLY.search(x)]


def _hashes(root: Path, files: list[str]) -> dict:
    lack = [f for f in files if not (root / f).is_file()]
    if lack:
        raise ARError("没有这个文件：" + "、".join(lack))
    return {f: sha256_file(root / f) for f in files}


def _rounds(root: Path) -> list[dict]:
    return (load_yaml(root / "STATE.yaml") or {}).get("precheck") or []


def _unreflected(rs: list[dict]) -> int | None:
    """前两轮里哪一轮还没反思；旧版本留下的记录没有这一项，不追究。"""
    return next((i + 1 for i, r in enumerate(rs[:ROUNDS]) if "reflect" in r and not r["reflect"]), None)


def pending(root: Path, files: list[str]) -> str | None:
    """这几份文件能不能拿给用户确认；能就返回 None，不能返回原因。"""
    rs = _rounds(root)
    lack = [f for f in files if not rs or f not in rs[-1]["files"]]
    if lack:
        return "主力和协作 agent 还没有各自独立检查过 " + "、".join(lack)
    if len(rs) < ROUNDS:
        return f"只独立检查了 {len(rs)} 轮，要 {ROUNDS} 轮"
    if _unreflected(rs):
        return f"第 {_unreflected(rs)} 轮查完还没反思：有没有锁得太死、该放开让 agent 自由探索的（ar precheck reflect）"
    if not rs[-1]["clean"]:                                   # 满 3 轮：改由用户判断，之后按他的意思改也不用再查
        return None if len(rs) >= MAX_ROUNDS else f"第 {len(rs)} 轮还有问题没解决，改完再查一轮"
    now = _hashes(root, files)
    changed = [f for f in files if now[f] != rs[-1]["files"][f]]
    return "检查之后又改过 " + "、".join(changed) + "，要再查一轮" if changed else None


def notes(root: Path) -> list[str]:
    """拿给用户确认时必须一起说的话。"""
    rs = _rounds(root)
    if not rs:
        return []
    out = []
    if not rs[-1]["clean"] and len(rs) >= MAX_ROUNDS:
        bad = "、".join(k for k, v in rs[-1]["results"].items() if v != "APPROVED")
        out.append(f"查了 {len(rs)} 轮仍有问题没谈拢（{bad}），逐条讲给用户，由他判断")
    if any(r.get("reflect") for r in rs):
        out.append("反思里建议放开、但你没采纳的，以及标了「要问用户」的，逐条讲给用户，由他定锁不锁（协作 agent 的在 reviews/precheck_reflect/）")
    lack = {n for r in rs for n in r["missing"] + ((r.get("reflect") or {}).get("missing") or [])}
    if lack:
        out.append("这些协作 agent 有的轮次没查成：" + "、".join(sorted(lack)) + "。如实告诉用户")
    return out


def run(root: Path, files: list[str], mine: Path, *, runner=None) -> dict:
    from .project import update_state
    text = mine.read_text(encoding="utf-8") if mine.is_file() else ""
    lack = [f for f in files if f not in text]
    last = next((l for l in reversed(text.splitlines()) if l.strip()), "")
    m = rv._VERDICT_LINE.match(last)
    if len(text.strip()) < 100 or lack or not m:
        raise ARError("先自己独立查一遍，写成文件再用 --mine 指过来（内容不会发给协作 agent）。每份文件都要写到，"
                      "最后一行写 VERDICT: APPROVED 或 VERDICT: REVISE" + ("。还没写到：" + "、".join(lack) if lack else ""))
    old, sha, before = _rounds(root), sha256_file(mine), _hashes(root, files)
    if any(r["mine"] == sha for r in old):
        raise ARError("这是上一轮用过的检查结果。每一轮都要重新从头查一遍，另写一份")
    # 换了一批文件，或上一组已经查满 3 轮：重新开始数
    keep = [] if len(old) >= MAX_ROUNDS or (old and set(old[-1]["files"]) != set(files)) else old
    if _unreflected(keep):
        raise ARError(f"第 {_unreflected(keep)} 轮查完还没反思，先运行 ar precheck reflect --mine <你的反思>")
    kw = {"runner": runner} if runner else {}
    ask = PROMPT.format(files="\n".join(f"- {f}" for f in files))
    late = early(root) if "PLAN.md" in files else []
    if late:
        ask += "「现在做」里这几行看着像收尾活，逐条说明该留还是该挪：\n" + "\n".join(f"- {x[:200]}" for x in late) + "\n"
    res = rv.review_all(root, GATE, ask, fresh=True, **kw)
    if _hashes(root, files) != before:
        raise ARError("检查期间文件被改过，这一轮不算。确认内容后重查")
    results = {"main": m.group(1).upper(), **{r.reviewer: r.status for r in res.results}}
    missing = [k for k, v in results.items() if v == "UNAVAILABLE"]
    broken = [k for k, v in results.items() if v not in (*rv.VERDICTS, "UNAVAILABLE")]
    if broken:
        raise ARError("这一轮不算，没有给出结论：" + "、".join(f"{r.reviewer} {r.status} {r.detail[:120]}" for r in res.results if r.reviewer in broken) + "。处理后重查")
    rec = {"time": now_iso(), "files": before, "mine": sha, "results": results, "missing": missing,
           "clean": all(v == "APPROVED" for k, v in results.items() if k not in missing),
           "sids": {r.reviewer: r.session_id for r in res.results if r.session_id}, "reflect": None}
    update_state(lambda st: st.__setitem__("precheck", keep + [rec]), root)
    return {"n": len(keep) + 1, "rec": rec, "results": res.results}


def reflect(root: Path, mine: Path, *, runner=None) -> dict:
    """一轮查完后的反思。主力先写好自己的，再由每个协作 agent 接着它刚才那次检查的对话反思。"""
    from . import collab
    from .project import update_state
    rs = _rounds(root)
    n = _unreflected(rs)
    if not n:
        raise ARError("现在没有要反思的：先查完一轮（ar precheck run），前两轮每轮反思一次")
    text, files = mine.read_text(encoding="utf-8") if mine.is_file() else "", list(rs[n - 1]["files"])
    lack = [f for f in files if f not in text]
    if len(text.strip()) < 100 or lack or not re.search(r"放开[：:]|继续锁[：:]", text):
        raise ARError("先自己反思，写成文件再用 --mine 指过来（内容不会发给协作 agent）：每份文件里写死的东西逐条写「放开：…」或「继续锁：…」和理由"
                      + ("。还没写到：" + "、".join(lack) if lack else ""))
    sha = sha256_file(mine)
    if any((r.get("reflect") or {}).get("mine") == sha for r in rs):
        raise ARError("这是上一轮用过的反思。文件改过了，重新想一遍，另写一份")
    ask, said = REFLECT.format(files="\n".join(f"- {f}" for f in files)), {}
    for r in rv.load_roles(root)["reviewers"]:
        why = ""
        for sid in dict.fromkeys([(rs[n - 1].get("sids") or {}).get(r["name"]), None]):       # 旧对话接不上就用全新的
            try:
                with rv._exclusive(root):
                    said[r["name"]] = collab._call(root, r["name"], "precheck_reflect", ask, write=False, fresh=True, runner=runner,
                                                   timeout=1800, footer="", sid=sid)[0]
                break
            except ARError as e:
                why = str(e)
        else:
            said[r["name"]] = f"没查成：{why}"
    missing = [k for k, v in said.items() if v.startswith("没查成：")]

    def f(st):
        st["precheck"][n - 1]["reflect"] = {"time": now_iso(), "mine": sha, "missing": missing}
    update_state(f, root)
    return {"n": n, "said": said}


def require(root: Path, files: list[str], what: str) -> None:
    """没查过就不让 agent 往下走；用户本人在终端里可以选择跳过。"""
    done = {e.get("path") for e in locks.load_locks(root)["unlock_log"]}
    files = [f for f in files if f not in done]
    why = pending(root, files) if files else None
    if not why:
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError(f"{why}。先照 .claude/commands/ar-precheck.md 查完，再请用户确认")
    if input(f"[注意] {why}。仍然要{what}吗？输入 yes：").strip() != "yes":
        raise ARError("已取消")


def _files(root: Path, given: list[str]) -> list[str]:
    out = [rel_in_root(root, f, what="要检查的文件") for f in given] or FILES
    bad = [f for f in out if f not in FILES]
    if bad:
        raise ARError("只查这三份：" + "、".join(FILES))
    return [f for f in FILES if f in out]


def _cmd(a):
    root = find_project_root()
    files = _files(root, a.files)
    if a.action == "reflect":
        if not a.mine:
            raise ARError("要写 --mine：你自己先写好的反思")
        r = reflect(root, root / rel_in_root(root, a.mine, what="你的反思"))
        print(f"第 {r['n']} 轮反思：")
        for k, v in r["said"].items():
            print(f"\n[{k}]\n" + re.sub(r"\n{3,}", "\n\n", v.strip()))
        print("\n和你自己的放在一起，逐条定：采纳的改进文件（INNOVATION.md 写进「可变范围」，PLAN.md 写明「放开，由 agent 自己探索」），"
              "不采纳的写理由。" + ("改完查第 2 轮。" if r["n"] == 1 else "拿不准的先不改，列给用户定；改了文件就要再查一轮。"))
        files = list(_rounds(root)[-1]["files"])
    if a.action == "run":
        if not a.mine:
            raise ARError("要写 --mine：你自己先独立查完的结果")
        r = run(root, files, root / rel_in_root(root, a.mine, what="你的检查结果"))
        print(f"第 {r['n']} 轮：主力 {r['rec']['results']['main']}")
        for x in r["results"]:
            body = re.sub(r"\n{3,}", "\n\n", x.text.strip())
            print(f"\n[{x.reviewer}] {x.status} {x.detail[:200]}\n{body}")
        print()
    why = pending(root, files)
    print(f"[还不能给用户确认] {why}" if why else "[可以拿给用户确认]")
    for x in early(root) if "PLAN.md" in files else []:
        print("[像是收尾活] 「现在做」里有：", x[:200], "。现在不做它主线能开干的，挪到「以后再做」")
    for x in notes(root):
        print("[要告诉用户]", x)
    return 1 if why and a.action == "status" else 0


def register(sub):
    s = sub.add_parser("precheck", help="主线、评测标准、方案给用户确认前，主力和协作 agent 各自独立查两轮，每轮查完反思一次有没有锁得太死")
    s.add_argument("action", choices=["run", "reflect", "status"])
    s.add_argument("files", nargs="*", help="默认三份都查：" + "、".join(FILES))
    s.add_argument("--mine", help="你自己这一轮先独立查完的结果；reflect 时是你自己的反思")
    s.set_defaults(func=_cmd)
