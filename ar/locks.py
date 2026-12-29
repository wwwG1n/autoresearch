"""P0-1 锁定机制。

威胁模型（如实写明）：agent 和人是同一个系统用户。hook 能挡住"顺手改"和常见绕过，
但挡不住 agent 存心写脚本去改文件。所以分两层：
  1. hook（hook_pretooluse.py）：在工具调用前拦截对锁定/受保护路径的写操作；
  2. verify（本文件）：逐文件清单 + 项目外见证副本，任何改动（包括改 LOCKS.yaml 洗白）都会被发现，
     各关口（跑前审查、睡眠巡查、早报）都会跑 verify。
真正的强隔离需要不同系统用户或只读挂载，不在本框架范围内。

- ar lock add <路径...>：登记路径（文件记哈希；目录记逐文件清单，含空目录和符号链接）
- ar lock verify：重算并逐项比对，同时核对见证副本；有问题退出码 1，并列出具体文件
- ar unlock <路径> --reason：交互式确认（防误操作，不是安全边界；真正的约束是 hook + verify）
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

from .common import (ARError, FRAMEWORK_ROOT, file_lock, find_project_root, load_yaml, now_iso,
                     save_yaml, sha256_file)

LOCKS_FILE = "LOCKS.yaml"
# 无论是否登记，agent 都不能改的项目内路径
ALWAYS_PROTECTED = [LOCKS_FILE, "STATE.yaml", ".claude", ".codex", ".agents", ".git"]
WITNESS_DIR = Path.home() / ".autoresearch" / "witness"
IS_WIN = os.name == "nt"


# ---------------- 路径规范 ----------------
def key(rel: str) -> str:
    """比较用的路径键：Windows 不区分大小写、会忽略结尾的点和空格。"""
    parts = [p.rstrip(". ") if IS_WIN else p for p in rel.split("/")]
    s = "/".join(parts)
    return s.casefold() if IS_WIN else s


def _plain(p: str | os.PathLike) -> str:
    """去掉 Windows 扩展路径前缀，统一成绝对 posix 形式（不解析链接）。"""
    t = str(p).replace("\\", "/")
    if IS_WIN:
        if t.upper().startswith("//?/UNC/"):
            t = "//" + t[8:]
        elif t.startswith(("//?/", "//./")):
            t = t[4:]
    return os.path.abspath(t).replace("\\", "/")


def _real(p: str | os.PathLike) -> str:
    """解析符号链接、Junction 和 8.3 短路径（不存在的尾部原样保留）。"""
    return _plain(os.path.realpath(_plain(p)))


def _rel_parts(base: str, p: str) -> str | None:
    """p 在 base 内时返回相对路径（按路径段比较），base 本身返回 '.'，否则 None。"""
    b, a = [x for x in base.split("/") if x], [x for x in p.split("/") if x]
    if len(a) < len(b) or [key(x) for x in a[:len(b)]] != [key(x) for x in b]:
        return None
    return "/".join(a[len(b):]) or "."


def rel_of(root: Path, p: str | os.PathLike) -> str | None:
    """路径相对项目根的 posix 形式；在项目外返回 None。根本身返回 '.'。
    先按字面路径比较，再按真实路径比较（项目目录经由 Junction/短路径访问时）。"""
    pp = p if Path(p).is_absolute() else root / p
    r = _rel_parts(_plain(root), _plain(pp))
    return r if r is not None else _rel_parts(_real(root), _real(pp))


def outside_protected() -> list[Path]:
    """项目外也不许 agent 改的位置：框架源码、Claude 用户设置、见证副本。"""
    return [FRAMEWORK_ROOT, Path.home() / ".claude", Path.home() / ".autoresearch"]


def is_link(p: Path) -> bool:
    """符号链接或 Windows Junction（is_symlink 认不出 Junction）。"""
    return p.is_symlink() or bool(getattr(os.path, "isjunction", lambda _: False)(p))


# ---------------- 清单 ----------------
def _link_mark(p: Path) -> str:
    """链接记录指向；指向文件时连内容一起记，防止目标内容悄悄变化。"""
    mark = f"L:{os.readlink(p)}"
    return f"{mark}|F:{sha256_file(p)}" if p.is_file() else mark


def manifest(path: Path) -> dict[str, str]:
    """目录逐项清单：F:<sha256> 文件，D 目录（含空目录），L:<目标> 链接（不进入链接指向的目录）。"""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        d = Path(dirpath)
        for name in list(dirnames):
            p = d / name
            linked = is_link(p)
            out[p.relative_to(path).as_posix()] = _link_mark(p) if linked else "D"
            if linked:
                dirnames.remove(name)
        for name in filenames:
            p = d / name
            out[p.relative_to(path).as_posix()] = _link_mark(p) if is_link(p) else f"F:{sha256_file(p)}"
    return dict(sorted(out.items()))


def _entry_for(root: Path, rel: str) -> dict:
    p = root / rel
    if is_link(p):
        raise ARError(f"{rel} 是链接，不能锁定（请锁定它指向的真实文件或目录）")
    if p.is_dir():
        m = manifest(p)
        bad = [k for k, v in m.items() if v.startswith("L:") and "|F:" not in v]
        if bad:
            raise ARError(f"{rel} 里有指向目录的链接 {bad[:3]}：目标内容变化无法发现。"
                          f"请改放文件清单（每个文件的哈希），或把真实内容放进来")
        return {"path": rel, "kind": "dir", "manifest": m}
    if p.is_file():
        return {"path": rel, "kind": "file", "sha256": sha256_file(p)}
    raise ARError(f"{rel} 不存在")


# ---------------- LOCKS.yaml 与见证副本 ----------------
def load_locks(root: Path) -> dict:
    data = load_yaml(root / LOCKS_FILE, default={})
    if not isinstance(data, dict):
        raise ARError("LOCKS.yaml 内容不是映射")
    for k in ("locked", "unlock_log"):
        if not isinstance(data.get(k), list):
            data[k] = []
    return data


def locked_paths(root: Path) -> list[str]:
    return [e["path"] for e in load_locks(root)["locked"] if isinstance(e, dict) and e.get("path")]


def locked_at(text: str) -> list[str]:
    """从一份 LOCKS.yaml 的文字里读出锁了哪些路径（合并另一台的改动时用）。"""
    import yaml
    return [e["path"] for e in (yaml.safe_load(text) or {}).get("locked") or [] if isinstance(e, dict) and e.get("path")]


def _project_id(root: Path) -> str:
    return hashlib.sha256(key(_real(root)).encode()).hexdigest()[:16]


def witness_path(root: Path) -> Path:
    return WITNESS_DIR / f"{_project_id(root)}.sha256"


def _write_witness(root: Path) -> None:
    wp = witness_path(root)
    wp.parent.mkdir(parents=True, exist_ok=True)
    tmp = wp.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(f"{sha256_file(root / LOCKS_FILE)}  {_real(root)}\n", encoding="utf-8")
    os.replace(tmp, wp)


def _save_locks(root: Path, data: dict) -> None:
    save_yaml(root / LOCKS_FILE, data, header="# 锁定清单：由 ar lock / ar unlock 维护，agent 不能改。")
    _write_witness(root)


def init_witness(root: Path) -> None:
    """ar init 时建立见证；之后见证缺失一律视为异常。"""
    _write_witness(root)


def _check_witness(root: Path) -> str | None:
    wp = witness_path(root)
    fix = "如果是人移动或恢复了项目，请由人核对后在终端运行 ar lock rewitness"
    if not (root / LOCKS_FILE).is_file():
        return "LOCKS.yaml 不见了"
    if not wp.exists():
        return f"见证副本 {wp} 不存在，无法确认 LOCKS.yaml 没被改过。{fix}"
    expected = (wp.read_text(encoding="utf-8").split() or [""])[0]
    if expected != sha256_file(root / LOCKS_FILE):
        return f"LOCKS.yaml 与项目外见证副本不一致：锁定清单不是通过 ar lock/unlock 改的。{fix}"
    return None


def _require_tty(what: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError(f"{what}只能由人在交互式终端里执行（当前不是交互式终端）")


def rewitness(root: Path) -> None:
    """项目被人移动/恢复后，由人核对清单并重建见证副本。"""
    _require_tty("重建见证副本")
    print("当前锁定项：", ", ".join(locked_paths(root)) or "（空）")
    if input("确认以上清单就是你批准的内容？输入 yes：").strip() != "yes":
        raise ARError("已取消")
    _write_witness(root)


# ---------------- 操作 ----------------
def add(root: Path, paths: list[str], reason: str) -> list[dict]:
    with file_lock(root / LOCKS_FILE):
        return _add(root, paths, reason)


def _add(root: Path, paths: list[str], reason: str) -> list[dict]:
    w = _check_witness(root)
    if w:
        raise ARError(f"拒绝在锁定清单可疑时继续加锁：{w}")
    data = load_locks(root)
    existing = {key(e["path"]) for e in data["locked"]}
    added = []
    for p in paths:
        rel = rel_of(root, p)
        if rel is None:
            raise ARError(f"{p} 不在项目目录内，不能锁定")
        if rel == ".":
            raise ARError("不能锁定整个项目根目录")
        if any(key(rel) == key(a) or key(rel).startswith(key(a) + "/") for a in ALWAYS_PROTECTED):
            raise ARError(f"{rel} 本来就受保护，不需要也不能登记锁定")
        if key(rel) in existing or any(key(rel).startswith(x + "/") or x.startswith(key(rel) + "/") for x in existing):
            raise ARError(f"{rel} 和已锁定的路径重叠。若内容需要变更，必须由人先 ar unlock 再重新锁定")
        rel = _disk_case(root, rel)
        entry = _entry_for(root, rel)
        entry.update({"locked_at": now_iso(), "reason": reason})
        data["locked"].append(entry)
        existing.add(key(rel))
        added.append(entry)
    _save_locks(root, data)
    return added


def _disk_case(root: Path, rel: str) -> str:
    """按磁盘上的真实大小写返回相对路径（Windows 上 EVAL → eval）。不存在的部分原样保留。"""
    if not IS_WIN:
        return rel
    cur, out = root, []
    for part in rel.split("/"):
        try:
            names = os.listdir(cur)
        except OSError:
            names = []
        real = part if part in names else next((n for n in names if key(n) == key(part)), part)
        out.append(real)
        cur = cur / real
    return "/".join(out)


def verify(root: Path) -> list[str]:
    """返回问题列表；空列表表示全部一致。"""
    problems = []
    w = _check_witness(root)
    if w:
        problems.append(w)
    for e in load_locks(root)["locked"]:
        if not isinstance(e, dict) or not e.get("path"):
            problems.append(f"LOCKS.yaml 里有损坏的锁定记录：{str(e)[:80]}")
            continue
        rel, p = e["path"], root / e["path"]
        if is_link(p):
            problems.append(f"{rel}：被替换成了链接")
            continue
        if not p.exists():
            problems.append(f"{rel}：锁定的路径不见了")
            continue
        if _disk_case(root, rel) != rel:
            problems.append(f"{rel}：文件名大小写被改动")
        if e.get("kind") == "file":
            if not p.is_file():
                problems.append(f"{rel}：原来是文件，现在不是")
            elif sha256_file(p) != e.get("sha256"):
                problems.append(f"{rel}：内容被改动")
        elif e.get("kind") == "dir":
            if not p.is_dir():
                problems.append(f"{rel}：原来是目录，现在不是")
                continue
            old, new = e.get("manifest") or {}, manifest(p)
            for k in sorted(set(old) | set(new)):
                if k not in new:
                    problems.append(f"{rel}/{k}：被删除")
                elif k not in old:
                    hint = "（Python 缓存：运行环境应设置 PYTHONDONTWRITEBYTECODE=1）" if (
                        "__pycache__" in k or k.endswith((".pyc", ".pyo"))) else ""
                    problems.append(f"{rel}/{k}：新增{hint}")
                elif old[k] != new[k]:
                    problems.append(f"{rel}/{k}：被改动")
        else:
            problems.append(f"{rel}：锁定记录缺少 kind 字段（LOCKS.yaml 可能被手改）")
    return problems


def unlock(root: Path, path: str, reason: str) -> dict:
    """交互式解锁。TTY 检查和重输路径只是防误操作；agent 无法通过 hook 运行本命令。"""
    _require_tty("解锁")
    if not reason.strip():
        raise ARError("解锁必须写明理由")
    w = _check_witness(root)
    if w:
        raise ARError(f"锁定清单可疑，先排查再解锁（否则会把未授权的改动一并当成已批准）：{w}")
    before = sha256_file(root / LOCKS_FILE)
    rel = rel_of(root, path)
    data = load_locks(root)
    entry = next((e for e in data["locked"] if rel is not None and key(e["path"]) == key(rel)), None)
    if entry is None:
        raise ARError(f"{path} 没有锁定")
    typed = input(f"确认解锁 {entry['path']}？请再输入一遍路径：").strip()
    if key(typed) != key(entry["path"]):
        raise ARError("输入不一致，已取消")
    with file_lock(root / LOCKS_FILE):
        if sha256_file(root / LOCKS_FILE) != before:
            raise ARError("确认期间 LOCKS.yaml 变了，已取消，请重新执行")
        data["locked"].remove(entry)
        data["unlock_log"].append({"path": entry["path"], "time": now_iso(), "reason": reason})
        _save_locks(root, data)
    return entry


def is_protected(root: Path, target: str | os.PathLike, *, include_ancestors: bool = False) -> str | None:
    """target 落在锁定/受保护路径内（或项目外受保护位置）时，返回命中的路径描述；否则 None。
    include_ancestors=True 时，target 是受保护路径的祖先目录（删除/移动它会连带破坏）也算命中。"""
    full = target if Path(target).is_absolute() else root / target
    forms = {_plain(full), _real(full)}          # 字面路径和真实路径都查，防止经由链接绕过
    if any(".system_generated" in Path(x).parts for x in forms):
        return "agy 的原始聊天记录"               # 豁免靠它认用户本人说的话，不能让 agent 改
    for base in outside_protected():
        for ap in forms:
            for b in {_plain(base), _real(base)}:
                if _rel_parts(b, ap) is not None or (include_ancestors and _rel_parts(ap, b) is not None):
                    return str(base)
    protected = [*locked_paths(root), *ALWAYS_PROTECTED]
    for ap in forms:
        for r in {_plain(root), _real(root)}:
            if include_ancestors and _rel_parts(ap, r) is not None:
                return "项目目录"
            rel = _rel_parts(r, ap)
            if rel is None:
                continue
            for lp in protected:
                if _rel_parts(lp, rel) is not None or (include_ancestors and _rel_parts(rel, lp) is not None):
                    return lp
    return None


# ---------------- CLI ----------------
def _cmd_lock(a):
    root = find_project_root()
    if a.action == "add":
        if not a.paths:
            raise ARError("ar lock add 需要至少一个路径")
        from . import precheck
        named = {key(rel_of(root, p) or "") for p in a.paths}
        precheck.require(root, [f for f in precheck.FILES if key(f) in named], "锁定")   # 锁定就是用户确认：之前要先查过两轮
        for e in add(root, a.paths, a.reason or ""):
            n = len(e.get("manifest", {})) if e["kind"] == "dir" else 1
            print(f"已锁定 {e['path']}（{e['kind']}，{n} 项）")
    elif a.action == "verify":
        probs = verify(root)
        if probs:
            print(f"[不一致] 共 {len(probs)} 处：")
            for p in probs:
                print("  -", p)
            return 1
        print(f"[一致] {len(locked_paths(root))} 个锁定项全部一致，见证副本核对通过")
    elif a.action == "rewitness":
        rewitness(root)
        print("已重建见证副本")
    elif a.action == "list":
        for e in load_locks(root)["locked"]:
            print(f"{e['path']}\t{e['kind']}\t{e.get('reason', '')}")


def _cmd_unlock(a):
    root = find_project_root()
    e = unlock(root, a.path, a.reason)
    print(f"已解锁 {e['path']}，理由已记录。改完后请重新 ar lock add。")


def register(sub):
    s = sub.add_parser("lock", help="锁定管理：add / verify / list / rewitness（只能由人执行）")
    s.add_argument("action", choices=["add", "verify", "list", "rewitness"])
    s.add_argument("paths", nargs="*")
    s.add_argument("--reason", default="")
    s.set_defaults(func=_cmd_lock)
    s = sub.add_parser("unlock", help="解锁（只能由人在交互式终端执行）")
    s.add_argument("path")
    s.add_argument("--reason", required=True)
    s.set_defaults(func=_cmd_unlock)
