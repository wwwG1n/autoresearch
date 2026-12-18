"""命令行入口：python -m ar <子命令>。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .common import ARError, find_project_root, load_yaml, set_project_override
from . import project


def _cmd_init(a):
    root = project.init_project(Path(a.path), a.name)
    warns = project.validate_roles(load_yaml(root / "config" / "roles.yaml"))
    print(f"已创建项目：{root}")
    for w in warns:
        print("[警告]", w)


def _cmd_stage(a):
    s = project.set_stage(a.stage)
    print(f"当前阶段：{s['stage']}")


def _cmd_skip(a):
    s = project.skip_stage(a.stage, a.material)
    print(f"已跳过阶段：{s['skipped_stages']}")


def _cmd_roles(a):
    root = find_project_root()
    roles = load_yaml(root / "config" / "roles.yaml")
    warns = project.validate_roles(roles)
    print(f"主力：{roles['main']}")
    for r in roles["reviewers"]:
        print(f"审查员：{r['name']}（{r.get('cli')} / {r.get('model') or '默认模型'}）")
    for w in warns:
        print("[警告]", w)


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

    s = sub.add_parser("roles", help="显示并校验主力和审查员配置")
    s.set_defaults(func=_cmd_roles)

    _register_extensions(sub)
    return p


def _register_extensions(sub):
    """其他模块的子命令在这里挂载（逐步添加）。"""
    for modname in ("locks", "review", "proposal", "lessons", "gate", "remote", "sleep", "preflight", "session"):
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


def main(argv=None) -> int:
    _utf8_console()
    args = build_parser().parse_args(argv)
    set_project_override(args.project)
    try:
        rc = args.func(args)
        return int(rc or 0)
    except ARError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
