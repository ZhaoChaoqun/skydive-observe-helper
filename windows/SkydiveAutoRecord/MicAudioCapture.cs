using System.Runtime.InteropServices;

namespace SkydiveAutoRecord;

/// <summary>
/// Shared-mode Windows microphone capture via winmm.dll (WASAPI shared-mode backed on Windows 10/11),
/// delivering 44.1 kHz / 16-bit / mono PCM frames suitable for Media Foundation AAC encoding
/// without conflicting with Skydive.Windows's concurrent shared-mode mic capture.
/// </summary>
internal sealed class MicAudioCapture : IDisposable
{
    public const int SampleRate = 44100;
    public const int Channels = 1;
    public const int BitsPerSample = 16;
    public const int BlockAlign = Channels * (BitsPerSample / 8);
    public const int AvgBytesPerSec = SampleRate * BlockAlign;

    private const uint WAVE_MAPPER = 0xFFFFFFFF;
    private const uint CALLBACK_EVENT = 0x00050000;
    private const ushort WAVE_FORMAT_PCM = 1;
    private const uint WHDR_DONE = 0x00000001;
    private const int BufferCount = 8;
    private const int BufferDurationMs = 40;

    private readonly Action<byte[], int> _onPcmData;
    private readonly AutoResetEvent _bufferEvent = new(false);
    private nint _hWaveIn;
    private readonly GCHandle[] _bufferHandles = new GCHandle[BufferCount];
    private readonly byte[][] _buffers = new byte[BufferCount][];
    private readonly nint[] _headerPtrs = new nint[BufferCount];
    private Thread? _pumpThread;
    private volatile bool _stopping;
    private bool _disposed;

    public MicAudioCapture(Action<byte[], int> onPcmData)
    {
        _onPcmData = onPcmData ?? throw new ArgumentNullException(nameof(onPcmData));
    }

    public bool TryStart(out string? error)
    {
        error = null;
        try
        {
            uint numDevs = waveInGetNumDevs();
            if (numDevs == 0)
            {
                error = "No audio input device available.";
                return false;
            }

            var wfx = new WAVEFORMATEX
            {
                wFormatTag = WAVE_FORMAT_PCM,
                nChannels = Channels,
                nSamplesPerSec = SampleRate,
                nAvgBytesPerSec = AvgBytesPerSec,
                nBlockAlign = BlockAlign,
                wBitsPerSample = BitsPerSample,
                cbSize = 0
            };

            uint mmResult = waveInOpen(
                out _hWaveIn,
                WAVE_MAPPER,
                ref wfx,
                _bufferEvent.SafeWaitHandle.DangerousGetHandle(),
                0,
                CALLBACK_EVENT);
            if (mmResult != 0 || _hWaveIn == 0)
            {
                error = $"waveInOpen failed (mmResult={mmResult}).";
                return false;
            }

            int bufferBytes = AvgBytesPerSec * BufferDurationMs / 1000;
            // Align to BlockAlign
            bufferBytes = (bufferBytes / BlockAlign) * BlockAlign;

            int headerSize = Marshal.SizeOf<WAVEHDR>();
            for (int i = 0; i < BufferCount; i++)
            {
                _buffers[i] = new byte[bufferBytes];
                _bufferHandles[i] = GCHandle.Alloc(_buffers[i], GCHandleType.Pinned);
                _headerPtrs[i] = Marshal.AllocHGlobal(headerSize);

                var hdr = new WAVEHDR
                {
                    lpData = _bufferHandles[i].AddrOfPinnedObject(),
                    dwBufferLength = (uint)bufferBytes,
                    dwBytesRecorded = 0,
                    dwUser = i,
                    dwFlags = 0,
                    dwLoops = 0,
                    lpNext = 0,
                    reserved = 0
                };
                Marshal.StructureToPtr(hdr, _headerPtrs[i], false);

                uint prepRes = waveInPrepareHeader(_hWaveIn, _headerPtrs[i], (uint)headerSize);
                if (prepRes != 0)
                {
                    error = $"waveInPrepareHeader failed (mmResult={prepRes}).";
                    CleanupWaveIn();
                    return false;
                }

                uint addRes = waveInAddBuffer(_hWaveIn, _headerPtrs[i], (uint)headerSize);
                if (addRes != 0)
                {
                    error = $"waveInAddBuffer failed (mmResult={addRes}).";
                    CleanupWaveIn();
                    return false;
                }
            }

            uint startRes = waveInStart(_hWaveIn);
            if (startRes != 0)
            {
                error = $"waveInStart failed (mmResult={startRes}).";
                CleanupWaveIn();
                return false;
            }

            _stopping = false;
            _pumpThread = new Thread(PumpLoop)
            {
                IsBackground = true,
                Name = "SkydiveAutoRecord.MicPump"
            };
            _pumpThread.Start();
            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            CleanupWaveIn();
            return false;
        }
    }

    private void PumpLoop()
    {
        int headerSize = Marshal.SizeOf<WAVEHDR>();
        int nextBufferIndex = 0;
        while (!_stopping)
        {
            _bufferEvent.WaitOne(20);
            if (_stopping || _hWaveIn == 0)
                break;

            // Drain completed buffers in strict FIFO ring order so PCM chunks stay chronological.
            for (int visited = 0; visited < BufferCount && !_stopping; visited++)
            {
                int i = nextBufferIndex;
                nint hdrPtr = _headerPtrs[i];
                if (hdrPtr == 0)
                    break;

                var hdr = Marshal.PtrToStructure<WAVEHDR>(hdrPtr);
                if ((hdr.dwFlags & WHDR_DONE) == 0)
                    break;

                int recorded = (int)Math.Min(hdr.dwBytesRecorded, (uint)_buffers[i].Length);
                if (recorded > 0)
                {
                    try
                    {
                        _onPcmData(_buffers[i], recorded);
                    }
                    catch
                    {
                        // Never crash pump thread on callback errors.
                    }
                }

                if (!_stopping)
                {
                    hdr.dwBytesRecorded = 0;
                    hdr.dwFlags &= ~WHDR_DONE;
                    Marshal.StructureToPtr(hdr, hdrPtr, false);
                    _ = waveInAddBuffer(_hWaveIn, hdrPtr, (uint)headerSize);
                }

                nextBufferIndex = (nextBufferIndex + 1) % BufferCount;
            }
        }
    }

    public void Stop()
    {
        if (_stopping)
            return;

        _stopping = true;
        try { _bufferEvent.Set(); } catch { }

        if (_hWaveIn != 0)
        {
            try { _ = waveInStop(_hWaveIn); } catch { }
            try { _ = waveInReset(_hWaveIn); } catch { }
        }

        if (_pumpThread is not null && _pumpThread.IsAlive)
        {
            _pumpThread.Join(1500);
        }
        _pumpThread = null;

        CleanupWaveIn();
    }

    private void CleanupWaveIn()
    {
        int headerSize = Marshal.SizeOf<WAVEHDR>();
        if (_hWaveIn != 0)
        {
            try { _ = waveInReset(_hWaveIn); } catch { }
            for (int i = 0; i < BufferCount; i++)
            {
                if (_headerPtrs[i] != 0)
                {
                    try { _ = waveInUnprepareHeader(_hWaveIn, _headerPtrs[i], (uint)headerSize); } catch { }
                }
            }
            try { _ = waveInClose(_hWaveIn); } catch { }
            _hWaveIn = 0;
        }

        for (int i = 0; i < BufferCount; i++)
        {
            if (_headerPtrs[i] != 0)
            {
                Marshal.FreeHGlobal(_headerPtrs[i]);
                _headerPtrs[i] = 0;
            }
            if (_bufferHandles[i].IsAllocated)
            {
                _bufferHandles[i].Free();
            }
        }
    }

    public void Dispose()
    {
        if (_disposed)
            return;
        _disposed = true;
        Stop();
        _bufferEvent.Dispose();
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WAVEFORMATEX
    {
        public ushort wFormatTag;
        public ushort nChannels;
        public uint nSamplesPerSec;
        public uint nAvgBytesPerSec;
        public ushort nBlockAlign;
        public ushort wBitsPerSample;
        public ushort cbSize;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WAVEHDR
    {
        public nint lpData;
        public uint dwBufferLength;
        public uint dwBytesRecorded;
        public nint dwUser;
        public uint dwFlags;
        public uint dwLoops;
        public nint lpNext;
        public nint reserved;
    }

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInGetNumDevs();

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInOpen(
        out nint phwi,
        uint uDeviceID,
        ref WAVEFORMATEX pwfx,
        nint dwCallback,
        nint dwInstance,
        uint fdwOpen);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInPrepareHeader(nint hwi, nint pwh, uint cbwh);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInUnprepareHeader(nint hwi, nint pwh, uint cbwh);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInAddBuffer(nint hwi, nint pwh, uint cbwh);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInStart(nint hwi);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInStop(nint hwi);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInReset(nint hwi);

    [DllImport("winmm.dll", ExactSpelling = true)]
    private static extern uint waveInClose(nint hwi);
}
