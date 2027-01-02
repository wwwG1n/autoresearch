"""提速检查（横切规则 E）：程序每 5 分钟点名一次（ar watch），主力每 50 分钟全面查一次，也可以单独运行。

- ar speed            收集事实（空卡、排队、利用率、耗时、试过的办法），点名可能拖慢进度的地方。
- ar speed report     交检查结果：每一项都要有查到的数字，没交下次巡查会催。
- ar speed verify     改了代码的提速：同一种子新旧代码短跑，输出逐位一致且更快才算通过。
- ar speed note       记录不改代码的提速，或想过但不用的办法。
没通过验证的提速代码不能入队（guard）。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import shlex
import time
from pathlib import Path

from . import remote
from .common import ARError, append_text, find_project_root, now_iso

LOG = "SPEED_LOG.md"
SPEED_STATE = "queue/.speed_state"
CHECKS = "night_reports/speed_checks.jsonl"
ITEMS, ACTION = ("堵车", "白跑", "特别慢", "重复算", "利用率低"), "做了什么"
MAX_MIN = 30.0                       # 一次验证（三遍合计）最长 30 分钟
LABEL = {"pending": "验证中", "passed": "通过", "mismatch": "不一致，不能用", "not_faster": "一致但没变快，不用",
         "base_nondeterministic": "旧代码不可复现，不能用", "error": "验证没跑成"}


def _oneline(x: str) -> str:
    return re.sub(r"\s+", " ", x or "").strip()


def _log(root: Path, idea: str, kind: str, result: str) -> None:
    append_text(root / LOG, f"- {now_iso()} ｜{kind}｜办法：{_oneline(idea)} ｜结果：{_oneline(result)}\n")


def records(root: Path) -> dict:
    from .project import load_state
    return load_state(root).get("speed") or {}


def default_minutes(est_hours: float) -> float:
    """验证时长上限按实验规模定：预计耗时的 5%，最少 3 分钟、最多 30 分钟。"""
    return round(min(MAX_MIN, max(3.0, est_hours * 60 * 0.05)), 1)


# ---------------- 入队关口 ----------------
def guard(root: Path, code: str, proposal_name: str) -> None:
    """当前代码是登记过的提速改动时：没通过逐位一致验证不准入队；同一张立项单也不能中途换代码。"""
    recs = [r for r in records(root).values() if r.get("new") == code]
    if not recs:
        return
    if not any(r["status"] == "passed" for r in recs) or any(r["status"] == "mismatch" for r in recs):
        last = next((r for r in recs if r["status"] == "mismatch"), recs[-1])
        raise ARError(f"当前代码是提速改动「{last['idea']}」，逐位一致验证：{LABEL.get(last['status'], last['status'])}"
                      f"（{last.get('detail') or '等结果'}）。没通过前不能入队；要继续提交实验，先把代码退回改动前的版本")
    old = sorted({j["code"] for j in remote.local_jobs(root)
                  if j.get("proposal") == proposal_name and not j.get("speed") and j.get("code") and j["code"] != code})
    if old:
        raise ARError(f"{proposal_name} 已经用代码 {', '.join(old)} 跑过任务，同一组对比实验不中途换代码。"
                      "这组剩下的任务用原来的代码跑完，提速代码从下一张立项单开始用")


# ---------------- 逐位一致验证 ----------------
def make_verify_job(root: Path, ref: dict, new_code: str, new_manifest: str, s: dict, *, cmd: str,
                    compare: list[str], minutes: float) -> dict:
    for c in compare:
        if not c.strip() or c.startswith(("/", "~", "-")) or "\\" in c or ".." in c.split("/"):
            raise ARError(f"--compare 写相对 $AR_RUN_DIR 的文件或通配符，不能是 {c!r}")
    cmd = cmd.replace("{seed}", str(ref.get("seed")))
    py = shlex.quote(str(s.get("python") or "python3"))
    full = (f'{py} "$AR_WD_ROOT/.bin/speedcheck.py" --base {shlex.quote(ref["code"])} '
            f'--base-manifest {shlex.quote(ref["manifest_sha256"])} --minutes {minutes:g} --cmd {shlex.quote(cmd)} '
            f'--compare {" ".join(shlex.quote(c) for c in compare)}')
    jid = f"{ref['exp_id']}_speed_{_dt.datetime.now().strftime('%m%d%H%M%S')}"
    return {"job_id": jid, "run_id": jid, "exp_id": ref["exp_id"], "proposal": ref["proposal"], "line": ref.get("line"),
            "seed": ref.get("seed"), "reserve": False, "cmd": full, "vram_gb": ref["vram_gb"],
            "est_hours": round(minutes / 60, 3), "gpus": ref.get("gpus", 1), "priority": 9, "code": new_code,
            "manifest_sha256": new_manifest, "disk_gb": ref.get("disk_gb"), "speed": True, "idle_only": True}


def verify(root: Path, job_id: str, *, cmd: str, compare: list[str], idea: str, minutes: float | None = None) -> dict:
    from . import gate, proposal
    from .project import update_state
    idea = _oneline(idea)
    if not idea or not cmd.strip() or not compare:
        raise ARError("要写 --idea（改了什么）、--cmd（短跑命令）、--compare（要逐位比较的输出文件）")
    ref = next((j for j in remote.local_jobs(root) if j["job_id"] == job_id), None)
    if ref is None or ref.get("speed"):
        raise ARError(f"queue/ 里没有实验任务 {job_id}。--job 要写一个用旧代码提交过的实验任务")
    minutes = default_minutes(float(ref["est_hours"])) if minutes is None else float(minutes)
    if not 0 < minutes <= MAX_MIN:
        raise ARError(f"--minutes 要大于 0、不超过 {MAX_MIN:g}（三遍合计）")
    if not gate.prerun_passed(root):
        raise ARError("提速改动也要先通过跑前审查：先运行 ar gate prerun")
    new = gate.code_fingerprint(root)[:12]
    if new == ref["code"]:
        raise ARError("当前代码和这个任务用的代码一样，没有可验证的改动")
    busy = [k for k, r in records(root).items() if r.get("new") == new and r["status"] in {"pending", "passed"}]
    if busy:
        raise ARError(f"这份代码已经在验证或已通过：{', '.join(busy)}")
    if any(r.get("new") == new and r["status"] == "mismatch" for r in records(root).values()):
        raise ARError("这份代码已经验证过，输出和旧代码不一致。不能重试碰运气，把改动退回去")
    p = root / "proposals" / ref["proposal"]
    probs = proposal.can_enqueue(root, p)
    if probs:
        raise ARError("这个任务的立项单现在不能再提交任务：\n  - " + "\n  - ".join(probs))
    s = remote.server(root, ref["server"])
    make_verify_job(root, ref, new, "", s, cmd=cmd, compare=compare, minutes=minutes)      # 参数不对就不上传
    code, mh = remote.push_code(root, s)
    job = make_verify_job(root, ref, code, mh, s, cmd=cmd, compare=compare, minutes=minutes)
    rec = {"idea": idea, "base": ref["code"], "new": code, "job": job_id, "server": s["name"], "compare": compare,
           "minutes": minutes, "submitted_at": now_iso(), "status": "pending", "detail": ""}

    def put(st):
        st["speed"] = {**(st.get("speed") or {}), job["job_id"]: rec}
    update_state(put, root)                      # 先登记再提交：中途断线也不会让没验证的代码入队
    try:
        remote.submit_jobs(root, s, [job])
    except ARError as e:
        _finish(root, job["job_id"], "error", f"提交失败：{e}")
        raise
    return job


def _finish(root: Path, jid: str, status: str, detail: str) -> str:
    from .project import update_state
    rec = {}

    def f(st):
        rec.update(st["speed"][jid], status=status, detail=_oneline(detail)[:500], ended_at=now_iso())
        st["speed"][jid] = dict(rec)
    update_state(f, root)
    text = f"{LABEL[status]}（{rec['detail']}；{jid}，服务器 {rec['server']}，比较 {', '.join(rec['compare'])}）"
    _log(root, rec["idea"], "改代码", text)
    return f"{rec['idea']}：{text}"


def collect(root: Path) -> list[str]:
    """把已拉回的验证结果登记到 STATE 和 SPEED_LOG。"""
    out = []
    for jid, r in records(root).items():
        if r["status"] != "pending":
            continue
        rd = root / "runs" / jid
        try:
            job = json.loads((rd / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not job.get("ended_at"):
            continue
        try:
            res = json.loads((rd / "speed_result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            res = {}
        # 任务本身没有正常结束（例如日志里出现 NaN）时，不采信结论文件
        if job.get("result") != "ok" or res.get("status") not in set(LABEL) - {"pending"}:
            out.append(_finish(root, jid, "error", f"验证任务没有正常结束：{job.get('result')} {job.get('detail') or ''}"))
        else:
            out.append(_finish(root, jid, res["status"], res.get("detail") or ""))
    return out


# ---------------- 收集事实 ----------------
def look(root: Path, have: dict | None = None) -> dict:
    """have：巡查刚查过的各服务器状态 {名字: 状态或错误文字}，有就不再连一遍。"""
    from .sleep import analyse
    rep = {"servers": {}, "active": False}
    for s in remote.servers(root):
        try:
            st = (have or {}).get(s["name"])
            if isinstance(st, str):
                raise ARError(st)
            if st is None:
                st = remote.status(root, s)
                remote.pull(root, s)
        except ARError as e:
            rep["servers"][s["name"]] = {"error": _oneline(str(e))[:200]}
            continue
        run = st.get("running") or []
        rep["active"] |= bool(run or st.get("pending"))
        rep["servers"][s["name"]] = {
            "idle_gpus": st.get("idle_gpus") or [], "pending": st.get("pending") or [], "waiting": st.get("waiting") or {},
            "running": [{"job_id": j["job_id"], "gpu": j.get("gpu_index"), "util": j.get("util_avg"),
                         "hours": round((st["ts"] - (j.get("started_ts") or st["ts"])) / 3600, 2), "attempt": j.get("attempt") or 1,
                         "est_hours": j.get("est_hours"), "shared": bool(j.get("shared"))} for j in run],
            "findings": [f for f in analyse(st, seen_failed={j["job_id"] for j in st.get("failed") or []},
                                            sleep_hours=None, server=s) if f["kind"] in
                         {"low_util", "overtime", "idle_with_queue"}]}
    rep["new_results"] = collect(root)
    return rep


def _done_hours(root: Path) -> dict:
    """{(立项单, 预计小时): [(任务, 实际小时)]}，只算正常跑完的。预计时间不同的是大小不同的任务，不能互相比。"""
    out = {}
    for j in remote.local_jobs(root):
        try:
            d = json.loads((root / "runs" / j["run_id"] / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError):
            continue
        if d.get("ended_at") and d.get("result") == "ok" and d.get("hours") and not j.get("speed"):
            out.setdefault((j.get("proposal"), j.get("est_hours")), []).append((j["job_id"], float(d["hours"])))
    return out


def suspects(root: Path, rep: dict, now: float | None = None) -> list[str]:
    """程序自己能看出来的拖慢进度的地方，直接点名，不靠主力想起来去查。"""
    now, p = now or time.time(), root / SPEED_STATE
    try:
        old = json.loads(p.read_text(encoding="utf-8")).get("idle") or {}
    except (OSError, ValueError, AttributeError):
        old = {}
    done, of = _done_hours(root), {j["job_id"]: (j.get("proposal"), j.get("est_hours")) for j in remote.local_jobs(root)}
    from .external import own
    out, idle, mine = [], {}, own(root)
    for n, x in rep["servers"].items():
        if "error" in x:
            idle[n] = old.get(n) or {}                        # 没看清就保留原来的计时
            continue
        idle[n] = {str(g): (old.get(n) or {}).get(str(g), now) for g in x["idle_gpus"]}
        long = [f"卡 {g} 空了 {(now - t) / 60:.0f} 分钟" for g, t in idle[n].items() if now - t >= 1800]
        if long and not (n in mine and not x["pending"] and not x["running"]):     # 项目自己派活的，空卡不算框架没排
            out.append(f"{n}：" + "、".join(long) + f"，排队 {len(x['pending'])} 个")
        out += [f"{n}：{f['text']}" for f in x["findings"]]
        for j in x["running"]:
            if j["attempt"] > 1:
                out.append(f"{n}：{j['job_id']} 已经重启过 {j['attempt'] - 1} 次，查是接着跑还是从头来")
            peer = sorted(h for _, h in done.get(of.get(j["job_id"])) or [])
            if len(peer) >= 3 and j["hours"] > 2 * peer[len(peer) // 2]:
                out.append(f"{n}：{j['job_id']} 已跑 {j['hours']} 小时，同一组跑完的一般只要 {peer[len(peer) // 2]:.1f} 小时")
    busy = [x for n, x in rep["servers"].items() if "error" not in x and (n not in mine or x["pending"])]
    if any(x["pending"] and not x["idle_gpus"] for x in busy) and any(x["idle_gpus"] and not x["pending"] for x in busy):
        out.append("有的服务器在排队，有的服务器空着卡：能挪的任务挪过去")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"idle": idle}, ensure_ascii=False), encoding="utf-8")
    return out


# ---------------- 每次巡查都要交的提速检查 ----------------
def _reports(root: Path) -> list[dict]:
    try:
        return [json.loads(x) for x in (root / CHECKS).read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def owed(root: Path) -> bool:
    """上次巡查要求交，却一直没交。"""
    from .wait import _last
    d = _last(root)
    return d.get("speed-asked", 0) > d.get("ar-speed", 0)


def report(root: Path, text: str) -> dict:
    """主力交的提速检查：每一项要有查到的数字；没查就写没查和原因。"""
    from .wait import mark
    got = {m[1]: m[2].strip() for m in re.finditer(rf"^[-*\s]*({'|'.join(ITEMS)}|{ACTION})\s*[：:][ \t]*(.+)$", text, re.M)}
    bad = [f"{k}：没写" for k in (*ITEMS, ACTION) if k not in got]
    bad += [f"{k}：要写查到的数字；没查就写「没查：原因」" for k in ITEMS if k in got and not re.search(r"\d", got[k]) and not re.match(r"没查[：:]\s*\S", got[k])]
    if bad:
        raise ARError("提速检查没写完整：\n  - " + "\n  - ".join(bad))
    last = _reports(root)
    if last and last[-1]["items"] == got:
        raise ARError("和上一次一字不差。重新去看日志和显卡，写这次查到的")
    rec = {"time": now_iso(), "items": got}
    append_text(root / CHECKS, json.dumps(rec, ensure_ascii=False) + "\n")
    mark(root, "ar-speed")
    return rec


def show(root: Path, rep: dict, ext: dict) -> None:
    """打印现状、程序看出来的疑点、要交的检查。巡查和 ar speed 共用。"""
    from .wait import mark
    for x in rep["new_results"]:
        print("验证结果：", x)
    if not rep["active"] and not (ext["active"] or ext["unknown"] or ext["failed"]):   # 框架队列外还有任务，或没看清：都不能当成没有
        suspects(root, rep)                                   # 空卡计时照记
        print("框架队列里没有任务，服务器上也没看到这个账号的其他显卡任务，这次不用查提速")
        return
    for n, x in rep["servers"].items():
        if "error" in x:
            print(f"[{n}] 连不上：{x['error']}")
            continue
        print(f"[{n}] 空卡 {x['idle_gpus'] or '无'}，排队 {len(x['pending'])}")
        for j in x["running"]:
            print(f"  在跑 {j['job_id']}：卡 {j['gpu']}，平均利用率 {j['util']}%，已跑 {j['hours']}h / 预计 {j['est_hours']}h"
                  + ("，共用卡" if j["shared"] else ""))
        for k, w in x["waiting"].items():
            print(f"  在等 {k}：{w}")
    for x in suspects(root, rep):
        print("[可能拖慢进度]", x)
    if ext["active"]:
        print("框架看不到项目自己的调度程序内部的排队和快慢，要去读它的日志")
    lines = [x for x in (root / LOG).read_text(encoding="utf-8").splitlines() if x.startswith("- ")] \
        if (root / LOG).exists() else []
    print("试过的办法（不要重复试）：" + ("" if lines else "无"))
    for x in lines[-20:]:
        print(" ", x)
    pend = [f"{r['idea']}（{k}）" for k, r in records(root).items() if r["status"] == "pending"]
    if pend:
        print("验证中：", "；".join(pend))
    last = _reports(root)
    skip = [f"{k}（{v}）" for k, v in (last[-1]["items"] if last else {}).items() if v.startswith("没查")]
    if skip:
        print("上次没查、这次先查：" + "；".join(skip))
    if owed(root):
        print("[欠着没做] 上次巡查的提速检查没交")
    mark(root, "speed-asked")
    print("[必须交] 照 ar-speed.md 第 2 步逐项去查，写成文件后运行 ar speed report --file <文件>。上面点名的每一条都要处理或说明原因")


def _cmd_look(a):
    root = find_project_root()
    from . import external, quota
    rep = look(root)
    for x in quota.advise(root):
        if x.startswith("["):                                # 只报需要动作的
            print(x)
    ext = external.look(root)
    if ext["lines"]:
        print("不是框架提交的任务（直接在服务器上看到的）：")
        print("\n".join(ext["lines"]))
    show(root, rep, ext)


def _cmd_report(a):
    from .common import rel_in_root
    root = find_project_root()
    f = root / rel_in_root(root, a.file, what="提速检查")
    if not f.is_file():
        raise ARError(f"没有这个文件：{a.file}")
    report(root, f.read_text(encoding="utf-8"))
    print("已登记")


def _cmd_verify(a):
    root = find_project_root()
    j = verify(root, a.job, cmd=a.cmd, compare=a.compare, idea=a.idea, minutes=a.minutes)
    print(f"已提交验证 {j['job_id']}：旧代码两遍、新代码一遍，合计最长 {j['est_hours'] * 60:.0f} 分钟，只在空卡上跑。"
          "结果由下一次 ar speed 登记；通过前这份代码不能入队")


def _cmd_note(a):
    root = find_project_root()
    if not _oneline(a.idea) or not _oneline(a.result):
        raise ARError("--idea 和 --result 都要写")
    _log(root, a.idea, "不改代码" if a.used else "没用", a.result)
    print(f"已记到 {LOG}")


def register(sub):
    s = sub.add_parser("speed", help="提速检查：看现状 / report（交检查结果）/ verify（逐位一致验证）/ note（记录）")
    s.set_defaults(func=_cmd_look)
    x = s.add_subparsers(dest="speed_cmd")
    v = x.add_parser("verify", help="验证提速改动：旧代码两遍、新代码一遍，输出逐位一致且更快才通过")
    v.add_argument("--job", required=True, help="用旧代码提交过的实验任务编号（种子、显存、服务器都沿用它）")
    v.add_argument("--cmd", required=True, help="只跑少量步数的短跑命令，新旧代码都能执行；结果写到 $AR_RUN_DIR")
    v.add_argument("--compare", required=True, nargs="+", help="相对 $AR_RUN_DIR 的输出文件：要有逐步 loss 和模型输出，不能含时间戳")
    v.add_argument("--idea", required=True, help="改了什么、为什么不影响结果")
    v.add_argument("--minutes", type=float, help="三遍合计上限，默认按实验规模定（预计耗时的 5%%，3–30 分钟）")
    v.set_defaults(func=_cmd_verify)
    r = x.add_parser("report", help="交这次的提速检查：" + "、".join(ITEMS) + "，每项一行，写查到的数字")
    r.add_argument("--file", required=True)
    r.set_defaults(func=_cmd_report)
    n = x.add_parser("note", help="记录不改代码的提速，或想过但不用的办法")
    n.add_argument("--idea", required=True)
    n.add_argument("--result", required=True)
    n.add_argument("--used", action="store_true", help="已经用上（不写表示没用）")
    n.set_defaults(func=_cmd_note)
