using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using SkydiveAutoRecord;

// Match skydive-auto-record's PerMonitorV2 physical pixel DPI awareness in tests.
SetProcessDpiAwarenessContext(new nint(-4));

var tests = new (string Name, Func<Task> Run)[]
{
    ("TelemetryWatcher_BaselineEof_And_NewEvents_WindowsAndMacSchemas", TestTelemetryWatcherSchemasAsync),
    ("TelemetryWatcher_PartialLineBuffering_NewFileFromZero_And_Truncation", TestTelemetryWatcherEdgeCasesAsync),
    ("RecordingBundleSession_ArchiveGeneration_And_BargeInContinuity", TestRecordingBundleSessionAsync),
    ("VoiceSessionLifecycle_ThinkingPause_StopGrace_IdleTimeout_And_AppExit", TestVoiceSessionLifecycleAsync),
    ("VoiceSpeechStarted_ImmediateTrigger_And_FrontmostAppsExtraction", TestVoiceSpeechStartedAndFrontmostAppsAsync),
    ("CliOptions_And_TargetDimensions", TestCliAndDimensionsAsync),
    ("MediaFoundationSession_RefCounted_And_Idempotent", TestMediaFoundationSessionRefCountAsync),
    ("MediaFoundation_SyntheticH264_OrientationAndColorRoundTrip", TestSyntheticH264OrientationAsync),
    ("MediaFoundation_LiveDesktopCapture_And_ExtractFrames", TestLiveDesktopCaptureAsync),
};

int passed = 0;
int failed = 0;

foreach (var (name, run) in tests)
{
    try
    {
        Console.Write($"[RUN ] {name} ... ");
        await run();
        Console.WriteLine("PASS");
        passed++;
    }
    catch (Exception ex)
    {
        Console.WriteLine("FAIL");
        Console.Error.WriteLine($"       {ex.GetType().Name}: {ex.Message}");
        failed++;
    }
}

Console.WriteLine();
Console.WriteLine($"Test summary: {passed} passed, {failed} failed (total {tests.Length}).");
return failed == 0 ? 0 : 1;

[DllImport("user32.dll", ExactSpelling = true)]
static extern bool SetProcessDpiAwarenessContext(nint value);

static void Assert(bool condition, string message)
{
    if (!condition)
        throw new InvalidOperationException($"Assertion failed: {message}");
}

static bool ContainsAsciiToken(byte[] data, string token)
{
    byte[] pat = Encoding.ASCII.GetBytes(token);
    for (int i = 0; i <= data.Length - pat.Length; i++)
    {
        bool match = true;
        for (int j = 0; j < pat.Length; j++)
        {
            if (data[i + j] != pat[j])
            {
                match = false;
                break;
            }
        }
        if (match)
            return true;
    }
    return false;
}

static Task TestTelemetryWatcherSchemasAsync()
{
    string dir = Path.Combine(Path.GetTempPath(), $"skydive-test-tel-{Guid.NewGuid():N}");
    Directory.CreateDirectory(dir);
    try
    {
        string daily = Path.Combine(dir, "events-20261223.jsonl");
        File.WriteAllText(daily,
            "{\"ts\":\"2026-12-23T10:00:00Z\",\"sid\":\"old1\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"historical\"}\n",
            new UTF8Encoding(false));

        var watcher = new TelemetryWatcher(dir);
        watcher.PrimeBaseline();

        // Historical line must NOT be returned.
        var initial = watcher.PollNewEvents();
        Assert(initial.Count == 0, $"Expected 0 historical events, got {initial.Count}");

        // Append both Windows ("event") and macOS ("name") lines.
        File.AppendAllText(daily,
            "{\"ts\":\"2026-12-23T10:01:00Z\",\"sid\":\"win1\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"open edge\",\"from_voice\":true}\n" +
            "{\"ts\":\"2026-12-23T10:01:01Z\",\"sid\":\"win1\",\"turn\":1,\"event\":\"tool.exec\",\"tool\":\"click\"}\n" +
            "{\"ts\":\"2026-12-23T10:01:02Z\",\"sid\":\"mac1\",\"turn\":2,\"name\":\"user.input\",\"prompt\":\"check mail\",\"frontmost_app\":\"Mail\"}\n" +
            "{\"ts\":\"2026-12-23T10:01:03Z\",\"sid\":\"mac1\",\"turn\":2,\"name\":\"turn.end\"}\n",
            new UTF8Encoding(false));

        var events = watcher.PollNewEvents();
        Assert(events.Count == 4, $"Expected 4 new events, got {events.Count}");
        Assert(events[0].EventName == "turn.start" && events[0].SessionId == "win1" && events[0].Prompt == "open edge", "Windows turn.start mismatch");
        Assert(events[1].EventName == "tool.exec" && TelemetryClassifier.IsToolCallEvent(events[1].EventName), "Windows tool.exec mismatch");
        Assert(events[2].EventName == "user.input" && events[2].Prompt == "check mail" && events[2].AppName == "Mail", "macOS user.input mismatch");
        Assert(events[3].EventName == "turn.end" && TelemetryClassifier.IsTurnEndSignal(events[3].EventName), "macOS turn.end mismatch");

        // Second poll with no new bytes returns empty.
        Assert(watcher.PollNewEvents().Count == 0, "Expected 0 events on idle re-poll");
    }
    finally
    {
        if (Directory.Exists(dir)) Directory.Delete(dir, recursive: true);
    }
    return Task.CompletedTask;
}

static Task TestTelemetryWatcherEdgeCasesAsync()
{
    string dir = Path.Combine(Path.GetTempPath(), $"skydive-test-edge-{Guid.NewGuid():N}");
    Directory.CreateDirectory(dir);
    try
    {
        var watcher = new TelemetryWatcher(dir);
        watcher.PrimeBaseline();

        // Brand-new daily file created AFTER startup must be read from offset 0.
        string newFile = Path.Combine(dir, "events-20261224.jsonl");
        File.WriteAllText(newFile,
            "{\"sid\":\"roll1\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"first after midnight\"}\n",
            new UTF8Encoding(false));

        var rolloverEvents = watcher.PollNewEvents();
        Assert(rolloverEvents.Count == 1 && rolloverEvents[0].SessionId == "roll1",
            $"Expected 1 event from brand-new file, got {rolloverEvents.Count}");

        // Partial line without newline must wait.
        File.AppendAllText(newFile, "{\"sid\":\"roll1\",\"turn\":1,\"event\":\"model.turn\"", new UTF8Encoding(false));
        Assert(watcher.PollNewEvents().Count == 0, "Partial line should not emit before newline");

        // Complete the line with newline.
        File.AppendAllText(newFile, ",\"model_ms\":420}\n", new UTF8Encoding(false));
        var completed = watcher.PollNewEvents();
        Assert(completed.Count == 1 && completed[0].EventName == "model.turn",
            $"Expected completed model.turn event, got {completed.Count}");

        // Truncate / rotate file smaller than offset -> must reset to 0.
        File.WriteAllText(newFile, "{\"sid\":\"rot1\",\"event\":\"voice.prefetch_frame\"}\n", new UTF8Encoding(false));
        var rotated = watcher.PollNewEvents();
        Assert(rotated.Count == 1 && rotated[0].SessionId == "rot1" && rotated[0].EventName == "voice.prefetch_frame",
            $"Expected 1 event after truncation, got {rotated.Count}");
    }
    finally
    {
        if (Directory.Exists(dir)) Directory.Delete(dir, recursive: true);
    }
    return Task.CompletedTask;
}

static Task TestRecordingBundleSessionAsync()
{
    string root = Path.Combine(Path.GetTempPath(), $"skydive-test-bundle-{Guid.NewGuid():N}");
    string telDir = Path.Combine(root, "telemetry");
    string outDir = Path.Combine(root, "out");
    Directory.CreateDirectory(telDir);
    Directory.CreateDirectory(outDir);

    try
    {
        string sid = "6348e68c";
        string framesSrc = Path.Combine(telDir, $"frames-20261223-{sid}");
        Directory.CreateDirectory(framesSrc);
        File.WriteAllBytes(Path.Combine(framesSrc, "t001_s001_initial.jpg"), [0xFF, 0xD8, 0xFF, 0xD9]);
        File.WriteAllText(Path.Combine(telDir, $"replay-20261223-{sid}.html"), "<html><body>replay</body></html>");

        var session = new RecordingBundleSession(
            sid: sid,
            outRoot: outDir,
            telemetryDir: telDir,
            display: 1,
            fps: 15,
            withMic: false,
            showClicks: true,
            triggerSource: "copilot_telemetry:turn.start",
            recorderFactory: _ => null); // No video capture needed for bundle logic test

        session.Start();

        bool ok1 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"open Teams\",\"from_voice\":true}",
            out var ev1);
        bool ok2 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":1,\"event\":\"capture.initial\",\"app\":\"WindowsTerminal\"}",
            out var ev2);
        bool ok3 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":1,\"event\":\"tool.exec\",\"tool\":\"click\"}",
            out var ev3);
        // voice_barge_in must NOT mark turn as ended!
        bool ok4 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":1,\"event\":\"turn.done\",\"completed\":false,\"interrupted\":true,\"stop_reason\":\"voice_barge_in\"}",
            out var ev4);
        bool ok5 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":1,\"event\":\"turn.interrupted\",\"reason\":\"voice_barge_in\"}",
            out var ev5);
        // Turn 2 completes normally
        bool ok6 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":2,\"event\":\"turn.start\",\"user_input\":\"say hello\"}",
            out var ev6);
        bool ok7 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":2,\"event\":\"wire.parse_error\"}",
            out var ev7);
        bool ok8 = TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"6348e68c\",\"turn\":2,\"event\":\"turn.done\",\"completed\":true,\"stop_reason\":\"completed\"}",
            out var ev8);

        Assert(ok1 && ok2 && ok3 && ok4 && ok5 && ok6 && ok7 && ok8, "All sample JSON lines should parse");

        session.RecordEvent(ev1);
        session.RecordEvent(ev2);
        session.RecordEvent(ev3);
        session.RecordEvent(ev4);
        Assert(session.TurnActive && !session.HasTurnEnded, "turn.done with voice_barge_in must keep TurnActive=true");
        session.RecordEvent(ev5);
        Assert(session.TurnActive && !session.HasTurnEnded, "turn.interrupted with voice_barge_in must keep TurnActive=true");

        session.RecordEvent(ev6);
        session.RecordEvent(ev7);
        session.RecordEvent(ev8);
        Assert(!session.TurnActive && session.HasTurnEnded, "Normal turn.done must set HasTurnEnded=true");

        var summary = session.Stop("turn_ended");
        Assert(summary.EventCount == 8, $"Expected 8 events, got {summary.EventCount}");
        Assert(summary.TurnCount == 2, $"Expected 2 turns, got {summary.TurnCount}");
        Assert(summary.ToolCallCount == 1, $"Expected 1 tool call, got {summary.ToolCallCount}");
        Assert(summary.WireParseErrorCount == 1, $"Expected 1 parse error, got {summary.WireParseErrorCount}");
        Assert(summary.FramesCopied == 1, $"Expected 1 copied frame, got {summary.FramesCopied}");
        Assert(summary.ReplayCopied, "Expected replay.html to be copied");
        Assert(File.Exists(session.EventsPath), "events.jsonl missing");
        Assert(File.Exists(session.MetaPath), "summary.meta.json missing");
        Assert(File.Exists(session.MarkdownPath), "summary.md missing");
        Assert(File.Exists(session.ReplayDestPath), "replay.html missing");

        using var metaDoc = JsonDocument.Parse(File.ReadAllText(session.MetaPath));
        var metaRoot = metaDoc.RootElement;
        Assert(metaRoot.GetProperty("platform").GetString() == "windows", "meta.platform should be windows");
        Assert(metaRoot.GetProperty("prompts").GetArrayLength() == 2, "meta.prompts should have 2 entries");
        Assert(metaRoot.GetProperty("frontmost_apps")[0].GetString() == "WindowsTerminal", "frontmost_apps should include WindowsTerminal");

        string mdText = File.ReadAllText(session.MarkdownPath);
        Assert(mdText.Contains("open Teams") && mdText.Contains("say hello"), "summary.md should list both prompts");
    }
    finally
    {
        if (Directory.Exists(root)) Directory.Delete(root, recursive: true);
    }
    return Task.CompletedTask;
}

static Task TestVoiceSessionLifecycleAsync()
{
    string root = Path.Combine(Path.GetTempPath(), $"skydive-test-voice-{Guid.NewGuid():N}");
    string telDir = Path.Combine(root, "telemetry");
    string outDir = Path.Combine(root, "out");
    Directory.CreateDirectory(telDir);
    Directory.CreateDirectory(outDir);

    try
    {
        // 1. Verify voice_session_started is both a start trigger and keep-alive activity event.
        Assert(TelemetryClassifier.IsStartTrigger("voice_session_started"), "voice_session_started must be a start trigger");
        Assert(TelemetryClassifier.IsActivityKeepAlive("voice_session_started"), "voice_session_started must keep session alive");

        // 2. Thinking pause + multi-turn voice chat + ~3s stop after voice_session_stopped.
        double fakeNow = 0.0;
        var session = new RecordingBundleSession(
            sid: "voice001",
            outRoot: outDir,
            telemetryDir: telDir,
            display: 1,
            fps: 15,
            withMic: false,
            showClicks: true,
            triggerSource: "copilot_telemetry:voice_session_started",
            recorderFactory: _ => null,
            monoSecondsProvider: () => fakeNow);

        session.Start();

        Assert(TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"voice001\",\"turn\":0,\"event\":\"voice_session_started\"}", out var evVoiceStart), "parse voice_session_started");
        session.RecordEvent(evVoiceStart);
        Assert(session.VoiceActive && !session.TurnActive, "voice_session_started should set VoiceActive=true, TurnActive=false");

        // User thinks for 25s (> default 15s idle_timeout, < 65s voice_idle_timeout) -> must stay alive!
        fakeNow = 25.0;
        Assert(session.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true) is null,
            "voice_session_started must stay alive across 25s thinking pause");

        // User starts speaking -> turn 1 executes and completes.
        Assert(TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"voice001\",\"turn\":0,\"event\":\"voice.speech_started\"}", out var evSpeech1), "parse voice.speech_started");
        Assert(TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"voice001\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"请帮我画一朵花\",\"from_voice\":true}", out var evTurn1), "parse turn.start 1");
        Assert(TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"voice001\",\"turn\":1,\"event\":\"turn.done\",\"completed\":true,\"stop_reason\":\"completed\"}", out var evDone1), "parse turn.done 1");

        session.RecordEvent(evSpeech1);
        fakeNow = 26.5;
        session.RecordEvent(evTurn1);
        Assert(session.TurnActive && session.VoiceActive, "Turn 1 should be active inside voice session");
        fakeNow = 35.0;
        session.RecordEvent(evDone1);
        Assert(!session.TurnActive && session.VoiceActive && !session.HasTurnEnded,
            "turn.done while voice mic is still open must NOT trigger HasTurnEnded");

        // User pauses 30s between turns (> 8s stop_grace and > 15s idle_timeout, < 65s voice_idle_timeout).
        fakeNow = 65.0;
        Assert(session.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true) is null,
            "Multi-turn voice session must stay alive across 30s inter-turn thinking pause");

        // User turns mic off (no active turn) -> must wait ~3s, NOT stop immediately and NOT wait 8s!
        Assert(TelemetryWatcher.TryParseEventLine("f",
            "{\"sid\":\"voice001\",\"turn\":1,\"event\":\"voice_session_stopped\"}", out var evVoiceStop), "parse voice_session_stopped");
        session.RecordEvent(evVoiceStop);
        Assert(!session.VoiceActive && !session.TurnActive && session.HasVoiceStopped && !session.HasTurnEnded,
            "voice_session_stopped with no active turn should enter HasVoiceStopped grace");

        fakeNow = 67.5; // +2.5s (< 3.0s)
        Assert(session.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true) is null,
            "Must not stop before ~3s post-voice grace elapses");

        fakeNow = 68.1; // +3.1s (>= 3.0s)
        string? stopReason = session.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true);
        Assert(stopReason == "voice_session_stopped",
            $"Expected stop reason 'voice_session_stopped' after ~3s, got '{stopReason}'");

        // 3. Forgotten open mic -> auto-stops cleanly at voice_idle_timeout (65s).
        fakeNow = 100.0;
        var idleVoiceSession = new RecordingBundleSession(
            sid: "voice002", outRoot: outDir, telemetryDir: telDir,
            display: 1, fps: 15, withMic: false, showClicks: false,
            triggerSource: "copilot_telemetry:voice_session_started",
            recorderFactory: _ => null, monoSecondsProvider: () => fakeNow);
        idleVoiceSession.Start();
        idleVoiceSession.RecordEvent(evVoiceStart);

        fakeNow = 164.0; // 64s silent
        Assert(idleVoiceSession.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true) is null,
            "Must stay alive at 64s (< 65s voice_idle_timeout)");
        fakeNow = 165.0; // 65s silent
        string? idleStop = idleVoiceSession.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true);
        Assert(idleStop == "voice_idle_timeout",
            $"Expected 'voice_idle_timeout' at 65s silence, got '{idleStop}'");

        // 4. Skydive.Windows exits while VoiceActive == true -> must stop cleanly with copilot_process_exited!
        fakeNow = 200.0;
        var exitVoiceSession = new RecordingBundleSession(
            sid: "voice003", outRoot: outDir, telemetryDir: telDir,
            display: 1, fps: 15, withMic: false, showClicks: false,
            triggerSource: "copilot_telemetry:voice_session_started",
            recorderFactory: _ => null, monoSecondsProvider: () => fakeNow);
        exitVoiceSession.Start();
        exitVoiceSession.RecordEvent(evVoiceStart);
        fakeNow = 202.0; // 2s idle and Skydive.Windows exited
        string? exitStop = exitVoiceSession.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => false, appWasRunningAtStart: true);
        Assert(exitStop == "copilot_process_exited",
            $"Expected 'copilot_process_exited' when Skydive.Windows exits during active voice session, got '{exitStop}'");

        // 5. voice_session_stopped WHILE a turn IS active -> must keep recording until turn.done + stop_grace!
        fakeNow = 300.0;
        var midTurnVoiceSession = new RecordingBundleSession(
            sid: "voice004", outRoot: outDir, telemetryDir: telDir,
            display: 1, fps: 15, withMic: false, showClicks: false,
            triggerSource: "copilot_telemetry:voice_session_started",
            recorderFactory: _ => null, monoSecondsProvider: () => fakeNow);
        midTurnVoiceSession.Start();
        midTurnVoiceSession.RecordEvent(evVoiceStart);
        fakeNow = 301.0;
        midTurnVoiceSession.RecordEvent(evTurn1);
        fakeNow = 302.0;
        midTurnVoiceSession.RecordEvent(evVoiceStop);
        Assert(!midTurnVoiceSession.VoiceActive && midTurnVoiceSession.TurnActive && !midTurnVoiceSession.HasVoiceStopped,
            "voice_session_stopped during active turn must keep TurnActive=true");
        fakeNow = 310.0; // +8s after voice_session_stopped, turn still running
        Assert(midTurnVoiceSession.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true) is null,
            "Must NOT stop while agent turn is still running after mic toggled off");
        midTurnVoiceSession.RecordEvent(evDone1);
        fakeNow = 318.1; // +8.1s after turn.done
        string? midTurnStop = midTurnVoiceSession.EvaluateStopReason(8.0, 15.0, 65.0, 60.0, () => true, appWasRunningAtStart: true);
        Assert(midTurnStop == "turn_ended",
            $"Expected 'turn_ended' after active turn completes, got '{midTurnStop}'");
    }
    finally
    {
        if (Directory.Exists(root)) Directory.Delete(root, recursive: true);
    }
    return Task.CompletedTask;
}

static Task TestVoiceSpeechStartedAndFrontmostAppsAsync()
{
    string root = Path.Combine(Path.GetTempPath(), $"skydive-test-apps-{Guid.NewGuid():N}");
    string telDir = Path.Combine(root, "telemetry");
    string outDir = Path.Combine(root, "out");
    Directory.CreateDirectory(telDir);
    Directory.CreateDirectory(outDir);

    try
    {
        // voice.speech_started must trigger immediately & keep session alive.
        Assert(TelemetryClassifier.IsStartTrigger("voice.speech_started"), "voice.speech_started must be a start trigger");
        Assert(TelemetryClassifier.IsActivityKeepAlive("voice.speech_started"), "voice.speech_started must be keep-alive");

        var session = new RecordingBundleSession(
            sid: "apps001",
            outRoot: outDir,
            telemetryDir: telDir,
            display: 1,
            fps: 15,
            withMic: false,
            showClicks: false,
            triggerSource: "copilot_telemetry:voice.speech_started",
            recorderFactory: _ => null);
        session.Start();

        // Mix Windows "app" (including empty "" and whitespace "   "), macOS "frontmost_app",
        // and empty "frontmost_app" paired with non-empty "app".
        string[] lines =
        [
            "{\"sid\":\"apps001\",\"turn\":0,\"event\":\"voice.speech_started\"}",
            "{\"sid\":\"apps001\",\"turn\":0,\"event\":\"voice.prefetch_frame\",\"app\":\"\"}",
            "{\"sid\":\"apps001\",\"turn\":0,\"event\":\"voice.prefetch_frame\",\"app\":\"   \"}",
            "{\"sid\":\"apps001\",\"turn\":1,\"event\":\"turn.start\",\"user_input\":\"请帮我画一朵花\"}",
            "{\"sid\":\"apps001\",\"turn\":1,\"event\":\"capture.initial\",\"app\":\"msedge\",\"window\":\"Edge\"}",
            "{\"sid\":\"apps001\",\"turn\":1,\"event\":\"capture.initial\",\"frontmost_app\":\"\",\"app\":\"WindowsTerminal\"}",
            "{\"sid\":\"apps001\",\"turn\":1,\"name\":\"capture.after\",\"frontmost_app\":\"Finder\"}",
            "{\"sid\":\"apps001\",\"turn\":1,\"event\":\"turn.done\",\"completed\":true,\"stop_reason\":\"completed\"}"
        ];

        foreach (string line in lines)
        {
            Assert(TelemetryWatcher.TryParseEventLine("f", line, out var ev), $"Failed parsing line: {line}");
            session.RecordEvent(ev);
        }

        // Also test direct raw-line fallback in RecordingBundleSession when AppName is null.
        session.RecordEvent(new TelemetryEvent(
            SourceFile: "f",
            RawLine: "{\"sid\":\"apps001\",\"turn\":1,\"event\":\"capture.initial\",\"app\":\"Microsoft.Media.Player\"}",
            EventName: "capture.initial",
            SessionId: "apps001",
            Turn: 1,
            Prompt: null,
            AppName: null,
            Reason: null,
            StopReason: null,
            Screenshot: null,
            ToolName: null,
            FromVoice: null,
            Completed: null,
            Interrupted: null));

        _ = session.Stop("turn_ended");

        using var metaDoc = JsonDocument.Parse(File.ReadAllText(session.MetaPath));
        var appsEl = metaDoc.RootElement.GetProperty("frontmost_apps");
        string[] apps = appsEl.EnumerateArray().Select(static x => x.GetString() ?? "").ToArray();
        Assert(apps.Length == 4, $"Expected 4 non-empty unique apps, got {apps.Length}: [{string.Join(", ", apps)}]");
        Assert(apps.SequenceEqual(["Finder", "Microsoft.Media.Player", "WindowsTerminal", "msedge"]),
            $"Unexpected frontmost_apps order/contents: [{string.Join(", ", apps)}]");

        string mdText = File.ReadAllText(session.MarkdownPath);
        Assert(mdText.Contains("Finder, Microsoft.Media.Player, WindowsTerminal, msedge"),
            $"summary.md missing expected frontmost apps line: {mdText}");
    }
    finally
    {
        if (Directory.Exists(root)) Directory.Delete(root, recursive: true);
    }
    return Task.CompletedTask;
}

static Task TestMediaFoundationSessionRefCountAsync()
{
    int baseline = MediaFoundationSession.ActiveLeaseCount;
    var lease1 = MediaFoundationSession.Acquire();
    Assert(MediaFoundationSession.ActiveLeaseCount == baseline + 1, "Lease 1 should increment refcount");
    var lease2 = MediaFoundationSession.Acquire();
    Assert(MediaFoundationSession.ActiveLeaseCount == baseline + 2, "Lease 2 should increment refcount");

    // Double-dispose must be idempotent.
    lease2.Dispose();
    lease2.Dispose();
    Assert(MediaFoundationSession.ActiveLeaseCount == baseline + 1, "Double-dispose of lease2 must only decrement once");

    lease1.Dispose();
    lease1.Dispose();
    Assert(MediaFoundationSession.ActiveLeaseCount == baseline, "Refcount should return cleanly to baseline");
    return Task.CompletedTask;
}

static Task TestCliAndDimensionsAsync()
{
    var (w1, h1) = ScreenVideoRecorder.ComputeTargetDimensions(2880, 1920, 1920);
    Assert(w1 == 1920 && h1 == 1280, $"Expected 1920x1280 for Surface 2880x1920, got {w1}x{h1}");

    var (w2, h2) = ScreenVideoRecorder.ComputeTargetDimensions(1921, 1081, 1920);
    Assert((w2 & 1) == 0 && (h2 & 1) == 0 && w2 <= 1920, $"Expected even dims <= 1920, got {w2}x{h2}");

    var (w3, h3) = ScreenVideoRecorder.ComputeTargetDimensions(1280, 720, 1920);
    Assert(w3 == 1280 && h3 == 720, $"Expected 1280x720 unchanged, got {w3}x{h3}");

    var defaultOpts = CliOptionsParser.ParseWatchOptions([], 0);
    Assert(Math.Abs(defaultOpts.PollIntervalSec - 0.10) < 0.0001, $"Default PollIntervalSec expected 0.10, got {defaultOpts.PollIntervalSec}");
    Assert(Math.Abs(defaultOpts.VoiceIdleTimeoutSec - 65.0) < 0.0001, $"Default VoiceIdleTimeoutSec expected 65.0, got {defaultOpts.VoiceIdleTimeoutSec}");

    var opts = CliOptionsParser.ParseWatchOptions(
        ["--copilot-out-dir", "C:\\tmp\\out", "--copilot-telemetry-dir", "C:\\tmp\\tel", "--display", "2", "--fps", "20", "--copilot-stop-grace", "6.5", "--voice-idle-timeout", "75.5", "--poll-interval", "0.15", "--no-mic", "--no-clicks"],
        0);
    Assert(opts.OutDir == "C:\\tmp\\out", "OutDir parse mismatch");
    Assert(opts.TelemetryDir == "C:\\tmp\\tel", "TelemetryDir parse mismatch");
    Assert(opts.Display == 2 && opts.Fps == 20 && Math.Abs(opts.StopGraceSec - 6.5) < 0.001, "Watch numeric opts mismatch");
    Assert(Math.Abs(opts.VoiceIdleTimeoutSec - 75.5) < 0.001 && Math.Abs(opts.PollIntervalSec - 0.15) < 0.001, "VoiceIdleTimeout / PollInterval parse mismatch");
    Assert(!opts.WithMic && !opts.ShowClicks, "Watch boolean flags mismatch");

    return Task.CompletedTask;
}

static async Task TestSyntheticH264OrientationAsync()
{
    string dir = Path.Combine(Path.GetTempPath(), $"skydive-test-orient-{Guid.NewGuid():N}");
    Directory.CreateDirectory(dir);
    string mp4Path = Path.Combine(dir, "synthetic-orient.mp4");
    string framesOut = Path.Combine(dir, "frames");
    try
    {
        const int width = 640;
        const int height = 480;
        const int fps = 15;
        byte[] bgra = new byte[width * height * 4];

        // Top half: bright RED (B=20, G=20, R=240); Bottom half: bright BLUE (B=240, G=20, R=20).
        for (int y = 0; y < height; y++)
        {
            bool isTop = y < height / 2;
            byte b = isTop ? (byte)20 : (byte)240;
            byte g = 20;
            byte r = isTop ? (byte)240 : (byte)20;
            int rowOff = y * width * 4;
            for (int x = 0; x < width; x++)
            {
                int idx = rowOff + x * 4;
                bgra[idx] = b;
                bgra[idx + 1] = g;
                bgra[idx + 2] = r;
                bgra[idx + 3] = 255;
            }
        }

        using (var writer = new MfMp4Writer(mp4Path, width, height, fps, enableAudio: false))
        {
            long dur100ns = 10_000_000L / fps;
            for (int i = 0; i < 15; i++)
            {
                writer.WriteVideoFrame(bgra, i * dur100ns, dur100ns);
            }
            writer.FinalizeFile();
        }

        Assert(File.Exists(mp4Path), "Synthetic MP4 was not created");
        byte[] mp4Bytes = File.ReadAllBytes(mp4Path);
        Assert(mp4Bytes.Length > 2048, $"Synthetic MP4 unexpectedly small: {mp4Bytes.Length} bytes");
        Assert(ContainsAsciiToken(mp4Bytes, "ftyp"), "Synthetic MP4 missing ftyp box");
        Assert(ContainsAsciiToken(mp4Bytes, "moov"), "Synthetic MP4 missing moov box (Finalize may have failed)");

        var extracted = await VideoFrameExtractor.ExtractFramesAsync(mp4Path, framesOut, everySeconds: 0.4, maxFrames: 4, format: "png");
        Assert(extracted.Width == width && extracted.Height == height, $"Decoded dimensions mismatch: {extracted.Width}x{extracted.Height}");
        Assert(extracted.Frames.Count >= 2, $"Expected >= 2 extracted frames, got {extracted.Frames.Count}");

        var first = extracted.Frames[0];
        // Verify RIGHT-SIDE UP and correct RGB channel order (top=RED, bottom=BLUE)!
        Assert(first.TopQuarterCenterRgb.R > 180 && first.TopQuarterCenterRgb.B < 80,
            $"Top half expected RED, got RGB({first.TopQuarterCenterRgb.R},{first.TopQuarterCenterRgb.G},{first.TopQuarterCenterRgb.B}) — video may be upside-down or channel-swapped!");
        Assert(first.BottomQuarterCenterRgb.B > 180 && first.BottomQuarterCenterRgb.R < 80,
            $"Bottom half expected BLUE, got RGB({first.BottomQuarterCenterRgb.R},{first.BottomQuarterCenterRgb.G},{first.BottomQuarterCenterRgb.B}) — video may be upside-down or channel-swapped!");
    }
    finally
    {
        if (Directory.Exists(dir)) Directory.Delete(dir, recursive: true);
    }
}

static async Task TestLiveDesktopCaptureAsync()
{
    string dir = Path.Combine(Path.GetTempPath(), $"skydive-test-live-{Guid.NewGuid():N}");
    Directory.CreateDirectory(dir);
    string mp4Path = Path.Combine(dir, "live-capture.mp4");
    string framesOut = Path.Combine(dir, "frames");
    try
    {
        var displays = ScreenVideoRecorder.EnumerateDisplays();
        Assert(displays.Count >= 1, "Expected at least 1 display");
        var expectedDims = ScreenVideoRecorder.ComputeTargetDimensions(displays[0].Width, displays[0].Height, ScreenVideoRecorder.DefaultMaxWidth);

        using var mfWarm = MediaFoundationSession.Acquire();
        var startSw = System.Diagnostics.Stopwatch.StartNew();
        using var recorder = new ScreenVideoRecorder(
            outputPath: mp4Path,
            displayIndex: 1,
            fps: 15,
            withMic: true,
            showClicks: true);

        recorder.Start();
        double startMs = startSw.Elapsed.TotalMilliseconds;
        await Task.Delay(2100);
        var stopResult = recorder.Stop();

        Assert(stopResult.Succeeded, $"Live capture failed: {stopResult.Error}");
        Assert(stopResult.FramesEncoded >= 15, $"Expected >= 15 frames in 2.1s @ 15fps, got {stopResult.FramesEncoded}");
        if (stopResult.MicActive)
        {
            double audioSec = recorder.AudioBytesWritten / (double)MicAudioCapture.AvgBytesPerSec;
            Assert(audioSec >= 1.7,
                $"Expected >= 1.7s of mic PCM written in 2.1s capture (no cold-start audio drop), got {audioSec:0.00}s ({recorder.AudioBytesWritten} bytes, start={startMs:0}ms, earlyDrained={recorder.EarlyAudioBytesDrained} bytes)");
        }
        Assert(stopResult.Width == expectedDims.OutWidth && stopResult.Height == expectedDims.OutHeight,
            $"Dimensions mismatch: got {stopResult.Width}x{stopResult.Height}, expected {expectedDims.OutWidth}x{expectedDims.OutHeight}");

        byte[] mp4Bytes = File.ReadAllBytes(mp4Path);
        Assert(mp4Bytes.Length > 10_000, $"Live MP4 too small: {mp4Bytes.Length} bytes");
        Assert(ContainsAsciiToken(mp4Bytes, "ftyp") && ContainsAsciiToken(mp4Bytes, "moov"),
            "Live MP4 missing valid ftyp/moov boxes");

        var extracted = await VideoFrameExtractor.ExtractFramesAsync(mp4Path, framesOut, everySeconds: 0.7, maxFrames: 4, format: "jpg");
        Assert(extracted.Frames.Count >= 2, $"Expected >= 2 decoded frames from live MP4, got {extracted.Frames.Count}");
        Assert(extracted.Width == stopResult.Width && extracted.Height == stopResult.Height,
            $"Decoded live frame dimensions mismatch: {extracted.Width}x{extracted.Height}");

        foreach (var frame in extracted.Frames)
        {
            Assert(File.Exists(frame.FilePath) && new FileInfo(frame.FilePath).Length > 1024,
                $"Extracted frame missing or tiny: {frame.FilePath}");
            Assert(frame.MeanLuma > 1.0,
                $"Extracted live frame appears completely black (MeanLuma={frame.MeanLuma})");
        }
    }
    finally
    {
        if (Directory.Exists(dir)) Directory.Delete(dir, recursive: true);
    }
}
