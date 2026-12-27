import AVFoundation
import CoreMedia
import Foundation

/// Standalone Swift tests for VideoRingBuffer, AudioRingBuffer, and SampleBufferRetime.
@main
struct ReplayRingTests {
    static func check(_ condition: Bool, _ message: String = "", line: Int = #line) throws {
        if !condition { throw CaptureError("Failed at line \(line): \(message)") }
    }

    static func main() throws {
        do {
            try testVideoRingIDRSelectionAndExactPreRoll()
            try testVideoRingBoundedEvictionAndGopIntegrity()
            try testSampleBufferRetimingAndSyncDetection()
            try testAudioRingSampleAccurateSlicingAndWrapAround()
            try testAudioRingSleepJumpAndSilencePadding()
            try testClipAudioScheduleSettleAndPreSettleCap()
            print("ReplayRing: 6 passed")
        } catch {
            print(error)
            exit(1)
        }
    }

    static func testVideoRingIDRSelectionAndExactPreRoll() throws {
        let fps = 12
        let dur = CMTime(value: 1, timescale: CMTimeScale(fps))
        var ring = VideoRingBuffer<Int>(preRollSec: 3.0, fps: fps)
        try check(ring.retentionSec == 5.0)
        try check(ring.selectFlush() == nil)

        // Leading non-IDR frames before first keyframe are ignored.
        ring.append(BufferedVideoFrame(pts: CMTime(value: 0, timescale: 12), duration: dur, isSync: false, payload: -1))
        try check(ring.count == 0 && !ring.hasSyncFrame)

        // Fill 1.5 seconds (18 frames, < 3.0s preRoll): IDRs at 0 and 12.
        for i in 0..<18 {
            let pts = CMTime(value: Int64(i), timescale: 12)
            ring.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: i % 12 == 0, payload: i))
        }
        let earlyFlush = ring.selectFlush(preRollSec: 3.0)
        try check(earlyFlush != nil)
        try check(earlyFlush!.originPTS == CMTime(value: 0, timescale: 12), "Expected earliest IDR when buffer < preRoll")
        try check(earlyFlush!.frames.count == 18 && earlyFlush!.frames.first?.payload == 0)

        // Advance to t = 5.0s (frame 60, IDR): latest - 3.0s == 2.0s (exact IDR at frame 24).
        for i in 18...60 {
            let pts = CMTime(value: Int64(i), timescale: 12)
            ring.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: i % 12 == 0, payload: i))
        }
        let exactFlush = ring.selectFlush(preRollSec: 3.0)
        try check(exactFlush != nil)
        try check(exactFlush!.originPTS == CMTime(value: 24, timescale: 12), "Expected exact IDR at 2.0s")
        try check(exactFlush!.frames.first?.isSync == true && exactFlush!.frames.first?.payload == 24)
        try check(exactFlush!.frames.last?.payload == 60 && exactFlush!.frames.count == 37)

        // Advance to t = 5.5s (frame 66, P-frame): latest - 3.0s == 2.5s -> walks back to IDR at 2.0s (frame 24).
        for i in 61...66 {
            let pts = CMTime(value: Int64(i), timescale: 12)
            ring.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: i % 12 == 0, payload: i))
        }
        let midGopFlush = ring.selectFlush(preRollSec: 3.0)
        try check(midGopFlush != nil)
        try check(midGopFlush!.originPTS == CMTime(value: 24, timescale: 12))
        let actualPreRoll = (CMTime(value: 66, timescale: 12) - midGopFlush!.originPTS).seconds
        try check(abs(actualPreRoll - 3.5) < 0.001)

        // Requested preRoll = 0.0 picks latest IDR (frame 60 at 5.0s).
        let zeroPreRoll = ring.selectFlush(preRollSec: 0.0)
        try check(zeroPreRoll?.originPTS == CMTime(value: 60, timescale: 12))
        try check(zeroPreRoll?.frames.count == 7)
    }

    static func testVideoRingBoundedEvictionAndGopIntegrity() throws {
        let fps = 12
        let dur = CMTime(value: 1, timescale: CMTimeScale(fps))
        var ring = VideoRingBuffer<Int>(preRollSec: 3.0, fps: fps)

        // Stream 20 seconds (240 frames) with 1 IDR/sec; verify bounded eviction and GOP integrity.
        for i in 0..<240 {
            let pts = CMTime(value: Int64(i), timescale: 12)
            ring.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: i % 12 == 0, payload: i))
            // Duplicate / non-monotonic PTS must be ignored.
            ring.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: true, payload: 999_999))
            try check(ring.frames.first?.isSync == true, "Ring head must always be an IDR")
            try check(ring.count <= ring.maxFrames, "Ring exceeded maxFrames")
        }

        // Steady-state retention stays around 5..6 seconds (~60..73 frames), far below 240.
        try check(ring.count >= 60 && ring.count <= 74, "Unexpected steady-state ring count: \(ring.count)")
        try check(ring.bufferedDurationSec >= 4.9 && ring.bufferedDurationSec <= 6.1)

        let flush = ring.selectFlush(preRollSec: 3.0)
        try check(flush != nil)
        let latest = CMTime(value: 239, timescale: 12)
        let preRoll = (latest - flush!.originPTS).seconds
        try check(preRoll >= 3.0 - 1e-6 && preRoll <= 4.0 + 1e-6, "Pre-roll out of expected IDR window: \(preRoll)")
        try check(flush!.frames.first?.isSync == true)

        // Single-IDR starvation: never evict the only IDR in the ring.
        var singleIDR = VideoRingBuffer<Int>(preRollSec: 3.0, fps: fps)
        for i in 0..<80 {
            let pts = CMTime(value: Int64(i), timescale: 12)
            singleIDR.append(BufferedVideoFrame(pts: pts, duration: dur, isSync: i == 0, payload: i))
        }
        try check(singleIDR.hasSyncFrame && singleIDR.frames.first?.payload == 0)
    }

    static func testSampleBufferRetimingAndSyncDetection() throws {
        var formatDesc: CMFormatDescription?
        let fmtStatus = CMVideoFormatDescriptionCreate(
            allocator: kCFAllocatorDefault,
            codecType: kCMVideoCodecType_HEVC,
            width: 640,
            height: 360,
            extensions: nil,
            formatDescriptionOut: &formatDesc
        )
        try check(fmtStatus == noErr && formatDesc != nil)

        func makeSample(pts: CMTime, dts: CMTime, isSync: Bool) throws -> CMSampleBuffer {
            var block: CMBlockBuffer?
            let bytes: [UInt8] = [0x00, 0x00, 0x00, 0x01, 0x26]
            let rc1 = CMBlockBufferCreateWithMemoryBlock(
                allocator: nil, memoryBlock: nil, blockLength: bytes.count,
                blockAllocator: kCFAllocatorDefault, customBlockSource: nil,
                offsetToData: 0, dataLength: bytes.count, flags: 0, blockBufferOut: &block
            )
            try check(rc1 == noErr && block != nil)
            let rc2 = bytes.withUnsafeBytes {
                CMBlockBufferReplaceDataBytes(with: $0.baseAddress!, blockBuffer: block!,
                                              offsetIntoDestination: 0, dataLength: bytes.count)
            }
            try check(rc2 == noErr)
            var timing = CMSampleTimingInfo(
                duration: CMTime(value: 1, timescale: 12),
                presentationTimeStamp: pts,
                decodeTimeStamp: dts
            )
            var size = bytes.count
            var sample: CMSampleBuffer?
            let rc3 = CMSampleBufferCreateReady(
                allocator: kCFAllocatorDefault,
                dataBuffer: block,
                formatDescription: formatDesc,
                sampleCount: 1,
                sampleTimingEntryCount: 1,
                sampleTimingArray: &timing,
                sampleSizeEntryCount: 1,
                sampleSizeArray: &size,
                sampleBufferOut: &sample
            )
            try check(rc3 == noErr && sample != nil)
            if !isSync,
               let arr = CMSampleBufferGetSampleAttachmentsArray(sample!, createIfNecessary: true) {
                let dict = unsafeBitCast(CFArrayGetValueAtIndex(arr, 0), to: CFMutableDictionary.self)
                CFDictionarySetValue(
                    dict,
                    Unmanaged.passUnretained(kCMSampleAttachmentKey_NotSync).toOpaque(),
                    Unmanaged.passUnretained(kCFBooleanTrue).toOpaque()
                )
            }
            return sample!
        }

        let origin = CMTime(value: 120, timescale: 12) // 10.0s
        let idr = try makeSample(pts: origin, dts: origin, isSync: true)
        let pFrame = try makeSample(pts: CMTime(value: 123, timescale: 12), dts: .invalid, isSync: false)
        let tooEarly = try makeSample(pts: CMTime(value: 119, timescale: 12), dts: .invalid, isSync: true)

        try check(SampleBufferRetime.isSyncSample(idr) == true)
        try check(SampleBufferRetime.isSyncSample(pFrame) == false)

        let retimedIDR = try SampleBufferRetime.retime(idr, originPTS: origin)
        try check(CMSampleBufferGetPresentationTimeStamp(retimedIDR) == .zero)
        try check(CMSampleBufferGetDecodeTimeStamp(retimedIDR) == .zero)
        try check(SampleBufferRetime.isSyncSample(retimedIDR) == true)

        let retimedP = try SampleBufferRetime.retime(pFrame, originPTS: origin)
        try check(abs(CMSampleBufferGetPresentationTimeStamp(retimedP).seconds - 0.25) < 1e-6)
        try check(!CMSampleBufferGetDecodeTimeStamp(retimedP).isValid)
        try check(SampleBufferRetime.isSyncSample(retimedP) == false)

        var threw = false
        do {
            _ = try SampleBufferRetime.retime(tooEarly, originPTS: origin)
        } catch {
            threw = true
        }
        try check(threw, "Expected error when retiming sample before originPTS")
    }

    static func testAudioRingSampleAccurateSlicingAndWrapAround() throws {
        // Use small capacity (5000 samples) to verify wrap-around across multiple cycles.
        var ring = AudioRingBuffer(capacity: 5_000)

        // Write 3 full wrap-around cycles (15,000 samples) with sample-indexed markers.
        for block in 0..<30 {
            let start = Int64(block * 500)
            var sys = [Float](repeating: 0, count: 500)
            var mic = [Float](repeating: 0, count: 500)
            sys[0] = 0.4 // 0.4 * 0.65 = 0.26
            mic[0] = 0.3 // 0.3 * 1.00 = 0.30 -> mixed = 0.56
            mic[1] = 1.2 // > 0.85 -> soft-limited
            ring.mix(sys, track: .system, at: start)
            ring.mix(mic, track: .microphone, at: start)
        }
        try check(ring.writeHead == 15_000)
        try check(ring.oldestValid == 10_000)

        // Align slice to an arbitrary clipOriginPTS (e.g. 12,000 samples = 0.25s from epoch).
        let epoch = CMTime(value: 10, timescale: 1)
        let originPTS = CMTime(value: 10_250, timescale: 1_000) // +0.25s -> 12,000 samples
        let originSample = AudioRingBuffer.sampleIndex(for: originPTS, epoch: epoch)
        try check(originSample == 12_000)

        let slice1 = ring.read(from: originSample, count: 1_000)
        try check(slice1.count == 1_000)
        try check(abs(slice1[0] - 0.56) < 0.0001)
        try check(abs(slice1[1] - AudioTimeline.softLimit(1.2)) < 0.0001)
        try check(abs(slice1[500] - 0.56) < 0.0001)
        try check(slice1[2..<500].allSatisfy { $0 == 0 })

        // Non-destructive: an overlapping second read yields identical samples.
        let slice2 = ring.read(from: originSample, count: 1_000)
        try check(slice1 == slice2)

        // Duplicate overlap at packet edges does not double-add; late packet before oldestValid is ignored.
        ring.mix([0.5, 0.5], track: .microphone, at: 14_998)
        ring.mix([0.5, 0.5], track: .system, at: 500)
        try check(ring.overlap == 2)
        try check(ring.late == 2)
    }

    static func testAudioRingSleepJumpAndSilencePadding() throws {
        var ring = AudioRingBuffer(capacity: 4_800)
        ring.mix([0.5, 0.5, 0.5, 0.5], track: .microphone, at: 100)
        // Partial pre-valid + valid + post-writeHead read pads outside ranges with silence.
        let padded = ring.read(from: 98, count: 8)
        try check(padded == [0, 0, 0.5, 0.5, 0.5, 0.5, 0, 0])

        // Large jump (> capacity) simulating wake from sleep must zero old ring slots completely.
        ring.mix([0.25], track: .microphone, at: 100_000)
        try check(ring.oldestValid == 100_001 - 4_800)
        let afterJump = ring.read(from: 99_998, count: 5)
        try check(afterJump == [0, 0, 0.25, 0, 0])

        // Reading evicted historical range returns silence (not wrapped-around residue).
        let evicted = ring.read(from: 100, count: 4)
        try check(evicted == [0, 0, 0, 0])
    }

    static func testClipAudioScheduleSettleAndPreSettleCap() throws {
        // Settle window matches the 350ms reorder window (never prematurely flushes 200ms of silence at 0.15s).
        try check(ClipAudioSchedule.stopAudioSettleSec == 0.35)
        try check(ClipAudioSchedule.reorderSamples == 16_800)

        let finalEnd: Int64 = 100_000
        let cursor: Int64 = 83_200 // exactly 350ms behind finalEnd

        // At 0.15s post-stop, live nowSample has only moved +7,200 samples; must NOT settle yet.
        let at150ms = ClipAudioSchedule.target(
            audioCursor: cursor,
            nowSample: finalEnd + 7_200,
            stopElapsedSec: 0.15,
            finalAudioEndSample: finalEnd
        )
        try check(at150ms.targetEnd == 90_400 && !at150ms.flushingFinalTail)

        // Pre-settle liveTarget must never overshoot finalAudioEndSample even if nowSample jumps ahead.
        let capped = ClipAudioSchedule.target(
            audioCursor: cursor,
            nowSample: finalEnd + 40_000,
            stopElapsedSec: 0.20,
            finalAudioEndSample: finalEnd
        )
        try check(capped.targetEnd == finalEnd && capped.flushingFinalTail)

        // At >= 0.35s post-stop, settles cleanly to exact finalAudioEndSample for tail flush.
        let settled = ClipAudioSchedule.target(
            audioCursor: cursor,
            nowSample: finalEnd + 10_000,
            stopElapsedSec: 0.35,
            finalAudioEndSample: finalEnd
        )
        try check(settled.targetEnd == finalEnd && settled.flushingFinalTail)
    }
}
