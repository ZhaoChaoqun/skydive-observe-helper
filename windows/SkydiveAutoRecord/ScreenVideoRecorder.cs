using System.Collections.Concurrent;
using System.Diagnostics;
using System.Runtime.InteropServices;
using static SkydiveAutoRecord.MediaFoundationInterop;

namespace SkydiveAutoRecord;

internal sealed record DisplayMonitorInfo(
    int Index,
    nint Handle,
    int Left,
    int Top,
    int Width,
    int Height,
    bool IsPrimary);

internal sealed record RecorderStopResult(
    bool Succeeded,
    int FramesEncoded,
    int Width,
    int Height,
    bool MicActive,
    string? Warning,
    string? Error);

/// <summary>
/// Low-level Media Foundation H.264 (+ optional AAC) MP4 writer accepting top-down BGRA32 frames.
/// Exposed internally so unit/integration tests can directly verify H.264 encode/decode orientation.
/// </summary>
internal sealed class MfMp4Writer : IDisposable
{
    private readonly object _writeLock = new();
    private IMFSinkWriter? _sinkWriter;
    private uint _videoStreamIndex;
    private uint _audioStreamIndex;
    private bool _hasAudioStream;
    private MediaFoundationSession? _mfSession;
    private bool _finalized;
    private bool _disposed;
    private long _lastVideoSampleTime100ns = -1;
    private long _nextAudioSampleTime100ns;
    private bool _audioAnchored;

    public int Width { get; }
    public int Height { get; }
    public int Fps { get; }
    public bool HasAudioStream => _hasAudioStream;
    public int VideoFramesWritten { get; private set; }
    public long AudioBytesWritten { get; private set; }
    public string? InitWarning { get; private set; }

    public MfMp4Writer(string outputPath, int width, int height, int fps, bool enableAudio, int bitrateBps = 0)
    {
        if (width <= 0 || height <= 0 || (width & 1) != 0 || (height & 1) != 0)
            throw new ArgumentException($"H.264 requires positive even dimensions, got {width}x{height}.");
        if (fps <= 0 || fps > 120)
            throw new ArgumentOutOfRangeException(nameof(fps));

        Width = width;
        Height = height;
        Fps = fps;

        string fullPath = Path.GetFullPath(outputPath);
        string? dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir))
            Directory.CreateDirectory(dir);
        if (File.Exists(fullPath))
            File.Delete(fullPath);

        int resolvedBitrate = bitrateBps > 0
            ? bitrateBps
            : ComputeDefaultBitrate(width, height, fps);

        _mfSession = MediaFoundationSession.Acquire();

        try
        {
            InitializeSinkWriter(fullPath, resolvedBitrate, enableAudio);
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    private static int ComputeDefaultBitrate(int width, int height, int fps)
    {
        // Target crisp desktop UI text at 15fps (~4 Mbps for 1920x1280) while scaling cleanly.
        double pixelFactor = (width * (double)height) / (1920.0 * 1080.0);
        double fpsFactor = Math.Max(0.5, fps / 15.0);
        int bps = (int)Math.Round(4_000_000.0 * Math.Clamp(pixelFactor, 0.25, 1.5) * Math.Clamp(fpsFactor, 0.5, 2.0));
        return Math.Clamp(bps, 1_000_000, 12_000_000);
    }

    private void InitializeSinkWriter(string outputPath, int bitrateBps, bool enableAudio)
    {
        // Try hardware transforms first, then fall back to software MFT if driver rejects config.
        Exception? lastErr = null;
        foreach (bool useHardware in new[] { true, false })
        {
            // Try with audio (if requested), then video-only fallback if AAC MFT isn't available.
            bool[] audioAttempts = enableAudio ? [true, false] : [false];
            foreach (bool tryAudio in audioAttempts)
            {
                IMFAttributes? attrs = null;
                IMFSinkWriter? writer = null;
                IMFMediaType? videoOut = null;
                IMFMediaType? videoIn = null;
                IMFMediaType? audioOut = null;
                IMFMediaType? audioIn = null;
                try
                {
                    if (File.Exists(outputPath))
                        File.Delete(outputPath);

                    ThrowIfFailed(MFCreateAttributes(out attrs, 2), "MFCreateAttributes");
                    ThrowIfFailed(attrs.SetUINT32(MF_READWRITE_ENABLE_HARDWARE_TRANSFORMS, useHardware ? 1u : 0u), "SetUINT32(HW)");
                    ThrowIfFailed(attrs.SetUINT32(MF_SINK_WRITER_DISABLE_THROTTLING, 1u), "SetUINT32(DisableThrottling)");

                    ThrowIfFailed(MFCreateSinkWriterFromURL(outputPath, 0, attrs, out writer), "MFCreateSinkWriterFromURL");

                    // Video output: H.264 Main profile
                    ThrowIfFailed(MFCreateMediaType(out videoOut), "MFCreateMediaType(videoOut)");
                    ThrowIfFailed(videoOut.SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video), "videoOut.MajorType");
                    ThrowIfFailed(videoOut.SetGUID(MF_MT_SUBTYPE, MFVideoFormat_H264), "videoOut.Subtype");
                    ThrowIfFailed(videoOut.SetUINT32(MF_MT_AVG_BITRATE, (uint)bitrateBps), "videoOut.Bitrate");
                    ThrowIfFailed(videoOut.SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive), "videoOut.Interlace");
                    ThrowIfFailed(videoOut.SetUINT64(MF_MT_FRAME_SIZE, PackRatio((uint)Width, (uint)Height)), "videoOut.FrameSize");
                    ThrowIfFailed(videoOut.SetUINT64(MF_MT_FRAME_RATE, PackRatio((uint)Fps, 1u)), "videoOut.FrameRate");
                    ThrowIfFailed(videoOut.SetUINT64(MF_MT_PIXEL_ASPECT_RATIO, PackRatio(1u, 1u)), "videoOut.PAR");
                    ThrowIfFailed(videoOut.SetUINT32(MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_Main), "videoOut.H264Profile");
                    ThrowIfFailed(writer.AddStream(videoOut, out uint vStreamIdx), "AddStream(video)");

                    // Video input: top-down RGB32 (BGRA) with explicit positive default stride
                    ThrowIfFailed(MFCreateMediaType(out videoIn), "MFCreateMediaType(videoIn)");
                    ThrowIfFailed(videoIn.SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video), "videoIn.MajorType");
                    ThrowIfFailed(videoIn.SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32), "videoIn.Subtype");
                    ThrowIfFailed(videoIn.SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive), "videoIn.Interlace");
                    ThrowIfFailed(videoIn.SetUINT64(MF_MT_FRAME_SIZE, PackRatio((uint)Width, (uint)Height)), "videoIn.FrameSize");
                    ThrowIfFailed(videoIn.SetUINT64(MF_MT_FRAME_RATE, PackRatio((uint)Fps, 1u)), "videoIn.FrameRate");
                    ThrowIfFailed(videoIn.SetUINT64(MF_MT_PIXEL_ASPECT_RATIO, PackRatio(1u, 1u)), "videoIn.PAR");
                    ThrowIfFailed(videoIn.SetUINT32(MF_MT_DEFAULT_STRIDE, (uint)(Width * 4)), "videoIn.DefaultStride");
                    ThrowIfFailed(writer.SetInputMediaType(vStreamIdx, videoIn, null), "SetInputMediaType(video)");

                    uint aStreamIdx = 0;
                    if (tryAudio)
                    {
                        ThrowIfFailed(MFCreateMediaType(out audioOut), "MFCreateMediaType(audioOut)");
                        ThrowIfFailed(audioOut.SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio), "audioOut.MajorType");
                        ThrowIfFailed(audioOut.SetGUID(MF_MT_SUBTYPE, MFAudioFormat_AAC), "audioOut.Subtype");
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, MicAudioCapture.BitsPerSample), "audioOut.Bits");
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, MicAudioCapture.SampleRate), "audioOut.Rate");
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, MicAudioCapture.Channels), "audioOut.Channels");
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AUDIO_AVG_BYTES_PER_SECOND, 12000u), "audioOut.AvgBytes"); // 96 kbps AAC
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AAC_PAYLOAD_TYPE, 0u), "audioOut.PayloadType");
                        ThrowIfFailed(audioOut.SetUINT32(MF_MT_AAC_AUDIO_PROFILE_LEVEL_INDICATION, 0x29u), "audioOut.ProfileLevel");
                        ThrowIfFailed(writer.AddStream(audioOut, out aStreamIdx), "AddStream(audio)");

                        ThrowIfFailed(MFCreateMediaType(out audioIn), "MFCreateMediaType(audioIn)");
                        ThrowIfFailed(audioIn.SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio), "audioIn.MajorType");
                        ThrowIfFailed(audioIn.SetGUID(MF_MT_SUBTYPE, MFAudioFormat_PCM), "audioIn.Subtype");
                        ThrowIfFailed(audioIn.SetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, MicAudioCapture.BitsPerSample), "audioIn.Bits");
                        ThrowIfFailed(audioIn.SetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, MicAudioCapture.SampleRate), "audioIn.Rate");
                        ThrowIfFailed(audioIn.SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, MicAudioCapture.Channels), "audioIn.Channels");
                        ThrowIfFailed(audioIn.SetUINT32(MF_MT_AUDIO_BLOCK_ALIGNMENT, MicAudioCapture.BlockAlign), "audioIn.BlockAlign");
                        ThrowIfFailed(audioIn.SetUINT32(MF_MT_AUDIO_AVG_BYTES_PER_SECOND, MicAudioCapture.AvgBytesPerSec), "audioIn.AvgBytes");
                        ThrowIfFailed(writer.SetInputMediaType(aStreamIdx, audioIn, null), "SetInputMediaType(audio)");
                    }

                    ThrowIfFailed(writer.BeginWriting(), "BeginWriting");

                    _sinkWriter = writer;
                    _videoStreamIndex = vStreamIdx;
                    _audioStreamIndex = aStreamIdx;
                    _hasAudioStream = tryAudio;
                    if (enableAudio && !tryAudio)
                    {
                        InitWarning = "AAC audio stream unavailable; fell back to video-only H.264 MP4.";
                    }
                    else if (!useHardware)
                    {
                        InitWarning = "Hardware H.264 transform unavailable; using software H.264 encoder.";
                    }

                    writer = null; // Ownership transferred
                    return;
                }
                catch (Exception ex)
                {
                    lastErr = ex;
                    SafeRelease(writer);
                }
                finally
                {
                    SafeRelease(audioIn);
                    SafeRelease(audioOut);
                    SafeRelease(videoIn);
                    SafeRelease(videoOut);
                    SafeRelease(attrs);
                }
            }
        }

        throw new InvalidOperationException("Failed to initialize Media Foundation H.264 MP4 SinkWriter.", lastErr);
    }

    public unsafe void WriteVideoFrame(ReadOnlySpan<byte> topDownBgra, long sampleTime100ns, long sampleDuration100ns)
    {
        int expectedBytes = Width * Height * 4;
        if (topDownBgra.Length < expectedBytes)
            throw new ArgumentException($"Frame buffer too small: {topDownBgra.Length} < {expectedBytes}.");

        lock (_writeLock)
        {
            if (_disposed || _finalized || _sinkWriter is null)
                return;

            if (sampleTime100ns <= _lastVideoSampleTime100ns)
                sampleTime100ns = _lastVideoSampleTime100ns + 1;
            _lastVideoSampleTime100ns = sampleTime100ns;

            IMFSample? sample = null;
            IMFMediaBuffer? buffer = null;
            bool locked = false;
            try
            {
                ThrowIfFailed(MFCreateMemoryBuffer((uint)expectedBytes, out buffer), "MFCreateMemoryBuffer(video)");
                ThrowIfFailed(buffer.Lock(out nint dstPtr, out _, out _), "IMFMediaBuffer.Lock(video)");
                locked = true;

                fixed (byte* srcPtr = topDownBgra)
                {
                    Buffer.MemoryCopy(srcPtr, (void*)dstPtr, expectedBytes, expectedBytes);
                }

                ThrowIfFailed(buffer.Unlock(), "IMFMediaBuffer.Unlock(video)");
                locked = false;
                ThrowIfFailed(buffer.SetCurrentLength((uint)expectedBytes), "IMFMediaBuffer.SetCurrentLength(video)");

                ThrowIfFailed(MFCreateSample(out sample), "MFCreateSample(video)");
                ThrowIfFailed(sample.AddBuffer(buffer), "IMFSample.AddBuffer(video)");
                ThrowIfFailed(sample.SetSampleTime(sampleTime100ns), "IMFSample.SetSampleTime(video)");
                ThrowIfFailed(sample.SetSampleDuration(sampleDuration100ns), "IMFSample.SetSampleDuration(video)");

                ThrowIfFailed(_sinkWriter.WriteSample(_videoStreamIndex, sample), "WriteSample(video)");
                VideoFramesWritten++;
            }
            finally
            {
                if (locked && buffer is not null)
                {
                    try { _ = buffer.Unlock(); } catch { }
                }
                SafeRelease(sample);
                SafeRelease(buffer);
            }
        }
    }

    public unsafe void WriteAudioPcm(byte[] pcmBytes, int count, long anchorWallClock100ns)
    {
        if (count <= 0)
            return;

        lock (_writeLock)
        {
            if (_disposed || _finalized || _sinkWriter is null || !_hasAudioStream)
                return;

            if (!_audioAnchored)
            {
                _nextAudioSampleTime100ns = Math.Max(0, anchorWallClock100ns);
                _audioAnchored = true;
            }

            long duration100ns = (long)count * 10_000_000L / MicAudioCapture.AvgBytesPerSec;
            if (duration100ns <= 0)
                return;

            long sampleTime = _nextAudioSampleTime100ns;
            _nextAudioSampleTime100ns += duration100ns;

            IMFSample? sample = null;
            IMFMediaBuffer? buffer = null;
            bool locked = false;
            try
            {
                ThrowIfFailed(MFCreateMemoryBuffer((uint)count, out buffer), "MFCreateMemoryBuffer(audio)");
                ThrowIfFailed(buffer.Lock(out nint dstPtr, out _, out _), "IMFMediaBuffer.Lock(audio)");
                locked = true;

                fixed (byte* srcPtr = pcmBytes)
                {
                    Buffer.MemoryCopy(srcPtr, (void*)dstPtr, count, count);
                }

                ThrowIfFailed(buffer.Unlock(), "IMFMediaBuffer.Unlock(audio)");
                locked = false;
                ThrowIfFailed(buffer.SetCurrentLength((uint)count), "IMFMediaBuffer.SetCurrentLength(audio)");

                ThrowIfFailed(MFCreateSample(out sample), "MFCreateSample(audio)");
                ThrowIfFailed(sample.AddBuffer(buffer), "IMFSample.AddBuffer(audio)");
                ThrowIfFailed(sample.SetSampleTime(sampleTime), "IMFSample.SetSampleTime(audio)");
                ThrowIfFailed(sample.SetSampleDuration(duration100ns), "IMFSample.SetSampleDuration(audio)");

                ThrowIfFailed(_sinkWriter.WriteSample(_audioStreamIndex, sample), "WriteSample(audio)");
                AudioBytesWritten += count;
            }
            finally
            {
                if (locked && buffer is not null)
                {
                    try { _ = buffer.Unlock(); } catch { }
                }
                SafeRelease(sample);
                SafeRelease(buffer);
            }
        }
    }

    public void FinalizeFile()
    {
        lock (_writeLock)
        {
            if (_finalized || _sinkWriter is null)
                return;
            _finalized = true;
            try
            {
                ThrowIfFailed(_sinkWriter.Finalize(), "IMFSinkWriter.Finalize");
            }
            finally
            {
                SafeRelease(_sinkWriter);
                _sinkWriter = null;
            }
        }
    }

    public void Dispose()
    {
        lock (_writeLock)
        {
            if (_disposed)
                return;
            _disposed = true;

            if (_sinkWriter is not null)
            {
                if (!_finalized)
                {
                    _finalized = true;
                    try { _ = _sinkWriter.Finalize(); } catch { }
                }
                SafeRelease(_sinkWriter);
                _sinkWriter = null;
            }

            if (_mfSession is not null)
            {
                _mfSession.Dispose();
                _mfSession = null;
            }
        }
    }
}

/// <summary>
/// Captures a target Windows display at configurable FPS with live OS cursor + optional click highlight rings
/// and optional shared-mode microphone audio, encoding natively to H.264 (+ AAC) MP4 via Media Foundation.
/// </summary>
internal sealed class ScreenVideoRecorder : IDisposable
{
    public const int DefaultMaxWidth = 1920;

    private const uint MONITORINFOF_PRIMARY = 0x00000001;
    private const uint SRCCOPY = 0x00CC0020;
    private const int HALFTONE = 4;
    private const uint DIB_RGB_COLORS = 0;
    private const int CURSOR_SHOWING = 0x00000001;
    private const uint DI_NORMAL = 0x0003;
    private const int VK_LBUTTON = 0x01;
    private const int VK_RBUTTON = 0x02;

    private sealed record ClickRipple(double NormX, double NormY, long StartTick, bool IsRightClick);

    private readonly string _outputPath;
    private readonly int _displayIndex;
    private readonly int _fps;
    private readonly bool _withMic;
    private readonly bool _showClicks;
    private readonly int _maxWidth;

    private readonly CancellationTokenSource _cts = new();
    private readonly ConcurrentQueue<byte[]> _earlyAudioQueue = new();
    private readonly object _audioStateLock = new();
    private Thread? _captureThread;
    private MfMp4Writer? _writer;
    private MicAudioCapture? _mic;
    private Stopwatch? _clock;
    private bool _writerReady;
    private long _earlyAudioBufferedBytes;
    private long _earlyAudioBytesDrained;
    private long _audioBytesWritten;
    private int _videoWidth;
    private int _videoHeight;
    private bool _micActive;
    private string? _warning;
    private string? _fatalError;
    private int _framesEncoded;
    private volatile bool _stopped;
    private bool _disposed;

    public ScreenVideoRecorder(
        string outputPath,
        int displayIndex = 1,
        int fps = 15,
        bool withMic = true,
        bool showClicks = true,
        int maxWidth = DefaultMaxWidth)
    {
        _outputPath = Path.GetFullPath(outputPath);
        _displayIndex = Math.Max(1, displayIndex);
        _fps = Math.Clamp(fps, 1, 60);
        _withMic = withMic;
        _showClicks = showClicks;
        _maxWidth = Math.Clamp(maxWidth, 320, 3840);
    }

    public bool IsAlive => !_stopped && _captureThread is { IsAlive: true };
    public int VideoWidth => _videoWidth;
    public int VideoHeight => _videoHeight;
    public bool MicActive => _micActive;
    public int FramesEncoded => Volatile.Read(ref _framesEncoded);
    public long AudioBytesWritten => Interlocked.Read(ref _audioBytesWritten);
    public long EarlyAudioBytesDrained => Interlocked.Read(ref _earlyAudioBytesDrained);

    public static IReadOnlyList<DisplayMonitorInfo> EnumerateDisplays()
    {
        var raw = new List<(nint Handle, int Left, int Top, int Width, int Height, bool IsPrimary)>();
        EnumDisplayMonitors(0, 0, (hMonitor, _, _, _) =>
        {
            var info = new MONITORINFO { cbSize = Marshal.SizeOf<MONITORINFO>() };
            if (GetMonitorInfoW(hMonitor, ref info))
            {
                int w = info.rcMonitor.Right - info.rcMonitor.Left;
                int h = info.rcMonitor.Bottom - info.rcMonitor.Top;
                if (w > 0 && h > 0)
                {
                    bool isPrimary = (info.dwFlags & MONITORINFOF_PRIMARY) != 0;
                    raw.Add((hMonitor, info.rcMonitor.Left, info.rcMonitor.Top, w, h, isPrimary));
                }
            }
            return true;
        }, 0);

        // Sort Display #1 = primary monitor, then remaining monitors left-to-right, top-to-bottom.
        raw.Sort((a, b) =>
        {
            int p = b.IsPrimary.CompareTo(a.IsPrimary);
            if (p != 0) return p;
            int lx = a.Left.CompareTo(b.Left);
            return lx != 0 ? lx : a.Top.CompareTo(b.Top);
        });

        var result = new List<DisplayMonitorInfo>(raw.Count);
        for (int i = 0; i < raw.Count; i++)
        {
            var item = raw[i];
            result.Add(new DisplayMonitorInfo(i + 1, item.Handle, item.Left, item.Top, item.Width, item.Height, item.IsPrimary));
        }
        return result;
    }

    public static (int OutWidth, int OutHeight) ComputeTargetDimensions(int srcWidth, int srcHeight, int maxWidth)
    {
        double scale = srcWidth > maxWidth ? (double)maxWidth / srcWidth : 1.0;
        int w = Math.Max(2, (int)Math.Round(srcWidth * scale) & ~1);
        int h = Math.Max(2, (int)Math.Round(srcHeight * scale) & ~1);
        return (w, h);
    }

    public void Start()
    {
        var displays = EnumerateDisplays();
        if (displays.Count == 0)
            throw new InvalidOperationException("No active displays found.");

        DisplayMonitorInfo monitor = _displayIndex <= displays.Count
            ? displays[_displayIndex - 1]
            : displays[0];

        (_videoWidth, _videoHeight) = ComputeTargetDimensions(monitor.Width, monitor.Height, _maxWidth);

        // Kick off IMFSinkWriter creation in parallel while starting MicAudioCapture immediately.
        // Early PCM packets captured during SinkWriter spin-up are queued in _earlyAudioQueue
        // and drained starting at sampleTime = 0 as soon as BeginWriting() completes.
        Task<MfMp4Writer> writerTask = Task.Run(() =>
            new MfMp4Writer(_outputPath, _videoWidth, _videoHeight, _fps, enableAudio: _withMic));

        string? micWarning = null;
        if (_withMic)
        {
            _mic = new MicAudioCapture(OnMicPcmData);
            if (_mic.TryStart(out string? micErr))
            {
                // Anchor shared A/V clock right when waveInStart begins capturing PCM.
                _clock = Stopwatch.StartNew();
                _micActive = true;
            }
            else
            {
                _micActive = false;
                micWarning = $"Mic unavailable ({micErr}); recording video track without mic audio.";
                _mic.Dispose();
                _mic = null;
            }
        }

        MfMp4Writer writer;
        try
        {
            writer = writerTask.GetAwaiter().GetResult();
        }
        catch
        {
            StopAndDisposeMic();
            ClearEarlyAudioQueue();
            throw;
        }

        _writer = writer;
        _warning = writer.InitWarning;
        if (!string.IsNullOrEmpty(micWarning))
        {
            _warning = string.IsNullOrEmpty(_warning) ? micWarning : $"{_warning}; {micWarning}";
        }

        if (_micActive && !writer.HasAudioStream)
        {
            // AAC stream unavailable; tear down mic cleanly.
            StopAndDisposeMic();
            ClearEarlyAudioQueue();
            _micActive = false;
        }

        _clock ??= Stopwatch.StartNew();

        if (_micActive && writer.HasAudioStream)
        {
            lock (_audioStateLock)
            {
                long drained = 0;
                while (_earlyAudioQueue.TryDequeue(out byte[]? earlyPcm))
                {
                    writer.WriteAudioPcm(earlyPcm, earlyPcm.Length, anchorWallClock100ns: 0);
                    drained += earlyPcm.Length;
                }
                _earlyAudioBufferedBytes = 0;
                Interlocked.Add(ref _earlyAudioBytesDrained, drained);
                _writerReady = true;
            }
        }

        _captureThread = new Thread(() => CaptureLoop(monitor, _cts.Token))
        {
            IsBackground = true,
            Name = "SkydiveAutoRecord.ScreenCapture"
        };
        _captureThread.Start();
    }

    private void OnMicPcmData(byte[] pcm, int count)
    {
        if (count <= 0 || _stopped)
            return;

        lock (_audioStateLock)
        {
            if (_stopped)
                return;

            if (_writerReady && _writer is not null)
            {
                // Anchor at 0 for the very first sample (matches waveInStart == _clock t=0);
                // subsequent samples advance strictly by PCM sample duration.
                _writer.WriteAudioPcm(pcm, count, anchorWallClock100ns: 0);
                return;
            }

            // Cap pre-buffer at ~10 seconds as a safety bound while IMFSinkWriter spins up.
            const long maxEarlyBufferBytes = MicAudioCapture.AvgBytesPerSec * 10L;
            if (_earlyAudioBufferedBytes + count <= maxEarlyBufferBytes)
            {
                byte[] copy = GC.AllocateUninitializedArray<byte>(count);
                Buffer.BlockCopy(pcm, 0, copy, 0, count);
                _earlyAudioQueue.Enqueue(copy);
                _earlyAudioBufferedBytes += count;
            }
        }
    }

    private void StopAndDisposeMic()
    {
        try
        {
            _mic?.Stop();
            _mic?.Dispose();
            _mic = null;
        }
        catch
        {
            // Best-effort audio teardown.
        }
    }

    private void ClearEarlyAudioQueue()
    {
        lock (_audioStateLock)
        {
            while (_earlyAudioQueue.TryDequeue(out _)) { }
            _earlyAudioBufferedBytes = 0;
        }
    }

    public RecorderStopResult Stop()
    {
        if (_stopped)
        {
            return new RecorderStopResult(
                Succeeded: _fatalError is null && File.Exists(_outputPath),
                FramesEncoded: Volatile.Read(ref _framesEncoded),
                Width: _videoWidth,
                Height: _videoHeight,
                MicActive: _micActive,
                Warning: _warning,
                Error: _fatalError);
        }

        _stopped = true;
        try { _cts.Cancel(); } catch { }

        if (_captureThread is not null && _captureThread.IsAlive)
        {
            _captureThread.Join(10_000);
        }

        StopAndDisposeMic();

        lock (_audioStateLock)
        {
            _writerReady = false;
            while (_earlyAudioQueue.TryDequeue(out _)) { }
            _earlyAudioBufferedBytes = 0;
        }

        try
        {
            if (_writer is not null)
            {
                Interlocked.Exchange(ref _audioBytesWritten, _writer.AudioBytesWritten);
                _writer.FinalizeFile();
            }
        }
        catch (Exception ex)
        {
            _fatalError ??= $"Finalize failed: {ex.Message}";
        }
        finally
        {
            _writer?.Dispose();
            _writer = null;
        }

        bool ok = _fatalError is null && File.Exists(_outputPath) && new FileInfo(_outputPath).Length > 0;
        return new RecorderStopResult(
            Succeeded: ok,
            FramesEncoded: Volatile.Read(ref _framesEncoded),
            Width: _videoWidth,
            Height: _videoHeight,
            MicActive: _micActive,
            Warning: _warning,
            Error: _fatalError);
    }

    private unsafe void CaptureLoop(DisplayMonitorInfo monitor, CancellationToken ct)
    {
        int srcW = monitor.Width;
        int srcH = monitor.Height;
        int dstW = _videoWidth;
        int dstH = _videoHeight;
        int frameBytes = dstW * dstH * 4;
        long frameDuration100ns = 10_000_000L / _fps;
        double frameIntervalMs = 1000.0 / _fps;

        nint screenDc = GetDC(0);
        if (screenDc == 0)
        {
            _fatalError = "GetDC(0) returned null.";
            return;
        }

        nint fullMemDc = 0;
        nint fullBmp = 0;
        nint oldFullBmp = 0;
        nint scaledMemDc = 0;
        nint dibSection = 0;
        nint oldScaledBmp = 0;
        nint dibBitsPtr = 0;

        bool needsScale = srcW != dstW || srcH != dstH;
        var ripples = new List<ClickRipple>(8);
        bool prevLeftDown = false;
        bool prevRightDown = false;
        byte[] workBuffer = new byte[frameBytes];
        bool hasValidFrame = false;

        try
        {
            // Target top-down 32-bit BGRA DIB section directly matching MFVideoFormat_RGB32 positive stride.
            scaledMemDc = CreateCompatibleDC(screenDc);
            if (scaledMemDc == 0)
                throw new InvalidOperationException("CreateCompatibleDC(scaled) failed.");

            var bmi = new BITMAPINFO
            {
                bmiHeader = new BITMAPINFOHEADER
                {
                    biSize = (uint)Marshal.SizeOf<BITMAPINFOHEADER>(),
                    biWidth = dstW,
                    biHeight = -dstH, // negative = top-down BGRA
                    biPlanes = 1,
                    biBitCount = 32,
                    biCompression = 0
                }
            };

            dibSection = CreateDIBSection(scaledMemDc, ref bmi, DIB_RGB_COLORS, out dibBitsPtr, 0, 0);
            if (dibSection == 0 || dibBitsPtr == 0)
                throw new InvalidOperationException("CreateDIBSection failed.");

            oldScaledBmp = SelectObject(scaledMemDc, dibSection);
            if (needsScale)
            {
                _ = SetStretchBltMode(scaledMemDc, HALFTONE);
                _ = SetBrushOrgEx(scaledMemDc, 0, 0, 0);

                fullMemDc = CreateCompatibleDC(screenDc);
                if (fullMemDc == 0)
                    throw new InvalidOperationException("CreateCompatibleDC(full) failed.");
                fullBmp = CreateCompatibleBitmap(screenDc, srcW, srcH);
                if (fullBmp == 0)
                    throw new InvalidOperationException("CreateCompatibleBitmap(full) failed.");
                oldFullBmp = SelectObject(fullMemDc, fullBmp);
            }

            nint captureTargetDc = needsScale ? fullMemDc : scaledMemDc;
            var clock = _clock ?? Stopwatch.StartNew();
            double loopStartMs = clock.Elapsed.TotalMilliseconds;
            long frameIndex = 0;

            while (!ct.IsCancellationRequested)
            {
                long actualNow100ns = GetElapsed100ns(clock);
                // Anchor frame 0 at sampleTime = 0 spanning through frame 1 so video starts cleanly at t=0
                // with zero black gap while every subsequent frame tracks the exact shared A/V Stopwatch.
                long sampleTime100ns = frameIndex == 0 ? 0 : actualNow100ns;
                long sampleDuration100ns = frameIndex == 0
                    ? actualNow100ns + frameDuration100ns
                    : frameDuration100ns;

                bool captured = BitBlt(captureTargetDc, 0, 0, srcW, srcH, screenDc, monitor.Left, monitor.Top, SRCCOPY);
                if (captured)
                {
                    DrawLiveCursor(captureTargetDc, monitor.Left, monitor.Top);

                    if (needsScale)
                    {
                        _ = StretchBlt(scaledMemDc, 0, 0, dstW, dstH, fullMemDc, 0, 0, srcW, srcH, SRCCOPY);
                    }

                    // Ensure GDI commands finish flushing into DIB section before reading pixels.
                    _ = GdiFlush();

                    fixed (byte* dstCopyPtr = workBuffer)
                    {
                        Buffer.MemoryCopy((void*)dibBitsPtr, dstCopyPtr, frameBytes, frameBytes);
                    }
                    hasValidFrame = true;
                }

                if (_showClicks)
                {
                    PollClickState(monitor, ref prevLeftDown, ref prevRightDown, ripples);
                    if (hasValidFrame && ripples.Count > 0)
                    {
                        RenderClickRipples(workBuffer, dstW, dstH, ripples);
                    }
                }

                if (hasValidFrame && _writer is not null)
                {
                    _writer.WriteVideoFrame(workBuffer, sampleTime100ns, sampleDuration100ns);
                    Interlocked.Increment(ref _framesEncoded);
                }

                frameIndex++;
                double nextDueMs = loopStartMs + frameIndex * frameIntervalMs;
                double remainingMs = nextDueMs - clock.Elapsed.TotalMilliseconds;
                if (remainingMs > 1.5)
                {
                    int sleepMs = (int)Math.Floor(remainingMs);
                    if (ct.WaitHandle.WaitOne(sleepMs))
                        break;
                }
            }
        }
        catch (Exception ex) when (!ct.IsCancellationRequested)
        {
            _fatalError = ex.Message;
        }
        finally
        {
            if (oldFullBmp != 0 && fullMemDc != 0) _ = SelectObject(fullMemDc, oldFullBmp);
            if (fullBmp != 0) _ = DeleteObject(fullBmp);
            if (fullMemDc != 0) _ = DeleteDC(fullMemDc);

            if (oldScaledBmp != 0 && scaledMemDc != 0) _ = SelectObject(scaledMemDc, oldScaledBmp);
            if (dibSection != 0) _ = DeleteObject(dibSection);
            if (scaledMemDc != 0) _ = DeleteDC(scaledMemDc);

            _ = ReleaseDC(0, screenDc);
        }
    }

    private static void DrawLiveCursor(nint targetDc, int monitorLeft, int monitorTop)
    {
        var ci = new CURSORINFO { cbSize = Marshal.SizeOf<CURSORINFO>() };
        if (!GetCursorInfo(ref ci) || (ci.flags & CURSOR_SHOWING) == 0 || ci.hCursor == 0)
            return;

        int hotX = 0;
        int hotY = 0;
        if (GetIconInfo(ci.hCursor, out var iconInfo))
        {
            hotX = iconInfo.xHotspot;
            hotY = iconInfo.yHotspot;
            if (iconInfo.hbmMask != 0) _ = DeleteObject(iconInfo.hbmMask);
            if (iconInfo.hbmColor != 0) _ = DeleteObject(iconInfo.hbmColor);
        }

        int drawX = ci.ptScreenPos.X - monitorLeft - hotX;
        int drawY = ci.ptScreenPos.Y - monitorTop - hotY;
        _ = DrawIconEx(targetDc, drawX, drawY, ci.hCursor, 0, 0, 0, 0, DI_NORMAL);
    }

    private static void PollClickState(
        DisplayMonitorInfo monitor,
        ref bool prevLeftDown,
        ref bool prevRightDown,
        List<ClickRipple> ripples)
    {
        bool leftDown = (GetAsyncKeyState(VK_LBUTTON) & 0x8000) != 0;
        bool rightDown = (GetAsyncKeyState(VK_RBUTTON) & 0x8000) != 0;
        long nowTick = Stopwatch.GetTimestamp();

        if ((leftDown && !prevLeftDown) || (rightDown && !prevRightDown))
        {
            if (GetCursorPos(out var pt))
            {
                double nx = (pt.X - monitor.Left) / (double)monitor.Width;
                double ny = (pt.Y - monitor.Top) / (double)monitor.Height;
                if (nx >= 0.0 && nx <= 1.0 && ny >= 0.0 && ny <= 1.0)
                {
                    if (leftDown && !prevLeftDown)
                        ripples.Add(new ClickRipple(nx, ny, nowTick, IsRightClick: false));
                    if (rightDown && !prevRightDown)
                        ripples.Add(new ClickRipple(nx, ny, nowTick, IsRightClick: true));
                }
            }
        }

        prevLeftDown = leftDown;
        prevRightDown = rightDown;

        // Expire ripples older than 380ms.
        const double maxAgeMs = 380.0;
        for (int i = ripples.Count - 1; i >= 0; i--)
        {
            if (Stopwatch.GetElapsedTime(ripples[i].StartTick, nowTick).TotalMilliseconds > maxAgeMs)
                ripples.RemoveAt(i);
        }
    }

    private static void RenderClickRipples(byte[] bgra, int width, int height, List<ClickRipple> ripples)
    {
        long nowTick = Stopwatch.GetTimestamp();
        const double maxAgeMs = 380.0;

        foreach (var r in ripples)
        {
            double ageMs = Stopwatch.GetElapsedTime(r.StartTick, nowTick).TotalMilliseconds;
            if (ageMs < 0 || ageMs > maxAgeMs)
                continue;

            double t = ageMs / maxAgeMs;
            double radius = 10.0 + t * 26.0;
            double thickness = 3.5;
            double alpha = (1.0 - t) * 0.85;

            int cx = (int)Math.Round(r.NormX * width);
            int cy = (int)Math.Round(r.NormY * height);

            // Left click: bright cyan-blue; Right click: warm coral-red
            byte cr = r.IsRightClick ? (byte)255 : (byte)56;
            byte cg = r.IsRightClick ? (byte)92 : (byte)166;
            byte cb = r.IsRightClick ? (byte)72 : (byte)255;

            int rOuter = (int)Math.Ceiling(radius + thickness + 1);
            int xMin = Math.Max(0, cx - rOuter);
            int xMax = Math.Min(width - 1, cx + rOuter);
            int yMin = Math.Max(0, cy - rOuter);
            int yMax = Math.Min(height - 1, cy + rOuter);

            for (int y = yMin; y <= yMax; y++)
            {
                double dy = y - cy;
                int rowOff = y * width * 4;
                for (int x = xMin; x <= xMax; x++)
                {
                    double dx = x - cx;
                    double dist = Math.Sqrt(dx * dx + dy * dy);
                    double ringDist = Math.Abs(dist - radius);
                    if (ringDist > thickness)
                        continue;

                    double edgeFade = 1.0 - (ringDist / thickness);
                    double a = alpha * edgeFade;
                    double invA = 1.0 - a;
                    int idx = rowOff + x * 4;
                    bgra[idx] = (byte)Math.Clamp((int)(bgra[idx] * invA + cb * a), 0, 255);
                    bgra[idx + 1] = (byte)Math.Clamp((int)(bgra[idx + 1] * invA + cg * a), 0, 255);
                    bgra[idx + 2] = (byte)Math.Clamp((int)(bgra[idx + 2] * invA + cr * a), 0, 255);
                }
            }
        }
    }

    private static long GetElapsed100ns(Stopwatch sw) =>
        (long)(sw.Elapsed.TotalSeconds * 10_000_000.0);

    public void Dispose()
    {
        if (_disposed)
            return;
        _disposed = true;
        _ = Stop();
        _cts.Dispose();
    }

    private delegate bool MonitorEnumProc(nint hMonitor, nint hdcMonitor, nint lprcMonitor, nint dwData);

    [StructLayout(LayoutKind.Sequential)]
    private struct NativePoint
    {
        public int X;
        public int Y;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MONITORINFO
    {
        public int cbSize;
        public NativeRect rcMonitor;
        public NativeRect rcWork;
        public uint dwFlags;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct CURSORINFO
    {
        public int cbSize;
        public int flags;
        public nint hCursor;
        public NativePoint ptScreenPos;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ICONINFO
    {
        [MarshalAs(UnmanagedType.Bool)]
        public bool fIcon;
        public int xHotspot;
        public int yHotspot;
        public nint hbmMask;
        public nint hbmColor;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BITMAPINFOHEADER
    {
        public uint biSize;
        public int biWidth;
        public int biHeight;
        public ushort biPlanes;
        public ushort biBitCount;
        public uint biCompression;
        public uint biSizeImage;
        public int biXPelsPerMeter;
        public int biYPelsPerMeter;
        public uint biClrUsed;
        public uint biClrImportant;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BITMAPINFO
    {
        public BITMAPINFOHEADER bmiHeader;
        public uint bmiColors;
    }

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool EnumDisplayMonitors(nint hdc, nint lprcClip, MonitorEnumProc lpfnEnum, nint dwData);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern bool GetMonitorInfoW(nint hMonitor, ref MONITORINFO lpmi);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern nint GetDC(nint hwnd);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int ReleaseDC(nint hwnd, nint hdc);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool GetCursorInfo(ref CURSORINFO pci);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool GetIconInfo(nint hIcon, out ICONINFO piconinfo);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool DrawIconEx(
        nint hdc,
        int xLeft,
        int yTop,
        nint hIcon,
        int cxWidth,
        int cyWidth,
        uint istepIfAniCur,
        nint hbrFlickerFreeDraw,
        uint diFlags);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool GetCursorPos(out NativePoint lpPoint);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern short GetAsyncKeyState(int vKey);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern nint CreateCompatibleDC(nint hdc);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool DeleteDC(nint hdc);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern nint CreateCompatibleBitmap(nint hdc, int cx, int cy);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern nint CreateDIBSection(
        nint hdc,
        ref BITMAPINFO pbmi,
        uint usage,
        out nint ppvBits,
        nint hSection,
        uint offset);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern nint SelectObject(nint hdc, nint h);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool DeleteObject(nint ho);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern int SetStretchBltMode(nint hdc, int mode);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool SetBrushOrgEx(nint hdc, int x, int y, nint lppt);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool BitBlt(
        nint hdcDest,
        int x,
        int y,
        int cx,
        int cy,
        nint hdcSrc,
        int x1,
        int y1,
        uint rop);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool StretchBlt(
        nint hdcDest,
        int xDest,
        int yDest,
        int wDest,
        int hDest,
        nint hdcSrc,
        int xSrc,
        int ySrc,
        int wSrc,
        int hSrc,
        uint rop);

    [DllImport("gdi32.dll", ExactSpelling = true)]
    private static extern bool GdiFlush();
}
