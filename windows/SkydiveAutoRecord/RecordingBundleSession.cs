using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace SkydiveAutoRecord;

internal sealed record RecordingSessionSummary(
    string BundleDir,
    string VideoPath,
    long VideoBytes,
    int FramesEncoded,
    int EventCount,
    int TurnCount,
    int ToolCallCount,
    int WireParseErrorCount,
    int FramesCopied,
    bool ReplayCopied,
    double DurationSec,
    string Reason);

/// <summary>
/// Manages one automatic Copilot Skydive recording + telemetry archive bundle:
///   Desktop/copilot-skydive-logs/copilot-auto-<sid>-<YYYYMMDD-HHMMSS>/
///     recording.mp4
///     events.jsonl
///     frames/*.jpg
///     replay.html (if present)
///     summary.meta.json
///     summary.md
/// </summary>
internal sealed class RecordingBundleSession
{
    private static readonly UTF8Encoding Utf8NoBom = new(encoderShouldEmitUTF8Identifier: false);
    private static readonly JsonSerializerOptions PrettyJsonOptions = new()
    {
        WriteIndented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    private readonly string _outRoot;
    private readonly string _telemetryDir;
    private readonly int _display;
    private readonly int _fps;
    private readonly bool _withMic;
    private readonly bool _showClicks;
    private readonly string _triggerSource;
    private readonly Func<string, ScreenVideoRecorder?>? _recorderFactory;

    private readonly DateTimeOffset _startedAt;
    private readonly long _startTick;
    private long _lastActivityTick;
    private long _lastTurnEndTick;
    private ScreenVideoRecorder? _recorder;

    private readonly List<string> _rawEventLines = [];
    private readonly List<TelemetryEvent> _events = [];
    private readonly HashSet<string> _seenSids = new(StringComparer.Ordinal);

    public RecordingBundleSession(
        string sid,
        string outRoot,
        string telemetryDir,
        int display,
        int fps,
        bool withMic,
        bool showClicks,
        string triggerSource,
        Func<string, ScreenVideoRecorder?>? recorderFactory = null)
    {
        Sid = string.IsNullOrWhiteSpace(sid) ? "copilot" : sid;
        _outRoot = Path.GetFullPath(outRoot);
        _telemetryDir = Path.GetFullPath(telemetryDir);
        _display = display;
        _fps = fps;
        _withMic = withMic;
        _showClicks = showClicks;
        _triggerSource = triggerSource;
        _recorderFactory = recorderFactory;

        _startedAt = DateTimeOffset.Now;
        _startTick = Stopwatch.GetTimestamp();
        _lastActivityTick = _startTick;
        _lastTurnEndTick = 0;
        TurnActive = true;
        VoiceActive = false;

        string safeSid = SanitizeSid(Sid);
        Slug = $"copilot-auto-{safeSid}-{_startedAt.ToString("yyyyMMdd-HHmmss", CultureInfo.InvariantCulture)}";
        BundleDir = Path.Combine(_outRoot, Slug);
        VideoPath = Path.Combine(BundleDir, "recording.mp4");
        EventsPath = Path.Combine(BundleDir, "events.jsonl");
        FramesDir = Path.Combine(BundleDir, "frames");
        ReplayDestPath = Path.Combine(BundleDir, "replay.html");
        MetaPath = Path.Combine(BundleDir, "summary.meta.json");
        MarkdownPath = Path.Combine(BundleDir, "summary.md");

        _seenSids.Add(Sid);
    }

    public string Sid { get; }
    public string Slug { get; }
    public string BundleDir { get; }
    public string VideoPath { get; }
    public string EventsPath { get; }
    public string FramesDir { get; }
    public string ReplayDestPath { get; }
    public string MetaPath { get; }
    public string MarkdownPath { get; }

    public bool TurnActive { get; private set; }
    public bool VoiceActive { get; private set; }

    public double IdleSeconds => Stopwatch.GetElapsedTime(_lastActivityTick).TotalSeconds;
    public double SecondsSinceTurnEnd => _lastTurnEndTick > 0
        ? Stopwatch.GetElapsedTime(_lastTurnEndTick).TotalSeconds
        : 0.0;
    public bool HasTurnEnded => _lastTurnEndTick > 0 && !TurnActive && !VoiceActive;

    public bool IsRecorderAlive => _recorder is null || _recorder.IsAlive;

    public void Start()
    {
        Directory.CreateDirectory(BundleDir);
        _recorder = _recorderFactory is not null
            ? _recorderFactory(VideoPath)
            : new ScreenVideoRecorder(VideoPath, _display, _fps, _withMic, _showClicks);

        _recorder?.Start();

        DaemonLogger.Info(
            $"COPILOT SESSION START [{_triggerSource}] sid={Sid} display={_display} fps={_fps} " +
            $"mic={_withMic} clicks={_showClicks} -> {BundleDir}");
    }

    public void RecordEvent(TelemetryEvent evt)
    {
        _rawEventLines.Add(evt.RawLine);
        _events.Add(evt);

        if (!string.IsNullOrWhiteSpace(evt.SessionId))
            _seenSids.Add(evt.SessionId);

        long nowTick = Stopwatch.GetTimestamp();
        string name = evt.EventName;

        if (TelemetryClassifier.IsActivityKeepAlive(name))
        {
            _lastActivityTick = nowTick;
        }

        if (name == "voice_session_started")
        {
            VoiceActive = true;
            TurnActive = true;
            _lastTurnEndTick = 0;
        }
        else if (name == "voice_session_stopped")
        {
            VoiceActive = false;
            TurnActive = false;
            _lastTurnEndTick = nowTick;
            _lastActivityTick = nowTick;
        }
        else if (name is "turn.start" or "user.input" or "voice.prefetch_frame")
        {
            TurnActive = true;
            _lastTurnEndTick = 0;
        }
        else if (TelemetryClassifier.IsTurnEndSignal(name))
        {
            _lastActivityTick = nowTick;
            bool isContinuationInterrupt =
                TelemetryClassifier.IsContinuationInterruptReason(evt.Reason) ||
                TelemetryClassifier.IsContinuationInterruptReason(evt.StopReason);

            if (isContinuationInterrupt)
            {
                // User barged in or immediately started a follow-up turn; keep session hot!
                TurnActive = true;
                _lastTurnEndTick = 0;
            }
            else
            {
                TurnActive = false;
                _lastTurnEndTick = nowTick;
            }
        }
    }

    public RecordingSessionSummary Stop(string reason)
    {
        DateTimeOffset endedAt = DateTimeOffset.Now;
        double durationSec = Math.Max(0.0, Stopwatch.GetElapsedTime(_startTick).TotalSeconds);

        RecorderStopResult? recResult = null;
        if (_recorder is not null)
        {
            try
            {
                recResult = _recorder.Stop();
            }
            catch (Exception ex)
            {
                recResult = new RecorderStopResult(false, 0, 0, 0, false, null, ex.Message);
            }
            finally
            {
                _recorder.Dispose();
                _recorder = null;
            }
        }

        if (!string.IsNullOrEmpty(recResult?.Warning))
            DaemonLogger.Warn($"Recorder warning: {recResult.Warning}");
        if (!string.IsNullOrEmpty(recResult?.Error))
            DaemonLogger.Warn($"Recorder error: {recResult.Error}");

        Directory.CreateDirectory(BundleDir);
        if (_rawEventLines.Count > 0)
        {
            File.WriteAllText(EventsPath, string.Join("\n", _rawEventLines) + "\n", Utf8NoBom);
        }

        List<string> copiedFrames = CopyMatchingFrames(endedAt);
        bool replayCopied = CopyMatchingReplayHtml();
        long videoBytes = File.Exists(VideoPath) ? new FileInfo(VideoPath).Length : 0;

        var prompts = new List<string>();
        var frontmostApps = new SortedSet<string>(StringComparer.Ordinal);
        var distinctTurns = new HashSet<int>();
        int turnStartCount = 0;
        int toolCallCount = 0;
        int wireParseErrorCount = 0;
        int modelTurnCount = 0;

        foreach (var e in _events)
        {
            if (e.EventName is "turn.start" or "user.input")
            {
                turnStartCount++;
                if (!string.IsNullOrWhiteSpace(e.Prompt))
                    prompts.Add(e.Prompt);
            }
            if (e.Turn is { } t && t > 0)
                distinctTurns.Add(t);
            if (TelemetryClassifier.IsToolCallEvent(e.EventName))
                toolCallCount++;
            if (e.EventName == "wire.parse_error")
                wireParseErrorCount++;
            if (e.EventName is "model.turn" or "assistant.raw_wire")
                modelTurnCount++;
            if (!string.IsNullOrWhiteSpace(e.AppName))
                frontmostApps.Add(e.AppName);
        }

        int turnCount = Math.Max(turnStartCount, distinctTurns.Count);
        var sortedSids = _seenSids.OrderBy(static s => s, StringComparer.Ordinal).ToArray();
        var sortedApps = frontmostApps.ToArray();

        var meta = new Dictionary<string, object?>
        {
            ["app"] = "CopilotSkydive",
            ["platform"] = "windows",
            ["sid"] = Sid,
            ["sids"] = sortedSids,
            ["trigger_source"] = _triggerSource,
            ["reason"] = reason,
            ["started_at"] = _startedAt.ToString("O"),
            ["ended_at"] = endedAt.ToString("O"),
            ["duration_sec"] = Math.Round(durationSec, 2),
            ["display"] = _display,
            ["fps"] = _fps,
            ["with_mic"] = _withMic,
            ["mic_active"] = recResult?.MicActive ?? false,
            ["show_clicks"] = _showClicks,
            ["bundle_dir"] = BundleDir,
            ["video_path"] = VideoPath,
            ["video_bytes"] = videoBytes,
            ["frames_encoded"] = recResult?.FramesEncoded ?? 0,
            ["video_width"] = recResult?.Width ?? 0,
            ["video_height"] = recResult?.Height ?? 0,
            ["recorder_warning"] = recResult?.Warning,
            ["recorder_error"] = recResult?.Error,
            ["event_count"] = _events.Count,
            ["turn_count"] = turnCount,
            ["tool_call_count"] = toolCallCount,
            ["model_turn_count"] = modelTurnCount,
            ["wire_parse_error_count"] = wireParseErrorCount,
            ["frames_copied"] = copiedFrames.Count,
            ["replay_copied"] = replayCopied,
            ["frontmost_apps"] = sortedApps,
            ["prompts"] = prompts
        };

        string metaJson = JsonSerializer.Serialize(meta, PrettyJsonOptions);
        File.WriteAllText(MetaPath, metaJson + "\n", Utf8NoBom);

        double sizeMb = videoBytes / (1024.0 * 1024.0);
        var md = new StringBuilder();
        md.AppendLine($"# Copilot Skydive 自动录屏归档 — SID `{Sid}`");
        md.AppendLine();
        md.AppendLine($"- 归档目录：`{BundleDir}`");
        md.AppendLine(string.Create(
            CultureInfo.InvariantCulture,
            $"- 视频文件：`{VideoPath}`（{sizeMb:0.00} MB，{recResult?.Width ?? 0}x{recResult?.Height ?? 0} @ {_fps}fps，已编码 {recResult?.FramesEncoded ?? 0} 帧）"));
        md.AppendLine($"- 触发源：`{_triggerSource}` | 结束原因：`{reason}`");
        md.AppendLine(string.Create(
            CultureInfo.InvariantCulture,
            $"- 时间：{_startedAt:O} → {endedAt:O}（耗时 {Math.Round(durationSec, 2):0.00}s）"));
        md.AppendLine($"- 轮次与事件：{turnCount} 轮 / {_events.Count} 条事件（`tool.exec`/`tool.call`: {toolCallCount}，`model.turn`: {modelTurnCount}，`wire.parse_error`: {wireParseErrorCount}）");
        md.AppendLine($"- 归档截帧：{copiedFrames.Count} 张（`frames/`） | HTML 回放：{(replayCopied ? "`replay.html`" : "未找到")}");
        md.AppendLine($"- 前台应用：{(sortedApps.Length > 0 ? string.Join(", ", sortedApps) : "未记录")}");
        md.AppendLine();
        md.AppendLine("## 本轮用户输入");
        if (prompts.Count > 0)
        {
            foreach (string p in prompts)
                md.AppendLine($"- {p}");
        }
        else
        {
            md.AppendLine("- （无文本提示或已开启脱敏）");
        }

        File.WriteAllText(MarkdownPath, md.ToString(), Utf8NoBom);

        DaemonLogger.Info(string.Create(
            CultureInfo.InvariantCulture,
            $"COPILOT SESSION STOP  sid={Sid} dur={durationSec:F1}s video={sizeMb:F2}MB " +
            $"frames_enc={recResult?.FramesEncoded ?? 0} events={_events.Count} turns={turnCount} " +
            $"tools={toolCallCount} frames_copied={copiedFrames.Count} replay={replayCopied} reason={reason}"));

        return new RecordingSessionSummary(
            BundleDir: BundleDir,
            VideoPath: VideoPath,
            VideoBytes: videoBytes,
            FramesEncoded: recResult?.FramesEncoded ?? 0,
            EventCount: _events.Count,
            TurnCount: turnCount,
            ToolCallCount: toolCallCount,
            WireParseErrorCount: wireParseErrorCount,
            FramesCopied: copiedFrames.Count,
            ReplayCopied: replayCopied,
            DurationSec: Math.Round(durationSec, 2),
            Reason: reason);
    }

    private List<string> CopyMatchingFrames(DateTimeOffset endedAt)
    {
        var copied = new List<string>();
        if (!Directory.Exists(_telemetryDir))
            return copied;

        var wantedNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var evt in _events)
        {
            if (!string.IsNullOrWhiteSpace(evt.Screenshot))
                wantedNames.Add(evt.Screenshot);
        }

        var candidateDirs = new List<string>();
        foreach (string sid in _seenSids)
        {
            try
            {
                foreach (string d in Directory.GetDirectories(_telemetryDir, $"frames-*-{sid}"))
                {
                    if (!candidateDirs.Contains(d, StringComparer.OrdinalIgnoreCase))
                        candidateDirs.Add(d);
                }
            }
            catch
            {
                // Best-effort discovery.
            }
        }

        if (candidateDirs.Count == 0)
            return copied;

        candidateDirs.Sort(StringComparer.OrdinalIgnoreCase);
        Directory.CreateDirectory(FramesDir);

        DateTime windowStartUtc = _startedAt.UtcDateTime.AddSeconds(-2.5);
        DateTime windowEndUtc = endedAt.UtcDateTime.AddSeconds(2.5);
        var seenDest = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        foreach (string dir in candidateDirs)
        {
            string[] jpgs;
            try
            {
                jpgs = Directory.GetFiles(dir, "*.jpg");
                Array.Sort(jpgs, StringComparer.OrdinalIgnoreCase);
            }
            catch
            {
                continue;
            }

            foreach (string jpg in jpgs)
            {
                try
                {
                    var fi = new FileInfo(jpg);
                    bool inWindow = fi.LastWriteTimeUtc >= windowStartUtc && fi.LastWriteTimeUtc <= windowEndUtc;
                    if (!inWindow && !wantedNames.Contains(fi.Name))
                        continue;
                    if (!seenDest.Add(fi.Name))
                        continue;

                    File.Copy(jpg, Path.Combine(FramesDir, fi.Name), overwrite: true);
                    copied.Add(fi.Name);
                }
                catch
                {
                    // Ignore transient copy errors.
                }
            }
        }

        return copied;
    }

    private bool CopyMatchingReplayHtml()
    {
        if (!Directory.Exists(_telemetryDir))
            return false;

        string? bestMatch = null;
        DateTime bestTime = DateTime.MinValue;

        foreach (string sid in _seenSids)
        {
            try
            {
                foreach (string htmlPath in Directory.GetFiles(_telemetryDir, $"replay-*-{sid}.html"))
                {
                    DateTime mtime = File.GetLastWriteTimeUtc(htmlPath);
                    if (mtime >= bestTime)
                    {
                        bestTime = mtime;
                        bestMatch = htmlPath;
                    }
                }
            }
            catch
            {
                // Best-effort lookup.
            }
        }

        if (bestMatch is null)
            return false;

        try
        {
            File.Copy(bestMatch, ReplayDestPath, overwrite: true);
            return true;
        }
        catch
        {
            return false;
        }
    }

    public static string SanitizeSid(string raw)
    {
        if (string.IsNullOrWhiteSpace(raw))
            return "copilot";

        var sb = new StringBuilder(16);
        foreach (char ch in raw)
        {
            if (char.IsAsciiLetterOrDigit(ch) || ch is '-' or '_')
            {
                sb.Append(ch);
                if (sb.Length >= 16)
                    break;
            }
        }
        return sb.Length > 0 ? sb.ToString() : "copilot";
    }
}
