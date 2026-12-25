"""End-to-end replay checks: synthetic events only; no recorder or browser needed."""
import base64
import json
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "skydive-replay"
ISLAND = '<script type="application/json" id="skydive-replay-data">'


def event(name, turn=1, **fields):
    return {"sid": "demo", "turn": turn, "name": name, **fields}


def ws(kind, **fields):
    direction = "out" if kind.endswith(".input") else "in"
    return event("ws.event", event_type=kind, direction=direction, **fields)


def action(line, ok=True, **fields):
    return event("tool.call", tool=line.split()[0], raw_line=line, ok=ok, **fields)


def write_events(path, events):
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def island(path):
    page = path.read_text(encoding="utf-8")
    return json.loads(page.split(ISLAND, 1)[1].split("</script>", 1)[0])


def png(width=1056, height=714):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress(bytes((1 + width * 3) * height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.bundle = Path(tmp.name)
        self.events = self.bundle / "events.jsonl"
        self.report = self.bundle / "replay.html"

    def replay(self, events, *options):
        write_events(self.events, events)
        subprocess.run([sys.executable, CLI, self.bundle, *options], capture_output=True, check=True)
        return island(self.report)

    def test_utterance_ids_and_late_action_use_explicit_ownership(self):
        events = [
            event("voice.speech_started", 0, utterance_id="u1"),
            event("voice.speech_stopped", 0, utterance_id="u1"),
            event("voice.speech_started", 0, utterance_id="u2"),
            event("voice.speech_stopped", 0, utterance_id="u2"),
            event("turn.start", source="voice", prompt="Go", utterance_ids=["u1", "u2"]),
            ws("turn.input", round=1, call_id="a"),
            ws("response.created", call_id="a"),
            event("assistant.first_token", call_id="a"),
            action("press left", call_id="a", step=1),
            event("responses.usage", call_id="a", input_tokens=1000, cached_tokens=900, output_tokens=5),
            ws("response.done", call_id="a"),
            ws("continuation.input", round=2, call_id="b"),
            action("press up", call_id="a", step=2),
            action("press right", call_id="b", step=3),
            event("responses.usage", call_id="b", input_tokens=1000, cached_tokens=600, output_tokens=7),
            ws("response.done", call_id="b"),
            event("turn.end", status="completed"),
        ]
        for seq, e in enumerate(events):
            e.update(seq=seq + 1, elapsed_ms=seq * 10)
        events[11], events[12] = events[12], events[11]  # Writer ordering differs from sequence.
        data = self.replay(events)
        self.assertEqual(data["events"][11]["event_type"], "continuation.input")
        turn, = data["turns"]
        self.assertTrue({0, 1, 2, 3} <= {v["event"] for v in turn["voice"] if v["evidence"] == "实测"})
        self.assertEqual(turn["speech_end_ms"], 30)
        first, second = turn["rounds"]
        self.assertEqual((first["at_ms"], first["first_ms"], first["done_ms"]), (50, 70, 100))
        self.assertEqual((first["cache_pct"], second["cache_pct"]), (90, 60))
        self.assertTrue(second["cache_warning"])
        for r, expected in [(first, [1, 2]), (second, [3])]:
            self.assertEqual([a["step"] for g in r["groups"] for a in g["actions"]], expected)

    def test_legacy_voice_overlaps_previous_turn_and_reconnect_is_lifecycle(self):
        events = [
            event("turn.start", source="voice", prompt="Earlier"),
            ws("turn.input"),
            event("smart_turn.probe", decision="commit"),
            event("vad.utterance_metrics", duration_ms=900),
            event("voice.partial_shadow_eval", last_voiced_to_final_ms=300),
            event("turn.end", status="interrupted"),
            event("turn.start", 2, source="voice", prompt="Next"),
            event("turn.end", 2, status="completed"),
            event("voice_session_stopped", 2),
            event("voice_session_started", 2),
            event("transcription.connected", 2),
        ]
        for i, e in enumerate(events):
            e.update(mono_ns=9007199254740993 + i * 250000, ts="2026-01-01T00:00:00Z")
        data = self.replay(events)
        first, second = data["turns"]
        self.assertFalse(first["rounds"])
        self.assertIn(1, {v["event"] for v in first["voice"]})  # Request, no reply before interruption.
        self.assertTrue({2, 3, 4}.isdisjoint(v["event"] for v in first["voice"]))
        self.assertEqual(second["at_ms"], 1.5)
        self.assertTrue({2, 3, 4} <= {v["event"] for v in second["voice"]})
        self.assertTrue({"◇推断", "≈推算"} <= {v["evidence"] for v in second["voice"]})
        self.assertTrue({8, 9, 10} <= {row["event"] for row in data["lifecycle"]})

    def test_coalesced_speech_follows_the_next_voice_turn_across_numbering_gaps(self):
        data = self.replay([
            event("turn.start", 5, source="voice"),
            event("vad.utterance_metrics", 5, duration_ms=300),
            event("turn.end", 5, status="interrupted"),
            event("voice.unacted_coalesced", 5, fragment_count=2),
            event("turn.start", 9, source="voice"),
        ])
        earlier, later = data["turns"]
        self.assertTrue({1, 3}.isdisjoint(earlier["events"]))
        self.assertTrue({1, 3} <= {p["event"] for p in later["voice"] if p["evidence"] == "◇推断"})
        self.assertIn("2", next(p["detail"] for p in later["voice"] if p["event"] == 3))
        self.assertEqual(data["events"][3]["turn"], 5)

    def test_pending_speech_cannot_cross_a_session_or_text_turn(self):
        for barrier in ([event("voice_session_stopped"), event("voice_session_started")],
                        [event("turn.start", 2, source="text")]):
            with self.subTest(barrier=barrier[0]["name"]):
                data = self.replay([
                    event("turn.start", source="voice"), event("turn.end", status="interrupted"),
                    event("voice.unacted_coalesced"), *barrier,
                    event("turn.start", 3, source="voice"),
                ])
                self.assertFalse(any(2 in t["events"] for t in data["turns"][1:]))
                self.assertIn(2, {p["event"] for p in data["lifecycle"]})

    def test_warmup_duration_is_not_a_legacy_session_clock(self):
        data = self.replay([
            event("session.start", ts="2026-01-01T00:00:00Z"),
            event("legacy.kv_warmup_done", ts="2026-01-01T00:00:01Z", elapsed_ms=0),
            event("legacy.kv_warmup_done", ts="2026-01-01T00:00:03Z", elapsed_ms=0),
        ])
        self.assertEqual([p["at_ms"] for p in data["lifecycle"]], [0, 1000, 3000])

    def test_identical_continuations_keep_their_own_frames_and_streaming_actions(self):
        frames = self.bundle / "frames"
        frames.mkdir()
        (frames / "t001-s002-sleep.png").write_bytes(png())
        events = [event("turn.start"), ws("turn.input")]
        for n in (0, 2):
            events.extend([
                ws("response.created"),
                event("assistant.first_token"),
                action("press left", step=n + 1),
                event("legacy.usage", input_tokens=100, cached_tokens=50, output_tokens=8),
                ws("response.done"),
                event("assistant.raw_wire", raw="press left\nsleep 800"),
                event("assistant.reply", text="press left\nsleep 800"),
                action("sleep 800", step=n + 2),
            ])
        first, second = self.replay(events)["turns"][0]["rounds"]
        self.assertEqual(first["wire"], "press left\nsleep 800")
        self.assertEqual(first["wire"], second["wire"])
        self.assertFalse(second["narration"])
        self.assertEqual(second["frame"]["binding"], "◇ 候选推断")
        self.assertEqual(second["frame"]["name"], "t001-s002-sleep.png")
        for r, expected in [(first, [1, 2]), (second, [3, 4])]:
            self.assertEqual([a["step"] for g in r["groups"] for a in g["actions"]], expected)
            self.assertEqual(r["output_tokens"], 8)

    def test_periods_stop_at_failures_parse_errors_and_app_changes(self):
        keys = ["left", "down", "left", "up"] * 50
        events = [event("turn.start"), ws("turn.input")]
        events.extend(action("press " + key, step=i, frontmost_app="Game") for i, key in enumerate(keys, 1))
        events.extend([
            action("press up", ok=False, error="lost focus", frontmost_app="Game"),
            action("press up", frontmost_app="Game"),
            action("press up", frontmost_app="Editor"),
            event("wire.parse_error", raw_line="press ?", error="invalid key"),
            action("press up", frontmost_app="Editor"),
        ])
        r, = self.replay(events)["turns"][0]["rounds"]
        groups = r["groups"]
        self.assertEqual([len(g["actions"]) for g in groups], [200, 1, 1, 1, 1, 1])
        self.assertEqual([groups[i]["kind"] for i in (1, 4)], ["error", "error"])
        self.assertIn("50", groups[0]["summary"])
        self.assertIn("←", groups[0]["summary"])
        self.assertEqual([a["step"] for a in groups[0]["actions"]], list(range(1, 201)))

    def test_zero_based_continuations_keep_late_receipts_and_cache_pruning(self):
        data = self.replay([
            event("turn.start"), ws("turn.input", round=0, screenshot="first.jpg"),
            event("assistant.raw_wire", raw="press up", round=0),
            event("image_watermark_pruned", pruned_count=3),
            ws("continuation.input", round=1, images_added=0),
            action("press up", round=0, step=1),
            event("assistant.raw_wire", raw="press up", round=1),
            action("press up", round=1, step=2),
        ])
        first, second = data["turns"][0]["rounds"]
        self.assertEqual(first["groups"][0]["actions"][0]["step"], 1)
        self.assertEqual(second["groups"][0]["actions"][0]["step"], 2)
        self.assertEqual(second["frame"]["binding"], "沿用上帧")
        self.assertNotIn("cache_warning", first)
        self.assertIn("3", second["cache_warning"])

    def test_prefetch_after_done_does_not_extend_the_previous_turn(self):
        data = self.replay([
            event("turn.start", from_voice=True, elapsed_ms=1000),
            event("turn.done", completed=True, elapsed_ms=1250),
            event("turn.interrupted", reason="voice_barge_in", elapsed_ms=1550),
            event("voice.prefetch_frame", elapsed_ms=1650),
            event("turn.start", 2, from_voice=True, elapsed_ms=1900),
            event("model.turn", 2, elapsed_ms=2400, model_ms=440, ttfb_ms=200),
        ])
        first, second = data["turns"]
        self.assertEqual((first["duration_ms"], first["status"]), (250, "completed"))
        self.assertEqual(first["events"], [0, 1])
        self.assertEqual([v["event"] for v in second["voice"]], [2, 3, 4])
        self.assertEqual(second["rounds"][0]["at_ms"], 960)
        self.assertTrue(second["rounds"][0]["estimated"])

    def test_interleaved_strokes_preserve_draw_order_and_separate_visual_answers(self):
        commands = [
            "ink pen down green 4 1,2", "ink pen move 5,6", "ink pen up 5,6",
            "press left", "press down",
            "ink pen down red 2 1,1", "ink pen up 1,1",
        ]
        wire = "\n".join(commands + ["ink text1: Hello", "label 90 50: Again"])
        events = [event("turn.start"), ws("turn.input"), *map(action, commands),
                  event("assistant.raw_wire", raw=wire), event("assistant.reply", text="Here you go.")]
        r, = self.replay(events)["turns"][0]["rounds"]
        self.assertEqual([g["kind"] for g in r["groups"]], ["ink", "press", "ink"])
        self.assertEqual(r["narration"], "Here you go.")
        self.assertEqual(r["visual"], ["Hello", "Again"])

    def test_wire_is_lossless_and_data_island_cannot_be_closed_by_input(self):
        attack = "</script><script>evil()</script><img onerror=evil()>&\u2028\u2029"
        wire = "press left\n" * 500 + attack
        data = self.replay([
            event("turn.start", prompt=attack), ws("turn.input"),
            event("assistant.raw_wire", raw=wire, chars=len(wire)),
            event("assistant.reply", text=wire),
        ])
        page = self.report.read_text(encoding="utf-8")
        encoded = page.split(ISLAND)[1].split("</script>")[0]
        self.assertNotRegex(encoded, "[<>&\u2028\u2029]")
        self.assertNotIn("<script>evil()", page)
        self.assertNotIn("innerHTML", page)
        self.assertNotIn("fetch(", page)
        self.assertEqual(data["turns"][0]["text"], attack)
        self.assertEqual(data["turns"][0]["rounds"][0]["wire"], wire)
        self.assertEqual(data["events"][2]["raw"], wire)

    def test_redacts_private_path_prefixes_in_raw_and_formatted_errors(self):
        data = self.replay([
            event("turn.start"), ws("turn.input"),
            action("click", ok=False, error="Bad /Users/example-user/report.txt",
                   summary=r'{"error":"Could not open \/Users\/example-user\/nested.txt",'
                           r'"url":"file:\/\/\/Users\/example-user\/note.txt"}',
                   args=json.dumps({"path": r"C:\Users\example-user\other.txt"})),
        ])
        page = self.report.read_text(encoding="utf-8")
        self.assertNotIn("example-user", page)
        self.assertIn("report.txt", page)
        self.assertIn("other.txt", page)
        summary = json.loads(data["events"][2]["summary"])
        self.assertIn("nested.txt", summary["error"])
        self.assertEqual(summary["url"], "~/note.txt")

    def test_daily_log_sid_selection_never_mixes_sessions_or_overwrites_on_failure(self):
        source = self.bundle / "events-20260101.jsonl"
        for sid, width in (("demo", 60), ("other", 75)):
            folder = self.bundle / f"frames-20260101-{sid}"
            folder.mkdir()
            (folder / "input.png").write_bytes(png(width, 40))
        write_events(source, [
            event("turn.start", prompt="First user"), event("turn.start", sid="other", prompt="Other user"),
            ws("turn.input", screenshot="input.png"), ws("turn.input", sid="other", screenshot="input.png"),
            event("assistant.reply", text="First reply"), event("assistant.reply", sid="other", text="Other reply"),
        ])
        cmd = [sys.executable, CLI, source, "--out", self.report]
        subprocess.run(cmd, capture_output=True, check=True)
        latest = island(self.report)
        self.assertEqual(latest["sid"], "other")
        self.assertEqual(latest["turns"][0]["rounds"][0]["frame"]["width"], 75)
        self.assertNotIn("First user", self.report.read_text(encoding="utf-8"))
        subprocess.run(cmd + ["--sid", "demo"], capture_output=True, check=True)
        selected = island(self.report)
        self.assertEqual({e["sid"] for e in selected["events"]}, {"demo"})
        self.assertEqual(selected["turns"][0]["rounds"][0]["frame"]["width"], 60)
        old = self.report.read_bytes()
        self.assertNotIn(b"Other reply", old)
        self.assertNotEqual(subprocess.run(cmd + ["--sid", "missing"], capture_output=True).returncode, 0)
        self.assertEqual(self.report.read_bytes(), old)
        self.assertFalse(list(self.bundle.glob("*.tmp")))

    def test_mixed_logs_link_unscoped_media_only_in_recording_bundles(self):
        (self.bundle / "frames").mkdir()
        (self.bundle / "frames" / "input.png").write_bytes(png())
        (self.bundle / "recording.mov").write_bytes(b"video")
        data = self.replay([
            event("turn.start"), ws("turn.input", screenshot="input.png"), ws("response.done"),
            event("turn.start", sid="other"),
        ], "--sid", "demo")
        self.assertEqual({e["sid"] for e in data["events"]}, {"demo"})
        self.assertEqual(data["video"], "recording.mov")
        self.assertEqual(data["turns"][0]["rounds"][0]["frame"]["src"], "frames/input.png")

        # The same events in a daily log cannot claim loose files as their own.
        source = self.events.rename(self.bundle / "events-20260101.jsonl")
        subprocess.run([sys.executable, CLI, source, "--sid", "demo"], capture_output=True, check=True)
        data = island(self.report)
        self.assertFalse(data.get("video"))
        self.assertFalse(data["turns"][0]["rounds"][0]["frame"].get("src"))

    @unittest.skipUnless(shutil.which("node"), "JavaScript runtime needed for viewer geometry")
    def test_resized_frame_and_multi_display_strip_use_different_coordinate_spaces(self):
        template = (ROOT / "skydive-replay" / "template.html").read_text(encoding="utf-8")
        start = template.index("function frameGeometry(")
        geometry = template[start:template.index("\n}", start) + 2]
        script = geometry + """
        const point = {x: 528, y: 297};
        const model = {picture_w: 1056, picture_h: 594};
        console.log(JSON.stringify([
          frameGeometry({...model, width: 2112, height: 1188}, point),
          frameGeometry({...model, width: 1056, height: 714}, point),
          frameGeometry({width: 1056, height: 594}, point)
        ]));
        """
        scaled, strip, legacy = json.loads(subprocess.check_output(["node", "-e", script]))
        self.assertEqual(scaled, {"split": None, "left": 50, "top": 50})
        self.assertEqual(legacy, scaled)
        self.assertAlmostEqual(strip["split"], 594 / 714 * 100)
        self.assertAlmostEqual(strip["top"], 297 / 714 * 100)
        self.assertEqual(strip["left"], 50)

    def test_portable_frame_dimensions_and_optional_video(self):
        frames = self.bundle / "frames"
        frames.mkdir()
        image = png()
        (frames / "screen.png").write_bytes(image)
        events = [event("turn.start"), ws("turn.input", screenshot="screen.png", picture_w=1056, picture_h=594),
                  ws("response.created"), ws("response.done")]
        (self.bundle / "recording.mp4").write_bytes(b"video")
        portable = self.replay(events, "--portable")
        self.assertFalse(portable.get("video"))
        frame = portable["turns"][0]["rounds"][0]["frame"]
        self.assertEqual(frame["binding"], "✓ 模型输入")
        self.assertEqual((frame["width"], frame["height"], frame["picture_h"]), (1056, 714, 594))
        self.assertEqual(frame["src"], "data:image/png;base64," + base64.b64encode(image).decode())
        linked = self.replay(events)
        self.assertEqual(linked["video"], "recording.mp4")
        self.assertEqual(linked["turns"][0]["rounds"][0]["frame"]["src"], "frames/screen.png")

    def test_batch_windows_model_turns_and_interruption(self):
        logs = [self.bundle / name for name in ("copilot-auto-one", "copilot-auto-two", "other")]
        events = [
            {"event": "turn.start", "user_input": "Open camera", "from_voice": True},
            {"event": "model.turn", "step": 1, "ttfb_ms": 130, "model_ms": 180, "raw_wire": "click"},
            {"event": "tool.exec", "tool": "click", "ok": False, "raw_line": "click"},
            {"event": "model.turn", "step": 2, "is_continuation": True, "raw_wire": "press left"},
            {"event": "turn.done", "interrupted": True, "completed": False, "stop_reason": "voice_barge_in"},
        ]
        for folder in logs:
            folder.mkdir()
            write_events(folder / "events.jsonl", [
                dict(e, sid="win", turn=1, elapsed_ms=i * 200) for i, e in enumerate(events)
            ])
        subprocess.run([sys.executable, CLI, "--all", self.bundle], capture_output=True, check=True)
        self.assertFalse((logs[2] / "replay.html").exists())
        for folder in logs[:2]:
            turn, = island(folder / "replay.html")["turns"]
            self.assertEqual(turn["text"], "Open camera")
            self.assertEqual(turn["status"], "interrupted")
            first, second = turn["rounds"]
            self.assertEqual((first["ttfb_ms"], first["duration_ms"]), (130, 180))
            self.assertEqual(first["groups"][0]["kind"], "error")
            self.assertEqual(second["wire"], "press left")

    def recording_session(self):
        recorder = runpy.run_path(str(ROOT / "bin" / "skydive-auto-record"))
        session = recorder["CopilotRecordingSession"](
            sid="demo", out_root=self.bundle, telemetry_dir=self.bundle / "telemetry",
            display=1, with_mic=False, show_clicks=False, notify_enabled=False, trigger_source="test",
        )
        row = event("turn.start", prompt="Start now")
        session.record_event(json.dumps(row), row)
        session.recorder.stop = mock.Mock(return_value=(0, "", False))
        return session

    def test_mixed_recorder_keeps_same_named_frames_separate(self):
        session = self.recording_session()
        session.video_path.write_bytes(b"video")
        for sid in ("demo", "other"):
            folder = session.telemetry_dir / f"frames-20260101-{sid}"
            folder.mkdir(parents=True)
            (folder / "input.jpg").write_bytes(sid.encode())
            for row in [ws("turn.input", sid=sid, screenshot="input.jpg"), ws("response.done", sid=sid)]:
                session.record_event(json.dumps(row), row)
        session.stop("test")
        data = island(session.bundle_dir / "replay.html")
        for sid in ("demo", "other"):
            self.assertEqual((session.frames_dir / sid / "input.jpg").read_bytes(), sid.encode())
        self.assertEqual({e["sid"] for e in data["events"]}, {"demo"})
        self.assertEqual(data["video"], "recording.mov")
        self.assertEqual(data["turns"][0]["rounds"][0]["frame"]["src"], "frames/demo/input.jpg")

    def test_recorder_stop_exports_and_export_failure_preserves_archive(self):
        success = self.recording_session()
        success.stop("test")
        data = island(success.bundle_dir / "replay.html")
        self.assertEqual(data["turns"][0]["text"], "Start now")
        failed = self.recording_session()
        with mock.patch.object(subprocess, "run", side_effect=OSError("export unavailable")):
            failed.stop("test")
        self.assertTrue(failed.md_path.exists())
        self.assertEqual(json.loads(failed.meta_path.read_text(encoding="utf-8"))["event_count"], 1)
        self.assertEqual(json.loads(failed.events_path.read_text(encoding="utf-8"))["prompt"], "Start now")
