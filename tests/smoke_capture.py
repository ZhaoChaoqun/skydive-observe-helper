"""Explicit macOS integration check. Captures the desktop and mic; keeps no video."""
import array
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import time

from test_auto_record import load_auto_record_module

CHIME = "/System/Library/Sounds/Tink.aiff"


def cue_spacing(ffmpeg, out):
    # Track lengths alone cannot catch flattened gaps hidden by silence. Match
    # a short chime in the decoded mix, allowing for the recorder's startup.
    def mono(path):
        return array.array("h", subprocess.check_output([
            ffmpeg, "-v", "error", "-i", path, "-vn", "-af", "highpass=f=1400", "-ac", "1", "-ar", "12000",
            "-f", "s16le", "-",
        ]))

    audio, chime = mono(out), mono(CHIME)
    peak = max(range(len(chime)), key=lambda i: abs(chime[i]))
    ref = chime[max(0, peak - 60):peak + 300]
    power = sum(x * x for x in ref)

    def similarity(i):
        window = audio[i:i + len(ref)]
        corr = sum(x * y for x, y in zip(ref, window))
        return corr / math.sqrt(power * max(1, sum(x * x for x in window)))

    # First allow for the recorder startup delay, then only search
    # near the expected follow-up wall-clock times (one afplay process per cue).
    positions = []
    for idx in range(3):
        lo, hi = ((10800, 36000) if not idx else
                  (positions[0] + idx * 24000 - 3600, positions[0] + idx * 24000 + 3600))
        score, pos = max((similarity(i), i) for i in range(lo, min(hi, len(audio) - len(ref))))
        assert score > 0.4, f"Missing chime {idx + 1} (correlation {score:.2f})"
        positions.append(pos)
    print("Chime PTS (s):", [round(p / 12000, 4) for p in positions])
    assert abs((positions[-1] - positions[0]) / 12000 - 4) < 0.1


def check_capture():
    mod = load_auto_record_module()
    binary = mod.native_capture_binary()
    if not binary:
        raise RuntimeError("Build the macOS 15+ helper and enable SKYDIVE_RECORD_NATIVE first")
    with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
        root = Path(tmp)
        out = root / "recording.mov"
        rec = mod.MacAudioVideoRecorder(root, out, 1, True, True, mod.CompressionConfig())
        if not (rec.ffprobe_bin and rec.ffmpeg_bin):
            raise RuntimeError("Install ffprobe and ffmpeg to inspect the smoke recording")
        rec.start()
        try:
            assert rec.backend == "skydive-capture", rec.backend
            print("Recording six seconds; speak into the default microphone.", flush=True)
            start = time.monotonic()
            for cue in (1, 3, 5):
                time.sleep(max(0, start + cue - time.monotonic()))
                subprocess.run(["afplay", "-v", "0.25", CHIME],
                               timeout=2, check=True)
            time.sleep(max(0, start + 6 - time.monotonic()))
        finally:
            meta = rec.metadata(*rec.stop())
            print(json.dumps(meta, indent=2))
        assert meta["recorder_rc"] == 0 and meta["audio_mux_ok"]
        assert meta["audio_mode"] == "native_mic+system_audio"
        for counter in ("conversion_errors", "late_samples", "overflow_samples"):
            assert f"{counter}=0" in meta["recorder_stderr"]
        mic_start = re.search(r"\bmic_start_sample=(\d+)", meta["recorder_stderr"])
        assert mic_start and int(mic_start[1]) < 4800, "Mic started >=100 ms after video"
        outputs = {f.name: f.stat().st_size for f in root.iterdir()}
        print("Output directory:", outputs)
        assert list(outputs) == [out.name]
        for key in ("system_peak", "mic_peak"):
            peak = re.search(rf"\b{key}=([0-9.eE+-]+)", meta["recorder_stderr"])
            assert peak and float(peak[1]) > 0, f"No {key} signal"
        info = json.loads(subprocess.check_output([
            rec.ffprobe_bin, "-v", "error", "-show_entries",
            "stream=codec_type,codec_name,codec_tag_string,width,height,avg_frame_rate,sample_rate,"
            "channels,start_time,duration,nb_frames:format=size", "-of", "json", out,
        ]))
        print(json.dumps(info, indent=2))
        assert len(info["streams"]) == 2
        tracks = {s["codec_type"]: s for s in info["streams"]}
        v, a = tracks["video"], tracks["audio"]
        assert v["codec_tag_string"] == "hvc1" and v["width"] <= 1440
        assert v["avg_frame_rate"] == "12/1" and 5 <= float(v["duration"]) <= 8
        assert a["codec_name"] == "aac" and a["sample_rate"] == "48000"
        for key in ("start_time", "duration"):
            assert abs(float(v[key]) - float(a[key])) < 0.1
        pcm = array.array("h", subprocess.check_output([
            rec.ffmpeg_bin, "-v", "error", "-i", out, "-vn", "-ac", "1", "-f", "s16le", "-",
        ]))
        rms = math.sqrt(sum(x * x for x in pcm) / len(pcm)) / 32768
        print(f"Mixed AAC RMS: {20 * math.log10(max(1e-12, rms)):.2f} dBFS")
        assert rms > 0.0001
        cue_spacing(rec.ffmpeg_bin, out)


if __name__ == "__main__":
    check_capture()
