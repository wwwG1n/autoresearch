"""P0-3 跑前审查关口（阶段 3 的三道检查），结论绑定 commit。

第一道（脚本，不用模型）：
  ① 锁定校验（ar lock verify）
  ② 配置比对：相对 HC2 批准时的配置，改动过或新增的参数必须在 PLAN.md 的 allowed_hparams 范围内
  ③ sanity 检查：运行 PLAN.md 里 sanity_commands 定义的命令（如过拟合单个 batch、复现基线数值），全部退出码 0
第二道：hard 审查员（实现是否忠实于 PLAN、找 bug）
第三道：broad 审查员（实现的是不是 INNOVATION 里那个创新点）
每次结果记在 STATE.prerun[<代码指纹>]（同一版本只认最新一次，并绑定 HC2 基线）；代码一改（指纹变化），之前的结论作废。
指纹只覆盖 CODE_PATHS（src、configs、eval、data_splits、PLAN/INNOVATION/EVAL_SPEC），审查记录等簿记文件不影响。

HC2 基线：人批准方案后在终端运行 ar gate record-hc2（只能由人执行），记录当时的 commit。
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

import yaml

from .common import ARError, find_project_root, load_yaml, now_iso
from . import locks

CONFIG_EXT = {".yaml", ".yml", ".json"}


def _git(root: Path, *args, check=True) -> str:
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise ARError(f"git {' '.join(args)} 失败：{r.stderr.strip()}")
    return r.stdout


def head_commit(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").strip()


# 决定实验结果的内容：结论绑定在它们的指纹上（审查记录、STATE 等簿记文件变化不影响结论）
CODE_PATHS = ["src", "configs", "eval", "data_splits", "PLAN.md", "INNOVATION.md", "EVAL_SPEC.md"]


def code_fingerprint(root: Path) -> str:
    """工作区里 CODE_PATHS 的内容指纹（含未提交改动）。
    从真实 index 起步，这样"已跟踪但后来被 .gitignore 匹配"的文件也算在内；
    链接只记得住指向、记不住内容，所以不允许出现。"""
    import hashlib
    import os
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        idx = Path(td) / "index"
        if (root / ".git" / "index").is_file():
            shutil.copyfile(root / ".git" / "index", idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(idx)}

        def git(*args):
            r = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True)
            if r.returncode != 0:
                raise ARError(f"计算代码指纹失败：git {args[0]}：{r.stderr.decode('utf-8', 'replace')[:300]}")
            return r.stdout
        paths = [p for p in CODE_PATHS if (root / p).exists() or git("ls-files", "-z", "--", p)]
        if paths:
            git("add", "-A", "--", *paths)
        entries = git("ls-files", "-s", "-z", "--", *CODE_PATHS)
    for e in entries.decode("utf-8", "replace").split("\0"):
        if e.startswith(("120000", "160000")):
            raise ARError(f"{e.split(chr(9), 1)[-1]} 是链接或子仓库，指纹管不到它指向的内容，请换成真实文件")
    return hashlib.sha256(entries).hexdigest()


# ---------------- PLAN 解析 ----------------
def plan_spec(root: Path, text: str | None = None) -> dict:
    text = text if text is not None else (root / "PLAN.md").read_text(encoding="utf-8")
    m = re.search(r"```yaml\s*\n(.*?)```", text, re.S)
    if not m:
        raise ARError("PLAN.md 里没有 ```yaml 块（预算、allowed_hparams、sanity_commands）")
    try:
        return yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise ARError(f"PLAN.md 的 yaml 块不合法：{e}")


# ---------------- 配置比对 ----------------
def flatten(d, prefix="") -> dict:
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            for kk, vv in flatten(v, f"{prefix}{k}.").items():
                if kk in out:
                    raise ARError(f"配置里 {kk} 出现了两次（嵌套写法和带点的键名冲突），请改成一种写法")
                out[kk] = vv
        if not d and prefix:
            out[prefix[:-1]] = {}
    else:
        out[prefix[:-1]] = d
    return out


def _load_cfg(name: str, text: str) -> dict:
    try:
        data = json.loads(text) if name.lower().endswith(".json") else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as e:
        raise ARError(f"{name} 读不了：{e}")
    try:
        return flatten(data) if isinstance(data, dict) else ({} if data is None else {"": data})
    except ARError as e:
        raise ARError(f"{name}：{e}")


def configs_at(root: Path, commit: str | None) -> dict[str, dict]:
    """返回 {相对路径: 扁平参数}。commit=None 表示当前工作区。"""
    if commit is None:
        return {p.relative_to(root).as_posix(): _load_cfg(p.relative_to(root).as_posix(), p.read_text(encoding="utf-8"))
                for p in sorted((root / "configs").rglob("*")) if p.is_file() and p.suffix.lower() in CONFIG_EXT}
    files = _git(root, "ls-tree", "-r", "-z", "--name-only", commit, "--", "configs").split("\0")
    return {f: _load_cfg(f, _git(root, "show", f"{commit}:{f}")) for f in files if Path(f).suffix.lower() in CONFIG_EXT}


def _canon(v) -> str:
    """比较用的规范写法：区分 true 和 1，但 1 和 1.0 视为相同。"""
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_canon(x) for x in v) + "]"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"num:{float(v)!r}"
    return f"{type(v).__name__}:{v!r}"


def _in_range(spec, v) -> str | None:
    if isinstance(spec, dict) and "fixed" in spec:
        return None if _canon(v) == _canon(spec["fixed"]) else f"必须固定为 {spec['fixed']!r}"
    if isinstance(spec, dict) and "choices" in spec:
        return None if _canon(v) in {_canon(x) for x in spec["choices"]} else f"只能取 {spec['choices']}"
    if isinstance(spec, dict) and ("min" in spec or "max" in spec):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
            return "应为有限数值（科学计数法要写成 1.0e-3 这种带小数点的形式）"
        if "min" in spec and v < spec["min"]:
            return f"小于下限 {spec['min']}"
        if "max" in spec and v > spec["max"]:
            return f"大于上限 {spec['max']}"
        return None
    return "PLAN 里该参数的范围写法无法识别（用 fixed / choices / min,max）"


def config_diff(root: Path, hc2_commit: str | None) -> list[str]:
    spec = plan_spec(root).get("allowed_hparams") or {}
    now = configs_at(root, None)
    base = configs_at(root, hc2_commit) if hc2_commit else {}
    probs = []
    # 短名（lr）只有在所有配置里只对应一个完整参数时才算数，否则要写全名（optimizer.lr）
    full = {k for kv in [*now.values(), *base.values()] for k in kv}
    rule = {}
    for name, sp in spec.items():
        if name in full:
            rule[name] = sp
            continue
        m = sorted(k for k in full if k.rsplit(".", 1)[-1] == name)
        if len(m) > 1:
            probs.append(f"PLAN 的 allowed_hparams 里 {name} 对应多个参数 {m}，请写全名")
        elif m:
            rule.setdefault(m[0], sp)
    seen: dict = {}
    for kv in base.values():
        for k, v in kv.items():
            seen.setdefault(k, set()).add(_canon(v))
    for f, old in base.items():
        for k in old:
            if f in now and k not in now[f]:
                probs.append(f"{f}: 删掉了 HC2 批准过的参数 {k}（程序会改用默认值）")
        if f not in now:
            probs.append(f"{f}: HC2 批准过的配置文件被删掉了")
    for f, kv in now.items():
        old = base.get(f)
        for k, v in kv.items():
            if k in rule:
                err = _in_range(rule[k], v)
                if err:
                    probs.append(f"{f}: {k}={v!r} {err}（PLAN allowed_hparams）")
            elif old is not None and k in old:
                if _canon(old[k]) != _canon(v):
                    probs.append(f"{f}: {k} 从 {old[k]!r} 改成 {v!r}，不在 PLAN 允许调整的参数里")
            elif old is not None or _canon(v) not in seen.get(k, set()):
                # 只有新配置文件可以沿用别的已批准配置里的取值
                probs.append(f"{f}: 新参数 {k}={v!r} 未经批准（不在 allowed_hparams 里）")
    return probs


# ---------------- 必须锁定的内容 ----------------
REQUIRED_LOCKS = ["INNOVATION.md", "EVAL_SPEC.md", "PLAN.md", "eval", "data_splits"]


def missing_locks(root: Path) -> list[str]:
    """HC1/HC2 之后必须锁着的内容里，哪些没锁（空目录不要求）。"""
    out = []
    for p in REQUIRED_LOCKS:
        ap = root / p
        if ap.is_dir() and not any(x.is_file() and x.name != ".gitkeep" for x in ap.rglob("*")):
            continue
        if not locks.is_protected(root, ap):
            out.append(f"{p} 没有锁定，请人运行 ar lock add {p}")
    return out


# ---------------- sanity ----------------
def run_sanity(root: Path, timeout: int = 1800) -> list[dict]:
    cmds = plan_spec(root).get("sanity_commands") or []
    if not isinstance(cmds, list) or not all(isinstance(c, str) and c.strip() for c in cmds):
        return [{"cmd": None, "ok": False, "detail": "PLAN.md 的 sanity_commands 必须是列表，每项是一条命令（以 - 开头）"}]
    if not cmds:
        return [{"cmd": None, "ok": False, "detail": "PLAN.md 没有定义 sanity_commands（过拟合单 batch、复现基线数值等）"}]
    res = []
    for c in cmds:
        try:
            r = subprocess.run(c, shell=True, cwd=root, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout)
            ok = r.returncode == 0 and not re.search(r"\bnan\b", r.stdout + r.stderr, re.I)
            res.append({"cmd": c, "ok": ok, "returncode": r.returncode,
                        "detail": (r.stdout + r.stderr)[-2000:]})
        except subprocess.TimeoutExpired:
            res.append({"cmd": c, "ok": False, "detail": f"超时（{timeout} 秒）"})
    return res


# ---------------- 关口 ----------------
def prerun(root: Path, *, runner=None, skip_sanity: bool = False) -> dict:
    from .project import git_checkpoint, load_state, update_state, reviewers_for
    from . import review as rv
    git_checkpoint(root, "checkpoint: 跑前审查前")
    commit = head_commit(root)
    fp = code_fingerprint(root)
    st = load_state(root)
    hc2 = st.get("hc2_commit")
    report = {"commit": commit, "code_fingerprint": fp, "time": now_iso(), "hc2_commit": hc2, "passed": False}
    lp = locks.verify(root) + missing_locks(root)
    report["locks"] = lp
    try:
        report["config"] = config_diff(root, hc2) if hc2 else ["还没有记录 HC2 基线（人批准方案后运行 ar gate record-hc2）"]
    except ARError as e:
        report["config"] = [str(e)]
    report["sanity"] = [] if skip_sanity else run_sanity(root)
    det_ok = not lp and not report["config"] and all(x["ok"] for x in report["sanity"])
    report["deterministic_passed"] = det_ok
    report["reviews"] = []
    if det_ok:
        roles = rv.load_roles(root)
        prev = st.get("last_prerun_commit")
        diff_hint = f"重点看自上次通过的提交 {prev[:10]} 以来的改动：git diff {prev} {commit}" if prev else "这是第一次跑前审查，请通读 src/ 与 configs/。"
        prompts = {
            "hard": (f"跑前审查（第二道）。提交 {commit[:10]}。{diff_hint}\n"
                     "1. 按 PLAN.md 逐条标记实现情况：已匹配 / 部分匹配 / 不一致 / 未找到；\n"
                     "2. 找 bug：数据泄漏、训练集和测试集混用、seed 没固定、梯度没回传、评测调用方式错误、指标算错；\n"
                     "3. 有任何会让结果不可信的问题就判 REVISE 或 BLOCKED。"),
            "broad": (f"跑前审查（第三道）。提交 {commit[:10]}。{diff_hint}\n"
                      "检查代码实现的是不是 INNOVATION.md 里那个创新点，而不是一个“能跑出结果”的替代品；"
                      "有没有悄悄绕开不可变清单里的约束。偏离就判 REVISE 或 BLOCKED。"),
        }
        kw = {"runner": runner} if runner else {}
        allres = []
        who = {role: [r["name"] for r in reviewers_for(roles, role)] for role in ("hard", "broad")}
        for role, names in who.items():
            if not names:
                raise ARError(f"roles.yaml 里没有负责 {role} 的审查员，跑前审查两种都要有。"
                              f"可以让一个审查员同时写 roles: [hard, broad]")
        for role, names in who.items():
            if not any(x["status"] == "TAMPERED" for x in report["reviews"]):
                out = rv.review_all(root, f"prerun_{commit[:10]}_{role}", prompts[role], reviewers=names,
                                    checkpoint=False, **kw)
                allres.append(out)
                report["reviews"] += [{"role": role, "reviewer": r.reviewer, "status": r.status,
                                       "raw": r.raw_path, "detail": r.detail} for r in out.results]
        report["no_external_review"] = all(o.no_external_review for o in allres)
        report["passed"] = all(o.passed for o in allres)
        # 审查前后代码内容必须没变（审查员不能改代码；主力也不能在审查期间改）
        if code_fingerprint(root) != fp:
            report["passed"] = False
            report["reviews"].append({"role": "-", "reviewer": "-", "status": "FAIL",
                                      "detail": "审查期间代码内容变了，结论作废"})
    out_p = root / "checks" / f"prerun_{commit[:12]}.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    def _f(s):                                               # 只认最新一次结果：后来被否决就不再有效
        if not isinstance(s.get("prerun"), dict):
            s["prerun"] = {}
        s["prerun"].pop(fp, None)
        s["prerun"][fp] = {"passed": report["passed"], "hc2": hc2, "time": report["time"],
                           "no_external_review": bool(report.get("no_external_review"))}
        for k in list(s["prerun"])[:-50]:
            del s["prerun"][k]
        if report["passed"]:
            s["last_prerun_commit"] = commit
        # hard、broad 两轮各自写过 no_external_review，以整次跑前审查的结论为准
        s["no_external_review"] = bool(report.get("no_external_review"))
    update_state(_f, root)
    report["report_path"] = str(out_p)
    return report


def prerun_passed(root: Path) -> bool:
    """队列和看门狗用：当前代码内容是否通过了跑前审查，且锁定仍一致。"""
    from .project import load_state
    st = load_state(root)
    r = (st.get("prerun") or {}).get(code_fingerprint(root)) or {}
    return r.get("passed") is True and r.get("hc2") == st.get("hc2_commit") and \
        not locks.verify(root) and not missing_locks(root)


def record_hc2(root: Path) -> str:
    import sys
    from .project import git_checkpoint, update_state
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError("HC2 基线只能由人在交互式终端里记录")
    miss = locks.verify(root) + missing_locks(root)
    if miss:
        raise ARError("先处理好锁定再记录 HC2 基线：\n  - " + "\n  - ".join(miss))
    git_checkpoint(root, "checkpoint: HC2 批准")
    c = head_commit(root)
    if input(f"确认以提交 {c[:10]} 的 PLAN 和 configs 作为 HC2 批准基线？输入 yes：").strip() != "yes":
        raise ARError("已取消")
    update_state(lambda s: (s.__setitem__("hc2_commit", c), s["gates_passed"].append("HC2")), root)
    return c


# ---------------- CLI ----------------
def _cmd(a):
    root = find_project_root()
    if a.action == "prerun":
        r = prerun(root, skip_sanity=False)
        print(f"提交 {r['commit'][:10]}：", "[通过]" if r["passed"] else "[不通过]")
        for p in r["locks"]:
            print("  锁定：", p)
        for p in r["config"]:
            print("  配置：", p)
        for s in r["sanity"]:
            if not s["ok"]:
                print("  sanity 失败：", s["cmd"], s["detail"][-300:])
        for x in r["reviews"]:
            print(f"  审查 {x['role']}/{x['reviewer']}: {x['status']} {x.get('detail', '')[:120]}")
        if r.get("no_external_review"):
            print("  [警告] 本次无外部审查（审查员都不可用），已登记待补审")
        print("报告：", r["report_path"])
        return 0 if r["passed"] else 1
    if a.action == "status":
        ok = prerun_passed(root)
        print("[当前提交已通过跑前审查]" if ok else "[当前提交没有通过跑前审查，或锁定不一致]")
        return 0 if ok else 1
    if a.action == "record-hc2":
        print("已记录 HC2 基线：", record_hc2(root))


def register(sub):
    s = sub.add_parser("gate", help="跑前审查：prerun / status / record-hc2（只能由人执行）")
    s.add_argument("action", choices=["prerun", "status", "record-hc2"])
    s.set_defaults(func=_cmd)
