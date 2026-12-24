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

        capture = mod.build_ffmpeg_mic_cmd("ffmpeg", mic)
        for flag, value in (("-thread_queue_size", "4096"), ("-use_wallclock_as_timestamps", "1")):
            self.assertLess(capture.index(flag), capture.index("-i"))
            self.assertEqual(capture[capture.index(flag) + 1], value)
        self.assertEqual(
            capture[capture.index("-af") + 1],
            "aresample=async=1000:min_hard_comp=0.100000:first_pts=0",
        )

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


class NativeBuildTests(unittest.TestCase):
    def test_refresh_on_source_or_plist_change_publishes_only_successful_builds(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / ".build" / "skydive-capture"
            for name in ("Recorder.swift", "Movie.swift", "Info.plist"):
                (root / name).write_text("fixture")

            def build(cmd, **kwargs):
                self.assertIn("-parse-as-library", cmd)
                self.assertIn("-warnings-as-errors", cmd)
                self.assertIn("__info_plist", cmd)
                self.assertIn(str(root / "Info.plist"), cmd)
                self.assertIn(str(root / "Movie.swift"), cmd)
                self.assertIn(str(root / "Recorder.swift"), cmd)
                target = Path(cmd[cmd.index("-o") + 1])
                self.assertNotEqual(target, binary)
                self.assertEqual(target.parent.parent, binary.parent)
                target.write_bytes(b"helper")
                target.chmod(0o755)
                return subprocess.CompletedProcess(cmd, 0, stderr="")

            with mock.patch.object(mod, "find_media_tool", return_value="/usr/bin/swiftc"), \
                 mock.patch.object(subprocess, "run", side_effect=build) as run:
                mod._refresh_native_capture(root, binary)
                mod._refresh_native_capture(root, binary)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(binary.read_bytes(), b"helper")
                for i, name in enumerate(("Movie.swift", "Info.plist"), 2):
                    os.utime(binary, (1, 1))
                    for fixture in root.glob("*.*"):
                        if fixture.is_file():
                            os.utime(fixture, (0, 0))
                    os.utime(root / name, (2, 2))
                    mod._refresh_native_capture(root, binary)
                    self.assertEqual(run.call_count, i)
                os.utime(binary, (1, 1))
                run.side_effect = subprocess.TimeoutExpired("swiftc", 60)
                mod._refresh_native_capture(root, binary)
                self.assertEqual(binary.read_bytes(), b"helper")
                self.assertEqual(list(binary.parent.iterdir()), [binary])


class NativeCaptureTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_auto_record_module()
        self.bundle = Path("test-bundle")
        self.video = self.bundle / "recording.mov"
        self.binary = Path(self.mod.__file__).resolve().parents[1] / ".build" / "skydive-capture"
        self.rec = self.mod.MacAudioVideoRecorder(
            self.bundle, self.video, 2, True, True, self.mod.CompressionConfig()
        )
        self.popen = self._patch(subprocess, "Popen")
        self._patch(Path, "mkdir")
        self.exists = self._patch(os.path, "lexists", return_value=False)
        self._patch(self.mod.sys, "platform", "darwin")
        self.version = self._patch(self.mod.platform, "mac_ver", return_value=("15.0", "", ""))
        self.is_file = self._patch(Path, "is_file", return_value=True)
        self.access = self._patch(os, "access", return_value=True)
        self.refresh = self._patch(self.mod, "_refresh_native_capture")
        env = mock.patch.dict(os.environ, {"SKYDIVE_RECORD_NATIVE": "", "SKYDIVE_CAPTURE_BIN": ""})
        env.start()
        self.addCleanup(env.stop)

    def _patch(self, *args, **kwargs):
        patch = mock.patch.object(*args, **kwargs)
        self.addCleanup(patch.stop)
        return patch.start()

    def _helper(self, data, *, eof=True, rc=0):
        # Use a real pipe for select/read, never a real capture process.
        read_fd, write_fd = os.pipe()
        proc = mock.Mock(returncode=rc)
        proc.stdout = os.fdopen(read_fd, "rb")
        self.addCleanup(proc.stdout.close)
        os.write(write_fd, data)
        if eof:
            os.close(write_fd)
        else:
            self.addCleanup(os.close, write_fd)
        proc.poll.return_value = None
        proc.communicate.return_value = (b"", b"frames=12\n")
        self.popen.return_value = proc
        return proc

    def test_native_gates_and_explicit_binary(self):
        with mock.patch.dict(os.environ, {"SKYDIVE_CAPTURE_BIN": "/opt/recorders/capture"}):
            self.assertEqual(self.mod.native_capture_binary(), Path("/opt/recorders/capture").resolve())
            self.access.return_value = False
            self.assertIsNone(self.mod.native_capture_binary())
            self.access.return_value = True
            self.refresh.assert_not_called()
        self.assertEqual(self.mod.native_capture_binary(), self.binary)
        self.access.assert_called_with(self.binary, os.X_OK)
        self.access.return_value = False
        self.assertIsNone(self.mod.native_capture_binary())
        self.access.return_value = True
        self.is_file.return_value = False
        self.assertIsNone(self.mod.native_capture_binary())
        self.is_file.return_value = True
        self.version.return_value = ("14.7", "", "")
        self.assertIsNone(self.mod.native_capture_binary())
        self.version.return_value = ("26.0", "", "")
        with mock.patch.dict(os.environ, {"SKYDIVE_RECORD_NATIVE": "0"}):
            self.assertIsNone(self.mod.native_capture_binary())
        self.assertEqual(self.mod.native_capture_binary(), self.binary)

    def test_compression_opt_out_keeps_native_audio_and_switches_to_h264(self):
        self._helper(b"READY mic=1\n")
        self._patch(Path, "stat", return_value=mock.Mock(st_size=345))
        self.rec.compression_config = self.mod.load_compression_config({"SKYDIVE_RECORD_COMPRESS": "0"})
        self.rec.start()
        self.assertEqual(self.popen.call_args.args[0], [
            str(self.binary), "--output", str(self.video), "--display", "2",
            "--codec", "h264", "--width", "0", "--fps", "30", "--audio-bitrate", "160k", "--show-clicks",
        ])
        self.assertEqual(self.rec.backend, "skydive-capture")
        meta = self.rec.metadata(*self.rec.stop())
        self.assertTrue(meta["audio_mux_ok"])
        self.assertFalse(meta["video_compressed"])
        self.assertEqual(meta["mic_lead_ms"], 0)

    def test_ready_modes_use_direct_output_and_report_actual_audio(self):
        self._patch(Path, "stat", return_value=mock.Mock(st_size=345))
        mux = self._patch(self.mod, "_run_ffmpeg_to_tmp")
        for ready, requested, mode, mic in (
            (b"READY mic=1\n", True, "native_mic+system_audio", True),
            (b"READY mic=0\n", True, "native_system_audio", False),
            (b"READY silent\n", False, "none", False),
        ):
            with self.subTest(ready=ready):
                self.popen.reset_mock()
                proc = self._helper(ready)
                rec = self.mod.MacAudioVideoRecorder(
                    self.bundle, self.video, 2, requested, requested, self.mod.CompressionConfig()
                )
                rec.start()
                self.popen.assert_called_once()
                self.assertEqual(self.popen.call_args.args[0], [
                    str(self.binary), "--output", str(self.video), "--display", "2",
                    "--width", "1440", "--fps", "12", "--quality", "45",
                    "--audio-bitrate", "64k", "--show-clicks" if requested else "--no-mic",
                ])
                self.assertIsNone(rec.mic_proc)
                self.assertTrue(rec.is_alive())
                meta = rec.metadata(*rec.stop())
                proc.send_signal.assert_called_once_with(self.mod.signal.SIGINT)
                self.assertEqual(meta["recorder_backend"], "skydive-capture")
                self.assertEqual(meta["recorder_stderr"], "frames=12")
                self.assertEqual(meta["audio_mode"], mode)
                self.assertEqual(meta["mic_requested"], requested)
                self.assertEqual(meta["with_mic"], mic)
                self.assertEqual(meta["audio_mux_ok"], mode != "none")
                self.assertTrue(meta["video_compressed"])
                self.assertEqual(meta["video_raw_bytes"], 0)
        mux.assert_not_called()

    def test_final_packets_override_ready_even_if_process_exits_during_interrupt(self):
        self._patch(Path, "stat", return_value=mock.Mock(st_size=345))
        for ready, footer, mode, mic in (
            (b"READY mic=0\n", b"mic_packets=123 system_packets=321", "native_mic+system_audio", 123),
            (b"READY mic=1\n", b"mic_packets=0 system_packets=321", "native_system_audio", 0),
            (b"READY silent\n", b"mic_packets=3 system_packets=0", "native_mic_only", 3),
            (b"READY mic=0\n", b"mic_packets=0 system_packets=0", "none", 0),
        ):
            with self.subTest(footer=footer):
                proc = self._helper(ready)
                proc.send_signal.side_effect = ProcessLookupError()
                proc.communicate.return_value = (b"", b"note\nframes=12 " + footer + b"\n")
                rec = self.mod.MacAudioVideoRecorder(
                    self.bundle, self.video, 1, True, False, self.mod.CompressionConfig()
                )
                rec.start()
                meta = rec.metadata(*rec.stop())
                self.assertEqual(meta["mic_packets"], mic)
                self.assertEqual(meta["with_mic"], mic > 0)
                self.assertEqual(meta["audio_mode"], mode)
                self.assertEqual(meta["audio_mux_ok"], mode != "none")

    def test_partial_ready_timeout_reaps_before_fallback(self):
        proc = self._helper(b"READY mic=1", eof=False)
        self._patch(self.mod, "NATIVE_START_TIMEOUT", 0.02)
        events = []
        proc.send_signal.side_effect = lambda sig: events.append(sig)
        proc.terminate.side_effect = lambda: events.append("terminate")
        proc.kill.side_effect = lambda: events.append("kill")
        timeout = subprocess.TimeoutExpired("helper", 2)
        proc.communicate.side_effect = [timeout, timeout, (b"", b"killed")]
        def unlink(**kwargs):
            self.assertEqual(proc.communicate.call_count, 3)
            events.append("unlink")
        self._patch(Path, "unlink", side_effect=unlink)
        self.popen.side_effect = lambda cmd, **kwargs: events.append(cmd[0]) or proc
        self.rec.ffmpeg_bin = "ffmpeg"
        self.rec.use_external_mic = True
        self.rec.start()
        self.assertEqual(events, [
            str(self.binary), self.mod.signal.SIGINT, "terminate", "kill", "unlink",
            "ffmpeg", "/usr/sbin/screencapture",
        ])
        self.assertEqual(self.rec.backend, "screencapture")

    def test_exit_before_ready_falls_back_but_exit_after_ready_never_rewrites(self):
        unlink = self._patch(Path, "unlink")
        self.rec.use_external_mic = False
        failed = self._helper(b"", rc=1)
        failed.poll.return_value = 1
        self.rec.start()
        self.assertEqual(self.popen.call_args.args[0][0], "/usr/sbin/screencapture")
        failed.communicate.assert_called_once()
        unlink.assert_called_once()
        self.popen.reset_mock()
        unlink.reset_mock()
        mux = self._patch(self.mod, "_run_ffmpeg_to_tmp")
        proc = self._helper(b"READY mic=1\n", rc=1)
        proc.poll.return_value = 1
        self.rec.start()
        self.assertFalse(self.rec.is_alive())
        self.assertEqual(self.rec.stop(), (1, "frames=12", False))
        self.popen.assert_called_once()
        proc.send_signal.assert_not_called()
        unlink.assert_not_called()
        mux.assert_not_called()

    def test_existing_output_is_never_touched(self):
        self.exists.return_value = True
        with self.assertRaises(FileExistsError):
            self.rec.start()
        self.popen.assert_not_called()

    def test_failed_fallback_screen_launch_also_stops_mic(self):
        self.version.return_value = ("14.7", "", "")
        self.rec.ffmpeg_bin = "ffmpeg"
        self.rec.use_external_mic = True
        mic = self._helper(b"")
        self.popen.side_effect = [mic, FileNotFoundError("screencapture")]
        with self.assertRaises(FileNotFoundError):
            self.rec.start()
        mic.send_signal.assert_called_once_with(self.mod.signal.SIGINT)
        mic.communicate.assert_called_once()


class FallbackSyncTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_auto_record_module()
        self.video, self.wav = Path("recording.mov"), Path(".mic.wav")

    def test_both_interrupts_precede_either_wait(self):
        rec = self.mod.MacAudioVideoRecorder(Path("."), self.video, 1, True, False)
        events = []
        def process(name):
            proc = mock.Mock(returncode=0)
            proc.poll.return_value = None
            proc.send_signal.side_effect = lambda sig: events.append((name, sig))
            proc.communicate.side_effect = lambda **kw: events.append((name, "wait")) or (b"", b"")
            return proc
        rec.rec_proc = process("video")
        rec.mic_proc = process("mic")
        with mock.patch.object(Path, "exists", return_value=False):
            rec.stop()
        self.assertEqual(events, [
            ("video", self.mod.signal.SIGINT), ("mic", self.mod.signal.SIGINT),
            ("video", "wait"), ("mic", "wait"),
        ])

    def mux(self, timing, compress=True):
        return self.mod.build_audio_mux_cmd(
            "ffmpeg", self.video, self.wav, Path("muxed.mov"),
            has_system_audio=timing.has_system_audio, timing=timing, compress=compress,
        )

    def probe(self, streams):
        result = {"streams": streams, "format": {"duration": "110", "start_time": "2"}}
        with mock.patch.object(subprocess, "check_output", return_value=json.dumps(result)) as probe, \
             mock.patch.object(self.mod.wave, "open") as wav:
            pcm = wav.return_value.__enter__.return_value
            pcm.getframerate.return_value = 48000
            pcm.getnframes.return_value = 100 * 48000
            timing = self.mod.probe_capture_timing(self.video, self.wav, "ffprobe")
        self.assertNotIn("-select_streams", probe.call_args.args[0])
        return timing

    def test_system_duration_and_late_first_pts_are_independent_of_video_length(self):
        timing = self.probe([
            {"codec_type": "audio", "start_time": "2.250", "duration": "99"},
            {"codec_type": "video", "start_time": "2", "duration": "105"},
        ])
        self.assertAlmostEqual(timing.drift_ratio, 100 / 99)
        self.assertEqual(timing.mic_lead_ms, 750)
        for compress in (False, True):
            cmd = self.mux(timing, compress)
            graph = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("adelay=250", graph.split(";")[0])
            self.assertIn("atrim=start=0.750,asetpts=PTS-STARTPTS", graph.split(";")[1])
            self.assertIn("duration=longest", graph)
            self.assertIn("alimiter=limit=0.95:latency=1", graph)
            self.assertIn("apad", graph)
            self.assertEqual(float(cmd[cmd.index("-t") + 1]), 105)
            self.assertNotIn("-shortest", cmd)

    def test_system_starts_before_video_and_unknown_audio_duration_uses_video(self):
        timing = self.probe([
            {"codec_type": "video", "start_time": "2.125", "duration": "100.250"},
            {"codec_type": "audio", "start_time": "2", "duration": "N/A"},
        ])
        self.assertEqual(timing.sys_a_dur, 0)
        self.assertEqual(timing.mic_lead_ms, -250)
        cmd = self.mux(timing, False)
        self.assertEqual(float(cmd[cmd.index("-itsoffset") + 1]), -0.125)
        self.assertLess(cmd.index("-itsoffset"), cmd.index("-i"))
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("atrim=start=0.125", graph.split(";")[0])
        self.assertIn("adelay=250", graph.split(";")[1])

    def test_mic_only_signed_offsets_and_drift_fuse(self):
        for ref, duration, expected in (
            (10, 11, "atrim=start=1.000"), (10, 9, "adelay=1000"),
            (10, 10.05, None), (10, 9.95, None), (10, 0, None),
            (10, 13, "atrim=start=3.000"), (10, 7, "adelay=3000"),
            (10, 13.001, None), (10, 6.999, None), (300, 303.001, None),
            (0.249, 1.249, None), (0.250, 1.250, "atrim=start=1.000"),
            (119.999, 121.999, "atrim=start=2.000"), (120, 122, None),
            (120, 121.8, "atrim=start=1.800"), (120, 118.2, "adelay=1800"),
            (120, 121.801, None), (120, 118.199, None),
        ):
            with self.subTest(ref=ref, duration=duration):
                timing = self.mod.CaptureTiming(video_dur=ref, mic_dur=duration)
                cmd = self.mux(timing)
                graph = cmd[cmd.index("-af") + 1]
                if expected:
                    self.assertIn(expected, graph)
                else:
                    self.assertNotIn("atrim", graph)
                    self.assertNotIn("adelay", graph)
                self.assertIn("apad", graph)
                self.assertNotIn("-shortest", cmd)
                self.assertEqual(float(cmd[cmd.index("-t") + 1]), ref)

    def test_system_reference_controls_ratio_gate_and_shift_includes_first_pts(self):
        timing = self.mod.CaptureTiming(
            True, video_dur=125, sys_a_dur=119, mic_dur=121, sys_offset=0.25,
        )
        self.assertEqual(timing.mic_lead_ms, 1750)
        long_clip = timing._replace(video_dur=119, sys_a_dur=120, mic_dur=122)
        self.assertEqual(long_clip.mic_sync, (0, "abnormal_drift"))
        graph = self.mux(long_clip)
        system, mic, _ = graph[graph.index("-filter_complex") + 1].split(";")
        self.assertIn("adelay=250", system)
        self.assertNotIn("atrim", mic)
        self.assertNotIn("adelay", mic)

    def test_early_exit_skips_mic_shift_but_keeps_system_pts(self):
        timing = self.mod.CaptureTiming(True, video_dur=10, sys_a_dur=10, mic_dur=11, sys_offset=0.25)
        self.assertEqual(timing.mic_lead_ms, 750)
        for early in ("video", "mic", "signal_race"):
            with self.subTest(early=early), tempfile.TemporaryDirectory() as td:
                bundle = Path(td)
                rec = self.mod.MacAudioVideoRecorder(
                    bundle, bundle / "recording.mov", 1, True, False, self.mod.CompressionConfig(False)
                )
                rec.ffmpeg_bin = "ffmpeg"
                rec.use_external_mic = True
                rec.video_path.write_bytes(b"raw")
                rec.mic_wav_path.write_bytes(b"x" * 2048)
                rec.rec_proc, rec.mic_proc = mock.Mock(), mock.Mock()
                for name, proc in (("video", rec.rec_proc), ("mic", rec.mic_proc)):
                    proc.poll.return_value = 1 if name == early else None
                    proc.communicate.return_value = (b"", b"")
                if early == "signal_race":
                    rec.mic_proc.send_signal.side_effect = ProcessLookupError()

                def fake_mux(cmd, out, **kwargs):
                    out.write_bytes(b"muxed")
                    return True, ""

                with mock.patch.object(self.mod, "probe_capture_timing", return_value=timing), \
                     mock.patch.object(self.mod, "_run_ffmpeg_to_tmp", side_effect=fake_mux) as mux:
                    meta = rec.metadata(*rec.stop())
                self.assertTrue(meta["audio_mux_ok"])
                self.assertEqual(meta["mic_lead_ms"], 0)
                cmd = mux.call_args.args[0]
                system, mic, _ = cmd[cmd.index("-filter_complex") + 1].split(";")
                self.assertIn("adelay=250", system)
                self.assertNotIn("atrim", mic)
                self.assertNotIn("adelay", mic)
                rec.rec_proc.communicate.assert_called_once()
                rec.mic_proc.communicate.assert_called_once()

    def test_real_ffmpeg_short_mic_does_not_truncate_video(self):
        ffmpeg = self.mod.find_media_tool("ffmpeg")
        ffprobe = self.mod.find_media_tool("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe not installed")
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, True, False, self.mod.CompressionConfig(enabled=False)
            )
            # Synthetic files only. Exercise the actual copy mux without requiring VideoToolbox.
            subprocess.run([
                ffmpeg, "-nostdin", "-v", "error",
                "-f", "lavfi", "-i", "color=size=160x90:rate=12:duration=10",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-map", "0:v", "-c:v", "mpeg4", str(video),
                "-map", "1:a", "-c:a", "pcm_s16le", str(rec.mic_wav_path),
            ], check=True, timeout=30)
            meta = rec.metadata(*rec.stop())
            self.assertTrue(meta["audio_mux_ok"])
            self.assertEqual(meta["mic_lead_ms"], 0)
            self.assertTrue(rec.mic_wav_path.exists())  # >3s mismatch: retain for diagnosis.
            raw = subprocess.check_output([
                ffprobe, "-v", "error", "-show_entries", "stream=codec_type,duration",
                "-of", "json", str(video),
            ], text=True, timeout=10)
            durations = {s["codec_type"]: float(s["duration"]) for s in json.loads(raw)["streams"]}
            self.assertAlmostEqual(durations["video"], 10, delta=0.1)
            self.assertAlmostEqual(durations["audio"], durations["video"], delta=0.1)

    def test_missing_or_failed_probe_never_pads_forever_or_truncates(self):
        with mock.patch.object(subprocess, "check_output", side_effect=OSError("no probe")) as probe:
            missing = self.mod.probe_capture_timing(self.video, self.wav, None)
            probe.assert_not_called()
            failed = self.mod.probe_capture_timing(self.video, self.wav, "ffprobe")
        for timing in (missing, failed):
            self.assertIsNone(timing.drift_ratio)
            cmd = self.mux(timing)
            self.assertNotIn("-shortest", cmd)
            self.assertNotIn("-t", cmd)
            self.assertNotIn("apad", " ".join(cmd))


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

            timing = mod.CaptureTiming(True, video_dur=10, sys_a_dur=10, mic_dur=11)
            with mock.patch.object(mod, "probe_capture_timing", return_value=timing), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertTrue(rec.video_compressed)
            self.assertEqual(rec.raw_video_bytes, 9000)
            self.assertEqual(rec.metadata(_rc, _err, mux_ok)["mic_lead_ms"], 1000)
            self.assertEqual(len(calls), 1)
            self.assertIn("hevc_videotoolbox", calls[0])
            self.assertEqual(calls[0][calls[0].index("-fps_mode") + 1], "cfr")
            self.assertIn("atrim=start=1.000", calls[0][calls[0].index("-filter_complex") + 1])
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

            timing = mod.CaptureTiming(True, video_dur=105, sys_a_dur=100, mic_dur=99.75)
            with mock.patch.object(mod, "probe_capture_timing", return_value=timing) as probe, \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertFalse(rec.video_compressed)
            self.assertEqual(len(calls), 2)
            self.assertIn("hevc_videotoolbox", calls[0])
            self.assertIn("copy", calls[1])
            self.assertNotIn("-fps_mode", calls[1])
            self.assertEqual(rec.metadata(_rc, _err, mux_ok)["mic_lead_ms"], -250)
            probe.assert_called_once_with(video, mic, rec.ffprobe_bin)
            for cmd in calls:
                self.assertIn("adelay=250", cmd[cmd.index("-filter_complex") + 1])
                self.assertEqual(float(cmd[cmd.index("-t") + 1]), 105)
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

            # Only the ratio guard trips: the raw lead is still within three seconds.
            timing = mod.CaptureTiming(video_dur=150, mic_dur=147.2)
            with mock.patch.object(mod, "probe_capture_timing", return_value=timing), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                _rc, _err, mux_ok = rec.stop()

            self.assertTrue(mux_ok)
            self.assertFalse(rec.video_compressed)
            self.assertEqual(len(calls), 2)
            for cmd in calls:
                self.assertIn("apad", cmd[cmd.index("-af") + 1])
                self.assertNotIn("adelay", cmd[cmd.index("-af") + 1])
                self.assertEqual(float(cmd[cmd.index("-t") + 1]), 150)
            self.assertEqual(rec.metadata(_rc, _err, mux_ok)["mic_lead_ms"], 0)
            self.assertEqual(mic.read_bytes(), b"WAV-DATA" * 300)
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
                self.assertEqual(cmd[cmd.index("-fps_mode") + 1], "cfr")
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
