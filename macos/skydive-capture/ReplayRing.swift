import CoreMedia
import Foundation

/// Compressed video frame stored in the in-memory replay ring.
struct BufferedVideoFrame<Payload> {
    let pts: CMTime
    let duration: CMTime
    let isSync: Bool
    let payload: Payload
}

/// Bounded in-memory ring of compressed video frames with GOP-aware eviction.
/// Retention window defaults to `ceil(preRoll) + 2.0` seconds so we can always
/// walk back to a clean IDR keyframe at or before `latestPTS - preRoll`.
struct VideoRingBuffer<Payload> {
    let preRollSec: Double
    let retentionSec: Double
    let maxFrames: Int
    private(set) var frames: [BufferedVideoFrame<Payload>] = []

    init(preRollSec: Double, fps: Int) {
        self.preRollSec = preRollSec
        self.retentionSec = ceil(preRollSec) + 2.0
        self.maxFrames = max(16, Int(ceil(self.retentionSec) + 3.0) * max(fps, 1))
    }

    var count: Int { frames.count }
    var hasSyncFrame: Bool { frames.contains { $0.isSync } }
    var latestPTS: CMTime? { frames.last?.pts }
    var earliestPTS: CMTime? { frames.first?.pts }

    var bufferedDurationSec: Double {
        guard let first = frames.first, let last = frames.last else { return 0 }
        return max(0, (last.pts - first.pts).seconds)
    }

    mutating func clear() {
        frames.removeAll(keepingCapacity: true)
    }

    mutating func append(_ frame: BufferedVideoFrame<Payload>) {
        guard frame.pts.isNumeric else { return }
        if frames.isEmpty, !frame.isSync { return }
        if let last = frames.last, frame.pts <= last.pts { return }
        frames.append(frame)
        evictIfNeeded(latestPTS: frame.pts)
    }

    private mutating func evictIfNeeded(latestPTS: CMTime) {
        let retentionCutoff = latestPTS - CMTime(seconds: retentionSec, preferredTimescale: 60_000)
        let preRollCutoff = latestPTS - CMTime(seconds: preRollSec, preferredTimescale: 60_000)
        while frames.count > 1 {
            guard let nextSync = frames.dropFirst().firstIndex(where: { $0.isSync }) else {
                break
            }
            let agedOut = frames[0].pts < retentionCutoff && frames[nextSync].pts <= preRollCutoff
            let overCap = frames.count > maxFrames
            guard agedOut || overCap else { break }
            frames.removeFirst(nextSync)
        }
    }

    /// Selects the latest IDR frame with `pts <= max(latestPTS - preRoll, earliestIDR)`
    /// and returns that origin PTS along with all buffered frames from that IDR onward.
    func selectFlush(
        preRollSec requestedPreRoll: Double? = nil
    ) -> (originPTS: CMTime, frames: [BufferedVideoFrame<Payload>])? {
        guard let latest = frames.last,
              let firstSync = frames.firstIndex(where: { $0.isSync }) else {
            return nil
        }
        let preRoll = max(0, requestedPreRoll ?? preRollSec)
        let earliestIDR = frames[firstSync].pts
        let desiredStart = latest.pts - CMTime(seconds: preRoll, preferredTimescale: 60_000)
        let target = desiredStart > earliestIDR ? desiredStart : earliestIDR

        var chosen = firstSync
        for i in stride(from: frames.count - 1, through: firstSync, by: -1) {
            if frames[i].isSync && frames[i].pts <= target {
                chosen = i
                break
            }
        }
        return (frames[chosen].pts, Array(frames[chosen...]))
    }
}

/// Bounded 48 kHz mono Float32 ring buffer indexed by absolute host-clock sample position.
/// Reads are non-destructive so consecutive or overlapping clips share the same history.
struct AudioRingBuffer {
    let capacity: Int
    private var slots: [Float]
    private var trackEnds: [Int64] = [Int64.min, Int64.min]
    private(set) var writeHead: Int64 = 0
    private(set) var oldestValid: Int64 = 0
    private(set) var late: Int64 = 0
    private(set) var overlap: Int64 = 0
    private(set) var peak: [Float] = [0, 0]

    init(preRollSec: Double) {
        self.init(capacity: Int(ceil(preRollSec + 4.0)) * AudioTimeline.rate)
    }

    init(capacity: Int) {
        self.capacity = max(AudioTimeline.rate / 10, capacity)
        self.slots = [Float](repeating: 0, count: self.capacity)
    }

    static func sampleIndex(for pts: CMTime, epoch: CMTime) -> Int64 {
        CMTimeConvertScale(pts - epoch, timescale: CMTimeScale(AudioTimeline.rate),
                           method: .roundHalfAwayFromZero).value
    }

    mutating func reset(to position: Int64) {
        let clamped = max(Int64(0), position)
        slots.withUnsafeMutableBufferPointer { $0.initialize(repeating: 0) }
        writeHead = clamped
        oldestValid = clamped
        trackEnds = [Int64.min, Int64.min]
    }

    mutating func mix(_ samples: [Float], track: AudioTimeline.Track, at start: Int64) {
        guard !samples.isEmpty else { return }
        let index = track.rawValue
        let limit = start + Int64(samples.count)
        guard limit > 0 else { return }

        if limit > writeHead {
            advanceWriteHead(to: limit)
        }

        let effectiveStart = max(Int64(0), start)
        if limit > effectiveStart {
            if effectiveStart < oldestValid {
                late += min(limit, oldestValid) - effectiveStart
            }
            let overlapStart = max(effectiveStart, oldestValid)
            if trackEnds[index] > overlapStart {
                overlap += max(0, min(limit, trackEnds[index]) - overlapStart)
            }
        }

        let first = max(Int64(0), oldestValid, trackEnds[index], start)
        guard limit > first else { return }
        trackEnds[index] = limit

        let gain = AudioTimeline.gain(for: track)
        let cap = Int64(capacity)
        for pos in first..<limit {
            let sample = samples[Int(pos - start)]
            guard sample.isFinite else { continue }
            peak[index] = max(peak[index], abs(sample))
            slots[Int(pos % cap)] += sample * gain
        }
    }

    private mutating func advanceWriteHead(to newHead: Int64) {
        guard newHead > writeHead else { return }
        let cap = Int64(capacity)
        let advance = newHead - writeHead
        if advance >= cap {
            slots.withUnsafeMutableBufferPointer { $0.initialize(repeating: 0) }
        } else {
            for pos in writeHead..<newHead {
                slots[Int(pos % cap)] = 0
            }
        }
        writeHead = newHead
        oldestValid = max(oldestValid, writeHead - cap)
    }

    /// Non-destructive slice aligned to an arbitrary absolute sample position.
    /// Positions outside `[oldestValid, writeHead)` yield silence (0.0).
    func read(from start: Int64, count: Int) -> [Float] {
        guard count > 0 else { return [] }
        var result = [Float](repeating: 0, count: count)
        let cap = Int64(capacity)
        for i in 0..<count {
            let pos = start + Int64(i)
            if pos >= oldestValid && pos < writeHead {
                result[i] = AudioTimeline.softLimit(slots[Int(pos % cap)])
            }
        }
        return result
    }
}

enum ClipAudioSchedule {
    static let reorderSamples = Int64(AudioTimeline.rate * 35 / 100) // 350 ms Bluetooth/SCStream jitter window
    static let stopAudioSettleSec = 0.35

    /// Computes the next safe audio sample boundary for a clip writer without
    /// advancing past `finalAudioEndSample` before the 350 ms reorder window settles.
    static func target(
        audioCursor: Int64,
        nowSample: Int64,
        stopElapsedSec: Double?,
        finalAudioEndSample: Int64?
    ) -> (targetEnd: Int64, flushingFinalTail: Bool) {
        let liveTarget = max(audioCursor, nowSample - reorderSamples)
        guard let stopElapsedSec, let finalEnd = finalAudioEndSample else {
            return (liveTarget, false)
        }
        let settled = stopElapsedSec >= stopAudioSettleSec
        let targetEnd = settled ? finalEnd : min(finalEnd, liveTarget)
        return (targetEnd, targetEnd == finalEnd)
    }
}

enum SampleBufferRetime {
    static func isSyncSample(_ sample: CMSampleBuffer) -> Bool {
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
            as? [[CFString: Any]],
              let first = attachments.first else {
            return true
        }
        if let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool, notSync {
            return false
        }
        if let depends = first[kCMSampleAttachmentKey_DependsOnOthers] as? Bool, depends {
            return false
        }
        return true
    }

    static func retime(
        _ sample: CMSampleBuffer,
        originPTS: CMTime,
        timescale: CMTimeScale = 60_000
    ) throws -> CMSampleBuffer {
        let rawPTS = CMSampleBufferGetPresentationTimeStamp(sample)
        guard rawPTS.isNumeric else { throw CaptureError("Video sample missing numeric PTS") }
        let relPTS = CMTimeConvertScale(rawPTS - originPTS, timescale: timescale,
                                        method: .roundHalfAwayFromZero)
        guard relPTS >= .zero else {
            throw CaptureError("Video sample PTS \(rawPTS.seconds) precedes origin \(originPTS.seconds)")
        }
        let rawDTS = CMSampleBufferGetDecodeTimeStamp(sample)
        let relDTS: CMTime
        if rawDTS.isNumeric {
            let shifted = CMTimeConvertScale(rawDTS - originPTS, timescale: timescale,
                                             method: .roundHalfAwayFromZero)
            relDTS = shifted >= .zero ? shifted : relPTS
        } else {
            relDTS = .invalid
        }
        let duration = CMSampleBufferGetDuration(sample)
        var timing = CMSampleTimingInfo(
            duration: duration,
            presentationTimeStamp: relPTS,
            decodeTimeStamp: relDTS
        )
        var copy: CMSampleBuffer?
        let status = CMSampleBufferCreateCopyWithNewTiming(
            allocator: kCFAllocatorDefault,
            sampleBuffer: sample,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleBufferOut: &copy
        )
        guard status == noErr, let copy else {
            throw CaptureError("Failed to retime compressed video sample: \(status)")
        }
        return copy
    }
}
