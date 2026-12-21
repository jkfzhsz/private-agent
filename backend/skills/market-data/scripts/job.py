# -*- coding: utf-8 -*-
"""可续跑取数作业（job）：submit 立即返回 job_id；run 按时间预算分批推进；status/list 查进度；cancel 取消。

为什么不是 detached 后台进程：
  PA code_execution 沙箱是 Windows Job Object（KILL_ON_JOB_CLOSE，子进程随沙箱结束被杀），
  在沙箱内启动的后台进程无法存活。因此作业状态持久化到磁盘、按 ≤240s 预算分段推进（可跨工具调用/跨轮），
  每完成一个切片即原子落盘，任何时刻中断都不丢进度；进度通过 status 随时可见。

用法：
  python job.py submit <task> [--months 202601-202612 | --month 202701] [--stock 招商银行]
  python job.py run <job_id> [--budget-sec 240]
  python job.py status <job_id>
  python job.py list
  python job.py cancel <job_id>

task：
  ifind_sbs       iFinD 切片抓 港股通持股占比（月×≤3 股，仅缺失切片；末尾自动 rebuild）
  ifind_ahp       iFinD 切片抓 AH 溢价率（同上）
  refresh_em      东财南向持股刷新（11 只，滚动 2 年窗；末尾 rebuild）
  refresh_quotes  腾讯 A/H 不复权+前复权 当年增量（22 只腿×2；末尾 rebuild）
  refresh_fx      央行港元中间价刷新
  rebuild         仅重跑 parse_ifind + build_master（不改 raw）
  update          refresh_fx + refresh_em + refresh_quotes + rebuild [+ 指定 months 的 iFinD 补齐]
"""
import argparse
import json
import os
import random
import sys
import time
import traceback
import uuid
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import (JOBS, STOCKS, ensure_dirs, now_str, read_json, write_json, ym_list)  # noqa: E402

TERMINAL = ("succeeded", "partial", "failed", "cancelled")


# ---------------------------------------------------------------- job state

def _job_dir(job_id):
    return os.path.join(JOBS, job_id)


def _state_path(job_id):
    return os.path.join(_job_dir(job_id), "job.json")


def _log(job_id, msg):
    line = f"[{now_str()}] {msg}"
    with open(os.path.join(_job_dir(job_id), "log.txt"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def new_job_id(task):
    return f"{task}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"


# ---------------------------------------------------------------- slice expansion

def _expand(task, params):
    """返回 slices 列表（可 JSON 序列化）。"""
    from config import RAW
    slices = []
    months = None
    if params.get("months"):
        months = []
        for tok in params["months"]:
            if "-" in tok:
                a, b = tok.split("-")
                months += ym_list(a, b)
            else:
                months.append(tok)
        months = sorted(set(months))
    elif params.get("month"):
        months = [params["month"]]

    def _ifind_slices(kind):
        import fetch_ifind as fi
        out = []
        if months:
            for s in fi.build_slices(kind, months):
                if not (os.path.exists(s["path"]) and os.path.getsize(s["path"]) > 0):
                    out.append({"type": "ifind", "kind": kind, "ym": s["ym"], "g": s["gi"]})
        return out

    def _em_slices():
        if params.get("stock") and params["stock"] not in STOCKS:
            raise SystemExit(f"unknown stock: {params['stock']}")
        out = []
        for name, (_a, hc, _g) in STOCKS.items():
            if params.get("stock") and name != params["stock"]:
                continue
            out.append({"type": "em", "name": name, "code": hc})
        return out

    def _quotes_slices():
        import fetch_quotes as fq
        year = int(params.get("year") or datetime.now().year)
        out = []
        for name, (ac, hc, _g) in STOCKS.items():
            for sym in ("sh" + ac if ac[0] in "69" else "sz" + ac, "hk" + hc):
                for adj in (False, True):
                    out.append({"type": "quotes", "sym": sym, "adj": adj, "year": year})
        return out

    if task == "ifind_sbs":
        slices += _ifind_slices("sbs")
        if not params.get("no_rebuild"):
            slices.append({"type": "rebuild"})
    elif task == "ifind_ahp":
        slices += _ifind_slices("ahp")
        if not params.get("no_rebuild"):
            slices.append({"type": "rebuild"})
    elif task == "refresh_em":
        slices += _em_slices()
        if not params.get("no_rebuild"):
            slices.append({"type": "rebuild"})
    elif task == "refresh_quotes":
        slices += _quotes_slices()
        if not params.get("no_rebuild"):
            slices.append({"type": "rebuild"})
    elif task == "refresh_fx":
        slices.append({"type": "fx"})
    elif task == "rebuild":
        slices.append({"type": "rebuild"})
    elif task == "update":
        slices.append({"type": "fx"})
        slices += _em_slices()
        slices += _quotes_slices()
        if months:
            slices += _ifind_slices("sbs")
            slices += _ifind_slices("ahp")
        slices.append({"type": "rebuild"})
    else:
        raise SystemExit(f"unknown task: {task}")
    return slices


# ---------------------------------------------------------------- slice execution

def _exec_slice(job_id, s):
    """执行单个切片。返回 (changed: bool, note: str)。异常上抛由 run 记录失败并继续。"""
    t = s["type"]
    if t == "ifind":
        import fetch_ifind as fi
        n, cached = fi.run_slice(s["kind"], s["ym"], s["g"], log=lambda m: _log(job_id, m))
        return (not cached), f"ifind {s['kind']} {s['ym']} g{s['g']} rows={n} cached={cached}"
    if t == "em":
        import fetch_southbound_em as fe
        d = fe.fetch_one(s["code"])
        if len(d):
            d["name"] = s["name"]
            d.to_csv(os.path.join(fe.RAW, f"southbound_em_{s['code']}.csv"), index=False, encoding="utf-8-sig")
        fe.merge_all()
        return True, f"em {s['name']}({s['code']}) rows={len(d)}"
    if t == "quotes":
        import fetch_quotes as fq
        n = fq.append_incremental(s["sym"], s["year"], s["adj"])
        return True, f"quotes {s['sym']} adj={s['adj']} year={s['year']} rows={n}"
    if t == "fx":
        import fetch_fx
        n, last = fetch_fx.refresh()
        return True, f"fx rows={n} last={last}"
    if t == "rebuild":
        import fetch_quotes as fq
        import parse_ifind
        import build_master
        fq.rebuild_merged()  # 把最新年文件合并成 quotes_all.csv / quotes_qfq_all.csv
        parse_ifind.run()
        val = build_master.main()
        return True, f"rebuild rows={val['rows']} date_max={val['date_max']}"
    raise RuntimeError(f"unknown slice type: {t}")


# ---------------------------------------------------------------- commands

def cmd_submit(task, params):
    ensure_dirs()
    slices = _expand(task, params)
    job_id = new_job_id(task)
    os.makedirs(_job_dir(job_id), exist_ok=True)
    st = {"job_id": job_id, "task": task, "params": params, "status": "queued",
          "created_at": now_str(), "updated_at": now_str(),
          "total": len(slices), "done": 0, "failed": 0,
          "next_index": 0, "current": None, "finished_at": None,
          "slices": slices, "failures": [], "last_result": None}
    write_json(_state_path(job_id), st)
    _log(job_id, f"submit {task} {json.dumps(params, ensure_ascii=False)} slices={len(slices)}")
    print(json.dumps({"job_id": job_id, "task": task, "total": len(slices), "status": "queued",
                      "next": f"python job.py run {job_id} --budget-sec 240"}, ensure_ascii=False))
    return job_id


def _summary(st):
    return dict(job_id=st["job_id"], task=st["task"], status=st["status"], done=st["done"], failed=st["failed"],
                total=st["total"], pct=(round(100.0 * (st["done"] + st["failed"]) / st["total"], 1) if st["total"] else 100.0),
                current=st.get("current"), last_result=st.get("last_result"), updated_at=st["updated_at"],
                finished_at=st.get("finished_at"))


def cmd_run(job_id, budget_sec):
    sp = _state_path(job_id)
    st = read_json(sp)
    if not st:
        raise SystemExit(f"job not found: {job_id}")
    if st["status"] in TERMINAL:
        print(json.dumps(_summary(st), ensure_ascii=False))
        return
    t0 = time.time()
    st["status"] = "running"
    st["updated_at"] = now_str()
    write_json(sp, st)
    _log(job_id, f"run start budget={budget_sec}s next_index={st['next_index']}")
    while st["next_index"] < len(st["slices"]):
        if time.time() - t0 >= budget_sec:
            break
        s = st["slices"][st["next_index"]]
        st["current"] = s
        st["updated_at"] = now_str()
        write_json(sp, st)
        try:
            changed, note = _exec_slice(job_id, s)
            st["done"] += 1
            st["last_result"] = note
            if changed and s["type"] == "ifind":
                time.sleep(0.9 + random.random() * 0.4)  # iFinD 串行礼貌间隔（仅真请求）
        except Exception as e:  # noqa: BLE001
            st["failed"] += 1
            st["failures"].append({"slice": s, "error": f"{type(e).__name__}: {str(e)[:300]}", "at": now_str()})
            _log(job_id, f"FAIL slice {json.dumps(s, ensure_ascii=False)}: {type(e).__name__}: {e}")
            _log(job_id, traceback.format_exc()[-800:])
        st["next_index"] += 1
        st["current"] = None
        st["updated_at"] = now_str()
        write_json(sp, st)
        print(f"[{st['done'] + st['failed']}/{st['total']}] {st.get('last_result') or 'failed'}", flush=True)

    remaining = len(st["slices"]) - st["next_index"]
    if remaining > 0 and st["status"] not in ("cancelled",):
        st["status"] = "paused"
    elif st["failed"] == 0 and st["status"] != "cancelled":
        st["status"] = "succeeded"
        st["finished_at"] = now_str()
    elif st["done"] > 0 and st["status"] != "cancelled":
        st["status"] = "partial"
        st["finished_at"] = now_str()
    elif st["done"] == 0 and st["status"] != "cancelled":
        st["status"] = "failed"
        st["finished_at"] = now_str()
    st["updated_at"] = now_str()
    write_json(sp, st)
    _log(job_id, f"run end status={st['status']} done={st['done']} failed={st['failed']} remaining={remaining}")
    print("RESULT " + json.dumps(_summary(st), ensure_ascii=False))


def cmd_status(job_id):
    st = read_json(_state_path(job_id))
    if not st:
        raise SystemExit(f"job not found: {job_id}")
    print(json.dumps(_summary(st), ensure_ascii=False, indent=1))
    if st.get("failures"):
        print("failures:", json.dumps(st["failures"][:3], ensure_ascii=False))


def cmd_list():
    ensure_dirs()
    rows = []
    for jid in sorted(os.listdir(JOBS)):
        st = read_json(_state_path(jid))
        if st:
            rows.append(_summary(st))
    rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    for r in rows[:20]:
        print(json.dumps(r, ensure_ascii=False))


def cmd_cancel(job_id):
    sp = _state_path(job_id)
    st = read_json(sp)
    if st and st["status"] not in TERMINAL:
        st["status"] = "cancelled"
        st["updated_at"] = now_str()
        write_json(sp, st)
        _log(job_id, "cancelled by user")
    print(json.dumps(_summary(st or {"job_id": job_id, "status": "not_found"}), ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s1 = sub.add_parser("submit")
    s1.add_argument("task")
    s1.add_argument("--months", nargs="*", default=None, help="如 202701-202712 或 202701 202702")
    s1.add_argument("--month", default=None)
    s1.add_argument("--stock", default=None)
    s1.add_argument("--year", default=None)
    s1.add_argument("--no-rebuild", action="store_true")
    s2 = sub.add_parser("run")
    s2.add_argument("job_id")
    s2.add_argument("--budget-sec", type=int, default=240)
    s3 = sub.add_parser("status")
    s3.add_argument("job_id")
    sub.add_parser("list")
    s4 = sub.add_parser("cancel")
    s4.add_argument("job_id")
    a = ap.parse_args()
    if a.cmd == "submit":
        params = {"months": a.months, "month": a.month, "stock": a.stock, "year": a.year, "no_rebuild": a.no_rebuild}
        params = {k: v for k, v in params.items() if v not in (None, False) or k == "no_rebuild"}
        cmd_submit(a.task, params)
    elif a.cmd == "run":
        cmd_run(a.job_id, a.budget_sec)
    elif a.cmd == "status":
        cmd_status(a.job_id)
    elif a.cmd == "list":
        cmd_list()
    elif a.cmd == "cancel":
        cmd_cancel(a.job_id)
