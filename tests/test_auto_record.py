import importlib.machinery
import importlib.util
from pathlib import Path
import unittest


def load_auto_record_module():
    script_path = Path(__file__).resolve().parent.parent / "bin" / "skydive-auto-record"
    loader = importlib.machinery.SourceFileLoader("skydive_auto_record", str(script_path))
    spec = importlib.util.spec_from_loader("skydive_auto_record", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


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

        # Mux commands always stream-copy video (-c:v copy) and avoid half-volume amix normalization.
        mux_both = mod.build_audio_mux_cmd("/opt/homebrew/bin/ffmpeg", vid, mic, out, has_system_audio=True)
        self.assertIn("copy", mux_both)
        self.assertTrue(any("normalize=0" in arg for arg in mux_both))

        mux_mic_only = mod.build_audio_mux_cmd("/opt/homebrew/bin/ffmpeg", vid, mic, out, has_system_audio=False)
        self.assertIn("copy", mux_mic_only)
        self.assertIn("1:a:0", mux_mic_only)


if __name__ == "__main__":
    unittest.main()
