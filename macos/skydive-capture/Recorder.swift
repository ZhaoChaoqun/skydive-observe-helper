import AVFoundation
import CoreGraphics
import Darwin
import ScreenCaptureKit

func report(_ text: String) {
    FileHandle.standardError.write(Data((text + "\n").utf8))
}

struct Options {
    let output: URL
    var display = 1
    var width = 1440
    var fps = 12
    var codec: AVVideoCodecType = .hevc
    var quality = 45
    var audioBitrate = 64_000
    var audio = true
    var clicks = false

    init(arguments: [String]) throws {
        var args = arguments.makeIterator()
        var path: String?
        while let flag = args.next() {
            switch flag {
            case "--no-mic": audio = false
            case "--show-clicks": clicks = true
            case "--output": path = args.next()
            case "--codec":
                switch args.next() {
                case "h264": codec = .h264
                case "hevc": codec = .hevc
                default: throw CaptureError("Expected --codec hevc or h264")
                }
            default:
                guard var raw = args.next() else { throw CaptureError("Missing value for \(flag)") }
                if flag == "--audio-bitrate", raw.lowercased().hasSuffix("k") {
                    raw = String(raw.dropLast()) + "000"
                }
                guard let value = Int(raw) else { throw CaptureError("Invalid \(flag)") }
                switch flag {
                case "--display" where value >= 1: display = value
                case "--width" where value == 0 || (16...8192).contains(value): width = value
                case "--fps" where (1...60).contains(value): fps = value
                case "--quality" where (1...100).contains(value): quality = value
                case "--audio-bitrate" where (16_000...320_000).contains(value): audioBitrate = value
                default: throw CaptureError("Unknown option or unsupported value: \(flag) \(value)")
                }
            }
        }
        guard let path, !path.isEmpty else { throw CaptureError("Expected --output PATH") }
        output = URL(fileURLWithPath: path)
        guard !FileManager.default.fileExists(atPath: output.path) else {
            throw CaptureError("Refusing to overwrite \(output.lastPathComponent)")
        }
    }
}

@main
final class Recorder: NSObject, SCStreamDelegate, SCStreamOutput, @unchecked Sendable {
    private let queue = DispatchQueue(label: "skydive.capture", qos: .userInitiated)
    private let configuration: SCStreamConfiguration
    private let movie: Movie
    private let followMic: Bool
    private var stream: SCStream!
    private var signals: [DispatchSourceSignal] = []
    private var timer: DispatchSourceTimer?
    private var announced = false
    private var stopTime: CMTime?
    private var draining = false
    private var finishing = false
    private var streamError: Error?
    private var microphone: Microphone?
    private var micDeadline = 0.0

    // Keep the main run loop alive for Core Audio route / capture notifications.
    static func main() {
        Task { @MainActor in await run() }
        CFRunLoopRun()
    }

    @MainActor
    private static func run() async {
        do {
            let options = try Options(arguments: Array(CommandLine.arguments.dropFirst()))
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            // Match screencapture -D: the main screen is always number 1.
            let mainID = CGMainDisplayID()
            let displays = content.displays.filter { $0.displayID == mainID }
                + content.displays.filter { $0.displayID != mainID }
            guard options.display <= displays.count else { throw CaptureError("Display not found") }
            var mic = false
            if options.audio {
                mic = await AVCaptureDevice.requestAccess(for: .audio)
                if !mic { report("Microphone permission unavailable; recording system audio only") }
            }
            let recorder = try Recorder(options, display: displays[options.display - 1], allowMic: mic)
            let result = await withCheckedContinuation { waiter in
                recorder.queue.async {
                    recorder.waiter = waiter
                    recorder.start()
                }
            }
            withExtendedLifetime(recorder) { exit(result) }
        } catch {
            report("Capture startup: \(error)")
            exit(1)
        }
    }

    private var waiter: CheckedContinuation<Int32, Never>?

    init(_ options: Options, display: SCDisplay, allowMic: Bool) throws {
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
        followMic = allowMic
        // The replayd microphone can be silent even when authorization succeeds.
        config.captureMicrophone = false
        configuration = config
        movie = try Movie(options, width: config.width, height: config.height)
        super.init()
        stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        if options.audio {
            try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
        }
    }

    private func start() {
        if followMic {
            microphone = Microphone(queue: queue) { [weak self] sample, pts in
                guard let self, !self.draining, !self.finishing else { return }
                do { try self.movie.receive(sample, type: .microphone, hostTime: pts) }
                catch { self.fail(error) }
            }
            microphone?.start()
        }
        stream.startCapture { [self] error in
            queue.async { [self] in
                guard !finishing, stopTime == nil else { return }
                if let error { fail(error); return }
                installControls()
            }
        }
    }

    private func installControls() {
        micDeadline = now.seconds + 1.5
        for sig in [SIGINT, SIGTERM] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: queue)
            source.setEventHandler { [weak self] in self?.stop() }
            signals.append(source)
            source.resume()
        }
        let clock = DispatchSource.makeTimerSource(queue: queue)
        clock.schedule(deadline: .now(), repeating: .milliseconds(20), leeway: .milliseconds(4))
        clock.setEventHandler { [weak self] in self?.tick() }
        timer = clock
        clock.resume()
    }

    private var now: CMTime { CMClockGetTime(CMClockGetHostTimeClock()) }

    private func tick() {
        guard !finishing else { return }
        do {
            let time = now
            if let stopTime {
                if (time - stopTime).seconds > 5 { throw CaptureError("Capture drain timed out") }
                if !draining { return }
            }
            if try movie.pump(now: time) {
                finish()
            } else if !announced, movie.ready,
                      !followMic || movie.micPackets > 0 || time.seconds >= micDeadline {
                let mode = configuration.capturesAudio ? (movie.micPackets > 0 ? "mic=1" : "mic=0") : "silent"
                FileHandle.standardOutput.write(Data("READY \(mode)\n".utf8))
                announced = true
            }
        } catch { fail(error) }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard !draining, !finishing else { return }
        do { try movie.receive(sample, type: type) } catch { fail(error) }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { [self] in
            guard !finishing, stopTime == nil else { return }
            streamError = error
            stopTime = now
            drain()
        }
    }

    private func stop() {
        guard !finishing, stopTime == nil else { return }
        stopTime = now
        stream.stopCapture { [self] error in
            queue.async { [self] in
                guard !finishing else { return }
                streamError = error
                drain()
            }
        }
    }

    private func drain() {
        microphone?.stop()
        microphone = nil
        do {
            try movie.stop(at: stopTime!)
            draining = true
            tick()
        } catch { fail(error) }
    }

    private func finish() {
        guard !finishing else { return }
        finishing = true
        timer?.cancel()
        microphone?.stop()
        microphone = nil
        guard movie.writer.status == .writing else {
            report("Capture ended before finalization: \(String(describing: movie.writer.error))")
            waiter?.resume(returning: 1)
            return
        }
        movie.writer.finishWriting { [self] in
            queue.async { [self] in
                let ok = movie.writer.status == .completed && streamError == nil
                if !ok { report("Capture incomplete: \(String(describing: movie.writer.error ?? streamError))") }
                waiter?.resume(returning: ok ? 0 : 1)
            }
        }
    }

    private func fail(_ error: Error) {
        guard !finishing else { return }
        report("Capture failed; preserving written fragments: \(error)")
        streamError = error
        if stopTime == nil { stream.stopCapture(completionHandler: nil) }
        movie.sealPartial()
        finish()
    }
}
