> 🌐 Language: **English** | [简体中文](./skydive-trace-explorer-design.md)

# Skydive Trace Explorer Visual Diagnostic Platform Design & Deep Copilot Telemetry Audit

> **Verification Baseline**: `ZhaoChaoqun/skydive-observe-helper` @ `origin/main` (`24db85d`)  
> **Empirical Sample (Golden Fixture #1)**: `~/Desktop/copilot-skydive-logs/copilot-auto-5f1ef3af-20261224-214343/` (`events.jsonl` 1,254 lines / 29 event names, `recording.mov` 600,351,724 B, `frames/` 46 images, `summary.meta.json`, `summary.md`)  
> **Roundtable Consensus**: Joint empirical audit and architecture design by **Copilot + Claude + Codex + Grok**, with all `skydive-observe-helper` paths and line numbers cross-verified on `origin/main` (`24db85d`); upstream `Copilot-Skydive` Swift paths and line numbers reference the same-day read-only source audit.  
> **Participation Disclosure**: In this multi-agent roundtable, the **Gemini session was halted by a loop guard (`[The previous response was interrupted before it completed.]`)** and produced no usable design output; this document contains no speculation about Gemini's views.  
> **Related Document**: Downstream companion to [`docs/observe-helper-audit-and-nextgen-signals.en.md`](./observe-helper-audit-and-nextgen-signals.en.md) (capture foundation and signal completeness audit), focusing on **offline archive telemetry auditing, minimal non-breaking instrumentation patches, and a human-friendly multi-view visual diagnostic platform**.

---

## Executive Summary

`skydive-observe-helper` has already landed hardware HEVC compression (`d08aa44`) and the macOS 15+ single-process zero-drift recorder `macos/skydive-capture/` (`12d0f4b`) on `main`, yet engineers diagnosing Copilot Skydive UX regressions are still forced to manually eyeball alignment across a multi-hundred-MB `.mov`, 1,200+ lines of JSONL, and dozens of disconnected JPEGs.

A line-by-line empirical audit of the live archive `copilot-auto-5f1ef3af-20261224-214343` surfaced four decisive root-cause facts:

1. **Severe 1-second timestamp quantization**: **0 / 1,254** lines in `events.jsonl` contain fractional seconds; all events collapse into 133 whole-second buckets, **89.47% (1,121 / 1,253 pairs)** of adjacent events share the exact same second, peak crowding hits **38 events/second** (`13:45:15Z`), and there is no frame-0 clock anchor linking `recording.mov` to the log (local naive `started_at` vs. UTC `Z` events differ by an 8-hour representation offset, plus a **386 ms** duration gap).
2. **Critical coordinate-space geometry mismatch**: All 19 `ws.event(out, turn.input)` rows declare `picture_w=1056, picture_h=594`, yet **21 / 46 JPEGs on disk are actually `1056×714`** (the bottom `120px` is a multi-display thumbnail strip composited by `MultiDisplayComposition.swift:201`), while the other 25 continuation frames revert to `1056×594`. Projecting crosshairs against total JPEG height **systematically shifts Y coordinates downward by ~20% (~120px)**.
3. **High-volume duplication alongside broken causal links**: `tool.call` accounts for 49.0% of lines (614 rows, of which 506 are `press` = 82.4%) and 59.9% of bytes, duplicating `raw_line == args.rawLine` and `tool == args.kind` 100% of the time; `assistant.reply` copies the entire `raw_wire` verbatim 88.1% of the time (37 / 42) when prose is absent. Meanwhile, `tool.call.screenshot` is non-empty on **0 / 614** calls, **27 / 46 frames are orphaned**, `AppState.phase` has **0 events**, and all 14 speculative misses (87.5% miss rate) omit `partial` vs. `final` text diffs.
4. **Static `file://` playback cannot handle multi-hundred-MB videos**: Double-clicking a standalone HTML file over `file://` cannot reliably seek a 600 MB `.mov` (no HTTP `Range` / `206 Partial Content`), whereas the existing `skydive-trace/skydive_trace.py:578-581` loads entire files into memory with `path.read_bytes()` and starts invasive live probes/DB pollers.

To solve this cleanly, we specify **Skydive Trace Explorer**—a **strictly read-only, zero-external-dependency (Python stdlib + vanilla HTML/SVG/Canvas), single-playhead (`t_ms`) five-view visual diagnostic platform**, paired with a minimal non-breaking `TelemetryLogger.swift` patch and a **3-file, 2-day shippable MVP** (`explore/build_index.py`, `explore/serve.py`, `explore/index.html`).

---

## Part 1 — Empirical Telemetry Audit (`5f1ef3af`)

### 1.1 Empirical Baseline: `copilot-auto-5f1ef3af-20261224-214343`

| Dimension | Measured Value | Key Facts & Diagnostic Impact |
| --- | --- | --- |
| `recording.mov` | `600,351,724 B` (`572.54 MiB`) | `4096×2304` H.264 Main L6.0 VFR (10,315 frames, `avg=50.85 fps`, 175 keyframes, IDR interval `1.00s–2.00s`) + AAC LC 48kHz Stereo, duration **`202.833–202.834s`**; `moov` atom sits at the file head (offset `20 B` / `258 KB`, `+faststart` enabled), natively supporting instant HTTP Range seeking |
| `summary.meta.json` | `duration_sec = 203.22` | `started_at = 2026-12-24T21:43:43.889682` → `ended_at = 2026-12-24T21:47:07.110585` (local naive ISO without timezone); `prompts` lists **20 items** (actually 19 turns; see D1) |
| `events.jsonl` | `325,406 B`, **`1,254` lines / `29` event names** | Whole-second UTC `13:43:43Z` → `13:47:04Z` (201s span), **`0 / 1,254`** contain fractional seconds, only `133` unique second buckets, **`89.47%` (1,121 / 1,253)** adjacent pairs share the same second, peak **`38` events/sec** (`13:45:15Z`) |
| `frames/` | **`46` JPEGs** (`44` unique by content) | Only **`19`** are referenced in `events.jsonl`, leaving **`27` orphan frames**; dimensions split between `1056×594` (25) and `1056×714` (21); 2 pairs are byte-identical duplicates |
| Turns & LLM Responses | **`19` Turns** (12 `completed` / 7 `interrupted`) | `105` `ws.event` rows: `44` `in/response.created`, `42` `in/response.done` (**2 unclosed orphan responses on T06 & T08**), `19` `out/turn.input` (23+ continuation requests unlogged) |
| Token & Cache Load | **`42` `terra.usage` calls** | Totals: `input = 786,210`, `cached = 709,229` (**`90.21%`**), `uncached = 76,981`, `output = 2,891`, `reasoning = 0`; **observed 60s rolling peak** (`13:46:00Z–13:46:59Z`, `@+196s`, 13 calls): `input 344,018 + output 1,614` = **`345,632` tokens/60s** (`uncached+out = 35,912`) |
| Tool Execution Ledger | **`614` `tool.call` rows** (`ok=false`: 0) | **49.0%** of lines and **59.9%** of bytes (`194,426 B` payload / `195,040 B` incl. newlines); `press` accounts for **`506` (82.4%)**, followed by `ink(49)`, `sleep(14)`, `stop(12)`, `move(9)`, `click(9)`, `text(5)`, `hotkey(3)`, `annotations.clear(3)`, `canvas(2)`, `circle(2)` |
| Speculative Execution | **`16` `speculative.outcome` rows** | **`2` Hits** (T10 `L660` `head_start_ms=1147.2`, T16 `L1158` `head_start_ms=346.8`, both `buffered_chars=0`), **`14` Misses (87.5% Miss)**: 13 `text_mismatch` + 1 `cancelled` |

> **Why `5f1ef3af` is an ideal Golden Fixture #1**: One 3.4-minute recording exercises normal multi-step automation (T01 Teams), premature empty-canvas completion (T02), protective foreground-switch abort (T05 `rapid_press_burst.aborted`), high-speed 2048 key bursts (T05 204 / T13 276 `press` calls), post-turn ghost cancellation (T07), unacted voice coalescing (T12→T13), two watermark-pruned Prompt Cache cliffs (T06→T07, T16→T17), and destructive `clear` without restoration (T18).

---

### 1.2 Duplicated & High-Noise Fields

**Guiding Principle**: Keep raw event logs immutable and never delete fields before disambiguating semantics—**clarify field contracts first, eliminate pure redundancy on write, and fold bursts during indexing/rendering**.

| ID | Duplicate / Noise Pair | `5f1ef3af` Evidence | Root Cause & Semantic Distinction | Remediation |
| --- | --- | --- | --- | --- |
| **D1** | `turn.start` vs. `user.input` | **19 / 19** pairs; **18 / 19** identical text; only T13 (`L729–L731`) diverges via `voice.unacted_coalesced` | `DesktopSession.swift:1024-1025` emits both back-to-back. On T13, `turn.start.prompt` holds the coalesced `[Earlier unexecuted voice]... [Latest voice]: as soon as possible.` while `user.input.text` holds only the final utterance `as soon as possible.`. The two are **semantically distinct**, yet `bin/skydive-auto-record:206-232`'s `extract_deduplicated_prompts()` deduplicates by `(sid, turn, text)`, splitting T13 into 2 entries (20 prompts for 19 turns) | Split contracts explicitly: `user.input` stores `utterance_final_text`, `turn.start` stores `effective_prompt` + `coalesced_utterance_ids` (omitting duplicate text when uncoalesced); fix `bin/skydive-auto-record:206` to prefer `turn.start` per `(sid, turn)` |
| **D2** | `assistant.raw_wire` vs. `assistant.reply` | **42 / 42** pairs; **37 / 42 (88.1%)** byte-for-byte identical | `DesktopSession.swift:1948-1955` falls back to writing full `rawOutput` into `assistant.reply` whenever `proseReply` is empty (e.g., logging `ink text1 …\nstop` twice). Only 5 responses carry genuine prose (e.g., T02 `L130` vs. `L131` `"给你画一朵花。"`), misleading diagnostics into treating raw DSL as narration | **Never fall back to `raw_wire` inside `assistant.reply`** when prose is empty (omit `assistant.reply` or add optional `prose_text` directly onto `assistant.raw_wire`) |
| **D3** | `assistant.first_token` vs. `protocol.ab_timing(stage="first_token")` | **44 / 44** strictly adjacent pairs (within 88 `protocol.ab_timing` rows) | `DesktopSession.swift:1328-1331` writes two rows in the same callback: the former has only a 120-char `preview`, while the latter carries `first_token_ms`, constant `schema_prompt_chars=8723`, and stale `command_protocol="skydive_31"`. Note: `protocol.ab_timing(first_command_dispatch)` (44) vs. `turn.ttf_action` (12) are **not duplicates**—the former measures protocol dispatch, the latter measures OS action landing, though naming is unclear | Merge the first two into one `llm.first_token` (`call_id`, `ttft_ms`, `preview`); in the UI, explicitly label `first_command_dispatch` vs. `turn.ttf_action` as "Dispatch vs. Execution" |
| **D4** | Duplicate consecutive `speculative.outcome` Miss rows | **16** total; `L117` & `L119` (T1 `13:44:14Z`) and `L679` & `L681` (T10 `13:45:43Z`) emit identical `reason="text_mismatch"` in the same second | Bookending `voice.partial_shadow_eval` (`L118` / `L680`) without a `speculation_id`, making it impossible to distinguish double-logging vs. multiple superseded partial candidates | Assign monotonic `speculation_id` + `candidate_revision`, emitting `speculative.outcome` strictly once on terminal state |
| **D5** | `smart_turn.probe` chatter + intra-row duplicate field | **64** rows: `43` `hold`, `19` `commit`, `2` `max_silence_commit`; **62 / 64** duplicate `prob == smart_turn_prob` | `hold` probes log every ~150ms and keep legacy rename alias `smart_turn_prob` | Drop `smart_turn_prob` in favor of `prob`; Explorer primary track renders `commit`/`max_silence_commit` + final `hold` by default, expanding full probes on zoom/click |
| **D6** | `tool.call` flood + nested JSON string duplication | **614** rows (506 `press` = 82.4%; T05=204, T13=276); **614 / 614** duplicate `raw_line == args.rawLine` & `tool == args.kind` | `args` is a double-encoded JSON string repeating top-level keys; open-loop bursts consume ~60% of file bytes | Strip duplicate `rawLine`/`kind` from `args` and emit structured objects; add `burst_id`, and fold consecutive bursts into expandable `press ×40` capsules in Explorer |
| **D7** | Secondary dual writes & zero-value noise | `sleep.executed`(15) vs. `tool.call(sleep)`(14); `terra.kv_warmup_done`(22/22 `status_code=0`); `wire.parse_error` + `command_parse_error` (`DesktopSession.swift:1387-1388`, 0 in this bundle) | `sleep` logs internally and externally, skipping `tool.call` on cancel (causing post-turn ghost `L588`); skipped warmups emit full zeroed token records; parse errors double-log when triggered | Fold `sleep` metadata into `tool.call` (logging `ok: false, cancelled: true` on abort); aggregate or fold skipped warmups; delete legacy `command_parse_error` |

---

### 1.3 Missing Critical Signals & Severe Mismatches

| Priority | ID | Missing / Mismatched Signal | `5f1ef3af` Empirical Evidence | Resulting Diagnostic Blind Spot |
| --- | --- | --- | --- | --- |
| **P0** | **M1** | **Missing sub-second timestamps, `mono_ns`, and monotonic `seq`** | `TelemetryLogger.swift:267-273` allocates a default `ISO8601DateFormatter()` per call (without `.withFractionalSeconds`). **0 / 1,254** have ms; **89.47%** share whole seconds with neighbors; `13:45:15Z` packs **38 events** | Wall clock cannot order events—file line order is the only order; true millisecond waterfalls are impossible; async multi-thread writes risk reordering |
| **P0** | **M2** | **Missing video Frame-0 ↔ event clock anchor** | `summary.meta.json` `started_at` is local naive microseconds (`21:43:43.889682`), `events.jsonl` is whole-second UTC (`13:43:43Z`); `recording.mov` duration `202.834s` vs. `duration_sec = 203.22s` (**386 ms** gap), last log line is 3s earlier | No field records which `mono_ns` or event corresponds to video PTS = 0, producing 0.4–3s scrub drift and 8-hour timezone ambiguity |
| **P0** | **M3** | **Declared picture geometry vs. actual JPEG pixel mismatch (most insidious bug)** | All 19 `ws.event(out, turn.input)` declare `picture_w=1056, picture_h=594`, yet all 19 `tNNN-s000-input.jpg` + `t001-s015-click.jpg` + `t013-s240-press.jpg` (**21 JPEGs**) are actually **`1056×714`** (bottom `120px` = `8px gap + 112px` multi-display thumbnail strip, `MultiDisplayComposition.swift:201`), while the other 25 continuation frames are `1056×594` | Telemetry logs only the main viewport, omitting composite layout. Mapping coordinates against full height `714` **shifts every crosshair Y downward by ~20% (compressing the primary screen by 16.8%)** |
| **P0** | **M4** | **Missing `tool.call` ↔ frame binding & complete dual coordinates** | Across 614 `tool.call` rows, **`screenshot` is populated 0 / 614** and `screen_changed` is **0 / 614**; only `move(9)+click(9)` have `screen_x/y` (`18 / 614`), while `ink(49)/circle(2)/canvas(2)` lack screen coordinates; `DesktopSession.swift:2064` discards `_ = telemetry.saveScreenshot(...)` leaving **27 / 46 continuation frames orphaned**, and `continuation.input` is never logged | Cannot strictly link a `click` (`raw_line` is merely `"click"`) or `ink`/`circle` to the exact decision frame and post-action result frame, preventing automated no-op click detection |
| **P0** | **M5** | **Missing `AppState.phase` / `BlossomStatusPill` state transitions** | `DesktopSession.swift` writes `state.phase = ...` in 18 places (`.idle/.listening/.muted/.thinking/.responding/.working`), yet `events.jsonl` contains **0 rows** | No visibility into when the Blossom/pill enters Listening/Thinking/Working or how long it stalls in Thinking; timelines must fall back to heuristic inference |
| **P0** | **M6** | **Missing speculative Miss text diff & cost ledger** | 14 / 16 `speculative.outcome` are misses (87.5%) and 19 `voice.partial_shadow_eval` log booleans (`exact_match`, `prefix_match`, `speculative_lead_ms`), with **0 rows capturing `speculative_text` vs. `final_text` or edit distance** | Impossible to tell whether 87.5% miss rates stem from punctuation, filler words, or CJK/English revision, or to quantify wasted tokens and latency |
| **P1** | **M7** | **Missing per-step image add/prune manifest, `call_id` lineage & async turn attribution** | `terra.usage` gives `active_image_count` without listing which frame entered or was pruned (`terra.image_watermark_pruned` appears twice: `L534`, `L1182`); `response.created(44) ≠ response.done(42)` lack `call_id`; mutable `currentTurn` lets `sleep.executed` (`L588`) land after T07 `turn.end` (`L587`) | Cannot pinpoint exact image lifecycle or reliably pair T06/T08 orphan responses; strict turn slicing drops or yields negative durations for late async cancellations |
| **P1** | **M8** | **Missing 429 `Retry-After` / recovery timestamps & session header snapshot** | No 429 occurred in this bundle, but the schema lacks `http_status`, `retry_after_ms`, `x-ratelimit-remaining-tokens`, and recovery timestamps; slicing at `voice_session_started` also drops `session.start`, `ws.connected`, `build_sha`, and `screen_bounds_pt` (**0 rows**) | When 429 chain retries occur, cooldown compliance cannot be verified; missing `build_sha`/`schema_version` risks evaluating legacy bundles against newer rules |

---

### 1.4 Minimal Non-Breaking Telemetry Schema Patch

Design goal: **preserve all existing field names and parsers**, applying **6 surgical additive patches** across `TelemetryLogger.swift` and `DesktopSession.swift` (plus 1 recorder host-clock anchor in `skydive-observe-helper`) to upgrade Trace Explorer from heuristic reconstruction to exact millisecond precision.

#### 1) `TelemetryLogger.swift` (4 Universal Envelope Fields)
- **Cached fractional-second formatter + monotonic clock + sequence counter**: Pre-instantiate one `ISO8601DateFormatter` (`.withInternetDateTime, .withFractionalSeconds`) and inject into every record:
  - `ts`: `"2026-12-24T13:43:57.142Z"` (backward-compatible ISO8601 with milliseconds)
  - `ts_ms`: `Int64` (UTC epoch ms)
  - `mono_ns`: `String` (`String(DispatchTime.now().uptimeNanoseconds)`, **stored as a decimal string to avoid JavaScript `Number` 53-bit precision loss**)
  - `seq`: `Int` (strictly monotonic per-session sequence counter eliminating async write ordering ambiguity)
- **Immutable `TraceContext` pass-through**: Allow `logEvent` to accept explicit `turn` / `call_id` / `speculation_id` overrides instead of reading mutable `currentTurn`, preventing async cancellations (like T07 `L588`) from leaking into the wrong turn.

#### 2) `DesktopSession.swift` (5 Targeted Additions)
1. **Eliminate `assistant.reply` fallback duplication**: Do not write `assistant.reply` when `proseReply` is empty (or emit `reply_kind: "none"` without `text`); stop emitting legacy `command_parse_error` and drop redundant `smart_turn_prob`.
2. **Bidirectional frame geometry & action binding**:
   - Emit `frame.captured` from `saveScreenshot(...)` (`frame_id`, `file`, `encoded_px: [w, h]`, `main_view_px: [0, 0, picture_w, picture_h]`, `filmstrip_h`, `screen_bounds_pt`, `backing_scale`, `pointer_annotation`);
   - Emit `ws.event(direction: "out", event_type: "continuation.input")` in `sendContinuationTurn`, binding `call_id`, `screenshot`, `images_added`, and `images_pruned`;
   - Add `call_id`, `decision_frame`, `result_frame` (when captured), `screen_changed`, and `screen_point` (including `ink`/`circle`/`canvas`) to `tool.call`.
3. **`AppState.phase` / `BlossomStatusPill` transitions**: Emit `ui.phase_changed` (`from`, `to`, `pill_mode`, `reason`) from the centralized phase setter—fires strictly on transitions with zero FPS cost.
4. **Actionable speculative Miss diagnostics**: Add `speculation_id`, `candidate_revision`, `norm_edit_dist`, `common_prefix_chars`, and `wasted_ms` to `speculative.outcome`, plus truncated `speculative_text` / `final_text` in local diagnostic mode (capped at 160 chars, respecting redaction flags).
5. **Closed-loop request & rate-limit ledger**: Mint monotonic `call_id` (`t001-c01`) across `turn.input`/`continuation.input` → `response.created` → `first_token` → `tool.call` → `terra.usage` → `response.done`; on HTTP 429 emit `terra.rate_limited` (`call_id`, `http_status: 429`, `retry_after_ms`, `x_ratelimit_remaining_tokens`, `recovered_mono_ns`).

#### 3) `skydive-observe-helper` Recorder Companion Patch (PR #4 Follow-Up)
- `macos/skydive-capture/Recorder.swift` / `Movie.swift` already align audio and video via `CMClockGetHostTimeClock()`; writing `video_epoch_host_ns` (first valid video frame Host PTS in `uptimeNanoseconds`) and `first_audio_host_ns` into `summary.meta.json` (or sidecar `clock-map.json`) enables exact cross-process millisecond alignment with a single formula:
  ```text
  t_video_ms = (event_mono_ns - video_epoch_host_ns) / 1_000_000
  ```
- `bin/skydive-auto-record`: In `CopilotAutoSession.stop()` (`:1787-1865`), add `started_at_utc_ms`, `ffprobe`-verified `video_duration_sec`, prepend the latest `session.start` snapshot for the `sid`, and fix `extract_deduplicated_prompts()` (`:206-232`) for T13 coalescing duplication.

---

## Part 2 — Human-Friendly Multi-View Visual Platform (Skydive Trace Explorer)

### 2.1 Design Philosophy, Global Layout & Evidence Confidence Tiers

**Positioning**: **"Flight Black Box + Perfetto Multi-Track Waterfall + Chrome DevTools Wire X-Ray + Video Scrubbing Workbench."**  
**Core Principles**:
- **Single Source of Truth (`t_ms` Playhead)**: Scrubbing the video, clicking any timeline lane, selecting a DSL line, or clicking an anomaly flag updates one shared `t_ms`; all other four views synchronize automatically, reaching raw evidence lines within three clicks.
- **Human-First Default, Engineering-Grade Drill-Down**: The left rail organizes the session into 19 human "Story Cards" and collapses 506 `press` bursts into expandable `press ×40` capsules so reviewers see intent before raw noise.
- **Honest Evidence Grading (Never Fabricate Precision)**:

| Evidence Tier | Condition | Visual Encoding |
| --- | --- | --- |
| `exact` | Both `mono_ns` and `video_epoch_host_ns` anchor present | Solid borders, exact millisecond coordinates |
| `measured` | Lacks `mono_ns`, but carries same-clock relative spans (`first_token_ms`, `first_command_dispatch_ms`, `duration_ms`) | Solid bars annotated with local relative spans |
| `estimated` | Legacy whole-second log (`has_subsecond_ts=false`), expanded within the 1s bucket by line order + `duration_ms` | Dashed borders + `≈est` / `order-only` badge |
| `inferred / N/A` | Absent fields (legacy `AppState.phase`, heuristic filename-bound screenshots, encrypted original app internals) | Hatched `inferred` ribbon or explicit `N/A`—never guessed |

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ ◉ Skydive Trace Explorer  5f1ef3af ▾  [A Waterf][B X-Ray][C TPM][D Race][E]  │
│ KPI: 19 Turns · 614 Actions · 90.21% Cache · Peak 345.6K/60s · 87.5% Miss ·⚑8│
├──────────────────┬──────────────────────────────────────┬────────────────────┤
│ STORY NAV TREE   │ Center Stage (switches via A–E tabs) │ Context Inspector  │
│ 01 Open Teams    │ • View A/B: 4K Video / Model Frame   │ T18 · Step 02      │
│ 02 Draw flower🔴 │   + Crosshair / y=594 strip boundary │ circle 350,330,115 │
│ 05 2048 burst 🟠 │   + Before/After Wipe Diff           │ ✓ 6.3ms · Chrome   │
│ 13 Merge+276k 🔵 │ • View C: TPM & Cache Cliff Radar    │ ─────────────────  │
│ 17 Cache cliff🔴 │ • View D: Original vs Copilot Arena  │ [Wire DSL] [Diff]  │
│ 18 Clear wipe 🔴 │   ◀◀  ▶  03:08.700 / 03:22.833 Δt 0ms│ [Raw JSONL L1208]  │
├──────────────────┴──────────────────────────────────────┴────────────────────┤
│ Global Perfetto Multi-Track Synced Waterfall (wheel zoom 0.5s–300s · t_ms)   │
│ AUDIO    ▁▂▄▆█▆▅▁▁▁▂▃▄█▇▂▁                                                   │
│ VAD/ST         ▰▰▰▰▰ ◆ commit                                                │
│ ASR/SPEC         [final] ╳ miss (-544ms)                                     │
│ LLM SSE           ░░░░░TTFT░░░░███████gen███████                             │
│ TOOLS                          ▪move ▪click [press ×40 (1.32s)]              │
│ PHASE/UI ──listening──┤──thinking──┤──working (inferred)──┤──idle──          │
│ CACHE/⚑  ▇▇▇▇▇▇▇▇▇▇▇▇▇┃prune 24→8┃▂▂▃▄▅▇▇                  ▲red flag         │
└──────────────────────────────────────────────────────────────────────────────┘
```

---

### 2.2 View A · A/V Synced Scrubber + Perfetto-Style Multi-Track Waterfall

- **Bidirectional Video Lock**: `<video>.currentTime` acts as the master playback clock (`requestVideoFrameCallback` driving overlays, falling back to `requestAnimationFrame`); scrubbing the timeline previews `frames/` or sprite thumbnails while dragging and performs an exact `<video>` seek on pointer release to avoid stutter.
- **Clock Offset Trim Wheel (`Δt` ±2000 ms)**: For legacy archives lacking `video_epoch_host_ns`, Track 1 renders an offline-extracted 20–100 Hz audio waveform so developers can align speech tail-offs directly against `vad.utterance_metrics` and persist `av_offset_ms` into `trace_index.json` (never mutating `events.jsonl`).
- **Same-Second Crowding Layout**: For legacy archives like `5f1ef3af` (up to 38 events/s), Phase 1 defaults to `t_ord` file order explicitly labeled `order-only`, expanding within each 1s bucket via `duration_ms`/`first_token_ms` with an `≈est` badge, and switching seamlessly to true millisecond placement as soon as `mono_ns` is present.
- **9 Core Swimlanes (Top to Bottom)**:

| Track | Data Source | Visual Encoding & Interaction |
| --- | --- | --- |
| **1. Audio Waveform** | Offline 20–100 Hz RMS/Peak envelope from `recording.mov` (`audio_peaks.json`) | Cyan-green envelope; 80/110/150ms voice cues show as crisp spikes for visual A/V sync checks |
| **2. VAD & Smart-Turn** | `vad.utterance_metrics` + `smart_turn.probe` | Speech spans + `commit`/`max_silence_commit` diamonds (collapses 150ms `hold` chatter by default; expandable on zoom) |
| **3. ASR** | `user.input` + `voice.unacted_coalesced` | Speech-end to final-transcript bar; blue badge displays coalesced upstream fragments |
| **4. Speculative Lane** | `voice.partial_shadow_eval` + `speculative.outcome` | Emerald Hit (`head_start_ms`), grey/red-X Miss (`reason` + `speculative_lead_ms`); click opens partial/final text & edit-distance diff |
| **5. LLM SSE Spans** | `ws.event(turn.input/response.created/done)` + `assistant.first_token` + `protocol.ab_timing` | Three-segment Gantt bar `[TTFT wait | streaming gen | continuation gap]`; unclosed orphan responses (T06, T08) render with dashed open tails |
| **6. Tool Execution** | `tool.call` + `rapid_press_burst.aborted` | Automatically folds contiguous key bursts into **`press ×40 (1.32s)`** capsules (click to expand atomic keys); color-coded `move/click/ink/circle/canvas/hotkey/sleep` blocks + burst-abort highlight |
| **7. HUD Phase Ribbon** | `ui.phase_changed` (new) or `turn.start..turn.end` (legacy) | `.listening` (cyan) → `.thinking` (violet) → `.responding` (blue) → `.working` (amber) → `.idle` (grey); legacy logs explicitly tagged **`inferred`** |
| **8. Frames & Focus** | `frames/*.jpg` + `frontmost_app` + `capture.motion_stabilized_settle` | Filmstrip ticks (distinguishing `1056×594` vs. `1056×714`) with instant hover thumbnail preview + foreground app ribbon |
| **9. Cache & Findings** | `terra.usage` + `terra.image_watermark_pruned` + rule engine | Mini cache-hit bars + crimson prune lines + top-pinned anomaly flags (`N`/`P` keyboard jump) |

---

### 2.3 View B · LLM Wire X-Ray (Model Vision × Crosshairs × DSL Inspector)

One focused card per step directly answering: **"What did the model see, what did it emit, and where did the client actually act?"**

- **Left: Multi-Perspective Visual Canvas + Drift-Proof Crosshair Overlay**
  - **Three Perspectives**: `[Model View]` (exact input JPEG sent to the LLM), `[Human View]` (synced 4K frame from `recording.mov` including Blossom/Overlays), and `[Before/After Wipe Diff]` (split slider comparing current input frame against the next continuation frame with pixel-diff heatmap, or an explicit `"Post-action frame not saved"` badge if absent).
  - **`1056×714` Multi-Display Strip Guard**: Parses JPEG SOF dimensions automatically; whenever `height > picture_h` (`1056×714` vs. `594`), renders a dashed isolation line at **`y = 594`** labeled **`▼ Multi-Display Thumbnail Strip (120px, non-primary coordinate zone)`** and restricts model `(x, y)` projection strictly to `[0, 0, 1056, 594]`, eliminating the 20% Y-axis drift.
  - **Dual Coordinate Projection & Loupe**: Parses `move`, `click`, `ink`, `circle(cx,cy,r)`, and `canvas(x1,y1,x2,y2)` from `tool.call.args`; renders model picture target as a **yellow crosshair**, actual `screen_x/y` (when logged) as a **blue crosshair**, dashed connector from prior cursor position, 4× local loupe, and live coordinate readout (e.g., T01 `L42–L43`: `Picture(1042, 28) ↔ Screen(2020.8, 54.3) ↔ 4K(4042, 109)`). Legacy filename-matched frames are explicitly badged `frame_bind_source: heuristic_step_filename`.
- **Right: Syntax-Highlighted Raw DSL + Latency Pills**
  - Pinned header pills: **`first_token_ms`** · **`first_command_dispatch_ms`** · **`output_tokens`** (e.g., Turn 2: `1860.5 ms` / `2377.8 ms` / `37 tok`) alongside `model` and `active_image_count`.
  - Renders verbatim `assistant.raw_wire` with protocol-aware syntax highlighting (without re-executing commands):
    - **Command verbs** (`move`/`click`/`press`/`hotkey`/`sleep`/`canvas`/`circle`/`stop`): cyan, with gold coordinate arguments;
    - **Prose narration** (cross-checked against `assistant.reply`): soft off-white;
    - **`ink text1` post-colon answer body**: amber highlight;
    - **VFS Patch** (`*** Begin Patch` → `*** End Patch`): red/green line diff;
    - **Parse Error** (matched via `wire.parse_error`): crimson background + diagnostic tooltip;
    - **Cancelled / Unexecuted**: muted strikethrough.
  - **Bidirectional Line Link & Streamed Execution Progress Bar**: Clicking any DSL line flashes and zooms the crosshair on the left and focuses a ±2s timeline window; for streamed bursts (e.g., T13 first response generating 40 `press` commands where 28 execute before `response.done` and 12 after), displays a three-segment bar: **Generated vs. Executed Pre-Done vs. Executed/Aborted Post-Done**.

---

### 2.4 View C · TPM & Prompt Cache X-Ray (Token Economy & Cache Cliff Profiler)

- **X-Axis & Core Curves**: Plots across the **42 actual `terra.usage` LLM calls** (rather than 614 tool steps), with a toggle to time-axis alignment synced to video.
  - **Dual-Axis Stacked Chart**: Left Y-axis stacks `cached_tokens` (emerald) + `uncached_tokens` (vivid orange) = `input_tokens`, overlaid with `cache_hit_rate = cached / input`; right Y-axis plots **`active_image_count`** as a step line; bottom sub-bars plot `output_tokens` (making 124–126 token 40-key bursts vs. 27-token `ink` replies immediately distinct).
  - **Pruning & Rollback Markers**:
    - `terra.image_watermark_pruned` renders as a crimson vertical cut showing exact re-prefill cost—pinpointing both **Cache Cliffs** in `5f1ef3af`:
      1. **T06 `L534` (`24→8`, pruned 16) → T07 `L568`**: hit rate plunges from **`95.32%` (T05 `L494` `25,343/26,588`) to `15.49%` (`2,340/15,106`)**, re-billing **`12,766` uncached tokens**;
      2. **T17 `L1182` (`24→8`, pruned 16) → T17 `L1189`**: hit rate plunges from **`95.80%` (T16 `L1172` `32,038/33,441`, `imgs=23`) to `10.87%` (`2,340/21,537`, `imgs=8`)**—total input drops 35.6%, but single-call uncached tokens spike **13.7× (`19,197` tokens)**.
    - `compactAfterCompletedTurn` and `terra.aborted_turn_rollback` (4 occurrences in this bundle) render as violet/amber dashed vertical lines.
  - **60s Observed Rolling Usage Curve & Conditional 429 Band**:
    - Plots **Observed 60s Rolling Token Usage** against a reference threshold (e.g., `333K`), flagging `5f1ef3af`'s peak at `+196s` (`13:46:00Z–13:46:59Z`, 13 calls): **`345,632` (`input 344,018 + output 1,614`; `uncached+out = 35,912`)**. The UI **explicitly states this is client-observed completion volume, distinct from Azure server-side admission/pre-reservation TPM quotas**.
    - **Only renders a 429 red band and `Retry-After` cooldown window when `terra.rate_limited` (HTTP 429) actually exists in the log**—zero false alarms on `5f1ef3af`.
- **Optional Drill-Down (Phase 2)**: Interactive Turn/Call Token Flamegraph toggleable across `Input Tokens` / `Uncached Tokens` / `Wall Duration` to isolate budget-heavy turns (e.g., T05, T13).

---

### 2.5 View D · Original ChatGPT Skydive vs. Copilot Skydive Side-by-Side Race Arena

- **Dual Archive Loader**: Left/right slots load disk archives from `copilot-auto-*` and original `auto-s*` (`~/Desktop/skydive-logs/`) or `skydive-trace/runs/*`, driving both `<video>` elements via one master transport bar at **strict 1× native speed (no time-warping)**.
- **Three Start-Line Alignment Modes** (`align_ms` persisted to `trace_index.json`):
  1. **Voice / Last Voiced Sample Alignment**: Aligns the tail of the user's spoken request across both waveforms (fair end-to-end race);
  2. **First Action (TTFA) Alignment**: Aligns the first real OS action (pure execution loop comparison);
  3. **Manual Checkpoint Alignment**: Reviewer clicks one matching visual/verbal checkpoint per video to compute and save `align_ms`.
- **Honest Observability Boundaries (Zero Cross-Domain Fabrication)**:
  - As documented in `skydive-trace/README.md`, original ChatGPT Skydive stores **model commands and reasoning as ciphertext** in its local DB and emits no `events.jsonl`.
  - The original side therefore renders **only its own verified observation tracks**: `timeline.csv` (from `skydive-observe/sd_analyze.py`), `sdprobe` pointer/click/app tracks, `sdoverlay` window tracks, VCP encoder `fps`, and `nettop` up/down `kbps`.
  - Comparison KPIs use only mutually observable milestones (First visual/audio feedback, First correct OS action, Verified task completion); original-side `TTFT` / `Prompt Cache` / `DSL Wire` explicitly display **`N/A (encrypted black-box)`** and are never guessed from network traffic.

---

### 2.6 View E · Automated Diagnostic Cards & One-Click GitHub Issue Evidence Export

Deterministic diagnostic engine separating four severity badges: **🔴 Confirmed UX Defect** / **🟠 Performance or Telemetry Integrity Anomaly** / **🔵 Healthy Protective Behavior or Milestone** / **⚪ Missing Evidence**.

| Badge | Rule ID | Trigger Condition | Empirical Hit on `5f1ef3af` |
| --- | --- | --- | --- |
| 🟠 | `TS_QUANTIZED_1S` | 0% fractional seconds or single-second burst `≥ 20` | **Hit**: `0 / 1,254` fractional seconds, `13:45:15Z` has **38 events**, 89.47% same-second neighbors |
| 🟠 | `REPLY_EQUALS_WIRE` | `assistant.reply.text == assistant.raw_wire.raw` | **Hit**: **37 / 42 (88.1%)** verbatim raw-wire fallback when prose is empty |
| 🔴 | `PREMATURE_CANVAS_DONE` | `canvas open` followed directly by `turn.end(completed)` with no drawing/`stop` | **Hit**: **Turn 2 (`L129–L134`)** opened empty `"一朵花"` canvas and completed immediately |
| 🔴 | `CLEAR_WITHOUT_RESTORE` | `annotations.clear` removes previously requested graphics without restoring them | **Hit**: **Turn 18 (`L1207–L1214`)** `clear` wiped the flower and drew only the blue circle |
| 🟠 | `TOOL_SCREENSHOT_UNBOUND` | `tool.call.screenshot` empty while `frames/` holds orphaned files | **Hit**: `0 / 614` bound screenshots, **27 / 46** orphan JPEGs |
| 🟠 | `GEOMETRY_MISMATCH` | Actual JPEG dimensions ≠ `turn.input` `picture_w/h` | **Hit**: **21 / 46** JPEGs are `1056×714` vs. declared `1056×594` (multi-display strip) |
| 🟠 | `SPECULATIVE_MISS_DUP_OR_STORM` | Duplicate same-second miss rows or session miss rate `> 50%` (n ≥ 3) | **Hit**: **14 / 16 (87.5%) Miss**, including duplicate pairs `L117/L119`, `L679/L681` |
| 🔴 | `CACHE_CLIFF` | Single-step cache hit drop `> 40pp` and `< 50%` | **Hit ×2**: T07 (`95.32%→15.49%`), T17 (`95.80%→10.87%`) |
| 🟠 | `ROLLING_USAGE_HIGH` / `RATE_LIMITED_429` | Observed 60s rolling usage `> 300K`; or `terra.rate_limited` present | Rolling peak hit **`345,632`** (`@+196s`); **429 not triggered** (zero false alarm) |
| 🟠 | `AV_DRIFT_OR_ORPHAN` | Video vs. `summary.meta.json` duration delta `> 300ms`; or unclosed `response.created` / post-turn ghost event | **All Hit**: **`386 ms`** drift; 2 orphan responses (T06, T08); T07 `L588` post-turn `sleep.executed` |
| 🔵 | `BURST_ABORTED` / `VOICE_COALESCED` | `rapid_press_burst.aborted` or `voice.unacted_coalesced` | **Bookmarked**: T05 `L415` protective app-switch abort (4 executed / 11 aborted); T12→T13 `L729` successful coalescing |

- **One-Click Compact GitHub Issue Evidence Pack (`.zip`, < 2 MB, excluding the 600 MB raw `.mov`)**:
  ```text
  issue-5f1ef3af-t002.zip
  ├── issue.md                 # Paste-ready Markdown (env, KPIs, ±10s event table, DSL, video timecode 00:30.1–00:33.1)
  ├── diagnostics.json         # Matched diagnostic cards & evidence line numbers
  ├── events.slice.jsonl       # Redacted raw event slice around the incident window
  ├── frame-before.jpg         # Input frame with crosshairs, y=594 boundary & optional one-click Gaussian privacy blur
  └── frame-after.jpg          # Following comparison frame (when available)
  ```
  Generates a redacted local bundle and clipboard Markdown (plus one-click `gh issue create --title ... --body-file ...` command), keeping private raw recordings strictly isolated from public GitHub issues.

---

## Part 3 — Zero-Framework Minimal Architecture & `trace_index.json` Schema

### 3.1 Why `file://` Fails and Why Explorer Must Not Couple Into Live `skydive-trace`

1. **Why double-clicking `file://report.html` breaks on a 600 MB `.mov`**:
   - Seeking large local videos in `<video>` depends on **RFC 7233 `HTTP 206 Partial Content` (`Range: bytes=start-end`)** to jump straight to `moov` and target IDR keyframes; `file://` lacks deterministic Range chunking, blocks `fetch("trace_index.json")` under cross-file origin rules, and cannot lazy-load byte-offset log slices.
2. **Why not couple into the existing `skydive-trace/skydive_trace.py` process**:
   - `skydive-trace/skydive_trace.py` is a **live recorder for original Skydive** that attaches to running Skydive PIDs, polls SQLite, spawns `log stream`, and runs `nettop`. Trace Explorer must remain **strictly read-only and offline over archived bundles**.
   - Existing `skydive-trace/skydive_trace.py:578-581` (`Handler.file()`) calls `self.send(200, path.read_bytes(), ...)`, which spikes >1.2 GB RAM and stalls on a 600 MB `.mov`.
   - **What to reuse**: Carry over the proven zero-framework UI patterns from `skydive-trace/web/app.js` (HiDPI `fitCanvas` `:436-441`, Canvas 2D multi-lane timeline `:501-535`, binary-search lookup), while upgrading `app.js:749-770`'s RAF clock accumulation + per-frame linear scans to **`<video>.currentTime` master clock + pre-sorted binary search**.

### 3.2 Zero-Dependency Stack & Data Flow

- **Zero npm / zero pip / zero bundler**: Pure Python 3 stdlib + single-page Vanilla HTML/SVG/Canvas, bypassing corporate PyPI/npm proxy constraints and build overhead completely.
- **CLI Entry & Post-Stop Indexing Hook**:
  ```bash
  # Open any archived bundle (lazily builds/reuses trace_index.json and starts local Range server)
  skydive-explore ~/Desktop/copilot-skydive-logs/copilot-auto-5f1ef3af-20261224-214343
  # Or scan archive roots for bundle dropdown + side-by-side Race Arena
  skydive-explore --root ~/Desktop/copilot-skydive-logs --orig-root ~/Desktop/skydive-logs --port 8766
  ```
  - `bin/skydive-auto-record` silently runs `build_index.py` at the end of `CopilotAutoSession.stop()` (`:1787-1865`, pure Python `< 80 ms`, without auto-popping browser windows); engineers launch `skydive-explore` on demand for instant playback.
- **High-Performance Local Media Streaming (`ThreadingHTTPServer`)**:
  - Strictly implements `GET` / `HEAD`, `Accept-Ranges: bytes`, `206 Partial Content` (bounded, open-ended, and suffix byte ranges), and `416 Range Not Satisfiable`;
  - Streams via `seek()` + **1 MB chunks**, keeping server RSS `< 40 MB`;
  - Because `recording.mov` already carries `+faststart` (`moov` 258 KB at offset 20 B) and 1–2s IDR spacing, scrubbing settles in `< 150 ms` **with zero transcoding**; provides an optional `video/mp4` MIME compatibility switch for H.264/HEVC QuickTime containers where some Chromium builds reject `video/quicktime`.

```mermaid
flowchart LR
    subgraph Bundles["Archived Bundles on Disk (Read-Only)"]
        C["Copilot: events.jsonl + frames/ + recording.mov + summary.meta.json"]
        O["Original: timeline.csv + recording.mov + probe/overlay"]
    end

    C --> B["explore/build_index.py<br/>Schema Normalization · Geometry Probe · Diagnostic Rules"]
    O --> B
    B --> IDX["trace_index.json<br/>Dual file_order / mono_ns Mode + Byte-Offset Index"]

    IDX --> S["explore/serve.py<br/>stdlib ThreadingHTTPServer + RFC 7233 206 Range"]
    C -->|"1MB Chunked Range"| S
    O -->|"1MB Chunked Range"| S

    S --> UI["explore/index.html<br/>Zero-Framework Single-Page HTML/SVG/Canvas Workbench"]
    UI --> VA["View A: Synced Video + Waterfall"]
    UI --> VB["View B: Wire X-Ray + Crosshairs"]
    UI --> VC["View C: TPM & Cache Cliffs"]
    UI --> VD["View D: Side-by-Side Race Arena"]
    UI --> VE["View E: Diagnostics & Issue Zip"]
```

### 3.3 Unified `trace_index.json` (v1) Schema

Seamlessly supports both **legacy whole-second logs (`clock.mode = "file_order"` / `"legacy_wall_estimate"`)** and **future high-precision logs (`clock.mode = "mono_ns"`)**—once `mono_ns` is present, the indexer populates exact `t_ms` with zero frontend track or view changes. Every evidence record preserves `line`, `byte_offset`, and `byte_length` for O(1) raw JSONL inspection without rescanning the file.

```jsonc
{
  "schema_version": "1.0",
  "bundle": {
    "id": "copilot-auto-5f1ef3af-20261224-214343",
    "source_kind": "copilot_skydive",         // "copilot_skydive" | "original_skydive"
    "sid": "5f1ef3af",
    "build_sha": null,
    "event_count": 1254,
    "event_names": 29
  },
  "clock": {
    "mode": "file_order",                     // "file_order" | "legacy_wall_estimate" | "mono_ns"
    "has_subsecond_ts": false,
    "event_resolution_ms": 1000,
    "wall_start_local": "2026-12-24T21:43:43.889682",
    "started_at_utc_ms": 1798119823890,
    "video_epoch_host_ns": null,              // Decimal string from new recorder to avoid JS 53-bit precision loss
    "av_offset_ms": 0.0,                      // User trim offset; align_ms used for side-by-side Race Arena
    "align_ms": 0.0,
    "offset_source": "estimated_from_meta"    // "mono_anchor" | "user_calibrated" | "estimated_from_meta"
  },
  "media": {
    "video_file": "recording.mov",
    "size_bytes": 600351724,
    "codec": "h264",
    "width": 4096,
    "height": 2304,
    "duration_ms": 202833.021,
    "vfr": true,
    "faststart": true,
    "audio_peaks_file": null                  // Phase 2: "audio_peaks.json" (20–100Hz)
  },
  "display": {
    "picture_w": 1056,
    "picture_h": 594,
    "logical_w": 2048,
    "logical_h": 1152,
    "backing_scale": 2.0
  },
  "kpis": {
    "turns": 19,
    "completed_turns": 12,
    "interrupted_turns": 7,
    "response_created": 44,
    "response_done": 42,
    "tool_calls": 614,
    "speculative_hits": 2,
    "speculative_misses": 14,
    "input_tokens": 786210,
    "cached_tokens": 709229,
    "uncached_tokens": 76981,
    "output_tokens": 2891,
    "cache_hit_rate": 0.9021,
    "observed_peak_60s_tokens": 345632,
    "observed_peak_60s_at_rel_s": 196.0
  },
  "frames": [
    {
      "file": "frames/t001-s000-input.jpg",
      "turn": 1,
      "step": 0,
      "encoded_px": [1056, 714],
      "main_view_px": [0, 0, 1056, 594],      // Auto-detected 120px multi-display strip; locks primary viewport
      "filmstrip_h": 120,
      "referenced_in_events": true
    }
  ],
  "turns": [
    {
      "turn": 2,
      "t_ord_range": [120, 134],
      "t0_ms": 30110.0,                       // Legacy: 1s-estimated (13:44:14Z - 13:43:43.890Z); mono_ns: exact ms
      "t1_ms": 32608.5,                       // t0_ms + elapsed_ms (2498.5)
      "time_confidence": "estimated",         // "exact" | "measured" | "estimated"
      "status": "completed",
      "interrupted": false,
      "prompt": "请帮我画一个很漂亮的花儿好吗？",
      "raw_user_text": "请帮我画一个很漂亮的花儿好吗？",
      "input_frame": "frames/t002-s000-input.jpg",
      "phase_spans": [
        { "phase": "working", "t0_ms": 30110.0, "t1_ms": 32608.5, "inferred": true }
      ],
      "llm_calls": [
        {
          "call_id": "t002-c01",
          "first_token_ms": 1860.5,
          "first_command_dispatch_ms": 2377.8,
          "output_tokens": 37,
          "raw_wire": "给你画一朵花。canvas open title \"一朵花\" 270,80,790,530",
          "prose_reply": "给你画一朵花。",
          "reply_equals_wire": false,
          "source": { "line": 130, "byte_offset": 25830, "byte_length": 170 }
        }
      ]
    }
  ],
  "spans": [
    {
      "id": "t1.a7",
      "track": "tool",                        // "vad" | "asr" | "speculative" | "sse" | "tool" | "phase"
      "turn": 1,
      "t_ord": 43,
      "t_ms": 14110.0,
      "duration_ms": 71.3,
      "label": "click",
      "collapsed_count": 1,                   // >1 denotes folded burst capsule, e.g. 40x press
      "picture_point": [1042, 28],
      "screen_point": [2020.8, 54.3],
      "frame_file": "frames/t001-s000-input.jpg",
      "frame_bind": "heuristic_turn_input",   // "explicit" | "heuristic_step_filename" | "heuristic_turn_input"
      "source": { "line": 43, "byte_offset": 8277, "byte_length": 351 }
    }
  ],
  "usage": [
    {
      "call_index": 40,
      "turn": 17,
      "t_ord": 1189,
      "t_ms": 181110.0,
      "input_tokens": 21537,
      "cached_tokens": 2340,
      "uncached_tokens": 19197,
      "output_tokens": 18,
      "active_image_count": 8,
      "cache_hit_rate": 0.1087,
      "rolling_60s_total": 319480,
      "pruned_before": { "line": 1182, "threshold": 24, "retain_target": 8, "pruned_count": 16 },
      "rate_limited": null
    }
  ],
  "findings": [
    {
      "id": "f-001",
      "severity": "error",                    // "error" | "warn" | "info" | "missing"
      "rule": "PREMATURE_CANVAS_DONE",
      "turn": 2,
      "t_ord": 134,
      "t_ms": 33110.0,
      "title": "Turn 2 opened empty canvas and completed without drawing",
      "evidence_lines": [129, 130, 133, 134]
    }
  ]
}
```

---

## Part 4 — Phased Delivery Roadmap (2-Day MVP → V2)

### 4.1 Phase 1: 2-Day Shippable MVP (Strictly 3 Self-Contained Files, Zero External Dependencies)

Accepted against `copilot-auto-5f1ef3af-20261224-214343` as the sole Golden Fixture, **strictly scoped to 3 files** with zero over-engineering:

| File Path | Responsibilities & Scope Boundary | Line Budget |
| --- | --- | --- |
| **`explore/build_index.py`** | Parses `events.jsonl`, `summary.meta.json`, and `frames/*.jpg` (raw JPEG SOF header parsing with zero Pillow dependency); records `source` byte offsets; builds `turns`/`spans`/`usage` in `file_order` + estimated ms mode (auto-detecting `1056×714` `filmstrip_h=120`); runs the core 6 diagnostic rules (`TS_QUANTIZED_1S`, `REPLY_EQUALS_WIRE`, `PREMATURE_CANVAS_DONE`, `TOOL_SCREENSHOT_UNBOUND`, `GEOMETRY_MISMATCH`, `CACHE_CLIFF`) and writes `trace_index.json` | ~300–400 lines |
| **`explore/serve.py`** | CLI entry (`python3 explore/serve.py <bundle_dir>`, symlinkable as `bin/skydive-explore`): auto-invokes `build_index.py` if `trace_index.json` is absent; serves `index.html`, `trace_index.json`, `frames/*.jpg`, byte-slice `/api/event?offset=&len=` via stdlib `ThreadingHTTPServer`, and streams `recording.mov` with strict **RFC 7233 `206 Partial Content` 1 MB chunked Range** (including `HEAD` and `416`) | ~180–220 lines |
| **`explore/index.html`** | Zero-build single-page workbench (inline CSS + vanilla ES JS + SVG/Canvas):<br>• **Top**: 4K `<video>` player (`<video>.currentTime` master clock) + unified playhead;<br>• **Mid-Left**: 19 Turn Story cards + 6 diagnostic rule filters;<br>• **Mid-Right (Minimal View B)**: Wire X-Ray card—left renders turn input JPEG with `y=594` multi-display strip boundary and `move`/`click`/`circle`/`canvas` crosshairs; right syntax-highlights `raw_wire` with `first_token_ms` / `first_command_dispatch_ms` / `output_tokens` pills;<br>• **Bottom (Minimal View A + C)**: `t_ord`-ordered lightweight multi-track waterfall (explicitly badged `order-only`) + SVG cache hit-rate curve across the 42 `terra.usage` calls with the two `image_watermark_pruned` crimson cuts | ~600–750 lines |

- **2-Day Schedule & Hard Acceptance Gates**:
  - **Day 1**: Deliver `explore/build_index.py` + `explore/serve.py` + unit tests. Gates: `trace_index.json` builds in `< 80 ms`, accurately outputting `19 turns`, `42 usage`, `614 tools`, `21` `1056×714` frames, and `27` orphan frames; `curl -I` / `curl -r 0-1048575` returns `206` with Python RSS `< 40 MB` while streaming the 600 MB `.mov`.
  - **Day 2**: Deliver `explore/index.html`. Gates:
    1. Open `5f1ef3af`, scrub anywhere in the 600 MB 4K `.mov` with `< 150 ms` frame decode;
    2. Select T01 `move 1042,28` → `click` and confirm the crosshair lands with zero Y-offset on the Teams profile avatar inside the `1056×714` primary viewport;
    3. Immediately spot the Turn 2 empty-canvas red flag and both T07 (`15.49%`) and T17 (`10.87%`) cache cliffs on the SVG chart.
- **Explicit Phase 1 Non-Goals (Scope Guard)**: Offline audio waveforms, original-app dual-screen Race Arena, animated flamegraphs, live SSE capture ingestion, and automated GitHub issue filing.

---

### 4.2 Phase 2 (V1.5): Telemetry P0 Patch + Full X-Ray / Diagnostics / Export

1. **Upstream Telemetry P0 Patch**: Land Part 1.4 patches in `TelemetryLogger.swift` (`ts_ms`, `mono_ns`, `seq`) and `DesktopSession.swift` (drop `reply` fallback, add `ui.phase_changed`, `continuation.input`, `frame.captured`, speculative miss diff, `call_id`, and 429 fields); `build_index.py` automatically switches to `clock.mode = "mono_ns"` when `mono_ns` is present, unlocking true millisecond waterfalls.
2. **Zero-Drift Recorder Anchor & Auto-Indexing**:
   - Export `video_epoch_host_ns` / `clock-map.json` from `macos/skydive-capture/Recorder.swift`;
   - Fix `extract_deduplicated_prompts()` (`:206-232`) in `bin/skydive-auto-record`, invoke `build_index.py` silently inside `CopilotAutoSession.stop()`, and generate `audio_peaks.json` (20–100 Hz, `< 1.2s`) via background `ffmpeg`.
3. **View Enhancements**:
   - View A: Audio waveform track, persisted `Δt` offset trim, and automatic `press ×40` burst folding;
   - View B: Before/After wipe diff slider, 4K live PiP, and generated-vs-executed progress bar;
   - View C: 60s observed rolling usage curve, interactive Turn/Call token flamegraph, and conditional 429 cooldown bands;
   - View E: Full 11-rule diagnostic suite + one-click privacy blur & compact Issue `.zip` export.

---

### 4.3 Phase 3 (V2): Side-by-Side Race Arena, Live Tail & Cross-Session Regression Dashboard

1. **View D Original vs. Copilot Side-by-Side Race Arena**: Add `~/Desktop/skydive-logs/auto-s*` adapter loading original `recording.mov` + `timeline.csv` + `sdprobe`/`sdoverlay` tracks, supporting all 3 start-line alignment modes with persisted `align_ms`, strictly enforcing `N/A` on unobservable internal LLM metrics.
2. **Optional Live Tail Bridge**: Read-only `tail -f` SSE endpoint for active Copilot Skydive sessions, streaming live crosshairs, Phase ribbons, and rolling TPM curves without coupling into original-app live probes.
3. **Cross-Archive Regression Trend Board**: Aggregates `trace_index.json` across historical bundles by `build_sha` / date to chart P50 TTFA, P50 TTFT, Prompt Cache hit rate, speculative hit rate, and anomaly counts—directly feeding automated QA regression gates.
