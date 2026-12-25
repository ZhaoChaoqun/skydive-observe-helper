"""Build one offline replay from a recording bundle or a daily event stream."""
import base64
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile
from urllib.parse import quote

from reducer import reduce_events


# A JSON string can contain both escaped slashes (\/) and Windows separators.
# Consume the file: scheme before matching either form of the path.
_HOME = re.compile(
    r"(?i)(?<![\\/])(?:file:(?:\\*/){2,3})?(?:[a-z]:)?[\\/]+(?:users|home)[\\/]+[^\\/\r\n\"<>|:]+"
)
_DAILY = re.compile(r"events-(\d{8})\.jsonl")
_ESCAPE = str.maketrans({c: "\\u%04x" % ord(c) for c in "<>&\u2028\u2029"})
_MIME = {".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".png": "image/png"}


def _sanitize(value):
    if isinstance(value, str):
        return _HOME.sub("~", value)
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {_sanitize(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _rows(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                # A process may be writing the final line of a live daily log.
                continue
            if not isinstance(event, dict) or not any(event.get(k) for k in ("name", "event", "event_type")):
                continue
            sid = event.get("sid")
            if sid is None or isinstance(sid, (str, int)):
                yield str(sid) if sid is not None else "", event


def _select(source, sid):
    """Resolve a single SID before loading its events; never retain the entire day."""
    if source.is_dir():
        bundle = source / "events.jsonl"
        files = [bundle] if bundle.is_file() else sorted(source.glob("events-*.jsonl"), reverse=True)
    else:
        files = [source]
    for path in files:
        seen = set()
        latest = ""
        for key, _ in _rows(path):
            seen.add(key)
            if key:
                latest = key
        selected = latest if sid is None else sid
        if selected in seen:
            events = [_sanitize(event) for key, event in _rows(path) if key == selected]
            if events:
                return path, selected, events, len(seen) > 1
    raise ValueError("no events for requested SID" if sid is not None else "no replayable events")


def _frames(path, sid, daily, allow_local_media):
    local = path.parent / "frames"
    folders = []
    if re.fullmatch(r"[\w-]+", sid):
        if daily:
            folders.append(path.parent / f"frames-{daily[1]}-{sid}")
        else:
            # A restarted app can reuse the same turn/step names in one video.
            if not local.is_symlink():
                folders.append(local / sid)
            matched = list(path.parent.glob(f"frames-????????-{sid}"))
            if len(matched) == 1:
                folders.extend(matched)
    if allow_local_media:
        folders.append(local)
    for folder in folders:
        if folder.is_dir() and not folder.is_symlink():
            return {p.name: p for p in folder.iterdir() if p.suffix.lower() in _MIME
                    and p.is_file() and not p.is_symlink()}
    return {}


def _size(stream):
    """PNG IHDR or JPEG SOF dimensions. No decoding or external image tools."""
    header = stream.read(24)
    if len(header) == 24 and header.startswith(b"\x89PNG\r\n\x1a\n"):
        return struct.unpack(">II", header[16:24])
    if not header.startswith(b"\xff\xd8"):
        return None, None
    stream.seek(2)
    while stream.read(1) == b"\xff":
        marker = stream.read(1)
        while marker == b"\xff":
            marker = stream.read(1)
        if not marker or marker in (b"\xd9", b"\xda"):
            break
        length = int.from_bytes(stream.read(2), "big")
        if length < 2:
            break
        if 0xC0 <= marker[0] <= 0xCF and marker[0] not in (0xC4, 0xC8, 0xCC):
            sof = stream.read(5)
            if len(sof) == 5:
                height, width = struct.unpack(">HH", sof[1:])
                return width, height
            break
        stream.seek(length - 2, os.SEEK_CUR)
    return None, None


def _relative(path, report):
    try:
        relative = Path(os.path.relpath(path, report.parent)).as_posix()
    except ValueError:  # Different drive letters.
        return None
    # Even a relative URL can contain a private prefix when exporting across homes.
    if _HOME.search("/" + relative):
        return None
    return quote(relative)


def _attach_frames(data, frames, report, portable):
    assets = {}
    for turn in data["turns"]:
        for model in turn["rounds"]:
            for frame in (model.get("frame"), model.get("after")):
                if not frame:
                    continue
                path = frames.get(frame.get("name"))
                if path is None:
                    continue
                if path not in assets:
                    try:
                        src = None if portable else _relative(path, report)
                        with path.open("rb") as stream:
                            width, height = _size(stream)
                            if src is None:
                                stream.seek(0)
                                encoded = base64.b64encode(stream.read()).decode("ascii")
                                src = f"data:{_MIME[path.suffix.lower()]};base64,{encoded}"
                        assets[path] = dict(src=src, width=width, height=height)
                    except OSError:
                        # A missing or unreadable image must not lose the whole replay.
                        continue
                frame.update(assets[path])


def _video_clock(folder, events):
    for name in ("summary.meta.json", "clock-map.json"):
        try:
            meta = json.loads((folder / name).read_bytes())
            epoch = int(meta["video_epoch_host_ns"])
            first = events[0]
            if all(row.get("seq") is not None for row in events):
                first = min(events, key=lambda row: int(row["seq"]))
            return (int(first["mono_ns"]) - epoch) / 1_000_000, "measured"
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
    # A legacy bundle's started_at may be a naive timestamp from a different zone.
    return 0, "estimated"


def _write_report(report, data):
    template = Path(__file__).with_name("template.html").read_text(encoding="utf-8")
    before, marker, after = template.partition("__SKYDIVE_DATA__")
    if not marker:
        raise ValueError("replay template is missing its data island")
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    report.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=report.parent, suffix=".tmp", mode="w",
                                      encoding="utf-8", errors="backslashreplace", delete=False)
    try:
        with tmp:
            tmp.write(before)
            for chunk in encoder.iterencode(data):
                tmp.write(chunk.translate(_ESCAPE))
            tmp.write(after)
        os.replace(tmp.name, report)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def generate(source, out=None, sid=None, portable=False):
    """Write replay.html atomically. Portable reports need no external media."""
    path, selected, events, mixed = _select(Path(source).expanduser().resolve(), sid)
    report = Path(out).expanduser() if out else path.parent / "replay.html"
    report = report.parent.resolve() / report.name
    if report.suffix.lower() not in (".html", ".htm"):
        raise ValueError("output must be an HTML file")
    # A bundle owns its recording across app restarts. In a shared daily
    # directory only SID-qualified media can be associated unambiguously.
    daily = _DAILY.fullmatch(path.name)
    allow_local_media = not (daily and mixed)
    frames = _frames(path, selected, daily, allow_local_media)
    data = reduce_events(events, _sanitize(selected), sorted(frames))
    _attach_frames(data, frames, report, portable)
    if not portable and allow_local_media:
        for name in ("recording.mov", "recording.mp4"):
            video = path.parent / name
            if video.is_file() and not video.is_symlink():
                src = _relative(video, report)
                if src:
                    data["video"] = src
                    data["video_offset_ms"], data["video_clock"] = _video_clock(path.parent, events)
                break
    _write_report(report, data)
    return report
