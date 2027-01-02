"""命令行入口：python -m ar <子命令>。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .common import ARError, find_project_root, load_yaml, set_project_override
from . import project


def _cmd_init(a):
    root = project.init_project(Path(a.path), a.name)
    if any(project._git(root, "ls-tree", "--name-only", "HEAD~1", check=False).stdout.split()):
        print("[提示] 这个文件夹里本来就有东西。做到一半的项目请改用 ar adopt scan / ar adopt init，会登记代码位置和旧实验")
    from . import models
    told = models.apply_default(root)
    warns = [] if told else project.validate_roles(load_yaml(root / "config" / "roles.yaml"))
    print(f"已创建项目：{root}")
    for x in told:
        print(x)
    from . import intro
    if intro.pending():
        print("[要先做]", intro.pending())
    from .rules import pending
    if pending(root, project.load_state(root)):
        print("[要先做]", pending(root, project.load_state(root)), "。运行 ar rules scan")
    for w in warns:
        print("[警告]", w)


def _cmd_stage(a):
    s = project.set_stage(a.stage)
    print(f"当前阶段：{s['stage']}")
    from . import todo
    print("\n".join(todo.summary(find_project_root())))


def _cmd_skip(a):
    s = project.skip_stage(a.stage, a.material)
    print(f"已跳过阶段：{s['skipped_stages']}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ar", description="AutoResearch 框架命令")
    p.add_argument("-p", "--project", help="项目根目录（默认从当前目录向上查找）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="新建项目")
    s.add_argument("path")
    s.add_argument("--name", required=True)
    s.set_defaults(func=_cmd_init)

    s = sub.add_parser("stage", help="设置当前阶段")
    s.add_argument("stage", choices=project.STAGES)
    s.set_defaults(func=_cmd_stage)

    s = sub.add_parser("skip", help="跳过阶段 1 或 2（需提供材料）")
    s.add_argument("stage", choices=sorted(project.SKIPPABLE))
    s.add_argument("--material", required=True, help="你提供的材料路径（相对项目根目录）")
    s.set_defaults(func=_cmd_skip)

    _register_extensions(sub)
    return p


def _register_extensions(sub):
    """其他模块的子命令在这里挂载（逐步添加）。"""
    for modname in ("locks", "review", "proposal", "lessons", "gate", "remote", "sleep", "preflight", "session", "speed", "models", "quota", "idea", "wait", "watch", "fetch", "collab", "adopt", "sync", "rules", "todo", "selfcheck", "precheck", "intro", "external"):
        try:
            mod = __import__(f"ar.{modname}", fromlist=["register"])
        except ModuleNotFoundError as e:
            if e.name == f"ar.{modname}":
                continue
            raise
        mod.register(sub)


def _utf8_console():
    """Windows 中文终端默认 GBK，打印中文符号会崩；统一改成 UTF-8（无法编码的字符替换）。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


# 项目交给另一台设备后，这台只剩这些命令能用
ANYWHERE = {"sync", "init", "help", "intro", "status", "lock", "unlock", "adopt", "server", "models", "quota", "exempt", "preflight"}


def _check_device(args) -> None:
    if args.cmd in ANYWHERE:
        return
    try:
        root = find_project_root()
    except ARError:
        return
    from .sync import inactive
    why = inactive(root)
    if why:
        raise ARError(why)


def main(argv=None) -> int:
    _utf8_console()
    args = build_parser().parse_args(argv)
    set_project_override(args.project)
    try:
        _check_device(args)
        rc = args.func(args)
        return int(rc or 0)
    except ARError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
