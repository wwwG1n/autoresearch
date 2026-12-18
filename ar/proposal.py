"""P0-5 实验立项关口 + 多种子规则（横切规则 A、B），并接上 P0-8 经验库的放行条件。

- ar proposal new <exp_id> --line X       从模板生成 proposals/<exp_id>.md
- ar proposal check <文件>                 确定性字段检查（不调用模型）
- ar proposal review <文件>                检查通过后按成本分档送审：小=hard 审查员；中=hard+broad；大=两家+人批
- ar proposal close <文件> --status done   跑完收尾：结果回填 + LESSONS 条目必须存在；更新方案线统计
- can_enqueue(...)                         队列放行判断（看门狗、ar queue 用）
- ar proposal reviewed --line X --report <复盘报告>   外环复盘完成，解除该方案线的拦截
人批准（大实验、超过 3 个 seed）用 ar proposal approve-human，只能由人在交互式终端执行（hook 拦截 agent）。

批准记录存在 STATE.yaml 的 approvals 里（agent 不能直接改），并绑定立项单内容指纹：
立项单里的 status 只是给人看的，手改 status 或批准后再改内容都不会放行。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import re
import shutil
import sys
from pathlib import Path

import yaml

from .common import ARError, TEMPLATE_DIR, find_project_root, load_yaml, now_iso, rel_in_root
from . import lessons

SECTIONS = {1: "服务于哪条结论", 2: "假设", 3: "预测", 4: "决策表", 5: "实质进展的判定",
            6: "候选比较", 7: "更便宜的替代", 8: "成本", 9: "加速自查", 10: "边际价值"}
SEED_RULES = {"B1", "B2", "B3", "B4"}
STATUSES = {"draft", "revise", "approved", "awaiting_human", "running", "done", "failed", "killed"}
CLOSED = {"done", "failed", "killed"}
SMALL_GPU_H = 1.0
EXP_ID_RE = re.compile(r"^E\d+$")
CLAIM_RE = re.compile(r"(?<![A-Za-z0-9])C\d+(?![A-Za-z0-9])")
# 批准后仍会变化的字段，不计入内容指纹
MUTABLE = {"status", "result", "tier", "reviewed_at", "closed_at", "no_external_review", "human_approved_at", "human_note"}
NO_PROGRESS_LIMIT, MISS_LIMIT, STALE_DAYS, MAX_SEEDS = 5, 3, 7, 3


# ---------------- 解析 ----------------
def parse(text: str) -> tuple[dict, dict[int, str], str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.S)
    if not m:
        raise ARError("立项单缺少 YAML 头（--- ... ---）")
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise ARError(f"立项单 YAML 头不合法：{e}")
    body = m.group(2)
    secs: dict[int, str] = {}
    parts = re.split(r"^##\s+", body, flags=re.M)
    tail = ""
    for p in parts[1:]:
        head, _, content = p.partition("\n")
        content = lessons._strip_comments(content).strip()
        hm = re.match(r"(\d+)\.", head.strip())
        if hm:
            secs[int(hm.group(1))] = content
        elif head.strip().startswith("结果回填"):
            tail = content
    return meta, secs, tail


def load(path: Path) -> tuple[dict, dict[int, str], str]:
    return parse(path.read_text(encoding="utf-8"))


def _set_meta(path: Path, updates: dict) -> None:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.S)
    meta = yaml.safe_load(m.group(1)) or {}
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(meta.get(k), dict):
            meta[k].update(v)
        else:
            meta[k] = v
    path.write_text("---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + m.group(2),
                    encoding="utf-8")


def all_proposals(root: Path, exclude: Path | None = None) -> list[tuple[Path, dict, str]]:
    """所有立项单。有一张读不出来就报错：跳过它会漏算预算、漏掉没写的经验。"""
    out = []
    for p in sorted((root / "proposals").glob("*.md")):
        if p.name.startswith("_") or (exclude and p.resolve() == exclude.resolve()):
            continue
        try:
            meta, _, tail = load(p)
        except ARError as e:
            raise ARError(f"proposals/{p.name} 读不出来，请先修好它（预算和经验检查都要用到）：{e}")
        out.append((p, meta, tail))
    return out


# ---------------- 批准记录 ----------------
def digest(path: Path) -> str:
    """立项单内容指纹：除去状态、结果回填等会变的部分。"""
    meta, secs, _ = load(path)
    core = {"meta": {k: v for k, v in meta.items() if k not in MUTABLE}, "secs": {str(k): v for k, v in secs.items()}}
    return hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _record_approval(root: Path, path: Path, by: str, dg: str) -> None:
    from .project import update_state

    def fn(st):
        if not isinstance(st.get("approvals"), dict):
            st["approvals"] = {}
        st["approvals"][path.name] = {"digest": dg, "by": by, "time": now_iso()}
    update_state(fn, root)


def approval(root: Path, path: Path) -> dict | None:
    """有效的批准记录；没有或内容已变返回 None。"""
    from .project import load_state
    a = (load_state(root).get("approvals") or {}).get(path.name)
    return a if a and a.get("digest") == digest(path) else None


# ---------------- 计划与预算 ----------------
def plan_budget(root: Path) -> dict:
    text = (root / "PLAN.md").read_text(encoding="utf-8")
    m = re.search(r"```yaml\s*\n(.*?)```", text, re.S)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise ARError(f"PLAN.md 里的 yaml 块不合法：{e}")
    return data.get("budget") or {}


def spent_gpu_hours(root: Path, exclude: Path | None = None) -> float:
    """已批准或已经提交过任务的立项单的预算。重审后状态变回 revise/awaiting_human 的，跑过的部分照样算。"""
    from . import remote
    submitted = {j.get("proposal") for j in remote.local_jobs(root)}
    return sum(float(m.get("gpu_hours") or 0) for p, m, _ in all_proposals(root, exclude)
               if m.get("status") in {"approved", "running", "done", "failed", "killed"} or p.name in submitted)


def over_budget(root: Path, meta: dict, path: Path | None = None) -> bool:
    total = plan_budget(root).get("total_gpu_hours")
    return total is not None and spent_gpu_hours(root, exclude=path) + float(meta.get("gpu_hours") or 0) > float(total)


def tier(root: Path, meta: dict, path: Path | None = None) -> str:
    gh = float(meta.get("gpu_hours") or 0)
    big_th = float(plan_budget(root).get("big_experiment_gpu_hours") or 20)
    if gh > big_th or over_budget(root, meta, path):
        return "big"
    return "small" if gh < SMALL_GPU_H else "medium"


# ---------------- 确定性检查 ----------------
def check(root: Path, path: Path) -> list[str]:
    meta, secs, _ = load(path)
    probs = []
    ids = meta.get("exp_ids")
    if not isinstance(ids, list) or not ids:
        probs.append("exp_ids 必须是非空列表")
    else:
        if len(ids) > 5:
            probs.append("同一张立项单最多覆盖 5 个实验（横切规则 A 配套规则）")
        bad = [x for x in ids if not EXP_ID_RE.match(str(x))]
        if bad:
            probs.append(f"实验编号格式应为 E<数字>：{bad}")
    if not str(meta.get("line") or "").strip():
        probs.append("line（所属方案线）不能为空")
    for k in ("gpu_hours", "steps", "vram_gb", "disk_gb"):
        v = meta.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
            probs.append(f"{k} 必须是正数")
    seeds = meta.get("seeds")
    if isinstance(seeds, bool) or not isinstance(seeds, int) or seeds < 1:
        probs.append("seeds 必须是 ≥1 的整数")
    elif seeds > 1:
        if meta.get("seed_rule") not in SEED_RULES:
            probs.append("多 seed 必须在 seed_rule 写明依据 B1/B2/B3/B4（横切规则 B）")
    if meta.get("status") not in STATUSES:
        probs.append(f"status 必须是 {sorted(STATUSES)} 之一")
    for n, name in SECTIONS.items():
        if not secs.get(n, "").strip():
            probs.append(f"第 {n} 节「{name}」没填")
    s1 = secs.get(1, "")
    if s1:
        claims = {str(c.get("id")) for c in (load_yaml(root / "CLAIMS.yaml", default={}) or {}).get("claims") or []}
        refs = set(CLAIM_RE.findall(s1))
        if not refs and "INNOVATION" not in s1:
            probs.append("第 1 节必须指向 CLAIMS.yaml 的条目（如 C2）或 INNOVATION.md 的具体内容")
        elif refs - claims:
            probs.append(f"第 1 节引用的结论 {sorted(refs - claims)} 在 CLAIMS.yaml 里不存在")
    if secs.get(3) and not re.search(r"[高中低]", secs[3]):
        probs.append("第 3 节要写把握程度（高 / 中 / 低）")
    if secs.get(6) and len(re.findall(r"^\s*(?:[-*]|\d+[.、)])\s+", secs[6], re.M)) < 2:
        probs.append("第 6 节至少列 2 个备选实验（用列表写）")
    return probs


# ---------------- 经验库放行条件 ----------------
def _closing_problems(root: Path, meta: dict, tail: str) -> list[str]:
    """收尾和放行共用：结果回填了，且每个实验都有属于它自己的经验条目。"""
    probs = []
    if not tail.strip():
        probs.append("「结果回填」没写（实际结果 vs 预测）")
    lids = (meta.get("result") or {}).get("lesson_ids") or []
    if not lids:
        probs.append("result.lesson_ids 为空：每个实验都要在 LESSONS.md 写一条（横切规则 D）")
        return probs
    entries = {e.lid: e for e in lessons.load(root)[0]}
    missing = [x for x in lids if x not in entries]
    if missing:
        probs.append(f"LESSONS.md 里没有 {missing}")
    covered = {x for lid in lids if lid in entries for x in entries[lid].exp_ids}
    for e in meta.get("exp_ids") or []:
        if e not in covered:
            probs.append(f"{e} 没有对应的经验条目（条目的「实验」一栏要写上 {e}）")
    return probs


def _finished_jobs(root: Path, name: str) -> tuple[int, list[dict]]:
    """(这张立项单提交过的任务数, 已结束任务的 job.json)。"""
    from . import remote
    jobs = [j for j in remote.local_jobs(root) if j.get("proposal") == name]
    ended = []
    for j in jobs:
        rec = root / "runs" / j["run_id"] / "job.json"
        if rec.exists():
            ended.append(json.loads(rec.read_text(encoding="utf-8")))
    return len(jobs), ended


def unclosed_lessons(root: Path, line: str, exclude: Path | None = None) -> list[str]:
    """同一方案线上已结束的实验，必须都回填了结果、并在 LESSONS.md 有对应条目。"""
    probs = []
    for p, meta, tail in all_proposals(root, exclude):
        if str(meta.get("line")) != str(line):
            continue
        if meta.get("status") not in CLOSED:              # 跑过任务后又重审（状态变回 revise 等）的也算
            n, ended = _finished_jobs(root, p.name)
            if n and len(ended) == n:
                probs.append(f"{p.name}：任务都跑完了但还没收尾（写好结果回填和经验后运行 ar proposal close）")
        elif meta.get("status") in CLOSED:
            probs += [f"{p.name}：{x}" for x in _closing_problems(root, meta, tail)]
    return probs


def can_enqueue(root: Path, path: Path) -> list[str]:
    """队列放行：检查通过、批准有效且内容没变、预算够、经验都记了、没有待做的复盘。返回拒绝理由列表。"""
    from .project import load_state
    probs = check(root, path)
    meta, _, _ = load(path)
    if probs:
        return probs
    if meta.get("status") not in {"approved", "running"}:
        probs.append(f"立项单状态是 {meta.get('status')}，必须是 approved 才能进队列")
    a = approval(root, path)
    if a is None:
        probs.append("没有有效的批准记录（没审过，或批准后改了内容）。请运行 ar proposal review 重新送审")
    elif a["by"] != "human" and over_budget(root, meta, path):
        probs.append("按现在的占用，加上它会超出 PLAN 总预算，需要人批准（重新送审后由人 approve-human）")
    ln = (load_state(root)["lines"] or {}).get(str(meta.get("line"))) or {}
    if ln.get("review_required"):
        probs.append(f"方案线 {meta.get('line')} 要先复盘：{ln['review_required']}。"
                     f"复盘后运行 ar proposal reviewed --line {meta.get('line')} --report <报告路径>")
    return probs + unclosed_lessons(root, meta.get("line"), exclude=path)


# ---------------- 审查 ----------------
def review(root: Path, path: Path, runner=None) -> tuple[str, list]:
    """按成本分档送审，返回 (新状态, 审查结果列表)。"""
    from . import review as rv
    from .project import load_state, reviewers_for
    probs = check(root, path)
    if probs:
        raise ARError("立项单没通过字段检查，先修：\n  - " + "\n  - ".join(probs))
    meta, _, _ = load(path)
    # running 也能重审：跑失败后按巡查建议改了 vram_gb、或超预算要人批，都得改立项单重新送审
    if meta["status"] not in {"draft", "revise", "approved", "awaiting_human", "running"}:
        raise ARError(f"立项单状态是 {meta['status']}，不能再送审")
    dg = digest(path)
    t = tier(root, meta, path)
    roles = rv.load_roles(root)
    want = ["hard"] if t == "small" else ["hard", "broad"]
    names = []
    for role in want:
        if not reviewers_for(roles, role):
            raise ARError(f"roles.yaml 里没有负责 {role} 的审查员，这一档必须有。可以让一个审查员同时写 roles: [hard, broad]")
        for r in reviewers_for(roles, role):
            if r["name"] not in names:
                names.append(r["name"])
    rel = rel_in_root(root, path)
    prompt = (f"请审查实验立项单 {rel}（成本档：{t}）。对照横切规则 A：\n"
              f"- 第 4 节决策表：不同结果是否真的导向不同的下一步？如果不管结果怎样下一步都一样，判 REVISE。\n"
              f"- 第 5 节：是否真能带来实质进展（改变结论状态 / 排除或确认失败原因 / 预期提升超过噪声带）。\n"
              f"- 第 10 节边际价值：答案是否已能从现有结果（leaderboard.md、LESSONS.md）推出？是否和已有实验高度重复？\n"
              f"- 第 9 节加速自查是否只用了 A/B 档；成本估计是否合理。\n"
              + ("- 只需快速看第 4、5、10 节是否站得住。\n" if t == "small" else
                 "- 同时检查是否偏离 INNOVATION.md、是否在 PLAN.md 允许范围内。\n"))
    kw = {"runner": runner} if runner else {}
    out = rv.review_all(root, f"proposal_{path.stem}", prompt, reviewers=names, **kw)
    if digest(path) != dg:
        raise ARError("审查期间立项单内容变了，这次结论作废，请重新送审")
    need_human = t == "big" or meta["seeds"] > MAX_SEEDS
    new = "revise" if not out.passed else "awaiting_human" if need_human else "approved"
    if new == "awaiting_human":
        st = load_state(root)
        # 夜里本该问人的由主力决定（设计 2.5 节），但超出总预算仍然禁止
        if st["mode"] == "sleep" and (st.get("sleep") or {}).get("aligned") and not over_budget(root, meta, path):
            from .sleep import decide
            new = "approved"
            decide(root, f"立项单 {path.stem} 按规则要人批准（{meta['gpu_hours']} GPU 小时，{meta['seeds']} 个 seed）",
                   "夜间由主力批准运行", f"审查员已通过；未超出 PLAN 总预算；详见 proposals/{path.name}")
    if new == "approved":
        _record_approval(root, path, "main-night" if need_human else "review", dg)
    _set_meta(path, {"status": new, "tier": t, "reviewed_at": now_iso(),
                     "no_external_review": out.no_external_review})
    return new, out.results


def mark_running(root: Path, path: Path) -> None:
    _set_meta(path, {"status": "running"})


def approve_human(root: Path, path: Path, note: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError("大实验只能由人在交互式终端里批准")
    meta, _, _ = load(path)
    if meta.get("status") != "awaiting_human":
        raise ARError(f"立项单状态是 {meta.get('status')}，不是 awaiting_human")
    probs = check(root, path)
    if probs:
        raise ARError("立项单检查没通过：\n  - " + "\n  - ".join(probs))
    dg = digest(path)
    print(path.read_text(encoding="utf-8"))
    if input(f"批准 {path.stem}（{meta.get('gpu_hours')} GPU 小时，{meta.get('seeds')} 个 seed"
             f"{'，会超出总预算' if over_budget(root, meta, path) else ''}）？输入 yes：").strip() != "yes":
        raise ARError("已取消")
    if digest(path) != dg:
        raise ARError("确认期间立项单内容变了，已取消")
    _record_approval(root, path, "human", dg)
    _set_meta(path, {"status": "approved", "human_approved_at": now_iso(), "human_note": note})


# ---------------- 收尾 ----------------
def close(root: Path, path: Path, status: str, today: _dt.date | None = None) -> list[str]:
    """跑完收尾：检查结果回填与 LESSONS 条目，更新方案线统计。返回需要触发的提醒。"""
    from .project import update_state
    if status not in CLOSED:
        raise ARError(f"status 必须是 {sorted(CLOSED)} 之一")
    meta, _, tail = load(path)
    if meta.get("status") in CLOSED:
        raise ARError(f"{path.name} 已经收尾过（{meta['status']}），不重复计数")
    res = meta.get("result") or {}
    n, ended = _finished_jobs(root, path.name)
    probs = _closing_problems(root, meta, tail)
    if n > len(ended):
        probs.append(f"还有 {n - len(ended)} 个任务没结束或结果没拉回本地（ar server pull）")
    if not isinstance(res.get("progress"), bool) or not isinstance(res.get("prediction_hit"), bool):
        probs.append("result.progress 和 result.prediction_hit 必须填 true/false")
    lp = lessons.check(root)
    if lp:
        probs.append("LESSONS.md 校验没通过：" + "；".join(lp[:5]))
    if probs:
        raise ARError("不能收尾：\n  - " + "\n  - ".join(probs))
    # 统计用实际跑实验的日期；没有远端记录时用今天
    days = {str(j[k])[:10] for j in ended for k in ("started_at", "ended_at") if j.get(k)} or {str(today or _dt.date.today())}
    line, count = str(meta.get("line")), len(meta["exp_ids"])
    alerts = []

    def f(st):
        ln = st["lines"].setdefault(line, {})
        for k, v in (("active_dates", []), ("no_progress_streak", 0), ("prediction_miss_streak", 0), ("closed", []),
                     ("last_progress", None), ("status", "active"), ("days_since_progress", []), ("review_required", None)):
            if ln.get(k) is None:
                ln[k] = v
        if path.name in ln["closed"]:                        # 上次写完 STATE 后中断过：不重复计数
            return
        ln["closed"].append(path.name)
        ln["active_dates"] = sorted(set(ln["active_dates"]) | days)
        if res["progress"]:
            ln.update(no_progress_streak=0, last_progress=max(days), days_since_progress=[])
        else:
            ln["no_progress_streak"] += count
            ln["days_since_progress"] = sorted(set(ln["days_since_progress"]) | days)
        ln["prediction_miss_streak"] = 0 if res["prediction_hit"] else ln["prediction_miss_streak"] + count
        why = []
        if ln["no_progress_streak"] >= NO_PROGRESS_LIMIT:
            why.append(f"连续 {ln['no_progress_streak']} 个实验没有实质进展，强制外环复盘")
        if ln["prediction_miss_streak"] >= MISS_LIMIT:
            why.append(f"连续 {ln['prediction_miss_streak']} 次预测落空，对问题的理解可能有偏差")
        if why:
            ln["review_required"] = "；".join(why)
            alerts.append(f"方案线 {line}：{ln['review_required']}（主力与审查员各自独立复盘后对齐；复盘完成前不放行新实验）")
        if len(ln["days_since_progress"]) >= STALE_DAYS:
            alerts.append(f"方案线 {line} 实际跑实验 {len(ln['days_since_progress'])} 天没有实质进展："
                          f"写「是否放弃」评估报告交给人（只建议不自动放弃）")
    update_state(f, root)
    _set_meta(path, {"status": status, "closed_at": now_iso()})
    return alerts


def reviewed(root: Path, line: str, report: str) -> None:
    """外环复盘完成：登记报告，解除拦截，连续计数清零（"多少天没进展"不清零）。"""
    from .project import update_state
    rel = rel_in_root(root, report, what="复盘报告")
    p = root / rel
    if not p.is_file() or len(p.read_text(encoding="utf-8").strip()) < 100:
        raise ARError(f"{rel} 不存在或内容太少。复盘报告要写：两方各自的独立结论、分歧、对齐后的判断、下一步")

    def f(st):
        ln = st["lines"].get(line)
        if not ln or not ln.get("review_required"):
            raise ARError(f"方案线 {line} 没有待做的复盘")
        st["history"].append({"time": now_iso(), "line_reviewed": line, "reason": ln["review_required"], "report": rel})
        ln.update(review_required=None, no_progress_streak=0, prediction_miss_streak=0)
    update_state(f, root)


def new(root: Path, exp_id: str, line: str) -> Path:
    if not EXP_ID_RE.match(exp_id):
        raise ARError("实验编号格式应为 E<数字>，例如 E012")
    dst = root / "proposals" / f"{exp_id}.md"
    if dst.exists():
        raise ARError(f"{dst.name} 已存在")
    src = root / "proposals" / "_TEMPLATE.md"
    shutil.copy2(src if src.exists() else TEMPLATE_DIR / "proposals" / "_TEMPLATE.md", dst)
    _set_meta(dst, {"exp_ids": [exp_id], "line": line})
    return dst


# ---------------- CLI ----------------
def _cmd(a):
    root = find_project_root()
    if a.action == "reviewed":
        if not a.line or not a.report:
            raise ARError("reviewed 需要 --line 和 --report")
        reviewed(root, a.line, a.report)
        print(f"已登记复盘，方案线 {a.line} 恢复放行")
        return
    if not a.target:
        raise ARError("需要写实验编号或立项单路径")
    if a.action == "new":
        print(f"已生成 {new(root, a.target, a.line or '')}")
        return
    path = root / rel_in_root(root, a.target, what="立项单")
    if a.action == "check":
        probs = check(root, path)
        meta, _, _ = load(path)
        if probs:
            print(f"[不通过] {len(probs)} 个问题：")
            for p in probs:
                print("  -", p)
            return 1
        print(f"[通过] 成本档：{tier(root, meta, path)}")
    elif a.action == "review":
        st, res = review(root, path)
        for r in res:
            print(f"  {r.reviewer}: {r.status} -> {r.raw_path}")
        print(f"立项单状态：{st}" + ("（大实验，等人在终端运行 ar proposal approve-human 批准）" if st == "awaiting_human" else ""))
        return 0 if st in {"approved", "awaiting_human"} else 1
    elif a.action == "enqueue-check":
        probs = can_enqueue(root, path)
        if probs:
            print("[不放行]")
            for p in probs:
                print("  -", p)
            return 1
        print("[放行]")
    elif a.action == "close":
        if not a.status:
            raise ARError("close 需要 --status done/failed/killed")
        for al in close(root, path, a.status):
            print("[提醒]", al)
        print("已收尾")
    elif a.action == "approve-human":
        approve_human(root, path, a.note or "")
        print("已批准")


def register(sub):
    s = sub.add_parser("proposal", help="立项单：new / check / review / enqueue-check / close / reviewed / approve-human")
    s.add_argument("action", choices=["new", "check", "review", "enqueue-check", "close", "reviewed", "approve-human"])
    s.add_argument("target", nargs="?", help="new 时为实验编号，其余为立项单路径")
    s.add_argument("--line")
    s.add_argument("--status", choices=sorted(CLOSED))
    s.add_argument("--note")
    s.add_argument("--report", help="reviewed 时的复盘报告路径")
    s.set_defaults(func=_cmd)
