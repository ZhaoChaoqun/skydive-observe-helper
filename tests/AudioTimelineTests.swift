import AVFoundation
import CoreMedia
import Foundation

/// Standalone to keep "make test" independent of TCC, real microphones and a WindowServer.
@main
struct AudioTimelineTests {
    static func check(_ condition: Bool, _ message: String = "", line: Int = #line) throws {
        if !condition { throw CaptureError("Failed at line \(line): \(message)") }
    }

    static func main() throws {
        do {
            try testSharedEpochAndOverlap()
            try testLongStreamWithMissingPackets()
            try testFormatChangeAndAACInput()
            try testLimiterPreservesQuietAudioAndSmoothsLoudPeaks()
            print("AudioTimeline: 4 passed")
        } catch {
            print(error)
            exit(1)
        }
    }

    static func testSharedEpochAndOverlap() throws {
        var mix = AudioTimeline()
        // Negative pre-roll: frame 0 of the MOV falls inside a system packet.
        mix.mix([0.1, 0.2, 0.3, 0], track: .system, at: -2)
        mix.mix([0.1, 0.4, 0.3], track: .microphone, at: 1)
        mix.mix([0.9, 0.5], track: .microphone, at: 3)
        mix.mix([1, 1], track: .system, at: 4)
        let rendered = mix.take(7)
        let expected: [Float] = [0.195, 0.1, 0.4, 0.3, 0.9495055, 0.65, 0]
        for (actual, wanted) in zip(rendered, expected) { try check(abs(actual - wanted) < 0.0001) }
        // A late packet cannot overwrite committed audio or wrap into future seconds.
        mix.mix([1, 1, 1], track: .microphone, at: 0)
        try check(mix.firstPTS == [0, 1] && mix.overlap == 1 && mix.late == 3)
        try check(mix.outsideWindow == 0)
        try check(mix.take(144_001).allSatisfy { $0 == 0 })
    }

    static func testLimiterPreservesQuietAudioAndSmoothsLoudPeaks() throws {
        var mix = AudioTimeline()
        let values: [Float] = [0.1, 0.84, 0.85, 0.851, 0.95, 1.0, 1.6]
        mix.mix(values + values.map { -$0 }, track: .microphone, at: 0)
        let audio = mix.take(values.count * 2)
        try check(audio.prefix(3) == values.prefix(3))
        try check(abs(audio[3] - 0.851) < 0.00001)
        for i in values.indices {
            try check(audio[i] == -audio[i + values.count])
            try check(audio[i] <= 0.951)
            if i > 0 { try check(audio[i] > audio[i - 1]) }
        }
    }

    static func testLongStreamWithMissingPackets() throws {
        var timeline = AudioTimeline()
        // 200 s at 10 ms/packet; drop 10.5% of mic packets. Both markers must
        // still coincide to the sample on every second, across ring wraparounds.
        let step = 480
        let silence = [Float](repeating: 0, count: step)
        for packet in 0..<20_000 {
            let start = packet * step
            if packet % 100 == 0 {
                timeline.mix([0.5], track: .system, at: start)
                timeline.mix([0.5], track: .microphone, at: start)
            } else if packet % 200 > 21 {
                timeline.mix(silence, track: .microphone, at: start)
            }
            let audio = timeline.take(step)
            try check(abs(audio[0] - (packet % 100 == 0 ? 0.825 : 0)) < 0.0001)
            try check(audio.dropFirst().allSatisfy { $0 == 0 })
        }
        try check(timeline.cursor == 200 * 48_000)
    }

    static func testFormatChangeAndAACInput() throws {
        let converter = PCMConverter()
        for (rate, channels) in [(48_000, 2), (16_000, 1), (44_100, 1), (48_000, 1)] {
            let format = AVAudioFormat(standardFormatWithSampleRate: Double(rate),
                                       channels: AVAudioChannelCount(channels))!
            let count = rate / 50
            let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(count))!
            pcm.frameLength = pcm.frameCapacity
            for c in 0..<channels {
                for i in 0..<count {
                    pcm.floatChannelData![c][i] = 0.25 * sin(2 * .pi * Float(i) * 500 / Float(rate))
                }
            }
            var sample: CMSampleBuffer?
            let rc = CMAudioSampleBufferCreateWithPacketDescriptions(
                allocator: nil, dataBuffer: nil, dataReady: false, makeDataReadyCallback: nil,
                refcon: nil, formatDescription: format.formatDescription, sampleCount: count,
                presentationTimeStamp: .zero, packetDescriptions: nil, sampleBufferOut: &sample)
            try check(rc == noErr)
            guard let buffer = sample else { throw CaptureError("Cannot make PCM fixture") }
            try buffer.setDataBuffer(fromAudioBufferList: pcm.audioBufferList)
            CMSampleBufferSetDataReady(buffer)
            let frames = try converter.decode(buffer)
            try check(abs(frames.count - 960) < 8, "\(rate) Hz gave \(frames.count) frames")
            try check(frames.contains { abs($0) > 0.1 })
            let packet = try PCMConverter.packet(frames, start: 48_000 * 90)
            try check(packet.presentationTimeStamp.seconds == 90)
            try check(packet.numSamples == frames.count)
        }
    }
}
