"""P0-3 跑前审查关口（阶段 3 的三道检查），结论绑定 commit。

第一道（脚本，不用模型）：
  ① 锁定校验（ar lock verify）
  ② 配置、评测代码、数据划分和 HC2 批准时相比改了什么：只记录、告诉审查员，不拦
  ③ sanity 检查：运行 PLAN.md 里 sanity_commands 定义的命令（用一小批数据测通流程、查数据泄漏、查算分），全部退出码 0
第二、三道只在改动会影响分数或可能泄题时做：程序看改了哪些文件（PLAN 的 review_paths），不由主力自己说了算；
没动这些文件就只做第一道。用户亲口说不用审的也免（ar gate prerun --waive，审查员判过作弊或泄题的不能免）。
第二道：hard 审查员（实现是否忠实于 PLAN、找 bug）
第三道：broad 审查员（实现的是不是 INNOVATION 里那个创新点）；只在第一次、核心方法的文件（PLAN 的 core_paths）或主线变了时做
每次结果记在 STATE.prerun[<代码指纹>]（同一版本只认最新一次，并绑定 HC2 基线）；代码一改（指纹变化），之前的结论作废。
指纹只覆盖 code_paths()（src、configs、eval、data_splits、PLAN/INNOVATION/EVAL_SPEC，加上接手旧项目时登记的代码位置），审查记录等簿记文件不影响。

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


def code_paths(root: Path) -> list[str]:
    """固定的几个文件夹，加上接手旧项目时登记的代码位置（ar adopt，不搬动代码）。"""
    return CODE_PATHS + [p for p in (load_yaml(root / "STATE.yaml", default={}) or {}).get("code_paths") or [] if p not in CODE_PATHS]


def eval_paths(root: Path) -> list[str]:
    return ["eval", "data_splits"] + ((load_yaml(root / "STATE.yaml", default={}) or {}).get("eval_paths") or [])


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
        cps = code_paths(root)
        paths = [p for p in cps if (root / p).exists() or git("ls-files", "-z", "--", p)]
        if paths:
            git("add", "-A", "--", *paths)
        entries = git("ls-files", "-s", "-z", "--", *cps)
    rows = entries.decode("utf-8", "replace").split("\0")
    for i, e in enumerate(rows):
        if e.startswith(("120000", "160000")):
            raise ARError(f"{e.split(chr(9), 1)[-1]} 是链接或子仓库，指纹管不到它指向的内容，请换成真实文件")
        if e.endswith("\tPLAN.md") and (root / "PLAN.md").is_file():
            rows[i] = plan_settings((root / "PLAN.md").read_text(encoding="utf-8")) or e     # 只改说明文字不算改代码
    return hashlib.sha256("\0".join(rows).encode("utf-8")).hexdigest()


def plan_settings(text: str) -> str | None:
    """PLAN.md 里真正影响实验的部分（yaml 块），写成固定格式。读不懂返回 None，按整个文件算。"""
    try:
        return "```yaml\n" + json.dumps(plan_spec(None, text), ensure_ascii=False, sort_keys=True, default=str) + "\n```\n"
    except (ARError, TypeError, ValueError):
        return None


# ---------------- PLAN 解析 ----------------
def plan_spec(root: Path | None, text: str | None = None) -> dict:
    text = text if text is not None else (root / "PLAN.md").read_text(encoding="utf-8")
    m = re.search(r"```yaml\s*\n(.*?)```", text, re.S)
    if not m:
        raise ARError("PLAN.md 里没有 ```yaml 块（allowed_hparams、sanity_commands）")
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


def _old_cfg(name: str, text: str) -> dict:
    """接手项目里的配置：写法各异，读不懂或太大的不拦，只看整个文件变没变。"""
    import hashlib
    try:
        if len(text) > 1 << 20:
            raise ARError("太大")
        return _load_cfg(name, text)
    except ARError:
        return {"（整个文件）": hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()[:12]}


def configs_at(root: Path, commit: str | None) -> dict[str, dict]:
    """返回 {相对路径: 扁平参数}。commit=None 表示当前工作区。"""
    extra = [p for p in code_paths(root) if p not in CODE_PATHS]
    if commit is None:
        out = {p.relative_to(root).as_posix(): _load_cfg(p.relative_to(root).as_posix(), p.read_text(encoding="utf-8"))
               for p in sorted((root / "configs").rglob("*")) if p.is_file() and p.suffix.lower() in CONFIG_EXT}
        files = _git(root, "ls-files", "-z", "-co", "--exclude-standard", "--", *extra).split("\0") if extra else []
        for f in files:
            if Path(f).suffix.lower() in CONFIG_EXT and (root / f).is_file():
                out[f] = _old_cfg(f, (root / f).read_text(encoding="utf-8", errors="replace"))
        return out
    files = _git(root, "ls-tree", "-r", "-z", "--name-only", commit, "--", "configs", *extra).split("\0")
    return {f: (_load_cfg if f.startswith("configs/") else _old_cfg)(f, _git(root, "show", f"{commit}:{f}"))
            for f in files if Path(f).suffix.lower() in CONFIG_EXT}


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
                probs.append(f"{f}: 删掉了你批准过的参数 {k}（程序会改用默认值）")
        if f not in now:
            probs.append(f"{f}: 你批准过的配置文件被删掉了")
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
REQUIRED_LOCKS = ["INNOVATION.md", "EVAL_SPEC.md"]     # 主线和目标。方案、配置、评测代码可以改，改了会记下来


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
        return [{"cmd": None, "ok": False, "detail": "PLAN.md 没有定义 sanity_commands（用一小批数据测通流程、查数据泄漏、查算分）"}]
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
def core_mark(root: Path, commit: str) -> str | None:
    """核心方法的指纹：PLAN 里 core_paths 列的文件 + 主线。没列或列错返回 None，按"每次都查"处理。"""
    import hashlib
    cps = plan_spec(root).get("core_paths")
    if not isinstance(cps, list) or not cps or not all(isinstance(c, str) and c.strip() for c in cps):
        return None
    parts = []
    for c in sorted(cps):
        got = _git(root, "ls-tree", "-r", commit, "--", c, check=False)
        if not got.strip():
            return None
        parts.append(f"{c}\n{got}")
    return hashlib.sha256("".join([*parts, _git(root, "ls-tree", commit, "--", "INNOVATION.md")]).encode("utf-8")).hexdigest()


def eval_changes(root: Path, hc2: str | None) -> list[str]:
    """评测代码或数据划分和批准时相比改过的文件：不拦，但要让人看见（改了以后，前后分数不能直接比）。"""
    return _git(root, "-c", "core.quotepath=false", "diff", "--name-only", hc2, "--", *eval_paths(root)).splitlines() if hc2 else []


def _under(f: str, paths) -> bool:
    return any(f == p.rstrip("/") or f.startswith(p.rstrip("/") + "/") for p in paths)


def review_paths(root: Path, commit: str) -> list[str] | None:
    """PLAN 的 review_paths：动了就必须审的文件。没写、写错、对不上文件都返回 None，按"每次都审"处理。"""
    ps = plan_spec(root).get("review_paths")
    if not isinstance(ps, list) or not ps or not all(isinstance(p, str) and p.strip(" ./") for p in ps):
        return None
    ps = [p.strip().removeprefix("./") for p in ps]
    return ps if all(_git(root, "ls-tree", "-r", commit, "--", p, check=False).strip() for p in ps) else None


def why_review(root: Path, st: dict, commit: str) -> list[str]:
    """这次为什么要找审查员；返回空表示改动不影响分数，也不可能泄题，不用审。"""
    hc2, prev = st.get("hc2_commit"), st.get("last_prerun_commit")
    if (st.get("prerun_rounds") or {}).get("blocked"):
        return ["上次判了作弊或数据泄漏，改完必须重审"]
    must = review_paths(root, commit)
    if must is None:
        return ["PLAN.md 没写 review_paths，或有一项对不上文件：每次改代码都要审"]
    if not prev or not any(r.get("passed") and r.get("hc2") == hc2 for r in (st.get("prerun") or {}).values()):
        return ["还没审过，或者重新批准了方案"]
    try:
        names = _git(root, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", prev, commit, "--", *code_paths(root)).splitlines()
        old, new = plan_spec(root, _git(root, "show", f"{prev}:PLAN.md")), plan_spec(root)
    except ARError as e:
        return [f"和上次通过的版本比不了：{e}"]
    core = new.get("core_paths") if isinstance(new.get("core_paths"), list) else []
    must = [*must, *[c for c in core if isinstance(c, str) and c.strip()], *eval_paths(root), "INNOVATION.md", "EVAL_SPEC.md"]
    out = [f"改了 {f}" for f in names if _under(f, must)]
    out += [f"PLAN.md 的 {k} 改了" for k in ("review_paths", "core_paths", "sanity_commands") if old.get(k) != new.get(k)]
    if any(Path(f).suffix.lower() in CONFIG_EXT for f in names):
        out += [f"配置超出批准的范围：{p}" for p in config_diff(root, prev)]
    return out


def prerun(root: Path, *, runner=None, skip_sanity: bool = False, decide: str | None = None, waive: str | None = None) -> dict:
    """decide：审了 3 轮还谈不拢时，主力写明理由直接决定。waive：用户亲口说这次不用审，写他的原话。机器检查都照做。"""
    from .project import git_checkpoint, load_state, update_state, reviewers_for
    from . import collab, review as rv
    from .proposal import MAX_ROUNDS
    git_checkpoint(root, "checkpoint: 跑前审查前")
    commit = head_commit(root)
    fp = code_fingerprint(root)
    st = load_state(root)
    hc2 = st.get("hc2_commit")
    rounds = st.get("prerun_rounds") or {"n": 0, "blocked": False}
    if decide is not None:
        if rounds["blocked"]:
            raise ARError("审查员判了 BLOCKED（作弊或数据泄漏），主力不能自己放行。改掉问题后重新送审")
        if rounds["n"] < MAX_ROUNDS or len(decide.strip()) < 10:
            raise ARError(f"满 {MAX_ROUNDS} 轮还不一致才由主力决定（现在 {rounds['n']} 轮），并且要写清理由")
    if waive is not None:
        from .session import allow_waive
        if rounds["blocked"]:
            raise ARError("审查员判了 BLOCKED（作弊或数据泄漏），不能免审。改掉问题后重新送审")
        if not waive.strip():
            raise ARError("--waive 后面写用户的原话")
        allow_waive(root)
    report = {"commit": commit, "code_fingerprint": fp, "time": now_iso(), "hc2_commit": hc2, "passed": False}
    lp = locks.verify(root) + missing_locks(root)
    report["locks"] = lp
    broken = []
    try:
        report["config"] = config_diff(root, hc2) if hc2 else []
    except ARError as e:
        report["config"], broken = [], [str(e)]               # 文件坏了是错误，不是"改动"，照样拦
    report["sanity"] = [] if skip_sanity else run_sanity(root)
    report["eval_changed"] = eval_changes(root, hc2)
    report["unreviewed"] = broken + collab.unaccepted(root)
    if not hc2 and st.get("mode") != "sleep":
        report["unreviewed"].append("用户还没批准方案（批准后由用户运行 ar gate record-hc2）")
    det_ok = not lp and not report["unreviewed"] and all(x["ok"] for x in report["sanity"])
    report["deterministic_passed"] = det_ok
    report["reviews"] = []
    if det_ok and decide is not None:
        report["passed"], report["decided"] = True, decide.strip()
    elif det_ok and waive is not None:
        report["passed"], report["waived"] = True, waive.strip()
    elif det_ok and not (why := why_review(root, st, commit)):
        report["passed"], report["light"] = True, True
    elif det_ok:
        report["why"] = why
        roles = rv.load_roles(root)
        prev = st.get("last_reviewed_commit") or st.get("last_prerun_commit")     # 免审放行过的改动也在这次的范围里
        diff_hint = f"重点看自上次审过的提交 {prev[:10]} 以来的改动：git diff {prev} {commit}" if prev else f"这是第一次跑前审查，请通读 {'、'.join(p for p in code_paths(root) if not p.endswith('.md'))}。"
        base_hint = diff_hint
        if report["eval_changed"]:
            diff_hint += ("\n注意：评测代码或数据划分和批准时相比改过：" + "、".join(report["eval_changed"][:20]) +
                          "。请查清是不是让题目变简单了，或者用到了测试集；是就判 BLOCKED。")
        if report["config"]:
            diff_hint += "\n配置和批准时相比的改动（允许改，请看合不合理）：" + "；".join(report["config"][:20])
        prompts = {
            "hard": (f"跑前审查（第二道）。提交 {commit[:10]}。{diff_hint}\n"
                     "1. 按 PLAN.md 逐条标记实现情况：已匹配 / 部分匹配 / 不一致 / 未找到；\n"
                     "2. 找 bug：数据泄漏、训练集和测试集混用、seed 没固定、梯度没回传、评测调用方式错误、指标算错；\n"
                     "3. 混合精度、float32 等可以用，不用因此打回；只有同一组要比较的实验用了不同精度，才判 REVISE；\n"
                     "4. 会让结果不可信的 bug 判 REVISE；BLOCKED 只用于作弊或数据泄漏。单独算“看测试集的上限”当参照、结果不用来选值的代码不算泄漏，但要查清它没有流回选值的地方。不要要求补消融、多种子或额外门槛。"),
            "broad": (f"跑前审查（第三道）。提交 {commit[:10]}。{diff_hint}\n"
                      "检查代码实现的是不是 INNOVATION.md 里那个创新点，而不是一个“能跑出结果”的替代品；"
                      "有没有悄悄绕开不可变清单里的约束。小的创新点和工程做法可以变，不算偏离。偏离主线或目标判 REVISE；"
                      "BLOCKED 只用于作弊或数据泄漏。"),
        }
        prompts["hard"] += ("\nPLAN 的 review_paths 要列全：算分、数据划分、防泄漏、核心方法、训练流程，凡是会影响分数或可能泄题的文件都算；以后只有动了它们才会再请你审。"
                            "漏了就判 REVISE，并写明漏了哪个。只管显卡、排队、同步、日志的文件不用列。" if review_paths(root, commit) else
                            "\nPLAN 的 review_paths 没写或对不上文件，请在意见里列出哪些文件会影响分数或可能泄题，不用因此判 REVISE。")
        mark, seen = core_mark(root, commit), st.get("core_reviewed") or {}
        skip_broad = bool(mark) and seen.get("mark") == mark and seen.get("hc2") == hc2
        if skip_broad:
            report["broad_skipped"] = f"核心方法和主线没变，不再查偏离（上次查过：{str(seen.get('commit'))[:10]}）"
            prompts["hard"] += ("\n这次不另查有没有偏离创新点，因为 PLAN 的 core_paths 里的文件没变。"
                                "如果改动其实动到了核心方法，判 REVISE，并写明要把哪个文件加进 core_paths。")
        else:
            since = seen.get("commit")
            prompts["broad"] = prompts["broad"].replace(base_hint, f"重点看自上次查偏离（{since[:10]}）以来的改动：git diff {since} {commit}" if since else
                                                        f"这是第一次查偏离，请通读 {'、'.join(p for p in code_paths(root) if not p.endswith('.md'))}。", 1)
            prompts["broad"] += ("\nPLAN 的 core_paths 应当列全实现核心方法的文件：以后只有它们变了才会再请你查。漏了就判 REVISE，并写明漏了哪个。" if mark else
                                 "\nPLAN 的 core_paths 没写或对不上文件，请在意见里列出哪些文件实现了核心方法。")
        if not mark:
            report["core_hint"] = "PLAN.md 没写 core_paths（或对不上文件）：每次改代码都要多查一遍偏离。写上实现核心方法的文件就不用了"
        kw = {"runner": runner} if runner else {}
        allres, core_ok = [], False
        who = {role: [r["name"] for r in reviewers_for(roles, role)] for role in ("hard", "broad")}
        for role, names in who.items():
            if not names:
                raise ARError(f"roles.yaml 里没有负责 {role} 的审查员，跑前审查两种都要有。"
                              f"可以让一个审查员同时写 roles: [hard, broad]")
        wrote = collab.writers(root)                         # 谁写的谁不审：换另一家审
        others = [r["name"] for r in roles["reviewers"] if r["name"] not in wrote]
        who = {role: [n for n in names if n not in wrote] or others or names for role, names in who.items()}
        for role, names in who.items():
            if role == "broad" and skip_broad:
                continue
            if not any(x["status"] == "TAMPERED" for x in report["reviews"]):
                out = rv.review_all(root, f"prerun_{commit[:10]}_{role}", prompts[role], reviewers=names,
                                    checkpoint=False, **kw)
                allres.append(out)
                core_ok |= role == "broad" and bool(mark) and out.passed and not out.no_external_review   # 审查员没在的那次不算查过
                report["reviews"] += [{"role": role, "reviewer": r.reviewer, "status": r.status,
                                       "raw": r.raw_path, "detail": r.detail} for r in out.results]
        report["no_external_review"] = all(o.no_external_review for o in allres)
        report["passed"] = all(o.passed for o in allres)
        blocked = any(x["status"] == "BLOCKED" for x in report["reviews"])
        update_state(lambda s: s.__setitem__("prerun_rounds", {"n": 0 if report["passed"] else rounds["n"] + 1,
                                                               "blocked": blocked}), root)
        # 审查前后代码内容必须没变（审查员不能改代码；主力也不能在审查期间改）
        if code_fingerprint(root) != fp:
            report["passed"] = False
            report["reviews"].append({"role": "-", "reviewer": "-", "status": "FAIL",
                                      "detail": "审查期间代码内容变了，结论作废"})
        elif core_ok:                                        # 查过就记下，找错那道没过也不用重查偏离
            update_state(lambda s: s.__setitem__("core_reviewed", {"mark": mark, "commit": commit, "hc2": hc2}), root)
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
            s["prerun_rounds"] = {"n": 0, "blocked": False}
            if not report.get("light") and not report.get("waived"):
                s["last_reviewed_commit"], s["collab_code"] = commit, {}
            elif not s.get("last_reviewed_commit"):
                s["last_reviewed_commit"] = st.get("last_prerun_commit")
            if report.get("waived"):
                s["history"].append({"time": report["time"], "prerun_waived": report["waived"], "commit": commit})
        s["eval_changed"] = report["eval_changed"]
        # hard、broad 两轮各自写过 no_external_review，以整次跑前审查的结论为准
        s["no_external_review"] = bool(report.get("no_external_review"))
    update_state(_f, root)
    if report.get("decided") and report["passed"]:
        from .sleep import decide as note
        note(root, f"跑前审查讨论 {rounds['n']} 轮没谈拢（{commit[:10]}）", "主力决定放行", decide)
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
        raise ARError("批准方案只能由人在交互式终端里做")
    miss = locks.verify(root) + missing_locks(root)
    if miss:
        raise ARError("先处理好锁定再批准方案：\n  - " + "\n  - ".join(miss))
    from . import precheck
    precheck.require(root, precheck.FILES, "批准")
    git_checkpoint(root, "checkpoint: HC2 批准")
    c = head_commit(root)
    if input(f"确认以提交 {c[:10]} 的 PLAN 和 configs 作为你批准的方案？输入 yes：").strip() != "yes":
        raise ARError("已取消")
    update_state(lambda s: (s.__setitem__("hc2_commit", c), s["gates_passed"].append("HC2")), root)
    return c


# ---------------- CLI ----------------
def _cmd(a):
    root = find_project_root()
    if a.action == "prerun":
        r = prerun(root, skip_sanity=False, decide=a.decide, waive=a.waive)
        print(f"提交 {r['commit'][:10]}：", "[通过]" if r["passed"] else "[不通过]")
        if r.get("light"):
            print("  没动会影响分数或可能泄题的文件，自测和锁定检查过了就放行，不用找审查员，也不要另外加审")
        if r.get("waived"):
            print("  用户说这次不用审，已记下原话。下次审查会把这部分改动一起带上")
        for p in (r.get("why") or [])[:10]:
            print("  为什么要审：", p)
        for p in r["locks"]:
            print("  锁定：", p)
        for p in r["config"]:
            print("  配置改动（只记录）：", p)
        for p in r["eval_changed"]:
            print("  [注意] 评测或数据划分改过，改动前后的分数不能直接比：", p)
        for p in r["unreviewed"]:
            print("  未完成：", p)
        for s in r["sanity"]:
            if not s["ok"]:
                print("  开跑前的检查没过：", s["cmd"], s["detail"][-300:])
        for x in r["reviews"]:
            print(f"  审查 {x['role']}/{x['reviewer']}: {x['status']} {x.get('detail', '')[:120]}")
        for k in ("broad_skipped", "core_hint"):
            if r.get(k):
                print("  " + r[k])
        if r.get("no_external_review"):
            print("  [警告] 本次无外部审查（审查员都不可用），已登记待补审")
        print("报告：", r["report_path"])
        return 0 if r["passed"] else 1
    if a.action == "status":
        ok = prerun_passed(root)
        print("[当前提交已通过跑前审查]" if ok else "[当前提交没有通过跑前审查，或锁定不一致]")
        return 0 if ok else 1
    if a.action == "record-hc2":
        print("已记录你批准的方案，提交号：", record_hc2(root))


def register(sub):
    s = sub.add_parser("gate", help="跑前审查：prerun / status / record-hc2（只能由人执行）")
    s.add_argument("action", choices=["prerun", "status", "record-hc2"])
    s.add_argument("--decide", metavar="理由", help="审了 3 轮还谈不拢时，主力写明理由直接决定（BLOCKED 不行）")
    s.add_argument("--waive", metavar="用户原话", help="用户在对话里亲口说这次不用审时用；自测和锁定检查照做（BLOCKED 不行）")
    s.set_defaults(func=_cmd)
