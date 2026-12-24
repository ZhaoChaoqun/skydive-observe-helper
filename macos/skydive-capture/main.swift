import AVFoundation
import AudioToolbox
import CoreAudio
import CoreGraphics
import CoreMedia
import CoreVideo
import Foundation
import ScreenCaptureKit
import VideoToolbox

// MARK: - CLI Configuration

struct CaptureOptions {
    var outPath: String = ""
    var displayIndex: Int = 1 // 1-based, matching `screencapture -D`
    var maxWidth: Int = 1440  // 0 = native physical display width
    var fps: Int = 12
    var hevcQuality: Int = 45 // 1..100, matching ffmpeg hevc_videotoolbox -q:v
    var audioBitrateBps: Int = 64_000
    var codec: String = "hevc" // "hevc" or "h264"
    var withMic: Bool = true
    var withSystemAudio: Bool = true
    var showCursor: Bool = true
    var showClicks: Bool = true
    var checkOnly: Bool = false
}

func parseBitrateBps(_ raw: String, fallback: Int = 64_000) -> Int {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !trimmed.isEmpty else { return fallback }
    if trimmed.hasSuffix("k"), let val = Double(trimmed.dropLast()), val > 0 {
        return max(16_000, Int((val * 1000.0).rounded()))
    }
    if trimmed.hasSuffix("m"), let val = Double(trimmed.dropLast()), val > 0 {
        return max(16_000, Int((val * 1_000_000.0).rounded()))
    }
    if let val = Int(trimmed), val > 0 {
        return val < 1000 ? val * 1000 : val
    }
    return fallback
}

func parseArgs(_ argv: [String]) -> CaptureOptions? {
    var opts = CaptureOptions()
    var i = 1
    while i < argv.count {
        let arg = argv[i]
        func nextVal() -> String? {
            guard i + 1 < argv.count else { return nil }
            i += 1
            return argv[i]
        }
        switch arg {
        case "--out", "-o":
            guard let v = nextVal() else { return nil }
            opts.outPath = v
        case "--display", "-D":
            guard let v = nextVal(), let n = Int(v), n >= 1 else { return nil }
            opts.displayIndex = n
        case "--max-width":
            guard let v = nextVal(), let n = Int(v), n >= 0 else { return nil }
            opts.maxWidth = n
        case "--fps":
            guard let v = nextVal(), let n = Int(v), n >= 1, n <= 60 else { return nil }
            opts.fps = n
        case "--hevc-quality":
            guard let v = nextVal(), let n = Int(v), n >= 1, n <= 100 else { return nil }
            opts.hevcQuality = n
        case "--audio-bitrate":
            guard let v = nextVal() else { return nil }
            opts.audioBitrateBps = parseBitrateBps(v, fallback: opts.audioBitrateBps)
        case "--codec":
            guard let v = nextVal()?.lowercased(), v == "hevc" || v == "h264" else { return nil }
            opts.codec = v
        case "--with-mic":
            opts.withMic = true
        case "--no-mic":
            opts.withMic = false
        case "--with-system-audio":
            opts.withSystemAudio = true
        case "--no-system-audio":
            opts.withSystemAudio = false
        case "--show-clicks":
            opts.showClicks = true
        case "--no-show-clicks":
            opts.showClicks = false
        case "--no-cursor":
            opts.showCursor = false
        case "--check":
            opts.checkOnly = true
        case "--help", "-h":
            return nil
        default:
            fputs("skydive-capture: unknown argument: \(arg)\n", stderr)
            return nil
        }
        i += 1
    }
    if !opts.checkOnly && opts.outPath.isEmpty {
        return nil
    }
    return opts
}

func printUsage() {
    let msg = """
    Usage: skydive-capture --out <path.mov> [options]
      --display <1-based>        Display index matching screencapture -D (default: 1)
      --max-width <px>           Max output width, 0=native (default: 1440)
      --fps <1..60>              Target max FPS (default: 12)
      --hevc-quality <1..100>    VideoToolbox HEVC quality (default: 45)
      --audio-bitrate <rate>     AAC bitrate, e.g. 64k or 160k (default: 64k)
      --codec <hevc|h264>        Video codec (default: hevc)
      --with-mic / --no-mic      Capture default mic via AVCaptureSession (default: on)
      --with-system-audio / --no-system-audio
      --show-clicks / --no-show-clicks
      --check                    Print JSON capability check and exit 0
    """
    fputs(msg + "\n", stderr)
}

func emitJSONLine(_ obj: [String: Any], toStderr: Bool = false) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
          let line = String(data: data, encoding: .utf8) else { return }
    if toStderr {
        fputs(line + "\n", stderr)
        fflush(stderr)
    } else {
        fputs(line + "\n", stdout)
        fflush(stdout)
    }
}

// MARK: - CoreAudio Default Input Device Helpers

func getDefaultInputDeviceID() -> AudioDeviceID {
    var deviceID = AudioDeviceID(0)
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    let status = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &deviceID
    )
    return status == noErr ? deviceID : 0
}

func getAudioDeviceUID(_ deviceID: AudioDeviceID) -> String? {
    guard deviceID != 0 else { return nil }
    var uid: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioDevicePropertyDeviceUID,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    let status = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &uid)
    guard status == noErr, let cf = uid?.takeRetainedValue() else { return nil }
    return cf as String
}

// MARK: - Display Resolution Helpers

func resolveTargetDisplay(displays: [SCDisplay], oneBasedIndex: Int) -> SCDisplay? {
    guard !displays.isEmpty else { return nil }
    var activeCount: UInt32 = 0
    CGGetActiveDisplayList(0, nil, &activeCount)
    if activeCount > 0 {
        var activeIDs = [CGDirectDisplayID](repeating: 0, count: Int(activeCount))
        if CGGetActiveDisplayList(activeCount, &activeIDs, &activeCount) == .success {
            let idx = min(max(0, oneBasedIndex - 1), Int(activeCount) - 1)
            let targetID = activeIDs[idx]
            if let match = displays.first(where: { $0.displayID == targetID }) {
                return match
            }
        }
    }
    let mainID = CGMainDisplayID()
    if let main = displays.first(where: { $0.displayID == mainID }) {
        return main
    }
    return displays.first
}

func computeOutputDimensions(display: SCDisplay, maxWidth: Int) -> (width: Int, height: Int) {
    var physW = display.width
    var physH = display.height
    if let mode = CGDisplayCopyDisplayMode(display.displayID) {
        if mode.pixelWidth > 0 && mode.pixelHeight > 0 {
            physW = mode.pixelWidth
            physH = mode.pixelHeight
        }
    }
    let rawW: Int
    let rawH: Int
    if maxWidth > 0 && physW > maxWidth {
        rawW = maxWidth
        rawH = Int((Double(physH) * Double(maxWidth) / Double(physW)).rounded())
    } else {
        rawW = physW
        rawH = physH
    }
    // Keep even dimensions >= 16 (required by HEVC/H.264 4:2:0 chroma subsampling).
    let evenW = max(16, rawW & ~1)
    let evenH = max(16, rawH & ~1)
    return (evenW, evenH)
}

// MARK: - Unified Host-Clock Timeline Audio Mixer

enum AudioSourceKind {
    case system
    case mic
}

struct PendingAudioPacket {
    let source: AudioSourceKind
    let ptsSeconds: Double
    let left: [Float]
    let right: [Float]
}

/// Real-time sample-slotted stereo 48kHz Float32 mixer anchored on `sessionStartPTS`.
/// Both ScreenCaptureKit `.audio` and AVCaptureAudioDataOutput mic buffers share
/// `CMClockGetHostTimeClock()`, so placing each packet at `(pts - sessionStartPTS) * 48000`
/// guarantees 0 startup offset and 0% progressive drift across route changes or drops.
final class TimelineAudioMixer {
    static let sampleRate: Int = 48_000
    static let chunkFrames: Int = 1024          // Exact AAC-LC frame size (21.333ms)
    static let lookaheadFrames: Int = 4800      // 100ms slack for both streams to land
    static let ringCapacity: Int = 48_000 * 6   // 6s circular buffer
    static let jitterToleranceFrames: Int64 = 120 // 2.5ms anti-click continuity window

    private var ringL = [Float](repeating: 0, count: ringCapacity)
    private var ringR = [Float](repeating: 0, count: ringCapacity)

    private var sessionStartPTS: CMTime?
    private var emittedIndex: Int64 = 0
    private var maxWrittenIndex: Int64 = 0
    private var lastEndBySource: [AudioSourceKind: Int64] = [:]
    private var preroll: [PendingAudioPacket] = []
    private var formatDesc: CMAudioFormatDescription?

    private(set) var emittedChunks: Int = 0
    private(set) var emittedFrames: Int64 = 0
    private(set) var micSamplesMixed: Int64 = 0
    private(set) var sysSamplesMixed: Int64 = 0
    private(set) var micSumSq: Double = 0.0
    private(set) var micPeak: Float = 0.0
    private(set) var sysPeak: Float = 0.0

    init() {
        var asbd = AudioStreamBasicDescription(
            mSampleRate: Double(Self.sampleRate),
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
            mBytesPerPacket: 8,
            mFramesPerPacket: 1,
            mBytesPerFrame: 8,
            mChannelsPerFrame: 2,
            mBitsPerChannel: 32,
            mReserved: 0
        )
        var desc: CMAudioFormatDescription?
        CMAudioFormatDescriptionCreate(
            allocator: kCFAllocatorDefault,
            asbd: &asbd,
            layoutSize: 0,
            layout: nil,
            magicCookieSize: 0,
            magicCookie: nil,
            extensions: nil,
            formatDescriptionOut: &desc
        )
        self.formatDesc = desc
    }

    func resetSourceCursor(_ source: AudioSourceKind) {
        lastEndBySource.removeValue(forKey: source)
    }

    func anchorSession(startPTS: CMTime, writerInput: AVAssetWriterInput) {
        guard sessionStartPTS == nil else { return }
        sessionStartPTS = startPTS
        let buffered = preroll
        preroll.removeAll(keepingCapacity: false)
        for pkt in buffered {
            mixSamples(source: pkt.source, ptsSeconds: pkt.ptsSeconds, left: pkt.left, right: pkt.right, writerInput: writerInput)
        }
    }

    func ingest(sampleBuffer: CMSampleBuffer, source: AudioSourceKind, writerInput: AVAssetWriterInput?) {
        guard let (left, right) = extractStereoFloat32(from: sampleBuffer), !left.isEmpty else { return }
        let ptsSeconds = CMSampleBufferGetPresentationTimeStamp(sampleBuffer).seconds
        guard ptsSeconds.isFinite else { return }

        if source == .mic {
            for s in left {
                let a = abs(s)
                if a > micPeak { micPeak = a }
                micSumSq += Double(s) * Double(s)
            }
            micSamplesMixed += Int64(left.count)
        } else {
            for i in 0..<left.count {
                let a = max(abs(left[i]), abs(right[i]))
                if a > sysPeak { sysPeak = a }
            }
            sysSamplesMixed += Int64(left.count)
        }

        if sessionStartPTS == nil {
            preroll.append(PendingAudioPacket(source: source, ptsSeconds: ptsSeconds, left: left, right: right))
            if preroll.count > 40 {
                preroll.removeFirst(preroll.count - 40)
            }
            return
        }
        guard let input = writerInput else { return }
        mixSamples(source: source, ptsSeconds: ptsSeconds, left: left, right: right, writerInput: input)
    }

    private func mixSamples(
        source: AudioSourceKind,
        ptsSeconds: Double,
        left: [Float],
        right: [Float],
        writerInput: AVAssetWriterInput
    ) {
        guard let startPTS = sessionStartPTS else { return }
        let frameCount = left.count
        let ptsIndex = Int64(llround((ptsSeconds - startPTS.seconds) * Double(Self.sampleRate)))

        let writeStart: Int64
        if let prevEnd = lastEndBySource[source], abs(ptsIndex - prevEnd) <= Self.jitterToleranceFrames {
            writeStart = prevEnd
        } else {
            writeStart = ptsIndex
        }
        let writeEnd = writeStart + Int64(frameCount)
        lastEndBySource[source] = writeEnd

        if writeEnd <= emittedIndex {
            return
        }

        // Prevent circular buffer wrap-around if a long silence jump happens.
        let maxAllowedEnd = emittedIndex + Int64(Self.ringCapacity)
        if writeEnd > maxAllowedEnd {
            let neededEmit = writeEnd - Int64(Self.ringCapacity)
            drainUntil(targetEmitted: neededEmit, writerInput: writerInput)
        }

        let startSample = max(emittedIndex, writeStart)
        let endSample = min(emittedIndex + Int64(Self.ringCapacity), writeEnd)
        if startSample < endSample {
            let srcOffset = Int(startSample - writeStart)
            let count = Int(endSample - startSample)
            for i in 0..<count {
                let timelineIdx = startSample + Int64(i)
                let slot = Int(timelineIdx % Int64(Self.ringCapacity))
                ringL[slot] += left[srcOffset + i]
                ringR[slot] += right[srcOffset + i]
            }
            if endSample > maxWrittenIndex {
                maxWrittenIndex = endSample
            }
        }

        drainReady(writerInput: writerInput, flushAll: false, targetEndIndex: nil)
    }

    func flushRemaining(upToPTS endPTS: CMTime, writerInput: AVAssetWriterInput) {
        guard let startPTS = sessionStartPTS else { return }
        let targetSamples = max(
            maxWrittenIndex,
            Int64(llround(max(0.0, endPTS.seconds - startPTS.seconds) * Double(Self.sampleRate)))
        )
        drainReady(writerInput: writerInput, flushAll: true, targetEndIndex: targetSamples)
    }

    var micRMSdB: Double {
        guard micSamplesMixed > 0 else { return -120.0 }
        let rms = sqrt(micSumSq / Double(micSamplesMixed))
        return rms > 1e-6 ? 20.0 * log10(rms) : -120.0
    }

    private func drainUntil(targetEmitted: Int64, writerInput: AVAssetWriterInput) {
        while emittedIndex < targetEmitted {
            if !writerInput.isReadyForMoreMediaData {
                // Drop overflow silence cleanly rather than corrupting ring slots.
                let clearCount = min(Int64(Self.chunkFrames), targetEmitted - emittedIndex)
                for i in 0..<Int(clearCount) {
                    let slot = Int((emittedIndex + Int64(i)) % Int64(Self.ringCapacity))
                    ringL[slot] = 0
                    ringR[slot] = 0
                }
                emittedIndex += clearCount
                continue
            }
            if !emitChunk(frames: Self.chunkFrames, writerInput: writerInput) {
                break
            }
        }
    }

    private func drainReady(writerInput: AVAssetWriterInput, flushAll: Bool, targetEndIndex: Int64?) {
        if !flushAll {
            let threshold = Int64(Self.chunkFrames + Self.lookaheadFrames)
            while (maxWrittenIndex - emittedIndex) >= threshold && writerInput.isReadyForMoreMediaData {
                if !emitChunk(frames: Self.chunkFrames, writerInput: writerInput) {
                    break
                }
            }
            return
        }

        let finalTarget = targetEndIndex ?? maxWrittenIndex
        // During shutdown, wait briefly if encoder back-pressures so final syllables are never lost.
        var waitAttempts = 0
        while emittedIndex < finalTarget {
            if !writerInput.isReadyForMoreMediaData {
                waitAttempts += 1
                if waitAttempts > 200 { break } // max ~1s
                Thread.sleep(forTimeInterval: 0.005)
                continue
            }
            let rem = finalTarget - emittedIndex
            let count = Int(min(Int64(Self.chunkFrames), rem))
            if count <= 0 { break }
            if !emitChunk(frames: count, writerInput: writerInput) {
                break
            }
        }
    }

    private static func softLimit(_ x: Float) -> Float {
        let limit: Float = 0.95
        let ax = abs(x)
        if ax <= 0.85 { return x }
        let excess = (ax - 0.85) / (limit - 0.85)
        let shaped = 0.85 + (limit - 0.85) * tanh(excess)
        return x < 0 ? -shaped : shaped
    }

    private func emitChunk(frames: Int, writerInput: AVAssetWriterInput) -> Bool {
        guard let startPTS = sessionStartPTS, let desc = formatDesc, frames > 0 else { return false }
        let byteCount = frames * 8 // 2ch * Float32
        var blockBuffer: CMBlockBuffer?
        let createStatus = CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault,
            memoryBlock: nil,
            blockLength: byteCount,
            blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil,
            offsetToData: 0,
            dataLength: byteCount,
            flags: kCMBlockBufferAssureMemoryNowFlag,
            blockBufferOut: &blockBuffer
        )
        guard createStatus == kCMBlockBufferNoErr, let block = blockBuffer else { return false }

        var dataPtr: UnsafeMutablePointer<Int8>?
        let ptrStatus = CMBlockBufferGetDataPointer(
            block, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: nil, dataPointerOut: &dataPtr
        )
        guard ptrStatus == kCMBlockBufferNoErr, let rawPtr = dataPtr else { return false }

        let outFloats = UnsafeMutableRawPointer(rawPtr).bindMemory(to: Float.self, capacity: frames * 2)
        for i in 0..<frames {
            let slot = Int((emittedIndex + Int64(i)) % Int64(Self.ringCapacity))
            outFloats[i * 2] = Self.softLimit(ringL[slot])
            outFloats[i * 2 + 1] = Self.softLimit(ringR[slot])
            ringL[slot] = 0
            ringR[slot] = 0
        }

        let pts = CMTimeAdd(startPTS, CMTime(value: emittedIndex, timescale: CMTimeScale(Self.sampleRate)))
        var timing = CMSampleTimingInfo(
            duration: CMTime(value: 1, timescale: CMTimeScale(Self.sampleRate)),
            presentationTimeStamp: pts,
            decodeTimeStamp: .invalid
        )
        var sampleBuf: CMSampleBuffer?
        let sbStatus = CMSampleBufferCreate(
            allocator: kCFAllocatorDefault,
            dataBuffer: block,
            dataReady: true,
            makeDataReadyCallback: nil,
            refcon: nil,
            formatDescription: desc,
            sampleCount: frames,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleSizeEntryCount: 0,
            sampleSizeArray: nil,
            sampleBufferOut: &sampleBuf
        )
        guard sbStatus == noErr, let sb = sampleBuf else { return false }

        emittedIndex += Int64(frames)
        emittedFrames += Int64(frames)
        emittedChunks += 1
        return writerInput.append(sb)
    }

    private func extractStereoFloat32(from sb: CMSampleBuffer) -> ([Float], [Float])? {
        let numFrames = CMSampleBufferGetNumSamples(sb)
        guard numFrames > 0,
              let desc = CMSampleBufferGetFormatDescription(sb),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(desc) else {
            return nil
        }
        let asbd = asbdPtr.pointee
        guard asbd.mFormatID == kAudioFormatLinearPCM else { return nil }
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let isNonInterleaved = (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        let channels = Int(asbd.mChannelsPerFrame)
        guard isFloat && asbd.mBitsPerChannel == 32 && channels >= 1 else { return nil }

        var listSize = 0
        CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sb, bufferListSizeNeededOut: &listSize, bufferListOut: nil, bufferListSize: 0,
            blockBufferAllocator: nil, blockBufferMemoryAllocator: nil, flags: 0, blockBufferOut: nil
        )
        guard listSize > 0 else { return nil }

        let raw = UnsafeMutableRawPointer.allocate(byteCount: listSize, alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        let ablPtr = raw.bindMemory(to: AudioBufferList.self, capacity: 1)
        var retainedBlock: CMBlockBuffer?
        let status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sb, bufferListSizeNeededOut: nil, bufferListOut: ablPtr, bufferListSize: listSize,
            blockBufferAllocator: nil, blockBufferMemoryAllocator: nil,
            flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment,
            blockBufferOut: &retainedBlock
        )
        guard status == noErr else { return nil }

        let abl = UnsafeMutableAudioBufferListPointer(ablPtr)
        var left = [Float](repeating: 0, count: numFrames)
        var right = [Float](repeating: 0, count: numFrames)

        if isNonInterleaved {
            guard let buf0 = abl.first, let p0 = buf0.mData else { return nil }
            let avail0 = min(numFrames, Int(buf0.mDataByteSize) / MemoryLayout<Float>.size)
            let f0 = p0.assumingMemoryBound(to: Float.self)
            for i in 0..<avail0 { left[i] = f0[i] }
            if abl.count >= 2, let p1 = abl[1].mData {
                let avail1 = min(numFrames, Int(abl[1].mDataByteSize) / MemoryLayout<Float>.size)
                let f1 = p1.assumingMemoryBound(to: Float.self)
                for i in 0..<avail1 { right[i] = f1[i] }
            } else {
                right = left
            }
        } else {
            guard let buf0 = abl.first, let p0 = buf0.mData else { return nil }
            let totalFloats = Int(buf0.mDataByteSize) / MemoryLayout<Float>.size
            let availFrames = min(numFrames, totalFloats / channels)
            let f0 = p0.assumingMemoryBound(to: Float.self)
            if channels == 1 {
                for i in 0..<availFrames {
                    let s = f0[i]
                    left[i] = s
                    right[i] = s
                }
            } else {
                for i in 0..<availFrames {
                    left[i] = f0[i * channels]
                    right[i] = f0[i * channels + 1]
                }
            }
        }
        return (left, right)
    }
}

// MARK: - Unified Single-Process Native Recorder

final class NativeSkydiveRecorder: NSObject, SCStreamOutput, SCStreamDelegate, AVCaptureAudioDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let options: CaptureOptions
    private let mediaQueue = DispatchQueue(label: "skydive.capture.media", qos: .userInteractive)
    private let routeQueue = DispatchQueue(label: "skydive.capture.route", qos: .utility)

    private var stream: SCStream?
    private var captureSession: AVCaptureSession?
    private var currentMicUID: String?
    private var currentMicName: String?
    private var routeListenerBlock: AudioObjectPropertyListenerBlock?
    private var runtimeErrObserver: NSObjectProtocol?

    private var writer: AVAssetWriter?
    private var videoInput: AVAssetWriterInput?
    private var pixelAdaptor: AVAssetWriterInputPixelBufferAdaptor?
    private var audioInput: AVAssetWriterInput?

    private let mixer = TimelineAudioMixer()
    private var sessionStarted = false
    private var sessionStartPTS: CMTime = .invalid
    private var lastVideoPTS: CMTime = .invalid
    private var lastAudioPTS: CMTime = .invalid
    private var lastPixelBuffer: CVPixelBuffer?

    private var videoFrameCount: Int = 0
    private var sysAudioBufferCount: Int = 0
    private var micBufferCount: Int = 0
    private var routeSwitchCount: Int = 0
    private var stopped = false
    private var writerFailed = false
    private var outWidth = 0
    private var outHeight = 0

    var onFatalError: ((String) -> Void)?

    init(options: CaptureOptions) {
        self.options = options
        super.init()
    }

    func start() async throws {
        let outURL = URL(fileURLWithPath: options.outPath)
        let parentDir = outURL.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parentDir, withIntermediateDirectories: true)
        if FileManager.default.fileExists(atPath: outURL.path) {
            try FileManager.default.removeItem(at: outURL)
        }

        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = resolveTargetDisplay(displays: content.displays, oneBasedIndex: options.displayIndex) else {
            throw NSError(domain: "SkydiveCapture", code: 1, userInfo: [NSLocalizedDescriptionKey: "No active display found"])
        }

        let dims = computeOutputDimensions(display: display, maxWidth: options.maxWidth)
        outWidth = dims.width
        outHeight = dims.height

        // Configure AVAssetWriter (hardware HEVC / H.264 + single mixed 48kHz stereo AAC track)
        let aw = try AVAssetWriter(outputURL: outURL, fileType: .mov)
        aw.shouldOptimizeForNetworkUse = true

        let avCodec: AVVideoCodecType = (options.codec == "h264") ? .h264 : .hevc
        var compressionProps: [String: Any] = [
            AVVideoExpectedSourceFrameRateKey: options.fps,
            AVVideoMaxKeyFrameIntervalKey: max(options.fps * 2, 24),
            AVVideoAllowFrameReorderingKey: false,
        ]
        if avCodec == .hevc {
            compressionProps[AVVideoQualityKey] = Double(options.hevcQuality) / 100.0
            compressionProps[AVVideoProfileLevelKey] = kVTProfileLevel_HEVC_Main_AutoLevel as String
        }
        let videoSettings: [String: Any] = [
            AVVideoCodecKey: avCodec,
            AVVideoWidthKey: outWidth,
            AVVideoHeightKey: outHeight,
            AVVideoCompressionPropertiesKey: compressionProps,
        ]
        let vIn = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
        vIn.expectsMediaDataInRealTime = true
        vIn.mediaTimeScale = 600
        let adaptorAttrs: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
            kCVPixelBufferWidthKey as String: outWidth,
            kCVPixelBufferHeightKey as String: outHeight,
        ]
        let adaptor = AVAssetWriterInputPixelBufferAdaptor(
            assetWriterInput: vIn, sourcePixelBufferAttributes: adaptorAttrs
        )
        guard aw.canAdd(vIn) else {
            throw NSError(domain: "SkydiveCapture", code: 2, userInfo: [NSLocalizedDescriptionKey: "Cannot add video input to AVAssetWriter"])
        }
        aw.add(vIn)

        var aIn: AVAssetWriterInput?
        if options.withSystemAudio || options.withMic {
            let audioSettings: [String: Any] = [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: TimelineAudioMixer.sampleRate,
                AVNumberOfChannelsKey: 2,
                AVEncoderBitRateKey: options.audioBitrateBps,
            ]
            let ai = AVAssetWriterInput(mediaType: .audio, outputSettings: audioSettings)
            ai.expectsMediaDataInRealTime = true
            guard aw.canAdd(ai) else {
                throw NSError(domain: "SkydiveCapture", code: 3, userInfo: [NSLocalizedDescriptionKey: "Cannot add audio input to AVAssetWriter"])
            }
            aw.add(ai)
            aIn = ai
        }

        self.writer = aw
        self.videoInput = vIn
        self.pixelAdaptor = adaptor
        self.audioInput = aIn

        // Start in-process microphone capture via AVCaptureSession (0ms drift, 0 drops,
        // automatic CoreAudio resampling to 48kHz Float32, dynamic route hot-swap).
        if options.withMic {
            startMicCapture()
            installCoreAudioRouteListener()
        }

        // Configure ScreenCaptureKit stream (.screen + .audio)
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let scCfg = SCStreamConfiguration()
        scCfg.width = outWidth
        scCfg.height = outHeight
        scCfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(options.fps))
        scCfg.pixelFormat = kCVPixelFormatType_32BGRA
        scCfg.queueDepth = 6
        scCfg.showsCursor = options.showCursor
        if #available(macOS 15.0, *) {
            scCfg.showMouseClicks = options.showClicks
            // Explicitly disable replayd's SCMicAudioCaptureSession; we capture mic directly
            // via AVCaptureAudioDataOutput on the same CMClockGetHostTimeClock().
            scCfg.captureMicrophone = false
        }
        scCfg.capturesAudio = options.withSystemAudio
        if options.withSystemAudio {
            scCfg.sampleRate = TimelineAudioMixer.sampleRate
            scCfg.channelCount = 2
        }

        let scStream = SCStream(filter: filter, configuration: scCfg, delegate: self)
        try scStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: mediaQueue)
        if options.withSystemAudio {
            try scStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: mediaQueue)
        }
        self.stream = scStream
        do {
            try await scStream.startCapture()
        } catch {
            removeCoreAudioRouteListener()
            captureSession?.stopRunning()
            captureSession = nil
            throw error
        }

        emitJSONLine([
            "event": "started",
            "display": options.displayIndex,
            "width": outWidth,
            "height": outHeight,
            "fps": options.fps,
            "codec": options.codec,
            "with_mic": options.withMic,
            "mic_active": captureSession?.isRunning ?? false,
            "mic_device": currentMicName ?? "",
            "with_system_audio": options.withSystemAudio,
        ])
    }

    private func startMicCapture() {
        let session = AVCaptureSession()
        let out = AVCaptureAudioDataOutput()
        out.audioSettings = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: TimelineAudioMixer.sampleRate,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 32,
            AVLinearPCMIsFloatKey: true,
            AVLinearPCMIsNonInterleaved: false,
        ]
        out.setSampleBufferDelegate(self, queue: mediaQueue)

        guard let dev = resolveDefaultMicDevice() else {
            fputs("skydive-capture: WARN no default audio input device available; continuing without mic\n", stderr)
            return
        }
        do {
            let input = try AVCaptureDeviceInput(device: dev)
            session.beginConfiguration()
            if session.canAddInput(input) { session.addInput(input) }
            if session.canAddOutput(out) { session.addOutput(out) }
            session.commitConfiguration()
            session.startRunning()
            self.captureSession = session
            self.currentMicUID = dev.uniqueID
            self.currentMicName = dev.localizedName
        } catch {
            fputs("skydive-capture: WARN failed to start AVCaptureSession mic (\(error)); continuing without mic\n", stderr)
        }

        runtimeErrObserver = NotificationCenter.default.addObserver(
            forName: AVCaptureSession.runtimeErrorNotification,
            object: session,
            queue: nil
        ) { [weak self] _ in
            self?.routeQueue.async {
                self?.rebindDefaultMicDevice(reason: "runtime_error")
            }
        }
    }

    private func resolveDefaultMicDevice() -> AVCaptureDevice? {
        let devID = getDefaultInputDeviceID()
        if let uid = getAudioDeviceUID(devID), let dev = AVCaptureDevice(uniqueID: uid) {
            return dev
        }
        return AVCaptureDevice.default(for: .audio)
    }

    private func installCoreAudioRouteListener() {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.rebindDefaultMicDevice(reason: "default_input_changed")
        }
        let status = AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject), &addr, routeQueue, block
        )
        if status == noErr {
            self.routeListenerBlock = block
        }
    }

    private func removeCoreAudioRouteListener() {
        guard let block = routeListenerBlock else { return }
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        AudioObjectRemovePropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject), &addr, routeQueue, block
        )
        routeListenerBlock = nil
    }

    private func rebindDefaultMicDevice(reason: String) {
        guard let session = captureSession else { return }
        guard let newDev = resolveDefaultMicDevice() else { return }
        if reason == "default_input_changed" && newDev.uniqueID == currentMicUID && session.isRunning {
            return
        }
        let oldName = currentMicName ?? "none"
        do {
            let newInput = try AVCaptureDeviceInput(device: newDev)
            session.beginConfiguration()
            for old in session.inputs {
                session.removeInput(old)
            }
            if session.canAddInput(newInput) {
                session.addInput(newInput)
            }
            session.commitConfiguration()
            if !session.isRunning {
                session.startRunning()
            }
            currentMicUID = newDev.uniqueID
            currentMicName = newDev.localizedName
            mediaQueue.async {
                self.mixer.resetSourceCursor(.mic)
                self.routeSwitchCount += 1
            }
            fputs("skydive-capture: mic route rebound (\(reason)): \(oldName) -> \(newDev.localizedName)\n", stderr)
            fflush(stderr)
        } catch {
            fputs("skydive-capture: WARN failed to rebind mic (\(error))\n", stderr)
            fflush(stderr)
        }
    }

    // MARK: - Sample Callbacks (all serialized on `mediaQueue`)

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard !stopped && !writerFailed else { return }
        switch type {
        case .screen:
            handleVideoSample(sb)
        case .audio:
            sysAudioBufferCount += 1
            let pts = CMSampleBufferGetPresentationTimeStamp(sb)
            if pts.isValid { lastAudioPTS = pts }
            mixer.ingest(sampleBuffer: sb, source: .system, writerInput: audioInput)
        case .microphone:
            break
        @unknown default:
            break
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sb: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard !stopped && !writerFailed else { return }
        micBufferCount += 1
        let pts = CMSampleBufferGetPresentationTimeStamp(sb)
        if pts.isValid { lastAudioPTS = pts }
        mixer.ingest(sampleBuffer: sb, source: .mic, writerInput: audioInput)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        onFatalError?("SCStream stopped with error: \(error.localizedDescription)")
    }

    private func handleVideoSample(_ sb: CMSampleBuffer) {
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let statusRaw = attachments.first?[.status] as? Int,
              let status = SCFrameStatus(rawValue: statusRaw),
              status == .complete,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sb) else {
            return
        }
        let rawPTS = CMSampleBufferGetPresentationTimeStamp(sb)
        guard rawPTS.isValid, let aw = writer, let vIn = videoInput, let adaptor = pixelAdaptor else { return }
        let pts = CMTimeConvertScale(rawPTS, timescale: 600, method: .default)

        if !sessionStarted {
            guard aw.startWriting() else {
                writerFailed = true
                onFatalError?("AVAssetWriter.startWriting failed: \(aw.error?.localizedDescription ?? "unknown")")
                return
            }
            aw.startSession(atSourceTime: pts)
            sessionStarted = true
            sessionStartPTS = pts
            if let aIn = audioInput {
                mixer.anchorSession(startPTS: pts, writerInput: aIn)
            }
        }

        if lastVideoPTS.isValid && CMTimeCompare(pts, lastVideoPTS) <= 0 {
            return
        }
        if vIn.isReadyForMoreMediaData {
            if adaptor.append(pixelBuffer, withPresentationTime: pts) {
                lastVideoPTS = pts
                lastPixelBuffer = pixelBuffer
                videoFrameCount += 1
            } else if aw.status == .failed {
                writerFailed = true
                onFatalError?("AVAssetWriter video append failed: \(aw.error?.localizedDescription ?? "unknown")")
            }
        }
    }

    // MARK: - Graceful Stop & Finalization

    func stopAndFinalize() async -> Int32 {
        removeCoreAudioRouteListener()
        if let obs = runtimeErrObserver {
            NotificationCenter.default.removeObserver(obs)
            runtimeErrObserver = nil
        }

        let stopHostPTS = CMClockGetTime(CMClockGetHostTimeClock())

        if let scStream = stream {
            try? await scStream.stopCapture()
            stream = nil
        }
        if let session = captureSession {
            session.stopRunning()
            captureSession = nil
        }

        // Wait for all in-flight callbacks on mediaQueue to finish and flush tails cleanly.
        var finalDuration = 0.0
        var shouldFinishWriter = false
        var finalVideoFrames = 0
        var finalSysBuffers = 0
        var finalMicBuffers = 0
        var finalRouteSwitches = 0
        var finalMicRmsDb = -120.0
        var finalAudioFrames: Int64 = 0

        mediaQueue.sync {
            self.stopped = true
            guard self.sessionStarted, let aw = self.writer, aw.status == .writing else {
                return
            }
            var endPTS = stopHostPTS
            if self.lastVideoPTS.isValid && CMTimeCompare(self.lastVideoPTS, endPTS) > 0 {
                endPTS = self.lastVideoPTS
            }
            if self.lastAudioPTS.isValid && CMTimeCompare(self.lastAudioPTS, endPTS) > 0 {
                endPTS = self.lastAudioPTS
            }

            // If screen was static at the tail, append one held copy of the last frame near endPTS
            // so the VFR video track's duration matches the continuous audio track duration.
            let frameDur = 1.0 / Double(max(1, self.options.fps))
            if let lastPB = self.lastPixelBuffer,
               self.lastVideoPTS.isValid,
               let vIn = self.videoInput,
               let adaptor = self.pixelAdaptor,
               (endPTS.seconds - self.lastVideoPTS.seconds) > frameDur {
                let rawTail = CMTimeSubtract(endPTS, CMTime(seconds: frameDur * 0.5, preferredTimescale: 600))
                let tailPTS = CMTimeConvertScale(rawTail, timescale: 600, method: .default)
                if CMTimeCompare(tailPTS, self.lastVideoPTS) > 0 {
                    var waitCount = 0
                    while !vIn.isReadyForMoreMediaData && waitCount < 40 {
                        Thread.sleep(forTimeInterval: 0.005)
                        waitCount += 1
                    }
                    if vIn.isReadyForMoreMediaData && adaptor.append(lastPB, withPresentationTime: tailPTS) {
                        self.lastVideoPTS = tailPTS
                        self.videoFrameCount += 1
                    }
                }
            }

            if let aIn = self.audioInput {
                self.mixer.flushRemaining(upToPTS: endPTS, writerInput: aIn)
                aIn.markAsFinished()
            }
            self.videoInput?.markAsFinished()
            aw.endSession(atSourceTime: endPTS)
            finalDuration = max(0.0, endPTS.seconds - self.sessionStartPTS.seconds)
            finalVideoFrames = self.videoFrameCount
            finalSysBuffers = self.sysAudioBufferCount
            finalMicBuffers = self.micBufferCount
            finalRouteSwitches = self.routeSwitchCount
            finalMicRmsDb = self.mixer.micRMSdB
            finalAudioFrames = self.mixer.emittedFrames
            shouldFinishWriter = true
        }

        if shouldFinishWriter, let aw = writer {
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                aw.finishWriting {
                    cont.resume()
                }
            }
            if aw.status != .completed {
                fputs("skydive-capture: AVAssetWriter finishWriting failed: \(aw.error?.localizedDescription ?? "status=\(aw.status.rawValue)")\n", stderr)
                return 1
            }
        } else {
            fputs("skydive-capture: no frames captured before stop\n", stderr)
            return 1
        }

        let audioDur = Double(finalAudioFrames) / Double(TimelineAudioMixer.sampleRate)
        emitJSONLine([
            "event": "stopped",
            "duration_sec": (finalDuration * 1000.0).rounded() / 1000.0,
            "audio_duration_sec": (audioDur * 1000.0).rounded() / 1000.0,
            "video_frames": finalVideoFrames,
            "sys_audio_buffers": finalSysBuffers,
            "mic_buffers": finalMicBuffers,
            "mic_rms_db": (finalMicRmsDb * 10.0).rounded() / 10.0,
            "mic_device": currentMicName ?? "",
            "route_switches": finalRouteSwitches,
        ], toStderr: true)
        return 0
    }
}

// MARK: - Entry Point

guard let options = parseArgs(CommandLine.arguments) else {
    printUsage()
    exit(2)
}

if options.checkOnly {
    let micAuth = AVCaptureDevice.authorizationStatus(for: .audio)
    let devID = getDefaultInputDeviceID()
    let uid = getAudioDeviceUID(devID) ?? ""
    let screenAccess = CGPreflightScreenCaptureAccess()
    emitJSONLine([
        "event": "check",
        "ok": true,
        "screen_capture_access": screenAccess,
        "mic_auth_status": micAuth.rawValue,
        "default_mic_uid": uid,
    ])
    exit(0)
}

// Ignore SIGPIPE and default SIGINT/SIGTERM handlers so DispatchSource handles graceful finalization.
signal(SIGPIPE, SIG_IGN)
signal(SIGINT, SIG_IGN)
signal(SIGTERM, SIG_IGN)

final class ShutdownLatch: @unchecked Sendable {
    private let sem = DispatchSemaphore(value: 0)
    private let lock = NSLock()
    private var triggered = false
    private var fatalMsg: String?

    func trigger(fatal: String? = nil) {
        lock.lock()
        let first = !triggered
        if first {
            triggered = true
            fatalMsg = fatal
        }
        lock.unlock()
        if first {
            sem.signal()
        }
    }

    func wait() -> String? {
        sem.wait()
        lock.lock()
        let msg = fatalMsg
        lock.unlock()
        return msg
    }
}

let latch = ShutdownLatch()
let sigQueue = DispatchQueue(label: "skydive.capture.signals")
let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: sigQueue)
intSrc.setEventHandler { latch.trigger() }
intSrc.resume()
let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: sigQueue)
termSrc.setEventHandler { latch.trigger() }
termSrc.resume()

let exitSem = DispatchSemaphore(value: 0)
var finalExitCode: Int32 = 0

Task {
    let recorder = NativeSkydiveRecorder(options: options)
    recorder.onFatalError = { msg in
        fputs("skydive-capture: \(msg)\n", stderr)
        fflush(stderr)
        latch.trigger(fatal: msg)
    }
    do {
        try await recorder.start()
    } catch {
        fputs("skydive-capture: start failed: \(error.localizedDescription)\n", stderr)
        fflush(stderr)
        finalExitCode = 1
        exitSem.signal()
        return
    }

    let fatal = await withCheckedContinuation { (cont: CheckedContinuation<String?, Never>) in
        DispatchQueue.global(qos: .utility).async {
            cont.resume(returning: latch.wait())
        }
    }
    let stopRc = await recorder.stopAndFinalize()
    finalExitCode = (fatal != nil) ? 1 : stopRc
    exitSem.signal()
}

exitSem.wait()
exit(finalExitCode)
