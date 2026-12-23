using System.Text;
using System.Text.Json;

namespace SkydiveAutoRecord;

internal sealed record TelemetryEvent(
    string SourceFile,
    string RawLine,
    string EventName,
    string SessionId,
    int? Turn,
    string? Prompt,
    string? AppName,
    string? Reason,
    string? StopReason,
    string? Screenshot,
    string? ToolName,
    bool? FromVoice,
    bool? Completed,
    bool? Interrupted);

internal static class TelemetryClassifier
{
    private static readonly HashSet<string> StartEvents = new(StringComparer.Ordinal)
    {
        "turn.start",
        "user.input",
        "voice_session_started",
        "voice.speech_started",
        "voice.prefetch_frame",
        "model.turn",
        "tool.exec",
        "tool.call",
        "assistant.first_token"
    };

    private static readonly HashSet<string> ExactActivityEvents = new(StringComparer.Ordinal)
    {
        "session.prewarm",
        "wire.parse_error",
        "batch.cap_exceeded",
        "assistant.raw_wire",
        "assistant.reply",
        "terra.usage",
        "protocol.ab_timing",
        "ws.event",
        "error",
        "turn.budget_exhausted"
    };

    private static readonly HashSet<string> TurnEndEvents = new(StringComparer.Ordinal)
    {
        "turn.done",
        "turn.end",
        "turn.interrupted",
        "turn.user_interrupted",
        "turn.error",
        "voice_session_stopped"
    };

    public static bool IsStartTrigger(string eventName) => StartEvents.Contains(eventName);

    public static bool IsActivityKeepAlive(string eventName)
    {
        if (string.IsNullOrEmpty(eventName))
            return false;
        if (StartEvents.Contains(eventName) || ExactActivityEvents.Contains(eventName))
            return true;
        return eventName.StartsWith("capture.", StringComparison.Ordinal) ||
               eventName.StartsWith("transcription.", StringComparison.Ordinal) ||
               eventName.StartsWith("vad.", StringComparison.Ordinal) ||
               eventName.StartsWith("voice.", StringComparison.Ordinal);
    }

    public static bool IsTurnEndSignal(string eventName) => TurnEndEvents.Contains(eventName);

    public static bool IsContinuationInterruptReason(string? reason) =>
        string.Equals(reason, "voice_barge_in", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(reason, "new_turn", StringComparison.OrdinalIgnoreCase);

    public static bool IsToolCallEvent(string eventName) =>
        eventName is "tool.exec" or "tool.call";
}

/// <summary>
/// Read-only tail watcher for CopilotSkydive's daily events-YYYYMMDD.jsonl files.
/// Supports both Windows TelemetryLogger schema ("event") and macOS schema ("name").
/// </summary>
internal sealed class TelemetryWatcher
{
    private readonly string _telemetryDir;
    private readonly Dictionary<string, long> _offsets = new(StringComparer.OrdinalIgnoreCase);
    private bool _initialized;

    public TelemetryWatcher(string telemetryDir)
    {
        _telemetryDir = Path.GetFullPath(telemetryDir);
    }

    public string TelemetryDirectory => _telemetryDir;

    private List<FileInfo> GetEventFiles()
    {
        if (!Directory.Exists(_telemetryDir))
            return [];

        try
        {
            var dir = new DirectoryInfo(_telemetryDir);
            var files = dir.GetFiles("events-*.jsonl");
            Array.Sort(files, static (a, b) =>
            {
                int cmp = a.LastWriteTimeUtc.CompareTo(b.LastWriteTimeUtc);
                return cmp != 0 ? cmp : StringComparer.OrdinalIgnoreCase.Compare(a.Name, b.Name);
            });
            return [.. files];
        }
        catch
        {
            return [];
        }
    }

    /// <summary>
    /// Seeks all existing daily JSONL files to EOF so historical events never falsely trigger recording.
    /// </summary>
    public void PrimeBaseline()
    {
        foreach (var fi in GetEventFiles())
        {
            try
            {
                _offsets[fi.FullName] = fi.Length;
            }
            catch
            {
                // Ignore transient file access issues.
            }
        }
        _initialized = true;
    }

    public List<TelemetryEvent> PollNewEvents()
    {
        if (!_initialized)
        {
            PrimeBaseline();
            return [];
        }

        var results = new List<TelemetryEvent>();
        var files = GetEventFiles();
        int startIdx = Math.Max(0, files.Count - 3);

        for (int i = startIdx; i < files.Count; i++)
        {
            FileInfo fi = files[i];
            long size;
            try
            {
                fi.Refresh();
                size = fi.Length;
            }
            catch
            {
                continue;
            }

            long prevOffset;
            if (!_offsets.TryGetValue(fi.FullName, out prevOffset))
            {
                // Brand-new file created after daemon startup (first run or midnight rollover):
                // read from byte 0 so we never miss the very first turn.start!
                prevOffset = 0;
            }
            else if (size < prevOffset)
            {
                // File truncated or rotated
                prevOffset = 0;
            }

            if (size == prevOffset)
                continue;

            byte[] chunk;
            int bytesRead;
            try
            {
                long toReadLong = Math.Min(size - prevOffset, 4 * 1024 * 1024);
                int toRead = (int)toReadLong;
                chunk = new byte[toRead];
                using var fs = new FileStream(
                    fi.FullName,
                    FileMode.Open,
                    FileAccess.Read,
                    FileShare.ReadWrite | FileShare.Delete);
                fs.Seek(prevOffset, SeekOrigin.Begin);
                bytesRead = fs.Read(chunk, 0, toRead);
            }
            catch
            {
                continue;
            }

            if (bytesRead <= 0)
                continue;

            // Only advance offset through the last complete '\n' so partial lines wait.
            int lastNewline = Array.LastIndexOf(chunk, (byte)'\n', bytesRead - 1);
            if (lastNewline < 0)
                continue;

            int completeLen = lastNewline + 1;
            _offsets[fi.FullName] = prevOffset + completeLen;

            string text = Encoding.UTF8.GetString(chunk, 0, completeLen);
            int lineStart = 0;
            while (lineStart < text.Length)
            {
                int nl = text.IndexOf('\n', lineStart);
                int lineEnd = nl >= 0 ? nl : text.Length;
                string rawLine = text.Substring(lineStart, lineEnd - lineStart).Trim('\r', ' ', '\t');
                lineStart = nl >= 0 ? nl + 1 : text.Length;

                if (rawLine.Length == 0)
                    continue;

                if (TryParseEventLine(fi.FullName, rawLine, out var parsed))
                {
                    results.Add(parsed);
                }
            }
        }

        return results;
    }

    public static bool TryParseEventLine(string sourceFile, string rawLine, out TelemetryEvent parsed)
    {
        parsed = default!;
        try
        {
            using var doc = JsonDocument.Parse(rawLine);
            if (doc.RootElement.ValueKind != JsonValueKind.Object)
                return false;

            var root = doc.RootElement;
            string eventName = GetString(root, "event") ?? GetString(root, "name") ?? string.Empty;
            string sid = GetString(root, "sid") ?? "copilot";
            int? turn = GetInt(root, "turn");
            string? prompt = FirstNonWhiteSpace(
                GetString(root, "user_input"),
                GetString(root, "prompt"),
                GetString(root, "text"));
            string? appName = FirstNonBlankTrimmed(
                GetString(root, "frontmost_app"),
                GetString(root, "app"));
            string? reason = GetString(root, "reason");
            string? stopReason = GetString(root, "stop_reason");
            string? screenshot = GetString(root, "screenshot");
            string? toolName = FirstNonBlankTrimmed(
                GetString(root, "tool"),
                GetString(root, "tool_name"));
            bool? fromVoice = GetBool(root, "from_voice");
            bool? completed = GetBool(root, "completed");
            bool? interrupted = GetBool(root, "interrupted");

            parsed = new TelemetryEvent(
                SourceFile: sourceFile,
                RawLine: rawLine,
                EventName: eventName,
                SessionId: string.IsNullOrWhiteSpace(sid) ? "copilot" : sid,
                Turn: turn,
                Prompt: prompt,
                AppName: appName,
                Reason: reason,
                StopReason: stopReason,
                Screenshot: screenshot,
                ToolName: toolName,
                FromVoice: fromVoice,
                Completed: completed,
                Interrupted: interrupted);
            return true;
        }
        catch (JsonException)
        {
            return false;
        }
    }

    private static string? FirstNonWhiteSpace(params string?[] candidates)
    {
        foreach (string? candidate in candidates)
        {
            if (!string.IsNullOrWhiteSpace(candidate))
                return candidate;
        }
        return null;
    }

    private static string? FirstNonBlankTrimmed(params string?[] candidates)
    {
        foreach (string? candidate in candidates)
        {
            if (!string.IsNullOrWhiteSpace(candidate))
                return candidate.Trim();
        }
        return null;
    }

    private static string? GetString(JsonElement obj, string propName)
    {
        if (obj.TryGetProperty(propName, out var el) && el.ValueKind == JsonValueKind.String)
            return el.GetString();
        return null;
    }

    private static int? GetInt(JsonElement obj, string propName)
    {
        if (obj.TryGetProperty(propName, out var el) && el.ValueKind == JsonValueKind.Number && el.TryGetInt32(out int val))
            return val;
        return null;
    }

    private static bool? GetBool(JsonElement obj, string propName)
    {
        if (obj.TryGetProperty(propName, out var el))
        {
            if (el.ValueKind == JsonValueKind.True) return true;
            if (el.ValueKind == JsonValueKind.False) return false;
        }
        return null;
    }
}
