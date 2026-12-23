# skydive-observe-helper

Non-invasive macOS observation, auto screen-recording, telemetry slicing, and network-capture helper suite for **Copilot Skydive** and **ChatGPT Skydive**.

Everything runs locally and read-only — it never injects into or modifies either client binary.

## Repository Layout

```text
skydive-observe-helper/
├── bin/
│   └── skydive-auto-record         # Background auto-recorder daemon for Copilot Skydive & ChatGPT Skydive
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

### 1. Build Native Probes & Install CLI Symlink

```bash
make install
```

This compiles `skydive-trace/probe/sdprobe` and `sdoverlay` with `swiftc -O` and symlinks `bin/skydive-auto-record` to `~/.local/bin/skydive-auto-record`.

### 2. Run the Auto-Recording Helper Daemon

```bash
skydive-auto-record start
skydive-auto-record status
skydive-auto-record stop
```

- **Copilot Skydive** archives land in `~/Desktop/copilot-skydive-logs/copilot-auto-<sid>-<YYYYMMDD-HHMMSS>/` (`recording.mov`, sliced `events.jsonl`, `frames/`, `summary.md`, `summary.meta.json`).
- **ChatGPT Skydive** archives land in `~/Desktop/skydive-logs/auto-s<N>-<YYYYMMDD-HHMMSS>/` (`recording.mov`, `sd.sh media` logs, `sd.sh all` network/HTTP/DB/probe/overlay/pcap session).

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

## Privacy & Security

- Raw recordings (`.mov`), packet captures (`.pcap`), session logs (`.jsonl`, `.raw.*`), and compiled binaries are excluded via `.gitignore`.
- Never commit personal captures, credentials, or third-party proprietary binary artifacts into this repository.
