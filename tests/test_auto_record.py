import fcntl
import importlib.machinery
import importlib.util
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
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


class SigningIdentityTests(unittest.TestCase):
    def test_parse_identities_deduplicates_and_ignores_invalid_entries(self):
        mod = load_auto_record_module()
        raw = "\n".join([
            '  1) 0fba1a681741d28abf6ac4cbfb563366f4dfc574 "Apple Development: Foo (TEAM1)"',
            '  2) 0FBA1A681741D28ABF6AC4CBFB563366F4DFC574 "Apple Development: Foo (TEAM1)"',
            '  3) ACA065011D6E772823275FEFC6A0B5D06B800D07 "Apple Development: Bar (TEAM2)"',
            '  4) 1111111111111111111111111111111111111111 "Apple Development: Expired" (CSSMERR_TP_CERT_EXPIRED)',
            "     3 valid identities found",
        ])
        self.assertEqual(
            mod.parse_codesigning_identities(raw),
            [
                ("0FBA1A681741D28ABF6AC4CBFB563366F4DFC574", "Apple Development: Foo (TEAM1)"),
                ("ACA065011D6E772823275FEFC6A0B5D06B800D07", "Apple Development: Bar (TEAM2)"),
            ],
        )

    def test_select_signing_identity_disambiguates_duplicates_and_respects_overrides(self):
        mod = load_auto_record_module()
        sha_a = "A" * 40
        sha_b = "B" * 40
        sha_c = "C" * 40
        duplicates = [
            (sha_b, "Apple Development: Same User (TEAM1)"),
            (sha_a, "Apple Development: Same User (TEAM1)"),
            (sha_c, "Apple Development: Zeta User (TEAM2)"),
        ]

        # Duplicate identical CNs resolve deterministically to a 40-char SHA-1 (no `ambiguous` failure).
        picked = mod.select_signing_identity({}, identities=duplicates)
        self.assertEqual(picked.identity, sha_a)
        self.assertFalse(picked.adhoc)

        # Preserve existing bundle's valid signing authority across rebuilds,
        # prioritizing an already-installed app ahead of local build bundles.
        with mock.patch.object(
            mod,
            "inspect_bundle_signature",
            side_effect=[
                mod.BundleSignature(adhoc=False, authority="Apple Development: Zeta User (TEAM2)"),
            ],
        ):
            kept = mod.select_signing_identity(
                {},
                existing_apps=(Path("/tmp/installed.app"), Path("/tmp/build.app")),
                identities=duplicates,
            )
        self.assertEqual(kept.identity, sha_c)
        self.assertEqual(kept.cn, "Apple Development: Zeta User (TEAM2)")

        # SKYDIVE_SIGN_IDENTITY overrides: CN -> SHA-1, substring -> SHA-1, raw SHA-1, explicit `-`, custom.
        by_cn = mod.select_signing_identity(
            {"SKYDIVE_SIGN_IDENTITY": "Apple Development: Same User (TEAM1)"}, identities=duplicates
        )
        self.assertEqual(by_cn.identity, sha_a)
        by_sub = mod.select_signing_identity(
            {"SKYDIVE_SIGN_IDENTITY": "Zeta"}, identities=duplicates
        )
        self.assertEqual(by_sub.identity, sha_c)
        by_sha = mod.select_signing_identity(
            {"SKYDIVE_SIGN_IDENTITY": sha_b.lower()}, identities=duplicates
        )
        self.assertEqual(by_sha.identity, sha_b)
        explicit_adhoc = mod.select_signing_identity({"SKYDIVE_SIGN_IDENTITY": "-"}, identities=duplicates)
        self.assertEqual(explicit_adhoc.identity, "-")
        self.assertTrue(explicit_adhoc.adhoc)
        custom = mod.select_signing_identity({"SKYDIVE_SIGN_IDENTITY": "Custom Keychain Cert"}, identities=duplicates)
        self.assertEqual(custom.identity, "Custom Keychain Cert")
        self.assertFalse(custom.adhoc)

        # Secondary fallback to Developer ID Application when no Apple Development cert exists.
        dev_id = mod.select_signing_identity(
            {}, identities=[(sha_b, "Developer ID Application: Org (TEAM9)")]
        )
        self.assertEqual(dev_id.identity, sha_b)
        self.assertFalse(dev_id.adhoc)

        # Fall back to adhoc `-` only when no valid local cert exists or in CI.
        none_avail = mod.select_signing_identity({}, identities=[])
        self.assertEqual(none_avail.identity, "-")
        self.assertTrue(none_avail.adhoc)
        ci_env = mod.select_signing_identity({"CI": "true"}, identities=duplicates)
        self.assertEqual(ci_env.identity, "-")
        self.assertTrue(ci_env.adhoc)

    def test_inspect_bundle_signature_extracts_leaf_sha1_and_detects_same_cn_renewal(self):
        mod = load_auto_record_module()
        import hashlib

        leaf_der = b"synthetic-leaf-certificate-der-bytes"
        expected_sha = hashlib.sha1(leaf_der).hexdigest().upper()
        other_sha = "F" * 40
        cn = "Apple Development: Renewed User (TEAM1)"

        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "SkydiveCapture.app"
            (app / "Contents" / "_CodeSignature").mkdir(parents=True)

            def fake_codesign(cmd, **kwargs):
                prefix_arg = next(a for a in cmd if a.startswith("--extract-certificates="))
                prefix = prefix_arg.split("=", 1)[1]
                Path(f"{prefix}0").write_bytes(leaf_der)
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr=f"Authority={cn}\nTeamIdentifier=TEAM1\n"
                )

            with mock.patch.object(mod, "find_media_tool", return_value="/usr/bin/codesign"), \
                 mock.patch.object(subprocess, "run", side_effect=fake_codesign):
                sig = mod.inspect_bundle_signature(app)

        self.assertEqual(sig, mod.BundleSignature(adhoc=False, authority=cn, sha1=expected_sha))
        # Exact SHA-1 matches; same CN with a different SHA-1 (renewed cert / explicit SHA-1) does NOT match.
        self.assertTrue(mod._signature_matches(sig, mod.SigningIdentity(expected_sha, cn, False, cn)))
        self.assertFalse(mod._signature_matches(sig, mod.SigningIdentity(other_sha, cn, False, cn)))
        self.assertFalse(mod._signature_matches(sig, mod.SigningIdentity("-", "adhoc", True)))


class NativeBuildTests(unittest.TestCase):
    @staticmethod
    def _write_plist(path: Path, bundle_id: str = "com.skydive.observe.capture", **extra) -> None:
        data = {
            "CFBundleIdentifier": bundle_id,
            "CFBundleExecutable": "skydive-capture",
            "CFBundlePackageType": "APPL",
            "LSUIElement": True,
            **extra,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            plistlib.dump(data, f)

    def test_repo_info_plist_uses_lsuielement_and_expected_metadata(self):
        plist_path = Path(__file__).resolve().parents[1] / "macos" / "skydive-capture" / "Info.plist"
        with open(plist_path, "rb") as f:
            info = plistlib.load(f)
        self.assertEqual(info["CFBundleIdentifier"], "com.skydive.observe.capture")
        self.assertEqual(info["CFBundleExecutable"], "skydive-capture")
        self.assertEqual(info["CFBundlePackageType"], "APPL")
        self.assertTrue(info.get("LSUIElement"))
        self.assertNotIn("LSBackgroundOnly", info)
        self.assertTrue(info.get("NSMicrophoneUsageDescription"))
        self.assertTrue(info.get("NSScreenCaptureUsageDescription"))

    def test_refresh_builds_signs_verifies_and_publishes_app_bundle_and_compat_symlink(self):
        mod = load_auto_record_module()
        sha1 = "A" * 40
        cn = "Apple Development: Test (TEAM1)"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_bundle = root / ".build" / "SkydiveCapture.app"
            compat_link = root / ".build" / "skydive-capture"
            # Pre-populate a legacy bare binary to confirm atomic symlink replacement.
            compat_link.parent.mkdir(parents=True, exist_ok=True)
            compat_link.write_bytes(b"legacy-bare-binary")
            for name in ("Recorder.swift", "Movie.swift"):
                (root / name).write_text("fixture")
            self._write_plist(root / "Info.plist")

            compile_count = 0
            sign_calls: list[list[str]] = []
            verify_calls: list[list[str]] = []
            signed_state = {"adhoc": False, "authority": cn, "sha1": sha1}

            def fake_run(cmd, **kwargs):
                nonlocal compile_count
                tool = Path(cmd[0]).name
                if tool == "swiftc":
                    compile_count += 1
                    self.assertIn("-parse-as-library", cmd)
                    self.assertIn("-warnings-as-errors", cmd)
                    self.assertIn("__info_plist", cmd)
                    self.assertIn(str(root / "Movie.swift"), cmd)
                    self.assertIn(str(root / "Recorder.swift"), cmd)
                    target = Path(cmd[cmd.index("-o") + 1])
                    self.assertEqual(target.name, "skydive-capture")
                    self.assertEqual(target.parent.name, "MacOS")
                    self.assertNotEqual(target.parents[2], app_bundle)
                    self.assertEqual(target.parents[3].parent, app_bundle.parent)
                    target.write_bytes(f"helper-{compile_count}".encode())
                    target.chmod(0o755)
                    return subprocess.CompletedProcess(cmd, 0, stderr="")
                if tool == "codesign" and "--sign" in cmd:
                    sign_calls.append(cmd)
                    self.assertIn("--force", cmd)
                    self.assertIn("--deep", cmd)
                    staged = Path(cmd[-1])
                    sig_dir = staged / "Contents" / "_CodeSignature"
                    sig_dir.mkdir(parents=True, exist_ok=True)
                    (sig_dir / "CodeResources").write_text("signed")
                    return subprocess.CompletedProcess(cmd, 0, stderr="")
                if tool == "codesign" and "--verify" in cmd:
                    verify_calls.append(cmd)
                    self.assertIn("--deep", cmd)
                    self.assertIn("--strict", cmd)
                    return subprocess.CompletedProcess(cmd, 0, stderr="")
                raise AssertionError(f"Unexpected command: {cmd}")

            def fake_tool(name):
                return f"/usr/bin/{name}" if name in ("swiftc", "codesign") else None

            fake_sig = mod.SigningIdentity(sha1, f"{cn} ({sha1[:8]})", False, cn)
            with mock.patch.object(mod, "find_media_tool", side_effect=fake_tool), \
                 mock.patch.object(mod, "select_signing_identity", return_value=fake_sig) as sel_mock, \
                 mock.patch.object(
                     mod,
                     "inspect_bundle_signature",
                     side_effect=lambda _p: mod.BundleSignature(
                         adhoc=signed_state["adhoc"],
                         authority=signed_state["authority"],
                         sha1=signed_state["sha1"],
                     ),
                 ), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run) as run:
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(compile_count, 1)
                self.assertEqual(len(sign_calls), 1)
                self.assertEqual(len(verify_calls), 1)
                exe = app_bundle / "Contents" / "MacOS" / "skydive-capture"
                self.assertEqual(exe.read_bytes(), b"helper-1")
                self.assertTrue((app_bundle / "Contents" / "Info.plist").is_file())
                self.assertTrue(compat_link.is_symlink())
                self.assertEqual(os.readlink(compat_link), "SkydiveCapture.app/Contents/MacOS/skydive-capture")
                self.assertEqual(compat_link.read_bytes(), b"helper-1")

                # Rebuilds when either a Swift source or Info.plist becomes newer.
                for expected_compile, name in enumerate(("Movie.swift", "Info.plist"), 2):
                    os.utime(exe, (1, 1))
                    os.utime(app_bundle / "Contents" / "Info.plist", (1, 1))
                    for fixture in root.glob("*.*"):
                        if fixture.is_file():
                            os.utime(fixture, (0, 0))
                    os.utime(root / name, (2, 2))
                    mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                    self.assertEqual(compile_count, expected_compile)
                    self.assertEqual(exe.read_bytes(), f"helper-{expected_compile}".encode())

                # Signing identity change invalidates cache even when mtimes are up to date (P2-1).
                signed_state["adhoc"] = True
                signed_state["authority"] = None
                signed_state["sha1"] = None
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(compile_count, 4)
                signed_state["adhoc"] = False
                signed_state["authority"] = cn
                signed_state["sha1"] = sha1

                # Same CN with a DIFFERENT leaf SHA-1 (renewed/duplicate cert or explicit SHA-1)
                # must invalidate cache and re-sign!
                renewed_sha = "C" * 40
                sel_mock.return_value = mod.SigningIdentity(renewed_sha, f"{cn} ({renewed_sha[:8]})", False, cn)
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(compile_count, 5)
                self.assertEqual(sign_calls[-1][sign_calls[-1].index("--sign") + 1], renewed_sha)
                signed_state["sha1"] = renewed_sha

                # Switching to another signing authority also invalidates cache.
                new_cn = "Apple Development: Other (TEAM2)"
                new_sha = "B" * 40
                sel_mock.return_value = mod.SigningIdentity(new_sha, new_cn, False, new_cn)
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(compile_count, 6)
                signed_state["authority"] = new_cn
                signed_state["sha1"] = new_sha

                # Failed codesign verify preserves the last good bundle and cleans temp dirs.
                os.utime(exe, (1, 1))
                def fail_verify(cmd, **kwargs):
                    if "--verify" in cmd:
                        return subprocess.CompletedProcess(cmd, 1, stderr="invalid signature")
                    return fake_run(cmd, **kwargs)

                run.side_effect = fail_verify
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(exe.read_bytes(), b"helper-6")
                self.assertEqual(sorted(p.name for p in app_bundle.parent.iterdir()), ["SkydiveCapture.app", "skydive-capture"])

                # Compiler timeout also preserves the last good bundle and leaves no temp clutter.
                run.side_effect = subprocess.TimeoutExpired("swiftc", 60)
                mod._refresh_native_capture(root, app_bundle, compat_link=compat_link)
                self.assertEqual(exe.read_bytes(), b"helper-6")
                self.assertEqual(sorted(p.name for p in app_bundle.parent.iterdir()), ["SkydiveCapture.app", "skydive-capture"])

    def test_install_native_capture_app_atomically_replaces_existing_bundle(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src" / "SkydiveCapture.app"
            dest = root / "Applications" / "SkydiveCapture.app"
            (src / "Contents" / "MacOS").mkdir(parents=True)
            self._write_plist(src / "Contents" / "Info.plist", CFBundleVersion="2")
            (src / "Contents" / "MacOS" / "skydive-capture").write_bytes(b"v2-bin")
            (src / "Contents" / "MacOS" / "skydive-capture").chmod(0o755)

            (dest / "Contents" / "MacOS").mkdir(parents=True)
            self._write_plist(dest / "Contents" / "Info.plist", CFBundleVersion="1")
            (dest / "Contents" / "MacOS" / "skydive-capture").write_bytes(b"v1-bin")

            def verify_ok(cmd, **kwargs):
                self.assertEqual(cmd[:4], ["/usr/bin/codesign", "--verify", "--deep", "--strict"])
                return subprocess.CompletedProcess(cmd, 0, stderr="")

            with mock.patch.object(mod, "find_media_tool", return_value="/usr/bin/codesign"), \
                 mock.patch.object(subprocess, "run", side_effect=verify_ok) as run_mock, \
                 mock.patch.object(mod, "_register_app_bundle") as reg_mock:
                installed = mod.install_native_capture_app(src, dest)

            self.assertEqual(installed, dest)
            run_mock.assert_called_once()
            reg_mock.assert_called_once_with(dest)
            with open(dest / "Contents" / "Info.plist", "rb") as f:
                self.assertEqual(plistlib.load(f)["CFBundleVersion"], "2")
            self.assertEqual((dest / "Contents" / "MacOS" / "skydive-capture").read_bytes(), b"v2-bin")
            self.assertEqual([p.name for p in dest.parent.iterdir()], ["SkydiveCapture.app"])

    def test_app_target_validation_refuses_unrelated_apps_symlinks_and_non_app_dirs(self):
        mod = load_auto_record_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src" / "SkydiveCapture.app"
            (src / "Contents" / "MacOS").mkdir(parents=True)
            self._write_plist(src / "Contents" / "Info.plist")
            (src / "Contents" / "MacOS" / "skydive-capture").write_bytes(b"v2-bin")
            (src / "Contents" / "MacOS" / "skydive-capture").chmod(0o755)

            # 1. Unrelated .app with different CFBundleIdentifier must be rejected and untouched.
            other_app = root / "Applications" / "OtherApp.app"
            (other_app / "Contents" / "MacOS").mkdir(parents=True)
            self._write_plist(other_app / "Contents" / "Info.plist", bundle_id="com.example.other")
            sentinel = other_app / "Contents" / "MacOS" / "keep-me"
            sentinel.write_bytes(b"precious")
            with self.assertRaisesRegex(RuntimeError, "CFBundleIdentifier"):
                mod.install_native_capture_app(src, other_app)
            self.assertEqual(sentinel.read_bytes(), b"precious")

            # 2. Existing .app missing Contents/Info.plist or with corrupt plist is rejected.
            empty_app = root / "Applications" / "Empty.app"
            empty_app.mkdir(parents=True)
            (empty_app / "marker").write_text("keep")
            with self.assertRaisesRegex(RuntimeError, "Info.plist"):
                mod.install_native_capture_app(src, empty_app)
            self.assertTrue((empty_app / "marker").is_file())

            corrupt_app = root / "Applications" / "Corrupt.app"
            (corrupt_app / "Contents").mkdir(parents=True)
            (corrupt_app / "Contents" / "Info.plist").write_text("not-valid-plist")
            with self.assertRaisesRegex(RuntimeError, "unreadable Info.plist"):
                mod.install_native_capture_app(src, corrupt_app)
            self.assertEqual((corrupt_app / "Contents" / "Info.plist").read_text(), "not-valid-plist")

            # 3. Symlink target is rejected without touching symlink or target.
            link_app = root / "Applications" / "Linked.app"
            os.symlink(other_app, link_app)
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                mod.install_native_capture_app(src, link_app)
            self.assertTrue(link_app.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"precious")

            # 4. Non-.app directory and filesystem root are rejected for both build and install.
            plain_dir = root / "Applications" / "NotAnApp"
            plain_dir.mkdir(parents=True)
            (plain_dir / "note.txt").write_text("keep")
            for bad_target in (plain_dir, Path("/"), root / ".app"):
                with self.subTest(bad_target=bad_target):
                    with self.assertRaises(RuntimeError):
                        mod.install_native_capture_app(src, bad_target)
                    with self.assertRaises(RuntimeError):
                        mod.build_native_capture_app(root, bad_target)
            self.assertEqual((plain_dir / "note.txt").read_text(), "keep")


class NativeCaptureTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_auto_record_module()
        self.bundle = Path("test-bundle")
        self.video = self.bundle / "recording.mov"
        repo = Path(self.mod.__file__).resolve().parents[1]
        self.app_bundle = repo / ".build" / "SkydiveCapture.app"
        self.binary = repo / ".build" / "skydive-capture"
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
        self.bundles_match = self._patch(self.mod, "_bundles_match", return_value=False)
        env = mock.patch.dict(
            os.environ,
            {
                "SKYDIVE_RECORD_NATIVE": "",
                "SKYDIVE_CAPTURE_BIN": "",
                "SKYDIVE_CAPTURE_DIRECT": "1",
            },
        )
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
        # Explicit bare executable bypasses refresh and forces direct Popen (app_bundle=None).
        with mock.patch.dict(os.environ, {"SKYDIVE_CAPTURE_BIN": "/opt/recorders/capture", "SKYDIVE_CAPTURE_DIRECT": ""}):
            target = self.mod.resolve_native_capture()
            self.assertEqual(target, self.mod.NativeCaptureTarget(Path("/opt/recorders/capture").resolve(), None))
            self.assertEqual(self.mod.native_capture_binary(), Path("/opt/recorders/capture").resolve())
            self.access.return_value = False
            self.assertIsNone(self.mod.native_capture_binary())
            self.access.return_value = True
            self.refresh.assert_not_called()

        # Explicit .app bundle uses LaunchServices unless SKYDIVE_CAPTURE_DIRECT=1.
        with tempfile.TemporaryDirectory() as td:
            custom_app = Path(td) / "CustomCapture.app"
            os.makedirs(custom_app / "Contents" / "MacOS", exist_ok=True)
            with open(custom_app / "Contents" / "Info.plist", "wb") as f:
                plistlib.dump({"CFBundleExecutable": "custom-exec"}, f)
            custom_exe = custom_app / "Contents" / "MacOS" / "custom-exec"
            custom_exe.write_bytes(b"bin")
            custom_exe.chmod(0o755)
            with mock.patch.dict(os.environ, {"SKYDIVE_CAPTURE_BIN": str(custom_app), "SKYDIVE_CAPTURE_DIRECT": ""}):
                resolved = self.mod.resolve_native_capture()
                self.assertEqual(resolved, self.mod.NativeCaptureTarget(custom_exe.resolve(), custom_app.resolve()))
            with mock.patch.dict(os.environ, {"SKYDIVE_CAPTURE_BIN": str(custom_app), "SKYDIVE_CAPTURE_DIRECT": "1"}):
                resolved_direct = self.mod.resolve_native_capture()
                self.assertEqual(resolved_direct, self.mod.NativeCaptureTarget(custom_exe.resolve(), None))

        # Default resolves .build/SkydiveCapture.app (or installed ~/Applications/SkydiveCapture.app when bytes match).
        with mock.patch.dict(os.environ, {"SKYDIVE_CAPTURE_DIRECT": ""}):
            self.bundles_match.return_value = False
            self.assertEqual(
                self.mod.resolve_native_capture(),
                self.mod.NativeCaptureTarget(self.binary, self.app_bundle),
            )
            self.bundles_match.return_value = True
            self.assertEqual(
                self.mod.resolve_native_capture(),
                self.mod.NativeCaptureTarget(self.binary, self.mod.DEFAULT_INSTALL_APP),
            )
            self.bundles_match.return_value = False

        # Direct-mode opt-in keeps executable while clearing app_bundle.
        self.assertEqual(
            self.mod.resolve_native_capture(),
            self.mod.NativeCaptureTarget(self.binary, None),
        )
        self.assertEqual(self.mod.native_capture_binary(), self.binary)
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
        self.assertEqual(self.rec.launch_mode, "direct")
        meta = self.rec.metadata(*self.rec.stop())
        self.assertEqual(meta["recorder_launch_mode"], "direct")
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
                self.assertEqual(meta["recorder_launch_mode"], "direct")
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

    def test_direct_unreaped_sigkill_preserves_video_and_refuses_fallback(self):
        proc = self._helper(b"READY mic=1", eof=False)
        proc.returncode = None
        proc.poll.return_value = None
        self._patch(self.mod, "NATIVE_START_TIMEOUT", 0.02)
        timeout = subprocess.TimeoutExpired("helper", 2)
        proc.communicate.side_effect = [timeout, timeout, timeout]
        unlink = self._patch(Path, "unlink")
        self.rec.use_external_mic = False
        with self.assertRaisesRegex(RuntimeError, "failed to exit after SIGKILL"):
            self.rec.start()
        proc.kill.assert_called_once()
        unlink.assert_not_called()
        # Only the native helper was spawned; screencapture fallback must never start.
        self.popen.assert_called_once()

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


class LaunchServicesCaptureTests(unittest.TestCase):
    _FAKE_APP_SCRIPT = """
import fcntl, os, signal, sys, time
from pathlib import Path

mode = sys.argv[1]
status_dir = Path(sys.argv[2])
out_path = Path(sys.argv[3])
stderr_path = Path(sys.argv[4])

lock_fd = os.open(str(status_dir / "alive.lock"), os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(lock_fd, fcntl.LOCK_EX)
(status_dir / "pid").write_text(f"{os.getpid()}\\n", encoding="utf-8")

def write_stderr(msg):
    with open(stderr_path, "ab") as f:
        f.write((msg + "\\n").encode("utf-8"))

if mode == "fail_before_ready":
    out_path.write_bytes(b"partial")
    write_stderr("Capture startup: TCC denied")
    (status_dir / "exit_code").write_text("1\\n", encoding="utf-8")
    sys.exit(1)

if mode == "exit_after_ready":
    out_path.write_bytes(b"partial-after-ready")
    (status_dir / "ready").write_text("READY mic=1\\n", encoding="utf-8")
    write_stderr("Capture failed; preserving written fragments")
    (status_dir / "exit_code").write_text("1\\n", encoding="utf-8")
    sys.exit(1)

if mode == "stall_before_ready":
    out_path.write_bytes(b"stuck-partial")
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    write_stderr("stalled before ready")
    while True:
        time.sleep(0.5)

if mode == "late_ready_on_sigint":
    out_path.write_bytes(b"READY-JUST-IN-TIME-MOV")
    def on_late_sigint(_sig, _frame):
        (status_dir / "ready").write_text("READY mic=1\\n", encoding="utf-8")
        write_stderr("frames=8 mic_packets=5 system_packets=6")
        (status_dir / "exit_code").write_text("0\\n", encoding="utf-8")
        sys.exit(0)
    signal.signal(signal.SIGINT, on_late_sigint)
    while True:
        time.sleep(0.05)

if mode == "wait_for_cancel_or_sigint":
    # Simulates a helper still running when `/usr/bin/open` timed out or returned non-zero.
    out_path.write_bytes(b"orphan-candidate")
    def on_sig(_sig, _frame):
        write_stderr("reaped after open failure")
        (status_dir / "exit_code").write_text("1\\n", encoding="utf-8")
        sys.exit(1)
    signal.signal(signal.SIGINT, on_sig)
    while not (status_dir / "cancel").exists() and (status_dir / "armed").exists():
        time.sleep(0.02)
    write_stderr("cancelled via sentinel")
    (status_dir / "exit_code").write_text("1\\n", encoding="utf-8")
    sys.exit(1)

out_path.write_bytes(b"FAKE-HEVC-MOV")
def on_sigint(_sig, _frame):
    write_stderr("frames=36 mic_packets=44 system_packets=55")
    (status_dir / "exit_code").write_text("0\\n", encoding="utf-8")
    sys.exit(0)

signal.signal(signal.SIGINT, on_sigint)
(status_dir / "ready").write_text("READY mic=1\\n", encoding="utf-8")
while True:
    time.sleep(0.1)
"""

    def setUp(self):
        self.mod = load_auto_record_module()
        self.children: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._reap_children)

    def _reap_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=2)
            except Exception:
                pass

    def _spawn_via_open(self, mode: str):
        real_popen = subprocess.Popen
        seen_cmds: list[list[str]] = []
        seen_status_dirs: list[Path] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            self.assertEqual(cmd[:3], ["/usr/bin/open", "-n", "-g"])
            status_dir = Path(cmd[cmd.index("--status-dir") + 1])
            stderr_path = Path(cmd[cmd.index("--stderr") + 1])
            out_path = Path(cmd[cmd.index("--output") + 1])
            seen_status_dirs.append(status_dir)
            child = real_popen(
                [sys.executable, "-c", self._FAKE_APP_SCRIPT, mode, str(status_dir), str(out_path), str(stderr_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.children.append(child)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        return fake_run, seen_cmds, seen_status_dirs

    def test_build_launchservices_open_cmd(self):
        app = Path("/Users/tester/Applications/SkydiveCapture.app")
        status_dir = Path("/tmp/skydive-status")
        args = self.mod.build_native_capture_args(
            Path("/tmp/recording.mov"), 2, self.mod.CompressionConfig(),
            with_mic=True, show_clicks=True,
        )
        cmd = self.mod.build_launchservices_open_cmd(app, args, status_dir)
        self.assertEqual(cmd, [
            "/usr/bin/open", "-n", "-g",
            "--stdout", "/tmp/skydive-status/stdout.log",
            "--stderr", "/tmp/skydive-status/stderr.log",
            "-a", "/Users/tester/Applications/SkydiveCapture.app",
            "--args",
            "--status-dir", "/tmp/skydive-status",
            "--output", "/tmp/recording.mov", "--display", "2",
            "--width", "1440", "--fps", "12", "--quality", "45",
            "--audio-bitrate", "64k", "--show-clicks",
        ])

    def test_launchservices_ready_handshake_signal_stderr_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, seen_cmds, seen_dirs = self._spawn_via_open("ok")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, True, True, self.mod.CompressionConfig()
            )
            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run):
                rec.start()
                self.assertEqual(len(seen_cmds), 1)
                self.assertEqual(rec.backend, "skydive-capture")
                self.assertEqual(rec.launch_mode, "launchservices")
                self.assertEqual(rec.pid, self.children[0].pid)
                self.assertTrue(rec.is_alive())
                meta = rec.metadata(*rec.stop())

            self.assertEqual(meta["recorder_backend"], "skydive-capture")
            self.assertEqual(meta["recorder_launch_mode"], "launchservices")
            self.assertEqual(meta["recorder_rc"], 0)
            self.assertEqual(meta["audio_mode"], "native_mic+system_audio")
            self.assertEqual(meta["mic_packets"], 44)
            self.assertEqual(meta["system_packets"], 55)
            self.assertTrue(meta["audio_mux_ok"])
            self.assertTrue(meta["video_compressed"])
            self.assertFalse(seen_dirs[0].exists())
            self.assertEqual([p.name for p in bundle.iterdir()], ["recording.mov"])

    def test_launchservices_open_failure_cleans_status_dir_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            created_dirs: list[Path] = []

            def fail_open(cmd, **kwargs):
                created_dirs.append(Path(cmd[cmd.index("--status-dir") + 1]))
                return subprocess.CompletedProcess(cmd, 1, b"", b"LSOpenURLsWithRole() failed")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, False, False, self.mod.CompressionConfig()
            )
            fake_sc = mock.Mock(returncode=0)
            fake_sc.poll.return_value = None
            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fail_open), \
                 mock.patch.object(subprocess, "Popen", return_value=fake_sc) as popen_mock:
                rec.start()

            self.assertEqual(rec.backend, "screencapture")
            self.assertEqual(popen_mock.call_args.args[0][0], "/usr/sbin/screencapture")
            self.assertFalse(created_dirs[0].exists())

    def test_launchservices_early_exit_before_ready_cleans_up_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, _cmds, seen_dirs = self._spawn_via_open("fail_before_ready")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, False, False, self.mod.CompressionConfig()
            )
            fake_sc = mock.Mock(returncode=0)
            fake_sc.poll.return_value = None
            start_t = time.monotonic()
            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(subprocess, "Popen", return_value=fake_sc) as popen_mock:
                rec.start()
            elapsed = time.monotonic() - start_t

            self.assertLess(elapsed, 3.0)
            self.assertEqual(rec.backend, "screencapture")
            self.assertEqual(popen_mock.call_args.args[0][0], "/usr/sbin/screencapture")
            self.assertFalse(video.exists())
            self.assertFalse(seen_dirs[0].exists())

    def test_launchservices_ready_timeout_escalates_signals_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, _cmds, seen_dirs = self._spawn_via_open("stall_before_ready")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, False, False, self.mod.CompressionConfig()
            )
            fake_sc = mock.Mock(returncode=0)
            fake_sc.poll.return_value = None
            # Shrink wait_proc timeouts via communicate wrapper so SIGINT->SIGTERM->SIGKILL runs fast.
            orig_comm = self.mod.LaunchServicesProcess.communicate
            def fast_comm(proc_self, timeout=None):
                return orig_comm(proc_self, timeout=0.1 if timeout and timeout > 0.1 else timeout)

            with mock.patch.object(self.mod, "NATIVE_START_TIMEOUT", 0.25), \
                 mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(self.mod.LaunchServicesProcess, "communicate", fast_comm), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(subprocess, "Popen", return_value=fake_sc):
                rec.start()

            self.children[0].wait(timeout=2)
            self.assertIsNotNone(self.children[0].poll())
            self.assertEqual(rec.backend, "screencapture")
            self.assertFalse(video.exists())
            self.assertFalse(seen_dirs[0].exists())

    def test_launchservices_exit_after_ready_preserves_file_and_reports_rc(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, _cmds, seen_dirs = self._spawn_via_open("exit_after_ready")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, True, False, self.mod.CompressionConfig()
            )
            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run):
                rec.start()
                self.children[0].wait(timeout=3)
                self.assertFalse(rec.is_alive())
                rc, err, mux_ok = rec.stop()

            self.assertEqual(rc, 1)
            self.assertIn("preserving written fragments", err)
            self.assertFalse(mux_ok)
            self.assertEqual(video.read_bytes(), b"partial-after-ready")
            self.assertFalse(seen_dirs[0].exists())

    def test_launchservices_poll_ignores_unlocked_lock_before_flock_or_pid(self):
        with tempfile.TemporaryDirectory() as td:
            status_dir = Path(td)
            # Microsecond startup race: alive.lock exists from open(O_CREAT) before flock(LOCK_EX)
            # and before pid/exit_code are published -> poll() must NOT falsely mark exited!
            (status_dir / "alive.lock").write_bytes(b"")
            handle = self.mod.LaunchServicesProcess(Path("/tmp/SkydiveCapture.app"), status_dir)
            self.assertIsNone(handle.poll())
            self.assertIsNone(handle.returncode)

            # Once we actually observe alive.lock held (LOCK_EX), subsequent release DOES mark exited.
            with mock.patch.object(handle, "_lock_held", return_value=True):
                self.assertIsNone(handle.poll())
            self.assertEqual(handle.poll(), 1)
            self.assertEqual(handle.returncode, 1)

            # Also verify exit_code alone marks exited when lock is not held.
            status_dir2 = Path(td) / "s2"
            status_dir2.mkdir()
            (status_dir2 / "alive.lock").write_bytes(b"")
            (status_dir2 / "exit_code").write_text("0\n", encoding="utf-8")
            handle2 = self.mod.LaunchServicesProcess(Path("/tmp/SkydiveCapture.app"), status_dir2)
            self.assertEqual(handle2.poll(), 0)

    def test_launchservices_never_signals_unowned_or_recycled_pid(self):
        with tempfile.TemporaryDirectory() as td:
            status_dir = Path(td)
            (status_dir / "alive.lock").write_bytes(b"")  # unlocked -> dead process
            (status_dir / "pid").write_text("999999\n", encoding="utf-8")
            handle = self.mod.LaunchServicesProcess(Path("/tmp/SkydiveCapture.app"), status_dir)
            with mock.patch.object(os, "kill") as kill_mock:
                with self.assertRaises(ProcessLookupError):
                    handle.send_signal(signal.SIGINT)
                kill_mock.assert_not_called()

    def test_launchservices_open_timeout_and_nonzero_reap_running_helper_before_fallback(self):
        real_popen = subprocess.Popen
        for failure_kind in ("timeout", "nonzero"):
            with self.subTest(failure_kind=failure_kind), tempfile.TemporaryDirectory() as td:
                bundle = Path(td)
                video = bundle / "recording.mov"
                app = bundle / "SkydiveCapture.app"
                target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
                seen_dirs: list[Path] = []
                spawned: list[subprocess.Popen[bytes]] = []

                def fake_open(cmd, **kwargs):
                    status_dir = Path(cmd[cmd.index("--status-dir") + 1])
                    stderr_path = Path(cmd[cmd.index("--stderr") + 1])
                    out_path = Path(cmd[cmd.index("--output") + 1])
                    seen_dirs.append(status_dir)
                    self.assertTrue((status_dir / "armed").is_file())
                    child = real_popen(
                        [
                            sys.executable, "-c", self._FAKE_APP_SCRIPT,
                            "wait_for_cancel_or_sigint", str(status_dir), str(out_path), str(stderr_path),
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self.children.append(child)
                    spawned.append(child)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and not (status_dir / "pid").is_file():
                        time.sleep(0.01)
                    if failure_kind == "timeout":
                        raise subprocess.TimeoutExpired(cmd, 8.0)
                    return subprocess.CompletedProcess(cmd, 1, b"", b"open transient error")

                rec = self.mod.MacAudioVideoRecorder(
                    bundle, video, 1, False, False, self.mod.CompressionConfig()
                )
                fake_sc = mock.Mock(returncode=0)
                fake_sc.poll.return_value = None
                with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                     mock.patch.object(subprocess, "run", side_effect=fake_open), \
                     mock.patch.object(subprocess, "Popen", return_value=fake_sc) as popen_mock:
                    rec.start()

                # Helper must already be terminated before fallback started.
                self.assertEqual(spawned[0].wait(timeout=2), 1)
                self.assertEqual(rec.backend, "screencapture")
                self.assertEqual(popen_mock.call_args.args[0][0], "/usr/sbin/screencapture")
                self.assertFalse(video.exists())
                self.assertFalse(seen_dirs[0].exists())

    def test_launchservices_ready_then_exit_race_never_deletes_video(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            video.write_bytes(b"post-ready-fragment")
            status_dir = Path(td) / "status"
            status_dir.mkdir()
            (status_dir / "alive.lock").write_bytes(b"")  # unlocked -> exited
            (status_dir / "pid").write_text("4242\n", encoding="utf-8")
            (status_dir / "stderr.log").write_text("Capture incomplete\n", encoding="utf-8")
            (status_dir / "exit_code").write_text("1\n", encoding="utf-8")
            handle = self.mod.LaunchServicesProcess(Path("/tmp/SkydiveCapture.app"), status_dir)

            # First read_ready_mode sees no ready file; right before poll() sees exit,
            # Swift publishes ready_file and exits with rc=1.
            orig_poll = handle.poll
            def racing_poll():
                (status_dir / "ready").write_text("READY mic=1\n", encoding="utf-8")
                return orig_poll()

            with mock.patch.object(handle, "poll", side_effect=racing_poll):
                mode = handle.wait_ready(timeout=1.0)
            self.assertEqual(mode, "native_mic+system_audio")
            self.assertEqual(video.read_bytes(), b"post-ready-fragment")

    def test_launchservices_timeout_then_late_ready_during_reap_preserves_video(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, _cmds, seen_dirs = self._spawn_via_open("late_ready_on_sigint")

            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, True, False, self.mod.CompressionConfig()
            )
            with mock.patch.object(self.mod, "NATIVE_START_TIMEOUT", 0.2), \
                 mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(subprocess, "Popen") as popen_mock:
                rec.start()
                popen_mock.assert_not_called()
                self.assertEqual(rec.backend, "skydive-capture")
                self.assertFalse(rec.is_alive())
                self.assertEqual(video.read_bytes(), b"READY-JUST-IN-TIME-MOV")
                meta = rec.metadata(*rec.stop())

            self.assertEqual(meta["recorder_rc"], 0)
            self.assertEqual(meta["mic_packets"], 5)
            self.assertEqual(meta["system_packets"], 6)
            self.assertEqual(video.read_bytes(), b"READY-JUST-IN-TIME-MOV")
            self.assertFalse(seen_dirs[0].exists())

    def test_launchservices_unreaped_sigkill_preserves_state_and_refuses_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            video = bundle / "recording.mov"
            app = bundle / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            seen_dirs: list[Path] = []

            def fake_open(cmd, **kwargs):
                status_dir = Path(cmd[cmd.index("--status-dir") + 1])
                seen_dirs.append(status_dir)
                # Simulate a live process holding pid & output that ignores even SIGKILL (D-state).
                (status_dir / "pid").write_text("54321\n", encoding="utf-8")
                (status_dir / "stderr.log").write_text("wedged writer\n", encoding="utf-8")
                video.write_bytes(b"in-flight-video")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            timeout = subprocess.TimeoutExpired(str(app), 2.0)
            rec = self.mod.MacAudioVideoRecorder(
                bundle, video, 1, False, False, self.mod.CompressionConfig()
            )
            with mock.patch.object(self.mod, "NATIVE_START_TIMEOUT", 0.05), \
                 mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_open), \
                 mock.patch.object(self.mod.LaunchServicesProcess, "_lock_held", return_value=True), \
                 mock.patch.object(self.mod.LaunchServicesProcess, "send_signal"), \
                 mock.patch.object(self.mod.LaunchServicesProcess, "communicate", side_effect=[timeout, timeout, timeout]), \
                 mock.patch.object(subprocess, "Popen") as popen_mock:
                with self.assertRaisesRegex(RuntimeError, "failed to exit after SIGKILL"):
                    rec.start()

            # Must refuse fallback, keep video file intact, and keep status_dir with cancel sentinel!
            popen_mock.assert_not_called()
            self.assertEqual(video.read_bytes(), b"in-flight-video")
            self.assertTrue(seen_dirs[0].exists())
            self.assertTrue((seen_dirs[0] / "cancel").is_file())
            self.assertFalse((seen_dirs[0] / "armed").exists())
            shutil.rmtree(seen_dirs[0], ignore_errors=True)

            # Also verify stop() preserves status_dir when final SIGKILL times out.
            stop_status = Path(td) / "stop-status"
            stop_status.mkdir()
            (stop_status / "pid").write_text("54322\n", encoding="utf-8")
            handle = self.mod.LaunchServicesProcess(app, stop_status)
            rec2 = self.mod.MacAudioVideoRecorder(
                bundle, bundle / "other.mov", 1, False, False, self.mod.CompressionConfig()
            )
            rec2.backend = "skydive-capture"
            rec2.launch_mode = "launchservices"
            rec2.rec_proc = handle
            with mock.patch.object(handle, "_lock_held", return_value=True), \
                 mock.patch.object(handle, "send_signal"), \
                 mock.patch.object(handle, "communicate", side_effect=[timeout, timeout, timeout]):
                rc, _err, mux_ok = rec2.stop()
            self.assertIsNone(rc)
            self.assertFalse(mux_ok)
            self.assertTrue(stop_status.exists())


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


class ReplayDaemonClientAndManagerTests(unittest.TestCase):
    _FAKE_REPLAY_DAEMON_SCRIPT = """
import fcntl, json, os, signal, socket, sys, time
from pathlib import Path

mode = sys.argv[1]
status_dir = Path(sys.argv[2])
control_dir = Path(sys.argv[3])
stderr_path = Path(sys.argv[4])

lock_fd = os.open(str(status_dir / "alive.lock"), os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(lock_fd, fcntl.LOCK_EX)
(status_dir / "pid").write_text(f"{os.getpid()}\\n", encoding="utf-8")

def log_err(msg):
    with open(stderr_path, "ab") as f:
        f.write((msg + "\\n").encode("utf-8"))

if mode == "fail_startup":
    log_err("Capture startup: hardware encoder unavailable")
    (status_dir / "exit_code").write_text("1\\n", encoding="utf-8")
    sys.exit(1)

control_dir.mkdir(parents=True, exist_ok=True)
sock_path = control_dir / "ctl.sock"
if sock_path.exists():
    sock_path.unlink()
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(str(sock_path))
os.chmod(sock_path, 0o600)
srv.listen(8)
srv.settimeout(0.1)

(status_dir / "ready").write_text("READY mic=1\\n", encoding="utf-8")

running = True
active_output = None
clip_count = 0

def on_sig(_sig, _frame):
    global running
    running = False

signal.signal(signal.SIGINT, on_sig)
signal.signal(signal.SIGTERM, on_sig)

while running:
    try:
        conn, _ = srv.accept()
    except socket.timeout:
        continue
    except OSError:
        break
    with conn:
        data = b""
        while b"\\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        if not data:
            continue
        req = json.loads(data.splitlines()[0].decode("utf-8"))
        cmd = req.get("cmd")
        if cmd == "ping":
            resp = {
                "ok": True,
                "recording": active_output is not None,
                "buffered_video_frames": 36,
                "buffered_sec": 3.0,
            }
        elif cmd == "start":
            if active_output is not None:
                resp = {"ok": False, "error": "Already recording"}
            else:
                out = Path(req["output"])
                if out.exists():
                    resp = {"ok": False, "error": "Refusing to overwrite"}
                else:
                    active_output = out
                    clip_count += 1
                    resp = {"ok": True, "pre_roll_actual_sec": 2.917, "video_frames_flushed": 36}
        elif cmd == "stop":
            if active_output is None:
                resp = {"ok": False, "error": "Not recording"}
            else:
                active_output.write_bytes(f"FAKE-REPLAY-HEVC-{clip_count}".encode("utf-8"))
                active_output = None
                resp = {"ok": True, "frames": 60, "duration_sec": 5.0, "mic_packets": 42, "system_packets": 55}
        elif cmd == "shutdown":
            resp = {"ok": True}
            running = False
        else:
            resp = {"ok": False, "error": f"Unknown command: {cmd}"}
        conn.sendall((json.dumps(resp) + "\\n").encode("utf-8"))

srv.close()
if sock_path.exists():
    sock_path.unlink()
(status_dir / "exit_code").write_text("0\\n", encoding="utf-8")
sys.exit(0)
"""

    def setUp(self):
        self.mod = load_auto_record_module()
        self.children: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._reap_children)

    def _reap_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=2)
            except Exception:
                pass

    def _make_open_runner(self, modes: list[str]):
        real_popen = subprocess.Popen
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            mode = modes.pop(0) if modes else "ok"
            status_dir = Path(cmd[cmd.index("--status-dir") + 1])
            control_dir = Path(cmd[cmd.index("--control-dir") + 1])
            stderr_path = Path(cmd[cmd.index("--stderr") + 1])
            child = real_popen(
                [
                    sys.executable,
                    "-c",
                    self._FAKE_REPLAY_DAEMON_SCRIPT,
                    mode,
                    str(status_dir),
                    str(control_dir),
                    str(stderr_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.children.append(child)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        return fake_run, calls

    def test_build_native_replay_daemon_args_and_cli_flags(self):
        args = self.mod.build_native_replay_daemon_args(
            Path("/tmp/skydive-rb-test"),
            2,
            self.mod.CompressionConfig(),
            pre_roll=4.5,
            with_mic=True,
            show_clicks=True,
        )
        self.assertEqual(
            args,
            [
                "--replay-daemon",
                "--control-dir",
                "/tmp/skydive-rb-test",
                "--pre-roll",
                "4.5",
                "--display",
                "2",
                "--width",
                "1440",
                "--fps",
                "12",
                "--quality",
                "45",
                "--audio-bitrate",
                "64k",
                "--show-clicks",
            ],
        )

        parser = self.mod.build_parser()
        parsed_default = parser.parse_args(["watch"])
        self.assertEqual(parsed_default.pre_roll, 3.0)
        self.assertFalse(parsed_default.no_replay_buffer)
        self.assertEqual(parsed_default.copilot_voice_stop_grace, 6.0)
        self.assertTrue(parsed_default.drop_empty_noise)

        parsed_custom = parser.parse_args([
            "watch",
            "--pre-roll",
            "5.0",
            "--no-replay-buffer",
            "--copilot-voice-stop-grace",
            "8.0",
            "--no-drop-empty-noise",
        ])
        self.assertEqual(parsed_custom.pre_roll, 5.0)
        self.assertTrue(parsed_custom.no_replay_buffer)
        self.assertEqual(parsed_custom.copilot_voice_stop_grace, 8.0)
        self.assertFalse(parsed_custom.drop_empty_noise)

    def test_replay_daemon_client_error_handling(self):
        import socket as std_socket

        # Missing socket raises ReplayDaemonError.
        with self.assertRaises(self.mod.ReplayDaemonError):
            self.mod.ReplayDaemonClient(Path("/tmp/skydive-nonexistent-ctl.sock")).ping(timeout=0.5)

        # Invalid JSON, empty EOF, and ok=False responses all raise ReplayDaemonError cleanly.
        for reply_bytes, expected_msg in (
            (b"", "without a response"),
            (b"not-json\n", "Invalid JSON"),
            (b'{"ok":false,"error":"Already recording"}\n', "Already recording"),
        ):
            with self.subTest(reply=reply_bytes):
                sock_dir = Path(tempfile.mkdtemp(prefix="sd-cli-", dir="/tmp"))
                self.addCleanup(shutil.rmtree, sock_dir, True)
                sock_path = sock_dir / "ctl.sock"
                srv = std_socket.socket(std_socket.AF_UNIX, std_socket.SOCK_STREAM)
                srv.bind(str(sock_path))
                srv.listen(1)

                import threading

                def serve_once():
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(1024)
                        if reply_bytes:
                            conn.sendall(reply_bytes)
                    srv.close()

                t = threading.Thread(target=serve_once, daemon=True)
                t.start()
                with self.assertRaisesRegex(self.mod.ReplayDaemonError, expected_msg):
                    self.mod.ReplayDaemonClient(sock_path).ping(timeout=2.0)
                t.join(timeout=2.0)

    def test_replay_daemon_manager_launchservices_multiclip_recovery_and_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, open_calls = self._make_open_runner(["ok", "ok"])

            mgr = self.mod.ReplayDaemonManager(
                display=1,
                with_mic=True,
                show_clicks=False,
                pre_roll=3.0,
                compression_config=self.mod.CompressionConfig(),
            )
            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run):
                self.assertTrue(mgr.ensure_started())
                self.assertTrue(mgr.is_running())
                self.assertEqual(mgr.launch_mode, "launchservices")
                self.assertEqual(mgr.audio_mode, "native_mic+system_audio")
                ctrl_dir_1 = mgr.control_dir
                assert ctrl_dir_1 is not None
                # Verify watcher.lock is exclusively locked by the manager (prevents orphan daemons).
                wlock_fd = os.open(str(ctrl_dir_1 / "watcher.lock"), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(wlock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(wlock_fd)

                # Clip 1 via ReplayClipRecorder.
                clip1_dir = root / "clip1"
                clip1_rec = self.mod.ReplayClipRecorder(
                    mgr, clip1_dir, clip1_dir / "recording.mov", 1, True, False, pre_roll_sec=3.0
                )
                clip1_rec.start()
                self.assertTrue(clip1_rec.is_alive())
                rc1, err1, mux1 = clip1_rec.stop()
                meta1 = clip1_rec.metadata(rc1, err1, mux1)
                self.assertEqual(rc1, 0)
                self.assertTrue(mux1)
                self.assertTrue(meta1["replay_buffer"])
                self.assertEqual(meta1["pre_roll_actual_sec"], 2.917)
                self.assertEqual(meta1["video_frames_flushed"], 36)
                self.assertEqual(meta1["mic_packets"], 42)
                self.assertEqual((clip1_dir / "recording.mov").read_bytes(), b"FAKE-REPLAY-HEVC-1")
                self.assertTrue(mgr.is_running())

                # Simulate unexpected daemon crash in standby -> start_clip auto-restarts once!
                self.children[0].kill()
                self.children[0].wait(timeout=2)
                clip2_dir = root / "clip2"
                clip2_rec = self.mod.ReplayClipRecorder(
                    mgr, clip2_dir, clip2_dir / "recording.mov", 1, True, False, pre_roll_sec=3.0
                )
                clip2_rec.start()
                self.assertEqual(len(open_calls), 2)
                rc2, err2, mux2 = clip2_rec.stop()
                self.assertEqual(rc2, 0)
                self.assertTrue(mux2)
                self.assertEqual((clip2_dir / "recording.mov").read_bytes(), b"FAKE-REPLAY-HEVC-1")

                ctrl_dir_2 = mgr.control_dir
                assert ctrl_dir_2 is not None
                mgr.shutdown()
                self.assertFalse(mgr.is_running())
                self.assertFalse(ctrl_dir_1.exists())
                self.assertFalse(ctrl_dir_2.exists())

    def test_replay_clip_recorder_falls_back_to_single_shot_on_daemon_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "SkydiveCapture.app"
            target = self.mod.NativeCaptureTarget(app / "Contents/MacOS/skydive-capture", app)
            fake_run, _ = self._make_open_runner(["fail_startup"])

            mgr = self.mod.ReplayDaemonManager(
                display=1,
                with_mic=False,
                show_clicks=False,
                pre_roll=3.0,
                compression_config=self.mod.CompressionConfig(),
            )
            bundle = root / "fallback-bundle"
            video = bundle / "recording.mov"
            clip_rec = self.mod.ReplayClipRecorder(mgr, bundle, video, 1, False, False, pre_roll_sec=3.0)

            with mock.patch.object(self.mod, "resolve_native_capture", return_value=target), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "start") as fb_start, \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "stop", return_value=(0, "", False)) as fb_stop, \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "is_alive", return_value=True):
                clip_rec.start()
                fb_start.assert_called_once()
                self.assertTrue(clip_rec.is_alive())
                self.assertEqual(clip_rec.stop(), (0, "", False))
                fb_stop.assert_called_once()

    def test_stop_clip_timeout_reconcile_and_ambiguous_start_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sock_dir = Path(tempfile.mkdtemp(prefix="sd-rec-", dir="/tmp"))
            self.addCleanup(shutil.rmtree, sock_dir, True)
            sock_path = sock_dir / "ctl.sock"
            sock_path.write_text("", encoding="utf-8")

            mgr = self.mod.ReplayDaemonManager(
                display=1, with_mic=True, show_clicks=False, pre_roll=3.0
            )
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 7777
            mgr.proc = fake_proc
            mgr.control_dir = sock_dir
            mgr.sock_path = sock_path
            mgr.launch_mode = "launchservices"
            mgr.audio_mode = "native_mic+system_audio"
            mgr.recording_active = True

            # 1. stop_clip timeout when daemon ping still reports recording=True must NOT clear recording_active.
            with mock.patch.object(
                self.mod.ReplayDaemonClient,
                "stop_clip",
                side_effect=self.mod.ReplayDaemonError("timed out"),
            ), mock.patch.object(
                self.mod.ReplayDaemonClient,
                "ping",
                return_value={"ok": True, "recording": True},
            ):
                with self.assertRaises(self.mod.ReplayDaemonError):
                    mgr.stop_clip()
            self.assertTrue(mgr.recording_active)

            # 2. Ambiguous start_clip (reply lost) reconciles via ping() when daemon already started output.
            video = root / "reconciled.mov"
            mgr.recording_active = False
            with mock.patch.object(
                self.mod.ReplayDaemonClient,
                "start_clip",
                side_effect=self.mod.ReplayDaemonError("closed without response", server_rejected=False),
            ), mock.patch.object(
                self.mod.ReplayDaemonClient,
                "ping",
                return_value={"ok": True, "recording": True, "active_output": str(video)},
            ):
                resp = mgr.start_clip(video, pre_roll_sec=3.0)
            self.assertTrue(resp["ok"])
            self.assertTrue(resp.get("reconciled"))
            self.assertTrue(mgr.recording_active)

            # 3. ReplayClipRecorder preserves existing non-empty native MOV instead of triggering FileExistsError fallback.
            bundle2 = root / "preserve-native"
            bundle2.mkdir()
            video2 = bundle2 / "recording.mov"
            rec2 = self.mod.ReplayClipRecorder(mgr, bundle2, video2, 1, True, False, pre_roll_sec=3.0)

            def fail_after_writing(_path, *, pre_roll_sec=None):
                video2.write_bytes(b"VALID-NATIVE-MOV")
                raise self.mod.ReplayDaemonError("daemon died mid-start")

            with mock.patch.object(mgr, "start_clip", side_effect=fail_after_writing), \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "start") as fb_start:
                with self.assertRaises(self.mod.ReplayDaemonError):
                    rec2.start()
                fb_start.assert_not_called()
            self.assertEqual(video2.read_bytes(), b"VALID-NATIVE-MOV")

            # Clean up mock handles without calling real kill/reap.
            mgr.proc = None
            mgr.control_dir = None
            mgr.sock_path = None


class CopilotZeroWasteReplayTriggerTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_auto_record_module()

    def _make_fake_daemon(self):
        class FakeReplayDaemon:
            def __init__(self):
                self.enabled = True
                self.running = False
                self.recording_active = False
                self.launch_mode = "launchservices"
                self.audio_mode = "native_mic+system_audio"
                self.pid = 42424
                self.ensure_calls = 0
                self.start_calls: list[Path] = []
                self.stop_calls = 0
                self.shutdown_calls = 0
                self.reconcile_calls = 0
                self.server_recording = False
                self._active_path: Path | None = None

            def is_running(self) -> bool:
                return self.running

            def ensure_started(self, *, force: bool = False) -> bool:
                self.ensure_calls += 1
                self.running = True
                return True

            def reconcile_recording(self, *, timeout: float = 2.0) -> bool:
                self.reconcile_calls += 1
                self.recording_active = self.running and self.server_recording
                return self.recording_active

            def start_clip(self, video_path: Path, *, pre_roll_sec: float | None = None) -> dict:
                if not self.running:
                    self.ensure_started()
                self.recording_active = True
                self.server_recording = True
                self._active_path = video_path
                self.start_calls.append(video_path)
                return {
                    "ok": True,
                    "pre_roll_actual_sec": 2.95,
                    "video_frames_flushed": 36,
                    "clip_origin_host_ns": 123_456_789_000,
                }

            def stop_clip(self) -> dict:
                self.stop_calls += 1
                self.recording_active = False
                self.server_recording = False
                if self._active_path is not None:
                    self._active_path.write_bytes(b"FAKE-HEVC-CLIP")
                    self._active_path = None
                return {
                    "ok": True,
                    "frames": 72,
                    "duration_sec": 6.0,
                    "mic_packets": 50,
                    "system_packets": 60,
                }

            def shutdown(self) -> None:
                self.shutdown_calls += 1
                self.running = False
                self.recording_active = False
                self.server_recording = False

        return FakeReplayDaemon()

    @staticmethod
    def _ev(name: str, sid: str = "s1", **extra):
        evt = {"sid": sid, "name": name, **extra}
        return json.dumps(evt), evt

    def test_voice_session_started_warms_daemon_only_and_writes_zero_clips(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                process_check_fn=lambda: True,
            )

            # Opening mic warms standby RAM daemon ONLY; 0 bundles created!
            ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
            self.assertEqual(daemon.ensure_calls, 1)
            self.assertTrue(daemon.is_running())
            self.assertIsNone(ctrl.active_session)
            self.assertEqual(list(out_root.iterdir()), [])

            # Idle ticks while silent write 0 files and keep daemon warm.
            ctrl.tick(now_mono=40.0)
            ctrl.tick(now_mono=300.0)
            self.assertTrue(daemon.is_running())
            self.assertEqual(daemon.start_calls, [])
            self.assertEqual(list(out_root.iterdir()), [])

            # Closing mic shuts down standby daemon cleanly with 0 waste clips.
            ctrl.handle_event(*self._ev("voice_session_stopped"), now_mono=310.0)
            self.assertEqual(daemon.shutdown_calls, 1)
            self.assertFalse(daemon.is_running())
            self.assertEqual(list(out_root.iterdir()), [])

    def test_continuous_voice_produces_multiple_clean_clips_across_idle_gaps(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                process_check_fn=lambda: True,
            )

            with mock.patch.object(self.mod, "generate_replay"):
                # Open continuous voice mode.
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                self.assertEqual(len(daemon.start_calls), 0)

                # Interaction 1 (with back-to-back follow-up inside 6s grace -> stays in Clip 1).
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=15.0)
                self.assertIsNotNone(ctrl.active_session)
                self.assertEqual(len(daemon.start_calls), 1)
                ctrl.handle_event(*self._ev("voice.partial", text="open"), now_mono=16.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=17.0)
                ctrl.handle_event(*self._ev("turn.start", turn=1, prompt="Open calc"), now_mono=17.5)
                ctrl.handle_event(*self._ev("tool.call", turn=1), now_mono=18.5)
                ctrl.handle_event(*self._ev("turn.end", turn=1), now_mono=20.0)

                # 3s later (< 6s voice_stop_grace): still open for follow-up.
                ctrl.tick(now_mono=23.0)
                self.assertIsNotNone(ctrl.active_session)
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=23.5)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=24.5)
                ctrl.handle_event(*self._ev("turn.start", turn=2, prompt="Add 2+2"), now_mono=25.0)
                ctrl.handle_event(*self._ev("turn.end", turn=2), now_mono=27.0)

                # 6s quiet after turn 2 -> slices Clip 1 cleanly AND stays in warm RAM standby!
                ctrl.tick(now_mono=33.5)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(daemon.stop_calls, 1)
                self.assertTrue(daemon.is_running())
                self.assertEqual(daemon.shutdown_calls, 0)

                # 2-minute quiet gap -> 0 waste files written!
                ctrl.tick(now_mono=150.0)
                self.assertEqual(len(list(out_root.iterdir())), 1)

                # Interaction 2 -> starts Clip 2 from the SAME warm daemon!
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=160.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=160.8)
                ctrl.handle_event(*self._ev("turn.start", turn=3, prompt="Close calc"), now_mono=161.0)
                ctrl.handle_event(*self._ev("turn.end", turn=3), now_mono=163.0)
                ctrl.tick(now_mono=170.0)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(daemon.stop_calls, 2)
                self.assertTrue(daemon.is_running())

                # Voice closed -> daemon shuts down cleanly.
                ctrl.handle_event(*self._ev("voice_session_stopped"), now_mono=175.0)
                self.assertFalse(daemon.is_running())
                self.assertEqual(daemon.shutdown_calls, 1)

            bundles = sorted(out_root.iterdir())
            self.assertEqual(len(bundles), 2)
            for b in bundles:
                meta = json.loads((b / "summary.meta.json").read_text(encoding="utf-8"))
                self.assertTrue(meta["replay_buffer"])
                self.assertEqual(meta["pre_roll_actual_sec"], 2.95)
                self.assertEqual(meta["clip_origin_host_ns"], 123_456_789_000)
                self.assertEqual(meta["video_frames_flushed"], 36)
                self.assertEqual((b / "recording.mov").read_bytes(), b"FAKE-HEVC-CLIP")

    def test_drop_empty_noise_only_on_explicit_vad_reject_and_never_deletes_real_speech(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            mid_stop_queue: list[tuple[Path, str, dict]] = []
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                drop_empty_noise=True,
                process_check_fn=lambda: True,
                poll_events_fn=lambda: [mid_stop_queue.pop(0) for _ in range(len(mid_stop_queue))],
            )

            with mock.patch.object(self.mod, "generate_replay"):
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)

                # Case A: explicit VAD rejection with zero interaction/transcript -> discarded cleanly.
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=12.0)
                self.assertIsNotNone(ctrl.active_session)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=12.4)
                ctrl.handle_event(*self._ev("vad.short_burst_discarded"), now_mono=12.5)
                ctrl.tick(now_mono=14.6)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(daemon.stop_calls, 1)
                self.assertEqual(list(out_root.iterdir()), [])

                # Case B (P0 negative control): non-rejected speech with 0 turns MUST be preserved!
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=20.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=20.5)
                ctrl.tick(now_mono=27.0)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(len(list(out_root.iterdir())), 1)

                # Case C (P0 negative control): voice.transcript_final / partial / asr_final / error
                # MUST NEVER be deleted even if an empty-transcription event follows, AND relevant
                # activity extends the quiet timer!
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=40.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=41.0)
                ctrl.handle_event(*self._ev("voice.transcript_final", text="hello"), now_mono=44.0)
                ctrl.handle_event(*self._ev("transcription.empty_completed"), now_mono=44.2)
                # At t=47.5: 6.5s past speech_stopped (41.0), but only 3.5s past transcript_final (44.0) -> still open!
                ctrl.tick(now_mono=47.5)
                self.assertIsNotNone(ctrl.active_session)
                ctrl.tick(now_mono=50.5)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(len(list(out_root.iterdir())), 2)

                # Case D (P0 negative control): turn.start arriving mid-stop_clip rescues clip from discard!
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=60.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=60.3)
                ctrl.handle_event(*self._ev("voice.vad_rejected"), now_mono=60.4)
                raw_ts, ev_ts = self._ev("turn.start", turn=9, prompt="Late ASR rescue")
                mid_stop_queue.append((Path("events.jsonl"), raw_ts, ev_ts))
                ctrl.tick(now_mono=63.0)
                # Rescued clip preserved on disk (count=3) AND late turn.start opened follow-up session!
                self.assertEqual(len(list(out_root.iterdir())), 4)
                self.assertIsNotNone(ctrl.active_session)
                ctrl.handle_event(*self._ev("turn.end", turn=9), now_mono=65.0)
                ctrl.tick(now_mono=72.0)
                self.assertIsNone(ctrl.active_session)

                # Case E: drop_empty_noise=False preserves even explicit VAD-rejected clips.
                ctrl.drop_empty_noise = False
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=80.0)
                ctrl.handle_event(*self._ev("voice.vad_rejected"), now_mono=80.3)
                ctrl.tick(now_mono=82.5)
                self.assertEqual(len(list(out_root.iterdir())), 5)

    def test_barge_in_decouples_speech_active_from_turn_end(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                process_check_fn=lambda: True,
            )

            with mock.patch.object(self.mod, "generate_replay"):
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                ctrl.handle_event(*self._ev("turn.start", turn=1, prompt="Long task"), now_mono=12.0)
                # User barges in while turn 1 is still active -> old turn.end arrives before user finishes speaking!
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=14.0)
                ctrl.handle_event(*self._ev("turn.end", turn=1), now_mono=14.5)
                assert ctrl.active_session is not None
                self.assertTrue(ctrl.active_session.speech_active)
                self.assertFalse(ctrl.active_session.turn_active)

                # 10s later (> 6s voice_stop_grace): clip MUST stay open because user is still speaking!
                ctrl.tick(now_mono=24.5)
                self.assertIsNotNone(ctrl.active_session)
                self.assertEqual(daemon.stop_calls, 0)

                # User finishes speaking -> turn 2 executes -> quiet grace slices cleanly.
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=25.0)
                ctrl.handle_event(*self._ev("turn.start", turn=2, prompt="Stop that"), now_mono=25.5)
                ctrl.handle_event(*self._ev("turn.end", turn=2), now_mono=27.0)
                ctrl.tick(now_mono=33.5)
                self.assertIsNone(ctrl.active_session)
                self.assertEqual(daemon.stop_calls, 1)

    def test_silent_native_writer_exit_start_error_isolation_and_shutdown_finally(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                process_check_fn=lambda: True,
            )

            with mock.patch.object(self.mod, "generate_replay"):
                # 1. Periodic ping reconciliation detects silent native writer stop within 2s.
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                ctrl.handle_event(*self._ev("turn.start", turn=1, prompt="Run"), now_mono=12.0)
                self.assertIsNotNone(ctrl.active_session)
                daemon.server_recording = False  # native ClipWriter stopped on stall
                ctrl.tick(now_mono=14.5)
                self.assertGreaterEqual(daemon.reconcile_calls, 1)
                self.assertIsNone(ctrl.active_session)

                # 2. Session start failure is isolated (never kills watcher) and preserves non-empty native MOV.
                def boom_with_mov(video_path: Path, *, pre_roll_sec=None):
                    video_path.write_bytes(b"NATIVE-MOV-KEEP")
                    raise self.mod.ReplayDaemonError("ambiguous failure")

                with mock.patch.object(daemon, "start_clip", side_effect=boom_with_mov):
                    ctrl.handle_event(*self._ev("turn.start", turn=2, prompt="Retry"), now_mono=20.0)
                self.assertIsNone(ctrl.active_session)
                preserved = [p for p in out_root.rglob("recording.mov") if p.read_bytes() == b"NATIVE-MOV-KEEP"]
                self.assertEqual(len(preserved), 1)

                # 3. shutdown() still shuts down replay_daemon in finally even if session.stop() raises.
                ctrl.handle_event(*self._ev("turn.start", turn=3, prompt="Crash"), now_mono=25.0)
                assert ctrl.active_session is not None
                with mock.patch.object(ctrl.active_session, "stop", side_effect=RuntimeError("stop failed")):
                    with self.assertRaises(RuntimeError):
                        ctrl.shutdown()
                self.assertEqual(daemon.shutdown_calls, 1)
                self.assertFalse(daemon.is_running())

    def test_voice_stopped_mid_turn_and_process_exit_shutdown_daemon(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            daemon = self._make_fake_daemon()
            copilot_alive = {"ok": True}
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=Path(td) / "telemetry",
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=daemon,
                process_check_fn=lambda: copilot_alive["ok"],
            )

            with mock.patch.object(self.mod, "generate_replay"):
                # 1. voice_session_stopped while turn is active waits for turn.end + stop_grace,
                #    then stops clip AND shuts down the replay daemon.
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=12.0)
                ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=12.8)
                ctrl.handle_event(*self._ev("turn.start", turn=1, prompt="Run build"), now_mono=13.0)
                ctrl.handle_event(*self._ev("voice_session_stopped"), now_mono=14.0)
                ctrl.tick(now_mono=18.0)
                self.assertIsNotNone(ctrl.active_session)
                self.assertTrue(daemon.is_running())

                ctrl.handle_event(*self._ev("turn.end", turn=1), now_mono=20.0)
                ctrl.tick(now_mono=22.6)
                self.assertIsNone(ctrl.active_session)
                self.assertFalse(daemon.is_running())
                self.assertEqual(daemon.shutdown_calls, 1)

                # 2. Live session.end clears voice_active and shuts down standby daemon.
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=25.0)
                self.assertTrue(daemon.is_running())
                ctrl.handle_event(*self._ev("session.end"), now_mono=26.0)
                self.assertFalse(ctrl.voice_active)
                self.assertFalse(daemon.is_running())
                self.assertEqual(daemon.shutdown_calls, 2)

                # 3. If CopilotSkydive exits while replay daemon is in standby, daemon shuts down.
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=30.0)
                self.assertTrue(daemon.is_running())
                copilot_alive["ok"] = False
                ctrl.tick(now_mono=33.0)
                self.assertFalse(daemon.is_running())
                self.assertEqual(daemon.shutdown_calls, 3)

    def test_detect_active_voice_session_boundary_and_legacy_no_replay_buffer_mode(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "telemetry"
            tdir.mkdir()
            f = tdir / "events-20261227.jsonl"
            watcher = self.mod.CopilotTelemetryWatcher(tdir)
            self.assertFalse(watcher.detect_active_voice_session())

            f.write_text(
                '{"sid":"s1","name":"session.start"}\n{"sid":"s1","name":"voice_session_started"}\n',
                encoding="utf-8",
            )
            self.assertTrue(watcher.detect_active_voice_session())

            # Crashed prior session left voice_session_started open, followed by a new session.start -> False!
            f.write_text(
                '{"sid":"old","name":"voice_session_started"}\n{"sid":"new","name":"session.start"}\n',
                encoding="utf-8",
            )
            self.assertFalse(watcher.detect_active_voice_session())

            f.write_text(
                '{"sid":"s1","name":"voice_session_started"}\n{"sid":"s1","name":"voice_session_stopped"}\n',
                encoding="utf-8",
            )
            self.assertFalse(watcher.detect_active_voice_session())

            # Legacy --no-replay-buffer mode (replay_daemon=None): voice_session_started starts
            # recording immediately and stays active until voice_session_stopped + stop_grace!
            out_root = Path(td) / "legacy-out"
            out_root.mkdir()
            ctrl = self.mod.CopilotAutoRecordController(
                out_root=out_root,
                telemetry_dir=tdir,
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=None,
                process_check_fn=lambda: True,
            )
            with mock.patch.object(self.mod.MacAudioVideoRecorder, "start") as rec_start, \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "stop", return_value=(0, "", True)) as rec_stop, \
                 mock.patch.object(self.mod.MacAudioVideoRecorder, "is_alive", return_value=True), \
                 mock.patch.object(self.mod, "generate_replay"):
                ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                rec_start.assert_called_once()
                self.assertIsNotNone(ctrl.active_session)
                # Stays open across long silence while voice is still active in legacy mode.
                ctrl.tick(now_mono=40.0)
                self.assertIsNotNone(ctrl.active_session)
                # Stops cleanly after voice_session_stopped + stop_grace.
                ctrl.handle_event(*self._ev("voice_session_stopped"), now_mono=45.0)
                ctrl.tick(now_mono=47.0)
                self.assertIsNotNone(ctrl.active_session)
                ctrl.tick(now_mono=48.0)
                self.assertIsNone(ctrl.active_session)
                rec_stop.assert_called_once()
                self.assertEqual(len(list(out_root.iterdir())), 1)

    def test_round2_edge_cases_shutdown_failed_drain_wedged_stop_and_session_start(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td) / "out"
            out_root.mkdir()
            tdir = Path(td) / "telemetry"

            # 1. Never discard via drop_empty_noise on daemon_shutdown OR when final drain fails/is absent.
            for label, poll_fn, trigger_shutdown in (
                ("daemon_shutdown", lambda: [], True),
                ("drain_absent", None, False),
                ("drain_raises", mock.Mock(side_effect=OSError("poll failed")), False),
            ):
                with self.subTest(case=label):
                    sub_out = out_root / label
                    sub_out.mkdir()
                    daemon = self._make_fake_daemon()
                    ctrl = self.mod.CopilotAutoRecordController(
                        out_root=sub_out,
                        telemetry_dir=tdir,
                        display=1,
                        with_mic=True,
                        show_clicks=False,
                        notify_enabled=False,
                        stop_grace=2.5,
                        voice_stop_grace=6.0,
                        replay_daemon=daemon,
                        drop_empty_noise=True,
                        process_check_fn=lambda: True,
                        poll_events_fn=poll_fn,
                    )
                    with mock.patch.object(self.mod, "generate_replay"):
                        ctrl.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                        ctrl.handle_event(*self._ev("voice.speech_started"), now_mono=11.0)
                        ctrl.handle_event(*self._ev("voice.speech_stopped"), now_mono=11.3)
                        ctrl.handle_event(*self._ev("voice.vad_rejected"), now_mono=11.4)
                        if trigger_shutdown:
                            ctrl.shutdown()
                        else:
                            ctrl.tick(now_mono=14.0)
                    self.assertEqual(len(list(sub_out.iterdir())), 1, f"{label} must preserve clip")

            # 2. stop_clip timeout while ping confirms recording=True forcefully shuts down wedged daemon.
            wedged_out = out_root / "wedged"
            wedged_out.mkdir()
            wedged_daemon = self._make_fake_daemon()
            wedged_daemon.ensure_started()
            clip_dir = wedged_out / "clip"
            clip_dir.mkdir()
            clip_rec = self.mod.ReplayClipRecorder(
                wedged_daemon, clip_dir, clip_dir / "recording.mov", 1, True, False, pre_roll_sec=3.0
            )
            clip_rec.start()
            self.assertTrue(wedged_daemon.recording_active)

            def fail_stop_while_still_recording():
                wedged_daemon.recording_active = True
                raise self.mod.ReplayDaemonError("stop timed out")

            with mock.patch.object(wedged_daemon, "stop_clip", side_effect=fail_stop_while_still_recording):
                rc, err, mux_ok = clip_rec.stop()
            self.assertEqual(rc, 1)
            self.assertIn("stop timed out", err)
            self.assertFalse(mux_ok)
            self.assertEqual(wedged_daemon.shutdown_calls, 1)
            self.assertFalse(wedged_daemon.is_running())
            self.assertFalse(wedged_daemon.recording_active)

            # 3. Live session.start clears stale voice_active even while a prior clip is active.
            relaunch_out = out_root / "relaunch"
            relaunch_out.mkdir()
            relaunch_daemon = self._make_fake_daemon()
            ctrl_r = self.mod.CopilotAutoRecordController(
                out_root=relaunch_out,
                telemetry_dir=tdir,
                display=1,
                with_mic=True,
                show_clicks=False,
                notify_enabled=False,
                stop_grace=2.5,
                voice_stop_grace=6.0,
                replay_daemon=relaunch_daemon,
                process_check_fn=lambda: True,
                poll_events_fn=lambda: [],
            )
            with mock.patch.object(self.mod, "generate_replay"):
                ctrl_r.handle_event(*self._ev("voice_session_started"), now_mono=10.0)
                ctrl_r.handle_event(*self._ev("turn.start", turn=1, prompt="Old"), now_mono=12.0)
                self.assertTrue(ctrl_r.voice_active)
                ctrl_r.handle_event(*self._ev("session.start", sid="new-sid"), now_mono=15.0)
                self.assertFalse(ctrl_r.voice_active)
                ctrl_r.handle_event(*self._ev("turn.end", turn=1), now_mono=16.0)
                # Uses non-voice stop_grace (2.5s) and shuts down daemon once old clip finishes.
                ctrl_r.tick(now_mono=18.6)
                self.assertIsNone(ctrl_r.active_session)
                self.assertEqual(relaunch_daemon.shutdown_calls, 1)


if __name__ == "__main__":
    unittest.main()
