import AVFoundation

/// Some macOS releases accept captureMicrophone and register the output
/// successfully, then never deliver a microphone buffer. Recover *only* that
/// source in-process. The stream, video writer and audio timeline stay intact.
final class Microphone: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let session = AVCaptureSession()
    private let control = DispatchQueue(label: "skydive.mic")
    private let destination: (CMSampleBuffer, CMTime) -> Void

    init(device: AVCaptureDevice, queue: DispatchQueue,
         destination: @escaping (CMSampleBuffer, CMTime) -> Void) throws {
        self.destination = destination
        super.init()
        let input = try AVCaptureDeviceInput(device: device)
        let output = AVCaptureAudioDataOutput()
        guard session.canAddInput(input) else { throw CaptureError("Cannot add microphone device") }
        session.addInput(input)
        guard session.canAddOutput(output) else { throw CaptureError("Cannot add microphone output") }
        session.addOutput(output)
        output.setSampleBufferDelegate(self, queue: queue)
        control.async { [session] in session.startRunning() }
    }

    func stop() {
        control.async { [session] in session.stopRunning() }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard let clock = session.synchronizationClock else { return }
        let pts = CMSyncConvertTime(sample.presentationTimeStamp, from: clock, to: CMClockGetHostTimeClock())
        destination(sample, pts)
    }
}
