# skydive-observe-helper

Non-invasive macOS & Windows observation, auto screen-recording, telemetry slicing, and network-capture helper suite for **Copilot Skydive** and **ChatGPT Skydive**.

Everything runs locally and read-only — it never injects into or modifies either client binary.

## Repository Layout

```text
skydive-observe-helper/
├── bin/
│   └── skydive-auto-record         # macOS background auto-recorder daemon for Copilot Skydive & ChatGPT Skydive
├── macos/
│   └── skydive-capture/
│       └── main.swift              # Native macOS 15 ScreenCaptureKit + AVCaptureAudioDataOutput single-process HEVC+AAC recorder
├── windows/
│   ├── SkydiveObserveWindows.slnx  # Native Windows (.NET 10) solution (zero Python/ffmpeg dependency)
│   ├── SkydiveAutoRecord/          # Native H.264/AAC MP4 auto-recorder daemon & frame extractor
│   ├── SkydiveAutoRecord.Tests/    # Unit + live Media Foundation H.264 encode/decode test suite
│   └── install.ps1                 # Release build, install to %LOCALAPPDATA%\SkydiveObserveHelper\bin, shim in ~/.local/bin
├── skydive-observe/
│   ├── sd.sh                       # CLI observer: nettop, CFNetwork HTTP, media encoder, SQLite DB, UDP/TLS pcap
│   ├── sd_analyze.py               # Correlates net + HTTP + DB + probe + overlay into report.md & timeline.csv
│   ├── pcap_explain.py             # Offline WebRTC (STUN/DTLS/SRTP/RTCP/DataChannel) & TLS SNI pcap explainer
│   ├── sd_db.py                    # Read-only watcher/exporter for ChatGPT Skydive local task SQLite DB
│   ├── sd_log.py                   # Parser for macOS unified log CFNetwork & VCP/ReplayKit media streams
│   └── README.md                   # Detailed CLI & Wireshark observation guide
├── skydive-trace/
│   ├── skydive_trace.py            # Local recorder & web trace replay UI (http://127.0.0.1:8765)
│   ├── probe/
│   │   ├── sdprobe.swift           # Native macOS pointer/click/key/frontmost-app probe
│   │   └── sdoverlay.swift         # Native macOS overlay window OCR & snapshot probe
│   ├── web/                        # Static web UI assets (index.html, style.css, app.js)
│   └── README.md                   # Web trace usage notes
├── wireshark-profile/              # Optional Wireshark display-filter buttons & RTP heuristic config
├── tests/
│   └── make_synthetic_pcap.py      # Synthetic STUN/DTLS/RTP/TLS pcap generator for smoke-testing pcap_explain.py
└── Makefile                        # Build native probes, symlink CLI, run verification tests
```

## Quick Start

### 1. Build Native Probes, macOS Recorder & Install CLI Symlinks

```bash
make install
```

This compiles `skydive-trace/probe/sdprobe`, `sdoverlay`, and the native macOS single-process recorder `macos/skydive-capture/skydive-capture` with `swiftc -O`, and symlinks `bin/skydive-auto-record` and `macos/skydive-capture/skydive-capture` to `~/.local/bin/`.

### 2. Run the Auto-Recording Helper Daemon

```bash
skydive-auto-record start
skydive-auto-record status
skydive-auto-record stop
skydive-auto-record compact --dry-run    # Preview legacy recordings eligible for HEVC compaction
skydive-auto-record compact              # Compress existing non-HEVC recording.mov files in place
```

- **Copilot Skydive** archives land in `~/Desktop/copilot-skydive-logs/copilot-auto-<sid>-<YYYYMMDD-HHMMSS>/` (`recording.mov`, sliced `events.jsonl`, `frames/`, `summary.md`, `summary.meta.json`).
- **ChatGPT Skydive** archives land in `~/Desktop/skydive-logs/auto-s<N>-<YYYYMMDD-HHMMSS>/` (`recording.mov`, `sd.sh media` logs, `sd.sh all` network/HTTP/DB/probe/overlay/pcap session).
- **Native Single-Process ScreenCaptureKit Recording & Hardware HEVC**: On macOS 15+, `skydive-auto-record` uses the compiled Swift `macos/skydive-capture` helper (auto-built if missing) by default — capturing screen (`SCStream` `.screen`, direct hardware `hvc1` HEVC, `max_width=1440`, `12 fps`, cursor & click highlights), system audio (`SCStream` `.audio`), and live default microphone (`AVCaptureAudioDataOutput` with dynamic CoreAudio default-input route hot-swap) on a single unified `CMClockGetHostTimeClock()` PTS timeline, mixed in real time into one 48kHz AAC track with ~0ms A/V drift and ~80ms stop finalization. If the native helper is unavailable or fails to start (or `SKYDIVE_NATIVE_CAPTURE=0`), it automatically falls back to hardened `screencapture` + `ffmpeg` (wallclock-timestamped `aresample`, simultaneous `SIGINT`, authoritative system-audio duration calibration with drift fuse, and single-pass `hevc_videotoolbox` mux with `-c:v copy` fallback). Completed bundles older than 60s are automatically pruned oldest-first when an output directory exceeds `3.0 GB`.

| Environment Variable | Default | Description |
| --- | --- | --- |
| `SKYDIVE_NATIVE_CAPTURE` | `1` | Set to `0` to disable the native Swift `skydive-capture` helper and force the `screencapture` + `ffmpeg` fallback. |
| `SKYDIVE_CAPTURE_BIN` | _(auto)_ | Optional explicit path to a compiled `skydive-capture` binary. |
| `SKYDIVE_RECORD_COMPRESS` | `1` | Set to `0` to disable HEVC compression and keep full-resolution H.264 / lossless `-c:v copy`. |
| `SKYDIVE_RECORD_MAX_WIDTH` | `1440` | Max video width via `scale='min(<W>,iw)':-2` (never upscales; keeps even dimensions). |
| `SKYDIVE_RECORD_FPS` | `12` | Output frame rate for compressed recordings. |
| `SKYDIVE_RECORD_HEVC_QUALITY` | `45` | VideoToolbox HEVC quality (`-q:v`, `1`–`100`). |
| `SKYDIVE_RECORD_AUDIO_BITRATE` | `64k` | AAC audio bitrate for compressed recordings. |
| `SKYDIVE_RECORD_MAX_GB` | `3.0` | Rolling disk cap in GB per output directory (`0` disables automatic pruning). |

- **Compacting Existing Archives (`compact`)**: `skydive-auto-record compact [--dir <PATH>] [--min-mb 3.0] [--dry-run]` scans both `~/Desktop/copilot-skydive-logs` and `~/Desktop/skydive-logs` by default, skips files modified in the last 30s or already encoded as `hevc` (100% idempotent), validates duration and size via `ffprobe` before atomic replacement, and updates `summary.meta.json`.

> Override `sd.sh` path with `--sd-sh <path>` or `SKYDIVE_SD_SH=<path>`. By default, `bin/skydive-auto-record` automatically resolves `../skydive-observe/sd.sh` relative to itself.

### 3. On-Demand Network / Media / DB Observation (`skydive-observe`)

```bash
./skydive-observe/sd.sh help
./skydive-observe/sd.sh all                # net + HTTP + DB + probe + overlay + UDP/TLS pcap
SD_NO_CAPTURE=1 ./skydive-observe/sd.sh all # without tcpdump capture
./skydive-observe/sd.sh explain <file.pcap>
```

### 4. Local Web Trace Viewer (`skydive-trace`)

```bash
python3 skydive-trace/skydive_trace.py serve --name test-run
# Open http://127.0.0.1:8765
```

### 5. Optional Wireshark Profile

```bash
make install-wireshark-profile
```

## Verification

```bash
make test
```

## Windows Support (`windows/SkydiveAutoRecord`)

A 100% native Windows 10/11 (ARM64 & x64) C# / .NET 10 port of `skydive-auto-record` with **zero external runtime dependencies** (no Python or ffmpeg required).

- **Native H.264 + AAC MP4 Recording**: Captures the target display (PerMonitorV2 physical pixels, scaled to max width 1920 with even dimensions), renders the live OS cursor and optional left/right click highlight rings, optionally mixes shared-mode microphone audio (`winmm` WASAPI shared-mode), and encodes natively via Windows Media Foundation (`IMFSinkWriter`).
- **Read-Only Telemetry Tail Trigger**: Tails `%LOCALAPPDATA%\CopilotSkydive\telemetry\events-*.jsonl` (supports both Windows `"event"` and macOS `"name"` schemas), seeks existing files to EOF on startup, handles multi-turn `voice_barge_in` / `new_turn` continuity, and finalizes the `.mp4` cleanly via Win32 named event (`Local\SkydiveAutoRecord_Stop_<pid>`).
- **Built-In Frame Extractor**: `extract-frames` decodes H.264 `.mp4` clips directly via Media Foundation (`IMFSourceReader`) + WIC (`BitmapEncoder`) to JPEG/PNG frames with zero ffmpeg dependency.

### Build, Test & Install (Windows PowerShell)

```powershell
# Build Release & run unit + live Media Foundation H.264 encode/decode tests
dotnet build windows\SkydiveObserveWindows.slnx -c Release
dotnet run --project windows\SkydiveAutoRecord.Tests\SkydiveAutoRecord.Tests.csproj -c Release

# Install to %LOCALAPPDATA%\SkydiveObserveHelper\bin and add %USERPROFILE%\.local\bin\skydive-auto-record.cmd
.\windows\install.ps1
```

### CLI Usage (Windows)

```powershell
skydive-auto-record start                   # Start detached background auto-recorder daemon
skydive-auto-record status                  # Check daemon PID, Skydive.Windows status & active session
skydive-auto-record stop                    # Gracefully finalize active MP4 and stop daemon
skydive-auto-record watch                   # Run telemetry watcher in foreground (Ctrl+C to stop cleanly)
skydive-auto-record record --seconds 5 --out clip.mp4 --display 1 --fps 15
skydive-auto-record extract-frames clip.mp4 --out frames --every 1.0 --max 12
```

### Output Bundle Layout (Windows)

Archives land in `%USERPROFILE%\Desktop\copilot-skydive-logs\copilot-auto-<sid>-<YYYYMMDD-HHMMSS>\`:

- `recording.mp4` — H.264 (+ optional AAC mic) screen recording with live cursor & click rings
- `events.jsonl` — exact sliced raw telemetry lines for the session
- `frames\` — matching `*.jpg` frames copied from `%LOCALAPPDATA%\CopilotSkydive\telemetry\frames-*-<sid>\`
- `replay.html` — matching session replay HTML copied if present
- `summary.meta.json` — structured session metadata & Windows metrics
- `summary.md` — human-readable Markdown summary

Daemon state and logs are stored in `%LOCALAPPDATA%\SkydiveObserveHelper\state\` (`daemon.pid`, `daemon.status.json`, `daemon.log`).

## Privacy & Security

- Raw recordings (`.mov`), packet captures (`.pcap`), session logs (`.jsonl`, `.raw.*`), and compiled binaries are excluded via `.gitignore`.
- Never commit personal captures, credentials, or third-party proprietary binary artifacts into this repository.
