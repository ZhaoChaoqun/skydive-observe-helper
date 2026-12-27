# skydive-observe-helper

Non-invasive macOS & Windows observation, auto screen-recording, telemetry slicing, and network-capture helper suite for **Copilot Skydive** and **ChatGPT Skydive**.

Everything runs locally and read-only — it never injects into or modifies either client binary.

## Repository Layout

```text
skydive-observe-helper/
├── bin/
│   └── skydive-auto-record         # macOS background auto-recorder daemon for Copilot Skydive & ChatGPT Skydive
├── macos/skydive-capture/          # macOS 15+ single-process ScreenCaptureKit / AVAssetWriter recorder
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

### 1. Build Native Probes, Signed `SkydiveCapture.app` & Install CLI Symlink

```bash
make install
```

This compiles the probes, builds and code-signs `.build/SkydiveCapture.app` on macOS 15+ (with a compatibility symlink at `.build/skydive-capture`), atomically installs the bundle to `~/Applications/SkydiveCapture.app`, and symlinks `bin/skydive-auto-record` / `bin/skydive-replay` into `~/.local/bin/`.

- **Stable macOS TCC identity (`com.skydive.observe.capture`)**: `SkydiveCapture.app` is packaged as a background-only agent app (`LSUIElement = true`, so it never flashes a Dock icon or steals focus while still handling macOS TCC authorization smoothly) and signed using the machine's local `Apple Development:` certificate (resolved by exact SHA-1 to avoid duplicate-CN ambiguity, verified with `codesign --verify --deep --strict`, falling back to adhoc `-` only in CI or when no local signing identity exists). Because `skydive-auto-record` launches the `.app` via LaunchServices (`/usr/bin/open -n -g`), `launchd` owns the recorder process and macOS attributes Screen Recording, System Audio, and Microphone permissions directly to `com.skydive.observe.capture` rather than `org.python.python` — surviving `brew upgrade python` and helper rebuilds.
- **First-time permission grant**: After running `make install`, open **System Settings → Privacy & Security → Screen & System Audio Recording**, click **`+`**, and add `~/Applications/SkydiveCapture.app`. Also approve **Microphone** when prompted (or add `~/Applications/SkydiveCapture.app` under **Privacy & Security → Microphone**). `--no-mic` disables both audio sources.
- **Auto-refresh**: `skydive-auto-record` automatically rebuilds, re-signs, and atomically swaps `.build/SkydiveCapture.app` when any Swift source or `Info.plist` changes. Run `make build-capture` with a macOS 15+ SDK before the first recording to avoid a cold compile.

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
- **Native recording (macOS 15+)**: ScreenCaptureKit supplies video and system audio. The same Swift process opens the default microphone through AVFoundation before starting screen capture. The mixer places each packet by host-clock timestamp relative to the first video frame, leaves silence for gaps and soft-limits loud peaks into a single 48 kHz mono AAC track. VideoToolbox writes HEVC (`hvc1`, up to 1440 px wide at 12 fps by default) directly to a fragmented MOV.
- **In-memory replay buffer daemon (Copilot Skydive)**: When Copilot Skydive opens a voice session (`voice_session_started`), `skydive-auto-record` warms `SkydiveCapture.app --replay-daemon` in zero-disk RAM standby (rolling hardware-encoded HEVC/H.264 keyframes + 48 kHz mono mixed PCM, default `--pre-roll 3.0` s) controlled over `<control_dir>/ctl.sock` (`0600`). Clips flush pre-roll + live frames to disk only on actual speech or interaction (`voice.speech_started`, `turn.start`, `user.input`), slice cleanly across quiet gaps (`--copilot-voice-stop-grace`, default `6.0` s), drop empty false-alarm noise clips (`--drop-empty-noise` / `--no-drop-empty-noise`), and automatically shut down the daemon when voice closes (`voice_session_stopped`) or Copilot Skydive exits. Pass `--no-replay-buffer` to opt back into legacy single-shot capture.
- **Device and encoder recovery**: Core Audio default-input notifications and session errors rebind the microphone without restarting screen capture. Missing mic permission or hardware leaves system sound available. Static desktops and brief stalls hold the last frame. SIGINT and SIGTERM drain both tracks to a common endpoint; an unrecoverable stall attempts to finish the partial recording and reports failure. Check `recorder_backend`, `recorder_launch_mode`, `audio_mode`, `mic_lead_ms`, packet counts and `recorder_stderr` in `summary.meta.json`.
- **Fallback**: if the native helper is unavailable or fails before `READY`, use `screencapture` with an external FFmpeg mic when available. Both receive SIGINT before either is reaped. The mux estimates mic lead from continuous system audio (or video), accounting for the first PTS. It skips correction if a recorder exited early, bounds shifts to 3 s and requires at least 250 ms of mic audio after trimming. The 1.5% drift check applies only to references of at least 120 s. Abnormal drift keeps `.mic.wav` for diagnosis. Audio is padded/trimmed to video duration. HEVC failure falls back to stream copy. After `READY`, an error is reported without replacing the native file.
- **Retention**: completed bundles older than 60s are pruned oldest-first when an output directory exceeds `3.0 GB`.

| Environment Variable | Default | Description |
| --- | --- | --- |
| `SKYDIVE_RECORD_NATIVE` | `1` | Set to `0` to force the legacy recording path. |
| `SKYDIVE_CAPTURE_BIN` | unset | Explicit `.app` bundle (launched via LaunchServices) or bare native executable (launched directly via `Popen`); bypasses the local build and mtime check. |
| `SKYDIVE_CAPTURE_DIRECT` | `0` | Set to `1` to launch the native binary directly via `Popen` pipes instead of LaunchServices `/usr/bin/open`. |
| `SKYDIVE_SIGN_IDENTITY` | auto | Override the `codesign` identity (40-char SHA-1, certificate name/substring, or `-` for adhoc). Defaults to the local `Apple Development:` certificate SHA-1. |
| `SKYDIVE_RECORD_COMPRESS` | `1` | Set to `0` for native H.264 at display resolution, 30 fps and 160k AAC, or stream copy on the legacy path. |
| `SKYDIVE_RECORD_MAX_WIDTH` | `1440` | Max video width (never upscales; keeps even dimensions). |
| `SKYDIVE_RECORD_FPS` | `12` | Output frame rate for compressed recordings. |
| `SKYDIVE_RECORD_HEVC_QUALITY` | `45` | HEVC quality 1–100; scales the native bitrate budget or sets FFmpeg `-q:v`. |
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

> 📖 Full bilingual Viewer & Replay guide: [docs/viewers-guide.md](docs/viewers-guide.md) | [简体中文](docs/viewers-guide.zh-CN.md)

## Documentation (`docs/`)

All architecture, audit, and usage docs are maintained in bilingual English / Simplified Chinese pairs:

- **Viewers & Replay Usage Guide**: [English](docs/viewers-guide.md) | [简体中文](docs/viewers-guide.zh-CN.md)
- **Observe Helper Audit & Next-Gen Signals**: [English](docs/observe-helper-audit-and-nextgen-signals.en.md) | [简体中文](docs/observe-helper-audit-and-nextgen-signals.md)
- **Skydive Trace Explorer Design**: [English](docs/skydive-trace-explorer-design.en.md) | [简体中文](docs/skydive-trace-explorer-design.md)

### 5. Optional Wireshark Profile

```bash
make install-wireshark-profile
```

## Verification

```bash
make test
```

The default tests do not capture your screen. For an explicit end-to-end check, run `make smoke-capture` on macOS 15+ with FFmpeg and ffprobe. This records the main display and both audio sources for about six seconds, plays three quiet chimes, validates their spacing in decoded audio, checks stream timings and levels, and deletes the temporary recording. Speak during the test so it can check mic signal separately.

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
