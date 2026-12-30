"""P0-4 项目目录与状态规范：ar init、STATE.yaml、roles.yaml 校验、git 检查点。"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .common import (ARError, STATE_FILE, TEMPLATE_DIR, file_lock, find_project_root, load_yaml,
                     now_iso, rel_in_root, save_yaml, update_yaml)

# 项目里必须存在的目录（设计方案第 4 节；paper/ audit/ 随阶段 6–8 暂缓）
PROJECT_DIRS = [
    "eval", "data_splits", "src", "configs", "runs", "ideas", "diagnosis",
    "remedies", "proposals", "queue", "night_reports", "reviews", "checks", "config",
]

STAGES = ["intro", "0", "1", "2", "3", "4", "5", "5b"]
SKIPPABLE = {"1", "2"}  # 阶段 0 只能简化不能跳过（v3.2）
MODES = ["day", "sleep"]
KNOWN_MODELS = {"claude", "codex", "gemini"}
KNOWN_CLIS = {"claude", "codex", "agy"}
REVIEW_ROLES = {"hard", "broad"}   # hard：代码/实验设计/数字；broad：查新/一致性/过度概括
STATE_HEADER = ("# 项目状态（由 ar 命令维护，不要手改）。字段说明见框架 docs/状态文件说明.md\n"
                "# stage: intro|0|1|2|3|4|5|5b   mode: day|sleep")
SETTINGS_TEMPLATE = ".claude/settings.json"


def _norm_stage(v) -> str:
    return str(v) if v is not None else ""


def init_project(path: Path, name: str) -> Path:
    if not name or not name.strip():
        raise ARError("项目名不能为空")
    if not TEMPLATE_DIR.is_dir():
        raise ARError(f"找不到项目模板目录 {TEMPLATE_DIR}（框架安装不完整）")
    path = path.resolve()
    if (path / STATE_FILE).exists():
        raise ARError(f"{path} 已经是一个项目（存在 {STATE_FILE}），不会覆盖")
    probs = merge_problems(path)
    if probs:
        raise ARError("先解决这些问题：\n  - " + "\n  - ".join(probs))
    # 先校验将要使用的 roles.yaml（已有的优先），失败就不落盘任何东西
    roles_src = path / "config" / "roles.yaml"
    validate_roles(load_yaml(roles_src if roles_src.exists() else TEMPLATE_DIR / "config" / "roles.yaml"))

    path.mkdir(parents=True, exist_ok=True)
    for src in TEMPLATE_DIR.rglob("*"):
        rel = src.relative_to(TEMPLATE_DIR)
        dst = path / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        elif not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        else:
            _merge_existing(src, dst, rel.as_posix())
    for d in PROJECT_DIRS:
        (path / d).mkdir(parents=True, exist_ok=True)
    _write_hook_settings(path)
    from .locks import init_witness
    init_witness(path)

    state = load_yaml(TEMPLATE_DIR / STATE_FILE)
    state["project"] = name.strip()
    state["created"] = now_iso()
    validate_state(state)
    save_yaml(path / STATE_FILE, state, header=STATE_HEADER)
    _git_init(path)
    return path


# ---------------- 已有文件的并入（接手旧项目时用；旧内容一个字不删） ----------------
AR_MARK = "<!-- autoresearch 框架规则，由 ar 添加 -->"
MERGE_MD = {"CLAUDE.md", "AGENTS.md"}                         # 旧规则在前，框架规则接在后面
MERGE_TOP = {"PLAN.md", "LESSONS.md", "leaderboard.md"}        # 框架要按格式读：模板在前，原文放后面
MERGE_LINES = {".gitignore", ".gitattributes"}


def merge_problems(path: Path) -> list[str]:
    """并入前先确认旧文件读得懂，读不懂就停在动手之前。"""
    import json
    out = []
    for f in sorted(MERGE_MD | MERGE_TOP | MERGE_LINES):
        try:
            (path / f).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (UnicodeDecodeError, OSError) as e:
            out.append(f"{f} 不是 UTF-8 文本，读不了（{type(e).__name__}），请先转成 UTF-8")
    for f in (SETTINGS_TEMPLATE, ".codex/hooks.json", ".agents/hooks.json"):
        try:
            d = json.loads((path / f).read_text(encoding="utf-8-sig"))
            h = d.get("hooks", {})
            if not isinstance(h, dict) or not all(isinstance(v, list) for v in h.values()):
                raise ValueError("hooks 的写法不认识")
        except FileNotFoundError:
            continue
        except (ValueError, AttributeError, OSError) as e:
            out.append(f"{f} 读不懂（{e}），请先修好")
    return out


def append_lines(p: Path, lines: list[str]) -> None:
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    have = set(old.splitlines())
    add = [x for x in lines if x.strip() and x not in have]
    if add:
        p.write_text(old + ("\n" if old and not old.endswith("\n") else "") + "\n".join(add) + "\n", encoding="utf-8")


def _merge_existing(src: Path, dst: Path, rel: str) -> None:
    if rel in MERGE_LINES:
        lines = src.read_text(encoding="utf-8").splitlines()
        append_lines(dst, [x for x in lines if x != "data/"])  # 旧项目的 data/ 里可能是代码
    elif rel in MERGE_MD | MERGE_TOP:
        old, new = dst.read_text(encoding="utf-8"), src.read_text(encoding="utf-8")
        if AR_MARK in old or old.strip() == new.strip():
            return
        if rel in MERGE_MD:
            text = (f"{old.rstrip()}\n\n{AR_MARK}\n> 上面是这个项目原有的规则，下面是框架规则。两边有冲突时列给用户决定，不自己挑。\n\n{new}")
        else:
            text = f"{new.rstrip()}\n\n{AR_MARK}\n## 接手前的原文\n\n{old}"
        dst.write_text(text, encoding="utf-8")


def _ours(group: dict) -> bool:
    return "ar.hook_" in str(group.get("hooks"))


def _merge_hooks(old: dict, new: dict) -> dict:
    """同一事件下：别人的 hook 原样保留，框架自己的换成最新的。"""
    return {**old, **{ev: [g for g in old.get(ev, []) if not _ours(g)] + gs for ev, gs in new.items()}}


def _write_hook_settings(path: Path) -> None:
    """hook 用"程序 + 参数"形式直接执行，不经过任何 shell（Windows 上 Git Bash 缺失时
    Claude Code 会改用 PowerShell，带引号的路径会解析失败）。
    - 解释器写绝对路径（sys.executable），参数 -I 隔离模式：项目里伪造的 ar/、yaml.py 劫持不了 hook；
    - onFailure: block：hook 自身启动失败或超时也拦截（已实测）。"""
    import json
    r = subprocess.run([sys.executable, "-I", "-c", "import ar.hook_pretooluse"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise ARError("锁定 hook 在隔离模式下无法加载，装上后会拦住所有工具。"
                      f"请在框架目录运行 pip install -e . （不要加 --user）：{r.stderr.strip()[-300:]}")
    p = path / SETTINGS_TEMPLATE
    old = json.loads(p.read_text(encoding="utf-8-sig"))
    data = json.loads((TEMPLATE_DIR / SETTINGS_TEMPLATE).read_text(encoding="utf-8"))
    for group in data["hooks"]["PreToolUse"]:
        group["hooks"] = [{"type": "command", "command": Path(sys.executable).as_posix(),
                           "args": ["-I", "-m", "ar.hook_pretooluse"], "timeout": 60,
                           "onFailure": "block"}]
    # 压缩计数与交接提醒：只记录和提醒，失败不拦截
    for event in ("PostCompact", "SessionStart", "UserPromptSubmit"):
        for group in data["hooks"][event]:
            group["hooks"] = [{"type": "command", "command": Path(sys.executable).as_posix(),
                               "args": ["-I", "-m", "ar.hook_session"], "timeout": 30}]
    data["statusLine"] = {"type": "command", "command": f'"{Path(sys.executable).as_posix()}" -I -m ar.statusline'}   # 记录额度
    data = {**data, **old, "env": {**data["env"], **(old.get("env") or {})}, "hooks": _merge_hooks(old.get("hooks") or {}, data["hooks"])}
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_agent_hooks(path)
    write_agent_skills(path)


def write_agent_hooks(path: Path) -> None:
    """Codex、Gemini 的锁定拦截。两家的 hook 命令都是一整串，由系统 shell 执行，所以用系统自己的路径写法。"""
    import json
    exe = str(Path(sys.executable))
    exe = f'"{exe}"' if " " in exe else exe                    # 没空格就不加引号：PowerShell 会把带引号的路径当字符串

    def group(matcher, mod):
        return [{"matcher": matcher, "hooks": [{"type": "command", "command": f"{exe} -I -m ar.{mod}", "timeout": 60}]}]
    for rel, data in ((".codex/hooks.json", {"hooks": {"PreToolUse": group("^(Bash|apply_patch)$", "hook_codex")}}),
                      (".agents/hooks.json", {"autoresearch-lock": {"PreToolUse": group(
                          "^(run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content)$", "hook_agy"),
                          "PreInvocation": [{"type": "command", "command": f"{exe} -I -m ar.hook_agy_session", "timeout": 30}]}})):   # 数压缩次数，满了提醒交接
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        if (path / rel).exists():
            old = json.loads((path / rel).read_text(encoding="utf-8-sig"))
            data = {**old, "hooks": _merge_hooks(old.get("hooks") or {}, data["hooks"])} if "hooks" in data else {**old, **data}
        (path / rel).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_agent_skills(path: Path) -> None:
    """agy 的 /ar-xxx 命令入口（.agents/skills/）。内容只有一句"照原文件做"，步骤仍只维护一份。"""
    import json
    for c in sorted((path / ".claude" / "commands").glob("ar-*.md")):
        desc = next((x.split(":", 1)[1].strip() for x in c.read_text(encoding="utf-8").splitlines()[:6] if x.startswith("description:")), c.stem)
        p = path / ".agents" / "skills" / c.stem / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"""---
name: {c.stem}
description: {json.dumps(f"{desc}。用户输入 /{c.stem} 或明确要做这件事时用；协作 agent 收到审查、讨论、写代码任务时不要用。", ensure_ascii=False)}
---
打开项目里的 `.claude/commands/{c.name}`，按里面的步骤做。用户在命令后面写的内容，就是那份文件里的 `$ARGUMENTS`。
""", encoding="utf-8", newline="\n")


def _git(path: Path, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=check)


def ensure_git(path: Path) -> None:
    if shutil.which("git") is None:
        raise ARError("没有找到 git：框架要求项目用 git 管理（改代码前要提交检查点）")
    if not (path / ".git").exists():
        _git(path, "init", "-q")
    # 仓库没有作者身份时给一个本地通用身份（不改全局配置）
    if not _git(path, "config", "user.email", check=False).stdout.strip():
        _git(path, "config", "user.name", "autoresearch-agent")
        _git(path, "config", "user.email", "autoresearch@localhost")


def _git_init(path: Path) -> None:
    ensure_git(path)
    git_checkpoint(path, "init: 项目模板")


def git_checkpoint(path: Path, message: str) -> str | None:
    """有未提交改动就提交一个检查点，返回提交哈希；没有改动返回 None。失败抛 ARError。
    用于：主力改代码前（hook 触发）、审查员审查前（审查桥触发）。
    加锁串行化：Claude Code 可能并行发起多个编辑；和外部 git 撞上 index.lock 时短暂重试。"""
    import time
    git_dir = path / ".git"
    if not git_dir.exists():
        raise ARError(f"{path} 不是 git 仓库，无法提交检查点")

    def run(*args) -> str:
        for i in range(10):
            r = _git(path, *args, check=False)
            if r.returncode == 0:
                return r.stdout.strip()
            if "index.lock" not in r.stderr:
                break
            time.sleep(0.2 * (i + 1))
        raise ARError(f"git {args[0]} 失败：{(r.stderr or r.stdout).strip()[:500]}")

    if not git_dir.is_dir():
        raise ARError(f"{path} 是 git worktree，框架要求项目是独立仓库")
    with file_lock(git_dir / "ar-checkpoint"):
        if not run("status", "--porcelain"):
            return None
        run("add", "-A")
        if not run("status", "--porcelain"):     # 只有换行符差异时，add 之后就没有改动了
            return None
        run("commit", "-q", "--no-verify", "-m", message)
        return run("rev-parse", "HEAD")


def git_backup(path: Path, message: str) -> str:
    """把当前工作区存成 refs/ar/backup/<时间> 下的提交，不动 HEAD、分支和暂存区。
    给 git checkout/restore 这类命令用：此时若提交检查点，HEAD 会变，回滚会静默失效。"""
    import shutil
    import tempfile
    git_dir = path / ".git"
    if not git_dir.is_dir():
        raise ARError(f"{path} 不是独立的 git 仓库，无法备份")
    with file_lock(git_dir / "ar-checkpoint"), tempfile.TemporaryDirectory() as td:
        idx = Path(td) / "index"
        if (git_dir / "index").is_file():
            shutil.copyfile(git_dir / "index", idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(idx)}

        def run(*args) -> str:
            r = subprocess.run(["git", *args], cwd=path, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if r.returncode != 0:
                raise ARError(f"git {args[0]} 失败：{r.stderr.strip()[:300]}")
            return r.stdout.strip()
        run("add", "-A")
        c = run("commit-tree", run("write-tree"), "-p", "HEAD", "-m", message)
        run("update-ref", f"refs/ar/backup/{_dt.datetime.now():%Y%m%d-%H%M%S-%f}", c)
        return c


def load_state(root: Path | None = None) -> dict:
    root = root or find_project_root()
    st = load_yaml(root / STATE_FILE)
    if not isinstance(st, dict):
        raise ARError(f"{root / STATE_FILE} 内容不是映射")
    return _normalize_state(st)


def _normalize_state(st: dict) -> dict:
    st["stage"] = _norm_stage(st.get("stage"))
    for k in ("skipped_stages", "gates_passed", "history"):
        v = st.get(k)
        if v is None:
            st[k] = []
        elif not isinstance(v, list):
            raise ARError(f"STATE.{k} 必须是列表，当前是 {type(v).__name__}")
    st["skipped_stages"] = [_norm_stage(x) for x in st["skipped_stages"]]
    if st.get("lines") is None:
        st["lines"] = {}
    if st.get("baseline") is None:
        st["baseline"] = {"metric": None, "value": None, "noise_band": None, "seeds": []}
    return st


def save_state(state: dict, root: Path | None = None) -> None:
    root = root or find_project_root()
    validate_state(state)
    save_yaml(root / STATE_FILE, state, header=STATE_HEADER)


def update_state(fn, root: Path | None = None) -> dict:
    """加锁读-改-写 STATE.yaml。"""
    root = root or find_project_root()

    def _f(st):
        if not isinstance(st, dict):
            raise ARError("STATE.yaml 内容不是映射")
        st = _normalize_state(st)
        fn(st)
        validate_state(st)
        return st
    return update_yaml(root / STATE_FILE, _f, header=STATE_HEADER)


def validate_state(state: dict) -> None:
    if not isinstance(state, dict):
        raise ARError("STATE 必须是映射")
    stage = _norm_stage(state.get("stage"))
    if stage not in STAGES:
        raise ARError(f"STATE.stage 非法：{state.get('stage')!r}，应为 {STAGES}")
    if state.get("mode") not in MODES:
        raise ARError(f"STATE.mode 非法：{state.get('mode')!r}，应为 {MODES}")
    sk = state.get("skipped_stages") or []
    if not isinstance(sk, list):
        raise ARError("STATE.skipped_stages 必须是列表")
    bad = {_norm_stage(x) for x in sk} - SKIPPABLE
    if bad:
        raise ARError(f"阶段 {sorted(bad)} 不能跳过（只有阶段 1、2 可跳过；阶段 0 只能简化）")


def set_stage(stage: str, root: Path | None = None) -> dict:
    stage = _norm_stage(stage)
    root = root or find_project_root()

    def f(st):
        if st["stage"] == "intro" and stage != "intro":      # 只拦新项目开工；已经开工的老项目由 ar status 提醒
            from . import intro
            if intro.pending():
                raise ARError(f"{intro.pending()}。介绍完才能开工")
            from .models import unconfirmed
            why = unconfirmed(root, st)
            if why:
                raise ARError(f"{why}，不能开工。先问用户主力和每个协作 agent 各用哪个模型（可选型号见 ar models），"
                              "再运行 ar roles set；用户说都用现有配置，就运行 ar roles confirm")
            from . import rules
            why = rules.pending(root, st) or ("规则冲突还没判断完：" + "；".join(rules.undecided(root)) if rules.undecided(root) else None)
            if why:
                raise ARError(f"{why}。先运行 ar rules scan，把冲突列给用户判断，再 ar rules confirm，才能开工")
            from . import selfcheck
            why = selfcheck.pending(root, st)
            if why:
                raise ARError(f"{why}。先运行 ar selfcheck，把用不了的功能和代替办法告诉用户，才能开工")
        st["stage"] = stage
        st["history"].append({"time": now_iso(), "stage": stage})
    return update_state(f, root)


def skip_stage(stage: str, material: str, root: Path | None = None) -> dict:
    """跳过阶段 1/2，必须给出你提供的、位于项目内、非空的材料文件。"""
    stage = _norm_stage(stage)
    if stage not in SKIPPABLE:
        raise ARError(f"阶段 {stage} 不能跳过（只有阶段 1、2 可跳过；阶段 0 只能简化）")
    root = root or find_project_root()
    rel = rel_in_root(root, material, what="材料")
    target = root / rel
    if not target.is_file() or target.stat().st_size == 0:
        raise ARError(f"跳过阶段 {stage} 需要提供非空的材料文件，{rel} 不满足")

    def f(st):
        if stage not in st["skipped_stages"]:
            st["skipped_stages"].append(stage)
        st["history"].append({"time": now_iso(), "skip": stage, "material": rel})
    return update_state(f, root)


def validate_roles(roles) -> list[str]:
    """校验角色配置，返回警告列表；配置结构错误直接抛错。"""
    if not isinstance(roles, dict):
        raise ARError("roles.yaml 必须是映射")
    main = roles.get("main")
    reviewers = roles.get("reviewers")
    if main not in KNOWN_MODELS:
        raise ARError(f"roles.main 必须是 {sorted(KNOWN_MODELS)} 之一，当前 {main!r}")
    if not isinstance(reviewers, list) or not reviewers:
        raise ARError("roles.reviewers 必须是非空列表")
    seen = set()
    for r in reviewers:
        if not isinstance(r, dict):
            raise ARError(f"每个审查员必须写成映射（name/cli/role…），当前 {r!r}")
        if r.get("name") not in KNOWN_MODELS:
            raise ARError(f"审查员 name 必须是 {sorted(KNOWN_MODELS)} 之一，当前 {r.get('name')!r}")
        if r.get("cli") not in KNOWN_CLIS:
            raise ARError(f"审查员 {r['name']} 的 cli 必须是 {sorted(KNOWN_CLIS)} 之一，当前 {r.get('cli')!r}")
        roles_ = r.get("roles")
        if not isinstance(roles_, list) or not roles_ or set(roles_) - REVIEW_ROLES:
            raise ARError(f"审查员 {r['name']} 的 roles 必须是 {sorted(REVIEW_ROLES)} 的非空子集")
        if r["name"] in seen:
            raise ARError(f"审查员 {r['name']} 重复配置（会导致结论文件和长会话互相覆盖）")
        seen.add(r["name"])
    for k, v in (roles.get("timeouts_sec") or {}).items():
        if not isinstance(v, (int, float)) or v <= 0:
            raise ARError(f"timeouts_sec.{k} 必须是正数")
    covered = {x for r in reviewers for x in r["roles"]}
    warnings = []
    if REVIEW_ROLES - covered:
        warnings.append(f"没有审查员负责 {sorted(REVIEW_ROLES - covered)} 类审查")
    if all(r["name"] == main for r in reviewers):
        warnings.append(f"所有审查员都和主力是同一家（{main}）。允许这样用，但自己审自己容易看不出盲点。")
    return warnings


def reviewers_for(roles: dict, role: str) -> list[dict]:
    """按职责（hard/broad）取审查员，后续关口不硬编码模型名。"""
    return [r for r in roles["reviewers"] if role in r["roles"]]
