"""公共工具：项目根目录定位、YAML 读写（原子写 + 文件锁）、哈希、时间。"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import yaml

STATE_FILE = "STATE.yaml"
FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = FRAMEWORK_ROOT / "templates" / "project"

# 发给协作 agent 的每份任务都带上（完整五条在项目的 CLAUDE.md 开头）
IRON = ("先跑通主线、拿到第一个真实结果：不要建议现在就做不拦路的活（和对手对比、多种子、消融、防审稿人质疑的公平对照、补环境、历史对账）。\n"
        "只守真正会毁掉结论的底线：数据泄漏、算分错误、训练和测试没隔开。不为显得严谨加流程。\n"
        "用短句、大白话写，不自造简称；避不开的专业词顺手解释半句。\n")
# 目录哈希时忽略的缓存类文件（运行评测会自动生成，清理磁盘时也允许删除）
HASH_IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".ipynb_checkpoints"}
HASH_IGNORE_SUFFIXES = {".pyc", ".pyo", ".tmp"}
HASH_IGNORE_NAMES = {".DS_Store", "Thumbs.db"}

# 全局 --project 参数（cli.main 设置），优先级：显式 start > --project > AR_PROJECT > 当前目录
_PROJECT_OVERRIDE: str | None = None


class ARError(Exception):
    """框架内可预期的错误（给人看的中文信息）。"""


def set_project_override(path: str | None) -> None:
    global _PROJECT_OVERRIDE
    _PROJECT_OVERRIDE = path


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def find_project_root(start: str | os.PathLike | None = None) -> Path:
    """向上找含 STATE.yaml 的目录。显式传 start 时只看 start（hook 按目标路径找项目，不能被环境变量带偏）。"""
    if start is None:
        explicit = _PROJECT_OVERRIDE or os.environ.get("AR_PROJECT")
        if explicit:
            p = Path(explicit).resolve()
            if (p / STATE_FILE).is_file():
                return p
            raise ARError(f"指定的项目 {explicit} 下没有 {STATE_FILE}")
    cur = Path(start or os.getcwd()).resolve()
    for d in [cur, *cur.parents]:
        if (d / STATE_FILE).is_file():
            return d
    raise ARError(f"从 {cur} 向上找不到 {STATE_FILE}，当前不在 autoresearch 项目里（先运行 ar init）")


def load_yaml(path: Path, default: Any = ...) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        if default is not ...:
            return default
        raise ARError(f"文件不存在：{path}")
    except yaml.YAMLError as e:
        raise ARError(f"{path} 不是合法的 YAML：{e}")
    if data is None and default is not ...:
        return default
    return data


def _replace_with_retry(src: str, dst: Path, tries: int = 20) -> None:
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:  # Windows 上目标被其他进程短暂打开
            if i == tries - 1:
                raise
            time.sleep(0.05 * (i + 1))


def save_yaml(path: Path, data: Any, header: str = "") -> None:
    """原子写：同目录唯一临时文件 → flush/fsync → replace；失败时清理临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if header:
                f.write(header.rstrip("\n") + "\n")
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = 30.0, stale: float = 120.0):
    """跨进程互斥：创建 <path>.lock（O_EXCL）。超过 stale 秒的锁视为残留，自动清除。"""
    lock = path.with_name(path.name + ".lock")
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now_iso()}".encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > stale:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                raise ARError(f"等待文件锁超时：{lock}（如果确认没有其他进程在写，可手动删除它）")
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


@contextlib.contextmanager
def process_lock(path: Path, busy: str):
    """整段操作独占（系统级文件锁，进程退出自动释放，不会残留）。已被占用就报错，不等待。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ARError(busy)
        yield                                                # 关闭文件时系统自动解锁


def update_yaml(path: Path, fn: Callable[[Any], Any], header: str = "", default: Any = ...) -> Any:
    """加锁的读-改-写，避免巡查、CLI 并发更新时丢失修改。fn 返回新数据。"""
    with file_lock(path):
        data = load_yaml(path, default=default)
        new = fn(data)
        save_yaml(path, new, header=header)
        return new


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_ignored(rel_parts: tuple[str, ...]) -> bool:
    if any(p in HASH_IGNORE_DIRS for p in rel_parts[:-1]):
        return True
    name = rel_parts[-1]
    return name in HASH_IGNORE_NAMES or Path(name).suffix in HASH_IGNORE_SUFFIXES


def iter_tree_files(path: Path):
    """遍历目录下文件（跟随符号链接，防环），返回 (相对 posix 路径, 绝对路径)，按相对路径字符串排序。"""
    out, seen = [], set()
    for dirpath, dirnames, filenames in os.walk(path, followlinks=True):
        st = os.stat(dirpath)
        key = (st.st_dev, st.st_ino)
        if key in seen and st.st_ino != 0:
            dirnames[:] = []
            continue
        seen.add(key)
        dirnames[:] = [d for d in dirnames if d not in HASH_IGNORE_DIRS]
        for fn in filenames:
            ap = Path(dirpath) / fn
            rel = ap.relative_to(path)
            if _hash_ignored(rel.parts) or not ap.is_file():
                continue
            out.append((rel.as_posix(), ap))
    out.sort(key=lambda x: x[0])  # 显式按字符串排序：Windows 和 Linux 结果一致
    return out


def sha256_tree(path: Path) -> str:
    """目录哈希：把 (相对路径, 文件哈希) 按相对路径排序串起来再哈希。忽略缓存文件。"""
    if not path.is_dir():
        raise ARError(f"{path} 不是目录或不存在")
    h = hashlib.sha256()
    for rel, ap in iter_tree_files(path):
        h.update(rel.encode("utf-8") + b"\0" + sha256_file(ap).encode() + b"\n")
    return h.hexdigest()


def append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


def rel_in_root(root: Path, p: str | os.PathLike, *, what: str = "路径") -> str:
    """把路径规范成相对项目根的 posix 字符串；逃出项目根就报错。"""
    pp = Path(p)
    ap = (pp if pp.is_absolute() else root / pp).resolve()
    try:
        rel = ap.relative_to(root.resolve()).as_posix()
    except ValueError:
        raise ARError(f"{what} {p} 不在项目目录 {root} 内")
    return rel
