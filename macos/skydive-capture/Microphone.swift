import AVFoundation
import CoreAudio

/// Input selection, capture callbacks and teardown all run on Recorder.queue.
/// Device changes never touch SCStream, AVAssetWriter, or the shared timeline.
final class Microphone: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let queue: DispatchQueue
    private let destination: (CMSampleBuffer, CMTime) -> Void
    private var session: AVCaptureSession?
    private var output: AVCaptureAudioDataOutput?
    private var currentUID: String?
    private var listener: AudioObjectPropertyListenerBlock?
    private var observer: NSObjectProtocol?
    private var stopped = false
    private var generation = 0
    private var retryCount = 0
    private var awaitingFirstPacket = false
    private let system = AudioObjectID(kAudioObjectSystemObject)
    private var defaultInput = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)

    init(queue: DispatchQueue, destination: @escaping (CMSampleBuffer, CMTime) -> Void) {
        self.queue = queue
        self.destination = destination
    }

    func start() {
        dispatchPrecondition(condition: .onQueue(queue))
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            guard let self, !self.stopped else { return }
            self.retryCount = 0
            self.bindDefaultDevice()
        }
        let result = AudioObjectAddPropertyListenerBlock(system, &defaultInput, queue, block)
        if result == noErr { listener = block }
        else { report("Default microphone listener unavailable: \(result)") }
        bindDefaultDevice()
    }

    private func defaultDevice() -> AVCaptureDevice? {
        // CoreAudio can report a changed UID before AVFoundation updates its default.
        var id = AudioDeviceID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout.size(ofValue: id))
        guard AudioObjectGetPropertyData(system, &defaultInput, 0, nil, &size, &id) == noErr else {
            return AVCaptureDevice.default(for: .audio)
        }
        guard id != kAudioObjectUnknown else { return nil }
        var address = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var uid: Unmanaged<CFString>?
        size = UInt32(MemoryLayout.size(ofValue: uid))
        if AudioObjectGetPropertyData(id, &address, 0, nil, &size, &uid) == noErr, let uid {
            return AVCaptureDevice(uniqueID: uid.takeRetainedValue() as String)
        }
        return AVCaptureDevice.default(for: .audio)
    }

    private func bindDefaultDevice() {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !stopped else { return }
        guard let device = defaultDevice() else {
            detach()
            report("No default microphone; keeping system audio")
            retryIfNeeded()
            return
        }
        if currentUID == device.uniqueID, session?.isRunning == true { return }
        do {
            let next = AVCaptureSession()
            let sink = AVCaptureAudioDataOutput()
            let input = try AVCaptureDeviceInput(device: device)
            guard next.canAddInput(input) else { throw CaptureError("Cannot add microphone device") }
            next.addInput(input)
            guard next.canAddOutput(sink) else { throw CaptureError("Cannot add microphone output") }
            next.addOutput(sink)
            // Keep the previous route until the replacement is configured.
            detach()
            session = next
            awaitingFirstPacket = true
            currentUID = device.uniqueID
            output = sink
            sink.setSampleBufferDelegate(self, queue: queue)
            let token = generation
            observer = NotificationCenter.default.addObserver(
                forName: AVCaptureSession.runtimeErrorNotification, object: next, queue: nil
            ) { [weak self] _ in
                self?.queue.async { [weak self] in
                    guard let self, !self.stopped, self.generation == token else { return }
                    report("Microphone runtime error; rebinding the input")
                    self.detach()
                    self.retryIfNeeded()
                }
            }
            next.startRunning()
            if !next.isRunning {
                detach()
                retryIfNeeded()
            }
        } catch {
            report("Cannot bind microphone: \(error.localizedDescription)")
            retryIfNeeded()
        }
    }

    /// Bluetooth services may briefly have no device during a handoff.
    /// Never restart a healthy session on a repeating timer.
    private func retryIfNeeded() {
        guard retryCount < 3 else { return }
        let token = generation
        retryCount += 1
        queue.asyncAfter(deadline: .now() + 0.25 * Double(retryCount)) { [weak self] in
            guard let self, !self.stopped, self.generation == token else { return }
            self.bindDefaultDevice()
        }
    }

    private func detach() {
        generation &+= 1
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        output?.setSampleBufferDelegate(nil, queue: nil)
        output = nil
        session?.stopRunning()
        session = nil
        currentUID = nil
    }

    func stop() {
        dispatchPrecondition(condition: .onQueue(queue))
        stopped = true
        if let listener {
            AudioObjectRemovePropertyListenerBlock(system, &defaultInput, queue, listener)
            self.listener = nil
        }
        detach()
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard !stopped, output === self.output, let clock = session?.synchronizationClock else { return }
        if awaitingFirstPacket {
            awaitingFirstPacket = false
            retryCount = 0
        }
        let pts = CMSyncConvertTime(sample.presentationTimeStamp, from: clock, to: CMClockGetHostTimeClock())
        destination(sample, pts)
    }
}
