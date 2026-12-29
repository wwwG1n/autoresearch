"""P0-8 经验库（横切规则 D）：LESSONS.md 解析、格式校验、"原条目不改结论"校验、每周整理辅助。"""
from __future__ import annotations

import datetime as _dt
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .common import ARError, find_project_root, load_yaml

LESSONS_FILE = "LESSONS.md"
TYPES = {"✅": "有效经验", "🔧": "有希望，带病因进入下一轮", "❓": "待确认", "❌": "失败教训"}
ENTRY_RE = re.compile(r"^###\s*\[(✅|🔧|❓|❌)\]\s*(L-\d+)\s+(.+?)\s*$")
RULE_RE = re.compile(r"^###\s*(R-\d+)\s+(.+?)\s*$")
BULLET_RE = re.compile(r"^-\s*([^：:]+)[：:]\s*(.*)$")
REQUIRED = ["实验", "改了什么", "结果", "原因", "下次怎么用 / 怎么避开", "证据"]
# 收尾时才要求（以前的条目不强制补）
RECORD = {"目的": "为什么跑，想回答什么问题", "在哪个实验的基础上": "实验编号，第一个写 无", "能证明什么": "结果支持的结论",
          "还不能证明什么": "这个结果说明不了的"}
STOPPED = "停在哪、为什么停"
EXP_RE = re.compile(r"(?<![A-Za-z0-9])E\d+(?![A-Za-z0-9])")   # 不用 \b：汉字也算词字符
LID_RE = re.compile(r"(?<![A-Za-z0-9])L-\d+(?!\d)")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass
class Entry:
    lid: str
    kind: str
    title: str
    fields: dict = field(default_factory=dict)
    merged_into: str | None = None
    line: int = 0

    @property
    def exp_ids(self) -> list[str]:
        return EXP_RE.findall(self.fields.get("实验", ""))

    @property
    def date(self) -> str | None:
        m = DATE_RE.search(self.fields.get("实验", ""))
        return m.group(0) if m else None


@dataclass
class Rule:
    rid: str
    title: str
    fields: dict = field(default_factory=dict)
    line: int = 0


def _strip_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def parse(text: str) -> tuple[list[Entry], list[Rule]]:
    entries, rules, cur = [], [], None
    for i, raw in enumerate(_strip_comments(text).splitlines(), 1):
        line = raw.rstrip()
        m = ENTRY_RE.match(line)
        if m:
            cur = Entry(m.group(2), m.group(1), m.group(3), line=i)
            entries.append(cur)
            continue
        m = RULE_RE.match(line)
        if m:
            cur = Rule(m.group(1), m.group(2), line=i)
            rules.append(cur)
            continue
        if line.startswith("## ") or line.startswith("### "):
            cur = None
            continue
        if cur is None:
            continue
        b = BULLET_RE.match(line.strip())
        if b:
            k, v = b.group(1).strip(), b.group(2).strip()
            if isinstance(cur, Entry) and k.startswith("已并入规律"):
                cur.merged_into = v or k.replace("已并入规律", "").strip()
                continue
            cur.fields[k] = v
        elif line.strip().startswith("- 已并入规律") and isinstance(cur, Entry):
            cur.merged_into = line.strip()[len("- 已并入规律"):].strip()
    return entries, rules


def load(root: Path) -> tuple[list[Entry], list[Rule]]:
    p = root / LESSONS_FILE
    if not p.exists():
        raise ARError(f"{p} 不存在")
    return parse(p.read_text(encoding="utf-8"))


def check_text(text: str) -> list[str]:
    """格式与规则校验，返回问题列表。"""
    entries, rules = parse(text)
    probs = []
    seen = {}
    for e in entries:
        where = f"{e.lid}（第 {e.line} 行）"
        if e.lid in seen:
            probs.append(f"{where}：编号重复")
        seen[e.lid] = e
        for k in REQUIRED:
            if not e.fields.get(k):
                probs.append(f"{where}：缺少「{k}」")
        if not e.exp_ids:
            probs.append(f"{where}：「实验」里没有实验编号（形如 E012）")
        reason = e.fields.get("原因", "")
        if "【已验证" in reason:
            body = reason.split("【已验证", 1)[1]
            if not EXP_RE.search(body):
                probs.append(f"{where}：原因标了已验证，但没写出验证用的实验或消融编号")
        elif "【推测" in reason:
            body = reason.split("【推测", 1)[1].strip("】：: ")
            if len(body) < 4:
                probs.append(f"{where}：原因标了推测，但没写出要验证需要做什么实验")
        elif reason:
            probs.append(f"{where}：原因必须标【已验证…】或【推测…】")
        if e.kind == "🔧" and not e.fields.get("赢在哪 / 输在哪"):
            probs.append(f"{where}：🔧 有希望的条目要写「赢在哪 / 输在哪」")
    for r in rules:
        where = f"{r.rid}（第 {r.line} 行）"
        basis = LID_RE.findall(r.fields.get("依据", ""))
        missing = [x for x in basis if x not in seen]
        if missing:
            probs.append(f"{where}：依据里的 {missing} 不存在")
        exps = {x for lid in basis if lid in seen for x in seen[lid].exp_ids}
        if len(set(basis)) < 2 or len(exps) < 2:
            probs.append(f"{where}：规律至少要引用 2 条来自不同实验的条目")
        if not r.fields.get("适用范围"):
            probs.append(f"{where}：缺少「适用范围」")
        st = r.fields.get("状态", "")
        if not (st.startswith("有效") or st.startswith("冲突")):
            probs.append(f"{where}：状态必须是 有效 或 冲突")
    return probs


def check_history(old_text: str, new_text: str) -> list[str]:
    """原条目不删除、不改结论：标题（一句话结论）、类型、实验、结果不能变；原因可以更新
    （推测→已验证或改正），但改正时必须保留"原先推测是"字样。"""
    old, _ = parse(old_text)
    new, _ = parse(new_text)
    newd = {e.lid: e for e in new}
    probs = []
    for o in old:
        n = newd.get(o.lid)
        if n is None:
            probs.append(f"{o.lid}：原条目被删除（经验库条目不能删）")
            continue
        for label, a, b in [("一句话结论", o.title, n.title), ("实验", o.fields.get("实验"), n.fields.get("实验")),
                            ("结果", o.fields.get("结果"), n.fields.get("结果"))]:
            if a != b:
                probs.append(f"{o.lid}：「{label}」被改动（原条目只能追加，不能改结论）")
        if o.kind != n.kind and not (o.kind == "❓" and n.kind in {"✅", "🔧", "❌"}):
            probs.append(f"{o.lid}：类型从 {o.kind} 改成 {n.kind}（只允许 ❓ 待确认 → ✅/🔧/❌）")
        ro, rn = o.fields.get("原因", ""), n.fields.get("原因", "")
        if ro != rn and "【推测" in ro and "【已验证" not in rn and "原先推测" not in rn:
            probs.append(f"{o.lid}：推测原因被改写，但没有保留\"原先推测是……\"")
    return probs


def committed_text(root: Path) -> str | None:
    r = subprocess.run(["git", "show", f"HEAD:{LESSONS_FILE}"], cwd=root, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return r.stdout if r.returncode == 0 else None


def check(root: Path) -> list[str]:
    text = (root / LESSONS_FILE).read_text(encoding="utf-8")
    probs = check_text(text)
    old = committed_text(root)
    if old is not None:
        probs += check_history(old, text)
    return probs


def record_problems(e: Entry, stopped: bool) -> list[str]:
    """一个实验的记录有没有写全。"""
    want = {**RECORD, **({STOPPED: "失败或中途停掉的必填"} if stopped else {})}
    return [f"{e.lid}：缺少「{k}」（{v}）" for k, v in want.items() if not e.fields.get(k, "").strip(" …。.")]


def add_fields(root: Path, exp_id: str, fields: dict[str, str]) -> bool:
    """往这个实验的条目末尾补几栏；已经有的不动。没有这个实验的条目返回 False。"""
    p = root / LESSONS_FILE
    text = p.read_text(encoding="utf-8")
    lines, hit = text.split("\n"), [e for e in parse(text)[0] if exp_id in e.exp_ids]
    at = {m.group(2): i for i, x in enumerate(lines) if (m := ENTRY_RE.match(x.rstrip()))}
    for e in sorted(hit, key=lambda e: -at[e.lid]):           # 从后往前插，前面的行号不变
        new = [f"- {k}：{re.sub(chr(92) + 's+', ' ', v).strip()}" for k, v in fields.items() if not e.fields.get(k)]
        i = last = at[e.lid]
        while i + 1 < len(lines) and not lines[i + 1].startswith("#"):
            i += 1
            last = i if lines[i].strip() else last
        lines[last + 1:last + 1] = new
    if hit:
        p.write_text("\n".join(lines), encoding="utf-8")
    return bool(hit)


def next_id(root: Path) -> str:
    entries, _ = load(root)
    n = max([int(e.lid[2:]) for e in entries] or [0])
    return f"L-{n + 1:03d}"


def existing_ids(root: Path) -> set[str]:
    return {e.lid for e in load(root)[0]}


def weekly_digest(root: Path, days: int = 7, today: _dt.date | None = None) -> str:
    """生成每周整理的输入：本周新增条目 + 现有规律，供主力整理、broad 审查员审"是否超出证据"。"""
    today = today or _dt.date.today()
    since = today - _dt.timedelta(days=days)
    entries, rules = load(root)
    recent = [e for e in entries if e.date and _dt.date.fromisoformat(e.date) >= since]
    counts = {k: sum(1 for e in recent if e.kind == k) for k in TYPES}
    lines = [f"# 每周整理输入（{since} ~ {today}）", "",
             f"本周新增 {len(recent)} 条：✅ {counts['✅']} / 🔧 {counts['🔧']} / ❓ {counts['❓']} / ❌ {counts['❌']}", "",
             "## 本周条目"]
    for e in recent:
        lines.append(f"- {e.kind} {e.lid} {e.title}（{', '.join(e.exp_ids)}）原因：{e.fields.get('原因', '')}")
    lines += ["", "## 现有规律"] + [f"- {r.rid} {r.title}：依据 {r.fields.get('依据', '')}；状态 {r.fields.get('状态', '')}"
                                    for r in rules]
    lines += ["", "## 整理要求",
              "1. 按主题归类，把反复出现的现象合并成规律，写到 LESSONS.md 的「规律」一节；",
              "2. 每条规律至少引用 2 条来自不同实验的条目；只有 1 次观察的不升级；",
              "3. 与已有规律矛盾时两条都保留，状态写「冲突」，等人看；",
              "4. 原条目不删不改结论，只在下面加「- 已并入规律 R-x」；",
              "5. 写「本周小结」：有效/失败/待确认各几条，各方案线进展。"]
    return "\n".join(lines) + "\n"


# ---------------- CLI ----------------
def _cmd_lessons(a):
    root = find_project_root()
    if a.action == "check":
        probs = check(root)
        if probs:
            print(f"[不通过] LESSONS.md 有 {len(probs)} 个问题：")
            for p in probs:
                print("  -", p)
            return 1
        print("[通过] LESSONS.md 格式和历史检查通过")
    elif a.action == "next-id":
        print(next_id(root))
    elif a.action == "weekly":
        out = root / "reviews" / "weekly" / f"digest_{_dt.date.today()}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(weekly_digest(root), encoding="utf-8")
        print(f"已生成每周整理输入：{out}")
        from .project import reviewers_for
        pf = out.with_name(f"prompt_{_dt.date.today()}.md")
        pf.write_text("请审查 LESSONS.md 的「规律」一节和「本周小结」。对每条规律，逐条打开它「依据」里引用的条目，检查：\n"
                      "1. 规律说的范围有没有超出这些条目实际测过的范围（数据集、模型、设置）；\n"
                      "2. 依据是否来自至少 2 个不同实验；把【推测】当成【已验证】用的要指出；\n"
                      "3. 和已有规律矛盾的，是否两条都保留并标了「冲突」；\n"
                      "4. 小结里的条数是否和条目一致。\n有超出证据的规律就判 REVISE。\n", encoding="utf-8")
        who = [r["name"] for r in reviewers_for(load_yaml(root / "config" / "roles.yaml"), "broad")]
        print("整理完 LESSONS.md 后依次运行：\n  ar lessons check")
        for w in who:
            print(f"  ar review run --reviewer {w} --gate weekly --prompt-file {pf.relative_to(root).as_posix()}")


def register(sub):
    s = sub.add_parser("lessons", help="经验库：check / next-id / weekly")
    s.add_argument("action", choices=["check", "next-id", "weekly"])
    s.set_defaults(func=_cmd_lessons)
