using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace SkydiveAutoRecord;

internal sealed record DaemonStatusSnapshot(
    int Pid,
    string StartedAt,
    string UpdatedAt,
    string TelemetryDir,
    string OutputDir,
    int Display,
    int Fps,
    bool WithMic,
    bool ShowClicks,
    bool ActiveRecording,
    string? ActiveSid,
    string? ActiveBundleDir,
    int SessionsCompleted,
    double PollIntervalSec = 0.10,
    double VoiceIdleTimeoutSec = 65.0);

internal static class DaemonLogger
{
    private static readonly object LockObj = new();
    private static readonly UTF8Encoding Utf8NoBom = new(encoderShouldEmitUTF8Identifier: false);
    private static string? _logFilePath;
    private static bool _writeToConsole = true;

    public static void Configure(string? logFilePath, bool writeToConsole)
    {
        lock (LockObj)
        {
            _logFilePath = string.IsNullOrWhiteSpace(logFilePath) ? null : Path.GetFullPath(logFilePath);
            _writeToConsole = writeToConsole;
            if (_logFilePath is not null)
            {
                string? dir = Path.GetDirectoryName(_logFilePath);
                if (!string.IsNullOrEmpty(dir))
                    Directory.CreateDirectory(dir);
            }
        }
    }

    public static void Info(string message) => WriteLine(message);
    public static void Warn(string message) => WriteLine($"WARN {message}");

    private static void WriteLine(string message)
    {
        string line = string.Create(
            CultureInfo.InvariantCulture,
            $"[{DateTime.Now:yyyy-MM-dd HH:mm:ss}] {message}");

        lock (LockObj)
        {
            if (_writeToConsole)
            {
                try { Console.WriteLine(line); } catch { }
            }

            if (_logFilePath is not null)
            {
                try
                {
                    using var fs = new FileStream(_logFilePath, FileMode.Append, FileAccess.Write, FileShare.ReadWrite);
                    byte[] bytes = Utf8NoBom.GetBytes(line + Environment.NewLine);
                    fs.Write(bytes, 0, bytes.Length);
                    fs.Flush();
                }
                catch
                {
                    // Best-effort file logging.
                }
            }
        }
    }
}

internal static class DaemonControl
{
    private static readonly UTF8Encoding Utf8NoBom = new(encoderShouldEmitUTF8Identifier: false);
    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        WriteIndented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    public static string DefaultStateDir =>
        Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SkydiveObserveHelper",
            "state");

    public static string PidFilePath(string? stateDir = null) =>
        Path.Combine(stateDir ?? DefaultStateDir, "daemon.pid");

    public static string LogFilePath(string? stateDir = null) =>
        Path.Combine(stateDir ?? DefaultStateDir, "daemon.log");

    public static string StatusFilePath(string? stateDir = null) =>
        Path.Combine(stateDir ?? DefaultStateDir, "daemon.status.json");

    public static string StopEventName(int pid) => $@"Local\SkydiveAutoRecord_Stop_{pid}";

    public static int? ReadRunningPid(string? stateDir = null)
    {
        string pidFile = PidFilePath(stateDir);
        if (!File.Exists(pidFile))
            return null;

        try
        {
            string raw = File.ReadAllText(pidFile, Encoding.UTF8).Trim();
            if (!int.TryParse(raw, NumberStyles.Integer, CultureInfo.InvariantCulture, out int pid) || pid <= 0)
                return null;

            using var proc = Process.GetProcessById(pid);
            if (proc.HasExited)
                return null;

            string name = proc.ProcessName;
            if (name.Contains("skydive-auto-record", StringComparison.OrdinalIgnoreCase) ||
                name.Equals("dotnet", StringComparison.OrdinalIgnoreCase))
            {
                return pid;
            }

            // PID was recycled by an unrelated process.
            return null;
        }
        catch
        {
            return null;
        }
    }

    public static void WritePid(int pid, string? stateDir = null)
    {
        string dir = stateDir ?? DefaultStateDir;
        Directory.CreateDirectory(dir);
        File.WriteAllText(PidFilePath(dir), pid.ToString(CultureInfo.InvariantCulture), Utf8NoBom);
    }

    public static void ClearPidIfOwner(int pid, string? stateDir = null)
    {
        string pidFile = PidFilePath(stateDir);
        try
        {
            if (File.Exists(pidFile) &&
                File.ReadAllText(pidFile, Encoding.UTF8).Trim() == pid.ToString(CultureInfo.InvariantCulture))
            {
                File.Delete(pidFile);
            }
        }
        catch
        {
            // Best-effort cleanup.
        }
    }

    public static void WriteStatus(DaemonStatusSnapshot snapshot, string? stateDir = null)
    {
        try
        {
            string dir = stateDir ?? DefaultStateDir;
            Directory.CreateDirectory(dir);
            string json = JsonSerializer.Serialize(snapshot, JsonOpts);
            File.WriteAllText(StatusFilePath(dir), json + "\n", Utf8NoBom);
        }
        catch
        {
            // Best-effort status file update.
        }
    }

    public static DaemonStatusSnapshot? ReadStatus(string? stateDir = null)
    {
        string path = StatusFilePath(stateDir);
        if (!File.Exists(path))
            return null;

        try
        {
            string json = File.ReadAllText(path, Encoding.UTF8);
            return JsonSerializer.Deserialize<DaemonStatusSnapshot>(json);
        }
        catch
        {
            return null;
        }
    }

    public static bool SignalGracefulStop(int pid)
    {
        try
        {
            using var evt = EventWaitHandle.OpenExisting(StopEventName(pid));
            evt.Set();
            return true;
        }
        catch
        {
            return false;
        }
    }

    public static int[] GetRunningCopilotSkydivePids()
    {
        try
        {
            var pids = new List<int>();
            foreach (var proc in Process.GetProcessesByName("Skydive.Windows"))
            {
                try
                {
                    if (!proc.HasExited)
                        pids.Add(proc.Id);
                }
                finally
                {
                    proc.Dispose();
                }
            }
            pids.Sort();
            return [.. pids];
        }
        catch
        {
            return [];
        }
    }
}
