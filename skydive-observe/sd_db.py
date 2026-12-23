#!/usr/bin/env python3
"""Follow Skydive's local task database (read-only copy) and print new records as they appear.

    python3 sd_db.py                     # follow from now on
    python3 sd_db.py --last 300          # also print the last 5 minutes first
    python3 sd_db.py --jsonl out.jsonl   # also save every record as JSON lines (for sd_analyze.py)
    python3 sd_db.py --since 1797577800 --until 1797577900 --once --jsonl out.jsonl   # export a past window

history_items.kind: user_text (plain text); reasoning / command / command_result (encrypted: only time, order, size).
tasks: the spoken request summary, title and state (plain text).
"""
import argparse
import datetime as dt
import glob
import json
import os
import shutil
import signal
import sqlite3
import tempfile
import time
from pathlib import Path

ROOT = Path.home() / "Library/Application Support/com.openai.sky.dive/Tasks"
LABEL = {"user_text": "用户文字", "reasoning": "推理块", "command": ">> 模型命令", "command_result": "<< 执行结果"}
signal.signal(signal.SIGPIPE, signal.SIG_DFL)


def newest_db():
    dbs = glob.glob(str(ROOT / "*" / "primary.sqlite3"))
    if not dbs:
        raise SystemExit("没找到 Skydive 任务库：" + str(ROOT))
    return max(dbs, key=lambda p: max(os.path.getmtime(x) for x in [p, p + "-wal"] if os.path.exists(x)))


def clock(t):
    return dt.datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=float, default=0, help="先打印最近 N 秒的记录")
    ap.add_argument("--since", type=float, help="从这个 Unix 时间开始（秒）")
    ap.add_argument("--until", type=float, help="到这个 Unix 时间为止（秒）")
    ap.add_argument("--once", action="store_true", help="读一次就退出（导出用）")
    ap.add_argument("--jsonl", help="把每条记录另存为 JSON lines")
    ap.add_argument("--reasoning", action="store_true", help="逐条显示推理块（默认每秒汇总一行）")
    a = ap.parse_args()
    src = newest_db()
    print("任务库：", src)
    print("命令和推理是密文，只能看到时间、序号、大小和关联的任务；任务摘要和用户文字是明文。\n", flush=True)
    jf = open(a.jsonl, "a", buffering=1, encoding="utf-8") if a.jsonl else None
    tmp = Path(tempfile.mkdtemp(prefix="sd-db-"))
    since = a.since if a.since is not None else time.time() - a.last
    until = a.until
    seen, tasks = set(), {}
    rsec, rn, rb = None, 0, 0

    def save(obj):
        if jf:
            jf.write(json.dumps(obj, ensure_ascii=False) + "\n")

    while True:
        for suf in ["", "-wal", "-shm"]:
            if os.path.exists(src + suf):
                shutil.copyfile(src + suf, tmp / ("db" + suf))
        con = sqlite3.connect(str(tmp / "db"))
        rows = con.execute("select id, kind, created, record from history_items where created >= ? order by created, id", [since - 3]).fetchall()
        for item, kind, created, rec in rows:
            if item in seen or created < since or (until and created > until):
                continue
            seen.add(item)
            rec = rec.decode() if isinstance(rec, bytes) else rec
            j = json.loads(rec)
            tids = j.get("task_ids") or []
            save({"t": created, "kind": kind, "item": item, "bytes": len(rec), "cipher_bytes": len(j.get("ciphertext", "")),
                  "task_ids": tids, "text": j.get("text") if kind == "user_text" else None})
            ts = clock(created)
            if kind == "reasoning" and not a.reasoning:
                if rsec and ts[:8] != rsec:
                    print(f"{rsec}      推理块 x{rn}（共 {rb} B 密文）", flush=True)
                    rn = rb = 0
                rsec = ts[:8]
                rn += 1
                rb += len(j.get("ciphertext", ""))
                continue
            extra = "「" + (j.get("text") or "") + "」" if kind == "user_text" else f"{len(rec):4} B"
            print(f"{ts}  {LABEL.get(kind, kind):10} {item.split('/')[-1]}  {extra}  {'task ' + ','.join(map(str, tids)) if tids else ''}", flush=True)
        for tid, rec in con.execute("select id, record from tasks"):
            rec = rec.decode() if isinstance(rec, bytes) else rec
            if tasks.get(tid) == rec:
                continue
            tasks[tid] = rec
            j = json.loads(rec)
            t = j.get("changed") or j.get("created") or 0
            if t < since or (until and (j.get("created") or 0) > until):
                continue
            keep = {k: j.get(k) for k in ["id", "title", "request", "state", "reason", "hidden", "source", "created", "activated", "deactivated", "changed"]}
            save({"t": t, "kind": "task", **keep})
            kind = "子请求" if j.get("hidden") else "任务"
            reason = "/" + j["reason"] if j.get("reason") else ""
            print(f"{clock(t)}  [{kind} {tid}] {j.get('state', '')}{reason}  请求「{j.get('request', '')}」  标题「{j.get('title', '')}」", flush=True)
        con.close()
        if a.once:
            break
        time.sleep(0.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
