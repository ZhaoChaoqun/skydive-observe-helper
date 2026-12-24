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
            default:
                guard var raw = args.next() else { throw CaptureError("Missing value for \(flag)") }
                if flag == "--audio-bitrate", raw.lowercased().hasSuffix("k") {
                    raw = String(raw.dropLast()) + "000"
                }
                guard let value = Int(raw) else { throw CaptureError("Invalid \(flag)") }
                switch flag {
                case "--display" where value >= 1: display = value
                case "--width" where (16...8192).contains(value): width = value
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
    private var switching = false
    private var microphoneID: String?
    private var nextDeviceCheck = 0.0
    private var micDeadline = 0.0
    private var lastStreamMic = 0.0
    private var recoveryMic: Microphone?
    private var lastRecoveryPacket = 0.0
    private var routeGeneration = 0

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
            try await recorder.stream.startCapture()
            let result = await withCheckedContinuation { waiter in
                recorder.queue.async {
                    recorder.waiter = waiter
                    recorder.installControls()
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
        config.width = min(Int(size.width * CGFloat(filter.pointPixelScale)), options.width) & ~1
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
        microphoneID = allowMic ? AVCaptureDevice.default(for: .audio)?.uniqueID : nil
        config.captureMicrophone = microphoneID != nil
        configuration = config
        movie = try Movie(options, width: config.width, height: config.height)
        super.init()
        stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        if options.audio {
            try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
            if allowMic { try stream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: queue) }
        }
    }

    private func installControls() {
        lastStreamMic = now.seconds
        micDeadline = lastStreamMic + 1.5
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
            } else if followMic, !switching, time.seconds >= nextDeviceCheck {
                nextDeviceCheck = time.seconds + 1
                refreshMicrophone()
            }
            if stopTime == nil, configuration.captureMicrophone, !switching {
                if recoveryMic != nil, time.seconds - lastRecoveryPacket > 3 {
                    // A route can restart under the same device UID.
                    stopRecovery()
                }
                if recoveryMic == nil, time.seconds - lastStreamMic > (movie.micPackets == 0 ? 0.2 : 0.5) {
                    recoverMissingMic()
                }
            }
            if try movie.pump(now: time) {
                finishing = true
                timer?.cancel()
                movie.writer.finishWriting { [self] in
                    if movie.writer.status != .completed || streamError != nil {
                        report("Capture failed: \(String(describing: movie.writer.error ?? streamError))")
                        waiter?.resume(returning: 1)
                    } else {
                        waiter?.resume(returning: 0)
                    }
                }
            } else if !announced, movie.ready,
                      !configuration.captureMicrophone || movie.micPackets > 0 || time.seconds >= micDeadline {
                let mode = configuration.capturesAudio ? (movie.micPackets > 0 ? "mic=1" : "mic=0") : "silent"
                FileHandle.standardOutput.write(Data("READY \(mode)\n".utf8))
                announced = true
            }
        } catch { fail(error) }
    }

    private func refreshMicrophone() {
        let current = AVCaptureDevice.default(for: .audio)?.uniqueID
        let previous = microphoneID
        guard current != previous else { return }
        stopRecovery()
        lastStreamMic = now.seconds
        switching = true
        configuration.captureMicrophone = current != nil
        configuration.microphoneCaptureDeviceID = current
        stream.updateConfiguration(configuration) { [self] error in
            queue.async { [self] in
                switching = false
                if let error {
                    configuration.microphoneCaptureDeviceID = previous
                    configuration.captureMicrophone = previous != nil
                    report("Microphone route change: \(error.localizedDescription)")
                } else {
                    microphoneID = current
                }
            }
        }
    }

    private func stopRecovery() {
        routeGeneration &+= 1
        recoveryMic?.stop()
        recoveryMic = nil
    }

    private func recoverMissingMic() {
        lastStreamMic = now.seconds
        lastRecoveryPacket = lastStreamMic
        let generation = routeGeneration
        guard let device = AVCaptureDevice.default(for: .audio) else { return }
        do {
            recoveryMic = try Microphone(device: device, queue: queue) { [weak self] sample, hostTime in
                guard let self, self.routeGeneration == generation, !self.draining, !self.finishing else { return }
                self.lastRecoveryPacket = self.now.seconds
                do { try self.movie.receive(sample, type: .microphone, hostTime: hostTime) }
                catch { self.fail(error) }
            }
            report("SCStream microphone stalled; using host-clock AVCaptureSession microphone")
        } catch {
            lastStreamMic += 5
            report("Microphone unavailable: \(error.localizedDescription)")
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard !draining, !finishing else { return }
        let before = movie.micPackets
        do { try movie.receive(sample, type: type) } catch { fail(error) }
        if movie.micPackets > before {
            lastStreamMic = now.seconds
            if recoveryMic != nil { stopRecovery() }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { [self] in
            guard stopTime == nil else { return }
            streamError = error
            stopTime = now
            drain()
        }
    }

    private func stop() {
        guard stopTime == nil else { return }
        stopTime = now
        stream.stopCapture { [self] error in
            queue.async { [self] in
                streamError = error
                drain()
            }
        }
    }

    private func drain() {
        stopRecovery()
        do {
            try movie.stop(at: stopTime!)
            draining = true
            tick()
        } catch { fail(error) }
    }

    private func fail(_ error: Error) -> Never {
        report("Capture failed: \(error)")
        if movie.writer.status == .writing { movie.writer.cancelWriting() }
        exit(1)
    }
}
