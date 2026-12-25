"""Reduce a single telemetry stream into turns, model decisions and ordered actions.

All event references are indices into the selected stream, including synthetic
timeline markers. Keep the source events intact: the display owner may differ
from the turn the logger happened to have active at callback time.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections import defaultdict


def number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, int) or math.isfinite(value):
            return value
    return None


def integer(value):
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return 0


def name(e):
    kind = e.get("name") or e.get("event") or e.get("event_type") or ""
    return str(e.get("event_type") if kind == "ws.event" else kind)


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        # Python 3.9 requires 3 or 6 fractional digits, Windows often emits 7.
        value = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
    except (ValueError, OverflowError, OSError):
        return None


def clocks(events):
    """Subtract integer nanoseconds before converting, never mix clock origins."""
    bases = {}
    times = []
    for e in events:
        elapsed = number(e.get("elapsed_ms"))
        kind = name(e)
        # Legacy durations (including skipped warmups) are not session clocks.
        if ((kind == "turn.end" and "seq" not in e)
                or (kind.endswith(".kv_warmup_done") and elapsed == 0)):
            elapsed = None
        clocks = (("mono", number(e.get("mono_ns")), 1_000_000),
                  ("elapsed", elapsed, 1), ("wall", timestamp(e.get("ts")), 1))
        at = None
        for key, value, scale in clocks:
            if value is not None and key in bases:
                start, offset = bases[key]
                at = round((value - start) / scale + offset, 4)
                break
        if not bases and any(v is not None for _, v, _ in clocks):
            at = 0
        for key, value, _ in clocks:
            if value is not None:
                bases.setdefault(key, (value, at or 0))
        times.append(at)
    return times


LIFECYCLE = {
    "session.start": "会话开始", "session.end": "会话结束",
    "voice_session_started": "语音连接启动", "voice_session_stopped": "语音连接停止",
    "transcription.connected": "ASR 已连接", "transcription.disconnected": "ASR 断开",
    "connected": "服务已连接", "disconnected": "服务断开",
    "session.prewarm": "会话预热",
}
VOICE = {
    "voice.speech_started": "开口", "voice.speech_stopped": "最后发声",
    "voice.speech_ended": "最后发声", "vad.utterance_metrics": "VAD",
    "smart_turn.probe": "Smart-Turn", "voice.partial_shadow_eval": "ASR 评估",
    "voice.unacted_coalesced": "合并未执行语音",
    "speculative.start": "投机启动", "speculative.started": "投机启动",
    "speculative.outcome": "投机", "speculative.skipped": "跳过投机",
    "voice.prefetch_frame": "预取画面", "asr.start": "ASR 启动",
    "asr.started": "ASR 启动", "asr.partial": "ASR Partial", "asr.final": "Final ASR",
    "voice.asr_started": "ASR 启动", "voice.asr_final": "Final ASR",
    "transcription.started": "ASR 启动", "transcription.final": "Final ASR",
}
INPUT = {"turn.input", "continuation.input", "llm.request_sent"}
FIRST = {"assistant.first_token", "llm.first_token"}
DONE = {"response.done", "llm.done", "model.turn"}
ACTION = {"tool.call", "tool.exec", "wire.parse_error", "sleep.executed"}
END = {"turn.end", "turn.done", "turn.error"}
INTERRUPT = {"turn.interrupted", "turn.user_interrupted", "response.cancelled", "turn.cancelled"}


def utterances(e):
    ids = e.get("utterance_ids")
    for uid in [e.get("utterance_id")] + (ids if isinstance(ids, list) else []):
        if uid is not None:
            yield str(uid)


def partition(events, times):
    """Resolve explicit identity first, then bounded pre-turn voice clusters."""
    owners, generations, calls, starts = {}, {}, {}, {}
    for i, e in enumerate(events):
        t, k = integer(e.get("turn")), name(e)
        if k in {"turn.start", "user.input"}:
            starts.setdefault(t, i)
            if e.get("generation") is not None:
                generations[str(e["generation"])] = t
            for uid in utterances(e):
                owners.setdefault(uid, t)
        if k in INPUT | {"response.created"} and e.get("call_id") is not None:
            calls.setdefault(str(e["call_id"]), t)

    # A new recording or a text turn must never steal pending speech.
    next_voice, upcoming = None, {}
    for i in reversed(range(len(events))):
        e = events[i]
        if name(e) in {"voice_session_started", "voice_session_stopped", "session.start"}:
            next_voice = None
        if starts.get(integer(e.get("turn"))) == i:
            is_voice = e.get("source") != "text" and e.get("from_voice") is not False
            next_voice = integer(e.get("turn")) if is_voice else None
        upcoming[i] = next_voice

    rows, lifecycle, inferred, closed = defaultdict(list), [], set(), set()
    for i, e in enumerate(events):
        k = name(e)
        original = integer(e.get("turn"))
        t = calls.get(str(e.get("call_id")), generations.get(str(e.get("generation")), original))
        post_barge = (k == "turn.interrupted" and e.get("reason") == "voice_barge_in"
                      and (not original or original in closed))
        if k in LIFECYCLE or k.endswith((".prewarm_done", ".kv_warmup_done")):
            if not k.endswith(".kv_warmup_done") or e.get("skipped_reason") is None:
                lifecycle.append(dict(event=i, at_ms=times[i], label=LIFECYCLE.get(k, "预热")))
            continue
        if k in VOICE or post_barge:
            explicit = next((owners[u] for u in utterances(e) if u in owners), None)
            if explicit is not None:
                t = explicit
            elif upcoming[i] is not None and upcoming[i] > original and not (
                k == "speculative.outcome" and e.get("hit") is True
                and original in starts and original not in closed
            ):
                t = upcoming[i]
                inferred.add(i)
            elif original in closed or original not in starts:
                lifecycle.append(dict(event=i, at_ms=times[i], label=VOICE.get(k, k)))
                continue
        elif k in INTERRUPT and (t in closed or not t):
            lifecycle.append(dict(event=i, at_ms=times[i], label=str(e.get("reason") or k)))
            continue
        if k in END:
            closed.add(t)
        if t in starts or (t > 0 and (k in INPUT | ACTION | FIRST | DONE or k.startswith("assistant."))):
            rows[t].append(i)
        elif k.endswith("error") or e.get("ok") is False:
            lifecycle.append(dict(event=i, at_ms=times[i], label=str(e.get("error") or k)))
    return sorted(rows.items(), key=lambda pair: starts.get(pair[0], pair[1][0])), inferred, lifecycle


def voice_lane(turn, events, times, inferred):
    lane = turn["voice"]
    for i in turn["events"]:
        e, at = events[i], times[i]
        k = name(e)
        evidence = "◇推断" if i in inferred else "实测"

        def add(label, detail="", when=at, confidence=evidence):
            lane.append(dict(event=i, label=label, detail=detail, at_ms=when, evidence=confidence))

        if k == "turn.start" and turn["source"] == "voice":
            for key, title in (("speech_end", "最后发声"), ("stt_final", "Final ASR")):
                wall, point = timestamp(e.get("ts")), timestamp(e.get(key))
                if point is not None:
                    moment = round(at + point - wall, 3) if at is not None and wall is not None else None
                    add(title, str(e[key]), moment)
                    if key == "speech_end":
                        turn["speech_end_ms"] = moment
            add("触发 Turn")
        elif k == "turn.interrupted" and i in inferred:
            add("语音插入", "voice_barge_in")
        elif k in VOICE:
            label = VOICE[k]
            detail = str(e.get("reason") or e.get("text") or "")
            if label == "最后发声":
                turn.update(speech_end_ms=at, speech_end_estimated=False)
            elif k == "voice.unacted_coalesced" and "fragment_count" in e:
                detail = f"{e['fragment_count']} 段"
            elif k == "smart_turn.probe":
                probability = number(e.get("prob", e.get("smart_turn_prob")))
                detail = str(e.get("decision", ""))
                if probability is not None:
                    detail += f" {probability:.1%}"
            elif k == "vad.utterance_metrics":
                detail = " · ".join(f"{title} {e[key]} ms" for key, title in (
                    ("duration_ms", "语音段"), ("trailing_silence_ms", "尾静音"),
                    ("endpoint_latency_ms", "端点")) if key in e)
            elif k == "speculative.outcome":
                label += " Hit" if e.get("hit") else " Miss"
                if "head_start_ms" in e:
                    detail += f" 提前 {e['head_start_ms']} ms"
            elif k == "voice.partial_shadow_eval":
                detail = " · ".join(f"{title} {e[key]} ms" for key, title in (
                    ("last_voiced_to_final_ms", "最后发声 → Final"),
                    ("commit_to_final_ms", "Commit → Final"),
                    ("speculative_lead_ms", "投机提前量")) if key in e)
                lag = number(e.get("last_voiced_to_final_ms"))
                if at is not None and lag is not None and turn.get("speech_end_ms") is None:
                    turn.update(speech_end_ms=round(at - lag, 4), speech_end_estimated=True)
                    add("最后发声", "按评估时间回推", turn["speech_end_ms"], "≈推算")
            add(label, detail)
    lane.sort(key=lambda v: v["at_ms"] if v["at_ms"] is not None else float("inf"))


ARROWS = {"left": "←", "down": "↓", "up": "↑", "right": "→"}
VISUAL = re.compile(r"^\s*(?:ink\s+text\d*|label)\b[^:\n]*:\s*(.*)$", re.I)
GESTURE = re.compile(r"^ink\s+pen\s+(down|move|up)\b")
POINT = re.compile(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def key_summary(actions):
    keys = [a["text"].removeprefix("press ").strip() for a in actions]
    keys = [ARROWS.get(key, key) for key in keys]
    n = len(keys)
    for size in range(1, min(n // 2, 32) + 1):
        if n % size == 0 and keys[:size] * (n // size) == keys:
            return f"按键 ×{n} · ({' '.join(keys[:size])}) ×{n // size}"
    sequence = keys if n <= 12 else keys[:6] + ["…"] + keys[-4:]
    return f"按键 ×{n} · {' '.join(sequence)}"


def action(e, i, at):
    raw = str(e.get("raw_line") or e.get("command") or e.get("tool") or name(e))
    tool = str(e.get("tool") or e.get("tool_name") or (raw.split() or [""])[0])
    args = e.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            args = None
    if isinstance(args, dict):
        raw = str(e.get("raw_line") or args.get("rawLine") or raw)
        if raw == "press" and args.get("keyToken"):
            raw += " " + str(args["keyToken"])
    a = dict(event=i, at_ms=at, step=e.get("step"), tool=tool, text=raw, ok=e.get("ok"),
             duration_ms=number(e.get("duration_ms", e.get("tool_exec_ms"))))
    if name(e) in {"wire.parse_error", "turn.error"} or e.get("ok") is False or e.get("error"):
        message = e.get("error") or e.get("summary") or "执行失败"
        if isinstance(message, str) and message.startswith("{"):
            try:
                detail = json.loads(message)
                if isinstance(detail, dict):
                    message = detail.get("error") or detail.get("code") or message
            except (ValueError, RecursionError):
                pass
        a.update(ok=False, error=str(message))
    if name(e) == "sleep.executed":
        a.update(tool="sleep", text=f"等待 {e.get('actual_ms', '—')} ms · {e.get('exit_reason', '')}",
                 duration_ms=number(e.get("actual_ms")))
    point = args.get("point") if isinstance(args, dict) else None
    match = POINT.search(raw) if tool in {"move", "click", "ink", "label", "circle"} else None
    if isinstance(point, dict):
        if not point.get("relativeX") and not point.get("relativeY"):
            a.update(x=number(point.get("x")), y=number(point.get("y")))
    elif match:
        a.update(x=number(float(match[1])), y=number(float(match[2])))
    return a


def describe(a):
    """Keep generated descriptions separate from the actual model output."""
    line = a["text"]
    cmd, _, args = line.partition(" ")
    labels = {"move": "移动到", "click": "点击", "hotkey": "快捷键", "open_app": "打开应用",
              "text": "输入", "see_screen": "查看屏幕", "wait": "等待", "clear": "清除",
              "scroll": "滚动", "stop": "结束", "drag": "拖动", "hangup": "挂断"}
    if cmd == "sleep":
        return line.split(" · ", 1)[1] if " · " in line else f"等待 {args} ms"
    if VISUAL.match(line):
        return "显示文字"
    shapes = {"circle": "圆形", "rect": "矩形", "pen": "笔画", "polyline": "折线", "line": "直线"}
    if cmd in shapes:
        return "绘制" + shapes[cmd]
    if cmd in labels:
        return (labels[cmd] + " " + args).rstrip()
    return line


def compress(indices, events, times):
    """Group only contiguous successful actions. Each action keeps its source row."""
    groups = []
    app = pen = None
    for i in indices:
        e = events[i]
        k = name(e)
        if k not in ACTION | INTERRUPT and k not in {"app.changed", "app.switch", "turn.error"}:
            if issue(e):
                app = pen = None
            continue
        a = action(e, i, times[i])
        current = (e.get("frontmost_app") or e.get("app"), e.get("bundle_id"))
        last = groups[-1] if groups and current == app else None
        app = current
        stroke = GESTURE.match(a["text"])
        if k in INTERRUPT or e.get("exit_reason") == "cancelled":
            kind = "interrupt"
            if k in INTERRUPT:
                a["text"] = str(e.get("reason") or k)
        elif a["ok"] is False or k == "turn.error":
            kind = "error"
        elif k == "sleep.executed":
            kind = "wait"
        elif a["tool"] == "sleep" and groups and groups[-1]["kind"] == "wait":
            # The execution observation and tool receipt are one wait, not two calls.
            wait = groups.pop()["actions"][0]
            a["text"] += " · " + wait["text"]
            a["wait_event"] = wait["event"]
            kind = "action"
        elif a["tool"] == "press":
            kind = "press"
            if last and last["kind"] == kind:
                last["actions"].append(a)
                continue
        elif stroke:
            kind = "ink"
            if pen and last is pen and stroke[1] != "down":
                pen["actions"].append(a)
                if stroke[1] == "up":
                    pen = None
                continue
        else:
            kind = "action"
        group = dict(kind=kind, actions=[a], summary=describe(a))
        groups.append(group)
        pen = group if kind == "ink" and stroke[1] == "down" else None
    for g in groups:
        items = g["actions"]
        if g["kind"] == "press":
            g["summary"] = key_summary(items)
        elif g["kind"] == "ink":
            complete = items[0]["text"].startswith("ink pen down") and items[-1]["text"].startswith("ink pen up")
            g["summary"] = ("画笔 1 笔" if complete else "不完整笔画") + f" · {len(items)} 条指令"
        elif g["kind"] == "error":
            g["summary"] += " · " + str(items[0].get("error") or "失败")
        if all(a["ok"] is True for a in items):
            g["summary"] = "✓ " + g["summary"]
    return groups


def split_rounds(indices, events):
    """Keep a stream open for late actions until a new decision starts.

    Explicit call identity always wins. Without IDs, response.created is the
    legacy continuation boundary, not response.done or the end of the Wire.
    """
    rounds, calls, numbers = [], {}, {}
    active = None
    pending = []
    zero_based = any(events[i].get("round") == 0 and name(events[i]) in INPUT for i in indices)
    for i in indices:
        e = events[i]
        k = name(e)
        if k in VOICE or k in {"turn.start", "user.input", "turn.end", "turn.done"}:
            continue
        if k.endswith("image_watermark_pruned") and not e.get("call_id"):
            pending.append(i)
            continue
        cid = str(e["call_id"]) if e.get("call_id") is not None else ""
        n = integer(e.get("round")) + int(zero_based) if e.get("round") is not None else 0
        if k == "model.turn":
            n = n or integer(e.get("step"))
        target = calls.get(cid) if cid else None
        if not target and n and n in numbers:
            other = numbers[n]
            if (not cid or not other["call_id"]) and not (
                k in INPUT | {"model.turn", "response.created"} and k in other["seen"]
            ):
                target = other
        if not target:
            seen = active["seen"] if active else set()
            new = not active or (cid and active["call_id"] and cid != active["call_id"])
            new = new or (n and active and numbers.get(n) is not active)
            if k in INPUT:
                # Transport send and its input metadata can describe the same call.
                new = new or k in seen or bool(seen & (DONE | {"response.created", "assistant.reply"}))
                if k == "continuation.input" and "turn.input" in seen:
                    new = True
            elif k == "response.created":
                new = new or bool(seen & (DONE | {"response.created", "assistant.reply", "assistant.raw_wire"}))
            elif k in FIRST | {"assistant.raw_wire", "assistant.reply", "model.turn"}:
                new = new or k in seen or (k in FIRST and bool(seen & DONE))
            if new:
                if not (k in INPUT | FIRST | DONE | ACTION or k.endswith(".usage")
                        or k in {"response.created", "assistant.raw_wire", "assistant.reply"}):
                    continue
                active = dict(round=len(rounds) + 1, call_id=cid, events=[], seen=set())
                rounds.append(active)
                numbers[n or active["round"]] = active
            target = active
        if cid:
            target["call_id"] = cid
            calls[cid] = target
        if pending and (k in INPUT or k == "response.created"):
            target["events"].extend(pending)
            pending = []
        target["events"].append(i)
        target["seen"].add(k)
    if active:
        active["events"].extend(pending)
    return rounds


def span(start, end):
    return round(end - start, 4) if start is not None and end is not None and end >= start else None


def issue(e):
    k = name(e)
    if (k in INTERRUPT or k.endswith(("error", ".failed")) or e.get("ok") is False
            or e.get("exit_reason") == "cancelled" or e.get("error")):
        return str(e.get("error") or e.get("reason") or e.get("summary") or e.get("exit_reason") or k)
    return None


def finish_round(r, events, times):
    ids = r["events"]
    seen = r.pop("seen")
    r.update(reason="首次请求" if r["round"] == 1 else "续跑", status="pending",
             narration="", visual=[], wire="", truncated=False, issues=[], estimated=False,
             at_ms=None, created_ms=None, done_ms=None, first_ms=None, duration_ms=None,
             ttft_ms=None, ttfb_ms=None, input_tokens=None, cached_tokens=None,
             output_tokens=None, cache_pct=None)
    for i in ids:
        e, at = events[i], times[i]
        k = name(e)
        if k in INPUT:
            # An adopted speculative response can predate its turn.input record.
            if k == "llm.request_sent" or (r["at_ms"] is None and not e.get("speculative")):
                r["at_ms"] = at
            if e.get("speculative"):
                r["reason"] = "投机请求"
            reason = e.get("trigger_reason") or e.get("continuation_reason") or e.get("reason")
            if reason:
                r["reason"] = str(reason)
        elif k == "response.created":
            r["created_ms"] = at
        elif k in FIRST or (k == "protocol.ab_timing" and e.get("stage") == "first_token"):
            if r["first_ms"] is None:
                r["first_ms"] = at
            ttft = number(e.get("first_token_ms", e.get("ttft_ms")))
            if ttft is not None:
                r["ttft_ms"] = ttft
        elif k in DONE:
            r.update(done_ms=at, status=str(e.get("status") or "completed"))
            if k == "model.turn":
                r["duration_ms"] = number(e.get("model_ms"))
                r["ttfb_ms"] = number(e.get("ttfb_ms"))
                if at is not None and r["duration_ms"] is not None and r["at_ms"] is None:
                    r.update(at_ms=round(at - r["duration_ms"], 4), estimated=True)
        if k.endswith(".usage") or k == "model.turn":
            for key in ("input_tokens", "cached_tokens", "output_tokens"):
                if number(e.get(key)) is not None:
                    r[key] = e[key]
        if k.endswith("image_watermark_pruned"):
            r["cache_warning"] = f"缓存断崖提醒 · 图像裁剪 {e.get('pruned_count', '—')} 张"
        if k in {"assistant.raw_wire", "model.turn", "wire.parse_error"}:
            wire = e.get("raw") or e.get("raw_wire")
            if wire and (k != "wire.parse_error" or not r["wire"]):
                r["wire"] = str(wire)
                r["truncated"] = bool(e.get("truncated") or integer(e.get("chars")) > len(str(wire)))
        if k == "assistant.reply":
            r["narration"] = str(e.get("text") or "")
        if k == "response.failed":
            r["status"] = "failed"
        if k == "response.cancelled":
            r["status"] = "cancelled"
        if k not in ACTION | INTERRUPT | {"turn.error", "error"} and issue(e):
            r["issues"].append(issue(e))
    if r["status"] == "pending":
        r["status"] = "reply" if seen & {"assistant.raw_wire", "assistant.reply"} else "incomplete"
    if (r["narration"].strip() == r["wire"].strip()
            or (len(r["narration"]) == 1200 and r["wire"].startswith(r["narration"]))):
        r["narration"] = ""
    if r["at_ms"] is None and r["ttft_ms"] is not None and r["first_ms"] is not None:
        r.update(at_ms=round(r["first_ms"] - r["ttft_ms"], 4), estimated=True)
    if r["duration_ms"] is None:
        r["duration_ms"] = span(r["at_ms"], r["done_ms"])
    if r["ttft_ms"] is None:
        r["ttft_ms"] = span(r["at_ms"], r["first_ms"])
    if r["input_tokens"] and r["cached_tokens"] is not None:
        r["cache_pct"] = round(100 * r["cached_tokens"] / r["input_tokens"], 2)
    r["groups"] = compress(ids, events, times)
    for line in r["wire"].splitlines() or [a["text"] for g in r["groups"] for a in g["actions"]]:
        match = VISUAL.match(line)
        if match:
            r["visual"].append(match[1])


FRAME = re.compile(r"t(\d+)[_-]s(\d+)[_-].+\.(?:jpg|jpeg|png)$", re.I)


def frame_info(filename, binding, reference):
    return dict(name=re.split(r"[/\\]", str(filename))[-1], binding=binding,
                picture_w=reference.get("picture_w", reference.get("width")),
                picture_h=reference.get("picture_h", reference.get("height")))


def bind_frames(turn, events, candidates):
    """A screenshot following an action is not proof it was sent to a model."""
    previous = None
    capture = next((events[i] for i in turn["events"] if name(events[i]) == "capture.initial"), {})
    for r in turn["rounds"]:
        source = previous.get("frame", {}) if previous else capture
        reuse = False
        if not previous and capture.get("screenshot"):
            r["frame"] = frame_info(capture["screenshot"], "◇ 候选推断", capture)
        for i in r["events"]:
            e = events[i]
            k = name(e)
            if k in INPUT | {"model.turn"}:
                source = {**source, **e}
                reuse = reuse or e.get("images_count") == 0 or e.get("images_added") == 0 or e.get("reused_frame")
                if e.get("screenshot"):
                    r["frame"] = frame_info(e["screenshot"], "✓ 模型输入", source)
            if e.get("decision_frame"):
                r["frame"] = frame_info(e["decision_frame"], "✓ 模型输入", source)
            if k in {"tool.call", "tool.exec"}:
                after = e.get("result_frame") or e.get("screenshot")
                candidate = candidates.get((turn["turn"], integer(e.get("step"))))
                if after:
                    r["after"] = frame_info(after, "操作后截图", source)
                elif candidate and integer(e.get("step")) > 0:
                    r["after"] = frame_info(candidate, "◇ 候选推断", source)
        if not r.get("frame"):
            if reuse and previous and previous.get("frame"):
                r["frame"] = dict(previous["frame"], binding="沿用上帧")
            elif not reuse and previous and previous.get("after"):
                r["frame"] = dict(previous["after"], binding="◇ 候选推断")
            elif not previous and candidates.get((turn["turn"], 0)):
                r["frame"] = frame_info(candidates[(turn["turn"], 0)], "◇ 候选推断", source)
        if previous and r.get("frame") and "after" not in previous and not reuse:
            previous["after"] = dict(r["frame"], binding="下一轮输入")
        previous = r


def make_turn(t, indices, events, times, inferred):
    start = next((i for i in indices if name(events[i]) == "turn.start"), indices[0])
    e = events[start]
    prompt = str(e.get("prompt") or e.get("user_input") or "")
    voice = e.get("from_voice") or any(name(events[i]) in VOICE for i in indices)
    source = e.get("source") or ("voice" if voice else "text")
    turn = dict(turn=t, text=prompt, source=source, at_ms=times[start], duration_ms=None,
                status="incomplete", events=indices, issues=[], voice=[], rounds=[])
    for i in indices:
        e = events[i]
        k = name(e)
        if k == "user.input" and e.get("is_final", True):
            turn["text"] = str(e.get("text") or e.get("prompt") or prompt)
            if prompt and prompt != turn["text"]:
                turn["effective_prompt"] = prompt
        if k in END:
            turn["duration_ms"] = number(e.get("turn_done_ms", e.get("duration_ms")))
            if turn["duration_ms"] is None and k == "turn.end" and "seq" not in e:
                turn["duration_ms"] = number(e.get("elapsed_ms"))
            if turn["duration_ms"] is None:
                turn["duration_ms"] = span(turn["at_ms"], times[i])
            if e.get("interrupted"):
                turn["status"] = "interrupted"
            elif k == "turn.error":
                turn["status"] = "error"
            else:
                turn["status"] = str(e.get("status") or ("completed" if e.get("completed") else
                                                        e.get("stop_reason") or "incomplete"))
            if e.get("stop_reason") and e.get("stop_reason") != "completed":
                turn["issues"].append(str(e["stop_reason"]))
        if k in INTERRUPT and i not in inferred:
            turn["status"] = "interrupted"
        if (k in {"turn.error", "error", "response.failed", "response.cancelled"}
                or (k in INTERRUPT and i not in inferred and not turn["issues"])) and issue(e):
            turn["issues"].append(issue(e))
    voice_lane(turn, events, times, inferred)
    rounds = split_rounds([i for i in indices if i not in inferred], events)
    for r in rounds:
        if not (r["seen"] & (FIRST | DONE | ACTION | {"response.created", "assistant.raw_wire",
                                                     "assistant.reply"}) or
                any(k.endswith(".usage") for k in r["seen"])):
            i = r["events"][0]
            turn["voice"].append(dict(event=i, label="LLM 请求", detail="未收到回复",
                                      at_ms=times[i], evidence="实测"))
            continue
        finish_round(r, events, times)
        turn["rounds"].append(r)
    if turn["rounds"]:
        last = turn["rounds"][-1]
        for i in indices:
            if name(events[i]) == "turn.done" and events[i].get("final_say"):
                last["narration"] = str(events[i]["final_say"])
    return turn


def reduce_events(events, sid, frame_names=()):
    events = [e for e in events if str(e.get("sid") if e.get("sid") is not None else "") == sid]
    if events and all(isinstance(e.get("seq"), int) for e in events):
        events.sort(key=lambda e: e["seq"])
    times = clocks(events)
    rows, inferred, lifecycle = partition(events, times)
    candidates = {}
    for filename in frame_names:
        match = FRAME.fullmatch(filename)
        if match:
            key = (int(match[1]), int(match[2]))
            candidates[key] = filename if key not in candidates else None
    turns = []
    previous_pct = None
    for t, indices in rows:
        turn = make_turn(t, indices, events, times, inferred)
        bind_frames(turn, events, candidates)
        for r in turn["rounds"]:
            pct = r["cache_pct"]
            if pct is not None:
                if previous_pct is not None and previous_pct - pct >= 30:
                    warning = f"缓存断崖提醒 · {previous_pct:.1f}% → {pct:.1f}%"
                    if r.get("cache_warning"):
                        warning += " · " + r["cache_warning"].split(" · ")[-1]
                    r["cache_warning"] = warning
                previous_pct = pct
        turns.append(turn)
    return dict(sid=sid, duration_ms=max((v for v in times if v is not None), default=None),
                events=events, turns=turns, lifecycle=lifecycle)
