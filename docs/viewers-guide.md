> 🌐 Language: **English** | [简体中文](./viewers-guide.zh-CN.md)

# Skydive Observe Helper — Viewers & Replay Guide

This guide explains every observation, replay, and viewer workflow currently available in `skydive-observe-helper`, how to try each one on macOS right now, and the current status of the next-generation **Skydive Trace Explorer**.

---

## Quick Comparison of Available Viewers & Tools

| Tool / Viewer | Status | Target Client | Primary Entry Command | Best For |
| --- | --- | --- | --- | --- |
| **`skydive-trace` Web Viewer** (`skydive-trace/skydive_trace.py`) | **Ready to run today** | ChatGPT Skydive (macOS) | `python3 skydive-trace/skydive_trace.py serve --name test-run` → `http://127.0.0.1:8765` | Live recording & interactive step-by-step web timeline replay (clicks, keys, screenshots, swimlanes, network) |
| **`skydive-auto-record` Archive Bundles** (`bin/skydive-auto-record`) | **Ready to run today** | Copilot Skydive & ChatGPT Skydive (macOS & Windows) | `skydive-auto-record start` → inspect `~/Desktop/copilot-skydive-logs/` | Zero-touch auto-recorded HEVC/AAC video (`recording.mov`), sliced `events.jsonl`, `frames/*.jpg`, `summary.md` |
| **`skydive-observe` CLI + Wireshark** (`skydive-observe/sd.sh`) | **Ready to run today** | ChatGPT Skydive (macOS) | `./skydive-observe/sd.sh all` / `./skydive-observe/sd.sh explain <pcap>` | Deep HTTP/WebRTC/TLS packet & unified-log analysis + auto-generated `report.md` & `timeline.csv` |
| **Next-Gen `Skydive Trace Explorer`** (`docs/skydive-trace-explorer-design.md`) | **Design merged (PR #6), implementation planned** | Copilot Skydive (`copilot-auto-*` bundles) | *(Upcoming zero-build single-page workbench)* | Video-synced turn waterfall, Wire X-Ray coordinate overlay, Prompt Cache / TPM & 429 diagnostic lens |

---

## 1. Try the Live Web Trace Viewer (`skydive-trace`)

`skydive-trace` is a local Python HTTP server + static web UI (`skydive-trace/web/`) that records Skydive actions in real time and renders an interactive replay timeline in your browser. Everything stays 100% local on your Mac.

### Step 1: Build the Native Probes (First Time Only)

```bash
cd ~/repos/skydive-observe-helper
make install
```

This compiles `skydive-trace/probe/sdprobe` (pointer/click/key/frontmost-app probe) and `skydive-trace/probe/sdoverlay` (overlay window snapshot/OCR probe).

> **Optional macOS permissions**:
> - Grant **Screen Recording** to your terminal app (`iTerm2` / `Terminal`) to capture synchronized downscaled frames.
> - Grant **Accessibility** (and **Input Monitoring** if desired) to your terminal app so click steps include the target UI control's accessibility label and pressed letter keys. Without those permissions, `skydive-trace` still runs using database/log/network signals.

### Step 2: Launch the Local Web Server

```bash
cd ~/repos/skydive-observe-helper/skydive-trace
python3 skydive_trace.py serve --name my-demo
```

Useful CLI flags:
- `--port 8765` — customize listen port (default `8765`)
- `--no-record` — open the viewer in **browse/replay-only mode** without starting a new live recording immediately
- `--no-frames` — disable screenshot capture to reduce disk/CPU usage during long sessions
- `--name <label>` — human-readable run name stored under `skydive-trace/runs/`

### Step 3: Open & Explore in Browser

Open **[http://127.0.0.1:8765](http://127.0.0.1:8765)** in Chrome or Safari:

- **Top-right controls**:
  - Start / Stop live recording
  - Drop manual timestamp markers (bookmarks) during a live session
  - **Import past time window** (backfill from Skydive's local task DB + macOS unified log even if you forgot to start recording ahead of time)
- **Step list & Frame preview**: inspects every model command step paired with observed cursor/click/key actions, foreground app transitions, and downscaled screenshots.
- **Multi-lane Timeline**: displays reasoning blocks, command execution results, screenshot captures, video encoder FPS, and per-second network throughput.
- **Keyboard shortcuts**:
  - `←` / `→` — step backward / forward
  - `Space` — play / pause replay
  - Mouse wheel on timeline — zoom in / out
  - Drag on timeline — pan left / right
  - Click on timeline — jump playhead to exact timestamp

### Step 4: Backfill / Import a Past Time Window via CLI (Optional)

If a session already happened and you want to inspect it inside the same web viewer:

```bash
cd ~/repos/skydive-observe-helper/skydive-trace
python3 skydive_trace.py import \
  --start "2026-12-25 11:45:00" \
  --end   "2026-12-25 11:50:00" \
  --name  backfill-demo

# Then browse all recorded & imported runs without starting a new recording:
python3 skydive_trace.py serve --no-record
```

> **Note on encrypted payloads**: ChatGPT Skydive encrypts raw command text and reasoning payloads inside its local SQLite database. `skydive-trace` therefore pairs DB metadata (event kind, timestamp, payload size, result count) with external probe observations (clicks, keys, foreground app, screenshots).

---

## 2. Inspecting `Copilot Skydive` Auto-Recording Bundles (`skydive-auto-record`)

**Open `replay.html` directly in a browser.** The macOS recorder generates it after
writing the bundle summaries. If export fails, the recording is still saved.
Use the same viewer for old bundles and macOS or Windows JSONL files:

```bash
# Python 3.9+, standard library only. After make install, omit bin/.
bin/skydive-replay ./copilot-auto-example --open
bin/skydive-replay ./events-20260101.jsonl --sid example --out example.html
bin/skydive-replay ./copilot-auto-example --portable --out share.html
bin/skydive-replay --all ~/Desktop/copilot-skydive-logs
```

The default output is `replay.html` beside the log. A daily file defaults to the
last active SID; select a SID and a distinct output name to keep multiple reports.
`--all` updates each `copilot-auto-*` bundle independently. Reports include the
selected events, transcripts and Wire. Keep the linked frames and optional
`recording.mov` or `recording.mp4` next to the report. Portable export embeds
screenshots and omits video. When a relative URL would reveal a home directory,
the exporter also embeds the image or omits the video.

Search or filter the session, choose a user turn, then inspect each **LLM Round**
separately. Switch the voice timeline between turn start and last speech.
Expand a key sequence, stroke, Wire or event list for details. Click a screenshot
for a larger view or compare it with the next frame. With the video drawer open,
select a turn or round to seek. Older logs may lack exact capture or request
times: **实测** means recorded, **≈推算** calculated, and **◇推断** inferred
(including candidate frames). Without a video time anchor, seeking uses the
first event as an approximate origin. A missing response does not hide a turn.

For **Copilot Skydive**, the background daemon (`skydive-auto-record`) automatically captures synchronized native ScreenCaptureKit HEVC video + mixed system/mic AAC audio whenever a voice or desktop turn starts:

```bash
skydive-auto-record start      # Start background watcher daemon
skydive-auto-record status     # Verify daemon PID & active capture state
skydive-auto-record stop       # Stop daemon cleanly
```

Each finished session is archived under:
```text
~/Desktop/copilot-skydive-logs/copilot-auto-<sid>-<YYYYMMDD-HHMMSS>/
├── recording.mov        # Native ScreenCaptureKit HEVC + mixed mic/system AAC (0ms A/V drift)
├── events.jsonl         # Full raw telemetry timeline (VAD, Smart-Turn, wire DSL, tool calls, usage)
├── replay.html          # Offline session, user turns and individual model rounds
├── frames/              # Exact JPEG screenshots sent to the model (t001-s000-input.jpg, ...)
├── summary.md           # Human-readable turn prompt & stats summary
└── summary.meta.json    # Structured capture health metadata (backend, peaks, packet counts)
```

Quick ways to inspect the latest Copilot Skydive bundle today:

```bash
# Open the latest archive folder in Finder
LATEST=$(ls -dt ~/Desktop/copilot-skydive-logs/copilot-auto-* | head -n 1)
open "$LATEST"

# Play the synced screen + voice recording directly in QuickTime
open "$LATEST/recording.mov"

# Read the structured session summary
cat "$LATEST/summary.md"
```

---

## 3. CLI & Wireshark Deep-Dive (`skydive-observe`)

When you need packet-level WebRTC (STUN / DTLS / SRTP / RTCP / DataChannel), TLS SNI, HTTP lifecycle, or macOS unified log analysis:

```bash
cd ~/repos/skydive-observe-helper
./skydive-observe/sd.sh all                  # Full capture (net + HTTP + DB + probe + overlay + pcap)
SD_NO_CAPTURE=1 ./skydive-observe/sd.sh all  # Skip tcpdump if sudo/pcap is unnecessary
./skydive-observe/sd.sh explain <file.pcap>  # Offline protocol breakdown of a saved pcap
```

When you press `Ctrl+C` to stop `sd.sh all`, it automatically runs `sd_analyze.py` to generate a Markdown `report.md` and `timeline.csv`. See [`skydive-observe/README.md`](../skydive-observe/README.md) and `make install-wireshark-profile` for optional Wireshark filter buttons.

---

## 4. Roadmap: Next-Gen `Skydive Trace Explorer` (for `copilot-auto-*` Bundles)

Because `skydive-trace` was originally built around ChatGPT Skydive's local SQLite database, we authored a comprehensive architecture specification for a dedicated **Copilot Skydive Trace Explorer** in:

- [Skydive Trace Explorer Design (English)](./skydive-trace-explorer-design.en.md) | [中文设计稿](./skydive-trace-explorer-design.md)
- [Observe Helper Audit & Next-Gen Signals (English)](./observe-helper-audit-and-nextgen-signals.en.md) | [中文审计文档](./observe-helper-audit-and-nextgen-signals.md)

**Current status**: Design specification merged (`PR #6`); the interactive single-page Explorer UI (`explore/index.html`) that loads `~/Desktop/copilot-skydive-logs/copilot-auto-*` bundles with video-synced `<video>` scrubbing, Wire X-Ray coordinate overlays on `frames/*.jpg`, and Prompt Cache / 60s rolling TPM / HTTP 429 diagnostic charts is the next planned implementation milestone.
