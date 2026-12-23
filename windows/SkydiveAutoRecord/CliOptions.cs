using System.Globalization;

namespace SkydiveAutoRecord;

internal sealed class WatchOptions
{
    public string OutDir { get; set; } = DefaultOutDir;
    public string TelemetryDir { get; set; } = DefaultTelemetryDir;
    public string StateDir { get; set; } = DaemonControl.DefaultStateDir;
    public string? LogFile { get; set; }
    public bool DaemonMode { get; set; }
    public int Display { get; set; } = 1;
    public int Fps { get; set; } = 15;
    public double StopGraceSec { get; set; } = 8.0;
    public double IdleTimeoutSec { get; set; } = 15.0;
    public double VoiceIdleTimeoutSec { get; set; } = 65.0;
    public double MaxActiveTurnStallSec { get; set; } = 60.0;
    public double PollIntervalSec { get; set; } = 0.10;
    public bool WithMic { get; set; } = true;
    public bool ShowClicks { get; set; } = true;

    public static string DefaultOutDir =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "copilot-skydive-logs");

    public static string DefaultTelemetryDir =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CopilotSkydive", "telemetry");
}

internal sealed class RecordOptions
{
    public string OutPath { get; set; } = "recording.mp4";
    public double Seconds { get; set; } = 5.0;
    public int Display { get; set; } = 1;
    public int Fps { get; set; } = 15;
    public bool WithMic { get; set; } = true;
    public bool ShowClicks { get; set; } = true;
}

internal sealed class ExtractFramesOptions
{
    public string VideoPath { get; set; } = string.Empty;
    public string? OutDir { get; set; }
    public double EverySeconds { get; set; } = 1.0;
    public int MaxFrames { get; set; } = 12;
    public string Format { get; set; } = "jpg";
}

internal static class CliOptionsParser
{
    public static WatchOptions ParseWatchOptions(string[] args, int startIndex)
    {
        var opts = new WatchOptions();
        for (int i = startIndex; i < args.Length; i++)
        {
            string arg = args[i];
            switch (arg)
            {
                case "--out-dir":
                case "--copilot-out-dir":
                    opts.OutDir = RequireValue(args, ref i, arg);
                    break;
                case "--telemetry-dir":
                case "--copilot-telemetry-dir":
                    opts.TelemetryDir = RequireValue(args, ref i, arg);
                    break;
                case "--state-dir":
                    opts.StateDir = RequireValue(args, ref i, arg);
                    break;
                case "--log-file":
                    opts.LogFile = RequireValue(args, ref i, arg);
                    break;
                case "--daemon-mode":
                    opts.DaemonMode = true;
                    break;
                case "--display":
                    opts.Display = ParseInt(RequireValue(args, ref i, arg), arg, 1, 16);
                    break;
                case "--fps":
                    opts.Fps = ParseInt(RequireValue(args, ref i, arg), arg, 1, 60);
                    break;
                case "--copilot-stop-grace":
                case "--stop-grace":
                    opts.StopGraceSec = ParseDouble(RequireValue(args, ref i, arg), arg, 0.5, 300.0);
                    break;
                case "--idle-timeout":
                    opts.IdleTimeoutSec = ParseDouble(RequireValue(args, ref i, arg), arg, 1.0, 600.0);
                    break;
                case "--voice-idle-timeout":
                    opts.VoiceIdleTimeoutSec = ParseDouble(RequireValue(args, ref i, arg), arg, 5.0, 600.0);
                    break;
                case "--max-turn-stall":
                    opts.MaxActiveTurnStallSec = ParseDouble(RequireValue(args, ref i, arg), arg, 5.0, 600.0);
                    break;
                case "--poll-interval":
                    opts.PollIntervalSec = ParseDouble(RequireValue(args, ref i, arg), arg, 0.05, 10.0);
                    break;
                case "--no-mic":
                    opts.WithMic = false;
                    break;
                case "--with-mic":
                    opts.WithMic = true;
                    break;
                case "--no-clicks":
                    opts.ShowClicks = false;
                    break;
                case "--show-clicks":
                    opts.ShowClicks = true;
                    break;
                case "--no-notify":
                    // Accepted for macOS CLI parity (Windows daemon logs cleanly without popups).
                    break;
                default:
                    throw new ArgumentException($"Unknown option: {arg}");
            }
        }
        return opts;
    }

    public static RecordOptions ParseRecordOptions(string[] args, int startIndex)
    {
        var opts = new RecordOptions();
        for (int i = startIndex; i < args.Length; i++)
        {
            string arg = args[i];
            switch (arg)
            {
                case "--out":
                case "-o":
                    opts.OutPath = RequireValue(args, ref i, arg);
                    break;
                case "--seconds":
                case "-s":
                    opts.Seconds = ParseDouble(RequireValue(args, ref i, arg), arg, 0.2, 3600.0);
                    break;
                case "--display":
                    opts.Display = ParseInt(RequireValue(args, ref i, arg), arg, 1, 16);
                    break;
                case "--fps":
                    opts.Fps = ParseInt(RequireValue(args, ref i, arg), arg, 1, 60);
                    break;
                case "--no-mic":
                    opts.WithMic = false;
                    break;
                case "--with-mic":
                    opts.WithMic = true;
                    break;
                case "--no-clicks":
                    opts.ShowClicks = false;
                    break;
                case "--show-clicks":
                    opts.ShowClicks = true;
                    break;
                default:
                    throw new ArgumentException($"Unknown option for record: {arg}");
            }
        }
        return opts;
    }

    public static ExtractFramesOptions ParseExtractOptions(string[] args, int startIndex)
    {
        var opts = new ExtractFramesOptions();
        for (int i = startIndex; i < args.Length; i++)
        {
            string arg = args[i];
            switch (arg)
            {
                case "--out":
                case "-o":
                    opts.OutDir = RequireValue(args, ref i, arg);
                    break;
                case "--every":
                    opts.EverySeconds = ParseDouble(RequireValue(args, ref i, arg), arg, 0.05, 3600.0);
                    break;
                case "--max":
                    opts.MaxFrames = ParseInt(RequireValue(args, ref i, arg), arg, 1, 500);
                    break;
                case "--format":
                    opts.Format = RequireValue(args, ref i, arg).Trim().ToLowerInvariant();
                    if (opts.Format is not ("jpg" or "jpeg" or "png"))
                        throw new ArgumentException($"Unsupported format '{opts.Format}'. Expected jpg or png.");
                    if (opts.Format == "jpeg") opts.Format = "jpg";
                    break;
                default:
                    if (!arg.StartsWith('-') && string.IsNullOrEmpty(opts.VideoPath))
                    {
                        opts.VideoPath = arg;
                    }
                    else
                    {
                        throw new ArgumentException($"Unknown option for extract-frames: {arg}");
                    }
                    break;
            }
        }

        if (string.IsNullOrWhiteSpace(opts.VideoPath))
            throw new ArgumentException("Missing required <video.mp4> path for extract-frames.");

        return opts;
    }

    private static string RequireValue(string[] args, ref int index, string flag)
    {
        if (index + 1 >= args.Length)
            throw new ArgumentException($"Option {flag} requires a value.");
        return args[++index];
    }

    private static int ParseInt(string value, string flag, int min, int max)
    {
        if (!int.TryParse(value, NumberStyles.Integer, CultureInfo.InvariantCulture, out int parsed))
            throw new ArgumentException($"Option {flag} expects an integer, got '{value}'.");
        return Math.Clamp(parsed, min, max);
    }

    private static double ParseDouble(string value, string flag, double min, double max)
    {
        if (!double.TryParse(value, NumberStyles.Float, CultureInfo.InvariantCulture, out double parsed) || !double.IsFinite(parsed))
            throw new ArgumentException($"Option {flag} expects a number, got '{value}'.");
        return Math.Clamp(parsed, min, max);
    }
}
