"""P0-6 本地侧：全天巡查、睡前对齐、睡眠模式切换、早报、磁盘清理（设计 2.5 节、横切规则 C/E）。

平时由后台的 ar watch 盯（不花额度），有事才叫醒主力；全面检查时运行 ar patrol：
脚本负责收集事实、判断命中了哪条规则、给出该走的处理路径；修 bug、补队列、做决定由主力完成。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path

from . import locks, remote
from .common import ARError, append_text, find_project_root, load_yaml, now_iso

ASK_SECTIONS = ["主线和目标", "什么不能改", "能用哪些卡"]      # 先写自己的理解，再由人确认；缺一项都不能开
BRIEF_SECTIONS = ASK_SECTIONS + ["今晚的队列", "早上你能拿到什么", "夜里的预案", "我不确定的地方"]
UTIL_LOW, OVERTIME = 50.0, 1.5
MIN_AHEAD_H = 4.0        # 睡眠模式下队列至少备够这么多小时
FILL = ("马上补：和协作 agent 商量一批（3～5 个）不同的机制改进，立项后一次送审、同时跑。"
        "不拿消融、敏感性分析、多种子这类低价值实验填卡")
FILL_FIRST = ("主线还没有第一个真实结果：只排主线马上要用的实验（方法本身、同一设置下的一次基线），排不满就让卡空着，"
              "把精力放在尽快跑通主线。拿到第一个结果后再商量一批改进")
NIGHT_LOG = "night_reports/patrol.jsonl"
PATROL_STATE = "queue/.patrol_state"
ADVICE = {
    "oom": "减小单卡 batch 并开梯度累积，保持总 batch 不变后重新入队；或改准立项单的 vram_gb",
    "nan": "坏任务已停，马上换下一个。主力和协作 agent 各自独立查原因，再对齐；结论写进 LESSONS.md",
    "disk_full": "后台运行 ar disk auto <服务器>（自己清、自己搬，不用问用户），再重新入队",
    "gpu_error": "把这张卡从 config/servers.yaml 的 gpus 里去掉并重新 deploy，写进早报，不反复尝试",
    "env": "环境问题：修好依赖后重新入队",
    "code_mismatch": "远端代码快照和审查过的不一致：查清是谁改的，重新上传，不要直接改远端文件",
    "too_many_retries": "多次意外退出：看 runs/<run_id>/ 日志和系统日志定位原因，修不了就换下一个任务",
    "error": "看日志定位 bug；修完代码要重新过跑前审查才能入队",
}


# ---------------- 磁盘门槛 ----------------
DISK_PCT, DISK_GB = 10.0, 100.0


def disk_floor_gb(s: dict, disk: dict) -> float | None:
    """和远端看门狗同一规则：门槛 = min(总容量×disk_min_free_pct, disk_min_free_gb)。
    旧版看门狗不报总容量，就用剩余 GB 和剩余百分比反推；都没有时返回 None。"""
    d = disk or {}
    total = d.get("total_gb")
    if total is None and d.get("free_gb") is not None and d.get("free_pct"):
        total = d["free_gb"] * 100.0 / d["free_pct"]
    if total is None:
        return None
    pct = float(s.get("disk_min_free_pct") if s.get("disk_min_free_pct") is not None else DISK_PCT)
    gb = float(s.get("disk_min_free_gb") if s.get("disk_min_free_gb") is not None else DISK_GB)
    return round(min(total * pct / 100.0, gb), 1)


def disk_low(s: dict, disk: dict) -> str | None:
    d = disk or {}
    floor = disk_floor_gb(s, d)
    if floor is not None and d.get("free_gb") is not None and d["free_gb"] < floor:
        return f"磁盘剩余 {d['free_gb']} GB（{d.get('free_pct')}%），低于门槛 {floor} GB"
    return None


DISK_HEAD = "磁盘（ar 自动生成）"
DISK_RULE = "先自己运行 ar disk auto <服务器>（清白名单，不够再把已结束实验的存档搬到同机别的盘），实验照跑；它说仍不够，才不放新任务并写进早报。不许盘一紧就停实验"
AUTO_FILE = "queue/.disk_auto"      # 每台服务器上次自动清理和搬运的结果
AUTO_TTL = 12 * 3600
DISK_OK, DISK_TIGHT, DISK_SHORT, DISK_UNKNOWN = "够", "紧张", "不够", "说不准"


def job_disk_gb(root: Path, j: dict) -> float | None:
    """任务的 disk_gb：任务里有就用；旧任务没有，就去读它的立项单。"""
    if j.get("disk_gb") is not None:
        return float(j["disk_gb"])
    from . import proposal
    try:
        v = proposal.load(root / "proposals" / j["proposal"])[0].get("disk_gb")
        return float(v) if v is not None else None
    except (OSError, KeyError, ValueError, TypeError, ARError):
        return None


def disk_verdict(s: dict, disk: dict, need_gb: float, unknown: int) -> tuple[str, str]:
    """今晚磁盘够不够。need_gb 是排队+运行中任务的 disk_gb 合计（运行中的按全量算，偏保守）。"""
    free = (disk or {}).get("free_gb")
    floor = disk_floor_gb(s, disk)
    if free is None or floor is None:
        return DISK_UNKNOWN, "看门狗没报磁盘剩余"
    after = round(free - need_gb, 1)
    why = f"剩 {free} GB（{disk.get('free_pct')}%），今晚任务约需 {round(need_gb, 1)} GB，跑完约剩 {after} GB，门槛 {floor} GB"
    if need_gb > free:
        return DISK_SHORT, why + "：连今晚的任务都装不下"
    if free < floor:
        return DISK_SHORT, why + "：现在就低于门槛，看门狗不会启动任何新任务"
    if after < floor:
        return DISK_TIGHT, why + "：跑完会低于门槛，看门狗到时会停止启动新任务"
    if unknown:
        return DISK_UNKNOWN, why + f"；另有 {unknown} 个任务没填 disk_gb，没算进去"
    return DISK_OK, why


def _need_gb(root: Path, st: dict, local: dict) -> tuple[float, list]:
    """排队和运行中的任务还要写多少 GB，以及没填 disk_gb 的任务。"""
    need, unknown = 0.0, []
    for i in [j.get("job_id") for j in st.get("running") or []] + list(st.get("pending") or []):
        gb = job_disk_gb(root, local[i]) if i in local else None
        if gb is None:
            unknown.append(i)
        else:
            need += gb
    return need, unknown


def disk_section(root: Path) -> str:
    """逐台服务器算今晚的磁盘账，返回「磁盘」一节的正文（要联网）。"""
    local = {j["job_id"]: j for j in remote.local_jobs(root)}
    L, worst = [], []
    for s in remote.servers(root):
        try:
            st = remote.status(root, s)
        except Exception as e:                                  # 连不上也要写明，不能当成「够」
            L.append(f"- {s['name']}：结论：{DISK_UNKNOWN}（连不上：{str(e).strip()[:150]}）")
            worst.append(DISK_UNKNOWN)
            continue
        need, unknown = _need_gb(root, st, local)
        level, why = disk_verdict(s, st.get("disk") or {}, need, len(unknown))
        L.append(f"- {s['name']}：结论：{level}（{why}）")
        rec = _auto_done(root, s["name"])
        if level in (DISK_TIGHT, DISK_SHORT):
            L.append(f"  - 已自动处理过：{rec['text']}" if rec else f"  - 还没处理：先运行 ar disk auto {s['name']}，再重新运行 ar sleep brief")
        if unknown:
            L.append(f"  - 没填 disk_gb 的任务：{', '.join(unknown[:10])}{' 等' if len(unknown) > 10 else ''}")
        worst.append(level)
    if not L:
        return "- config/servers.yaml 里没有启用的服务器\n\n总结论：" + DISK_OK + "\n"
    order = [DISK_OK, DISK_UNKNOWN, DISK_TIGHT, DISK_SHORT]
    total = max(worst, key=order.index)
    return "\n".join(L) + f"\n\n夜里盘变紧时：{DISK_RULE}\n\n总结论：{total}" + (
        "" if total == DISK_OK else "（先自己处理：运行 ar disk auto；处理完仍不是「够」，再问人怎么办，人回答后才能 ar sleep enter）") + "\n"


def put_disk_section(p: Path, body: str) -> None:
    """把「磁盘」一节换成最新的（每次 ar sleep brief 都重算），放在「人类的纠正」前面。"""
    t = re.sub(rf"^## {re.escape(DISK_HEAD)}\s*\n.*?(?=^## |\Z)", "", p.read_text(encoding="utf-8"), flags=re.M | re.S)
    sec = f"## {DISK_HEAD}\n\n{body.rstrip()}\n\n"
    t = t.replace("## 人类的纠正", sec + "## 人类的纠正", 1) if "## 人类的纠正" in t else t.rstrip() + "\n\n" + sec
    p.write_text(t, encoding="utf-8")


# ---------------- 巡查 ----------------
def hours_until(wake: str | None, now: _dt.datetime | None = None) -> float | None:
    if not wake:
        return None
    now = now or _dt.datetime.now().astimezone()
    return max(0.0, (_dt.datetime.fromisoformat(wake) - now).total_seconds() / 3600)


def analyse(st: dict, *, seen_failed: set, sleep_hours: float | None, server: dict | None = None, first: bool = False) -> list[dict]:
    """根据看门狗状态给出命中的问题。纯函数，便于测试。first：主线还没有第一个真实结果。"""
    out, fill = [], FILL_FIRST if first else FILL

    def hit(kind, text, advice):
        out.append({"kind": kind, "text": text, "advice": advice})

    if not st.get("alive"):
        hit("watchdog_dead", "看门狗没在跑", "巡查会自动重启它")
    elif st.get("age_sec") is None or st["age_sec"] > 600:
        hit("watchdog_stale", f"看门狗 {st.get('age_sec')} 秒没更新状态", "看远端 .wd/watchdog.log 和 events.jsonl")
    # 失败任务来自队列文件，和显卡查询无关：先报，免得显卡出错的那一轮把它们吞掉
    for j in st.get("failed") or []:
        if j["job_id"] not in seen_failed and j.get("result") not in {"stopped", "cancelled"}:
            hit("failed", f"{j['job_id']} 失败（{j.get('result')}）：{(j.get('detail') or '').strip()[-200:]}",
                ADVICE.get(j.get("result"), ADVICE["error"]))
    if st.get("error"):
        hit("gpu_query", st["error"], "显卡查不到：多半是驱动问题，写进早报；看门狗在此期间不会启动或停止任务")
        return out
    if st.get("paused"):
        hit("paused", "队列处于暂停状态", "确认暂停原因是否还在，不在就 ar server resume")
    pending, running = st.get("pending") or [], st.get("running") or []
    if st.get("idle_with_queue"):
        why = "；".join(f"{k}：{v}" for k, v in (st.get("waiting") or {}).items())
        hit("idle_with_queue", f"有卡没用：空闲卡 {st['idle_gpus']}，排队 {len(pending)} 个。{why}",
            "查清原因当场解决：分到空卡、同卡并行、换服务器；原因写进 research-log（白天）或早报（夜里）")
    elif st.get("idle_gpus") and not pending:
        hit("queue_empty", f"空闲卡 {st['idle_gpus']}，队列空了",
            fill + "。这台是项目自己的程序在派活的，用 ar external add 登记，以后不再这样提醒")
    elif st.get("idle_gpus"):
        why = "；".join(f"{k}：{v}" for k, v in (st.get("waiting") or {}).items())
        hit("idle_unmatched", f"空闲卡 {st['idle_gpus']} 放不下任何排队任务（排队 {len(pending)} 个）。{why}",
            ("" if first else "卡会一直空着：") + fill + "；挑能放进这些卡的，或调小排队任务的单卡显存/卡数")
    for j in running:
        warm = j.get("started_ts") and st.get("ts") and st["ts"] - j["started_ts"] > 600   # 刚启动在加载数据，不算
        if warm and j.get("util_avg") is not None and j["util_avg"] < UTIL_LOW:
            hit("low_util", f"{j['job_id']} 所在卡平均利用率 {j['util_avg']}%" + ("（共用卡，含别人的占用）" if j.get("shared") else ""),
                "加速自查：只用绝对不影响结果的办法；显存够就在同一张卡上多放一个任务（servers.yaml 的 max_jobs_per_gpu）")
        if j.get("started_ts") and j.get("est_hours") and st.get("ts"):
            h = (st["ts"] - j["started_ts"]) / 3600
            if h > j["est_hours"] * OVERTIME:
                hit("overtime", f"{j['job_id']} 已跑 {h:.1f} 小时，预计 {j['est_hours']} 小时", "规则 E 加速自查；查清为什么估计不准")
        if j.get("kill_failed"):
            hit("kill_failed", f"{j['job_id']} 停不掉：{j['kill_failed']}",
                "进程可能卡在驱动里。看门狗每轮会再试，不会重排也不会结算；连续几轮都停不掉就写进早报，需要人处理")
        if (j.get("zero_util_min") or 0) > 30:
            hit("stall", f"{j['job_id']} 所在卡利用率已 {j['zero_util_min']:.0f} 分钟接近 0（日志可能还在刷）",
                "看日志和 py-spy/堆栈判断是否死锁；确认卡死再 stop-job --requeue")
        elif (j.get("quiet_min") or 0) > 30 and not (                                            # 卡还在算，只是隔很久才写一次日志
                j["quiet_min"] < 120 and not j.get("shared") and j.get("zero_util_min") is not None and j["zero_util_min"] < 5):
            hit("stall", f"{j['job_id']} 日志 {j['quiet_min']:.0f} 分钟没更新", "看日志和利用率判断是否卡死；确认卡死再 stop-job --requeue")
    low = disk_low(server or {}, st.get("disk") or {})
    if low:
        hit("disk_low", low, f"后台运行 ar disk auto {(server or {}).get('name') or '<服务器>'}：程序先清白名单，不够再把已结束实验的存档搬到同机别的盘。不用问用户，也不要因为盘紧就停实验；它说仍不够时才找用户（夜里写进早报）")
    if sleep_hours and st.get("gpus"):
        # 按"卡·小时"算：两卡任务剩 9 小时，等于占满两张卡 9 小时
        left = sum(max(0.0, (j.get("est_hours") or 0) - (st["ts"] - (j.get("started_ts") or st["ts"])) / 3600)
                   * max(1, len(j.get("gpu_index") or [])) for j in running)
        usable = len({i for j in running for i in j["gpu_index"]} | set(st.get("idle_gpus") or [])) or 1
        cover = (left + (st.get("pending_hours") or 0)) / usable
        if cover < sleep_hours:
            hit("queue_short", f"队列只够撑约 {cover:.1f} 小时，至少要备够 {sleep_hours:.1f} 小时", fill)
    return out


def patrol(root: Path, seen_st: dict | None = None, log: bool = True) -> dict:
    """巡查一次所有服务器。查到的原始状态放进 seen_st，给提速检查用，不用再连一遍。看门狗死了自动重启；其余问题列出来由主力处理。"""
    from .external import own as own_servers
    from .proposal import has_first_result
    own = own_servers(root)
    state = load_yaml(root / "STATE.yaml")
    sleep_hours = hours_until((state.get("sleep") or {}).get("wake_at")) if state.get("mode") == "sleep" else None
    if sleep_hours is not None:                               # 到点了用户没喊停就接着跑，队列照样要备着
        sleep_hours = max(sleep_hours, MIN_AHEAD_H)
    ps = root / PATROL_STATE
    seen = json.loads(ps.read_text(encoding="utf-8")) if ps.exists() else {}
    rep = {"time": now_iso(), "mode": state.get("mode"), "locks": locks.verify(root), "servers": {}}
    try:
        first = not has_first_result(root)
    except ARError:                                           # 有立项单读不出来时，巡查照做
        first = False
    for s in remote.servers(root):
        r = {"findings": [], "pulled": []}
        rep["servers"][s["name"]] = r
        try:
            st = remote.status(root, s)
            if not st.get("alive"):
                r["restarted"] = remote.wd(root, s, "start").strip()
            r["findings"] = analyse(st, seen_failed=set(seen.get(s["name"], [])), sleep_hours=sleep_hours, server=s, first=first)
            if s["name"] in own and not st.get("running") and not st.get("pending"):     # 项目自己派活：空不空由 external 那边看
                r["findings"] = [f for f in r["findings"] if f["kind"] not in {"queue_empty", "queue_short"}]
            r["summary"] = {"running": [j["job_id"] for j in st.get("running") or []], "pending": len(st.get("pending") or []),
                            "done": len(st.get("done") or []), "failed": len(st.get("failed") or []),
                            "idle_gpus": st.get("idle_gpus"), "disk": st.get("disk")}
            r["pulled"] = remote.pull(root, s)
            if seen_st is not None:
                seen_st[s["name"]] = st
            seen[s["name"]] = [j["job_id"] for j in st.get("failed") or []]
        except ARError as e:
            if seen_st is not None:
                seen_st[s["name"]] = str(e)
            r["findings"].append({"kind": "unreachable", "text": str(e), "advice": "远端看门狗会继续跑队列；下次巡查再试，连续失败写进早报"})
    ps.parent.mkdir(parents=True, exist_ok=True)
    ps.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    if log:
        append_text(root / NIGHT_LOG, json.dumps(rep, ensure_ascii=False) + "\n")
    return rep


# ---------------- 睡前 / 醒来 ----------------
def brief_path(root: Path, day: str | None = None) -> Path:
    return root / "night_reports" / f"{day or _dt.date.today().isoformat()}_brief.md"


def new_brief(root: Path) -> Path:
    p = brief_path(root)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# 睡前对齐 {_dt.date.today()}\n\n" + "".join(f"## {x}\n\n" + ("- 我的理解：\n- 人的确认：\n\n" if x in ASK_SECTIONS else "") for x in BRIEF_SECTIONS) +
                     "## 人类的纠正\n\n", encoding="utf-8")
    return p


def check_brief(p: Path, confirmed: bool = True) -> list[str]:
    if not p.exists():
        return [f"还没有睡前对齐文件 {p.name}（先运行 ar sleep brief）"]
    parts = dict(re.findall(r"^## (.+?)\s*\n(.*?)(?=^## |\Z)", p.read_text(encoding="utf-8"), re.M | re.S))
    out = [f"「{x}」没写" for x in BRIEF_SECTIONS if len(parts.get(x, "").strip()) < 4]
    for x in ASK_SECTIONS:
        for k in ("我的理解", "人的确认") if confirmed else ("我的理解",):
            if not re.search(rf"^- {k}：[ \t]*\S", parts.get(x, ""), re.M):
                out.append(f"「{x}」缺「{k}」" + ("（要问人，不能替他写）" if k == "人的确认" else ""))
    if "结论：" not in parts.get(DISK_HEAD, ""):
        out.append(f"缺「{DISK_HEAD}」一节（重新运行 ar sleep brief 生成）")
    return out


def current_brief(root: Path) -> Path:
    """今天的对齐文件；凌晨（0–6 点）今天的还没有时，用昨天写的（23:55 写、00:01 确认的情况）。"""
    p = brief_path(root)
    now = _dt.datetime.now()
    if not p.exists() and now.hour < 6:
        y = brief_path(root, (now.date() - _dt.timedelta(days=1)).isoformat())
        if y.exists():
            return y
    return p


def _disk_undone(root: Path, bp: Path) -> list[str]:
    """磁盘不够或紧张的服务器，必须先自己清过、搬过，才轮到问人。"""
    t = bp.read_text(encoding="utf-8") if bp.exists() else ""
    return [f"{n} 磁盘{lv}，还没自己处理：先运行 ar disk auto {n}，再重新运行 ar sleep brief"
            for n, lv in re.findall(rf"^- (\S+?)：结论：({DISK_TIGHT}|{DISK_SHORT})", t, re.M) if not _auto_done(root, n)]


def enter(root: Path, wake_at: str, aligned: bool) -> dict:
    from . import lessons
    from .project import update_state
    bp = current_brief(root)
    probs = check_brief(bp, aligned) + [f"服务器 {s['name']} 没写明能用哪些卡：问清楚后写进 config/servers.yaml 的 gpus，再 ar server deploy"
                                        for s in remote.servers(root) if s.get("gpus") is None] + [f"锁定不一致：{p}" for p in locks.verify(root)] + _disk_undone(root, bp)
    if probs:
        raise ARError("不能进入睡眠模式：\n  - " + "\n  - ".join(probs))
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", wake_at)
    if not m:
        raise ARError("--wake 写成 HH:MM，例如 08:00")
    now = _dt.datetime.now().astimezone()
    w = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    w = w if w > now else w + _dt.timedelta(days=1)

    def f(st):
        if st["mode"] == "sleep":
            raise ARError("已经在睡眠模式里")
        st["mode"] = "sleep"
        st["sleep"] = {"since": now.isoformat(timespec="seconds"), "wake_at": w.isoformat(timespec="seconds"),
                       "aligned": aligned, "brief": bp.relative_to(root).as_posix(),
                       "lessons_before": sorted(lessons.existing_ids(root))}   # 早报按编号算当晚新增
    return update_state(f, root)["sleep"]


def wake(root: Path) -> Path:
    from .project import load_state, update_state
    st = load_state(root)
    if st["mode"] != "sleep":
        raise ARError("当前不在睡眠模式")
    p = report(root, st["sleep"])

    def f(s):
        s["mode"] = "day"
        s["history"].append({"time": now_iso(), "sleep": s.get("sleep")})
        s["sleep"] = None
    update_state(f, root)
    return p


def gpu_table(csv_text: str, since: float, until: float, cards=()) -> dict[int, dict]:
    """从 gpu_log.csv 统计每张卡：平均利用率、我们占用的时长、空闲时长（分"有排队"和"没排队"）。
    cards：应该有记录的卡号；整晚一条记录都没有的卡整段算"无记录"，不能从表里消失。"""
    rows: dict[int, list] = {}
    for line in csv_text.splitlines():
        c = line.split(",")
        try:
            t = _dt.datetime.fromisoformat(c[0]).timestamp()
            if since <= t <= until:
                rows.setdefault(int(c[1]), []).append((t, int(c[2]), int(c[4]), c[5], int(c[6])))
        except (ValueError, IndexError):
            continue
    out = {}
    for g, rs in sorted(rows.items()):
        rs.sort()
        o = {"util": 0.0, "ours_h": 0.0, "idle_h": 0.0, "idle_queued_h": 0.0, "others_h": 0.0, "gap_h": 0.0}
        # 窗口两端没有记录的时间（入睡后看门狗才起来、半夜挂掉到早上）也算"无记录"
        for edge in (rs[0][0] - since, until - rs[-1][0]):
            if edge > 900:
                o["gap_h"] += edge / 3600
        tot = 0.0
        for a, b in zip(rs, rs[1:]):
            dt = (b[0] - a[0]) / 3600
            if dt > 0.25:                             # 看门狗中断超过 15 分钟：单独记，不猜这段时间的状态
                o["gap_h"] += dt
                continue
            tot += dt
            o["util"] += a[1] * dt
            k = "ours_h" if a[3] else "others_h" if a[2] > 200 else "idle_queued_h" if a[4] else "idle_h"
            o[k] += dt
        o["util"] = o["util"] / tot if tot else 0.0
        out[g] = {k: round(v, 2) for k, v in o.items()}
    blank = {"util": 0.0, "ours_h": 0.0, "idle_h": 0.0, "idle_queued_h": 0.0, "others_h": 0.0}
    for g in cards:
        out.setdefault(int(g), {**blank, "gap_h": round(max(0.0, until - since) / 3600, 2)})
    return dict(sorted(out.items()))


def _since(path: Path, since: str, rx: str) -> list[str]:
    """取文件里时间不早于 since 的行。"""
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.search(rx, line)
        if m and m.group(0)[:16] >= since[:16]:
            out.append(line)
    return out


def report(root: Path, sl: dict) -> Path:
    """生成早报：事实部分由脚本填，需要判断的部分留给主力补。"""
    from . import lessons
    t0 = _dt.datetime.fromisoformat(sl["since"])
    now = _dt.datetime.now().astimezone()
    from . import review
    from .project import load_state
    L = [f"# 早报 {now.date()}", ""]
    if load_state(root).get("no_external_review") or review.pending_rereviews(root):
        L += [f"> **注意：有 {len(review.pending_rereviews(root))} 项审查因审查员不可用被跳过，待补审。**"
              "这期间放行的东西没有外部审查（ar review pending 查看）", ""]
    L += [f"睡眠时段：{sl['since']} ~ {now.isoformat(timespec='seconds')}",
         f"睡前对齐：{'已确认' if sl.get('aligned') else '**你没有确认**，夜里只补 PLAN 内已计划的实验'}（{sl['brief']}）", "",
         "## 对照睡前对齐", "", "（主力填写：计划做的哪些做了、哪些没做、为什么）", "", "## 显卡使用", ""]
    for s in remote.servers(root):
        L.append(f"### {s['name']}")
        try:
            st = remote.status(root, s)
            log = remote.rsh(root, s, f"cat {remote.remote_root(root, s)}/.wd/gpu_log.csv 2>/dev/null || true").decode("utf-8", "replace")
            ev = [json.loads(x) for x in remote.wd(root, s, f"events --since {t0.timestamp()}").splitlines() if x.strip()]
        except ARError as e:
            L += ["", f"连不上，数据缺失：{e}", ""]
            continue
        L += ["", "| 卡 | 平均利用率 | 我们在用 | 别人在用 | 空闲且有排队 | 空闲且队列空 | 无记录 |", "|---|---|---|---|---|---|---|"]
        allow = set(s["gpus"]) if s.get("gpus") is not None else None    # 没启用的卡看门狗不记录，不能报成"无记录"
        table = gpu_table(log, t0.timestamp(), now.timestamp(),
                          [g["index"] for g in st.get("gpus") or [] if "index" in g and (allow is None or g["index"] in allow)])
        if not table:
            L.append(f"| 全部 | — | — | — | — | — | 整晚无显卡记录（{(now - t0).total_seconds() / 3600:.1f}h） |")
        for g, o in table.items():
            L.append(f"| {g} | {o['util']:.0f}% | {o['ours_h']}h | {o['others_h']}h | {o['idle_queued_h']}h | {o['idle_h']}h | {o['gap_h']}h |")
        night = {}
        for title, key in (("跑完", "done"), ("失败", "failed")):
            js = [j for j in st.get(key) or [] if _dt.datetime.fromisoformat(j["ended_at"]) >= t0]
            night[key] = js
            L += ["", f"**{title} {len(js)} 个**"] + [f"- {j['job_id']}" + ("（储备实验）" if j.get("reserve") else "") +
                                                     (f"：{j.get('result')}" if key == "failed" else f"（{j.get('hours')} 小时）") for j in js]
        allj = night["done"] + night["failed"] + list(st.get("running") or [])
        rsv = [j["job_id"] for j in allj if j.get("reserve")]
        L += ["", f"储备实验：{', '.join(rsv) or '无'}"]
        # 共用卡：入睡后启动时共用、中途被人拼卡（shared 事件）、以及睡前就在共用的任务
        shared = sorted({e["job"] for e in ev if e["kind"] in {"started", "shared"} and e.get("shared", True)} |
                        {j["job_id"] for j in allj if j.get("shared")})
        odd = [e for e in ev if e["kind"] in {"yielded", "requeued", "suspect_stall", "kill_failed", "gpu_query_failed", "tick_error"}]
        L += ["", f"和别人共用卡跑的任务：{', '.join(shared) or '无'}", "", f"**异常事件 {len(odd)} 条**"]
        L += [f"- {e['time'][11:16]} {e['kind']} {e.get('job', '')} {e.get('why') or e.get('error') or ''}" for e in odd[:40]] + [""]
    before = set(sl.get("lessons_before") or [])
    new = [e for e in lessons.load(root)[0] if e.lid not in before] if "lessons_before" in sl else \
        [e for e in lessons.load(root)[0] if e.date and e.date >= str(t0.date())]
    cnt = {k: sum(e.kind == k for e in new) for k in lessons.TYPES}
    L += ["## 关键结果", "", "（主力填写：对照立项单的预测）", "",
          f"## 新增经验 {len(new)} 条（✅ {cnt['✅']} / 🔧 {cnt['🔧']} / ❓ {cnt['❓']} / ❌ {cnt['❌']}）", ""]
    L += [f"- {e.kind} {e.lid} {e.title}" for e in new] or ["- 无"]
    L += ["", "## 夜里替你做的决定", ""]
    L += _since(root / "NIGHT_DECISIONS.md", sl["since"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}") or ["- 无"]
    L += ["", "## 夜里的提速自查", ""]
    L += _since(root / "SPEED_LOG.md", sl["since"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}") or ["- 无"]
    L += ["", "## 磁盘清理与搬运", ""]
    L += _since(root / "DISK_CLEANUP_LOG.md", sl["since"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}") or ["- 无"]
    changed = load_state(root).get("eval_changed") or []
    L += ["", "## 评测代码和数据划分", ""] + ([f"- [改过] {x}" for x in changed] + ["", "改动前后的分数不能直接比，请看一眼改得对不对。"] if changed else ["- 没改过"])
    lk = locks.verify(root)
    L += ["", "## 锁定校验", ""] + ([f"- [不一致] {p}" for p in lk] or ["- 全部一致"])
    L += ["", "## 出了什么问题、怎么处理的、需要你决定什么", "", "（主力填写）", ""]
    p = root / "night_reports" / f"{now.date()}.md"
    if p.exists():
        p = p.with_name(f"{now.date()}_{now.strftime('%H%M')}.md")
    p.write_text("\n".join(L), encoding="utf-8")
    return p


def decide(root: Path, situation: str, decision: str, evidence: str) -> None:
    clean = [re.sub(r"\s+", " ", x).strip() for x in (situation, decision, evidence)]
    if not all(clean):
        raise ARError("情况、决定、依据都要写")
    append_text(root / "NIGHT_DECISIONS.md", f"- {now_iso()} ｜情况：{clean[0]} ｜决定：{clean[1]} ｜依据：{clean[2]}\n")


# ---------------- 磁盘 ----------------
def disk_sets(root: Path) -> tuple[list[str], list[str]]:
    """(已判定丢弃的运行, 被引用不能动的运行)。"""
    from . import proposal
    jobs = remote.local_jobs(root)
    cited = "".join((root / f).read_text(encoding="utf-8") for f in ("leaderboard.md", "CLAIMS.yaml") if (root / f).exists())
    # 引用里只写了实验编号（E001）也算：这个实验的所有运行都保护
    protect = sorted({j["run_id"] for j in jobs if j["run_id"] in cited or
                      re.search(rf"(?<![A-Za-z0-9]){re.escape(str(j.get('exp_id')))}(?![A-Za-z0-9])", cited)})
    drop = set()
    for p in (root / "proposals").glob("E*.md"):
        meta, _, _ = proposal.load(p)
        if meta.get("status") == "killed" or (meta.get("status") in proposal.CLOSED and (meta.get("result") or {}).get("discard") is True):
            drop.add(p.name)
    return sorted({j["run_id"] for j in jobs if j["proposal"] in drop} - set(protect)), protect


def disk(root: Path, s: dict, action: str, run: str | None = None, dest: str | None = None) -> dict:
    import shlex
    discard, protect = disk_sets(root)

    def call(args, data=None):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        return json.loads(remote.ssh(s, remote._tool(root, s, "diskclean.py", args), raw, timeout=3600, tries=1))
    if action == "move":
        if not run or not dest:
            raise ARError("move 需要 --run 和 --dest（同一台服务器上的另一块盘）")
        r = call(f"move {shlex.quote(run)} {shlex.quote(dest)}")
        append_text(root / "DISK_CLEANUP_LOG.md", f"- {now_iso()} {s['name']} 搬走 {run} 的存档（{r['gb']} GB）→ {r['to']}，原位置留了软链接\n")
        return r
    pl = call("plan", {"discard": discard, "protect": protect})
    if action == "plan" or not pl["items"]:
        return pl
    r = call("apply", {"plan": pl, "protect": protect})
    append_text(root / "DISK_CLEANUP_LOG.md", "".join(
        f"- {now_iso()} {s['name']} 删除 {i['path']}（{i['size'] / 1e6:.1f} MB）{i['why']}\n" for i in r["deleted"]))
    return r


def _autos(root: Path) -> dict:
    try:
        return json.loads((root / AUTO_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _auto_done(root: Path, name: str) -> dict | None:
    r = _autos(root).get(name)
    return r if r and _dt.datetime.now().timestamp() - r["at"] < AUTO_TTL else None


def disk_auto(root: Path, s: dict, dest: str | None = None) -> dict:
    """盘紧时不用问人的那套动作：清白名单 → 还不够就把已结束实验的存档从大到小搬到同机别的盘，搬到够为止。"""
    import shlex
    dest = dest or s.get("spare_dir")

    def look():
        arg = "survey" + (f" --spare {shlex.quote(dest)}" if dest else "")
        try:
            return json.loads(remote.ssh(s, remote._tool(root, s, "diskclean.py", arg), timeout=600, tries=1))
        except ARError as e:
            if "invalid choice" in str(e):
                raise ARError(f"{s['name']} 上的脚本是旧的，先运行 ar server deploy {s['name']}")
            raise

    def judge(v):
        d = {"free_gb": round(v["free"] / 1e9, 1), "total_gb": round(v["total"] / 1e9, 1), "free_pct": round(100 * v["free"] / v["total"], 1)}
        return disk_verdict(s, d, need, 0)
    need, unknown = _need_gb(root, remote.status(root, s), {j["job_id"]: j for j in remote.local_jobs(root)})
    did, v = [], look()
    level, why = judge(v)
    if level != DISK_OK:
        r = disk(root, s, "clean")
        did.append(f"清理 {len(r.get('deleted') or [])} 个文件，腾出 {r.get('freed_gb', 0)} GB")
        v = look()
        level, why = judge(v)
    fails = []
    for m in list(v["movable"]):
        if level == DISK_OK:
            break
        to = next((d for d in v["disks"] if 100 * (d["free"] - m["size"]) / d["total"] >= 10), None)      # 别把另一块盘也塞满
        if not to:
            continue
        try:
            r = disk(root, s, "move", m["run"], to["dir"])
            did.append(f"{m['run']} 的存档搬到 {r['to']}（{r['gb']} GB）")
        except ARError as e:                                  # 这个搬不动就试下一个
            fails.append(f"{m['run']}：{str(e).strip()[-150:]}")
            continue
        v = look()
        level, why = judge(v)
    if level != DISK_OK and not v["disks"]:
        fails.append("同机没有别的盘能写。知道有能用的文件夹，就写进 servers.yaml 的 spare_dir")
    elif level != DISK_OK and not v["movable"]:
        fails.append("没有已结束实验的存档可搬")
    text = "；".join(did or ["不用处理"]) + f"。现在：{level}（{why}）"
    rec = {"at": _dt.datetime.now().timestamp(), "level": level, "text": text, "fails": fails, "unknown": unknown}
    p = root / AUTO_FILE
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({**_autos(root), s["name"]: rec}, ensure_ascii=False, indent=1), encoding="utf-8")
    return rec


# ---------------- CLI ----------------
def _cmd_patrol(a):
    root = find_project_root()
    from . import todo, wait
    wait.mark(root, "ar-patrol")
    st = {}
    rep = patrol(root, st)
    for p in rep["locks"]:
        print("[锁定不一致]", p)
    for n, r in rep["servers"].items():
        print(f"== {n} {json.dumps(r.get('summary'), ensure_ascii=False) if r.get('summary') else ''}")
        if r.get("restarted"):
            print("  看门狗：", r["restarted"])
        if r["pulled"]:
            print("  新结果（需要回填立项单和 LESSONS.md）：", ", ".join(r["pulled"]))
        for f in r["findings"]:
            print(f"  [{f['kind']}] {f['text']}\n      → {f['advice']}")
        if not r["findings"]:
            print("  没有发现问题")
    if not rep["servers"]:
        print("config/servers.yaml 里没有启用的服务器")
    from . import external
    look = external.look(root)
    ext = look["lines"]
    if ext:
        print("== 不是框架提交的任务（直接在服务器上看到的）")
        print("\n".join(ext))
    from . import speed
    print("== 提速检查")
    speed.show(root, speed.look(root, st), look)
    from . import collab, proposal
    from .project import load_state
    lines = load_state(root).get("lines") or {}
    owe = [x for ln in {str(m.get("line")) for _, m, _ in proposal.all_proposals(root)} for x in proposal.unclosed_lessons(root, ln)]
    owe += [f"方案线 {k} 要复盘：{v['review_required']}" for k, v in lines.items() if v.get("review_required")] + collab.unaccepted(root)
    for x in owe:
        print("[欠着没做，不拦实验]", x)
    print(wait.interval_note(root))
    for x in todo.reminders(root):
        print("[待做]", x)
    from . import adopt, quota, sync
    for x in adopt.reminders(root):
        print("[接手前的旧任务]", x)
    note = sync.auto(root)
    if note:
        print("[档案柜]", note)
    print("[额度]")
    for x in quota.advise(root):
        print(" ", x)


def _archive(root: Path) -> None:
    from . import sync
    print("[档案柜]", sync.auto(root, force=True))


def _cmd_sleep(a):
    root = find_project_root()
    if a.action == "brief":
        p = new_brief(root)
        put_disk_section(p, disk_section(root))
        print(f"睡前对齐文件：{p}")
        print(f"\n## {DISK_HEAD}\n" + p.read_text(encoding="utf-8").split(f"## {DISK_HEAD}", 1)[1].split("\n## ", 1)[0].strip())
        for x in check_brief(p):
            print("  待填：", x)
    elif a.action == "enter":
        if a.confirmed == a.unconfirmed:
            raise ARError("写明 --confirmed（人已明确确认对齐内容）或 --unconfirmed（人没回复就睡了）")
        s = enter(root, a.wake, a.confirmed)
        from . import quota
        from .selfcheck import TIMERS
        print(f"已进入睡眠模式，预计 {s['wake_at']} 结束。请确认有程序在盯：{TIMERS[quota.acting_main(root)]}")
        _archive(root)
        if not s["aligned"]:
            print("[注意] 未对齐：夜里只能补 PLAN.md 里已计划的实验")
    elif a.action == "wake":
        print(f"已回到白天模式，早报：{wake(root)}（主力还要补写标了「主力填写」的部分）")
        _archive(root)
    elif a.action == "decide":
        decide(root, a.situation or "", a.decision or "", a.evidence or "")
        print("已记录到 NIGHT_DECISIONS.md")


def _cmd_disk(a):
    root = find_project_root()
    if a.action == "auto":
        r = disk_auto(root, remote.server(root, a.server), a.dest)
        print(r["text"])
        for x in r["fails"]:
            print("[没做成]", x)
        if r["unknown"]:
            print("没填 disk_gb、没算进去的任务：" + "、".join(r["unknown"][:10]))
        if r["level"] != DISK_OK:
            print("能自己做的都做了，仍不够：白天告诉用户还差多少、让他选怎么办；夜里写进早报，已在跑的实验照跑")
        return
    r = disk(root, remote.server(root, a.server), a.action, a.run, a.dest)
    print(json.dumps(r, ensure_ascii=False, indent=1))


def register(sub):
    s = sub.add_parser("patrol", help="巡查一次所有服务器")
    s.set_defaults(func=_cmd_patrol)
    s = sub.add_parser("sleep", help="睡眠模式：brief / enter / wake / decide")
    s.add_argument("action", choices=["brief", "enter", "wake", "decide"])
    s.add_argument("--wake", default="08:00", help="预计起床时间 HH:MM")
    s.add_argument("--confirmed", action="store_true")
    s.add_argument("--unconfirmed", action="store_true")
    s.add_argument("--situation")
    s.add_argument("--decision")
    s.add_argument("--evidence")
    s.set_defaults(func=_cmd_sleep)
    s = sub.add_parser("disk", help="远端磁盘：auto（自己清、不够再自己搬）/ plan（只看）/ clean（按白名单删）/ move（搬存档到别的盘）")
    s.add_argument("action", choices=["auto", "plan", "clean", "move"])
    s.add_argument("server")
    s.add_argument("--run")
    s.add_argument("--dest")
    s.set_defaults(func=_cmd_disk)
