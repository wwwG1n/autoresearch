"""接手做到一半的项目：先体检，再不覆盖地接入，最后把旧实验登记进来接着做。

- ar adopt scan [文件夹]                       体检，只看不改
- ar adopt init <文件夹> --name X --code A B --eval C   接入：旧文件都留着，大文件不进 git；代码不搬动
- ar adopt template                            生成盘点表 adopt/history.yaml，由主力填
- ar adopt import                              核对盘点表，写进 LESSONS.md、leaderboard.md、CLAIMS.yaml
- ar adopt code --code A --eval C              接入后补充代码、评测的位置
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import lessons, project
from .common import ARError, STATE_FILE, TEMPLATE_DIR, find_project_root, load_yaml, now_iso, rel_in_root, save_yaml

HISTORY = "adopt/history.yaml"
BIG_FILE, BIG_DIR, MANY_FILES = 20 << 20, 100 << 20, 1000
CODE_EXT = {".py", ".sh", ".ipynb", ".yaml", ".yml", ".toml", ".cfg", ".c", ".cc", ".cpp", ".cu", ".h", ".hpp", ".m", ".r", ".jl"}
RESULT_RE = re.compile(r"result|metric|score|eval|log|leaderboard|实验|结果|记录|日志", re.I)
RESULT_EXT = {".json", ".jsonl", ".csv", ".tsv", ".txt", ".log", ".md", ".xlsx", ".yaml", ".yml"}
SECRET_RE = re.compile(r"^(\.env(\..+)?|.+\.(pem|key|p12|pfx)|id_(rsa|ed25519|ecdsa|dsa).*|.*credentials?.*\.json|\.netrc)$", re.I)
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode", ".pytest_cache"}
BOOK_DIRS = {"runs", "queue", "reviews", "proposals", "checks", "night_reports", "handoff", "adopt", ".git", ".claude", ".codex", ".agents"}
STATUS = {"verified": "已验证", "recorded": "只有记录", "unfinished": "没做完"}
CONTEXT = {"mainline": "主线", "goal": "目标", "best": "目前最好的版本", "done": "做过了什么", "doing": "正在做什么", "next": "下一步做什么"}


# ---------------- 体检 ----------------
def scan(path: Path) -> dict:
    """只读。大文件夹按"最上层、里面没有代码"来归并，避免列出几万条。"""
    if not path.is_dir():
        raise ARError(f"没有这个文件夹：{path}")
    path = path.resolve()
    tot: dict = {}                                            # 目录 -> [文件数, 字节, 代码文件数]
    big, secrets, results, nested, links = [], [], [], [], []
    for cur, dirs, files in os.walk(path):
        d = Path(cur)
        rel = d.relative_to(path).as_posix()
        if rel != "." and (d / ".git").exists():
            nested.append(rel)
        for x in list(dirs):
            if (d / x).is_symlink():
                links.append((d / x).relative_to(path).as_posix())
                dirs.remove(x)
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        n = size = code = 0
        for f in files:
            p = d / f
            r = p.relative_to(path).as_posix()
            if p.is_symlink():
                links.append(r)
                continue
            try:
                s = p.stat().st_size
            except OSError:
                continue
            n, size = n + 1, size + s
            code += p.suffix.lower() in CODE_EXT
            if s >= BIG_FILE:
                big.append((r, s))
            if SECRET_RE.match(f):
                secrets.append(r)
            elif p.suffix.lower() in RESULT_EXT and RESULT_RE.search(r):
                results.append(r)
        while True:                                           # 往上累加到每一层
            k = d.relative_to(path).as_posix()
            t = tot.setdefault(k, [0, 0, 0])
            t[0], t[1], t[2] = t[0] + n, t[1] + size, t[2] + code
            if d == path:
                break
            d = d.parent
    heavy = []
    for k in sorted(tot, key=lambda k: (k.count("/"), k)):
        n, size, code = tot[k]
        if k != "." and not code and (size >= BIG_DIR or n >= MANY_FILES) and not any(k.startswith(h + "/") for h, *_ in heavy):
            heavy.append((k, n, size))
    big = [(r, s) for r, s in big if not any(r.startswith(h + "/") for h, *_ in heavy)]
    code = {k: v[2] for k, v in sorted(tot.items()) if "/" not in k and k != "." and v[2]}
    top = sorted(p.name for p in path.iterdir() if p.is_file() and p.suffix.lower() in CODE_EXT)
    rules = [r for r in ("CLAUDE.md", "AGENTS.md", ".claude/settings.json", ".codex/hooks.json", ".agents/hooks.json",
                         "PLAN.md", "LESSONS.md", "leaderboard.md") if (path / r).exists()]
    return {"path": path, "code": code, "top_code": top, "results": results, "big": big, "heavy": heavy, "secrets": secrets,
            "nested": nested, "links": links, "rules": rules, "git": (path / ".git").is_dir(), "problems": blockers(path)}


def blockers(path: Path) -> list[str]:
    """接入前必须先解决的问题。全部查完才动手，不会改到一半停下。"""
    out = []
    if (path / STATE_FILE).exists():
        out.append(f"已经接入过了（有 {STATE_FILE}），直接 /ar-status 看进度")
    if (path / ".git").exists() and not (path / ".git").is_dir():
        out.append("这是 git worktree 或子仓库，框架要求独立仓库")
    if (path / ".git").is_dir() and project._git(path, "ls-files", "-u", check=False).stdout.strip():
        out.append("git 里有没解决的合并冲突，先处理好")
    if not (path / ".git").exists() and project._git(path, "rev-parse", "--show-toplevel", check=False).returncode == 0:
        out.append("这个文件夹在另一个 git 仓库里面。请直接接入那个仓库的最上层，或把它单独挪出来")
    out += [f"{f} 和框架的文件重名但格式不同，请先改名" for f in ("CLAIMS.yaml", "LOCKS.yaml") if (path / f).exists()]
    out += [f"{d} 是文件，框架要用同名文件夹，请先改名" for d in project.PROJECT_DIRS if (path / d).is_file()]
    return out + project.merge_problems(path)


def _mb(n: int) -> str:
    return f"{n / (1 << 30):.1f} GB" if n >= 1 << 30 else f"{n / (1 << 20):.0f} MB"


def show_scan(r: dict) -> list[str]:
    def some(xs, n=15):
        return "、".join(xs[:n]) + (f" 等 {len(xs)} 个" if len(xs) > n else "") if xs else "没有"
    L = [f"体检 {r['path']}（只看，没有改动任何文件）",
         "代码文件夹：" + some([f"{k}（{v} 个）" for k, v in r["code"].items()]),
         "最上层的代码文件：" + some(r["top_code"]),
         "像是结果或记录的文件：" + some(r["results"], 30),
         "大文件夹（不进 git）：" + some([f"{k}（{n} 个文件，{_mb(s)}）" for k, n, s in r["heavy"]]),
         "单个大文件（不进 git）：" + some([f"{k}（{_mb(s)}）" for k, s in r["big"]]),
         "像是密钥的文件（不进 git）：" + some(r["secrets"]),
         "已有的规则和同名文件（保留，框架内容并进去）：" + some(r["rules"]),
         "git：" + ("已有仓库，接入前会先把现状提交一次" if r["git"] else "还没有，接入时新建")]
    if r["nested"]:
        L.append("里面套着别的 git 仓库（框架管不到里面的改动）：" + some(r["nested"]))
    if r["links"]:
        L.append("链接（代码文件夹里不能有）：" + some(r["links"]))
    return L + [f"[要先解决] {p}" for p in r["problems"]]


# ---------------- 接入 ----------------
def _ignore_line(rel: str, is_dir: bool) -> str:
    return "/" + re.sub(r"([\\*?\[\]!# ])", r"\\\1", rel) + ("/" if is_dir else "")


def _clean_paths(root: Path, items: list[str]) -> list[str]:
    out = []
    for x in items:
        rel = rel_in_root(root, x, what="代码位置")
        if rel == "." or rel.split("/")[0] in BOOK_DIRS:
            raise ARError(f"{x} 不能整个当代码。代码散在最上层时，逐个写文件名（例如 --code train.py models）")
        if not (root / rel).exists():
            raise ARError(f"没有 {x}")
        hit = [p.relative_to(root).as_posix() for p in (root / rel).rglob("*") if p.name == ".git" or p.is_symlink()] \
            if (root / rel).is_dir() else []
        if hit or (root / rel).is_symlink():
            raise ARError(f"{x} 里有链接或另一个 git 仓库（{'、'.join(hit[:3]) or x}），框架看不到它们的改动，也传不到服务器。"
                          "请用户决定：换成真实文件，或把里面的 .git 挪走")
        out.append(rel)
    return out


def set_code(root: Path, code: list[str], evals: list[str]) -> dict:
    """登记代码、评测在哪。跑前审查、上传服务器、评测改动记录都按这里来。"""
    code, evals = _clean_paths(root, code), _clean_paths(root, evals)

    def f(st):
        c = list(dict.fromkeys((st.get("code_paths") or []) + code + evals))
        st["code_paths"] = [x for x in c if not any(x != y and x.startswith(y + "/") for y in c)]
        st["eval_paths"] = list(dict.fromkeys((st.get("eval_paths") or []) + evals))
    return project.update_state(f, root)


def ignored_code(root: Path) -> list[str]:
    """代码位置里被 .gitignore 挡住的代码文件：不会被审查，也传不到服务器。"""
    from .gate import code_paths
    out = project._git(root, "-c", "core.quotepath=false", "ls-files", "-o", "-i", "--exclude-standard", "--", *code_paths(root)).stdout
    return [x for x in out.splitlines() if Path(x).suffix.lower() in CODE_EXT and "__pycache__" not in x]


def adopt(path: Path, name: str, code: list[str], evals: list[str]) -> tuple[Path, list[str]]:
    r = scan(path)
    root = r["path"]
    if r["problems"]:
        raise ARError("先解决这些问题再接入：\n  - " + "\n  - ".join(r["problems"]))
    _clean_paths(root, code + evals)
    # ① 先把不该进 git 的写进 .gitignore，再把现状原样提交一次（以后随时能退回）
    tpl = [x for x in (TEMPLATE_DIR / ".gitignore").read_text(encoding="utf-8").splitlines() if x != "data/"]   # 有的项目 data/ 里是代码
    extra = [_ignore_line(k, True) for k, *_ in r["heavy"]] + [_ignore_line(k, False) for k, _ in r["big"]] + \
        [_ignore_line(k, False) for k in r["secrets"]] + [_ignore_line(k, True) for k in r["nested"]]
    project.append_lines(root / ".gitignore", tpl + (["# 接手时发现的大文件、密钥、内嵌仓库"] + extra if extra else []))
    project.ensure_git(root)
    project.git_checkpoint(root, "接手前的样子（含当时没提交的改动）")
    base = project._git(root, "rev-parse", "HEAD").stdout.strip()
    # ② 接入
    project.init_project(root, name)
    project.update_state(lambda st: st.__setitem__("adopted", {"time": now_iso(), "base_commit": base, "exps": {}, "running": []}), root)
    set_code(root, code, evals)
    template(root)
    project.git_checkpoint(root, "接手：登记代码位置")
    warns = [f"代码文件被 .gitignore 挡住了，不会被审查也传不到服务器：{x}" for x in ignored_code(root)[:20]]
    if r["secrets"]:
        tracked = project._git(root, "-c", "core.quotepath=false", "ls-files", "--", *r["secrets"]).stdout.splitlines()
        warns += [f"像是密钥的文件以前就进了 git，.gitignore 对它不起作用，请用户自己处理：{x}" for x in tracked]
    return root, warns


# ---------------- 旧实验 ----------------
TEMPLATE = '''# 接手盘点表。主力根据用户给的上下文、项目文件、实验记录来填；数字从文件里抄，不估、不补。
# 填完讲给用户听，确认后运行 ar adopt import
context:
  mainline: ""        # 主线（先写你的理解）
  goal: ""            # 目标
  best: ""            # 目前最好的版本，分数多少，代码和配置在哪
  done: ""            # 做过了什么
  doing: ""           # 正在做什么
  next: ""            # 下一步做什么
confirmed_by_user: "" # 用户确认或纠正的原话。不能替他写
baseline: {metric: null, value: null}
experiments: []
# - id: E001                  # 旧实验从 E001 起编号，新实验接着往后编
#   old_name: "exp_lr3e4"     # 原来叫什么
#   line: A                   # 方案线
#   date: 2026-12-01
#   status: verified          # verified 有结果文件且数字对得上 | recorded 只有记录 | unfinished 没做完
#   verdict: "✅"             # ✅ 有效 | 🔧 有希望 | ❓ 待确认 | ❌ 没用。没做完的只能是 ❓
#   title: "一句话结论"
#   what: "改了什么"
#   result: "acc 从 71.2 到 72.9"
#   weak_point: ""            # 🔧 必填：赢在哪 / 输在哪
#   reason: "……【推测：需要做 ×× 验证】"   # 或 ……【已验证：E003】
#   next: "下次怎么用 / 怎么避开"
#   evidence: ["results/exp1.txt"]          # verified 必填，项目里的文件
#   check: {file: "results/exp1.txt", text: "72.9"}   # verified 必填：这段文字必须真的在文件里
#   source: ""                # recorded、unfinished 必填：谁说的，或写在哪
running: []
# - {id: E009, server: gpu-a, what: "在跑什么", where: "日志或输出路径"}   # 不停、不接管；跑完后把它补进 experiments 再 import
claims: []
# - {id: C1, text: "结论", status: planned, evidence: [E001]}   # planned | supported | refuted
'''


def template(root: Path) -> Path:
    p = root / HISTORY
    if not p.exists():
        p.parent.mkdir(exist_ok=True)
        p.write_text(TEMPLATE, encoding="utf-8")
    return p


def _s(x) -> str:
    return re.sub(r"\s+", " ", str(x if x is not None else "")).strip()


def _check_exp(root: Path, e: dict) -> list[str]:
    eid, st = _s(e.get("id")), e.get("status")
    probs = [f"缺 {k}" for k in ("line", "date", "title", "what", "result", "reason", "next") if not _s(e.get(k))]
    if not re.fullmatch(r"E\d+", eid):
        probs.append("id 写成 E001 这样")
    if st not in STATUS:
        return probs + ["status 写 " + " / ".join(f"{k}（{v}）" for k, v in STATUS.items())]
    if e.get("verdict") not in lessons.TYPES:
        probs.append("verdict 写 " + " / ".join(lessons.TYPES))
    if e.get("verdict") == "🔧" and not _s(e.get("weak_point")):
        probs.append("🔧 要写 weak_point")
    if st == "unfinished" and e.get("verdict") != "❓":
        probs.append("没做完的 verdict 只能写 ❓")
    if st != "verified":
        return probs + ([] if _s(e.get("source")) else ["要写 source：谁说的，或写在哪"])
    ev, ck = e.get("evidence") or [], e.get("check") or {}
    for x in ev:
        p = root / rel_in_root(root, str(x), what="证据")
        if not p.exists() or p.is_file() and not p.stat().st_size:
            probs.append(f"证据 {x} 不存在或是空的")
    if not ev or not _s(ck.get("file")) or not _s(ck.get("text")):
        return probs + ["verified 要写 evidence 和 check（哪个文件里的哪个数字）；找不到就改成 recorded"]
    p = root / rel_in_root(root, str(ck["file"]), what="证据")
    text = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    if not re.search(rf"(?<![\d.]){re.escape(str(ck['text']))}(?!\d)", text):
        probs.append(f"{ck['file']} 里找不到「{ck['text']}」：数字对不上，去核对，或改成 recorded")
    return probs


def _entry(lid: str, e: dict) -> str:
    tag = {"verified": "", "recorded": "，只有记录，没找到原始结果", "unfinished": "，没做完"}[e["status"]]
    ev = "，".join(map(str, e.get("evidence") or [])) or f"没有原始结果文件，来源：{_s(e.get('source'))}"
    rows = [f"### [{e['verdict']}] {lid}  {_s(e['title'])}",
            f"- 实验：{e['id']}，{_s(e['date'])}，方案线 {_s(e['line'])}（接手前的旧实验{tag}）" +
            (f"，原名 {_s(e['old_name'])}" if _s(e.get("old_name")) else ""),
            f"- 改了什么：{_s(e['what'])}", f"- 结果：{_s(e['result'])}", f"- 原因：{_s(e['reason'])}"]
    if _s(e.get("weak_point")):
        rows.append(f"- 赢在哪 / 输在哪：{_s(e['weak_point'])}")
    return "\n".join(rows + [f"- 下次怎么用 / 怎么避开：{_s(e['next'])}", f"- 证据：{ev}"]) + "\n"


def import_history(root: Path) -> dict:
    """先全部核对，一条不对就一条都不写。登记过的跳过，所以跑完的旧任务补进来再运行一次即可。"""
    h = load_yaml(root / HISTORY, default=None)
    if not isinstance(h, dict):
        raise ARError(f"没有盘点表 {HISTORY}，先运行 ar adopt template")
    st = project.load_state(root)
    ad = st.get("adopted") or {"time": now_iso(), "base_commit": None, "exps": {}, "running": []}
    exps, running, claims = h.get("experiments") or [], h.get("running") or [], h.get("claims") or []
    probs = [f"context.{k}（{v}）没写" for k, v in CONTEXT.items() if not _s((h.get("context") or {}).get(k))]
    if not _s(h.get("confirmed_by_user")):
        probs.append("confirmed_by_user 没写：先把你的理解讲给用户听，再填他的原话")
    ids = [_s(e.get("id")) for e in exps]
    probs += [f"{x} 重复" for x in sorted({x for x in ids if ids.count(x) > 1})]
    new = [e for e in exps if _s(e.get("id")) not in ad["exps"]]
    for e in new:
        probs += [f"{_s(e.get('id')) or '（没编号）'}：{x}" for x in _check_exp(root, e)]
        if (root / "proposals" / f"{_s(e.get('id'))}.md").exists():
            probs.append(f"{e['id']} 已经是新实验的立项单，换个编号")
    for r in running:
        if not re.fullmatch(r"E\d+", _s(r.get("id"))) or not _s(r.get("where")) or not _s(r.get("what")):
            probs.append(f"running 里每条要写 id、what、where：{r}")
    known = set(ids) | {_s(r.get("id")) for r in running}
    for c in claims:
        if not re.fullmatch(r"C\d+", _s(c.get("id"))) or not _s(c.get("text")) or c.get("status") not in {"planned", "supported", "refuted"}:
            probs.append(f"claims 写法不对：{c}")
        elif c["status"] != "planned" and not c.get("evidence") or set(c.get("evidence") or []) - known:
            probs.append(f"{c['id']}：evidence 要写盘点表里的实验编号")
    if probs:
        raise ARError("盘点表还有问题，一条都没登记：\n  - " + "\n  - ".join(probs))

    lp = root / lessons.LESSONS_FILE
    text, n = lp.read_text(encoding="utf-8"), int(lessons.next_id(root)[2:])
    head = next((x for x in ("\n## 条目\n",) if x in text), None)
    block = "\n".join(_entry(f"L-{n + i:03d}", e) for i, e in enumerate(new))
    if block:
        cut = text.index(head) + len(head) if head else len(text)
        text = text[:cut].rstrip("\n") + "\n\n" + block + ("\n" + text[cut:].lstrip("\n") if text[cut:].strip() else "")
        bad = lessons.check_text(text)
        if bad:
            raise ARError("盘点表还有问题，一条都没登记：\n  - " + "\n  - ".join(bad))
        lp.write_text(text, encoding="utf-8")
        with open(root / "leaderboard.md", encoding="utf-8") as f:
            b = f.read().rstrip("\n").split("\n")
        cell = lambda x: _s(x).replace("|", "／")
        rows = [f"| {e['id']} | 旧：{cell(e.get('old_name') or '-')} | {cell(e['result'])} | - | {STATUS[e['status']]} | {cell(e['title'])} |" for e in new]
        at = next((i for i, x in enumerate(b) if x.startswith("|---")), len(b) - 1) + 1
        (root / "leaderboard.md").write_text("\n".join(b[:at] + rows + b[at:]) + "\n", encoding="utf-8")
    all_exps = {**ad["exps"], **{e["id"]: e["status"] for e in new}}
    if claims:
        cy = load_yaml(root / "CLAIMS.yaml", default={}) or {}
        have = {c["id"]: c for c in cy.get("claims") or []}
        for c in claims:
            weak = [x for x in c.get("evidence") or [] if all_exps.get(x) != "verified"]
            have.setdefault(c["id"], {"id": c["id"], "text": _s(c["text"]), "status": c["status"], "evidence": c.get("evidence") or [],
                                      "updated": now_iso()[:10], **({"note": f"{'、'.join(weak)} 没有原始结果"} if weak else {})})
        save_yaml(root / "CLAIMS.yaml", {"claims": list(have.values())},
                  header="# 结论账本。status: planned | supported | refuted | blocked | forbidden")
    left = [r for r in running if r["id"] not in all_exps]

    def f(s):
        s["adopted"] = {**ad, "exps": all_exps, "running": left}
        bl = h.get("baseline") or {}
        if bl.get("value") is not None and s["baseline"].get("value") is None:
            s["baseline"].update(metric=bl.get("metric"), value=bl["value"])
    project.update_state(f, root)
    return {"new": new, "running": left, "claims": len(claims)}


# ---------------- 给其他模块用 ----------------
def old_exps(root: Path) -> dict:
    return ((load_yaml(root / STATE_FILE, default={}) or {}).get("adopted") or {}).get("exps") or {}


def next_exp(root: Path) -> str:
    st = (load_yaml(root / STATE_FILE, default={}) or {}).get("adopted") or {}
    used = [*(st.get("exps") or {}), *(r["id"] for r in st.get("running") or []), *(p.stem for p in (root / "proposals").glob("E*.md"))]
    return f"E{max([int(m.group(1)) for x in used if (m := re.match(r'E(\d+)', x))] or [0]) + 1:03d}"


def id_taken(root: Path, exp_ids) -> list[str]:
    st = (load_yaml(root / STATE_FILE, default={}) or {}).get("adopted") or {}
    used = set(st.get("exps") or {}) | {r["id"] for r in st.get("running") or []}
    hit = [x for x in exp_ids or [] if x in used]
    return [f"{'、'.join(hit)} 是接手前旧实验的编号，新实验从 {next_exp(root)} 开始编"] if hit else []


def review_hint(root: Path) -> str:
    """审新实验时提醒：别重做旧的；只有记录的旧结果不能当铁证。"""
    ex = old_exps(root)
    if not ex:
        return ""
    weak = sorted(k for k, v in ex.items() if v != "verified")
    return (f"- 这是接手的项目，接手前做过的实验记在 LESSONS.md 和 {HISTORY}。和它们重复的判 REVISE。\n" +
            (f"- {'、'.join(weak)} 没有原始结果或没做完。设计如果靠它们下关键判断，要指出来。\n" if weak else ""))


def reminders(root: Path) -> list[str]:
    st = (load_yaml(root / STATE_FILE, default={}) or {}).get("adopted") or {}
    return [f"{r['id']} {_s(r['what'])}（{_s(r.get('server')) or '未写服务器'}，{_s(r['where'])}）：不停、不接管；跑完把结果补进 {HISTORY} 再运行 ar adopt import"
            for r in st.get("running") or []]


# ---------------- CLI ----------------
def _cmd(a):
    if a.action == "scan":
        r = scan(Path(a.path or "."))
        print("\n".join(show_scan(r)))
        guide = (TEMPLATE_DIR / ".claude" / "commands" / "ar-adopt.md").as_posix()
        print(f"\n接下来怎么做：读 {guide}，按步骤来")
        return 1 if r["problems"] else 0
    if a.action == "init":
        if not a.path or not a.name:
            raise ARError("要写文件夹和 --name")
        if not a.code:
            raise ARError("要写 --code：代码在哪（文件夹或文件，可以写多个）。不会搬动它们")
        root, warns = adopt(Path(a.path), a.name, a.code, a.eval)
        print(f"已接入：{root}\n旧文件都在原处；接手前的样子已经单独提交，随时能退回")
        for w in warns:
            print("[注意]", w)
        return
    root = find_project_root()
    if a.action == "code":
        st = set_code(root, a.code, a.eval)
        print("代码：", "、".join(st["code_paths"]) or "只有框架默认的文件夹", "\n评测：", "、".join(st["eval_paths"]) or "eval")
        for x in ignored_code(root)[:20]:
            print("[注意] 被 .gitignore 挡住了，不会被审查也传不到服务器：", x)
    elif a.action == "template":
        print(f"盘点表：{template(root).relative_to(root).as_posix()}")
    else:
        r = import_history(root)
        for e in r["new"]:
            print(f"  已登记 {e['id']}（{STATUS[e['status']]}）{_s(e['title'])}")
        print(f"共登记 {len(r['new'])} 个旧实验，{r['claims']} 条结论，还在跑 {len(r['running'])} 个。新实验从 {next_exp(root)} 开始编号")


def register(sub):
    s = sub.add_parser("adopt", help="接手做到一半的项目：scan / init / template / import / code")
    s.add_argument("action", choices=["scan", "init", "template", "import", "code"])
    s.add_argument("path", nargs="?")
    s.add_argument("--name")
    s.add_argument("--code", nargs="+", default=[], help="代码在哪，不搬动")
    s.add_argument("--eval", nargs="+", default=[], help="评测代码、数据划分在哪；改了会记录")
    s.set_defaults(func=_cmd)
