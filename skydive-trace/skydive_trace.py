#!/usr/bin/env python3
"""Skydive Trace - local recorder and web UI for watching what the Skydive client does.

Run:   python3 skydive_trace.py serve [--port 8765] [--no-record] [--no-frames]
Import a past time window (DB history + unified log, plus optional legacy monitor folder):
       python3 skydive_trace.py import --start "2026-12-18 14:57:50" --end "2026-12-18 14:58:30" --name calc

Everything stays on this Mac. The recorder reads:
  * the Skydive task database (copied read-only):   tasks, history_items (kind/time/size; payloads are encrypted)
  * the unified log of the Skydive process:          screenshots, capture streams, H.264 encoder stats
  * nettop:                                          per-second upload / download of the Skydive process
  * probe/sdprobe (native helper):                   pointer, clicks, keys, front app, Skydive overlay windows
  * screencapture:                                   downscaled frames of the display Skydive is acting on
"""
import argparse
import datetime as dt
import glob
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
RUNS = ROOT / "runs"
PROBE = ROOT / "probe" / "sdprobe"
SKY_TASKS = Path.home() / "Library/Application Support/com.openai.sky.dive/Tasks"

TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)")
RATE = re.compile(
    r"VCPRateControlSession \((0x[0-9a-f]+)\) \((\d+)x(\d+)\): input_fps=([\d.]+), enc_fps=([\d.]+), "
    r"tx_fps=([\d.]+), idr_fps=([\d.]+).*?bit_rate \(video/target\)=[-\d.]+/[-\d.]+, (\d+)/(\d+)(?:, enc_time=([\d.]+))?"
)


def log_ts(s):
    return dt.datetime.strptime(s[:26], "%Y-%m-%d %H:%M:%S.%f").timestamp()


def slug(s):
    return re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "-", s).strip("-")[:40]


def skydive_pid():
    try:
        out = subprocess.run(["/usr/bin/pgrep", "-x", "Skydive"], capture_output=True, text=True, timeout=3).stdout.split()
        return int(out[0]) if out else None
    except Exception:
        return None


# --------------------------------------------------------------------------------------------- recorder
class Run:
    def __init__(self, name="", kind="live", run_id=None):
        self.id = run_id or (time.strftime("%Y%m%d-%H%M%S") + (f"-{slug(name)}" if name else ""))
        self.dir = RUNS / self.id
        (self.dir / "frames").mkdir(parents=True, exist_ok=True)
        self.f = open(self.dir / "events.jsonl", "a", buffering=1, encoding="utf-8")
        self.lock = threading.Lock()
        self.seq = 0
        self.events = []
        self.subs = []
        self.meta = {"id": self.id, "name": name, "kind": kind, "started": time.time(), "ended": None}
        self.save_meta()

    def save_meta(self):
        (self.dir / "meta.json").write_text(json.dumps(self.meta, ensure_ascii=False, indent=1), encoding="utf-8")

    def emit(self, ev):
        with self.lock:
            self.seq += 1
            ev["seq"] = self.seq
            ev.setdefault("t", time.time())
            line = json.dumps(ev, ensure_ascii=False)
            self.f.write(line + "\n")
            self.events.append(ev)
            for q in list(self.subs):
                try:
                    q.put_nowait(line)
                except queue.Full:
                    pass

    def close(self):
        self.meta["ended"] = self.meta.get("ended") or time.time()
        self.meta["events"] = self.seq
        self.save_meta()
        for q in list(self.subs):
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        self.f.close()


# --------------------------------------------------------------------------------------------- sources
class Source(threading.Thread):
    name_ = "source"

    def __init__(self, rec):
        super().__init__(daemon=True)
        self.rec = rec
        self.stop_ev = threading.Event()
        self.proc = None
        self.status = "starting"
        self.error = ""

    def stop(self):
        self.stop_ev.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def run(self):
        while not self.stop_ev.is_set():
            try:
                self.status = "running"
                self.loop()
            except Exception as e:  # keep the recorder alive
                self.status = "error"
                self.error = str(e)[:200]
            if self.stop_ev.wait(2.0):
                break
        self.status = "stopped"


class DBSource(Source):
    """Polls a read-only copy of the Skydive task database."""
    name_ = "db"

    def __init__(self, rec, since):
        super().__init__(rec)
        self.since = since
        self.seen = {}
        self.tasks = {}
        self.session = None
        self.tmp = Path(tempfile.mkdtemp(prefix="sdtrace-db-"))

    @staticmethod
    def find_db():
        dbs = glob.glob(str(SKY_TASKS / "*" / "primary.sqlite3"))
        if not dbs:
            return None

        def mtime(p):
            return max(os.path.getmtime(x) for x in [p, p + "-wal"] if os.path.exists(x))
        return max(dbs, key=mtime)

    def snapshot(self):
        src = self.find_db()
        if not src:
            raise RuntimeError("Skydive database not found")
        for suffix in ["", "-wal", "-shm"]:
            p = src + suffix
            dst = self.tmp / ("primary.sqlite3" + suffix)
            if os.path.exists(p):
                shutil.copyfile(p, dst)
            elif dst.exists():
                dst.unlink()
        return sqlite3.connect(str(self.tmp / "primary.sqlite3"))

    def loop(self):
        while not self.stop_ev.is_set():
            self.poll_once()
            self.stop_ev.wait(0.4)

    def poll_once(self, until=None):
        con = self.snapshot()
        try:
            q = "select id, kind, created, record from history_items where created >= ?"
            args = [self.since - 3]
            if until:
                q += " and created <= ?"
                args.append(until)
            rows = con.execute(q + " order by created, id", args).fetchall()
            now = time.time()
            for item_id, kind, created, record in rows:
                if item_id in self.seen or created < self.since:
                    continue
                self.seen[item_id] = created
                rec = record.decode("utf-8", "replace") if isinstance(record, bytes) else (record or "")
                ev = {"src": "db", "type": kind, "t": created, "item": item_id, "bytes": len(rec)}
                m = re.match(r"session(\d+)/window(\d+)/item(\d+)", item_id)
                if m:
                    ev["session"], ev["n"] = int(m.group(1)), int(m.group(3))
                try:
                    j = json.loads(rec)
                    ev["task_ids"] = j.get("task_ids", [])
                    if kind == "user_text":
                        ev["text"] = j.get("text", "")
                    if "ciphertext" in j:
                        ev["cipher_bytes"] = len(j["ciphertext"])
                except Exception:
                    pass
                self.rec.emit(ev)
            # forget old ids
            if len(self.seen) > 20000:
                cut = now - 600
                self.seen = {k: v for k, v in self.seen.items() if v > cut}
            for tid, record in con.execute("select id, record from tasks"):
                rec = record.decode("utf-8", "replace") if isinstance(record, bytes) else record
                if self.tasks.get(tid) == rec:
                    continue
                self.tasks[tid] = rec
                try:
                    j = json.loads(rec)
                except Exception:
                    continue
                changed = j.get("changed") or j.get("created") or 0
                if changed < self.since - 1 or (until and (j.get("created") or 0) > until):
                    continue
                keep = {k: j.get(k) for k in ["id", "title", "request", "state", "reason", "source", "hidden",
                                               "created", "activated", "deactivated", "changed"] if k in j}
                self.rec.emit({"src": "db", "type": "task", "t": changed, **keep})
            row = con.execute("select number, activity from history_session").fetchone()
            if row and row[0] != self.session:
                if self.session is not None or until:
                    self.rec.emit({"src": "db", "type": "history_session", "session": row[0]})
                self.session = row[0]
        finally:
            con.close()


def parse_log_line(line, enc_state):
    m = TS.match(line)
    if not m:
        return None
    t = log_ts(m.group(1))
    if "captureScreenshot:withRect" in line:
        return {"src": "capture", "type": "screenshot", "t": t}
    if "RPDaemonProxy startCapture:" in line:
        return {"src": "capture", "type": "stream_start", "t": t}
    if "RPDaemonProxy stop:transactionID" in line:
        return {"src": "capture", "type": "stream_stop", "t": t}
    r = RATE.search(line)
    if r:
        enc, w, h, inp, encf, tx, idr, actual, target, enc_ms = r.groups()
        encf = float(encf)
        was = enc_state.get(enc, 0)
        enc_state[enc] = encf
        if encf == 0 and was == 0:
            return None
        return {"src": "video", "type": "encoder", "t": t, "enc": enc, "w": int(w), "h": int(h),
                "input_fps": float(inp), "enc_fps": encf, "tx_fps": float(tx), "idr_fps": float(idr),
                "kbps": round(int(actual) / 1000, 1), "target_kbps": round(int(target) / 1000, 1),
                "enc_ms": float(enc_ms) if enc_ms else None}
    return None


LOG_FILTER = r"VCPRateControlSession \(|captureScreenshot:withRect|RPDaemonProxy startCapture:|RPDaemonProxy stop:transactionID"


class LogSource(Source):
    name_ = "log"

    def loop(self):
        enc_state = {}
        self.proc = subprocess.Popen(
            ["/usr/bin/log", "stream", "--style", "compact", "--level", "info", "--predicate", 'process == "Skydive"'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1, errors="replace")
        pat = re.compile(LOG_FILTER)
        for line in self.proc.stdout:
            if self.stop_ev.is_set():
                break
            if not pat.search(line):
                continue
            ev = parse_log_line(line, enc_state)
            if ev:
                self.rec.emit(ev)
        if not self.stop_ev.is_set():
            raise RuntimeError("log stream exited (needs to run outside the sandbox / as an admin user)")


class NetSource(Source):
    name_ = "net"

    def loop(self):
        pid = skydive_pid()
        if not pid:
            self.status = "waiting for Skydive"
            self.stop_ev.wait(3)
            return
        cmd = ["/usr/bin/script", "-q", "/dev/null", "/usr/bin/nettop", "-P", "-d", "-n", "-s", "1", "-L", "0",
               "-p", str(pid), "-J", "time,bytes_in,bytes_out"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                     errors="replace")
        first = True
        for line in self.proc.stdout:
            if self.stop_ev.is_set():
                break
            parts = line.strip().split(",")
            if len(parts) < 4 or not parts[1].startswith("Skydive."):
                continue
            if first:  # first sample is cumulative
                first = False
                continue
            try:
                bi, bo = int(parts[2] or 0), int(parts[3] or 0)
            except ValueError:
                continue
            self.rec.emit({"src": "net", "type": "net", "down_kbps": round(bi * 8 / 1000, 1),
                           "up_kbps": round(bo * 8 / 1000, 1)})


class ProbeSource(Source):
    """Runs the native helper and triggers frame captures around Skydive actions."""
    name_ = "probe"

    def __init__(self, rec, frames):
        super().__init__(rec)
        self.frames = frames

    def loop(self):
        if not PROBE.exists():
            raise RuntimeError("probe/sdprobe is missing - run probe/build.sh")
        self.proc = subprocess.Popen([str(PROBE)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                     bufsize=1, errors="replace")
        for line in self.proc.stdout:
            if self.stop_ev.is_set():
                break
            try:
                ev = json.loads(line)
            except Exception:
                continue
            self.rec.emit(ev)
            if self.frames:
                self.frames.observe(ev)


class FrameSource(Source):
    """Captures downscaled JPEG frames of the display Skydive is working on.

    - every second while Skydive's control overlay is up (or Skydive just issued a command)
    - ~0.3 s after each click / key press / app switch during that time
    """
    name_ = "frames"

    def __init__(self, rec, width=1280):
        super().__init__(rec)
        self.width = width
        self.screens = []
        self.control = set()
        self.last_point = None
        self.pending = queue.Queue(maxsize=4)
        self.last_capture = 0
        self.last_activity = 0

    def observe(self, ev):
        src, typ = ev.get("src"), ev.get("type")
        if typ == "screen":
            self.screens = [s for s in self.screens if s["index"] != ev["index"]] + [ev]
        elif src == "overlay":
            big = ev.get("w", 0) >= 600 and ev.get("h", 0) >= 400 and not ev.get("name") and ev.get("layer", 0) >= 106
            if big and typ in ("window_shown", "window_changed"):
                self.control.add(ev["wid"])
                self.last_point = (ev["x"] + ev["w"] / 2, ev["y"] + ev["h"] / 2)
            elif typ == "window_hidden":
                self.control.discard(ev.get("wid"))
        elif self.active() and ((src == "pointer" and typ == "mouse_down") or src == "keyboard" or typ == "app_activated"):
            if "x" in ev:
                self.last_point = (ev["x"], ev["y"])
            self.request(f"after {typ}", delay=0.3)

    def note_db(self, ev):
        if ev.get("type") in ("command", "command_result"):
            self.last_activity = time.time()

    def active(self):
        return bool(self.control) or time.time() - self.last_activity < 4

    def request(self, reason, delay=0.0):
        try:
            self.pending.put_nowait((time.time() + delay, reason))
        except queue.Full:
            pass

    def screen_for(self, pt):
        if not self.screens:
            return None
        if pt:
            for s in self.screens:
                if s["x"] <= pt[0] < s["x"] + s["w"] and s["y"] <= pt[1] < s["y"] + s["h"]:
                    return s
        return next((s for s in self.screens if s.get("main")), self.screens[0])

    def capture(self, reason):
        s = self.screen_for(self.last_point)
        if not s:
            return
        t = time.time()
        name = f"{int(t * 1000)}.jpg"
        path = self.rec.dir / "frames" / name
        rect = [int(s["x"]), int(s["y"]), int(s["w"]), int(s["h"])]
        r = subprocess.run(["/usr/sbin/screencapture", "-x", "-t", "jpg", "-R" + ",".join(map(str, rect)), str(path)],
                           capture_output=True, timeout=10)
        if r.returncode != 0 or not path.exists():
            self.error = "screencapture failed (Screen Recording permission?)"
            return
        subprocess.run(["/usr/bin/sips", "-Z", str(self.width), "-s", "formatOptions", "70", str(path)],
                       capture_output=True, timeout=10)
        self.last_capture = time.time()
        self.rec.emit({"src": "frame", "type": "frame", "t": t, "file": f"frames/{name}", "rect": rect,
                       "reason": reason})

    def loop(self):
        while not self.stop_ev.is_set():
            try:
                due, reason = self.pending.get(timeout=0.2)
                wait = due - time.time()
                if wait > 0:
                    self.stop_ev.wait(wait)
                # drop requests that piled up while we were capturing
                while not self.pending.empty():
                    try:
                        self.pending.get_nowait()
                    except queue.Empty:
                        break
                self.capture(reason)
            except queue.Empty:
                if self.active() and time.time() - self.last_capture >= 1.0:
                    self.capture("periodic")


class FanOut:
    """Lets the frame source see DB events without coupling the sources."""

    def __init__(self, rec, frames):
        self.rec, self.frames = rec, frames

    def emit(self, ev):
        self.rec.emit(ev)
        if self.frames:
            self.frames.note_db(ev)

    def __getattr__(self, k):
        return getattr(self.rec, k)


class Recording:
    def __init__(self, name="", frames=True):
        self.run = Run(name)
        self.frames = FrameSource(self.run) if frames else None
        self.sources = [DBSource(FanOut(self.run, self.frames), since=time.time()), LogSource(self.run),
                        NetSource(self.run), ProbeSource(self.run, self.frames)]
        if self.frames:
            self.sources.append(self.frames)
        for s in self.sources:
            s.start()

    def status(self):
        return {s.name_: {"status": s.status, "error": s.error} for s in self.sources}

    def stop(self):
        for s in self.sources:
            s.stop()
        self.run.close()


# --------------------------------------------------------------------------------------------- import
def import_window(start, end, name="", legacy=None, probe_file=None):
    run = Run(name or "import", kind="import")
    run.meta.update({"window": [start, end], "legacy": str(legacy) if legacy else None})
    events = []

    class Collect:
        def emit(self, ev):
            events.append(ev)
    db = DBSource(Collect(), since=start)
    db.poll_once(until=end)
    out = subprocess.run(["/usr/bin/log", "show", "--style", "compact", "--info",
                          "--start", dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d %H:%M:%S"),
                          "--end", dt.datetime.fromtimestamp(end).strftime("%Y-%m-%d %H:%M:%S"),
                          "--predicate", 'process == "Skydive"'], capture_output=True, text=True, errors="replace")
    enc = {}
    pat = re.compile(LOG_FILTER)
    for line in out.stdout.splitlines():
        if pat.search(line):
            ev = parse_log_line(line, enc)
            if ev:
                events.append(ev)
    if legacy:
        legacy = Path(legacy)
        day = dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d")
        npath = legacy / "nettop_process.csv"
        if npath.exists():
            first = True
            for line in npath.read_text(errors="ignore").splitlines():
                p = line.split(",")
                if len(p) < 4 or not p[1].startswith("Skydive."):
                    continue
                if first:
                    first = False
                    continue
                t = dt.datetime.strptime(f"{day} {p[0]}", "%Y-%m-%d %H:%M:%S.%f").timestamp()
                if start <= t <= end:
                    events.append({"src": "net", "type": "net", "t": t, "down_kbps": round(int(p[2] or 0) * 8 / 1000, 1),
                                   "up_kbps": round(int(p[3] or 0) * 8 / 1000, 1)})
        mpath = legacy / "markers.tsv"
        if mpath.exists():
            for line in mpath.read_text().splitlines():
                ts, label = line.split("\t", 1)
                events.append({"src": "marker", "type": "marker", "t": dt.datetime.fromisoformat(ts).timestamp(),
                               "label": label})
    if probe_file:
        for line in Path(probe_file).read_text().splitlines():
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") == "screen" or start <= ev.get("t", 0) <= end:
                events.append(ev)
    events.sort(key=lambda e: e.get("t", 0))
    for ev in events:
        run.emit(ev)
    run.meta["started"], run.meta["ended"] = start, end
    run.close()
    return run.id


# --------------------------------------------------------------------------------------------- http
STATE = {"recording": None, "frames": True}
STATE_LOCK = threading.Lock()
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".jpg": "image/jpeg", ".png": "image/png", ".svg": "image/svg+xml", ".json": "application/json"}


def list_runs():
    out = []
    for d in sorted(RUNS.glob("*"), reverse=True):
        mp = d / "meta.json"
        if not mp.exists():
            continue
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            continue
        m["frames"] = len(list((d / "frames").glob("*.jpg"))) if (d / "frames").exists() else 0
        rec = STATE["recording"]
        m["live"] = bool(rec and rec.run.id == m["id"])
        out.append(m)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def file(self, path):
        if not path.exists() or not path.is_file():
            return self.send(404, {"error": "not found"})
        self.send(200, path.read_bytes(), MIME.get(path.suffix, "application/octet-stream"))

    def do_GET(self):
        u = urlparse(self.path)
        p = unquote(u.path)
        if p in ("/", "/index.html"):
            return self.file(WEB / "index.html")
        if p.startswith("/static/"):
            return self.file(WEB / p[len("/static/"):].replace("..", ""))
        if p == "/api/status":
            rec = STATE["recording"]
            return self.send(200, {"recording": rec.run.id if rec else None, "sources": rec.status() if rec else {},
                                   "skydive_pid": skydive_pid(), "frames": STATE["frames"]})
        if p == "/api/runs":
            return self.send(200, list_runs())
        m = re.match(r"^/api/runs/([^/]+)/events$", p)
        if m:
            rid = m.group(1).replace("..", "")
            rec = STATE["recording"]
            if rec and rec.run.id == rid:
                with rec.run.lock:
                    evs = list(rec.run.events)
                return self.send(200, evs)
            f = RUNS / rid / "events.jsonl"
            if not f.exists():
                return self.send(404, {"error": "no such run"})
            evs = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
            return self.send(200, evs)
        m = re.match(r"^/runs/([^/]+)/(frames/[^/]+)$", p)
        if m:
            return self.file(RUNS / m.group(1).replace("..", "") / m.group(2).replace("..", ""))
        if p == "/api/live/stream":
            return self.stream(int(parse_qs(u.query).get("after", ["0"])[0]))
        return self.send(404, {"error": "not found"})

    def stream(self, after):
        rec = STATE["recording"]
        if not rec:
            return self.send(409, {"error": "not recording"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        q = queue.Queue(maxsize=20000)
        with rec.run.lock:
            backlog = [json.dumps(e, ensure_ascii=False) for e in rec.run.events if e["seq"] > after]
            rec.run.subs.append(q)
        try:
            for line in backlog:
                self.wfile.write(f"data: {line}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if line is None:
                    self.wfile.write(b"event: end\ndata: {}\n\n")
                    self.wfile.flush()
                    break
                self.wfile.write(f"data: {line}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if q in rec.run.subs:
                rec.run.subs.remove(q)

    def do_POST(self):
        p = urlparse(self.path).path
        b = self.body()
        with STATE_LOCK:
            if p == "/api/record/start":
                if STATE["recording"]:
                    STATE["recording"].stop()
                STATE["frames"] = bool(b.get("frames", STATE["frames"]))
                STATE["recording"] = Recording(b.get("name", ""), frames=STATE["frames"])
                return self.send(200, {"recording": STATE["recording"].run.id})
            if p == "/api/record/stop":
                rid = None
                if STATE["recording"]:
                    rid = STATE["recording"].run.id
                    STATE["recording"].stop()
                    STATE["recording"] = None
                return self.send(200, {"stopped": rid})
            if p == "/api/marker":
                rec = STATE["recording"]
                if rec:
                    rec.run.emit({"src": "marker", "type": "marker", "label": str(b.get("label", "mark"))[:120]})
                return self.send(200, {"ok": bool(rec)})
            if p == "/api/import":
                try:
                    start = dt.datetime.fromisoformat(b["start"]).timestamp()
                    end = dt.datetime.fromisoformat(b["end"]).timestamp()
                except Exception:
                    return self.send(400, {"error": "start / end must be 'YYYY-MM-DD HH:MM:SS'"})
                return self.send(200, {"run": import_window(start, end, b.get("name", "import"))})
        return self.send(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-record", action="store_true")
    s.add_argument("--no-frames", action="store_true")
    s.add_argument("--name", default="")
    i = sub.add_parser("import")
    i.add_argument("--start", required=True)
    i.add_argument("--end", required=True)
    i.add_argument("--name", default="import")
    i.add_argument("--legacy", help="folder from the earlier runtime_monitor.sh (nettop_process.csv, markers.tsv)")
    i.add_argument("--probe", help="probe JSONL captured separately")
    a = ap.parse_args()
    RUNS.mkdir(exist_ok=True)
    if a.cmd == "import":
        rid = import_window(dt.datetime.fromisoformat(a.start).timestamp(), dt.datetime.fromisoformat(a.end).timestamp(),
                            a.name, a.legacy, a.probe)
        print(rid)
        return
    port = getattr(a, "port", 8765)
    STATE["frames"] = not getattr(a, "no_frames", False)
    if not getattr(a, "no_record", False):
        STATE["recording"] = Recording(getattr(a, "name", ""), frames=STATE["frames"])
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    print(f"Skydive Trace on http://127.0.0.1:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if STATE["recording"]:
            STATE["recording"].stop()


if __name__ == "__main__":
    main()

