"""交接单第一次写好后，主力和每个协作 agent 再确认一遍有没有漏掉重要的东西。压缩满 3 次、换主力、换设备都一样。

- 主力先自己重查，写成文件（--mine）；再由每个协作 agent 在它自己的旧对话里查：它还记得做过什么，才看得出漏了什么。
  旧对话没了就用全新的对话，对照项目文件查。
- 有人指出遗漏就补，补完再确认一次；最多两次，不找用户，不卡住交接。
- 协作 agent 没查成的（没额度、连不上）记下来，接手的新会话会看到。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import collab, review as rv, session
from .common import ARError, load_yaml, now_iso

MAX = 2
KIND = "handoff_check"
PROMPT = """主力刚写好一份交接单：{file}。接手的是一个全新的 agent，它看不到以前的任何对话，也可能在另一台电脑上，只能靠这份交接单和项目文件接着干。
请完整读一遍这份交接单，凭你记得的内容，再对照项目文件，确认有没有漏掉重要的东西、有没有写错。重点看：
1. 用户的要求和偏好、已经定下的决定、否决过的路线和原因，有没有漏掉或写走样。
2. 进展和结果：做完的、在跑的、没做的、没验证的，数字对不对，结果存在哪。
3. 你提过、讨论过、写过的东西，还没解决的有没有写进去；写给你自己的那一节够不够全新的你接着做。
4. 必要的文件写没写、路径在不在；现在在做什么、下一步的第一步，能不能照着直接动手；卡点和目前的想法有没有漏。
只说漏了会让接手的人做错、重做或违反用户要求的，逐条写清漏了什么、该补什么、依据在哪；措辞和无关细节不用提。记不清的不要编。不修改任何文件。
不要看 reviews/handoff_check/ 文件夹：别人的检查结果在里面，这次要你独立判断。
有必须补、必须改的，最后一行写 VERDICT: REVISE；没有就写 VERDICT: APPROVED。
"""


def _text(root: Path, ho: str) -> str:
    """协作 agent 的总结并进来、填写完整之后的内容。"""
    session.handoff_complete(root, ho)
    return session.handoff_path(root, ho).read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rounds(root: Path, ho: str) -> list[dict]:
    d = (load_yaml(root / "STATE.yaml") or {}).get(KIND) or {}
    return d.get("rounds") or [] if d.get("handoff") == ho else []


def pending(root: Path, ho: str) -> str | None:
    """能不能交出去；能就返回 None，不能返回原因。"""
    rs = _rounds(root, ho)
    if not rs:
        return "交接单还没有和协作 agent 二次确认过有没有遗漏"
    if len(rs) >= MAX:                                        # 第二次提出的由主力补上就交，不再来回
        return None
    if not rs[-1]["clean"]:
        return "二次确认时有人指出了遗漏，补上后再确认一次"
    return None if _sha(_text(root, ho)) == rs[-1]["sha"] else "确认之后交接单又改过，再确认一次"


def require(root: Path, ho: str) -> None:
    why = pending(root, ho)
    if why:
        raise ARError(f"{why}：照 .claude/commands/ar-handoff.md 第 5 步，运行 ar handoff check {ho} --mine <你自己重查的结果>")


def _ask(root: Path, name: str, text: str, runner) -> tuple[str, str]:
    """返回 (结论, 回答)。先在旧对话里问；问不了再开新对话。"""
    old, why = rv._sessions(root), []
    sids = [x for x in ((old.get(k) or {}).get("session_id") for k in (name, name + "#code")) if x]
    for sid in sids[:1] + [None]:
        try:
            with rv._exclusive(root):
                got, _, _ = collab._call(root, name, KIND, text, write=False, fresh=True, runner=runner, timeout=1200, footer="", sid=sid)
            return rv._verdict(got) or "REVISE", got          # 没写结论的当有意见，由主力看
        except ARError as e:
            why.append(str(e))
    return "UNAVAILABLE", "；".join(why)


def run(root: Path, ho: str, mine: Path, *, runner=None) -> dict:
    from .project import update_state
    before = _text(root, ho)
    own = mine.read_text(encoding="utf-8") if mine.is_file() else ""
    verdict, sha = rv._verdict(own), _sha(own)
    if len(own.strip()) < 100 or not verdict:
        raise ARError("先自己把交接单从头重查一遍，写成文件再用 --mine 指过来（内容不会发给协作 agent）：逐节写看到了什么、漏了什么，"
                      "最后一行写 VERDICT: APPROVED 或 VERDICT: REVISE")
    rs = _rounds(root, ho)
    if any(r["mine"] == sha for r in rs):
        raise ARError("这是上一次用过的检查结果。要重新从头查一遍，另写一份")
    text = PROMPT.format(file=session.handoff_path(root, ho).relative_to(root).as_posix())
    said = {r["name"]: _ask(root, r["name"], text, runner) for r in rv.load_roles(root)["reviewers"]}
    if _text(root, ho) != before:
        raise ARError("确认期间交接单被改过，这一次不算。确认内容后重来")
    results = {"main": verdict, **{k: v[0] for k, v in said.items()}}
    rec = {"time": now_iso(), "sha": _sha(before), "mine": sha, "results": results,
           "clean": all(v in {"APPROVED", "UNAVAILABLE"} for v in results.values())}
    rs = rs + [rec] if len(rs) < MAX else [rec]
    update_state(lambda st: st.__setitem__(KIND, {"handoff": ho, "rounds": rs}), root)
    return {"n": len(rs), "rec": rec, "said": said}


def note(root: Path, ho: str) -> str | None:
    """给接手的新会话看：确认时没查成的、最后一次还有意见的。"""
    rs = _rounds(root, ho)
    if not rs:
        return None
    lack = [k for k, v in rs[-1]["results"].items() if v == "UNAVAILABLE"]
    out = (["没能确认的协作 agent：" + "、".join(lack)] if lack else []) + \
        ([] if rs[-1]["clean"] else [f"最后一次确认仍有人提出遗漏，原主力补过但没再确认，原话在 reviews/{KIND}/"])
    return f"[交接单二次确认] 做了 {len(rs)} 次。" + "；".join(out) if out else None


def show(root: Path, ho: str, r: dict) -> str:
    L = [f"第 {r['n']} 次确认：主力 {r['rec']['results']['main']}"]
    for name, (v, body) in r["said"].items():
        L.append(f"\n[{name}] {'没查成' if v == 'UNAVAILABLE' else v}\n" + re.sub(r"\n{3,}", "\n\n", body.strip()))
    why = pending(root, ho)
    L.append("\n" + (f"[还不能交接] {why}" if why else "[可以交接]" + ("" if r["rec"]["clean"] else " 把还缺的补上再提交，不用再确认")))
    return "\n".join(L)
