import AVFoundation
import CoreMedia

struct CaptureError: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

/// Both tracks are indexed by PTS relative to video frame zero, never by
/// packet count. Unwritten slots are silence, including after a device switch.
struct AudioTimeline {
    static let rate = 48_000
    enum Track: Int { case system, microphone }

    static func gain(for track: Track) -> Float {
        track == .system ? 0.65 : 1.0
    }

    /// Unity gain and slope up to the knee, then smoothly approach
    /// 0.95 to leave headroom for AAC intersample peaks.
    static func softLimit(_ value: Float) -> Float {
        let magnitude = abs(value)
        guard magnitude > 0.85 else { return value }
        let limited = 0.85 + 0.10 * tanh((magnitude - 0.85) / 0.10)
        return value < 0 ? -limited : limited
    }

    private var slots = [Float](repeating: 0, count: 3 * rate)
    private var ends = [0, 0]
    private(set) var cursor = 0
    private(set) var late = 0
    private(set) var overlap = 0
    private(set) var outsideWindow = 0
    private(set) var peak: [Float] = [0, 0]
    private(set) var firstPTS: [Int?] = [nil, nil]

    mutating func mix(_ samples: [Float], track: Track, at start: Int) {
        let index = track.rawValue
        let limit = start + samples.count
        let first = max(cursor, ends[index], start)
        let end = min(limit, cursor + slots.count)
        // Samples before the first screen frame are intentional pre-roll,
        // not late delivery. Account separately for duplicate PTS at packet edges.
        late += max(0, min(cursor, limit) - max(0, start))
        overlap += max(0, min(ends[index], limit) - max(cursor, start))
        outsideWindow += max(0, limit - max(start, cursor + slots.count))
        guard end > first else { return }
        if firstPTS[index] == nil { firstPTS[index] = first }
        ends[index] = end
        let gain = Self.gain(for: track)
        for frame in first..<end {
            let sample = samples[frame - start]
            guard sample.isFinite else { continue }
            peak[index] = max(peak[index], abs(sample))
            slots[frame % slots.count] += sample * gain
        }
    }

    mutating func take(_ count: Int) -> [Float] {
        var result = [Float](repeating: 0, count: count)
        for i in result.indices {
            let slot = (cursor + i) % slots.count
            result[i] = Self.softLimit(slots[slot])
            slots[slot] = 0
        }
        cursor += count
        return result
    }
}

/// SCStream's microphone format follows the input device, not SCStreamConfiguration.
/// Keep one converter per source so the resampler's phase survives packet boundaries.
final class PCMConverter {
    static let format = AVAudioFormat(standardFormatWithSampleRate: Double(AudioTimeline.rate), channels: 1)!
    private var converter: AVAudioConverter?

    func decode(_ sample: CMSampleBuffer) throws -> [Float] {
        guard let description = sample.formatDescription, sample.numSamples > 0 else { return [] }
        let format = AVAudioFormat(cmAudioFormatDescription: description)
        guard format.sampleRate > 0, format.channelCount > 0,
              let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(sample.numSamples))
        else { throw CaptureError("Invalid audio format") }
        input.frameLength = input.frameCapacity
        try sample.copyPCMData(fromRange: 0..<sample.numSamples, into: input.mutableAudioBufferList)
        if format == Self.format {
            return Array(UnsafeBufferPointer(start: input.floatChannelData![0], count: sample.numSamples))
        }
        if converter?.inputFormat != format {
            converter = AVAudioConverter(from: format, to: Self.format)
            converter?.primeMethod = .none
            converter?.downmix = true
        }
        let capacity = ceil(Double(sample.numSamples) * Self.format.sampleRate / format.sampleRate) + 64
        guard let converter,
              let output = AVAudioPCMBuffer(pcmFormat: Self.format, frameCapacity: AVAudioFrameCount(capacity))
        else { throw CaptureError("Cannot convert \(format) to 48 kHz mono") }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, state in
            if supplied {
                state.pointee = .noDataNow
                return nil
            }
            supplied = true
            state.pointee = .haveData
            return input
        }
        if let error { throw error }
        guard status != .error else { throw CaptureError("Audio conversion failed") }
        return Array(UnsafeBufferPointer(start: output.floatChannelData![0], count: Int(output.frameLength)))
    }

    static func packet(_ samples: [Float], start: Int) throws -> CMSampleBuffer {
        let size = samples.count * MemoryLayout<Float>.stride
        var block: CMBlockBuffer?
        let status = CMBlockBufferCreateWithMemoryBlock(
            allocator: nil, memoryBlock: nil, blockLength: size, blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil, offsetToData: 0, dataLength: size, flags: 0, blockBufferOut: &block)
        guard status == noErr, let block else { throw CaptureError("PCM allocation failed: \(status)") }
        let copy = samples.withUnsafeBytes {
            CMBlockBufferReplaceDataBytes(with: $0.baseAddress!, blockBuffer: block,
                                          offsetIntoDestination: 0, dataLength: size)
        }
        guard copy == noErr else { throw CaptureError("PCM copy failed: \(copy)") }
        var buffer: CMSampleBuffer?
        let result = CMAudioSampleBufferCreateReadyWithPacketDescriptions(
            allocator: nil, dataBuffer: block, formatDescription: format.formatDescription,
            sampleCount: samples.count,
            presentationTimeStamp: CMTime(value: Int64(start), timescale: CMTimeScale(AudioTimeline.rate)),
            packetDescriptions: nil, sampleBufferOut: &buffer)
        guard result == noErr, let buffer else { throw CaptureError("PCM packet failed: \(result)") }
        return buffer
    }
}
