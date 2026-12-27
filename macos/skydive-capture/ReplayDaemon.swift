import AVFoundation
import CoreMedia
import Darwin
import Foundation
import ScreenCaptureKit
import VideoToolbox

private struct UncheckedSampleBuffer: @unchecked Sendable {
    let buffer: CMSampleBuffer
}

private func round3(_ value: Double) -> Double {
    (value * 1000.0).rounded() / 1000.0
}

/// Hardware-accelerated VideoToolbox real-time encoder outputting compressed
/// HEVC or H.264 frames with no B-frames and 1-second IDR cadence.
final class ReplayEncoder {
    private let session: VTCompressionSession
    private let queue: DispatchQueue
    private let onEncoded: (CMSampleBuffer, Bool) -> Void
    private let onError: (Error) -> Void
    private var invalidated = false
    private(set) var inFlight = 0

    init(
        width: Int,
        height: Int,
        fps: Int,
        codec: AVVideoCodecType,
        quality: Int,
        queue: DispatchQueue,
        onEncoded: @escaping (CMSampleBuffer, Bool) -> Void,
        onError: @escaping (Error) -> Void
    ) throws {
        self.queue = queue
        self.onEncoded = onEncoded
        self.onError = onError

        let codecType: CMVideoCodecType = codec == .h264 ? kCMVideoCodecType_H264 : kCMVideoCodecType_HEVC
        let encoderSpec: [CFString: Any] = [
            kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true as CFBoolean
        ]
        var sessionOut: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: Int32(width),
            height: Int32(height),
            codecType: codecType,
            encoderSpecification: encoderSpec as CFDictionary,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: nil,
            refcon: nil,
            compressionSessionOut: &sessionOut
        )
        guard status == noErr, let created = sessionOut else {
            throw CaptureError("Hardware \(codec.rawValue) encoder unavailable: \(status)")
        }
        session = created

        do {
            try Self.setProperty(session, kVTCompressionPropertyKey_RealTime, true as CFBoolean)
            try Self.setProperty(session, kVTCompressionPropertyKey_AllowFrameReordering, false as CFBoolean)
            let bitsPerPixel = codec == .h264 ? 0.18 : Double(quality) / 450.0
            let bitrate = max(180_000, Int(Double(width * height * fps) * bitsPerPixel))
            try Self.setProperty(session, kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: bitrate))
            try Self.setProperty(session, kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
            try Self.setProperty(session, kVTCompressionPropertyKey_MaxKeyFrameInterval, NSNumber(value: fps))
            try Self.setProperty(session, kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 1.0))
            let prepStatus = VTCompressionSessionPrepareToEncodeFrames(session)
            guard prepStatus == noErr else {
                throw CaptureError("VTCompressionSessionPrepareToEncodeFrames failed: \(prepStatus)")
            }
        } catch {
            VTCompressionSessionInvalidate(session)
            throw error
        }
    }

    private static func setProperty(_ session: VTCompressionSession, _ key: CFString, _ value: CFTypeRef) throws {
        let rc = VTSessionSetProperty(session, key: key, value: value)
        guard rc == noErr else {
            throw CaptureError("VTSessionSetProperty(\(key)) failed: \(rc)")
        }
    }

    func encode(_ pixelBuffer: CVPixelBuffer, pts: CMTime, duration: CMTime, forceKeyFrame: Bool) {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !invalidated else { return }
        inFlight += 1
        let props: CFDictionary? = forceKeyFrame
            ? ([kVTEncodeFrameOptionKey_ForceKeyFrame: true as CFBoolean] as CFDictionary)
            : nil
        let rc = VTCompressionSessionEncodeFrame(
            session,
            imageBuffer: pixelBuffer,
            presentationTimeStamp: pts,
            duration: duration,
            frameProperties: props,
            infoFlagsOut: nil
        ) { [weak self] status, infoFlags, sampleBuffer in
            let boxed = sampleBuffer.map(UncheckedSampleBuffer.init)
            let dropped = infoFlags.contains(.frameDropped)
            self?.queue.async { [weak self] in
                guard let self else { return }
                self.inFlight = max(0, self.inFlight - 1)
                guard !self.invalidated else { return }
                if status != noErr {
                    self.onError(CaptureError("VideoToolbox encode error: \(status)"))
                    return
                }
                guard !dropped, let buf = boxed?.buffer else { return }
                self.onEncoded(buf, SampleBufferRetime.isSyncSample(buf))
            }
        }
        if rc != noErr {
            inFlight = max(0, inFlight - 1)
            onError(CaptureError("VTCompressionSessionEncodeFrame failed: \(rc)"))
        }
    }

    func invalidate() {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !invalidated else { return }
        invalidated = true
        VTCompressionSessionInvalidate(session)
    }
}

/// Writes one `.mov` clip starting from a pre-roll IDR keyframe using pass-through
/// compressed video + real-time AAC audio sliced from `AudioRingBuffer`.
final class ClipWriter {
    let outputURL: URL
    let originPTS: CMTime
    let originSample: Int64
    let frameDuration: CMTime
    let preRollActualSec: Double
    let videoFramesFlushed: Int

    private let writer: AVAssetWriter
    private let videoInput: AVAssetWriterInput
    private let audioInput: AVAssetWriterInput?

    var originHostNS: Int64 {
        Int64((originPTS.seconds * 1_000_000_000.0).rounded())
    }

    private var pendingVideo: [CMSampleBuffer] = []
    private var lastVideoPTS: CMTime
    private var lastRelVideoPTS: CMTime = .zero
    private(set) var framesWritten = 0
    private var audioCursor: Int64
    private(set) var audioSamplesWritten: Int64 = 0
    var micPackets: Int
    var systemPackets: Int

    private var stopRequestedAt: CMTime?
    private var finalVideoRelEndPTS: CMTime?
    private var finalAudioEndSample: Int64?
    private(set) var finishing = false
    private(set) var failed = false
    private(set) var failureError: Error?

    var isStopping: Bool { stopRequestedAt != nil }

    var durationSec: Double {
        if let end = finalVideoRelEndPTS { return max(0, end.seconds) }
        return max(0, (lastRelVideoPTS + frameDuration).seconds)
    }

    init(
        outputURL: URL,
        originPTS: CMTime,
        originSample: Int64,
        flushedFrames: [BufferedVideoFrame<CMSampleBuffer>],
        nowPTS: CMTime,
        fps: Int,
        audioEnabled: Bool,
        audioBitrate: Int,
        initialSystemPackets: Int,
        initialMicPackets: Int
    ) throws {
        guard !flushedFrames.isEmpty else {
            throw CaptureError("Cannot initialize clip without video frames")
        }
        var existingStat = Darwin.stat()
        guard lstat(outputURL.path, &existingStat) != 0 else {
            throw CaptureError("Refusing to overwrite \(outputURL.lastPathComponent)")
        }
        guard let formatDesc = CMSampleBufferGetFormatDescription(flushedFrames[0].payload) else {
            throw CaptureError("Missing compressed video format description")
        }

        self.outputURL = outputURL
        self.originPTS = originPTS
        self.originSample = originSample
        self.frameDuration = CMTime(value: 1, timescale: CMTimeScale(fps))
        self.preRollActualSec = max(0, (nowPTS - originPTS).seconds)
        self.videoFramesFlushed = flushedFrames.count
        self.lastVideoPTS = originPTS
        self.audioCursor = originSample
        self.systemPackets = initialSystemPackets
        self.micPackets = initialMicPackets

        writer = try AVAssetWriter(outputURL: outputURL, fileType: .mov)
        writer.movieFragmentInterval = CMTime(value: 5, timescale: 1)
        writer.initialMovieFragmentInterval = CMTime(value: 2, timescale: 1)

        // Pass-through compressed video: zero re-encoding, instant pre-roll flush.
        let vInput = AVAssetWriterInput(
            mediaType: .video,
            outputSettings: nil,
            sourceFormatHint: formatDesc
        )
        vInput.expectsMediaDataInRealTime = true
        vInput.mediaTimeScale = 60_000
        guard writer.canAdd(vInput) else {
            throw CaptureError("Cannot attach pass-through video input")
        }
        writer.add(vInput)
        videoInput = vInput

        if audioEnabled {
            let aac: [String: Any] = [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: AudioTimeline.rate,
                AVNumberOfChannelsKey: 1,
                AVEncoderBitRateKey: audioBitrate
            ]
            guard writer.canApply(outputSettings: aac, forMediaType: .audio) else {
                throw CaptureError("Unsupported AAC settings")
            }
            let aInput = AVAssetWriterInput(
                mediaType: .audio,
                outputSettings: aac,
                sourceFormatHint: PCMConverter.format.formatDescription
            )
            aInput.expectsMediaDataInRealTime = true
            guard writer.canAdd(aInput) else {
                throw CaptureError("Cannot attach AAC audio input")
            }
            writer.add(aInput)
            audioInput = aInput
        } else {
            audioInput = nil
        }

        guard writer.startWriting() else {
            throw writer.error ?? CaptureError("Cannot start clip AVAssetWriter")
        }
        writer.startSession(atSourceTime: .zero)

        do {
            for frame in flushedFrames {
                let retimed = try SampleBufferRetime.retime(frame.payload, originPTS: originPTS)
                pendingVideo.append(retimed)
                lastVideoPTS = frame.pts
                lastRelVideoPTS = CMSampleBufferGetPresentationTimeStamp(retimed)
            }
        } catch {
            writer.cancelWriting()
            throw error
        }
        drainVideo()
    }

    func appendLiveVideo(_ sample: CMSampleBuffer) {
        guard !failed, !finishing, stopRequestedAt == nil else { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sample)
        guard pts.isNumeric, pts > lastVideoPTS else { return }
        do {
            let retimed = try SampleBufferRetime.retime(sample, originPTS: originPTS)
            pendingVideo.append(retimed)
            lastVideoPTS = pts
            lastRelVideoPTS = CMSampleBufferGetPresentationTimeStamp(retimed)
            drainVideo()
        } catch {
            markFailed(error)
        }
    }

    func requestStop(at now: CMTime) {
        guard stopRequestedAt == nil else { return }
        stopRequestedAt = now
        let relEnd = lastRelVideoPTS + frameDuration
        finalVideoRelEndPTS = relEnd
        finalAudioEndSample = originSample + Int64((relEnd.seconds * Double(AudioTimeline.rate)).rounded())
    }

    /// Pumps pending video + due mixed audio. Returns true when ready for `finishWriting`.
    @discardableResult
    func pump(audioRing: AudioRingBuffer, now: CMTime, nowSample: Int64) -> Bool {
        if failed { return true }
        guard !finishing else { return false }
        guard writer.status == .writing else {
            markFailed(writer.error ?? CaptureError("Clip writer stopped unexpectedly"))
            return true
        }

        drainVideo()
        if failed { return true }

        if let audioInput {
            let stopElapsed = stopRequestedAt.map { (now - $0).seconds }
            let schedule = ClipAudioSchedule.target(
                audioCursor: audioCursor,
                nowSample: nowSample,
                stopElapsedSec: stopElapsed,
                finalAudioEndSample: finalAudioEndSample
            )
            let targetEnd = schedule.targetEnd
            let flushingFinalTail = schedule.flushingFinalTail

            while audioCursor < targetEnd && audioInput.isReadyForMoreMediaData {
                let remaining = Int(targetEnd - audioCursor)
                let chunk = min(1024, remaining)
                if chunk < 1024 && !flushingFinalTail { break }
                let samples = audioRing.read(from: audioCursor, count: chunk)
                let relStart = Int(audioCursor - originSample)
                do {
                    let packet = try PCMConverter.packet(samples, start: relStart)
                    guard audioInput.append(packet) else {
                        markFailed(writer.error ?? CaptureError("Clip audio append failed"))
                        return true
                    }
                    audioCursor += Int64(chunk)
                    audioSamplesWritten += Int64(chunk)
                } catch {
                    markFailed(error)
                    return true
                }
            }
        }

        guard let stopAt = stopRequestedAt, let finalEnd = finalAudioEndSample else {
            return false
        }
        if (now - stopAt).seconds > 5.0 {
            markFailed(CaptureError("Clip drain timed out"))
            return true
        }
        let videoDrained = pendingVideo.isEmpty
        let audioDrained = audioInput == nil || audioCursor >= finalEnd
        return videoDrained && audioDrained
    }

    func finish(on queue: DispatchQueue, completion: @escaping (Bool, Error?) -> Void) {
        guard !finishing else { return }
        finishing = true

        if writer.status == .writing {
            if !failed, let endPTS = finalVideoRelEndPTS {
                writer.endSession(atSourceTime: endPTS)
            }
            videoInput.markAsFinished()
            audioInput?.markAsFinished()
            writer.finishWriting { [self] in
                queue.async { [self] in
                    let err = failureError ?? writer.error
                    let ok = !failed && writer.status == .completed && err == nil
                    completion(ok, err)
                }
            }
        } else {
            let err = failureError ?? writer.error ?? CaptureError("Clip writer was not writing")
            queue.async {
                completion(false, err)
            }
        }
    }

    private func drainVideo() {
        guard !failed, writer.status == .writing else { return }
        while !pendingVideo.isEmpty && videoInput.isReadyForMoreMediaData {
            let next = pendingVideo.removeFirst()
            guard videoInput.append(next) else {
                markFailed(writer.error ?? CaptureError("Clip video append failed"))
                return
            }
            framesWritten += 1
        }
    }

    private func markFailed(_ error: Error) {
        guard !failed else { return }
        failed = true
        failureError = error
        report("Clip writer error: \(error)")
    }
}

/// Long-running standby replay-buffer daemon keeping compressed HEVC/H.264 video
/// and mixed 48 kHz PCM audio solely in RAM until `start` flushes a clip to disk.
final class ReplayDaemon: NSObject, SCStreamDelegate, SCStreamOutput, @unchecked Sendable {
    private struct PendingStart {
        let outputURL: URL
        let preRollSec: Double
        let deadline: CMTime
        let respond: ([String: Any]) -> Void
    }

    private let queue = DispatchQueue(label: "skydive.capture.replay", qos: .userInitiated)
    private let options: Options
    private let configuration: SCStreamConfiguration
    private let followMic: Bool
    private let status: StatusChannel?
    private let controlDir: URL

    private var stream: SCStream!
    private var encoder: ReplayEncoder!
    private var controlSocket: ControlSocket?
    private var microphone: Microphone?
    private var signals: [DispatchSourceSignal] = []
    private var timer: DispatchSourceTimer?

    private var videoRing: VideoRingBuffer<CMSampleBuffer>
    private var audioRing: AudioRingBuffer
    private let converters = [PCMConverter(), PCMConverter()]
    private var recentPacketPTS: [[CMTime]] = [[], []]
    private var totalPacketCounts = [0, 0]
    private var conversionErrors = 0
    private var earlyAudio: [(AudioTimeline.Track, CMTime, [Float])] = []

    private var daemonEpoch: CMTime?
    private var latestPixelBuffer: CVPixelBuffer?
    private var nextEncodeFrame = 0
    private var forceNextKeyframe = true
    private var micDeadline = 0.0
    private var tickCount = 0
    private var announced = false

    private var activeClip: ClipWriter?
    private var pendingStart: PendingStart?
    private var pendingStopResponder: (([String: Any]) -> Void)?
    private var pendingShutdownResponders: [([String: Any]) -> Void] = []
    private var shuttingDown = false
    private var finishing = false
    private var streamStarted = false
    private var streamError: Error?
    private var waiter: CheckedContinuation<Int32, Never>?

    init(_ options: Options, display: SCDisplay, allowMic: Bool, status: StatusChannel?) throws {
        guard let controlDir = options.controlDir else {
            throw CaptureError("Expected --control-dir DIR in --replay-daemon mode")
        }
        self.options = options
        self.controlDir = controlDir
        self.status = status
        self.followMic = allowMic
        self.videoRing = VideoRingBuffer(preRollSec: options.preRoll, fps: options.fps)
        self.audioRing = AudioRingBuffer(preRollSec: options.preRoll)

        let filter = SCContentFilter(display: display, excludingWindows: [])
        let config = SCStreamConfiguration()
        let size = filter.contentRect.size
        guard size.width > 0, size.height > 0 else { throw CaptureError("Empty display") }
        let nativeWidth = Int(size.width * CGFloat(filter.pointPixelScale))
        config.width = min(nativeWidth, options.width == 0 ? nativeWidth : options.width) & ~1
        config.height = max(2, Int((size.height * CGFloat(config.width) / size.width / 2).rounded()) * 2)
        config.pixelFormat = kCVPixelFormatType_32BGRA
        config.queueDepth = 6
        config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(options.fps))
        config.showsCursor = true
        config.showMouseClicks = options.clicks
        config.capturesAudio = options.audio
        config.sampleRate = AudioTimeline.rate
        config.channelCount = 2
        config.captureMicrophone = false
        configuration = config

        super.init()

        encoder = try ReplayEncoder(
            width: config.width,
            height: config.height,
            fps: options.fps,
            codec: options.codec,
            quality: options.quality,
            queue: queue,
            onEncoded: { [weak self] sample, isSync in
                self?.handleEncodedVideo(sample, isSync: isSync)
            },
            onError: { [weak self] error in
                self?.handleFatalError(error)
            }
        )
        stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        if options.audio {
            try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
        }
    }

    func run() async -> Int32 {
        await withCheckedContinuation { continuation in
            queue.async { [self] in
                waiter = continuation
                start()
            }
        }
    }

    private var now: CMTime { CMClockGetTime(CMClockGetHostTimeClock()) }

    private func start() {
        if status?.isCancelled == true || isWatcherDead() {
            handleFatalError(CaptureError("Replay daemon cancelled before startup"))
            return
        }
        do {
            controlSocket = try ControlSocket(controlDir: controlDir, queue: queue) { [weak self] cmd, req, respond in
                self?.handleCommand(cmd, req, respond: respond)
            }
        } catch {
            handleFatalError(error)
            return
        }

        if followMic {
            microphone = Microphone(queue: queue) { [weak self] sample, pts in
                self?.receiveAudio(sample, track: .microphone, pts: pts)
            }
            microphone?.start()
        }

        stream.startCapture { [self] error in
            queue.async { [self] in
                guard !finishing, !shuttingDown else { return }
                if let error {
                    handleFatalError(error)
                    return
                }
                streamStarted = true
                if status?.isCancelled == true || isWatcherDead() {
                    beginShutdown(respond: nil)
                    return
                }
                installControls()
            }
        }
    }

    private func installControls() {
        micDeadline = now.seconds + 1.5
        for sig in [SIGINT, SIGTERM] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: queue)
            source.setEventHandler { [weak self] in
                self?.beginShutdown(respond: nil)
            }
            signals.append(source)
            source.resume()
        }
        let clock = DispatchSource.makeTimerSource(queue: queue)
        clock.schedule(deadline: .now(), repeating: .milliseconds(20), leeway: .milliseconds(4))
        clock.setEventHandler { [weak self] in
            self?.tick()
        }
        timer = clock
        clock.resume()
    }

    // MARK: - SCStreamOutput & SCStreamDelegate

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard !finishing else { return }
        let pts = sample.presentationTimeStamp
        guard sample.isValid, sample.dataReadiness == .ready, pts.isNumeric else { return }

        switch type {
        case .screen:
            guard !shuttingDown else { return }
            guard let image = sample.imageBuffer,
                  let info = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                      as? [[SCStreamFrameInfo: Any]],
                  let statusVal = info.first?[.status] as? Int,
                  statusVal == SCFrameStatus.complete.rawValue || statusVal == SCFrameStatus.started.rawValue
            else { return }
            if daemonEpoch == nil {
                daemonEpoch = pts
                for (track, time, values) in earlyAudio {
                    mixAudio(values, track: track, pts: time)
                }
                earlyAudio.removeAll()
            }
            // Hold at most a single latest IOSurface for steady fps pacing on static desktops.
            latestPixelBuffer = image
            if nextEncodeFrame == 0 {
                encodeDueFrames(now: pts)
            }
        case .audio:
            receiveAudio(sample, track: .system, pts: pts)
        case .microphone:
            receiveAudio(sample, track: .microphone, pts: pts)
        @unknown default:
            break
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { [self] in
            guard !finishing else { return }
            handleFatalError(error)
        }
    }

    private func receiveAudio(_ sample: CMSampleBuffer, track: AudioTimeline.Track, pts: CMTime) {
        guard !finishing, (!shuttingDown || activeClip != nil), options.audio else { return }
        guard sample.isValid, sample.dataReadiness == .ready, pts.isNumeric else { return }
        do {
            let lag = (now - pts).seconds
            guard abs(lag) < 3 else { throw CaptureError("Invalid \(track) timestamp") }
            let values = try converters[track.rawValue].decode(sample)
            guard !values.isEmpty else { return }
            totalPacketCounts[track.rawValue] += 1
            if totalPacketCounts[track.rawValue] == 1 {
                report("\(track) first_packet_lag_ms=\(Int(lag * 1000)) frames=\(sample.numSamples)")
            }
            if daemonEpoch == nil {
                if earlyAudio.count == 100 { earlyAudio.removeFirst() }
                earlyAudio.append((track, pts, values))
            } else {
                mixAudio(values, track: track, pts: pts)
            }
        } catch {
            conversionErrors += 1
            if conversionErrors == 1 { report("Audio conversion: \(error)") }
        }
    }

    private func mixAudio(_ values: [Float], track: AudioTimeline.Track, pts: CMTime) {
        guard let epoch = daemonEpoch else { return }
        let idx = AudioRingBuffer.sampleIndex(for: pts, epoch: epoch)
        audioRing.mix(values, track: track, at: idx)

        let tIdx = track.rawValue
        recentPacketPTS[tIdx].append(pts)
        let retentionCutoff = pts - CMTime(seconds: videoRing.retentionSec + 2.0, preferredTimescale: 60_000)
        while let first = recentPacketPTS[tIdx].first, first < retentionCutoff {
            recentPacketPTS[tIdx].removeFirst()
        }
        if let clip = activeClip, !clip.isStopping {
            if track == .microphone { clip.micPackets += 1 }
            else { clip.systemPackets += 1 }
        }
    }

    // MARK: - Encoding & Timer Pumping

    private func tick() {
        guard !finishing else { return }
        let current = now
        tickCount &+= 1

        if !shuttingDown, tickCount % 10 == 0 {
            if status?.isCancelled == true || isWatcherDead() {
                report("Watcher lock released or capture cancelled; shutting down replay daemon")
                beginShutdown(respond: nil)
                return
            }
        }

        if !shuttingDown {
            encodeDueFrames(now: current)
        }

        if let pending = pendingStart, current >= pending.deadline {
            pendingStart = nil
            pending.respond(["ok": false, "error": "Timed out waiting for initial keyframe"])
        }

        if let clip = activeClip, let epoch = daemonEpoch {
            let nowSample = AudioRingBuffer.sampleIndex(for: current, epoch: epoch)
            if clip.pump(audioRing: audioRing, now: current, nowSample: nowSample) {
                finalizeActiveClip()
            }
        }

        if !announced, !shuttingDown, controlSocket != nil, videoRing.hasSyncFrame,
           !followMic || totalPacketCounts[1] > 0 || current.seconds >= micDeadline {
            let mode = configuration.capturesAudio
                ? (totalPacketCounts[1] > 0 ? "mic=1" : "mic=0")
                : "silent"
            let line = "READY \(mode)\n"
            status?.writeReady(line)
            FileHandle.standardOutput.write(Data(line.utf8))
            announced = true
        }
    }

    private func encodeDueFrames(now current: CMTime) {
        guard let epoch = daemonEpoch, let pixelBuffer = latestPixelBuffer else { return }
        let elapsed = max(0, (current - epoch).seconds)
        let targetCount = max(1, Int(elapsed * Double(options.fps)))
        let gap = targetCount - nextEncodeFrame

        if gap > options.fps * 3 {
            if activeClip == nil {
                // Recover cleanly from macOS sleep / clock jump while in standby.
                report("Standby clock jump (\(gap) ticks); resetting replay ring")
                nextEncodeFrame = targetCount - 1
                videoRing.clear()
                let newSample = AudioRingBuffer.sampleIndex(for: current, epoch: epoch)
                audioRing.reset(to: newSample)
                recentPacketPTS = [[], []]
                forceNextKeyframe = true
            } else if gap > options.fps * 12 {
                // Stall while recording: finalize the stalled clip cleanly, keep daemon alive.
                report("Active clip stalled for >12s; stopping clip")
                activeClip?.requestStop(at: current)
                return
            } else {
                report("Video stalled during clip; skipping \(gap - 1) ticks")
                nextEncodeFrame = targetCount - 1
                forceNextKeyframe = true
            }
        }

        let duration = CMTime(value: 1, timescale: CMTimeScale(options.fps))
        while nextEncodeFrame < targetCount {
            // Backpressure guard: never pile up IOSurfaces inside VideoToolbox.
            if encoder.inFlight >= 2 { break }
            let pts = epoch + CMTime(value: Int64(nextEncodeFrame), timescale: CMTimeScale(options.fps))
            let forceIDR = forceNextKeyframe || (nextEncodeFrame % options.fps == 0)
            forceNextKeyframe = false
            encoder.encode(pixelBuffer, pts: pts, duration: duration, forceKeyFrame: forceIDR)
            nextEncodeFrame += 1
        }
    }

    private func handleEncodedVideo(_ sample: CMSampleBuffer, isSync: Bool) {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !finishing else { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sample)
        guard pts.isNumeric else { return }
        let duration = CMTime(value: 1, timescale: CMTimeScale(options.fps))

        videoRing.append(BufferedVideoFrame(pts: pts, duration: duration, isSync: isSync, payload: sample))

        if let pending = pendingStart, isSync {
            pendingStart = nil
            beginClip(outputURL: pending.outputURL, preRollSec: pending.preRollSec, respond: pending.respond)
            return
        }

        if let clip = activeClip, !clip.isStopping {
            clip.appendLiveVideo(sample)
        }
    }

    // MARK: - Control Socket Commands

    private func handleCommand(_ cmd: String, _ req: [String: Any], respond: @escaping ([String: Any]) -> Void) {
        dispatchPrecondition(condition: .onQueue(queue))
        if shuttingDown && cmd != "ping" {
            respond(["ok": false, "error": "Daemon is shutting down"])
            return
        }

        switch cmd {
        case "ping":
            let audioMode = configuration.capturesAudio
                ? (totalPacketCounts[1] > 0 ? "native_mic+system_audio" : "native_system_audio")
                : "none"
            var pingReply: [String: Any] = [
                "ok": true,
                "recording": activeClip != nil || pendingStart != nil,
                "buffered_video_frames": videoRing.count,
                "buffered_sec": round3(videoRing.bufferedDurationSec),
                "audio_mode": audioMode,
                "mic_packets_total": totalPacketCounts[1],
                "system_packets_total": totalPacketCounts[0]
            ]
            if let activePath = activeClip?.outputURL.path ?? pendingStart?.outputURL.path {
                pingReply["active_output"] = activePath
            }
            respond(pingReply)

        case "start":
            if activeClip != nil || pendingStart != nil {
                respond(["ok": false, "error": "Already recording"])
                return
            }
            guard let rawOutput = req["output"] as? String, !rawOutput.isEmpty else {
                respond(["ok": false, "error": "Missing output path"])
                return
            }
            guard rawOutput.hasPrefix("/") else {
                respond(["ok": false, "error": "Output path must be absolute"])
                return
            }
            let outputURL = URL(fileURLWithPath: rawOutput)
            var st = Darwin.stat()
            if lstat(outputURL.path, &st) == 0 {
                respond(["ok": false, "error": "Refusing to overwrite \(outputURL.lastPathComponent)"])
                return
            }
            var requestedPreRoll = options.preRoll
            if let num = req["pre_roll_sec"] as? NSNumber {
                let value = num.doubleValue
                guard value.isFinite && value >= 0 else {
                    respond(["ok": false, "error": "Invalid pre_roll_sec"])
                    return
                }
                requestedPreRoll = min(value, videoRing.retentionSec)
            } else if req["pre_roll_sec"] != nil && !(req["pre_roll_sec"] is NSNull) {
                respond(["ok": false, "error": "Invalid pre_roll_sec type"])
                return
            }

            if videoRing.hasSyncFrame && daemonEpoch != nil {
                beginClip(outputURL: outputURL, preRollSec: requestedPreRoll, respond: respond)
            } else {
                forceNextKeyframe = true
                pendingStart = PendingStart(
                    outputURL: outputURL,
                    preRollSec: requestedPreRoll,
                    deadline: now + CMTime(seconds: 2.0, preferredTimescale: 60_000),
                    respond: respond
                )
            }

        case "stop":
            if let pending = pendingStart {
                pendingStart = nil
                pending.respond(["ok": false, "error": "Start cancelled by stop"])
                respond(["ok": false, "error": "Not recording"])
                return
            }
            guard let clip = activeClip else {
                respond(["ok": false, "error": "Not recording"])
                return
            }
            if clip.isStopping {
                respond(["ok": false, "error": "Clip is already stopping"])
                return
            }
            pendingStopResponder = respond
            clip.requestStop(at: now)
            if let epoch = daemonEpoch {
                let current = now
                let nowSample = AudioRingBuffer.sampleIndex(for: current, epoch: epoch)
                if clip.pump(audioRing: audioRing, now: current, nowSample: nowSample) {
                    finalizeActiveClip()
                }
            }

        case "shutdown":
            beginShutdown(respond: respond)

        default:
            respond(["ok": false, "error": "Unknown command: \(cmd)"])
        }
    }

    private func beginClip(
        outputURL: URL,
        preRollSec: Double,
        respond: @escaping ([String: Any]) -> Void
    ) {
        guard let epoch = daemonEpoch,
              let selection = videoRing.selectFlush(preRollSec: preRollSec) else {
            respond(["ok": false, "error": "No buffered keyframe available"])
            return
        }
        let current = now
        let originSample = AudioRingBuffer.sampleIndex(for: selection.originPTS, epoch: epoch)
        let initSys = recentPacketPTS[0].filter { $0 >= selection.originPTS }.count
        let initMic = recentPacketPTS[1].filter { $0 >= selection.originPTS }.count

        var preStat = Darwin.stat()
        let existedBefore = (lstat(outputURL.path, &preStat) == 0)

        do {
            let clip = try ClipWriter(
                outputURL: outputURL,
                originPTS: selection.originPTS,
                originSample: originSample,
                flushedFrames: selection.frames,
                nowPTS: current,
                fps: options.fps,
                audioEnabled: options.audio,
                audioBitrate: options.audioBitrate,
                initialSystemPackets: initSys,
                initialMicPackets: initMic
            )
            let nowSample = AudioRingBuffer.sampleIndex(for: current, epoch: epoch)
            _ = clip.pump(audioRing: audioRing, now: current, nowSample: nowSample)
            activeClip = clip
            respond([
                "ok": true,
                "pre_roll_actual_sec": round3(clip.preRollActualSec),
                "video_frames_flushed": clip.videoFramesFlushed,
                "clip_origin_host_ns": clip.originHostNS
            ])
        } catch {
            if !existedBefore {
                unlink(outputURL.path)
            }
            respond(["ok": false, "error": "\(error)"])
        }
    }

    /// Probes `<control_dir>/watcher.lock` with a non-blocking exclusive flock.
    /// If the lock file exists and becomes acquirable, the owning watcher process exited/crashed.
    private func isWatcherDead() -> Bool {
        let lockPath = controlDir.appendingPathComponent("watcher.lock").path
        let fd = open(lockPath, O_RDWR | O_CLOEXEC)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        if flock(fd, LOCK_EX | LOCK_NB) == 0 {
            _ = flock(fd, LOCK_UN)
            return true
        }
        return false
    }

    private func finalizeActiveClip() {
        guard let clip = activeClip, !clip.finishing else { return }
        clip.finish(on: queue) { [weak self] ok, error in
            guard let self else { return }
            let responder = self.pendingStopResponder
            self.pendingStopResponder = nil
            self.activeClip = nil

            report(
                "clip_done ok=\(ok ? 1 : 0) frames=\(clip.framesWritten) "
                + "duration_sec=\(round3(clip.durationSec)) "
                + "pre_roll_sec=\(round3(clip.preRollActualSec)) "
                + "audio_samples=\(clip.audioSamplesWritten) "
                + "system_packets=\(clip.systemPackets) mic_packets=\(clip.micPackets)"
            )

            if let responder {
                var reply: [String: Any] = [
                    "ok": ok,
                    "frames": clip.framesWritten,
                    "duration_sec": round3(clip.durationSec),
                    "mic_packets": clip.micPackets,
                    "system_packets": clip.systemPackets
                ]
                if !ok, let error {
                    reply["error"] = "\(error)"
                }
                responder(reply)
            }

            if self.shuttingDown {
                self.finishDaemonShutdown()
            }
        }
    }

    // MARK: - Shutdown & Error Handling

    private func beginShutdown(respond: (([String: Any]) -> Void)?) {
        if let respond {
            pendingShutdownResponders.append(respond)
        }
        guard !shuttingDown else { return }
        shuttingDown = true

        if let pending = pendingStart {
            pendingStart = nil
            pending.respond(["ok": false, "error": "Daemon is shutting down"])
        }

        if let clip = activeClip {
            if !clip.isStopping {
                clip.requestStop(at: now)
            }
            if let epoch = daemonEpoch {
                let current = now
                let nowSample = AudioRingBuffer.sampleIndex(for: current, epoch: epoch)
                if clip.pump(audioRing: audioRing, now: current, nowSample: nowSample) {
                    finalizeActiveClip()
                }
            } else {
                finalizeActiveClip()
            }
            return
        }

        finishDaemonShutdown()
    }

    private func handleFatalError(_ error: Error) {
        guard !finishing else { return }
        report("Replay daemon fatal error: \(error)")
        streamError = error
        beginShutdown(respond: nil)
    }

    private func finishDaemonShutdown() {
        guard !finishing else { return }
        finishing = true
        timer?.cancel()
        timer = nil
        for sig in signals { sig.cancel() }
        signals.removeAll()

        let exitCode: Int32 = streamError == nil ? 0 : 1
        let responders = pendingShutdownResponders
        pendingShutdownResponders.removeAll()
        for responder in responders {
            responder(["ok": exitCode == 0])
        }

        // Allow dispatched response writes on `queue` to flush before closing the socket.
        queue.async { [self] in
            controlSocket?.close()
            controlSocket = nil
            microphone?.stop()
            microphone = nil
            encoder.invalidate()
            latestPixelBuffer = nil
            videoRing.clear()

            var resumed = false
            let complete: () -> Void = { [self] in
                guard !resumed else { return }
                resumed = true
                waiter?.resume(returning: exitCode)
                waiter = nil
            }
            if streamStarted {
                queue.asyncAfter(deadline: .now() + 3.0) { complete() }
                stream.stopCapture { [self] _ in
                    queue.async { complete() }
                }
            } else {
                complete()
            }
        }
    }
}
