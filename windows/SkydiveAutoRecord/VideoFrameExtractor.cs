using System.Globalization;
using System.Runtime.InteropServices;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;
using static SkydiveAutoRecord.MediaFoundationInterop;

namespace SkydiveAutoRecord;

internal sealed record ExtractedFrameInfo(
    int Index,
    double TimestampSec,
    string FilePath,
    int Width,
    int Height,
    double MeanLuma,
    (byte R, byte G, byte B) TopQuarterCenterRgb,
    (byte R, byte G, byte B) BottomQuarterCenterRgb);

internal sealed record VideoExtractionResult(
    string VideoPath,
    string OutputDirectory,
    int Width,
    int Height,
    int TotalDecodedSamples,
    IReadOnlyList<ExtractedFrameInfo> Frames);

/// <summary>
/// Built-in Media Foundation IMFSourceReader + WinRT WIC frame extractor so users and Claude
/// can inspect recorded H.264 MP4 clips without needing ffmpeg installed.
/// </summary>
internal static class VideoFrameExtractor
{
    public static async Task<VideoExtractionResult> ExtractFramesAsync(
        string videoPath,
        string? outputDir = null,
        double everySeconds = 1.0,
        int maxFrames = 12,
        string format = "jpg",
        CancellationToken ct = default)
    {
        string fullVideoPath = Path.GetFullPath(videoPath);
        if (!File.Exists(fullVideoPath))
            throw new FileNotFoundException($"Video file not found: {fullVideoPath}", fullVideoPath);

        string resolvedOutDir = string.IsNullOrWhiteSpace(outputDir)
            ? Path.Combine(
                Path.GetDirectoryName(fullVideoPath) ?? Environment.CurrentDirectory,
                Path.GetFileNameWithoutExtension(fullVideoPath) + "-frames")
            : Path.GetFullPath(outputDir);
        Directory.CreateDirectory(resolvedOutDir);

        double stepSec = Math.Max(0.05, everySeconds);
        int limit = Math.Clamp(maxFrames, 1, 500);
        bool usePng = string.Equals(format, "png", StringComparison.OrdinalIgnoreCase);
        string ext = usePng ? "png" : "jpg";

        ThrowIfFailed(MFStartup(MF_VERSION, MFSTARTUP_NOSOCKET), "MFStartup");
        IMFAttributes? attrs = null;
        IMFSourceReader? reader = null;
        IMFMediaType? requestedType = null;
        IMFMediaType? currentType = null;

        try
        {
            ThrowIfFailed(MFCreateAttributes(out attrs, 2), "MFCreateAttributes(reader)");
            ThrowIfFailed(attrs.SetUINT32(MF_SOURCE_READER_ENABLE_VIDEO_PROCESSING, 1u), "SetUINT32(VideoProcessing)");

            ThrowIfFailed(MFCreateSourceReaderFromURL(fullVideoPath, attrs, out reader), "MFCreateSourceReaderFromURL");

            // Select only first video stream to avoid unnecessary audio decoding overhead.
            _ = reader.SetStreamSelection(MF_SOURCE_READER_ALL_STREAMS, false);
            ThrowIfFailed(reader.SetStreamSelection(MF_SOURCE_READER_FIRST_VIDEO_STREAM, true), "SetStreamSelection(video)");

            ThrowIfFailed(MFCreateMediaType(out requestedType), "MFCreateMediaType(RGB32)");
            ThrowIfFailed(requestedType.SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video), "requestedType.MajorType");
            ThrowIfFailed(requestedType.SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32), "requestedType.Subtype");
            ThrowIfFailed(reader.SetCurrentMediaType(MF_SOURCE_READER_FIRST_VIDEO_STREAM, 0, requestedType), "SetCurrentMediaType(RGB32)");

            var geom = ReadCurrentVideoGeometry(reader);

            var extracted = new List<ExtractedFrameInfo>(limit);
            long nextTarget100ns = 0;
            long step100ns = (long)Math.Round(stepSec * 10_000_000.0);
            int totalSamples = 0;
            byte[]? topDownBgra = null;

            while (extracted.Count < limit && !ct.IsCancellationRequested)
            {
                int hr = reader.ReadSample(
                    MF_SOURCE_READER_FIRST_VIDEO_STREAM,
                    0,
                    out _,
                    out uint streamFlags,
                    out long timestamp100ns,
                    out IMFSample? sample);
                ThrowIfFailed(hr, "IMFSourceReader.ReadSample");

                try
                {
                    if ((streamFlags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED) != 0)
                    {
                        geom = ReadCurrentVideoGeometry(reader);
                        topDownBgra = null;
                    }

                    if ((streamFlags & MF_SOURCE_READERF_ENDOFSTREAM) != 0)
                        break;

                    if (sample is null)
                        continue;

                    totalSamples++;
                    if (extracted.Count > 0 && timestamp100ns < nextTarget100ns)
                        continue;

                    int width = geom.DisplayWidth;
                    int height = geom.DisplayHeight;
                    int needed = width * height * 4;
                    if (topDownBgra is null || topDownBgra.Length != needed)
                        topDownBgra = new byte[needed];

                    CopySampleToTopDownBgra(sample, geom, topDownBgra);

                    double tsSec = Math.Max(0.0, timestamp100ns / 10_000_000.0);
                    int idx = extracted.Count + 1;
                    string fileName = string.Create(
                        CultureInfo.InvariantCulture,
                        $"frame_{idx:000}_{tsSec:F2}s.{ext}");
                    string outPath = Path.Combine(resolvedOutDir, fileName);

                    await SaveTopDownBgraAsync(topDownBgra, width, height, outPath, usePng, ct).ConfigureAwait(false);

                    double meanLuma = ComputeMeanLuma(topDownBgra, width, height);
                    var topRgb = SampleRgb(topDownBgra, width, height, width / 2, Math.Max(0, height / 4));
                    var botRgb = SampleRgb(topDownBgra, width, height, width / 2, Math.Min(height - 1, height * 3 / 4));

                    extracted.Add(new ExtractedFrameInfo(
                        Index: idx,
                        TimestampSec: Math.Round(tsSec, 3),
                        FilePath: outPath,
                        Width: width,
                        Height: height,
                        MeanLuma: Math.Round(meanLuma, 2),
                        TopQuarterCenterRgb: topRgb,
                        BottomQuarterCenterRgb: botRgb));

                    nextTarget100ns = timestamp100ns + step100ns;
                }
                finally
                {
                    SafeRelease(sample);
                }
            }

            return new VideoExtractionResult(
                VideoPath: fullVideoPath,
                OutputDirectory: resolvedOutDir,
                Width: geom.DisplayWidth,
                Height: geom.DisplayHeight,
                TotalDecodedSamples: totalSamples,
                Frames: extracted);
        }
        finally
        {
            SafeRelease(currentType);
            SafeRelease(requestedType);
            SafeRelease(reader);
            SafeRelease(attrs);
            _ = MFShutdown();
        }
    }

    private readonly record struct VideoGeometry(
        int CodedWidth,
        int CodedHeight,
        int OffsetX,
        int OffsetY,
        int DisplayWidth,
        int DisplayHeight,
        int Stride);

    private static VideoGeometry ReadCurrentVideoGeometry(IMFSourceReader reader)
    {
        IMFMediaType? mediaType = null;
        try
        {
            ThrowIfFailed(reader.GetCurrentMediaType(MF_SOURCE_READER_FIRST_VIDEO_STREAM, out mediaType), "GetCurrentMediaType");
            ThrowIfFailed(mediaType.GetUINT64(MF_MT_FRAME_SIZE, out ulong packedSize), "GetUINT64(MF_MT_FRAME_SIZE)");
            var (w, h) = UnpackRatio(packedSize);
            int codedWidth = (int)w;
            int codedHeight = (int)h;

            int stride = codedWidth * 4;
            if (mediaType.GetUINT32(MF_MT_DEFAULT_STRIDE, out uint rawStride) >= 0)
            {
                int signedStride = unchecked((int)rawStride);
                if (signedStride != 0)
                    stride = signedStride;
            }

            int offsetX = 0;
            int offsetY = 0;
            int dispW = codedWidth;
            int dispH = codedHeight;

            // Honor H.264 crop aperture (e.g. 1920x1088 coded -> 1920x1080 display).
            byte[] apertureBlob = new byte[16];
            if (mediaType.GetBlob(MF_MT_MINIMUM_DISPLAY_APERTURE, apertureBlob, 16, 0) >= 0)
            {
                int ox = BitConverter.ToInt16(apertureBlob, 2);
                int oy = BitConverter.ToInt16(apertureBlob, 6);
                int cx = BitConverter.ToInt32(apertureBlob, 8);
                int cy = BitConverter.ToInt32(apertureBlob, 12);
                if (ox >= 0 && oy >= 0 && cx > 0 && cy > 0 && ox + cx <= codedWidth && oy + cy <= codedHeight)
                {
                    offsetX = ox;
                    offsetY = oy;
                    dispW = cx;
                    dispH = cy;
                }
            }

            return new VideoGeometry(codedWidth, codedHeight, offsetX, offsetY, dispW, dispH, stride);
        }
        finally
        {
            SafeRelease(mediaType);
        }
    }

    private static unsafe void CopySampleToTopDownBgra(
        IMFSample sample,
        VideoGeometry geom,
        byte[] topDownDst)
    {
        IMFMediaBuffer? buffer = null;
        bool locked = false;
        try
        {
            ThrowIfFailed(sample.ConvertToContiguousBuffer(out buffer), "ConvertToContiguousBuffer");
            ThrowIfFailed(buffer.Lock(out nint srcPtr, out _, out uint currentLen), "IMFMediaBuffer.Lock(read)");
            locked = true;

            int dstRowBytes = geom.DisplayWidth * 4;
            int xByteOffset = geom.OffsetX * 4;
            int absStride = Math.Abs(geom.Stride);
            if (absStride < geom.CodedWidth * 4)
                absStride = geom.CodedWidth * 4;

            byte* baseSrc = (byte*)srcPtr;
            int availableBytes = (int)currentLen;
            bool bottomUp = geom.Stride < 0;

            fixed (byte* baseDst = topDownDst)
            {
                for (int y = 0; y < geom.DisplayHeight; y++)
                {
                    int codedRow = geom.OffsetY + y;
                    int srcRow = bottomUp ? (geom.CodedHeight - 1 - codedRow) : codedRow;
                    long srcOffset = (long)srcRow * absStride + xByteOffset;
                    if (srcOffset < 0 || srcOffset + dstRowBytes > availableBytes)
                        break;

                    System.Buffer.MemoryCopy(baseSrc + srcOffset, baseDst + (long)y * dstRowBytes, dstRowBytes, dstRowBytes);
                }
            }
        }
        finally
        {
            if (locked && buffer is not null)
            {
                try { _ = buffer.Unlock(); } catch { }
            }
            SafeRelease(buffer);
        }
    }

    private static async Task SaveTopDownBgraAsync(
        byte[] bgra,
        int width,
        int height,
        string filePath,
        bool usePng,
        CancellationToken ct)
    {
        using var dataWriter = new DataWriter();
        dataWriter.WriteBytes(bgra);
        IBuffer ibuf = dataWriter.DetachBuffer();

        using var bitmap = SoftwareBitmap.CreateCopyFromBuffer(
            ibuf,
            BitmapPixelFormat.Bgra8,
            width,
            height,
            BitmapAlphaMode.Ignore);

        using var memStream = new InMemoryRandomAccessStream();
        BitmapEncoder encoder;
        if (usePng)
        {
            encoder = await BitmapEncoder.CreateAsync(BitmapEncoder.PngEncoderId, memStream).AsTask(ct).ConfigureAwait(false);
        }
        else
        {
            var opts = new BitmapPropertySet
            {
                { "ImageQuality", new BitmapTypedValue(0.88f, global::Windows.Foundation.PropertyType.Single) }
            };
            encoder = await BitmapEncoder.CreateAsync(BitmapEncoder.JpegEncoderId, memStream, opts).AsTask(ct).ConfigureAwait(false);
        }

        encoder.SetSoftwareBitmap(bitmap);
        await encoder.FlushAsync().AsTask(ct).ConfigureAwait(false);

        memStream.Seek(0);
        using Stream readStream = memStream.AsStreamForRead();
        using var outFile = new FileStream(filePath, FileMode.Create, FileAccess.Write, FileShare.Read);
        await readStream.CopyToAsync(outFile, ct).ConfigureAwait(false);
    }

    private static double ComputeMeanLuma(byte[] bgra, int width, int height)
    {
        int stepX = Math.Max(1, width / 64);
        int stepY = Math.Max(1, height / 64);
        double sum = 0;
        int count = 0;
        for (int y = 0; y < height; y += stepY)
        {
            int rowOff = y * width * 4;
            for (int x = 0; x < width; x += stepX)
            {
                int idx = rowOff + x * 4;
                byte b = bgra[idx];
                byte g = bgra[idx + 1];
                byte r = bgra[idx + 2];
                sum += 0.299 * r + 0.587 * g + 0.114 * b;
                count++;
            }
        }
        return count > 0 ? sum / count : 0.0;
    }

    private static (byte R, byte G, byte B) SampleRgb(byte[] bgra, int width, int height, int x, int y)
    {
        int cx = Math.Clamp(x, 0, width - 1);
        int cy = Math.Clamp(y, 0, height - 1);
        int idx = (cy * width + cx) * 4;
        return (bgra[idx + 2], bgra[idx + 1], bgra[idx]);
    }
}
