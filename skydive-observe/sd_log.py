#!/usr/bin/env python3
"""Make Skydive's unified log readable. Reads 'log stream --style compact' lines on stdin.

    log stream --style compact --predicate 'process == "Skydive" AND subsystem == "com.apple.CFNetwork"' | python3 sd_log.py http
    log stream --style compact --predicate 'process == "Skydive"' | python3 sd_log.py media
"""
import re
import signal
import sys

signal.signal(signal.SIGPIPE, signal.SIG_DFL)
MODE = sys.argv[1] if len(sys.argv) > 1 else "http"
TS = re.compile(r"^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d\.\d+)")
TASK = re.compile(r"Task <([0-9A-F]{8})[^>]*>\.<(\d+)>")
RATE = re.compile(r"VCPRateControlSession \((0x[0-9a-f]+)\) \((\d+)x(\d+)\): input_fps=([\d.]+), enc_fps=([\d.]+).*?, (\d+)/(\d+)(?:, enc_time=([\d.]+))?")
shots = {"n": 0, "sec": None}
last_enc = {}


def out(s):
    print(s, flush=True)


def http(ts, line):
    m = TASK.search(line)
    if not m:
        return
    tid = m.group(1)[:4] + "." + m.group(2)
    if "sent request, body" in line:
        body = line.split("body", 1)[1].split()
        size = body[1] if len(body) > 1 else "0"
        out(f"{ts}  -> 请求  task {tid:<9} 请求体 {size:>6} B")
    elif "summary for task" in line:
        f = dict(re.findall(r"(\w+)=([^,}]+)", line))
        reuse = "复用连接" if f.get("reused") == "1" else f"新连接 TCP {f.get('connect_duration_ms', '?')}ms TLS {f.get('secure_connection_duration_ms', '?')}ms"
        proto = f.get("protocol", "").strip('"') or "h2"
        out(f"{ts}  <- 响应  task {tid:<9} HTTP {f.get('response_status', '?')}  {proto}  "
            f"发 {f.get('request_bytes', '?')} B / 收 {f.get('response_bytes', '?')} B  用时 {f.get('transaction_duration_ms', '?')} ms  conn#{f.get('connection', '?')} {reuse}")
    elif "finished with error" in line:
        out(f"{ts}  !! 失败  task {tid}  {line.split(']', 1)[-1].strip()[:140]}")


def media(ts, line):
    sec = ts[:8]
    if "captureScreenshot:withRect" in line:
        if shots["sec"] not in (None, sec):
            out(f"{shots['sec']}      截屏调用 {shots['n']} 次/秒")
            shots["n"] = 0
        shots["sec"] = sec
        shots["n"] += 1
    elif "RPDaemonProxy startCapture:" in line:
        out(f"{ts}  >> 屏幕视频流开始（ScreenCaptureKit）")
    elif "RPDaemonProxy stop:transactionID" in line:
        out(f"{ts}  [] 屏幕视频流停止")
    else:
        r = RATE.search(line)
        if r:
            enc, w, h, inp, encf, actual, target, enc_ms = r.groups()
            if float(encf) == 0 and last_enc.get(enc, 0) == 0:
                return
            last_enc[enc] = float(encf)
            out(f"{ts}  H.264 编码器 {enc[-4:]} {w}x{h}  {float(encf):5.1f} fps  实际 {int(actual) / 1000:7.1f} kbps / 目标 {int(target) / 1000:6.1f} kbps  单帧编码 {enc_ms or '?'} ms")


def run():
  for line in sys.stdin:
    m = TS.match(line)
    if not m:
        continue
    ts = m.group(1)[:12]
    try:
        (http if MODE == "http" else media)(ts, line)
    except Exception as e:
        out(f"(无法解析一行: {e})")


try:
    run()
except KeyboardInterrupt:
    pass

