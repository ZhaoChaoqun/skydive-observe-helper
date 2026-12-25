> 🌐 Language: [English](./observe-helper-audit-and-nextgen-signals.en.md) | [简体中文](./observe-helper-audit-and-nextgen-signals.md)

# `skydive-observe-helper` Observability Completeness Audit & Next-Gen macOS Signals Roadmap

> **Verification Baseline**: `ZhaoChaoqun/skydive-observe-helper` @ `origin/main` (`12d0f4b`)  
> **Audit Scope**: Full-repository static source verification + empirical inspection of local historical archives (**115** total archives: 33 original `auto-s*`, 7 original manual `session-*`, 49 Copilot `copilot-auto-*`, 26 legacy Copilot `session-*`; including 106 `.mov` recordings, 40 original observation reports, 38 `media.pcap` captures, and 35 `media-*.raw.log` files)  
> **Roundtable Consensus**: Joint audit by **Copilot + Gemini + Codex**, with every repository path and line number cross-verified.  
> **Participation Disclosure**: In this multi-agent roundtable, **Grok explicitly abstained** from auditing or designing expanded third-party runtime telemetry (citing concerns that mouse trajectory collection and cross-app network/database/process observation touch input monitoring and protected runtime data extraction); the **Claude session returned `API Error: 400 invalid request body`** and produced no audit report.  
> **Compliance Boundary**: All audit conclusions and next-generation collection designs in this document are **100% strictly confined to public macOS system observation APIs and authorized read-only local telemetry/metadata**—**no modifying or injecting into any client binary, no decrypting TLS/SRTP/SQLite ciphertext payloads, no bypassing macOS TCC/SIP permissions, and no recording plaintext user keystrokes**.

---

## Executive Summary

### 1. Core Upgrades Already Landed on `origin/main`

Recent `main` commits completed a generational overhaul of the multimedia recording foundation, resolving two long-standing pain points—recording bloat and A/V drift:

- **PR #1 (`d08aa44`) — Hardware HEVC Compression & Disk Governance**: `bin/skydive-auto-record` integrates hardware-accelerated HEVC (`hvc1`) recording, an idempotent archival compression command `skydive-auto-record compact` (`ffprobe`-verified atomic replacement), and a `3.0 GB` rolling disk budget per output directory.
- **PR #4 (`12d0f4b`) — Route B Single-Process Native Zero-Drift Recorder (`macos/skydive-capture/`)**: Adds a native macOS 15+ Swift recorder (`Recorder.swift`, `Microphone.swift`, `Movie.swift`, `AudioTimeline.swift`) combining ScreenCaptureKit screen/system audio and AVFoundation microphone capture inside one process, anchored to a unified `CMClockGetHostTimeClock()` host-clock timebase for 48 kHz mono AAC mixing and fragmented MOV writing, with CoreAudio default-input hot-swap and encoder stall recovery.

> **Acceptance Boundary Note**: All 106 existing `.mov` files on the desktop were produced prior to PR #4 merging (lacking newer fields such as `recorder_backend`, `mic_packets`, and `system_packets`, and **15 out of 82** older archives marked `with_mic=true` actually lack an audio track). Historical archives therefore **cannot substitute for full PR #4 acceptance**; post-capture health verification (`capture-health.json`) and cross-process clock anchor export remain necessary.

### 2. Five High-Severity Empirical Defects Remaining in the Observation & Tracing Layer

Even after upgrading the video recorder, the surrounding observation pipeline (`skydive-observe/`, `skydive-trace/`, and the Copilot telemetry alignment layer) still exhibits severe **broken captures, dropped fields, duplicate busy-polling, and false attribution**:

1. **Packet capture produces 24B empty `media.pcap` shells on IPv6/VPN, while existing valid captures go unused**
   - `skydive-observe/sd.sh:69-72,107-111` fetches only an IPv4 address via `ipconfig getifaddr en0` and hardcodes `-i en0`, producing **24B empty (0-packet)** `media.pcap` files over IPv6 (observed on `auto-s58` routing via `2404:f801:...`) or `utun*` VPN interfaces.
   - `skydive-observe/sd_analyze.py:478,488-496` both declares `"抓包文件（先保存，暂不解析）"` ("packet capture saved for now, not parsed yet") and **hardcodes attribution to `Microsoft Global Secure Access`** whenever port matching yields zero hits.
   - `skydive-observe/pcap_explain.py:145-146` already unpacks the plaintext RFC 3550 RTP Timestamp (`ts`), yet discards it on `return`, losing frame-interval and variable-frame-rate visibility.
   - **High-value reversal finding**: Re-auditing all 38 historical `media.pcap` files shows **10 captures actually match active Skydive UDP endpoints (28,916 packets)** and **9 contain RTP-shaped media streams**. On `auto-s43` and `auto-s53`, independent RTP Timestamp frame rates cross-validate against VideoToolbox `VCPRateControlSession` `tx_fps` within **0.8%–1.6%** (`28.09 vs 27.86 fps`, `49.19 vs 48.41 fps`).
2. **Overly strict `sdoverlay.swift` filtering causes 0B blind spots with high fork overhead**
   - `skydive-trace/probe/sdoverlay.swift:38` hardcodes `name.isEmpty && r.width >= 600 && r.height >= 400 && layer < 106`; empirically, `overlay.jsonl` in both `auto-s58` and `auto-s50` is **0 bytes**, and only 11 of 38 historical archives obtained any non-empty OCR text—completely missing Blossom, Narration, small floating panels (high-frequency observed geometries `397×166`, `509×116`, `28×40`), titled Canvases, and `layer >= 106` overlays.
   - `skydive-trace/probe/sdoverlay.swift:41-49` forks an external `/usr/sbin/screencapture` process to write a PNG to disk and read it back on every 0.7–1.0s poll, guaranteeing that 67–150ms transient animations are missed.
3. **SQLite polling misses 5+ tables, burns disk I/O via full-DB copies, and cross-pairs Commands→Results/Tasks**
   - `skydive-observe/sd_db.py:63-67,85,101` reads only 2 tables (`tasks` and `history_items`) out of `primary.sqlite3` (missing 5+ remaining local metadata tables: `files` plus reference tables `file_task_refs`/`file_item_refs`, `pending`, `history_blobs`, `history_session`, `rtc_reservation`, `state`), while running full `shutil.copyfile` copies of the DB + `-wal` + `-shm` every 0.5s; `skydive-trace/skydive_trace.py:150-210` (0.4s full copy) and `bin/skydive-auto-record:289-366` (`mode=ro`) run alongside it as three redundant pollers.
   - `skydive-observe/sd_analyze.py:290-313` pairs Command→Result solely by adjacent time windows; recomputing 40 reports surfaces **6 negative latencies** among 208 commands with results, and **13 completely disjoint `task_ids` pairs** out of 412 pairs where both sides carry `task_ids`. `skydive-trace/web/app.js:178-194` picks the first global command within 30s of task creation for TTFC, misattributing the first command's `task_ids` on **14 of 50 tasks**.
4. **Input probe `sdprobe.swift` downsamples trajectories, misses scroll wheel, and cannot distinguish human vs. synthetic events**
   - Although `skydive-trace/probe/sdprobe.swift:105-145` uses a 120Hz Timer, L112 rate-limits moves to 50ms (20Hz theoretical cap; observed median spacing across 2,682 consecutive move pairs is **58.33ms ≈ 17Hz**), flattening velocity/acceleration curves; L145 explicitly notes `// scroll wheel cannot be polled`, leaving scroll completely blind.
   - Polling cannot read `CGEvent` `.eventSourceUnixProcessID` / `.eventSourceStateID`, making native separation of physical human input vs. Skydive synthetic injection impossible, while missing `<8.3ms` short clicks, 25ms rapid key bursts, Unicode text injection, and `SkydiveHelper` / `CopilotSkydive` windows.
5. **Cross-source clock discontinuity, dropped log fields, and Copilot `events.jsonl` timestamp regression**
   - `skydive-observe/sd_log.py:15,36,56-62` drops `tx_fps`/`idr_fps`/`refresh_fps` from 35 `media-*.raw.log` files (containing **2,107** full VCP stats, 695 active samples) and hardcodes `"h2"` when CFNetwork omits `protocol`; `skydive-trace/skydive_trace.py:471-527` looks for the legacy filename `nettop_process.csv` on import and fails to import `net.raw.csv` from `sd.sh all`.
   - Newer Copilot `copilot-auto-*` archives (49 bundles, 7,983 events) lost fields previously present in legacy `session-*` bundles—`t_ms` (0 vs. 2,582), fractional-second `ts` (0 vs. 2,579), `call_id`, `item_id`, and `clock_video_offsets`—causing **85.0% (6,741 / 7,934 pairs)** of adjacent events to share an identical 1-second timestamp, while `tool.call` duplicates `raw_line` and `args.rawLine` 100% of the time (2,902 / 2,902).

---

## Part A — Module-by-Module Completeness Audit

### A.1 Full-Module Completeness Matrix

| Module / Code Path | Captured Signal | Missing / Blind Spots | Duplicated / Redundant | Broken / Outdated | Priority Verdict |
|---|---|---|---|---|---|
| **Network Capture & Protocol Parsing**<br>`skydive-observe/sd.sh:67-121`<br>`skydive-observe/pcap_explain.py:72-265`<br>`skydive-observe/sd_analyze.py:478-498`<br>`wireshark-profile/dfilter_buttons:1-7` | • `nettop` 1Hz per-process & per-flow up/down bytes<br>• `lsof -iUDP` 3s port snapshots<br>• Coarse STUN/DTLS/RTP/RTCP classification & TLS SNI<br>• 10 of 38 historical `media.pcap` files actually match active Skydive UDP endpoints (28,916 packets; 9 contain RTP streams) | • **QUIC / HTTP3 (`udp/443`) uncaptured**<br>• `pcap_explain.py:145-146` drops RTP `ts` (Timestamp), Sequence loss, inter-frame gaps, multi-packet framing, and Opus DTX cadence<br>• `pcap_explain.py:72-99` lacks macOS `DLT_PKTAP` (258) link-header support<br>• `sd_analyze.py:478` does not automatically parse `media.pcap` | • `sd.sh:117-120` spawns **two separate `nettop` processes** inside `all` (per-process + per-flow), which can be aggregated in one process<br>• `skydive_trace.py:278-303` and `sd.sh` each maintain separate `nettop` collection/parsing code | • **🚨 Critical Breakage (`sd.sh:69,107-111`)**: `ipconfig getifaddr en0` extracts IPv4 only and hardcodes `-i en0`, producing **24B empty `media.pcap`** on IPv6 (`auto-s58`) and `utun*` VPN routes<br>• **🚨 False Attribution (`sd_analyze.py:488-496`)**: 0 matches hardcodes blame onto `Microsoft Global Secure Access`<br>• `tls.pcap` captures machine-wide port 443 ClientHellos without process binding; `wireshark-profile/dfilter_buttons:3-5` hardcodes `PT 111`=Opus, `ct=23`=DataChannel (ignoring dynamic PTs such as observed PT 99, RTX/RED) | **P0** |
| **Local SQLite & `os_log` System Logs**<br>`skydive-observe/sd_db.py:29-101`<br>`skydive-observe/sd_log.py:15-62`<br>`bin/skydive-auto-record:197-366,1878-2056`<br>`skydive-trace/skydive_trace.py:36-39,147-276` | • `primary.sqlite3` `tasks` (plaintext summary/state) & `history_items` (ciphertext timestamp/seq/byte size)<br>• 384 `CFNetwork` HTTP transaction summaries<br>• 35 `media-*.raw.log` files with **2,107** VCP encoder samples (695 active) & 3,642 screenshot logs | • **Misses 5+ remaining `primary.sqlite3` tables** (reads only 2 of 7+ core tables): `files` (36 existing VFS memory/draft rows), `file_task_refs`/`file_item_refs`, `pending`, `history_blobs`, `history_session` (missed by `sd_db.py`), `rtc_reservation`, `state`<br>• Does not snapshot `defaults read com.openai.sky.dive` config or Statsig Feature Gates<br>• Misses `os_log` from `SkydiveHelper` (`com.openai.sky.dive.agent`) and `com.openai.*` / `ScreenCaptureKit` / `CoreAudio` / `VideoToolbox` / `TCC`<br>• `sd_log.py:15,56-62` drops `tx_fps`/`idr_fps`/`refresh_fps`; `sd_analyze.py:69-78` drops CFNetwork connect/upload/wait/download phase timings | • **Three parallel DB pollers**: `sd_db.py` (0.5s full copy), `skydive_trace.py` (0.4s full copy), `bin/skydive-auto-record` (`mode=ro`) duplicate reads (131 Command IDs overlap 100% across 33 archives)<br>• `bin/skydive-auto-record:1906,2020,2037` runs three independent `log stream` processes (daemon trigger, `sd.sh media`, `sd.sh all`) | • **🚨 Disk Churn (`sd_db.py:63-67,85`)**: Full `shutil.copyfile` of DB + `-wal` + `-shm` every 0.5s and re-queries from fixed `since - 3` (across 12,402 historical rows)<br>• **🚨 Fabricated Protocol (`sd_log.py:36`)**: Defaults missing `protocol` to `"h2"`, disguising unknowns as observed facts<br>• **🚨 Mis-Pairing (`sd_analyze.py:290-313`, `web/app.js:178-194`)**: Ignoring `task_ids` yields 6 negative latencies, 13/412 cross-task pairs, 14/50 wrong first commands<br>• **🚨 Broken Import (`skydive_trace.py:471-527`)**: Searches for `nettop_process.csv` and fails to import `net.raw.csv` from `sd.sh all` | **P0** |
| **UI Behavior Probes & Multimedia Recording**<br>`skydive-trace/probe/sdprobe.swift:76-171`<br>`skydive-trace/probe/sdoverlay.swift:30-128`<br>`macos/skydive-capture/{Recorder,Microphone,Movie,AudioTimeline}.swift` | • **PR #4 `skydive-capture`**: Single-process macOS 15+ native HEVC + 48 kHz zero-drift recording, CoreAudio hot-swap, and stall recovery<br>• `sdprobe`: 3,194 pointer moves, 224 clicks (216 with AX element), 70 app switches, 211 focus events, 180 window shows, 275 geometry updates | • **Complete scroll-wheel blind spot** (`sdprobe.swift:145`)<br>• Cannot separate **physical human input vs. synthetic `CGEvent`** (missing `.eventSourceUnixProcessID`)<br>• Misses 25ms rapid key bursts, short clicks, Unicode injection, and `SkydiveHelper` / `CopilotSkydive` windows<br>• `skydive-capture` lacks cross-process `clock-map.json` export, split-track audio diagnostics, multi-display cursor follow, and 60fps Benchmark preset | • `sdprobe.swift:150` and `sdoverlay.swift:31` both poll `CGWindowListCopyWindowInfo`<br>• `skydive_trace.py:322-403` `FrameSource` overlaps with `skydive-auto-record` screen recording | • **🚨 Critical Breakage (`sdoverlay.swift:38,41-49`)**: `name.isEmpty && w>=600 && h>=400 && layer<106` yields **0B** on `auto-s58`/`auto-s50` (only 11/38 historical runs captured non-empty OCR), missing all small panels (`397×166`/`509×116`/`28×40`) and high-`layer` overlays; external `fork /usr/sbin/screencapture` disk round-trips inevitably miss 67–150ms transient animations<br>• **Downsampling (`sdprobe.swift:112`)**: 50ms throttle yields 58.33ms median interval (≈17Hz), far below the 120Hz polling timer<br>• 15 of 82 historical `with_mic=true` bundles lack audio tracks; no automated post-capture health check | **P0–P1** |
| **Copilot Skydive Telemetry & Cross-App Alignment**<br>`bin/skydive-auto-record:206-237,438-525`<br>`~/Desktop/copilot-skydive-logs/` | • `events.jsonl` logs model calls, tool calls, `smart_turn.probe`, `speculative.outcome`, `terra.usage`, `turn.end`<br>• 435 event-referenced screenshot files exist 100% on disk | • **Missing physical execution loop**: Copilot runs do not attach `sdprobe` or per-process CPU/memory sampling—no ground-truth click landing coordinates, trajectory curves, or 0-FPS power profiles<br>• Only 216 / 2,902 `tool.call` rows carry `screen_changed`<br>• `summary.meta.json` lacks aggregated benchmark KPIs (P50/P95 TTFT, total TPM, Prompt Cache hit rate, 429 count, speculative hit rate) | • `tool.call` duplicates `raw_line` and `args.rawLine` **100% (2,902 / 2,902)**<br>• Adjacent `turn.start` / `user.input` text matches on 217/218 pairs; `assistant.raw_wire` / `assistant.reply` matches on 300/390 pairs<br>• 203 of 638 auto-saved screenshots are unreferenced; 36 are byte-identical duplicates within the same archive | • **🚨 Severe Observability Regression**: Newer `copilot-auto-*` bundles (49 dirs, 7,983 events) lost legacy `session-*` fields `t_ms` (0 vs. 2,582), fractional-second `ts` (0 vs. 2,579), `call_id`, `item_id`, `clock_video_offsets`, and `generation`; **85.0% (6,741 / 7,934)** of adjacent events share identical 1-second timestamps<br>• Original and Copilot archives use incompatible directory layouts and timeline schemas, blocking one-click side-by-side comparison | **P0** |

---

### A.2 Key Empirical Findings Summary

#### 1. Historical WebRTC Packet Capture & VideoToolbox Dual-Source Cross-Validation (Golden Samples)

Accounting for 53,405 UDP packets truncated by the 200B snaplen in `media.pcap` (so byte throughput must be computed from PCAP `origlen`, never `incllen`), matching active local ports from concurrent `nettop` snapshots reveals two high-value golden samples:

| Empirical Metric | `auto-s43-20261221-204856` | `auto-s53-20261223-165810` | Notes & Evidence Level |
|---|---:|---:|---|
| Candidate video RTP PT / matched packets | PT 98 / 1,862 pkts | PT 98 / 2,767 pkts | **Observed** |
| Observed span / unique RTP `ts` / Marker count | 53.2s / 1,494 / 1,494 | 30.0s / 1,474 / 1,474 | Inferred media clock `90,006 Hz` / `89,825 Hz` |
| **RTP Timestamp-derived FPS** | **28.09 fps** | **49.19 fps** | Whole-second distribution: S43 P25/50/75 = `8 / 18 / 52.25 fps`; S53 = `46.5 / 50.0 / 53.5 fps` |
| **Co-window VCP `tx_fps` mean** | **27.86 fps** | **48.41 fps** | Agreement between two independent sources within **0.8% / 1.6%** (**Corroborated**) |
| Encoded frame resolution | `1056×532` | `1056×532` | Across all 695 active VCP samples: `1056×532` = 485, `1024×660` = 208; median active `enc_fps` **43.91 fps**, `tx_fps` **43.86 fps** |

In addition, `auto-s43` carries a steady uplink audio candidate stream: `PT=111`, 2,674 packets over 53.5s (≈ `50.02 pkt/s`, inferred media clock ≈ `47,999 Hz`, matching 48 kHz / 20 ms real-time audio framing). Strict epistemic boundaries still apply: **a payload type number alone cannot prove the codec, encoder `tx_fps` does not equal remote model consumption FPS, and 1,412 `enc_fps=0` encoder log lines cannot be equated directly with App UI 0-FPS hibernation**.

#### 2. Quantitative Audit of CFNetwork, SQLite & Pairing Reliability

- **Untapped CFNetwork fields**: Across 40 reports there are 384 transaction summaries—302 with `reused=1`, 82 with connection and protocol fields, and all 384 carrying `request_start_ms`, `request_duration_ms`, `response_start_ms`, and `response_duration_ms`. Today `sd_analyze.py:69-78` consumes only total duration and byte counts, while `sd_log.py:36` hardcodes `"h2"` whenever `protocol` is absent.
- **SQLite correlation errors**: Across 40 `db.jsonl` files there are 1,834 `reasoning` metadata records, 222 `command`, 495 `command_result`, 133 `task`, and 5 `user_text` rows. Re-running the current window heuristics shows:
  - `sd_analyze.py:290-313`: **6 negative first-result latencies** among 208 commands with results, and **13 completely disjoint `task_ids`** among 412 pairs where both records contain `task_ids`.
  - `skydive-trace/web/app.js:178-194`: Out of 50 archive-scoped tasks, 49 match a command within 30s, yet only 19 match that task's ID, 16 have no ID, and **14 explicitly belong to a different task**, systematically skewing Viewer TTFC/P50 metrics.

#### 3. Historical Recording Health & Two-Generation Copilot Event Format Comparison

- **Health audit of 106 historical `.mov` files**: 106/106 video streams are readable (97 HEVC / 9 H.264), 72 contain AAC audio (71 non-silent with RMS > −50 dBFS for ≥300ms), 4/72 show A/V duration delta >100ms; **15 of 82 automatic archives marked `with_mic=true` and `screencapture_rc=0` actually contain no audio track**.
- **Two-generation regression in Copilot `events.jsonl`**:

| Metric | Legacy `session-*` (26 dirs) | New `copilot-auto-*` (49 dirs) | Impact |
|---|---:|---:|---|
| Total events | 2,582 | 7,983 | — |
| Events with `t_ms` | 2,582 | **0** | Cannot measure SSE delta → first click or barge-in cutoff latency precisely |
| Events with fractional-second `ts` | 2,579 | **0** | **6,741 / 7,934 (85.0%)** adjacent events share an identical 1-second timestamp |
| Events with `call_id` / `item_id` | 484 / 111 | **0 / 0** | Same-second concurrent tool calls & replies lack deterministic causal chains |
| Bundles with `clock_video_offsets` | 22 dirs | **0 dirs** | Frame-accurate alignment between telemetry and `recording.mov` is broken |

---

## Part B — High-Value, Compliant, Non-Invasive Next-Gen Signals (Ranked by ROI & Feasibility)

### Compliance Boundary & Evidence Grading Policy

- **Hard Compliance Red Lines**: Every signal relies exclusively on public macOS frameworks (`pktap` BPF, CoreGraphics `.listenOnly` event taps, `AXObserver`, ScreenCaptureKit, `kqueue`, SQLite `mode=ro`, Unified Logging, `libproc`) and authorized read-only local config/telemetry files. **Strictly prohibited**: binary modification or hook injection, TLS/SRTP/SQLite ciphertext decryption, TCC/SIP bypass, or capturing plaintext user keystroke characters.
- **Four-Level Evidence Scale** (enforced across all future reports and Viewers to prevent presenting inferences as observations):
  - **`A · Observed`**: Direct raw observations (MOV PTS, window geometry, `VCPRateControlSession` fields, `CGEvent` coordinates & source PID).
  - **`B · Corroborated`**: Cross-verified by two independent observation sources (e.g., RTP Timestamp FPS matching VCP `tx_fps` within <2%).
  - **`C · Inferred`**: Principled heuristic attribution (e.g., correlating window geometry shifts with command timestamps, Bezier curve fit of cursor motion).
  - **`Unknown`**: Unobservable black-box internals (e.g., original app's remote LLM tokens/Prompt Cache, undecrypted payload semantics, absent protocol fields).

### B.1 Next-Gen Signal Ranking (ROI × Feasibility)

| Rank | New Signal Goldmine | ROI | Feasibility | Public macOS Mechanism & Collection Method | Core Engineering & Competitive Intelligence Value |
|---|---|---:|---:|---|---|
| **#1** | **macOS `pktap` Per-Process Capture + Decrypt-Free RFC 3550 RTP/RTCP/DTLS Per-Frame Profiling** | **Very High (10/10)** | **High (10/10)** | Replace `-i en0` IPv4 filtering with `tcpdump -i pktap,any -k -Q proc=Skydive` (natively crosses IPv4/IPv6/`en0`/`utun*` VPN with kernel-level per-process filtering and captures `udp port 443` QUIC); add `DLT_PKTAP` (258) support in `pcap_explain.py` while retaining plaintext RTP `ts`/`seq`/`marker`/`SSRC` and DTLS `ct=23` packet cadence, cross-validated against `VCPRateControlSession` `tx_fps`/`idr_fps`. | Permanently eliminates 24B empty pcaps; quantitatively reveals dynamic screen send FPS (8–53 fps ramp up/down triggers), 20ms/48kHz audio packet cadence & DTX silence-to-speech transitions, downlink DataChannel burst cadence, and RTCP PLI/FIR feedback frequency without decryption; emits explicit capture state enums (`MEDIA_CONFIRMED` / `MEDIA_CANDIDATE` / `SOCKET_ONLY` / `CAPTURE_EMPTY` / `ATTRIBUTION_UNKNOWN`) to eliminate false attribution. |
| **#2** | **Unified `CMClockGetHostTimeClock` Millisecond Timeline + `.listenOnly` `CGEventTap` + `AXObserver` + Synthetic Source PID Attribution** | **Very High (10/10)** | **High (9/10)** | Rewrite `sdprobe.swift`: replace 120Hz/50ms polling with `CGEvent.tapCreate(..., options: .listenOnly)` (capturing pointer coordinates, key/scroll timestamps, and physical state only—never typed characters), reading `.eventSourceUnixProcessID` / `.eventSourceStateID`; add `AXObserver` push listeners for `kAXFocusedUIElementChanged` / `kAXValueChanged` / `kAXWindowCreated` / `kAXMoved`; anchor nanosecond timestamps to `CMClockGetHostTimeClock()` shared with `skydive-capture`. | Captures `scrollWheel` (pixels/lines/momentum), raw 60–240Hz pointer velocity/curvature curves, and 25ms rapid key bursts; **cleanly separates physical human intervention vs. Skydive/Copilot synthetic `CGEvent`s**, distinguishes **System Cursor vs. Agent Cursor**, and closes the loop via `AXObserver` + first visual frame change to prove whether every click actually took effect. |
| **#3** | **Full-Table `primary.sqlite3` `kqueue` WAL Incremental Watcher + Reliable Correlation** | **High (9/10)** | **High (9/10)** | Watch `primary.sqlite3-wal` writes via `kqueue` (`EVFILT_VNODE`) to wake short-lived `sqlite3` `mode=ro` reads using `PRAGMA data_version` and ID/timestamp cursors across all tables: **`tasks`, `history_items`, `files`, `file_task_refs`, `file_item_refs`, `pending`, `history_blobs`, `history_session`, `rtc_reservation`, `state`** (public ciphertext metadata only; no decryption). | Eliminates 0.4s/0.5s full-DB copy churn; exposes VFS memory/draft creation and update cadence, `pending` review queue dwell time, `rtc_reservation` reuse cycles, and blob persistence strategy; prioritizes `task_ids` / `session` / `window` / `item` correlation to fix Command→Result and Task TTFC cross-talk. |
| **#4** | **ScreenCaptureKit In-Memory Full-Overlay Capture (Rewrite `sdoverlay.swift`)** | **High (9/10)** | **High (8/10)** | Remove external `Process("/usr/sbin/screencapture")` forks and temp PNG disk I/O; use `SCContentFilter(desktopIndependentWindow:)` at 5–10Hz in memory across **all visible overlays** of the target process (relaxing `width`/`height`/`name`/`layer` filters to cover Blossom, Narration, Ink, Canvas, and compact panels), firing async Vision OCR only when pixel fingerprints change. | Eliminates `overlay.jsonl` 0B blind spots; captures Blossom morph transitions, Narration dwell/wipe timing, streaming Ink text expansion, and compact panel geometry evolution at minimal overhead while separating whole-window motion from internal shader morphing. |
| **#5** | **`com.openai.sky.dive` `UserDefaults` & Statsig Feature Gate Version Diff** | **High (8/10)** | **High (10/10)** | Read-only snapshot of `defaults read com.openai.sky.dive` at capture start/stop (verified to contain plaintext `skydive.startupModels`, `skydive.launcherInput`, `skydive.nativeMic`, `SkydiveCommitSHA`, and `com.Statsig.InternalStore.localStorageKeyV2`), persisting only structured fields and cross-version diffs (`defaults_snapshot.json`). | Zero-intrusion, near-zero-cost tracking of default model changes, Statsig feature-gate rollouts, input modes, and native microphone policies across every auto-update of the original client. |
| **#6** | **Dual-Process Full-Subsystem Unified Logging (`os_log`: `Skydive` + `SkydiveHelper`) & CFNetwork Phase Timings** | **Med-High (8/10)** | **High (9/10)** | Expand `log stream` predicate to `process IN {"Skydive", "SkydiveHelper"}` subscribing to `com.openai.*`, `com.apple.screencapturekit`, `com.apple.coreaudio`/`AVFAudio`, `com.apple.VideoToolbox`, and `com.apple.TCC`; preserve all VCP fields (`input_fps`/`enc_fps`/`tx_fps`/`idr_fps`/`refresh_fps`/`baselayer_fraction`) and all CFNetwork phase timings (DNS/TCP/TLS/request/response/`reused`), tagging absent protocols as `unknown`. | Captures dynamic SCStream resolution/FPS reconfigurations, Bluetooth audio route switches, AudioUnit start/stop, `SkydiveHelper` permission/wake coordination, VideoToolbox keyframe (`idr_fps`) triggers, and HTTP connection reuse quality (explicitly marking that HTTP latency ≠ LLM TTFT). |
| **#7** | **`proc_pidinfo` 2Hz Process CPU / Memory / Wakeups & 0-FPS Hibernation Profile** | **Med-High (9/10)** | **Med-High (8/10)** | Embed `libproc` (`proc_pidinfo` `PROC_PIDTASKINFO`) inside `sdprobe` for zero-permission 2Hz sampling of CPU%, `phys_footprint`, threads, and wakeups for `Skydive`, `SkydiveHelper`, and `CopilotSkydive` into `perf.jsonl`; optionally layer `powermetrics --samplers gpu_power,tasks` or Instruments Metal System Trace in short lab runs. | Quantitatively compares true CPU/memory/GPU cost across six states (**Idle Capsule / Composing / Listening (silent vs. voiced) / Working / Muted-Dormant / Hidden**), strictly distinguishing "0 encoder FPS / 0 frame diff / 0 DisplayLink / 0 GPU submissions" to enforce Copilot's 0-FPS hibernation red line. |
| **#8** | **Same-Audio-Fixture Original vs. Copilot Millisecond Golden Benchmark** | **Very High (10/10)** | **High (9/10)** | Use the voiced endpoint of standardized 24 kHz WAV Audio Fixtures as the shared `T=0` anchor; run original Skydive and Copilot Skydive **alternately** from identical initial desktop states (avoiding focus contention), reusing `skydive-capture` (Archive 12fps / Benchmark 60fps dual presets) + new `sdprobe` to emit neutral `timeline.jsonl` and a `skydive-compare` side-by-side scorecard. | Establishes a fair, reproducible end-to-end UX baseline: **speech stop → first HUD feedback, speech stop → first correct action, action → first effective visual change, settle → next action, barge-in stop → old action halt, effective actions/min, power draw, and cursor smoothness**; Copilot adds internal metrics (ASR commit, LLM TTFT, Prompt Cache, TPM, 429s, speculative hit rate). |

### B.2 Key Technical Constraints & Anti-Misattribution Guardrails

1. **Epistemic limits of network metadata**: STUN primarily reflects ICE connectivity checks and keepalives; UDP/QUIC packet size spikes cannot be equated directly to video I-Frames (the most reliable keyframe evidence is existing VCP `idr_fps`), nor can QUIC/DTLS inter-packet gaps be treated as remote LLM inference TTFT.
2. **Dual-cursor and trajectory-fitting boundaries**: System mouse events (`CGEventTap`) and the original app's custom-rendered Agent Cursor (`CGWindowList` geometry + local frame tracking) must occupy separate tracks to compare arrival skew and click-ring offset; even a tight Bezier trajectory fit must be tagged `C · Inferred`, never claimed as verified internal code.
3. **SQLite WAL timestamp semantics**: `primary.sqlite3-wal` `mtime` reflects local disk flush / transaction commit time rather than server-side command generation time; correlation must still anchor on each record's `created` field aligned to the unified host clock.
4. **Dual recording presets (Archive vs. Benchmark)**: PR #4's default 12fps (`83.3ms`/frame) is ideal for long-term archival and bulk QA, but cannot resolve `67ms`-class micro-animations; short controlled benchmark runs need an explicit `--fps 60` (`16.7ms`/frame) preset.

---

## Part C — Phased Modernization Roadmap (Phase 1 / Phase 2 / Phase 3)

### Target Unified Clock & Event Aggregation Architecture

```mermaid
flowchart TD
    A[skydive-capture Video/Audio PTS] --> T[Unified CMClockGetHostTimeClock Timebase]
    B[sdprobe: CGEventTap .listenOnly + AXObserver + proc_pidinfo] --> T
    C[sdoverlay: ScreenCaptureKit In-Memory Capture + Incremental OCR] --> T
    D[pktap Per-Process Capture + RTP/DTLS Metadata] --> T
    E[Unified Log: Skydive + SkydiveHelper + CFNetwork + VCP] --> T
    F[SQLite kqueue WAL Incremental Watcher All Tables + UserDefaults Diff] --> T
    G[Copilot Native events.jsonl Restoring Milliseconds & Monotonic Clock] --> T

    T --> J[Neutral Schema v2: timeline.jsonl + clock-map.json]
    J --> K[Causal Correlation + 4-Level Evidence Tagging A/B/C/Unknown]
    K --> L[skydive-trace Viewer Playback]
    K --> M[capture-health.json Integrity Gate]
    K --> N[skydive-compare Golden Benchmark & autonomous-qa-loop]
```

### Phase 1 (P0 · Stop the Bleeding & Restore Trust in Existing Data | Est. 2–3 Engineering Days)

Goal: **Eliminate 0B/24B capture failures, remove false attribution and disk churn, and make existing observation assets 100% trustworthy and reproducible.**

| ID | Target Modules / Files | Concrete Deliverables & Acceptance Criteria |
|---|---|---|
| **1.1** | `skydive-observe/sd.sh`<br>`skydive-observe/pcap_explain.py`<br>`wireshark-profile/dfilter_buttons` | • Switch `sd.sh` `capture`/`all` to macOS `tcpdump -i pktap,any -k -Q proc=Skydive` (crosses IPv4/IPv6/`en0`/`utun*`, includes `udp port 443` QUIC); consolidate `net` and `flows` into one `nettop` process.<br>• Add `DLT_PKTAP` (258) support in `pcap_explain.py`, retain RTP `ts`/`seq`/`marker`/`SSRC`, emit dynamic FPS curves grouped by `(out, ssrc, pt)`, and compute byte totals strictly from `origlen`.<br>• Update `wireshark-profile/dfilter_buttons` to mark dynamic PT / DataChannel filters as candidate heuristics; add unit tests covering synthetic `pktap` + RTP timestamp FPS calculation. |
| **1.2** | `skydive-observe/sd_log.py`<br>`skydive-observe/sd_analyze.py`<br>`skydive-trace/web/app.js`<br>`skydive-trace/skydive_trace.py` | • Unify VCP regex and CFNetwork parsing across `sd_log.py` and `skydive_trace.py`, preserving `tx_fps`/`idr_fps`/`refresh_fps` and DNS/TCP/TLS/request/response phase timings; change missing protocol default in `sd_log.py:36` to `"unknown"`.<br>• Auto-invoke `pcap_explain.py` from `sd_analyze.py` on `media.pcap`, remove hardcoded `Microsoft Global Secure Access` blame, and emit the 5-state capture status enum.<br>• Fix Command→Result and Task TTFC pairing in `sd_analyze.py:290-313` and `web/app.js:178-194` by prioritizing `task_ids` / `session` / `item`, explicitly reporting unmatched and negative-latency samples.<br>• Upgrade `skydive_trace.py:471-527` to import `sd.sh all` directories directly (`net.raw.csv`/`flows.raw.csv`/`db.jsonl`/`http.raw.log`/`overlay.jsonl`) without re-querying a drifted live DB; deduplicate `log stream` spawns between `bin/skydive-auto-record` and `sd.sh`. |
| **1.3** | `skydive-observe/sd_db.py` | • Replace 0.5s full-DB copies with `kqueue` (`EVFILT_VNODE`) watching `primary.sqlite3-wal` + short-lived `mode=ro` transactions + `PRAGMA data_version`; cover all tables (`tasks`, `history_items`, `files`, `file_task_refs`/`file_item_refs`, `pending`, `history_blobs`, `history_session`, `rtc_reservation`, `state`).<br>• Snapshot read-only `defaults_snapshot.json` at start/stop (`SkydiveCommitSHA`, `skydive.startupModels`, Statsig gate summary & diff). |
| **1.4** | `skydive-trace/probe/sdoverlay.swift` | • Replace external `/usr/sbin/screencapture` forks with `SCContentFilter(desktopIndependentWindow:)` 5–10Hz in-memory capture + async Vision OCR on pixel-fingerprint change; relax size/name/layer filters to cover Blossom/Narration/Ink/small panels and verify non-empty `overlay.jsonl` output. |
| **1.5** | `bin/skydive-auto-record` (+ Copilot telemetry contract) | • Add post-archive health validation writing `capture-health.json` (video codec/duration, AAC track presence & non-silent RMS, A/V duration delta, event completeness, screenshot reference coverage).<br>• Coordinate with Copilot Skydive to restore `t_ms`, monotonic `host_time_ns`, `event_id`, `seq`, `turn_id`, `call_id`, and `response_generation` in `events.jsonl` while deduplicating `tool.call`'s `raw_line`/`args.rawLine`; enrich `summary.meta.json` with P50/P95 TTFT, total TPM, Prompt Cache hit rate, 429 count, and speculative hit rate. |

### Phase 2 (P1 · Unified Host Clock, Push-Based Probe & Power/Dual-Process Profiling | Est. 4–5 Engineering Days)

Goal: **Bridge A/V PTS and multi-source events onto one millisecond host-clock timebase, closing the action-effect causal loop and power baseline.**

| ID | Target Modules / Files | Concrete Deliverables & Acceptance Criteria |
|---|---|---|
| **2.1** | `macos/skydive-capture/{Recorder,Movie,Microphone}.swift`<br>`bin/skydive-auto-record` | • Export `clock-map.json` on recording stop (capturing first-frame `epoch` `CMClockGetHostTimeClock()` nanoseconds, wall-clock pairing, and frame-rate mapping) for frame-accurate alignment between `recording.mov` and every event stream.<br>• Add `--preset benchmark` (60fps, 16.7ms/frame) and an optional split-audio diagnostic mode (preserving isolated system/mic dry tracks for echo and barge-in root-cause analysis). |
| **2.2** | `skydive-trace/probe/sdprobe.swift` | • Upgrade to a push-based `CGEventTap (.listenOnly)` + `AXObserver` probe: capture `scrollWheel`, 60–240Hz pointer geometry (no typed characters), and `.eventSourceUnixProcessID`/`.eventSourceStateID` synthetic attribution, supporting `--target-processes Skydive,SkydiveHelper,CopilotSkydive` to observe both clients symmetrically.<br>• Embed `libproc` (`proc_pidinfo` `PROC_PIDTASKINFO`) 2Hz sampling into `perf.jsonl` (CPU%, `phys_footprint`, threads, wakeups) and emit `action-effects.jsonl` (click → AX delta → first window visual delta). |
| **2.3** | `skydive-observe/sd.sh`<br>`skydive-observe/sd_log.py` | • Expand Unified Logging to both processes (`Skydive` + `SkydiveHelper`) and `com.openai.*`, `com.apple.screencapturekit`, `com.apple.coreaudio`/`AVFAudio`, `com.apple.VideoToolbox`, and `com.apple.TCC`.<br>• Ship unified **Event Journal Schema v2** (strictly separating `host_time_ns`, `observed_host_time_ns`, `video_pts_ms`, `confidence`, and `timing_uncertainty_ms`): |

```json
{
  "schema_version": 2,
  "run_id": "run-42",
  "source": "window",
  "event": "panel.geometry_changed",
  "seq": 184,
  "host_time_ns": 839181231000,
  "observed_host_time_ns": 839181245000,
  "video_pts_ms": 1234.5,
  "display_id": 1,
  "confidence": "observed",
  "timing_uncertainty_ms": 16.7
}
```

### Phase 3 (P2 · Dual-Client Golden Benchmark Platform & Autonomous QA Loop Integration | Est. 1 Week)

Goal: **Converge black-box observation and white-box telemetry into a single standard bundle directly powering `skydive-autonomous-qa-loop` and release gating.**

1. **Standardized Dual-Client Archive Layout**: Both original Skydive and Copilot Skydive converge onto an isomorphic bundle layout:
   ```text
   run/
   ├── manifest.json          # Host env, App version, defaults_snapshot, capture preset (archive/benchmark)
   ├── recording.mov          # PR #4 native HEVC + 48kHz AAC
   ├── clock-map.json         # Exact CMClockGetHostTimeClock <-> MOV PTS mapping
   ├── timeline.jsonl         # Neutral Schema v2 merged timeline (with A/B/C/Unknown evidence grading)
   ├── capture-health.json    # Automated A/V & telemetry integrity verdict
   ├── network-summary.json   # pktap capture state + RTP dynamic FPS / DataChannel / CFNetwork summary
   ├── encoder-stats.jsonl    # Full VCP per-interval stats (incl. tx_fps / idr_fps)
   ├── action-effects.jsonl   # CGEventTap + AXObserver causal action-effect chain
   ├── perf.jsonl             # 2Hz CPU / memory / 0-FPS hibernation profile
   ├── metrics.json           # Standardized external UX metrics (+ Copilot internal metrics)
   └── report.html            # Interactive timeline & evidence-graded report
   ```
2. **Launch `skydive-compare <orig_dir> <copilot_dir>` One-Click Golden Benchmark Tool**: Aligns both timelines on `T=0` (voiced endpoint of a standardized 24 kHz WAV Audio Fixture), generates a side-by-side quantitative scorecard (speech stop → HUD feedback, speech stop → first effective action, inter-step gap, effective actions/min, barge-in cutoff latency, dynamic video FPS & bandwidth, cursor smoothness, Idle/Active power draw), and plugs into `skydive-autonomous-qa-loop` local benchmark scenarios as an automated release regression gate.

---

## Appendix: Verified Repository File Path Index (`origin/main@12d0f4b`)

| Repo-Relative Path | Referenced Role in This Audit |
|---|---|
| `bin/skydive-auto-record` | Daemon triggers, `mode=ro` DB watcher, dual `sd.sh media`/`all` orchestration, HEVC `compact`, and `summary.meta.json` |
| `macos/skydive-capture/Recorder.swift` | PR #4 native ScreenCaptureKit + AVFoundation single-process capture entry point |
| `macos/skydive-capture/Microphone.swift` | CoreAudio default-input hot-swap & `CMSyncConvertTime` host-clock conversion |
| `macos/skydive-capture/Movie.swift` | Video first-frame `epoch`, 48kHz mix placement, stall handling, and packet/peak stats |
| `macos/skydive-capture/AudioTimeline.swift` | 48kHz mono zero-drift audio mixing timeline |
| `skydive-observe/sd.sh` | `capture`/`tls`/`all` packet capture (IPv4/`en0` failure point), dual `nettop`, probe & log orchestration |
| `skydive-observe/pcap_explain.py` | RFC 7983/3550 header parser (L145-146 drops RTP `ts`, missing `DLT_PKTAP`) |
| `skydive-observe/sd_db.py` | `primary.sqlite3` 0.5s full-DB copy poller (reads only 2 tables, misses 5+ tables) |
| `skydive-observe/sd_log.py` | `CFNetwork` (L36 hardcoded `"h2"`) & `VCPRateControlSession` (L15 drops `tx_fps`/`idr_fps`) parser |
| `skydive-observe/sd_analyze.py` | Report generator (L290-313 window mis-pairing, L478 skips `media.pcap`, L488-496 hardcoded GSA blame) |
| `skydive-trace/probe/sdprobe.swift` | 120Hz polling probe (L112 50ms downsample, L145 no scroll wheel, no synthetic source PID) |
| `skydive-trace/probe/sdoverlay.swift` | Overlay OCR probe (L38 overly strict filter causing 0B output, L41-49 external `screencapture` fork) |
| `skydive-trace/skydive_trace.py` | Web Trace server (L147-216 0.4s full-DB copy, L471-527 import incompatible with `sd.sh all`) |
| `skydive-trace/web/app.js` | Front-end metric derivation (L178-194 global 30s first-command task mismatch) |
| `wireshark-profile/dfilter_buttons` | Wireshark quick-filter buttons (L3-5 hardcoded dynamic RTP PT & DataChannel assumptions) |
