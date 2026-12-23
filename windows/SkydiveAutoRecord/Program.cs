using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;

namespace SkydiveAutoRecord;

internal static class Program
{
    private static readonly nint DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = new(-4);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool SetProcessDpiAwarenessContext(nint value);

    public static async Task<int> Main(string[] args)
    {
        try
        {
            _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
        catch
        {
            // Fallback to manifest DPI awareness.
        }

        if (args.Length == 0 || args[0] is "-h" or "--help" or "help")
        {
            PrintUsage();
            return 0;
        }

        string subcmd = args[0].Trim().ToLowerInvariant();
        try
        {
            return subcmd switch
            {
                "start" => RunStart(CliOptionsParser.ParseWatchOptions(args, 1)),
                "stop" => RunStop(ParseStateDirOnly(args, 1)),
                "status" => RunStatus(ParseStateDirOnly(args, 1)),
                "watch" => RunWatch(CliOptionsParser.ParseWatchOptions(args, 1)),
                "record" => RunRecord(CliOptionsParser.ParseRecordOptions(args, 1)),
                "extract-frames" => await RunExtractFramesAsync(CliOptionsParser.ParseExtractOptions(args, 1)).ConfigureAwait(false),
                _ => UnknownCommand(subcmd)
            };
        }
        catch (ArgumentException ex)
        {
            Console.Error.WriteLine($"Error: {ex.Message}");
            Console.Error.WriteLine("Run 'skydive-auto-record --help' for usage.");
            return 2;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"Fatal error: {ex.Message}");
            return 1;
        }
    }

    private static string ParseStateDirOnly(string[] args, int startIndex)
    {
        string stateDir = DaemonControl.DefaultStateDir;
        for (int i = startIndex; i < args.Length; i++)
        {
            if (args[i] == "--state-dir" && i + 1 < args.Length)
            {
                stateDir = args[++i];
            }
            else if (args[i] is "-h" or "--help")
            {
                PrintUsage();
                Environment.Exit(0);
            }
            else
            {
                throw new ArgumentException($"Unknown option: {args[i]}");
            }
        }
        return stateDir;
    }

    private static int UnknownCommand(string subcmd)
    {
        Console.Error.WriteLine($"Unknown subcommand: {subcmd}");
        PrintUsage();
        return 2;
    }

    private static int RunStart(WatchOptions opts)
    {
        int? existingPid = DaemonControl.ReadRunningPid(opts.StateDir);
        if (existingPid is { } runningPid)
        {
            Console.WriteLine($"Already running (pid={runningPid}).");
            return 0;
        }

        Directory.CreateDirectory(opts.StateDir);
        Directory.CreateDirectory(opts.OutDir);
        string logFile = opts.LogFile ?? DaemonControl.LogFilePath(opts.StateDir);

        string? exePath = Environment.ProcessPath;
        if (string.IsNullOrWhiteSpace(exePath))
            throw new InvalidOperationException("Could not determine current executable path.");

        var psi = new ProcessStartInfo
        {
            FileName = exePath,
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden,
            WorkingDirectory = Environment.CurrentDirectory
        };

        // If launched via `dotnet <dll>`, re-pass the assembly dll path before `watch`.
        if (Path.GetFileNameWithoutExtension(exePath).Equals("dotnet", StringComparison.OrdinalIgnoreCase))
        {
            string dllPath = typeof(Program).Assembly.Location;
            psi.ArgumentList.Add(dllPath);
        }

        psi.ArgumentList.Add("watch");
        psi.ArgumentList.Add("--daemon-mode");
        psi.ArgumentList.Add("--out-dir");
        psi.ArgumentList.Add(Path.GetFullPath(opts.OutDir));
        psi.ArgumentList.Add("--telemetry-dir");
        psi.ArgumentList.Add(Path.GetFullPath(opts.TelemetryDir));
        psi.ArgumentList.Add("--state-dir");
        psi.ArgumentList.Add(Path.GetFullPath(opts.StateDir));
        psi.ArgumentList.Add("--log-file");
        psi.ArgumentList.Add(Path.GetFullPath(logFile));
        psi.ArgumentList.Add("--display");
        psi.ArgumentList.Add(opts.Display.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--fps");
        psi.ArgumentList.Add(opts.Fps.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--copilot-stop-grace");
        psi.ArgumentList.Add(opts.StopGraceSec.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--idle-timeout");
        psi.ArgumentList.Add(opts.IdleTimeoutSec.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--voice-idle-timeout");
        psi.ArgumentList.Add(opts.VoiceIdleTimeoutSec.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--max-turn-stall");
        psi.ArgumentList.Add(opts.MaxActiveTurnStallSec.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add("--poll-interval");
        psi.ArgumentList.Add(opts.PollIntervalSec.ToString(CultureInfo.InvariantCulture));
        psi.ArgumentList.Add(opts.WithMic ? "--with-mic" : "--no-mic");
        psi.ArgumentList.Add(opts.ShowClicks ? "--show-clicks" : "--no-clicks");

        using Process? child = Process.Start(psi);
        if (child is null)
            throw new InvalidOperationException("Failed to start background watcher process.");

        // Wait briefly for daemon to write PID & confirm alive.
        int? confirmedPid = null;
        for (int attempt = 0; attempt < 25; attempt++)
        {
            Thread.Sleep(100);
            if (child.HasExited)
                break;

            int? pidOnDisk = DaemonControl.ReadRunningPid(opts.StateDir);
            if (pidOnDisk == child.Id)
            {
                confirmedPid = pidOnDisk;
                break;
            }
        }

        if (child.HasExited)
        {
            Console.Error.WriteLine($"Daemon exited immediately (code={child.ExitCode}). Check log: {logFile}");
            return 1;
        }

        int finalPid = confirmedPid ?? child.Id;
        Console.WriteLine($"Started skydive-auto-record (pid={finalPid})");
        Console.WriteLine($"Copilot output dir -> {Path.GetFullPath(opts.OutDir)} (prefix=copilot-auto-*)");
        Console.WriteLine($"Copilot telemetry  -> {Path.GetFullPath(opts.TelemetryDir)}");
        Console.WriteLine(string.Create(
            CultureInfo.InvariantCulture,
            $"Capture settings   -> display={opts.Display}, fps={opts.Fps}, mic={opts.WithMic}, clicks={opts.ShowClicks}, poll={opts.PollIntervalSec:0.##}s, stop_grace={opts.StopGraceSec:0.##}s, voice_idle_timeout={opts.VoiceIdleTimeoutSec:0.##}s"));
        Console.WriteLine($"Logs               -> {Path.GetFullPath(logFile)}");
        return 0;
    }

    private static int RunStop(string stateDir)
    {
        int? pid = DaemonControl.ReadRunningPid(stateDir);
        if (pid is null)
        {
            Console.WriteLine("Not running.");
            return 0;
        }

        bool signaled = DaemonControl.SignalGracefulStop(pid.Value);
        if (!signaled)
        {
            Console.WriteLine($"Graceful stop event not found for pid={pid.Value}; checking process...");
        }

        for (int i = 0; i < 75; i++)
        {
            Thread.Sleep(200);
            if (DaemonControl.ReadRunningPid(stateDir) is null)
            {
                Console.WriteLine($"Stopped pid={pid.Value} gracefully.");
                return 0;
            }
        }

        Console.WriteLine($"Graceful stop signal sent to pid={pid.Value}, still finalizing...");
        return 0;
    }

    private static int RunStatus(string stateDir)
    {
        int? pid = DaemonControl.ReadRunningPid(stateDir);
        var snapshot = DaemonControl.ReadStatus(stateDir);
        int[] skydivePids = DaemonControl.GetRunningCopilotSkydivePids();

        if (pid is { } runningPid)
        {
            Console.WriteLine($"RUNNING (pid={runningPid})");
        }
        else
        {
            Console.WriteLine("STOPPED");
        }

        string telemetryDir = snapshot?.TelemetryDir ?? WatchOptions.DefaultTelemetryDir;
        string outDir = snapshot?.OutputDir ?? WatchOptions.DefaultOutDir;
        Console.WriteLine($"Copilot telemetry dir: {telemetryDir}");
        Console.WriteLine($"Copilot output dir:    {outDir} (prefix=copilot-auto-*)");
        Console.WriteLine(skydivePids.Length > 0
            ? $"Skydive.Windows:       running (pid={string.Join(", ", skydivePids)})"
            : "Skydive.Windows:       not running");

        if (pid is not null && snapshot is not null)
        {
            Console.WriteLine(snapshot.ActiveRecording
                ? $"Active recording:      YES (sid={snapshot.ActiveSid} -> {snapshot.ActiveBundleDir})"
                : "Active recording:      idle (waiting for voice_session_started / turn.start)");
            Console.WriteLine(string.Create(
                CultureInfo.InvariantCulture,
                $"Capture config:        display={snapshot.Display}, fps={snapshot.Fps}, mic={snapshot.WithMic}, clicks={snapshot.ShowClicks}, poll={snapshot.PollIntervalSec:0.##}s, voice_idle_timeout={snapshot.VoiceIdleTimeoutSec:0.##}s, sessions={snapshot.SessionsCompleted}"));
        }

        Console.WriteLine($"Log file:              {DaemonControl.LogFilePath(stateDir)}");
        return 0;
    }

    private static int RunWatch(WatchOptions opts)
    {
        Directory.CreateDirectory(opts.OutDir);
        Directory.CreateDirectory(opts.StateDir);

        string logFile = opts.LogFile ?? DaemonControl.LogFilePath(opts.StateDir);
        DaemonLogger.Configure(logFile, writeToConsole: !opts.DaemonMode);

        int myPid = Environment.ProcessId;
        string startedAtIso = DateTimeOffset.Now.ToString("O");
        DaemonControl.WritePid(myPid, opts.StateDir);

        using var stopEvent = new EventWaitHandle(
            initialState: false,
            mode: EventResetMode.ManualReset,
            name: DaemonControl.StopEventName(myPid));

        int stopRequested = 0;

        ConsoleCancelEventHandler cancelHandler = (_, e) =>
        {
            e.Cancel = true;
            Volatile.Write(ref stopRequested, 1);
            try { stopEvent.Set(); } catch { }
            DaemonLogger.Info("Received Ctrl+C, shutting down gracefully...");
        };
        Console.CancelKeyPress += cancelHandler;

        EventHandler processExitHandler = (_, _) =>
        {
            Volatile.Write(ref stopRequested, 1);
            try { stopEvent.Set(); } catch { }
        };
        AppDomain.CurrentDomain.ProcessExit += processExitHandler;

        // Keep Media Foundation platform warm for the daemon lifetime so IMFSinkWriter startup
        // skips cold MFStartup overhead when voice_session_started / turn.start fires.
        using var mfSession = MediaFoundationSession.Acquire();

        var watcher = new TelemetryWatcher(opts.TelemetryDir);
        watcher.PrimeBaseline();

        var displays = ScreenVideoRecorder.EnumerateDisplays();
        DisplayMonitorInfo? selectedDisplay = displays.Count > 0
            ? (opts.Display <= displays.Count ? displays[opts.Display - 1] : displays[0])
            : null;
        string displayDesc = selectedDisplay is not null
            ? $"#{selectedDisplay.Index} ({selectedDisplay.Width}x{selectedDisplay.Height}{(selectedDisplay.IsPrimary ? ", primary" : "")})"
            : $"#{opts.Display}";

        DaemonLogger.Info(
            $"Watching CopilotSkydive telemetry: {Path.GetFullPath(opts.TelemetryDir)} " +
            $"-> output root: {Path.GetFullPath(opts.OutDir)} (prefix=copilot-auto-*)");
        DaemonLogger.Info(string.Create(
            CultureInfo.InvariantCulture,
            $"Capture settings: display={displayDesc} | fps={opts.Fps} | mic={opts.WithMic} | clicks={opts.ShowClicks} " +
            $"| stop_grace={opts.StopGraceSec:0.##}s | idle_timeout={opts.IdleTimeoutSec:0.##}s | voice_idle_timeout={opts.VoiceIdleTimeoutSec:0.##}s " +
            $"| max_turn_stall={opts.MaxActiveTurnStallSec:0.##}s | poll={opts.PollIntervalSec:0.##}s | pid={myPid}"));

        RecordingBundleSession? activeSession = null;
        bool sessionAppWasRunning = false;
        bool cachedAppRunning = false;
        long lastAppCheckTick = 0;
        int sessionsCompleted = 0;

        bool IsCopilotAppRunningCached(bool forceRefresh = false)
        {
            long nowTick = Stopwatch.GetTimestamp();
            if (forceRefresh || lastAppCheckTick == 0 || Stopwatch.GetElapsedTime(lastAppCheckTick, nowTick).TotalSeconds >= 1.0)
            {
                cachedAppRunning = DaemonControl.GetRunningCopilotSkydivePids().Length > 0;
                lastAppCheckTick = nowTick;
            }
            return cachedAppRunning;
        }

        void PublishStatus()
        {
            DaemonControl.WriteStatus(new DaemonStatusSnapshot(
                Pid: myPid,
                StartedAt: startedAtIso,
                UpdatedAt: DateTimeOffset.Now.ToString("O"),
                TelemetryDir: Path.GetFullPath(opts.TelemetryDir),
                OutputDir: Path.GetFullPath(opts.OutDir),
                Display: opts.Display,
                Fps: opts.Fps,
                WithMic: opts.WithMic,
                ShowClicks: opts.ShowClicks,
                ActiveRecording: activeSession is not null,
                ActiveSid: activeSession?.Sid,
                ActiveBundleDir: activeSession?.BundleDir,
                SessionsCompleted: sessionsCompleted,
                PollIntervalSec: opts.PollIntervalSec,
                VoiceIdleTimeoutSec: opts.VoiceIdleTimeoutSec), opts.StateDir);
        }

        PublishStatus();
        int pollMs = Math.Max(25, (int)Math.Round(opts.PollIntervalSec * 1000.0));
        long lastStatusTick = Stopwatch.GetTimestamp();

        try
        {
            while (Volatile.Read(ref stopRequested) == 0 && !stopEvent.WaitOne(0))
            {
                var newEvents = watcher.PollNewEvents();
                foreach (var evt in newEvents)
                {
                    if (activeSession is null)
                    {
                        if (TelemetryClassifier.IsStartTrigger(evt.EventName))
                        {
                            try
                            {
                                activeSession = new RecordingBundleSession(
                                    sid: evt.SessionId,
                                    outRoot: opts.OutDir,
                                    telemetryDir: opts.TelemetryDir,
                                    display: opts.Display,
                                    fps: opts.Fps,
                                    withMic: opts.WithMic,
                                    showClicks: opts.ShowClicks,
                                    triggerSource: $"copilot_telemetry:{evt.EventName}");
                                activeSession.Start();
                                activeSession.RecordEvent(evt);
                                sessionAppWasRunning = IsCopilotAppRunningCached(forceRefresh: true);
                                PublishStatus();
                            }
                            catch (Exception ex)
                            {
                                DaemonLogger.Warn($"Failed starting recording session: {ex.Message}");
                                activeSession = null;
                                sessionAppWasRunning = false;
                            }
                        }
                    }
                    else
                    {
                        activeSession.RecordEvent(evt);
                    }
                }

                if (activeSession is not null)
                {
                    if (!sessionAppWasRunning && IsCopilotAppRunningCached())
                    {
                        sessionAppWasRunning = true;
                    }

                    string? stopReason = activeSession.EvaluateStopReason(
                        stopGraceSec: opts.StopGraceSec,
                        idleTimeoutSec: opts.IdleTimeoutSec,
                        voiceIdleTimeoutSec: opts.VoiceIdleTimeoutSec,
                        maxActiveTurnStallSec: opts.MaxActiveTurnStallSec,
                        isCopilotAppRunning: () => IsCopilotAppRunningCached(),
                        appWasRunningAtStart: sessionAppWasRunning);

                    if (stopReason is not null)
                    {
                        activeSession.Stop(stopReason);
                        activeSession = null;
                        sessionAppWasRunning = false;
                        sessionsCompleted++;
                        PublishStatus();
                    }
                }

                if (Stopwatch.GetElapsedTime(lastStatusTick).TotalSeconds >= 5.0)
                {
                    PublishStatus();
                    lastStatusTick = Stopwatch.GetTimestamp();
                }

                if (stopEvent.WaitOne(pollMs))
                {
                    DaemonLogger.Info("Received graceful stop signal, shutting down...");
                    break;
                }
            }
        }
        finally
        {
            Console.CancelKeyPress -= cancelHandler;
            AppDomain.CurrentDomain.ProcessExit -= processExitHandler;

            if (activeSession is not null)
            {
                activeSession.Stop("daemon_shutdown");
                activeSession = null;
                sessionsCompleted++;
            }

            PublishStatus();
            DaemonControl.ClearPidIfOwner(myPid, opts.StateDir);
            DaemonLogger.Info($"Daemon exited cleanly (pid={myPid}, sessions={sessionsCompleted}).");
        }

        return 0;
    }

    private static int RunRecord(RecordOptions opts)
    {
        using var mfSession = MediaFoundationSession.Acquire();
        string outPath = Path.GetFullPath(opts.OutPath);
        Console.WriteLine(string.Create(
            CultureInfo.InvariantCulture,
            $"Recording display #{opts.Display} for {opts.Seconds:0.0}s at {opts.Fps}fps (mic={opts.WithMic}, clicks={opts.ShowClicks}) -> {outPath}"));

        using var recorder = new ScreenVideoRecorder(
            outputPath: outPath,
            displayIndex: opts.Display,
            fps: opts.Fps,
            withMic: opts.WithMic,
            showClicks: opts.ShowClicks);

        recorder.Start();
        using var stopEvt = new ManualResetEventSlim(false);
        ConsoleCancelEventHandler handler = (_, e) =>
        {
            e.Cancel = true;
            stopEvt.Set();
        };
        Console.CancelKeyPress += handler;
        try
        {
            stopEvt.Wait(TimeSpan.FromSeconds(opts.Seconds));
        }
        finally
        {
            Console.CancelKeyPress -= handler;
        }

        RecorderStopResult result = recorder.Stop();
        long bytes = File.Exists(outPath) ? new FileInfo(outPath).Length : 0;

        if (!string.IsNullOrEmpty(result.Warning))
            Console.WriteLine($"Warning: {result.Warning}");

        if (!result.Succeeded)
        {
            Console.Error.WriteLine($"Recording failed: {result.Error ?? "unknown error"}");
            return 1;
        }

        Console.WriteLine(string.Create(
            CultureInfo.InvariantCulture,
            $"Saved {outPath} ({bytes / (1024.0 * 1024.0):F2} MB, {bytes} bytes, {result.Width}x{result.Height}, {result.FramesEncoded} frames, mic_active={result.MicActive})"));
        return 0;
    }

    private static async Task<int> RunExtractFramesAsync(ExtractFramesOptions opts)
    {
        using var mfSession = MediaFoundationSession.Acquire();
        VideoExtractionResult res = await VideoFrameExtractor.ExtractFramesAsync(
            videoPath: opts.VideoPath,
            outputDir: opts.OutDir,
            everySeconds: opts.EverySeconds,
            maxFrames: opts.MaxFrames,
            format: opts.Format).ConfigureAwait(false);

        Console.WriteLine(
            $"Extracted {res.Frames.Count} frame(s) ({res.Width}x{res.Height}, decoded {res.TotalDecodedSamples} video samples) -> {res.OutputDirectory}");
        foreach (var f in res.Frames)
        {
            Console.WriteLine(string.Create(
                CultureInfo.InvariantCulture,
                $"  [{f.Index:00}] t={f.TimestampSec:0.00}s luma={f.MeanLuma:0.0} -> {f.FilePath}"));
        }
        return 0;
    }

    private static void PrintUsage()
    {
        Console.WriteLine(
            """
            skydive-auto-record (Windows Native)
            Non-invasive auto screen-recording (H.264/AAC MP4) + telemetry archive helper for Copilot Skydive.

            Usage:
              skydive-auto-record start [options]           Start background watcher daemon
              skydive-auto-record stop [--state-dir DIR]    Gracefully stop background daemon (finalizes MP4 cleanly)
              skydive-auto-record status [--state-dir DIR]  Show daemon & Skydive.Windows status
              skydive-auto-record watch [options]           Run telemetry watcher in foreground
              skydive-auto-record record [options]          One-shot manual screen recording to MP4
              skydive-auto-record extract-frames <file.mp4> [--out DIR] [--every 1.0] [--max 12] [--format jpg|png]

            Watch / Start options:
              --out-dir, --copilot-out-dir DIR              Output root (default: %USERPROFILE%\Desktop\copilot-skydive-logs)
              --telemetry-dir, --copilot-telemetry-dir DIR  Telemetry dir (default: %LOCALAPPDATA%\CopilotSkydive\telemetry)
              --display N                                   Display index, 1 = primary (default: 1)
              --fps N                                       Capture framerate 1..60 (default: 15)
              --copilot-stop-grace SEC                      Seconds after turn.done before stopping (default: 8.0)
              --idle-timeout SEC                            Idle timeout in seconds (default: 15.0)
              --voice-idle-timeout SEC                      Idle timeout while voice mic session is open (default: 65.0)
              --max-turn-stall SEC                          Max active-turn stall seconds (default: 60.0)
              --poll-interval SEC                           JSONL poll interval in seconds (default: 0.10)
              --no-clicks / --show-clicks                   Disable / enable click highlight rings (default: on)
              --no-mic / --with-mic                         Disable / enable shared-mode mic audio (default: on)

            Record options:
              --seconds N                                   Duration in seconds (default: 5.0)
              --out FILE                                    Output .mp4 path (default: recording.mp4)
              --display N | --fps N | --no-clicks | --no-mic
            """);
    }
}
