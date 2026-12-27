import AVFoundation
import ScreenCaptureKit
import VideoToolbox

/// All mutations, including the timer and the shutdown barrier, run on the
/// same serial queue as SCStreamOutput. Only encoded media goes to disk.
final class Movie {
    let writer: AVAssetWriter
    private let video: AVAssetWriterInput
    private let pixels: AVAssetWriterInputPixelBufferAdaptor
    private let audio: AVAssetWriterInput?
    private let fps: Int
    private var frames: [(index: Int, image: CVPixelBuffer)] = []
    private var nextFrame = 0
    private var framesWritten = 0
    private var mixer = AudioTimeline()
    private let converters = [PCMConverter(), PCMConverter()]
    private var early: [(AudioTimeline.Track, CMTime, [Float])] = []
    private var conversionErrors = 0
    private var packetCounts = [0, 0]
    private var epoch: CMTime?
    private var finalFrameCount: Int?
    var ready: Bool { framesWritten > 0 }

    init(_ options: Options, width: Int, height: Int) throws {
        guard let outputURL = options.output else { throw CaptureError("Expected --output PATH") }
        fps = options.fps
        writer = try AVAssetWriter(outputURL: outputURL, fileType: .mov)
        // Fragment in place rather than asking AVFoundation to remux at exit.
        // A forced quit can still leave completed fragments playable.
        writer.movieFragmentInterval = CMTime(value: 5, timescale: 1)
        writer.initialMovieFragmentInterval = CMTime(value: 2, timescale: 1)
        // AVVideoQualityKey is for still images. Scale a real-time bitrate
        // budget with resolution, cadence and the existing 1...100 setting.
        let bitsPerPixel = options.codec == .h264 ? 0.18 : Double(options.quality) / 450
        let bits = Double(width * height * fps) * bitsPerPixel
        let settings: [String: Any] = [
            AVVideoCodecKey: options.codec,
            AVVideoWidthKey: width, AVVideoHeightKey: height,
            AVVideoEncoderSpecificationKey: [
                kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true
            ],
            AVVideoCompressionPropertiesKey: [
                AVVideoAverageBitRateKey: max(180_000, Int(bits)),
                AVVideoExpectedSourceFrameRateKey: fps,
                AVVideoMaxKeyFrameIntervalKey: 2 * fps,
                AVVideoAllowFrameReorderingKey: false
            ]
        ]
        guard writer.canApply(outputSettings: settings, forMediaType: .video) else {
            throw CaptureError("Hardware settings unavailable for \(options.codec.rawValue)")
        }
        video = AVAssetWriterInput(mediaType: .video, outputSettings: settings)
        video.expectsMediaDataInRealTime = true
        video.mediaTimeScale = 60_000
        pixels = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: video, sourcePixelBufferAttributes: nil)
        guard writer.canAdd(video) else { throw CaptureError("Cannot attach video encoder") }
        writer.add(video)
        if options.audio {
            let aac: [String: Any] = [
                AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: AudioTimeline.rate,
                AVNumberOfChannelsKey: 1, AVEncoderBitRateKey: options.audioBitrate
            ]
            guard writer.canApply(outputSettings: aac, forMediaType: .audio) else {
                throw CaptureError("Unsupported AAC settings")
            }
            let input = AVAssetWriterInput(mediaType: .audio, outputSettings: aac,
                                           sourceFormatHint: PCMConverter.format.formatDescription)
            input.expectsMediaDataInRealTime = true
            guard writer.canAdd(input) else { throw CaptureError("Cannot attach AAC encoder") }
            writer.add(input)
            audio = input
        } else {
            audio = nil
        }
        guard writer.startWriting() else { throw writer.error ?? CaptureError("Cannot start writer") }
        writer.startSession(atSourceTime: .zero)
    }

    var micPackets: Int { packetCounts[1] }

    func receive(_ sample: CMSampleBuffer, type: SCStreamOutputType, hostTime: CMTime? = nil) throws {
        let pts = hostTime ?? sample.presentationTimeStamp
        guard sample.isValid, sample.dataReadiness == .ready, pts.isNumeric else { return }
        switch type {
        case .screen:
            guard let image = sample.imageBuffer,
                  let info = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                      as? [[SCStreamFrameInfo: Any]],
                  let status = info.first?[.status] as? Int,
                  status == SCFrameStatus.complete.rawValue || status == SCFrameStatus.started.rawValue else { return }
            if epoch == nil {
                epoch = pts
                for (track, time, values) in early { place(values, track, time) }
                early.removeAll()
            }
            let index = Int(((pts - epoch!).seconds * Double(fps)).rounded())
            guard index >= nextFrame, index >= (frames.last?.index ?? 0) else { return }
            if frames.last?.index == index { frames.removeLast() }
            // Bound retained IOSurfaces even if the encoder is backpressured.
            if frames.count >= 3 { frames.removeLast() }
            frames.append((index, image))
            if !ready { try pump(now: pts) }
        case .audio, .microphone:
            guard audio != nil else { return }
            let track: AudioTimeline.Track = type == .audio ? .system : .microphone
            do {
                let lag = (CMClockGetTime(CMClockGetHostTimeClock()) - pts).seconds
                guard abs(lag) < 3 else { throw CaptureError("Invalid \(track) timestamp") }
                let values = try converters[track.rawValue].decode(sample)
                guard !values.isEmpty else { return }
                packetCounts[track.rawValue] += 1
                if packetCounts[track.rawValue] == 1 {
                    report("\(track) first_packet_lag_ms=\(Int(lag * 1000)) frames=\(sample.numSamples)")
                }
                if epoch == nil {
                    if early.count == 100 { early.removeFirst() }
                    early.append((track, pts, values))
                } else {
                    place(values, track, pts)
                }
            } catch {
                conversionErrors += 1
                if conversionErrors == 1 { report("Audio conversion: \(error)") }
            }
        @unknown default: break
        }
    }

    private func place(_ values: [Float], _ track: AudioTimeline.Track, _ pts: CMTime) {
        guard let epoch else { return }
        let offset = CMTimeConvertScale(pts - epoch, timescale: CMTimeScale(AudioTimeline.rate),
                                        method: .roundHalfAwayFromZero)
        mixer.mix(values, track: track, at: Int(offset.value))
    }

    private func videoTime(_ frame: Int) -> CMTime {
        CMTime(value: Int64(frame), timescale: CMTimeScale(fps))
    }

    func stop(at now: CMTime) throws {
        guard let epoch, ready else { throw CaptureError("No complete screen frame") }
        finalFrameCount = max(nextFrame, Int(ceil((now - epoch).seconds * Double(fps))))
    }

    /// Don't extend a partial movie to the wall time of a failed encoder.
    /// Let the writer end at the last accepted samples and keep any fragments.
    func sealPartial() {
        guard writer.status == .writing else { return }
        video.markAsFinished()
        audio?.markAsFinished()
    }

    /// Clock ticks only release due samples. The frame index is derived from
    /// source timestamps; a static desktop holds its last image. Allow a
    /// one-second reorder window for Bluetooth and cold encoder startup.
    /// This changes write latency, never the timestamp of a sample.
    @discardableResult
    func pump(now: CMTime) throws -> Bool {
        guard writer.status == .writing else { throw writer.error ?? CaptureError("Writer stopped") }
        guard let epoch else { return false }
        let elapsed = max(0, (now - epoch).seconds)
        let count = finalFrameCount ?? max(1, Int(elapsed * Double(fps)))
        let seconds = finalFrameCount.map { videoTime($0).seconds } ?? max(0, elapsed - 1)
        let end = Int((seconds * Double(AudioTimeline.rate)).rounded())
        // Don't synthesize hours of duplicate frames or silence after sleep.
        // A short stall can be bridged on the same timeline; a long one
        // takes the partial-finalization path rather than deleting the MOV.
        guard count - nextFrame <= fps * 12,
              audio == nil || end - mixer.cursor <= AudioTimeline.rate * 12 else {
            throw CaptureError("Capture clock or encoder stalled for more than 12 seconds")
        }
        if ready, count - nextFrame > fps * 3, video.isReadyForMoreMediaData {
            report("Video stalled; holding last frame for \(count - nextFrame - 1) ticks")
            nextFrame = count - 1
        }
        while nextFrame < count, video.isReadyForMoreMediaData, !frames.isEmpty {
            while frames.count > 1, frames[1].index <= nextFrame { frames.removeFirst() }
            guard pixels.append(frames[0].image, withPresentationTime: videoTime(nextFrame)) else {
                throw writer.error ?? CaptureError("Video append failed")
            }
            nextFrame += 1
            framesWritten += 1
        }
        if let audio {
            while mixer.cursor < end, audio.isReadyForMoreMediaData {
                let n = min(1024, end - mixer.cursor)
                if n < 1024 && finalFrameCount == nil { break }
                let start = mixer.cursor
                let packet = try PCMConverter.packet(mixer.take(n), start: start)
                guard audio.append(packet) else { throw writer.error ?? CaptureError("Audio append failed") }
            }
        }
        guard let total = finalFrameCount, nextFrame == total, audio == nil || mixer.cursor == end else {
            return false
        }
        writer.endSession(atSourceTime: videoTime(total))
        video.markAsFinished()
        audio?.markAsFinished()
        report("frames=\(framesWritten) held_ticks=\(total - framesWritten) audio_samples=\(mixer.cursor) system_packets=\(packetCounts[0]) mic_packets=\(packetCounts[1]) "
            + "system_peak=\(mixer.peak[0]) mic_peak=\(mixer.peak[1]) "
            + "system_start_sample=\(mixer.firstPTS[0] ?? -1) mic_start_sample=\(mixer.firstPTS[1] ?? -1) "
            + "late_samples=\(mixer.late) overlap_samples=\(mixer.overlap) overflow_samples=\(mixer.outsideWindow) "
            + "conversion_errors=\(conversionErrors)")
        return true
    }
}
