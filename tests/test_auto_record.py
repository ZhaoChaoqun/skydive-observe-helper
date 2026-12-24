import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock


def load_auto_record_module():
    script_path = Path(__file__).resolve().parent.parent / "bin" / "skydive-auto-record"
    loader = importlib.machinery.SourceFileLoader("skydive_auto_record", str(script_path))
    spec = importlib.util.spec_from_loader("skydive_auto_record", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _set_tree_mtime(path: Path, ts: float) -> None:
    if path.is_dir():
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                os.utime(os.path.join(root, name), (ts, ts))
            for name in dirs:
                os.utime(os.path.join(root, name), (ts, ts))
    os.utime(path, (ts, ts))


class AutoRecordPromptExtractionTests(unittest.TestCase):
    def test_deduplicates_turn_start_and_user_input_while_preserving_repeated_turns(self):
        mod = load_auto_record_module()
        events = [
            {"sid": "s1", "turn": 1, "name": "turn.start", "prompt": "Open 2048."},
            {"sid": "s1", "turn": 1, "name": "user.input", "text": "Open 2048."},
            {"sid": "s1", "turn": 2, "name": "turn.start", "prompt": "Start new game."},
            {"sid": "s1", "turn": 2, "name": "user.input", "text": "Start new game."},
            # Same utterance intentionally spoken again on a later turn must be preserved.
            {"sid": "s1", "turn": 3, "name": "turn.start", "prompt": "Start new game."},
            {"sid": "s1", "turn": 3, "name": "user.input", "text": "Start new game."},
            # Unindexed back-to-back pair is also deduplicated.
            {"sid": "s1", "name": "turn.start", "prompt": "Faster."},
            {"sid": "s1", "name": "user.input", "text": "Faster."},
        ]
        self.assertEqual(
            mod.extract_deduplicated_prompts(events),
            ["Open 2048.", "Start new game.", "Start new game.", "Faster."],
        )

    def test_build_screencapture_and_audio_mux_commands(self):
        mod = load_auto_record_module()
        vid = Path("/tmp/recording.mov")
        mic = Path("/tmp/.mic.wav")
        out = Path("/tmp/.recording.muxed.mov")

        # External ffmpeg mic mode: screencapture captures system audio (-A) without wedged replayd -g.
        sc_ext = mod.build_screencapture_cmd(
            1, vid, show_clicks=True, with_mic=True, use_external_mic=True
        )
        self.assertIn("-A", sc_ext)
        self.assertNotIn("-g", sc_ext)
        self.assertIn("-k", sc_ext)

        # Fallback mode when ffmpeg is absent: keeps -g and -A.
        sc_fb = mod.build_screencapture_cmd(
            1, vid, show_clicks=False, with_mic=True, use_external_mic=False
        )
        self.assertIn("-g", sc_fb)
        self.assertIn("-A", sc_fb)
        self.assertNotIn("-k", sc_fb)

        # No-mic mode omits both -g and -A.
        sc_nomic = mod.build_screencapture_cmd(
            2, vid, show_clicks=True, with_mic=False, use_external_mic=False
        )
        self.assertNotIn("-g", sc_nomic)
        self.assertNotIn("-A", sc_nomic)

        # Default mux commands compress in a single pass via Apple Silicon HEVC VideoToolbox.
        default_cfg = mod.load_compression_config({})
        mux_both = mod.build_audio_mux_cmd(
            "/opt/homebrew/bin/ffmpeg",
            vid,
            mic,
            out,
            has_system_audio=True,
            config=default_cfg,
        )
        self.assertIn("hevc_videotoolbox", mux_both)
        self.assertIn("scale='min(1440,iw)':-2,fps=12", mux_both)
        self.assertIn("hvc1", mux_both)
        self.assertIn("64k", mux_both)
        self.assertTrue(any("normalize=0" in arg for arg in mux_both))

        mux_mic_only = mod.build_audio_mux_cmd(
            "/opt/homebrew/bin/ffmpeg",
            vid,
            mic,
            out,
            has_system_audio=False,
            config=default_cfg,
        )
        self.assertIn("hevc_videotoolbox", mux_mic_only)
        self.assertIn("1:a:0", mux_mic_only)
        self.assertIn("64k", mux_mic_only)

        # Lossless copy fallback explicitly uses -c:v copy and preserves amix normalize=0.
        mux_copy = mod.build_audio_mux_cmd(
            "/opt/homebrew/bin/ffmpeg",
            vid,
            mic,
            out,
            has_system_audio=True,
            compress=False,
            config=default_cfg,
        )
        self.assertIn("copy", mux_copy)
        self.assertNotIn("hevc_videotoolbox", mux_copy)
        self.assertTrue(any("normalize=0" in arg for arg in mux_copy))

        mux_copy_mic = mod.build_audio_mux_cmd(
            "/opt/homebrew/bin/ffmpeg",
            vid,
            mic,
            out,
            has_system_audio=False,
            compress=False,
            config=default_cfg,
        )
        self.assertIn("copy", mux_copy_mic)
        self.assertIn("1:a:0", mux_copy_mic)


class CompressionConfigAndCommandTests(unittest.TestCase):
    def test_env_overrides_and_video_compress_cmd(self):
        mod = load_auto_record_module()
        env = {
            "SKYDIVE_RECORD_COMPRESS": "1",
            "SKYDIVE_RECORD_MAX_WIDTH": "1280",
            "SKYDIVE_RECORD_FPS": "10",
            "SKYDIVE_RECORD_HEVC_QUALITY": "52",
            "SKYDIVE_RECORD_AUDIO_BITRATE": "48k",
            "SKYDIVE_RECORD_MAX_GB": "1.5",
        }
        cfg = mod.load_compression_config(env)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.max_width, 1280)
        self.assertEqual(cfg.fps, 10)
        self.assertEqual(cfg.hevc_quality, 52)
        self.assertEqual(cfg.audio_bitrate, "48k")
        self.assertEqual(cfg.video_filter, "scale='min(1280,iw)':-2,fps=10")
        self.assertEqual(mod.load_max_disk_bytes(env), int(1.5 * (1024 ** 3)))

        cmd = mod.build_video_compress_cmd(
            "/opt/homebrew/bin/ffmpeg",
            Path("/tmp/in.mov"),
            Path("/tmp/out.mov"),
            config=cfg,
        )
        self.assertIn("0:v:0", cmd)
        self.assertIn("0:a?", cmd)
        self.assertIn("scale='min(1280,iw)':-2,fps=10", cmd)
        self.assertIn("hevc_videotoolbox", cmd)
        self.assertIn("52", cmd)
        self.assertIn("hvc1", cmd)
        self.assertIn("48k", cmd)
        self.assertIn("+faststart", cmd)

        # SKYDIVE_RECORD_COMPRESS=0 disables HEVC and keeps -c:v copy in mux cmd.
        off_cfg = mod.load_compression_config({"SKYDIVE_RECORD_COMPRESS": "0"})
        self.assertFalse(off_cfg.enabled)
        mux_off = mod.build_audio_mux_cmd(
            "/opt/homebrew/bin/ffmpeg",
            Path("/tmp/in.mov"),
            Path("/tmp/.mic.wav"),
            Path("/tmp/out.mov"),
            has_system_audio=True,
            config=off_cfg,
        )
        self.assertIn("copy", mux_off)
        self.assertNotIn("hevc_videotoolbox", mux_off)

        # SKYDIVE_RECORD_MAX_GB=0 disables retention pruning; invalid values fall back safely.
        self.assertEqual(mod.load_max_disk_bytes({"SKYDIVE_RECORD_MAX_GB": "0"}), 0)
        self.assertEqual(
            mod.load_max_disk_bytes({"SKYDIVE_RECORD_MAX_GB": "bad"}),
            int(3.0 * (1024 ** 3)),
        )
        bad_cfg = mod.load_compression_config(
            {
                "SKYDIVE_RECORD_MAX_WIDTH": "oops",
                "SKYDIVE_RECORD_FPS": "-5",
                "SKYDIVE_RECORD_HEVC_QUALITY": "999",
            }
        )
        self.assertEqual(bad_cfg.max_width, 1440)
        self.assertEqual(bad_cfg.fps, 12)
        self.assertEqual(bad_cfg.hevc_quality, 45)


class RecorderCompressionFallbackTests(unittest.TestCase):
    def test_hevc_mux_success_replaces_atomically_and_cleans_mic(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            mic = bundle / ".mic.wav"
            video.write_bytes(b"RAW-VIDEO" * 1000)
            mic.write_bytes(b"WAV-DATA" * 300)

            rec = mod.MacAudioVideoRecorder(
                bundle_dir=bundle,
                video_path=video,
                display=1,
                with_mic=True,
                show_clicks=True,
                compression_config=mod.CompressionConfig(enabled=True),
            )
            rec.ffmpeg_bin = "/opt/homebrew/bin/ffmpeg"
            rec.ffprobe_bin = "/opt/homebrew/bin/ffprobe"
            rec.use_external_mic = True

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                Path(cmd[-1]).write_bytes(b"HEVC-COMPRESSED")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch.object(mod, "probe_has_audio_stream", return_value=True), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertTrue(rec.video_compressed)
            self.assertEqual(rec.raw_video_bytes, 9000)
            self.assertEqual(len(calls), 1)
            self.assertIn("hevc_videotoolbox", calls[0])
            self.assertEqual(video.read_bytes(), b"HEVC-COMPRESSED")
            self.assertFalse(mic.exists())
            self.assertFalse((bundle / ".recording.muxed.mov").exists())

    def test_hevc_mux_failure_falls_back_to_stream_copy(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            mic = bundle / ".mic.wav"
            video.write_bytes(b"RAW-VIDEO" * 1000)
            mic.write_bytes(b"WAV-DATA" * 300)

            rec = mod.MacAudioVideoRecorder(
                bundle_dir=bundle,
                video_path=video,
                display=1,
                with_mic=True,
                show_clicks=True,
                compression_config=mod.CompressionConfig(enabled=True),
            )
            rec.ffmpeg_bin = "/opt/homebrew/bin/ffmpeg"
            rec.ffprobe_bin = "/opt/homebrew/bin/ffprobe"
            rec.use_external_mic = True

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if "hevc_videotoolbox" in cmd:
                    # Leave a partial temp file behind to verify cleanup.
                    Path(cmd[-1]).write_bytes(b"partial")
                    return subprocess.CompletedProcess(cmd, 1, b"", b"videotoolbox unavailable")
                Path(cmd[-1]).write_bytes(b"COPY-MUXED-VIDEO")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch.object(mod, "probe_has_audio_stream", return_value=True), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertFalse(rec.video_compressed)
            self.assertEqual(len(calls), 2)
            self.assertIn("hevc_videotoolbox", calls[0])
            self.assertIn("copy", calls[1])
            self.assertEqual(video.read_bytes(), b"COPY-MUXED-VIDEO")
            self.assertFalse(mic.exists())
            self.assertFalse((bundle / ".recording.muxed.mov").exists())

    def test_zero_byte_hevc_output_triggers_copy_fallback(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            mic = bundle / ".mic.wav"
            video.write_bytes(b"RAW-VIDEO" * 500)
            mic.write_bytes(b"WAV-DATA" * 300)

            rec = mod.MacAudioVideoRecorder(
                bundle_dir=bundle,
                video_path=video,
                display=1,
                with_mic=True,
                show_clicks=False,
                compression_config=mod.CompressionConfig(enabled=True),
            )
            rec.ffmpeg_bin = "/opt/homebrew/bin/ffmpeg"
            rec.ffprobe_bin = "/opt/homebrew/bin/ffprobe"
            rec.use_external_mic = True

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if "hevc_videotoolbox" in cmd:
                    Path(cmd[-1]).write_bytes(b"")  # 0-byte output despite rc=0
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                Path(cmd[-1]).write_bytes(b"SAFE-COPY-MUX")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch.object(mod, "probe_has_audio_stream", return_value=False), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertFalse(rec.video_compressed)
            self.assertEqual(len(calls), 2)
            self.assertEqual(video.read_bytes(), b"SAFE-COPY-MUX")

    def test_video_only_hevc_compress_and_failure_preserves_original(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            video.write_bytes(b"ORIGINAL-H264" * 200)

            # 1. Failure preserves original recording.mov and deletes temp file.
            rec_fail = mod.MacAudioVideoRecorder(
                bundle_dir=bundle,
                video_path=video,
                display=1,
                with_mic=False,
                show_clicks=False,
                compression_config=mod.CompressionConfig(enabled=True),
            )
            rec_fail.ffmpeg_bin = "/opt/homebrew/bin/ffmpeg"

            def fail_run(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"broken")
                return subprocess.CompletedProcess(cmd, 1, b"", b"codec error")

            with mock.patch.object(mod.subprocess, "run", side_effect=fail_run):
                _rc, _err, mux_ok = rec_fail.stop()

            self.assertFalse(mux_ok)
            self.assertFalse(rec_fail.video_compressed)
            self.assertEqual(video.read_bytes(), b"ORIGINAL-H264" * 200)
            self.assertFalse((bundle / ".recording.hevc.mov").exists())

            # 2. Success replaces recording.mov atomically in a single video-only pass.
            rec_ok = mod.MacAudioVideoRecorder(
                bundle_dir=bundle,
                video_path=video,
                display=1,
                with_mic=False,
                show_clicks=False,
                compression_config=mod.CompressionConfig(enabled=True),
            )
            rec_ok.ffmpeg_bin = "/opt/homebrew/bin/ffmpeg"

            def ok_run(cmd, **kwargs):
                self.assertIn("hevc_videotoolbox", cmd)
                self.assertIn("0:a?", cmd)
                Path(cmd[-1]).write_bytes(b"SMALL-HEVC")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch.object(mod.subprocess, "run", side_effect=ok_run):
                _rc, _err, mux_ok = rec_ok.stop()

            self.assertFalse(mux_ok)
            self.assertTrue(rec_ok.video_compressed)
            self.assertEqual(video.read_bytes(), b"SMALL-HEVC")
            self.assertFalse((bundle / ".recording.hevc.mov").exists())

    def test_sessions_record_compression_meta_and_invoke_pruning(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copilot_session = mod.CopilotRecordingSession(
                sid="test-sid",
                out_root=root,
                telemetry_dir=root / "telemetry",
                display=1,
                with_mic=False,
                show_clicks=False,
                notify_enabled=False,
                trigger_source="test",
            )
            copilot_session.bundle_dir.mkdir(parents=True, exist_ok=True)
            copilot_session.video_path.write_bytes(b"X" * 2048)

            def fake_stop():
                copilot_session.recorder.raw_video_bytes = 2048
                copilot_session.video_path.write_bytes(b"Y" * 128)
                copilot_session.recorder.video_compressed = True
                return (0, "", False)

            with mock.patch.object(copilot_session.recorder, "stop", side_effect=fake_stop), \
                 mock.patch.object(mod, "load_max_disk_bytes", return_value=1024 * 1024), \
                 mock.patch.object(mod, "prune_old_bundles") as prune_mock:
                copilot_session.stop(reason="turn_ended")

            meta = json.loads(copilot_session.meta_path.read_text(encoding="utf-8"))
            self.assertTrue(meta["video_compressed"])
            self.assertEqual(meta["video_bytes"], 128)
            self.assertEqual(meta["video_raw_bytes"], 2048)
            prune_mock.assert_called_once_with(
                root, 1024 * 1024, active_bundle=copilot_session.bundle_dir
            )

            # Same check for ChatGPT RecordingSession.
            chat_session = mod.RecordingSession(
                session_num=7,
                out_root=root,
                display=1,
                with_mic=False,
                show_clicks=False,
                notify_enabled=False,
                sd_sh_path=None,
                enable_sd_media=False,
                enable_sd_all=False,
                trigger_source="test",
            )
            chat_session.bundle_dir.mkdir(parents=True, exist_ok=True)
            chat_session.video_path.write_bytes(b"A" * 4096)

            def fake_chat_stop():
                chat_session.recorder.raw_video_bytes = 4096
                chat_session.video_path.write_bytes(b"B" * 256)
                chat_session.recorder.video_compressed = True
                return (0, "", False)

            with mock.patch.object(chat_session.recorder, "stop", side_effect=fake_chat_stop), \
                 mock.patch.object(mod, "load_max_disk_bytes", return_value=2048 * 1024), \
                 mock.patch.object(mod, "prune_old_bundles") as prune_chat_mock:
                chat_session.stop(db_path=None, reason="session_idle")

            chat_meta = json.loads(chat_session.meta_path.read_text(encoding="utf-8"))
            self.assertTrue(chat_meta["video_compressed"])
            self.assertEqual(chat_meta["video_bytes"], 256)
            self.assertEqual(chat_meta["video_raw_bytes"], 4096)
            prune_chat_mock.assert_called_once_with(
                root, 2048 * 1024, active_bundle=chat_session.bundle_dir
            )


class PruneOldBundlesTests(unittest.TestCase):
    def test_prunes_oldest_first_and_protects_active_recent_and_unrelated(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = time.time()

            def make_bundle(name: str, size: int, age_sec: float) -> Path:
                b = root / name
                b.mkdir()
                (b / "recording.mov").write_bytes(b"0" * size)
                _set_tree_mtime(b, now - age_sec)
                return b

            oldest = make_bundle("copilot-auto-s1-20260101-000001", 1000, 3600)
            second = make_bundle("auto-s2-20260101-000002", 1000, 1800)
            third = make_bundle("copilot-auto-s3-20260101-000003", 1000, 900)
            active_old = make_bundle("copilot-auto-active-20260101-000000", 1000, 7200)
            recent = make_bundle("auto-s4-20260101-000004", 1000, 10)

            # Unrelated directory and file must never be touched.
            unrelated_dir = root / "my-notes"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.bin").write_bytes(b"9" * 5000)
            _set_tree_mtime(unrelated_dir, now - 99999)
            unrelated_file = root / "notes.txt"
            unrelated_file.write_text("keep", encoding="utf-8")

            # Total bundle bytes = 5000; cap = 3000 -> must prune oldest & second (2000),
            # skip active_old (even though oldest!), keep third & recent (total = 3000 <= cap).
            pruned = mod.prune_old_bundles(
                root, max_bytes=3000, active_bundle=active_old, min_age_seconds=60.0
            )
            self.assertEqual(pruned, [oldest, second])
            self.assertFalse(oldest.exists())
            self.assertFalse(second.exists())
            self.assertTrue(third.exists())
            self.assertTrue(active_old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(unrelated_dir.exists())
            self.assertTrue(unrelated_file.exists())

            # Calling again when already <= cap deletes nothing.
            self.assertEqual(
                mod.prune_old_bundles(root, max_bytes=3000, active_bundle=active_old, min_age_seconds=60.0),
                [],
            )

            # Even if cap is very tiny, active_bundle and recent bundles are NEVER deleted.
            pruned2 = mod.prune_old_bundles(
                root, max_bytes=100, active_bundle=active_old, min_age_seconds=60.0
            )
            self.assertEqual(pruned2, [third])
            self.assertTrue(active_old.exists())
            self.assertTrue(recent.exists())

    def test_recent_inner_file_protects_bundle_with_old_dir_mtime(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = time.time()
            b = root / "copilot-auto-growing-20260101-000001"
            b.mkdir()
            mov = b / "recording.mov"
            mov.write_bytes(b"1" * 2000)
            os.utime(b, (now - 600, now - 600))
            os.utime(mov, (now - 5, now - 5))

            pruned = mod.prune_old_bundles(root, max_bytes=100, min_age_seconds=60.0)
            self.assertEqual(pruned, [])
            self.assertTrue(b.exists())

    def test_disabled_when_max_bytes_zero(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            b = root / "auto-s1-20260101-000001"
            b.mkdir()
            (b / "recording.mov").write_bytes(b"0" * 5000)
            _set_tree_mtime(b, time.time() - 3600)
            self.assertEqual(mod.prune_old_bundles(root, max_bytes=0), [])
            self.assertTrue(b.exists())


class CompactCommandTests(unittest.TestCase):
    def test_compact_skips_hevc_small_recent_and_supports_dry_run_and_validation(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = time.time()

            def make_case(name: str, size: int, age_sec: float, with_meta: bool = True) -> Path:
                b = root / name
                b.mkdir()
                mov = b / "recording.mov"
                mov.write_bytes(b"V" * size)
                if with_meta:
                    (b / "summary.meta.json").write_text(
                        json.dumps({"video_bytes": size}), encoding="utf-8"
                    )
                _set_tree_mtime(b, now - age_sec)
                return mov

            h264_big = make_case("copilot-auto-h264-1", 4000, 120)
            hevc_big = make_case("copilot-auto-hevc-2", 4000, 120)
            small_h264 = make_case("copilot-auto-small-3", 500, 120)
            recent_h264 = make_case("copilot-auto-recent-4", 4000, 5)
            bigger_out = make_case("auto-s5-bigger", 4000, 120)
            bad_dur = make_case("auto-s6-baddur", 4000, 120)

            def fake_probe(path: Path, _tool=None):
                if path.name.startswith(".recording.compact"):
                    if path.parent == bad_dur.parent:
                        return {"codec_name": "hevc", "width": 1440, "height": 810, "duration": 0.0, "size": path.stat().st_size}
                    return {"codec_name": "hevc", "width": 1440, "height": 810, "duration": 10.0, "size": path.stat().st_size}
                if path == hevc_big or path.read_bytes().startswith(b"H"):
                    return {"codec_name": "hevc", "width": 1440, "height": 810, "duration": 10.0, "size": path.stat().st_size}
                return {"codec_name": "h264", "width": 4096, "height": 2304, "duration": 10.0, "size": path.stat().st_size}

            def fake_run(cmd, **kwargs):
                out_path = Path(cmd[-1])
                if out_path.parent == bigger_out.parent:
                    out_path.write_bytes(b"H" * 5000)  # larger than original 4000 -> must skip
                elif out_path.parent == bad_dur.parent:
                    out_path.write_bytes(b"H" * 1000)  # duration=0.0 -> must reject
                else:
                    out_path.write_bytes(b"H" * 800)
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            min_mb = 1000 / (1024 * 1024)  # threshold = 1000 bytes

            # 1. Dry-run finds candidates without invoking ffmpeg.
            with mock.patch.object(mod, "probe_video_info", side_effect=fake_probe), \
                 mock.patch.object(mod.subprocess, "run") as run_mock:
                dry = mod.compact_recordings(
                    [root],
                    min_mb=min_mb,
                    dry_run=True,
                    min_age_seconds=30.0,
                    ffmpeg_bin="/opt/homebrew/bin/ffmpeg",
                    ffprobe_bin="/opt/homebrew/bin/ffprobe",
                )
            run_mock.assert_not_called()
            self.assertEqual(dry.dry_run_candidates, 3)  # h264_big, bigger_out, bad_dur
            self.assertEqual(dry.skipped_hevc, 1)
            self.assertEqual(dry.skipped_small, 1)
            self.assertEqual(dry.skipped_recent, 1)

            # 2. Real pass compacts h264_big, skips bigger_out, rejects bad_dur, updates meta.
            with mock.patch.object(mod, "probe_video_info", side_effect=fake_probe), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                res1 = mod.compact_recordings(
                    [root],
                    min_mb=min_mb,
                    dry_run=False,
                    min_age_seconds=30.0,
                    ffmpeg_bin="/opt/homebrew/bin/ffmpeg",
                    ffprobe_bin="/opt/homebrew/bin/ffprobe",
                )

            self.assertEqual(res1.compacted, 1)
            self.assertEqual(res1.skipped_hevc, 1)
            self.assertEqual(res1.skipped_small, 1)
            self.assertEqual(res1.skipped_recent, 1)
            self.assertEqual(res1.skipped_not_smaller, 1)
            self.assertEqual(res1.failed, 1)
            self.assertEqual(res1.bytes_before, 4000)
            self.assertEqual(res1.bytes_after, 800)
            self.assertEqual(h264_big.stat().st_size, 800)
            self.assertEqual(bigger_out.stat().st_size, 4000)
            self.assertEqual(bad_dur.stat().st_size, 4000)
            self.assertFalse((bad_dur.parent / ".recording.compact.hevc.mov").exists())
            self.assertFalse((bigger_out.parent / ".recording.compact.hevc.mov").exists())

            meta = json.loads((h264_big.parent / "summary.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["video_bytes"], 800)
            self.assertEqual(meta["video_raw_bytes"], 4000)
            self.assertTrue(meta["video_compressed"])

            # 3. Re-running on h264_big is 100% idempotent (now skipped as hevc, zero ffmpeg calls).
            with mock.patch.object(mod, "probe_video_info", side_effect=fake_probe), \
                 mock.patch.object(mod.subprocess, "run") as run_mock2:
                res2 = mod.compact_recordings(
                    [h264_big.parent],
                    min_mb=0.0,
                    dry_run=False,
                    min_age_seconds=30.0,
                    ffmpeg_bin="/opt/homebrew/bin/ffmpeg",
                    ffprobe_bin="/opt/homebrew/bin/ffprobe",
                )
            run_mock2.assert_not_called()
            self.assertEqual(res2.compacted, 0)
            self.assertEqual(res2.skipped_hevc, 1)

    def test_compact_real_ffmpeg_end_to_end_idempotency(self):
        mod = load_auto_record_module()
        ffmpeg_bin = mod.find_media_tool("ffmpeg")
        ffprobe_bin = mod.find_media_tool("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not installed")

        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td) / "copilot-auto-e2e-20260101-000001"
            bundle.mkdir()
            mov = bundle / "recording.mov"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=duration=1.5:size=1920x1080:rate=30",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1.5",
                    "-c:v",
                    "libx264",
                    "-b:v",
                    "8M",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    str(mov),
                ],
                check=True,
            )
            orig_size = mov.stat().st_size
            meta_path = bundle / "summary.meta.json"
            meta_path.write_text(json.dumps({"video_bytes": orig_size}), encoding="utf-8")
            old_ts = time.time() - 120.0
            _set_tree_mtime(bundle, old_ts)

            # First pass via CLI subcommand compacts H.264 -> HEVC and updates meta.
            rc1 = mod.main(["compact", "--dir", str(td), "--min-mb", "0.1"])
            self.assertEqual(rc1, 0)
            new_size = mov.stat().st_size
            self.assertLess(new_size, orig_size)
            info = mod.probe_video_info(mov, ffprobe_bin)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["codec_name"], "hevc")
            self.assertLessEqual(info["width"], 1440)
            self.assertGreater(info["duration"], 1.0)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["video_bytes"], new_size)
            self.assertEqual(meta["video_raw_bytes"], orig_size)
            self.assertTrue(meta["video_compressed"])

            # Second pass is completely idempotent (already HEVC).
            summary2 = mod.compact_recordings([Path(td)], min_mb=0.0)
            self.assertEqual(summary2.compacted, 0)
            self.assertEqual(summary2.skipped_hevc, 1)


if __name__ == "__main__":
    unittest.main()
