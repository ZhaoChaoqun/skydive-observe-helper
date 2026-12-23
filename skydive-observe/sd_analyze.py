#!/usr/bin/env python3
"""Analyze one './sd.sh all' recording and guess what happened.

    python3 sd_analyze.py ~/Desktop/skydive-logs/session-20261218-170000

Reads net.raw.csv (nettop), http.raw.log (unified log) and db.jsonl (task database),
writes report.md and timeline.csv into the same folder and prints the report.
Event types are educated guesses from timing, sizes and status codes: payloads are encrypted.
"""
import collections
import csv
import datetime as dt
import json
import re
import signal
import statistics
import sys
from pathlib import Path

signal.signal(signal.SIGPIPE, signal.SIG_DFL)
SES = Path(sys.argv[1]).expanduser()
DAY = (SES / "date.txt").read_text().strip() if (SES / "date.txt").exists() else dt.date.today().isoformat()
BT = chr(96)


def epoch(day, hms):
    return dt.datetime.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S.%f").timestamp()


def clock(t, ms=False):
    s = dt.datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")
    return s[:12] if ms else s[:8]


# ------------------------------------------------------------------ load
net = []  # (t, up_kbps, down_kbps)
p = SES / "net.raw.csv"
if p.exists():
    first = True
    for line in p.read_text(errors="ignore").splitlines():
        parts = line.replace("\r", "").split(",")
        if len(parts) < 4 or not parts[1].startswith("Skydive."):
            continue
        if first:
            first = False
            continue
        try:
            net.append((epoch(DAY, parts[0]), int(parts[3] or 0) * 8 / 1000, int(parts[2] or 0) * 8 / 1000))
        except ValueError:
            pass

http = {}
p = SES / "http.raw.log"
TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)")
TASK = re.compile(r"Task <([0-9A-F-]{36})>\.<(\d+)>")
if p.exists():
    for line in p.read_text(errors="ignore").splitlines():
        m, k = TS.match(line), TASK.search(line)
        if not m or not k:
            continue
        t = dt.datetime.strptime(m.group(1)[:26], "%Y-%m-%d %H:%M:%S.%f").timestamp()
        key = k.group(1)[:4] + "." + k.group(2)
        r = http.setdefault(key, {"id": key})
        if "sent request, body" in line:
            b = line.split("body", 1)[1].split()
            r["t"], r["body_kind"], r["body"] = t, b[0], int(b[1]) if len(b) > 1 and b[1].isdigit() else 0
        elif "received response, status" in line:
            r["status"] = int(re.search(r"status (\d+)", line).group(1))
        elif "summary for task" in line:
            f = dict(re.findall(r"(\w+)=([^,}]+)", line))
            r["t_end"] = t
            r["status"] = int(f.get("response_status", r.get("status", 0)) or 0)
            r["req_bytes"] = int(f.get("request_bytes", 0) or 0)
            r["resp_bytes"] = int(f.get("response_bytes", 0) or 0)
            r["ms"] = int(f.get("transaction_duration_ms", 0) or 0)
            r["conn"] = f.get("connection", "?")
            r["reused"] = f.get("reused") == "1"
        elif "finished with error" in line:
            r["error"] = line.split("]", 1)[-1].strip()[:120]
            r["t_end"] = t
http = [r for r in http.values() if "t" in r or "t_end" in r]
for r in http:
    r.setdefault("t", r.get("t_end", 0) - r.get("ms", 0) / 1000)
http.sort(key=lambda r: r["t"])

db = []
p = SES / "db.jsonl"
if p.exists():
    for line in p.read_text().splitlines():
        try:
            db.append(json.loads(line))
        except Exception:
            pass
db.sort(key=lambda e: e["t"])
cmds = [e for e in db if e["kind"] == "command"]
results = [e for e in db if e["kind"] == "command_result"]
reasoning = [e for e in db if e["kind"] == "reasoning"]
tasks = {}
task_events = []  # (event, previous record or None); first sighting is placed at the task's creation time
task_done = []    # (time, record) when a task reaches done
for e in db:
    if e["kind"] == "task":
        prev = tasks.get(e["id"])
        if prev is None:
            created = e.get("created") or e["t"]
            task_events.append((dict(e, t=created), None))
            if e.get("state") == "done":
                task_done.append((e.get("deactivated") or e.get("changed") or e["t"], e))
        elif prev.get("state") != e.get("state"):
            task_events.append((e, prev))
            if e.get("state") == "done":
                task_done.append((e.get("deactivated") or e.get("changed") or e["t"], e))
        tasks[e["id"]] = e
task_events.sort(key=lambda x: x[0]["t"])
user_texts = [e for e in db if e["kind"] == "user_text"]

allt = [x[0] for x in net] + [r["t"] for r in http] + [e["t"] for e in db]
if not allt:
    raise SystemExit("这个文件夹里没有可分析的数据：" + str(SES))
T0, T1 = min(allt), max(allt)


def net_at(t):
    best = None
    for x in net:
        if abs(x[0] - t) <= 1.0 and (best is None or abs(x[0] - t) < abs(best[0] - t)):
            best = x
    return best


# ------------------------------------------------------------------ sessions from traffic
sessions = []
cur = None
for t, up, down in net:
    if up > 30:
        if cur and t - cur["end"] <= 5:
            cur["end"] = t
        else:
            cur = {"start": t, "end": t, "ups": []}
            sessions.append(cur)
        cur["ups"].append(up)
sessions = [s for s in sessions if s["end"] - s["start"] >= 3]


def near_session_edge(t):
    for s in sessions:
        if abs(t - s["start"]) <= 6:
            return "会话开始时"
        if abs(t - s["end"]) <= 6:
            return "会话结束时"
    return ""


# ------------------------------------------------------------------ guesses
def guess_http(r):
    st, body, resp = r.get("status", 0), r.get("body", 0), r.get("resp_bytes", 0)
    if r.get("error"):
        return "请求失败"
    if st >= 400:
        return f"出错（HTTP {st}）"
    if body == 0 and r.get("body_kind") == "N":
        g = "下载较大的配置或列表（GET）" if resp > 8000 else "读取数据（GET）"
    elif st == 202:
        g = "异步上报：遥测、日志或事件（202 = 已接收、稍后处理）"
    elif st == 201:
        g = "创建一个资源（POST → 201），可能是会话、记录或上传"
    elif st == 200 and resp > 8000:
        g = "提交请求并取回较多数据（POST → 200），可能是会话配置"
    elif st == 200:
        g = "提交并取回结果（POST → 200）"
    else:
        g = f"HTTP {st}"
    edge = near_session_edge(r["t"])
    if edge:
        g += f" · {edge}"
    for e, prev in task_events:
        if prev is None and abs(e["t"] - r["t"]) <= 2:
            g += " · 紧挨着新任务出现"
            break
    return g


# ------------------------------------------------------------------ probe: what actually happened on screen
import bisect
probe = []
p = SES / "probe.jsonl"
if p.exists():
    for line in p.read_text(errors="ignore").splitlines():
        try:
            probe.append(json.loads(line))
        except Exception:
            pass
probe.sort(key=lambda e: e.get("t", 0))
control = []
_open = {}
for e in probe:
    if e.get("src") != "overlay":
        continue
    big = e.get("w", 0) >= 600 and e.get("h", 0) >= 400 and not e.get("name") and e.get("layer", 0) >= 106
    if e["type"] in ("window_shown", "window_changed") and big and e["wid"] not in _open:
        _open[e["wid"]] = e["t"]
    elif e["type"] == "window_hidden" and e.get("wid") in _open:
        control.append((_open.pop(e["wid"]), e["t"]))
for a in _open.values():
    control.append((a, T1))
cmd_t = [c["t"] for c in cmds]


def in_control(t):
    return any(a - 0.3 <= t <= b + 0.3 for a, b in control)


def near_cmd(t, before=0.6, after=2.2):
    i = bisect.bisect_left(cmd_t, t - after)
    return i < len(cmd_t) and cmd_t[i] <= t + before


pointer = [e for e in probe if e.get("src") == "pointer"]
acts = []
for i, e in enumerate(pointer):
    if e["type"] != "mouse_down":
        continue
    up = next((q for q in pointer[i + 1:] if q["t"] < e["t"] + 3 and q["type"] == "mouse_up" and q.get("button") == e.get("button")), None)
    human = False
    for j in range(i - 1, -1, -1):
        q = pointer[j]
        if q["t"] < e["t"] - 2:
            break
        if q["type"] == "move_end":
            st = next((x for x in reversed(pointer[:j]) if x["type"] == "move_start"), None)
            human = bool(st and q["t"] - st["t"] > 0.22 and q["t"] > e["t"] - 1.2)
            break
    dist = ((up["x"] - e["x"]) ** 2 + (up["y"] - e["y"]) ** 2) ** 0.5 if up else 0
    a = {"t": e["t"], "kind": "drag" if dist > 10 else "click", "x": e["x"], "y": e["y"], "x2": up["x"] if up else e["x"],
         "y2": up["y"] if up else e["y"], "app": e.get("front_app", ""), "count": 1, "human": human, "button": e.get("button")}
    prev = acts[-1] if acts else None
    if prev and prev["kind"] == "click" and a["kind"] == "click" and a["t"] - prev["t"] < 0.4 and abs(a["x"] - prev["x"]) < 6 and abs(a["y"] - prev["y"]) < 6:
        prev["count"] += 1
        continue
    acts.append(a)
keys = [{"t": e["t"], "kind": "key", "key": e.get("key"), "mods": e.get("mods") or [], "app": e.get("front_app", "")}
        for e in probe if e.get("src") == "keyboard" and e.get("type") == "key_down"]
EDIT = {"Delete", "ForwardDelete", "Left", "Right", "Up", "Down"}
for k in keys:
    k["human"] = k["key"] == "char"
for k in keys:
    if k["key"] in EDIT:
        near = [x for x in keys if abs(x["t"] - k["t"]) <= 2.5 and x["key"] in EDIT]
        if len(near) >= 3:
            for x in near:
                x["human"] = True
acts += keys
acts += [{"t": e["t"], "kind": "app", "app": e.get("app", ""), "human": False} for e in probe if e.get("type") == "app_activated"]
acts.sort(key=lambda a: a["t"])
for a in acts:
    if a.get("human"):
        a["actor"] = "user"
    elif a["kind"] == "key":
        a["actor"] = "skydive" if (in_control(a["t"]) or near_cmd(a["t"], 0.3, 1.0)) else "user"
    else:
        a["actor"] = "skydive" if (near_cmd(a["t"]) or in_control(a["t"])) else "user"
sky_acts = [a for a in acts if a["actor"] == "skydive"]
user_acts = [a for a in acts if a["actor"] == "user"]


def act_text(a):
    if a["kind"] == "click":
        name = {1: "点击", 2: "双击"}.get(a["count"], f"连点 {a['count']} 次")
        if a.get("button") == "right":
            name = "右键" + name
        return f"{name} ({a['x']:.0f}, {a['y']:.0f})" + (f" · {a['app']}" if a.get("app") else "")
    if a["kind"] == "drag":
        return f"拖动 ({a['x']:.0f}, {a['y']:.0f}) → ({a['x2']:.0f}, {a['y2']:.0f})" + (f" · {a['app']}" if a.get("app") else "")
    if a["kind"] == "key":
        return "按键 " + "+".join(list(a["mods"]) + [a["key"] or "?"]) + (f" · {a['app']}" if a.get("app") else "")
    return f"切换到 {a['app']}"


overlays = []
p = SES / "overlay.jsonl"
if p.exists():
    for line in p.read_text(errors="ignore").splitlines():
        try:
            overlays.append(json.loads(line))
        except Exception:
            pass
overlays.sort(key=lambda e: e["t"])


steps = []
for i, c in enumerate(cmds):
    nxt = cmds[i + 1]["t"] if i + 1 < len(cmds) else c["t"] + 5
    res = [x for x in results if c["t"] - 0.05 <= x["t"] < nxt - 0.05]
    if len(res) >= 4:
        kind = f"批量动作（约 {len(res) // 2} 步）"
    elif not res:
        kind = "没有执行结果（可能是等待、观察、说话，或被用户打断）"
    elif c["bytes"] > 480:
        kind = "较长命令（可能是输入文字、画标注或多步操作）"
    else:
        kind = "单步动作"
    sa = [a for a in sky_acts if c["t"] - 0.45 <= a["t"] < nxt - 0.45]
    clicks = sum(a.get("count", 1) for a in sa if a["kind"] == "click")
    if not sa:
        seen = "（无鼠标/按键：可能是输入文字、观察、标注或说话）" if probe else ""
    elif clicks > 1 and all(a["kind"] in ("click", "app") for a in sa):
        apps_ = {a.get("app") for a in sa if a.get("app")}
        seen = f"点击 {clicks} 次" + (" · " + "、".join(sorted(apps_)) if apps_ else "")
    else:
        seen = "；".join(act_text(a) for a in sa[:3]) + (" …" if len(sa) > 3 else "")
    steps.append({"t": c["t"], "item": c["item"].split("/")[-1], "bytes": c["bytes"], "task": (c.get("task_ids") or [None])[0],
                  "n_res": len(res), "lat": (res[0]["t"] - c["t"]) if res else None, "kind": kind, "seen": seen,
                  "exec": (sa[0]["t"] - c["t"]) if sa else None})

r202 = [r["t"] for r in http if r.get("status") == 202]
period = None
if len(r202) >= 4:
    gaps = [b - a for a, b in zip(r202, r202[1:]) if b - a > 5]
    if len(gaps) >= 3:
        period = statistics.median(gaps)

# ------------------------------------------------------------------ report
L = []
w = L.append
w(f"# Skydive 交互分析：{SES.name}")
w("")
w(f"记录时间 {clock(T0)} → {clock(T1)}（{T1 - T0:.0f} 秒）。数据来源：nettop 每秒流量 {len(net)} 行，HTTPS 请求 {len(http)} 个，任务库记录 {len(db)} 条。")
w("下面的“推测”来自时间、大小和状态码；Skydive 的通信内容是加密的，看不到原文。")
w("")
w("## 1. 会话（根据上行流量判断）")
w("")
if sessions:
    for i, s in enumerate(sessions, 1):
        ups = s["ups"]
        w(f"- 会话 {i}：{clock(s['start'])} → {clock(s['end'])}（{s['end'] - s['start']:.0f} 秒），上行平均 {statistics.mean(ups):.0f} kbps，峰值 {max(ups):.0f} kbps。")
    w("")
    w("上行持续不断是因为屏幕视频和麦克风一直在上传；峰值通常出现在切换窗口或画面大幅变化时。")
else:
    w("- 没有发现持续的上行流量，这段时间里可能没有开始语音会话。")
tot_up = sum(x[1] for x in net) / 8 / 1000
tot_dn = sum(x[2] for x in net) / 8 / 1000
w(f"- 全程 🟠 上传约 {tot_up:.1f} MB，🔵 下载约 {tot_dn:.1f} MB。下载远小于上传：服务器只回传命令、少量语音和状态。")
w("")
w("## 2. 你的请求和 Skydive 的任务（任务库，明文）")
w("")
if task_events:
    for e, prev in task_events:
        what = "新建" if prev is None else f"状态变化 {prev.get('state')} → {e.get('state')}"
        if prev is None:
            e = tasks[e["id"]] | {"t": e["t"]} if hasattr(dict, "__or__") else dict(tasks[e["id"]], t=e["t"])
        kind = "子请求" if e.get("hidden") else "任务"
        n = sum(1 for s in steps if s["task"] == e["id"])
        reason = ("/" + e["reason"]) if e.get("reason") else ""
        w(f"- {clock(e['t'])} {kind} {e['id']} {what}：请求「{e.get('request') or ''}」，标题「{e.get('title') or ''}」，状态 {e.get('state')}{reason}，关联命令 {n} 条")
    w("")
    w("“请求”是服务器根据你说的话写的摘要；“子请求”是同一句话里拆出的补充说明。任务从 active 变成 done 表示 Skydive 认为做完了。")
else:
    w("- 这段时间没有任务记录。")
for e in user_texts:
    w(f"- {clock(e['t'])} 用户文字：「{e.get('text')}」")
w("")
w("## 3. 模型命令和执行结果（任务库，密文只看节奏）")
w("")
if steps:
    lats = [s["lat"] for s in steps if s["lat"] is not None]
    rspan = (reasoning[-1]["t"] - reasoning[0]["t"]) if len(reasoning) > 1 else 0
    line = f"共 {len(steps)} 条模型命令、{len(results)} 条执行结果、{len(reasoning)} 个推理块" + (f"（会话中平均每秒 {len(reasoning) / rspan:.1f} 个）。" if rspan else "。")
    if lats:
        line += f"命令发出到第一条结果的中位数 {statistics.median(lats) * 1000:.0f} ms。"
    w(line)
    w("")
    if probe:
        w(f"探针记录到 Skydive 的屏幕动作 {len(sky_acts)} 个（点击 {sum(1 for a in sky_acts if a['kind'] in ('click', 'drag'))}、按键 {sum(1 for a in sky_acts if a['kind'] == 'key')}、切换应用 {sum(1 for a in sky_acts if a['kind'] == 'app')}），另有 {len(user_acts)} 个判断为你自己的操作，已排除。")
        w("")
        w("| 时间 | 命令 | 大小 | 结果数 | 首个结果 | 任务 | 屏幕上的动作（探针） | 推测 |")
        w("| --- | --- | --- | --- | --- | --- | --- | --- |")
    else:
        w("| 时间 | 命令 | 大小 | 结果数 | 首个结果 | 任务 | 推测 |")
        w("| --- | --- | --- | --- | --- | --- | --- |")
    for s in steps:
        lat = "" if s["lat"] is None else "%.0f ms" % (s["lat"] * 1000)
        seen = (s["seen"] + ("（命令后 %.0f ms）" % (s["exec"] * 1000) if s["exec"] is not None else "") + " | ") if probe else ""
        w(f"| {clock(s['t'], True)} | {s['item']} | {s['bytes']} B | {s['n_res']} | {lat} | {s['task'] or ''} | {seen}{s['kind']} |")
    w("")
    w("执行结果通常两条一组（约 470 B 和 430 B），推测一条是动作执行情况、一条是执行后的状态；一条命令带十几条结果，说明模型一次下发了多步操作（例如连续点几个按钮）。")
else:
    w("- 没有模型命令：Skydive 只是在听，或者没有需要动手的任务。")
w("")
ov_errors = [e for e in overlays if e.get("type") == "error"]
overlays = [e for e in overlays if e.get("type") != "error"]
if ov_errors and not overlays:
    w("## 3b. Skydive 显示的浮窗")
    w("")
    w("**没有记录到浮窗：截不到 Skydive 的画布窗口。** 运行 ./sd.sh 的终端程序（Terminal 或 iTerm2）需要“屏幕录制”权限：系统设置 → 隐私与安全性 → 屏幕录制，打开后重启这个终端程序。")
    w("")
if overlays:
    w("## 3b. Skydive 显示的浮窗（截取 Skydive 画布窗口 + 文字识别）")
    w("")
    for e in overlays:
        if e["type"] == "overlay_hidden":
            w(f"- {clock(e['t'], True)} 浮窗消失")
            continue
        before = [c for c in cmds if c["t"] <= e["t"]]
        src = ""
        if before:
            c = before[-1]
            src = f"，在命令 {c['item'].split('/')[-1]}（{c['bytes']} B）之后 {e['t'] - c['t']:.1f} 秒"
        w(f"- {clock(e['t'], True)} 浮窗{'出现' if e['type'] == 'overlay_shown' else '变化'}，位置 ({e['x']:.0f}, {e['y']:.0f})，大小 {e['w']:.0f}×{e['h']:.0f}{src}：")
        for ln in (e.get("text") or "（没有文字，可能是标注线条或高亮框）").splitlines():
            w(f"    > {ln}")
        if e.get("image"):
            w(f"    截图：{e['image']}")
    w("")
    w("浮窗是 Skydive 画在一块透明全屏画布上的，不是单独的窗口；这里通过只截这块画布来读出内容，所以截图里只有 Skydive 自己画的东西。检测间隔约 1 秒，文字识别偶尔会有个别字母错误。")
    w("")
# Skydive's own UDP sockets (from lsof snapshots) and per-connection traffic (nettop flows)
sky_ports = set()
p = SES / "skydive_udp.log"
if p.exists():
    for line in p.read_text(errors="ignore").splitlines():
        m = re.search(r":(\d+)$", line.strip())
        if m and not line.startswith("##"):
            sky_ports.add(int(m.group(1)))
flows = collections.defaultdict(lambda: [0, 0, 0])  # in, out, active seconds
p = SES / "flows.raw.csv"
if p.exists():
    seen_first = set()
    for line in p.read_text(errors="ignore").splitlines():
        parts = line.replace("\r", "").split(",")
        if len(parts) < 4 or not re.match(r"\d\d:\d\d:\d\d", parts[0]) or parts[1].startswith("Skydive."):
            continue
        name = parts[1]
        if name not in seen_first:  # first sample of each flow is cumulative
            seen_first.add(name)
            continue
        try:
            bi, bo = int(parts[2] or 0), int(parts[3] or 0)
        except ValueError:
            continue
        f = flows[name]
        f[0] += bi; f[1] += bo; f[2] += 1 if (bi or bo) else 0
if flows:
    w("## 3c. Skydive 每个连接的流量（nettop，按连接区分）")
    w("")
    w("| 连接 | 类型（推测） | 🟠 上行 | 🔵 下行 | 有流量的秒数 |")
    w("| --- | --- | --- | --- | --- |")
    for name, (bi, bo, act) in sorted(flows.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
        if bi + bo == 0:
            continue
        kind = "WebRTC：屏幕视频、麦克风、语音、DataChannel" if name.startswith("udp") else ("HTTPS（经公司隧道 utun）" if "6.6." in name or ":443" in name else "其他 TCP")
        w(f"| {BT}{name}{BT} | {kind} | {bo / 1024:.0f} KB | {bi / 1024:.0f} KB | {act} |")
    w("")
    w("nettop 在系统内核里按 socket 统计，不受网络扩展转发的影响，所以这里能把 WebRTC 和 HTTPS 的流量分开。")
    w("")

caps = []
for name, what in [("media.pcap", "WebRTC 的 UDP 包（STUN / DTLS / 音视频 / DataChannel）"), ("tls.pcap", "HTTPS 握手包（含域名 SNI，包括本机其他应用）")]:
    f = SES / name
    if f.exists():
        data = f.read_bytes()
        order = "little" if data[:4] == bytes.fromhex("d4c3b2a1") else "big"
        n, off = 0, 24
        while off + 16 <= len(data):
            off += 16 + int.from_bytes(data[off + 8:off + 12], order)
            n += 1
        caps.append((name, what, n, len(data)))
def pcap_ports(path):
    """Count packets per UDP port in a pcap (headers only)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pcap_explain", str(Path(__file__).with_name("pcap_explain.py")))
    pe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pe)
    c = collections.Counter()
    for ts, lt, raw, orig in pe.read_packets(str(path)):
        q = pe.parse_ip(lt, raw)
        if q and q[0] == "udp":
            c[q[2]] += 1
            c[q[4]] += 1
    return c


if caps:
    w("## 3d. 抓包文件（先保存，暂不解析）")
    w("")
    for name, what, n, size in caps:
        w(f"- {BT}{name}{BT}：{what}，{n} 个包，{size / 1024:.0f} KB。")
    w("")
    if sky_ports and any(c[0] == "media.pcap" for c in caps):
        hits = sum(v for k, v in pcap_ports(SES / "media.pcap").items() if k in sky_ports)
        plist = " ".join(str(x) for x in sorted(sky_ports))
        if hits:
            w(f"其中 {hits} 个包属于 Skydive 的 UDP 端口。在 Wireshark 里用这个过滤条件只看 Skydive：{BT}udp.port in {{{plist}}}{BT}")
        else:
            w(f"**media.pcap 里没有 Skydive 的 WebRTC 包。** Skydive 这次用的 UDP 端口是 {plist}，nettop 显示这些端口有流量，但网卡上抓不到。"
              "原因是本机的 Microsoft Global Secure Access 网络扩展在数据到达网卡之前接管了 Skydive 的连接，再通过自己的加密隧道发出（抓包里那些 UDP 443 的大流量就是隧道）。"
              "所以在这台 Mac 上，WebRTC 只能看上面 3c 节的按连接流量；tls.pcap 里的 HTTPS 握手不受影响。")
        w("")
    w(f"需要时运行 {BT}./sd.sh explain {SES}/media.pcap{BT} 解释包结构，或直接用 Wireshark 打开。")
    w("")
w("## 4. HTTPS 请求（系统日志，URL 被隐藏）")
w("")
if http:
    w("| 时间 | 请求体 | 状态 | 发/收字节 | 用时 | 连接 | 推测 |")
    w("| --- | --- | --- | --- | --- | --- | --- |")
    for r in http:
        conn = "#" + str(r.get("conn", "?")) + ("" if r.get("reused", True) else " 新建")
        w(f"| {clock(r['t'], True)} | {r.get('body_kind', '?')} {r.get('body', 0)} B | {r.get('status', '?')} | {r.get('req_bytes', '?')} / {r.get('resp_bytes', '?')} | {r.get('ms', '?')} ms | {conn} | {guess_http(r)} |")
    w("")
    by = collections.Counter(str(r.get("status")) for r in http)
    w("状态码分布：" + "，".join(f"{k}×{v}" for k, v in sorted(by.items())) + "。")
    if period:
        w(f"202 上报大约每 {period:.0f} 秒出现一次，像是定时上报。")
    new = [r for r in http if r.get("reused") is False]
    if new:
        w(f"新建连接 {len(new)} 次，时间在 " + "、".join(sorted({clock(r['t']) for r in new})[:6]) + "；之后的请求复用这些 HTTP/2 连接。")
else:
    w("- 没有记录到 HTTPS 请求。")
w("")
w("## 5. 合并时间线（关键事件）")
w("")
events = []
for s in sessions:
    events.append((s["start"], "流量", "会话开始：上行持续超过 30 kbps（屏幕视频和麦克风开始上传）"))
    events.append((s["end"], "流量", "会话结束：上行回落"))
for r in http:
    events.append((r["t"], "HTTP", f"{r.get('body_kind', '?')} {r.get('body', 0)} B → {r.get('status', '?')}，收 {r.get('resp_bytes', '?')} B：{guess_http(r)}"))
for e, prev in task_events:
    final = tasks[e["id"]]
    if prev is None:
        events.append((e["t"], "任务", f"新建 {e['id']}{'（子请求）' if final.get('hidden') else ''}「{final.get('request') or ''}」"))
    elif e.get("state") != "done":
        events.append((e["t"], "任务", f"{e['id']} 状态 {prev.get('state')} → {e.get('state')}"))
for t, e in task_done:
    events.append((t, "任务", f"完成 {e['id']}「{e.get('title') or e.get('request') or ''}」{('/' + e['reason']) if e.get('reason') else ''}"))
for s in steps:
    events.append((s["t"], "命令", f"{s['item']} {s['bytes']} B → {s['n_res']} 条结果：{s['kind']}"))
for e in user_texts:
    events.append((e["t"], "文字", e.get("text") or ""))
for a in sky_acts:
    events.append((a["t"], "动作", act_text(a)))
for e in overlays:
    if e["type"] == "overlay_hidden":
        events.append((e["t"], "浮窗", "消失"))
    else:
        events.append((e["t"], "浮窗", ("出现：" if e["type"] == "overlay_shown" else "变化：") + ((e.get("text") or "").replace("\n", " / ") or "（无文字）")))
events.sort(key=lambda x: x[0])
with open(SES / "timeline.csv", "w", newline="", encoding="utf-8") as f:
    cw = csv.writer(f)
    cw.writerow(["time", "source", "event", "up_kbps", "down_kbps"])
    for t, src, txt in events:
        n = net_at(t)
        cw.writerow([clock(t, True), src, txt, "%.0f" % n[1] if n else "", "%.0f" % n[2] if n else ""])
for t, src, txt in events[:400]:
    n = net_at(t)
    w(f"- {BT}{clock(t, True)}{BT} **{src}** {txt}" + (f"（🟠 上行 {n[1]:.0f} · 🔵 下行 {n[2]:.0f} kbps）" if n else ""))
if len(events) > 400:
    w(f"- ……其余 {len(events) - 400} 条见 timeline.csv")
w("")
w("## 6. 怎么读这份报告")
w("")
w("一次典型交互的顺序是：会话开始（流量上升、几条新建的 HTTPS 连接）→ 你说话 → 任务库出现新任务 → 几百毫秒内出现第一条模型命令 → 命令和执行结果交替出现，屏幕上 Skydive 在点击或输入 → 任务变成 done → 你结束会话，流量回落、再有几条上报请求。")
report = "\n".join(L) + "\n"
(SES / "report.md").write_text(report, encoding="utf-8")


# ------------------------------------------------------------------ HTML report with colours and a traffic chart
def esc(x):
    return str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


UP, DN = "#f28c28", "#2f7de1"
SRC_COLOR = {"流量": "#6b7280", "HTTP": "#6b7280", "任务": "#e5484d", "命令": "#b7791f", "文字": "#7c3aed", "动作": "#059669", "浮窗": "#0891b2"}
Wd, Hd, PL, PR, PT, PB = 1100, 300, 60, 20, 30, 40
t_lo, t_hi = T0, max(T1, T0 + 1)
peak = max([max(u, d) for _, u, d in net] + [100])
X = lambda t: PL + (t - t_lo) / (t_hi - t_lo) * (Wd - PL - PR)
Y = lambda v: PT + (1 - v / peak) * (Hd - PT - PB)
svg = [f'<svg viewBox="0 0 {Wd} {Hd}" width="100%" xmlns="http://www.w3.org/2000/svg" font-family="-apple-system,PingFang SC,sans-serif" font-size="11">']
for k in range(5):
    v = peak * k / 4
    svg.append(f'<line x1="{PL}" x2="{Wd-PR}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#eee"/><text x="{PL-6}" y="{Y(v)+4:.1f}" text-anchor="end" fill="#888">{v:.0f}</text>')
step = max(1, int((t_hi - t_lo) / 10))
tt = int(t_lo)
while tt <= t_hi:
    svg.append(f'<text x="{X(tt):.1f}" y="{Hd-PB+16}" text-anchor="middle" fill="#888">{clock(tt)}</text>')
    tt += step
for s_ in sessions:
    svg.append(f'<rect x="{X(s_["start"]):.1f}" y="{PT}" width="{max(1, X(s_["end"]) - X(s_["start"])):.1f}" height="{Hd-PT-PB}" fill="#f3f4f6"/>')
if net:
    pts = " ".join(f"{X(t):.1f},{Y(u):.1f}" for t, u, d in net)
    svg.append(f'<polygon points="{X(net[0][0]):.1f},{Y(0):.1f} {pts} {X(net[-1][0]):.1f},{Y(0):.1f}" fill="{UP}" fill-opacity="0.25" stroke="none"/>')
    svg.append(f'<polyline points="{pts}" fill="none" stroke="{UP}" stroke-width="2"/>')
    svg.append('<polyline points="' + " ".join(f"{X(t):.1f},{Y(d):.1f}" for t, u, d in net) + f'" fill="none" stroke="{DN}" stroke-width="2"/>')
for r in http:
    svg.append(f'<line x1="{X(r["t"]):.1f}" x2="{X(r["t"]):.1f}" y1="{Hd-PB}" y2="{Hd-PB-10}" stroke="#6b7280" stroke-width="2"><title>HTTP {r.get("status")} {clock(r["t"], True)}</title></line>')
for s_ in steps:
    svg.append(f'<line x1="{X(s_["t"]):.1f}" x2="{X(s_["t"]):.1f}" y1="{PT}" y2="{PT+10}" stroke="#b7791f" stroke-width="2"><title>命令 {s_["item"]} {clock(s_["t"], True)}</title></line>')
for e in overlays:
    if e["type"] != "overlay_hidden":
        svg.append(f'<rect x="{X(e["t"]) - 4:.1f}" y="{PT+24}" width="8" height="8" fill="#0891b2"><title>浮窗 {clock(e["t"], True)}：{esc((e.get("text") or "").splitlines()[0] if e.get("text") else "")}</title></rect>')
for a in sky_acts:
    svg.append(f'<circle cx="{X(a["t"]):.1f}" cy="{PT+16}" r="3.5" fill="#059669"><title>{esc(act_text(a))} {clock(a["t"], True)}</title></circle>')
for e, prev in task_events:
    if prev is None:
        x = X(e["t"])
        svg.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{PT}" y2="{Hd-PB}" stroke="#e5484d" stroke-dasharray="4 3"/><text x="{x+3:.1f}" y="{PT-6}" fill="#e5484d">任务 {e["id"]}</text>')
svg.append(f'<text x="{Wd-PR}" y="16" text-anchor="end"><tspan fill="{UP}">■ 上行</tspan>  <tspan fill="{DN}">■ 下行</tspan>  <tspan fill="#b7791f">▮ 命令</tspan>  <tspan fill="#059669">● 动作</tspan>  <tspan fill="#0891b2">■ 浮窗</tspan>  <tspan fill="#6b7280">▮ HTTPS</tspan>  <tspan fill="#e5484d">┆ 新任务</tspan>  （kbps）</text>')
svg.append("</svg>")

rows = []
for t, src, txt in events:
    n = net_at(t)
    up = f"{n[1]:.0f}" if n else ""
    dn = f"{n[2]:.0f}" if n else ""
    upw = min(100, (n[1] / peak * 100)) if n else 0
    dnw = min(100, (n[2] / peak * 100)) if n else 0
    rows.append(f'<tr><td class="t">{clock(t, True)}</td><td><span class="src" style="background:{SRC_COLOR.get(src, "#666")}">{esc(src)}</span></td><td>{esc(txt)}</td>'
                f'<td class="num up"><div class="bar" style="width:{upw:.0f}%;background:{UP}"></div><span>{up}</span></td>'
                f'<td class="num dn"><div class="bar" style="width:{dnw:.0f}%;background:{DN}"></div><span>{dn}</span></td></tr>')
html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>Skydive 交互分析 {esc(SES.name)}</title>
<style>
body{{font:14px/1.5 -apple-system,"PingFang SC",sans-serif;margin:24px auto;max-width:1160px;color:#1f2937}}
h1{{font-size:20px}} h2{{font-size:16px;margin-top:28px}}
.up{{color:{UP}}} .dn{{color:{DN}}}
table{{border-collapse:collapse;width:100%}} td,th{{padding:4px 8px;border-bottom:1px solid #eee;vertical-align:top}}
th{{text-align:left;color:#6b7280;font-weight:600}}
td.t{{font-family:ui-monospace,Menlo,monospace;white-space:nowrap;color:#374151}}
.src{{color:#fff;border-radius:4px;padding:1px 6px;font-size:12px;white-space:nowrap}}
td.num{{position:relative;width:90px;text-align:right;font-family:ui-monospace,Menlo,monospace;font-weight:600}}
td.num .bar{{position:absolute;left:0;top:6px;bottom:6px;opacity:.18;border-radius:3px}}
td.num span{{position:relative}}
.note{{color:#6b7280}}
</style></head><body>
<h1>Skydive 交互分析：{esc(SES.name)}</h1>
<p>{clock(T0)} → {clock(T1)}（{T1 - T0:.0f} 秒）· <b class="up">上行合计 {tot_up:.1f} MB</b> · <b class="dn">下行合计 {tot_dn:.1f} MB</b> · 命令 {len(steps)} 条 · HTTPS {len(http)} 个</p>
<h2>每秒流量</h2>
{"".join(svg)}
<p class="note">灰色底色是根据上行判断的会话时段。上行（橙）持续不断是屏幕视频和麦克风；下行（蓝）升高通常是服务器在传语音或会话配置。鼠标悬停在刻度上可以看时间。</p>
<h2>合并时间线</h2>
<table><tr><th>时间</th><th>来源</th><th>事件（推测）</th><th class="up">上行 kbps</th><th class="dn">下行 kbps</th></tr>
{"".join(rows)}
</table>
<p class="note">完整文字报告见 report.md；事件类型是根据时间、大小和状态码推测的，通信内容本身是加密的。</p>
</body></html>"""
(SES / "report.html").write_text(html, encoding="utf-8")
print(report)
print(f"已保存：{SES / 'report.md'}，{SES / 'report.html'}，{SES / 'timeline.csv'}")
