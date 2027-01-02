"""P0-5 实验立项关口 + 多种子规则（横切规则 A、B），并接上 P0-8 经验库的放行条件。

- ar proposal new <exp_id> --line X       从模板生成 proposals/<exp_id>.md
- ar proposal check <文件>                 确定性字段检查（不调用模型）
- ar proposal review <文件…>              送审；一次可以送一批（3～5 张），合成一次讨论，省协作 agent 的额度
- ar proposal decide <文件> --reason …    审了 3 轮还谈不拢时由主力决定；审查员判 BLOCKED（作弊或数据泄漏）的不行
- ar proposal close <文件> --status done   跑完收尾：结果回填 + LESSONS 条目必须存在；更新方案线统计
- can_enqueue(...)                         队列放行判断（看门狗、ar queue 用）
- ar proposal reviewed --line X --report <复盘报告>   复盘完成（复盘不拦新实验）
不设算力预算：gpu_hours 只用来估计队列能跑多久。超过 3 个 seed 白天要人批（ar proposal approve-human）。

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
SEED_RULES = {"B1", "B3", "USER"}               # B1 分数接近、分不清是进步还是运气时，白天补测一次基线波动；B3 怀疑是运气且影响下一步方向；USER 用户要求
KINDS = {"mechanism": "从机制上改进", "diagnose": "查清一个失败原因", "baseline": "基线", "tuning": "调参"}
LOW_VALUE = {"ablation": "消融", "sensitivity": "敏感性分析", "multiseed": "多种子", "control": "公平对照", "rigor": "只为更严谨"}   # 用户没要求就不跑
MAX_ROUNDS = 3
OUTCOMES = {"progress": "有进展", "promising": "有希望，带病因进入下一轮", "failed": "没用"}
HOPE = {"高", "中", "低"}
STATUSES = {"draft", "revise", "approved", "awaiting_human", "running", "done", "failed", "killed"}
CLOSED = {"done", "failed", "killed"}
SMALL_GPU_H = 1.0
EXP_ID_RE = re.compile(r"^E\d+$")
CLAIM_RE = re.compile(r"(?<![A-Za-z0-9])C\d+(?![A-Za-z0-9])")
# 批准后仍会变化的字段，不计入内容指纹
MUTABLE = {"status", "result", "tier", "reviewed_at", "closed_at", "no_external_review", "human_approved_at", "human_note"}
STRICT = {"draft", "revise", "awaiting_human"}   # 新字段只要求还没批准的立项单填，已批准的旧单照常跑
STALE_DAYS, MAX_SEEDS = 7, 3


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
    """所有立项单。有一张读不出来就报错：跳过它会漏掉没写的经验。"""
    out = []
    for p in sorted((root / "proposals").glob("*.md")):
        if p.name.startswith("_") or (exclude and p.resolve() == exclude.resolve()):
            continue
        try:
            meta, _, tail = load(p)
        except ARError as e:
            raise ARError(f"proposals/{p.name} 读不出来，请先修好它（经验检查要用到）：{e}")
        out.append((p, meta, tail))
    return out


def has_first_result(root: Path) -> bool:
    """主线有没有拿到第一个真实结果：跑完收尾的非基线实验，或接手时登记过的旧实验。"""
    from .adopt import old_exps
    return bool(old_exps(root)) or any(m.get("status") == "done" and m.get("kind") != "baseline" for _, m, _ in all_proposals(root))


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


# ---------------- 成本档 ----------------
def tier(meta: dict) -> str:
    return "small" if float(meta.get("gpu_hours") or 0) < SMALL_GPU_H else "medium"


# ---------------- 确定性检查 ----------------
def based_on(meta: dict) -> list[str] | None:
    """在哪些实验的基础上。第一个实验返回 []；没写或写法不对返回 None。"""
    b = meta.get("based_on")
    if b == "无" or b == ["无"]:
        return []
    b = [b] if isinstance(b, str) else b
    return b if isinstance(b, list) and b and all(EXP_ID_RE.match(str(x)) for x in b) else None


def link_followups(root: Path) -> None:
    """把开跑过的后续实验补到它所依据的实验记录里。那条记录还没写时先跳过，等它收尾时再补。"""
    for _, m, _ in all_proposals(root):
        if m.get("status") not in CLOSED | {"running"}:
            continue
        for b in based_on(m) or []:
            lessons.add_fields(root, b, {f"后续改动 {'、'.join(map(str, m['exp_ids']))}": str(m.get("changes") or "没写")})


def _check_value(root: Path, meta: dict) -> list[str]:
    """值不值得跑、判定标准是不是太苛刻。"""
    probs, kind = [], meta.get("kind")
    asked = str(meta.get("user_request") or "").strip()
    if kind in LOW_VALUE:
        if not asked:
            probs.append(f"{LOW_VALUE[kind]}实验边际效应低，用户没要求就不跑（要求过就把原话写进 user_request）")
    elif kind not in KINDS:
        probs.append(f"kind 要写明是哪类实验：{'、'.join(f'{k}（{v}）' for k, v in {**KINDS, **LOW_VALUE}.items())}")
    base = based_on(meta)
    if base is None:
        probs.append("based_on 写在哪个实验的基础上改的，例如 [E010]；第一个实验写 无")
    elif base:
        from .adopt import old_exps
        known = set(old_exps(root)) | {str(x) for _, m, _ in all_proposals(root) for x in m.get("exp_ids") or []}
        if set(base) - known or set(base) & {str(x) for x in meta.get("exp_ids") or []}:
            probs.append(f"based_on 要写已有的、别的实验编号，当前 {base}")
        if not str(meta.get("changes") or "").strip():
            probs.append("changes 写清相对那个实验改了什么")
    if kind == "tuning" and not str(meta.get("tuning_reason") or "").strip():
        probs.append("单纯调参默认不做；十分确认有很大帮助时，把依据写进 tuning_reason")
    pri = meta.get("primary")
    if not isinstance(pri, list) or not 1 <= len(pri) <= 2 or not all(str(x or "").strip() for x in pri):
        probs.append("primary 写 1～2 个主判据，不要更多（多条「且」字门槛会误杀好方向）")
    if not isinstance(meta.get("guard"), str) or not meta["guard"].strip():
        probs.append("guard 写 1 条底线保护（一句话）")
    if meta.get("seeds") != 1:
        rule = meta.get("seed_rule")
        if rule in {"B1", "B3"} and not str(meta.get("seed_reason") or "").strip():
            probs.append("多跑几个种子要在 seed_reason 写明：哪个结果分不清是进步还是运气、结论会怎样影响下一步方向（项目开头不跑）")
        if rule == "USER" and not asked:
            probs.append("seed_rule 写了 USER，要把用户的原话写进 user_request")
        if rule == "B1" and (load_yaml(root / "STATE.yaml") or {}).get("mode") == "sleep":
            probs.append("测基线波动不在夜里跑")
    return probs


def check(root: Path, path: Path, strict: bool | None = None) -> list[str]:
    meta, secs, _ = load(path)
    from .adopt import id_taken
    probs = id_taken(root, meta.get("exp_ids")) + (_check_value(root, meta) if (meta.get("status") in STRICT if strict is None else strict) else [])
    ids = meta.get("exp_ids")
    if not isinstance(ids, list) or not ids:
        probs.append("exp_ids 必须是非空列表")
    else:
        if len(ids) > 5:
            probs.append("同一张立项单最多覆盖 5 个实验")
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
            probs.append("多 seed 必须在 seed_rule 写明依据 B1/B3/USER（各是什么意思见立项单模板）")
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
        probs.append("result.lesson_ids 为空：每个实验都要在 LESSONS.md 写一条")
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
    jobs = [j for j in remote.local_jobs(root) if j.get("proposal") == name and not j.get("speed")]   # 提速验证不算实验
    ended = []
    for j in jobs:
        rec = root / "runs" / j["run_id"] / "job.json"
        if rec.exists():
            ended.append({**j, **json.loads(rec.read_text(encoding="utf-8"))})   # 服务器名只在本地队列里有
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
    """队列放行：检查通过、批准有效且内容没变；白天还要求经验都记了。返回拒绝理由列表。"""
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
    if load_state(root).get("mode") == "sleep":              # 夜里实验不能停：没收尾的由巡查催，不拦新实验
        return probs
    return probs + unclosed_lessons(root, meta.get("line"), exclude=path)


# ---------------- 审查 ----------------
def _verdict_for(r, stem: str, many: bool) -> str:
    """一批送审时，按「E012: APPROVED」逐张取结论；没写清楚的按整体结论算。"""
    if many and r.text:
        m = re.findall(rf"^\W*{re.escape(stem)}\W*[:：]\W*(APPROVED|REVISE|BLOCKED)", r.text, re.M)
        if m and r.status in {"APPROVED", "REVISE", "BLOCKED"}:
            return m[-1]
    return r.status


def _approve(root: Path, path: Path, by: str, t: str, no_ext: bool) -> None:
    _record_approval(root, path, by, digest(path))
    _set_meta(path, {"status": "approved", "tier": t, "reviewed_at": now_iso(), "no_external_review": no_ext})


def review_many(root: Path, paths: list[Path], runner=None) -> dict:
    """一批立项单合成一次送审。返回 {文件名: 新状态} 和审查结果。"""
    from . import review as rv
    from .adopt import review_hint
    from .project import load_state, reviewers_for, update_state
    if not 1 <= len(paths) <= 5 or len({p.name for p in paths}) != len(paths):
        raise ARError("一次送审 1～5 张不同的立项单")
    metas = {}
    for p in paths:
        probs = check(root, p, strict=True)
        if probs:
            raise ARError(f"{p.name} 没通过字段检查，先修：\n  - " + "\n  - ".join(probs))
        metas[p], _, _ = load(p)
        # running 也能重审：跑失败后按巡查建议改了 vram_gb 等
        if metas[p]["status"] not in {"draft", "revise", "approved", "awaiting_human", "running"}:
            raise ARError(f"{p.name} 状态是 {metas[p]['status']}，不能再送审")
    dg = {p: digest(p) for p in paths}
    tiers = {p: tier(metas[p]) for p in paths}
    roles = rv.load_roles(root)
    names = []
    for role in ["hard"] if all(t == "small" for t in tiers.values()) else ["hard", "broad"]:
        if not reviewers_for(roles, role):
            raise ARError(f"roles.yaml 里没有负责 {role} 的审查员，这一档必须有。可以让一个审查员同时写 roles: [hard, broad]")
        names += [r["name"] for r in reviewers_for(roles, role) if r["name"] not in names]
    many = len(paths) > 1
    prompt = ("请和主力一起推敲下面的实验设计，目标是找到能实实在在提升性能的实验：\n" +
              "".join(f"- {rel_in_root(root, p)}\n" for p in paths) +
              "看这几点：\n"
              "- 机制（第 2、5 节）：为什么这样改会有用，道理说不说得通；只是调参数的，有没有过硬的依据。有更好的改法直接提。\n"
              "- 第 4 节决策表：不同结果是否真的导向不同的下一步？不管结果怎样下一步都一样，判 REVISE。\n"
              "- kind 有没有标错：实际是消融、多种子、公平对照（为了说明涨分不是别的原因带来的），却写成 mechanism 或 diagnose，判 REVISE。\n"
              "- 第 10 节边际价值：答案是否已能从 leaderboard.md、LESSONS.md 推出？只是为了更严谨的，判 REVISE。\n"
              "- 判定标准：主判据 1～2 个加 1 条底线。太苛刻、会误杀真正有用的改进，或小样本用了偏向负值的规则"
              "（只去掉最高分、每个小分组都不能跌）的，要指出来。**不要要求补消融、敏感性分析、多种子或额外门槛。**\n"
              + review_hint(root) +
              "- 有没有偏离 INNOVATION.md 的主线和目标。小的创新点和工程做法可以变，不算偏离。\n"
              "- 混合精度、float32 等可以用，不用因此打回；同一组要比较的实验精度不一样才判 REVISE。\n"
              "成本估计、排队和提速由主力自己定，不用评论。\n"
              "BLOCKED 只用于作弊或数据泄漏（例如用测试集调参、改评测让分数变高；把“看测试集的上限”列出来当参照，写明不用来选值、并且自动选的值已经先定好的，不算）；其他意见用 REVISE。\n" +
              ("每张立项单单独给结论，各占一行，例如「" + paths[0].stem + ": APPROVED」；最后一行的 VERDICT 写其中最差的那个。\n" if many else ""))
    kw = {"runner": runner} if runner else {}
    out = rv.review_all(root, "proposal_" + "_".join(p.stem for p in paths), prompt, reviewers=names, **kw)
    if any(digest(p) != dg[p] for p in paths):
        raise ARError("审查期间立项单内容变了，这次结论作废，请重新送审")
    states = {}
    for p in paths:
        vs = [_verdict_for(r, p.stem, many) for r in out.results if r.status != "UNAVAILABLE"]
        ok = all(v in rv.PASS_STATUSES for v in vs)

        def f(st, p=p, ok=ok, vs=vs):
            rounds = st.setdefault("review_rounds", {})
            if ok:
                rounds.pop(p.name, None)
            else:
                rounds[p.name] = {"n": (rounds.get(p.name) or {}).get("n", 0) + 1, "blocked": "BLOCKED" in vs}
        update_state(f, root)
        many_seeds = metas[p]["seeds"] > MAX_SEEDS and metas[p].get("seed_rule") != "USER"
        new = "revise" if not ok else "awaiting_human" if many_seeds else "approved"
        st = load_state(root)
        if new == "awaiting_human" and st["mode"] == "sleep" and (st.get("sleep") or {}).get("aligned"):
            from .sleep import decide as note                # 夜里本该问人的由主力决定（设计 2.5 节）
            new = "approved"
            note(root, f"立项单 {p.stem} 按规则要人批准（{metas[p]['seeds']} 个 seed）", "夜间由主力批准运行",
                 f"审查员已通过；详见 proposals/{p.name}")
        if new == "approved":
            _approve(root, p, "main-night" if many_seeds else "review", tiers[p], out.no_external_review)
        else:
            _set_meta(p, {"status": new, "tier": tiers[p], "reviewed_at": now_iso(), "no_external_review": out.no_external_review})
        states[p.name] = new
    return {"states": states, "results": out.results}


def review(root: Path, path: Path, runner=None) -> tuple[str, list]:
    r = review_many(root, [path], runner)
    return r["states"][path.name], r["results"]


def decide(root: Path, path: Path, reason: str) -> None:
    """谈了 3 轮还不一致：主力决定，写明理由。"""
    from .project import load_state, update_state
    from .sleep import decide as note
    if len(reason.strip()) < 10:
        raise ARError("要写清理由：审查员的意见是什么，为什么不采纳")
    r = (load_state(root).get("review_rounds") or {}).get(path.name) or {}
    if r.get("blocked"):
        raise ARError("审查员判了 BLOCKED（作弊或数据泄漏），主力不能自己放行。改掉问题后重新送审")
    if r.get("n", 0) < MAX_ROUNDS:
        raise ARError(f"才讨论了 {r.get('n', 0)} 轮，满 {MAX_ROUNDS} 轮还不一致才由主力决定")
    probs = check(root, path, strict=True)
    if probs:
        raise ARError("立项单没通过字段检查：\n  - " + "\n  - ".join(probs))
    _approve(root, path, "main-decided", tier(load(path)[0]), False)
    update_state(lambda st: st["review_rounds"].pop(path.name, None), root)
    note(root, f"立项单 {path.stem} 讨论 {r['n']} 轮没谈拢", "主力决定运行", reason)


def mark_running(root: Path, path: Path) -> None:
    _set_meta(path, {"status": "running"})
    try:
        link_followups(root)
    except (ARError, OSError) as e:                           # 任务已经提交了，记录补不上不能算入队失败
        print(f"[提醒] 后续改动没补进 LESSONS.md（{e}），下次收尾时会再补")


def approve_human(root: Path, path: Path, note: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ARError("超过 3 个 seed 的实验只能由人在交互式终端里批准")
    meta, _, _ = load(path)
    if meta.get("status") != "awaiting_human":
        raise ARError(f"立项单状态是 {meta.get('status')}，不是 awaiting_human")
    probs = check(root, path)
    if probs:
        raise ARError("立项单检查没通过：\n  - " + "\n  - ".join(probs))
    dg = digest(path)
    print(path.read_text(encoding="utf-8"))
    if input(f"批准 {path.stem}（{meta.get('gpu_hours')} GPU 小时，{meta.get('seeds')} 个 seed）？输入 yes：").strip() != "yes":
        raise ARError("已取消")
    if digest(path) != dg:
        raise ARError("确认期间立项单内容变了，已取消")
    _record_approval(root, path, "human", dg)
    _set_meta(path, {"status": "approved", "human_approved_at": now_iso(), "human_note": note})


# ---------------- 收尾 ----------------
def _record_problems(root: Path, meta: dict, ended: list[dict], status: str) -> list[str]:
    """每个实验的记录写全了没有。在谁的基础上改的，立项单里写了就不用再写。"""
    probs, lids = [], (meta.get("result") or {}).get("lesson_ids") or []
    base = based_on(meta)
    mine = {str(x) for x in meta.get("exp_ids") or []}
    for e in lessons.load(root)[0]:
        if e.lid not in lids or not mine & set(e.exp_ids):
            continue
        if base is not None:
            e.fields.setdefault("在哪个实验的基础上", "、".join(base) or "无")
        probs += lessons.record_problems(e, status != "done")
        runs = [j["run_id"] for j in ended if j.get("exp_id") in e.exp_ids]
        if runs and not any(r in e.fields.get("证据", "") for r in runs):
            probs.append(f"{e.lid}：「证据」要写结果在哪个运行里，例如 runs/{runs[0]}/")
    return probs


def _where(root: Path, j: dict) -> str:
    """完整结果在服务器的哪个文件夹，本地摘要在哪。"""
    local = f"runs/{j['run_id']}"
    try:
        d = json.loads((root / local / "REMOTE.json").read_text(encoding="utf-8"))
        size = d.get("bytes") or 0
        return f"{d.get('server') or j.get('server') or '服务器未知'}:{d['dir']}（{d.get('count')} 个文件，{size / 1e9:.2f} GB），本地摘要 {local}/"
    except (OSError, ValueError, KeyError, TypeError):
        return f"本地 {local}/（服务器上的位置没查到）"


def _auto_record(root: Path, meta: dict, ended: list[dict]) -> None:
    base = based_on(meta)
    for x in map(str, meta.get("exp_ids") or []):
        add = {} if base is None else {"在哪个实验的基础上": "、".join(base) or "无"}
        runs = [f"{j['run_id']}（代码 {j.get('code') or '未知'}，{j.get('server') or '服务器未知'}，"
                f"{str(j.get('started_at') or '?')[:16]} 到 {str(j.get('ended_at') or '?')[:16]}，{j.get('result') or '结果未知'}）"
                for j in ended if j.get("exp_id") == x]
        if runs:
            add[f"运行信息 {x}"] = "；".join(runs)
            add[f"结果存在哪 {x}"] = "；".join(_where(root, j) for j in ended if j.get("exp_id") == x)
        lessons.add_fields(root, x, add)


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
    probs += _record_problems(root, meta, ended, status)
    outcome = res.get("outcome")
    if outcome not in OUTCOMES:
        probs.append(f"result.outcome 写 {'、'.join(f'{k}（{v}）' for k, v in OUTCOMES.items())}")
    if outcome == "promising" and not str(res.get("weak_point") or "").strip():
        probs.append("判成「有希望」要在 result.weak_point 写明输在哪、下一轮怎么修")
    if res.get("hope_main") not in HOPE or res.get("hope_collab") not in HOPE | {"未知"}:
        probs.append("result.hope_main、result.hope_collab 写你和协作 agent 各自对这条方案线的判断：高 / 中 / 低（协作 agent 用不了时写 未知）")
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
        for k, v in (("active_dates", []), ("no_progress_streak", 0), ("closed", []),
                     ("last_progress", None), ("status", "active"), ("days_since_progress", []), ("review_required", None)):
            if ln.get(k) is None:
                ln[k] = v
        if path.name in ln["closed"]:                        # 上次写完 STATE 后中断过：不重复计数
            return
        ln["closed"].append(path.name)
        ln["active_dates"] = sorted(set(ln["active_dates"]) | days)
        if outcome == "progress":
            ln.update(no_progress_streak=0, last_progress=max(days), days_since_progress=[])
        else:
            ln["no_progress_streak"] += count                 # 只是统计，不触发任何拦截
            ln["days_since_progress"] = sorted(set(ln["days_since_progress"]) | days)
        ln.update(hope_main=res["hope_main"], hope_collab=res["hope_collab"])
        if "低" in (res["hope_main"], res["hope_collab"]):
            ln["review_required"] = f"希望不大（主力判断 {res['hope_main']}，协作 agent 判断 {res['hope_collab']}，见 {path.name}）"
            alerts.append(f"方案线 {line} {ln['review_required']}：主力和协作 agent 各自独立找原因，再一起讨论，写复盘报告。"
                          f"复盘期间实验照跑")
        if len(ln["days_since_progress"]) >= STALE_DAYS:
            alerts.append(f"方案线 {line} 实际跑实验 {len(ln['days_since_progress'])} 天没有实质进展："
                          f"写「是否放弃」评估报告交给人（只建议不自动放弃）")
    update_state(f, root)
    _set_meta(path, {"status": status, "closed_at": now_iso()})
    _auto_record(root, meta, ended)
    link_followups(root)
    return alerts


def reviewed(root: Path, line: str, report: str) -> None:
    """复盘完成：登记报告（"多少天没进展"不清零）。"""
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
        ln.update(review_required=None, no_progress_streak=0)
    update_state(f, root)


def new(root: Path, exp_id: str, line: str) -> Path:
    if not EXP_ID_RE.match(exp_id):
        raise ARError("实验编号格式应为 E<数字>，例如 E012")
    dst = root / "proposals" / f"{exp_id}.md"
    if dst.exists():
        raise ARError(f"{dst.name} 已存在")
    from .adopt import id_taken
    if id_taken(root, [exp_id]):
        raise ARError(id_taken(root, [exp_id])[0])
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
        print(f"已登记复盘，方案线 {a.line}")
        return
    if not a.target:
        raise ARError("需要写实验编号或立项单路径")
    if a.action == "new":
        print(f"已生成 {new(root, a.target, a.line or '')}")
        return
    path = root / rel_in_root(root, a.target, what="立项单")
    if a.more and a.action != "review":
        raise ARError("只有 review 能一次写多张立项单")
    if a.action == "check":
        probs = check(root, path)
        meta, _, _ = load(path)
        if probs:
            print(f"[不通过] {len(probs)} 个问题：")
            for p in probs:
                print("  -", p)
            return 1
        print(f"[通过] 成本档：{tier(meta)}")
    elif a.action == "review":
        out = review_many(root, [path] + [root / rel_in_root(root, x, what="立项单") for x in a.more])
        for r in out["results"]:
            print(f"  {r.reviewer}: {r.status} -> {r.raw_path}")
        for n, st in out["states"].items():
            print(f"{n}：{st}" + ("（超过 3 个 seed，等人在终端运行 ar proposal approve-human 批准）" if st == "awaiting_human" else ""))
        return 0 if set(out["states"].values()) <= {"approved", "awaiting_human"} else 1
    elif a.action == "decide":
        decide(root, path, a.reason or "")
        print("已由主力决定放行，理由记进 NIGHT_DECISIONS.md")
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
    s = sub.add_parser("proposal", help="立项单：new / check / review / enqueue-check / close / reviewed / decide / approve-human")
    s.add_argument("action", choices=["new", "check", "review", "enqueue-check", "close", "reviewed", "decide", "approve-human"])
    s.add_argument("target", nargs="?", help="new 时为实验编号，其余为立项单路径")
    s.add_argument("more", nargs="*", help="review 时可以再写几张，合成一批送审")
    s.add_argument("--reason", help="decide 时的理由")
    s.add_argument("--line")
    s.add_argument("--status", choices=sorted(CLOSED))
    s.add_argument("--note")
    s.add_argument("--report", help="reviewed 时的复盘报告路径")
    s.set_defaults(func=_cmd)
