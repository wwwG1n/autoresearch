"""规则冲突检查：全局规则、项目原有规则、项目记忆，可能和本框架的规则打架。

程序只负责找全这些文件、盯着它们有没有变；意思上冲不冲突由主力逐条读、逐条比，
冲突写进 RULE_CONFLICTS.yaml，由用户判断。没登记过比对结果，新项目不能开工。

- ar rules scan               列出要比对的文件，建好冲突表
- ar rules confirm [--none]   用户都判断完了就登记；一条冲突都没有用 --none
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .common import ARError, TEMPLATE_DIR, find_project_root, load_yaml, now_iso

HOME = Path.home()
FILE = "RULE_CONFLICTS.yaml"
FIELDS = {"framework": "框架规则的原话和出处", "other": "另一条规则的原话", "where": "另一条在哪个文件",
          "difference": "哪里打架，按哪边分别会怎样", "decision": "用户的决定（原话，不能替他写）"}
HEAD = """# 规则冲突表：别处的规则和框架规则打架的地方，由用户判断。ar rules confirm 会检查填全了没有
# 判断过的照 decision 做；用户改主意就改这里，再运行一次 ar rules confirm
conflicts: []
# - framework: ""    # 框架规则的原话和出处
#   other: ""        # 另一条规则的原话
#   where: ""        # 另一条在哪个文件
#   difference: ""   # 哪里打架，按哪边分别会怎样
#   decision: ""     # 用户的决定，写原话，不能替他写
"""


def _own(root: Path, name: str) -> str | None:
    """项目 CLAUDE.md / AGENTS.md 里不属于框架的部分；全是框架模板就返回 None。"""
    from .project import AR_MARK
    try:
        text = (root / name).read_text(encoding="utf-8", errors="replace")
        tpl = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    except OSError:
        return None
    if AR_MARK in text:
        return text.split(AR_MARK, 1)[0].strip() or None
    return None if text.strip() == tpl.strip() else text


def _parents(root: Path) -> list[Path]:
    return list(root.resolve().parents)


def sources(root: Path) -> dict[str, bytes]:
    """{文件: 内容}。只读，不改任何一个。"""
    out: dict[str, bytes] = {}

    def add(key: str, p: Path):
        try:
            data = p.read_bytes() if p.is_file() else b""
        except OSError as e:
            data = f"读不了：{e}".encode()
        if data.strip():
            out[key] = data

    def tree(key: str, d: Path):
        for p in sorted(d.rglob("*.md")) if d.is_dir() else []:
            add(f"{key}/{p.relative_to(d).as_posix()}", p)
    for f in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".codex/AGENTS.override.md", ".gemini/GEMINI.md"):
        add(f"~/{f}", HOME / f)
    tree("~/.claude/rules", HOME / ".claude" / "rules")
    seen = {HOME / ".claude" / "CLAUDE.md"}
    for d in _parents(root):                          # 上级文件夹的规则也会被自动读进来
        for f in ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", "AGENTS.md", "GEMINI.md"):
            if d / f not in seen:
                add((d / f).as_posix(), d / f)
    for f in ("CLAUDE.md", "AGENTS.md"):
        own = _own(root, f)
        if own:
            out[f] = own.encode("utf-8")
    for f in ("CLAUDE.local.md", ".claude/CLAUDE.md", "GEMINI.md"):
        add(f, root / f)
    tree(".claude/rules", root / ".claude" / "rules")
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root.resolve()))
    tree(f"~/.claude/projects/{slug}/memory", HOME / ".claude" / "projects" / slug / "memory")
    return out


def _marks(root: Path) -> dict[str, str]:
    return {k: hashlib.sha256(v.replace(b"\r\n", b"\n")).hexdigest()[:16] for k, v in sources(root).items()}


def changed(root: Path, st: dict) -> list[str]:
    """上次登记之后新增或改过的文件。少了的不算：换设备后本来就不一定都有。"""
    old = (st.get("rules_checked") or {}).get("files") or {}
    return [k for k, v in _marks(root).items() if old.get(k) != v]


def pending(root: Path, st: dict) -> str | None:
    """还不能开工的原因；可以开工返回 None。"""
    new = changed(root, st)
    if not new:
        return None
    what = "这些规则改过，还没重新比对" if st.get("rules_checked") else "还没比对别处的规则和框架规则有没有冲突"
    return f"{what}：{'、'.join(new[:8])}" + (f" 等 {len(new)} 个" if len(new) > 8 else "")


def conflicts(root: Path) -> list[dict]:
    d = load_yaml(root / FILE, default={}) or {}
    c = d.get("conflicts") if isinstance(d, dict) else None
    if c is None and not (root / FILE).exists():
        return []
    if not isinstance(c, list) or not all(isinstance(x, dict) for x in c):
        raise ARError(f"{FILE} 的 conflicts 要写成列表，每条按文件里的格式")
    return c


def undecided(root: Path) -> list[str]:
    return [str(c.get("difference") or c.get("other") or f"第 {i} 条") for i, c in enumerate(conflicts(root), 1)
            if not str(c.get("decision") or "").strip()]


def confirm(root: Path, none: bool = False) -> int:
    from .project import update_state
    cs = conflicts(root)
    probs = [f"第 {i} 条缺 {k}（{v}）" for i, c in enumerate(cs, 1) for k, v in FIELDS.items() if not str(c.get(k) or "").strip()]
    if probs:
        raise ARError("还不能登记：\n  - " + "\n  - ".join(probs))
    if none == bool(cs):
        raise ARError(f"{FILE} 里有 {len(cs)} 条冲突，不要写 --none" if cs else
                      f"{FILE} 里一条都没有。逐条比过、确实没有冲突，就用 ar rules confirm --none，并告诉用户比对了哪些文件")
    files = _marks(root)

    def f(st):
        old = (st.get("rules_checked") or {}).get("files") or {}
        st["rules_checked"] = {"files": {**old, **files}, "time": now_iso(), "conflicts": len(cs)}
    update_state(f, root)
    return len(cs)


def _cmd(a):
    from .project import load_state
    root = find_project_root()
    if a.action == "confirm":
        n = confirm(root, a.none)
        print(f"已登记：{n} 条冲突，都由用户判断过" if n else "已登记：没有冲突")
        return
    if not (root / FILE).exists():
        (root / FILE).write_text(HEAD, encoding="utf-8")
    new, src = set(changed(root, load_state(root))), sources(root)
    if not src:
        print("没有找到别处的规则，不用比对")
        return
    print("要和框架规则（CLAUDE.md、.claude/commands/）比对的文件，里面用 @ 引用的文件也要读：")
    for k in src:
        print(f"  {'[要比对]' if k in new else '[比过了]'} {k}")
    if new:
        print(f"逐条读完，有冲突就写进 {FILE}，一条条讲给用户判断。不自己挑，也不改用户的全局规则和记忆")
    for x in undecided(root):
        print("[等用户判断]", x)


def register(sub):
    s = sub.add_parser("rules", help="规则冲突检查：scan / confirm")
    s.add_argument("action", choices=["scan", "confirm"])
    s.add_argument("--none", action="store_true", help="逐条比过，一条冲突都没有")
    s.set_defaults(func=_cmd)
