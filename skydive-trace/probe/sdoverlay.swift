// sdoverlay - watch what Skydive draws on its transparent full-screen canvas window and read the text in it.
// Usage: sdoverlay [--save DIR] [--interval 0.7] [--once]
// Prints JSON lines: overlay_shown / overlay_changed (with OCR text and bounding box) and overlay_hidden.
// Needs Screen Recording permission for the app that runs it (Terminal), because it captures Skydive's window.
import Foundation
import AppKit
import CoreGraphics
import Vision

setvbuf(stdout, nil, _IOLBF, 0)
var saveDir: String? = nil
var interval = 0.7
var once = false
var it = CommandLine.arguments.dropFirst().makeIterator()
while let a = it.next() {
    if a == "--save" { saveDir = it.next() }
    else if a == "--interval" { interval = Double(it.next() ?? "0.7") ?? 0.7 }
    else if a == "--once" { once = true }
}
if let d = saveDir { try? FileManager.default.createDirectory(atPath: d, withIntermediateDirectories: true) }

func emit(_ d: [String: Any]) {
    var o = d; o["t"] = Date().timeIntervalSince1970; o["src"] = "canvas"
    if let data = try? JSONSerialization.data(withJSONObject: o), let s = String(data: data, encoding: .utf8) { print(s) }
}
func skydivePid() -> pid_t? {
    NSWorkspace.shared.runningApplications.first { $0.bundleIdentifier == "com.openai.sky.dive" || $0.localizedName == "Skydive" }?.processIdentifier
}
// Skydive's drawing canvases: unnamed windows that cover a whole display
func canvasWindows(_ pid: pid_t) -> [(id: CGWindowID, frame: CGRect)] {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] else { return [] }
    var out: [(CGWindowID, CGRect)] = []
    for w in list where (w[kCGWindowOwnerPID as String] as? Int32) == pid {
        let name = w[kCGWindowName as String] as? String ?? ""
        let b = w[kCGWindowBounds as String] as? [String: Double] ?? [:]
        let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
        let layer = w[kCGWindowLayer as String] as? Int ?? 0
        if name.isEmpty && r.width >= 600 && r.height >= 400 && layer < 106 { out.append((CGWindowID(w[kCGWindowNumber as String] as? Int ?? 0), r)) }
    }
    return out
}
func capture(_ wid: CGWindowID) -> CGImage? {
    let path = NSTemporaryDirectory() + "sdoverlay-\(wid).png"
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    p.arguments = ["-x", "-o", "-l", String(wid), path]
    do { try p.run(); p.waitUntilExit() } catch { return nil }
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
}
// bounding box of visible (non-transparent) pixels, plus a coarse fingerprint of the content
func analyze(_ img: CGImage) -> (box: CGRect?, sig: Int) {
    let w = img.width, h = img.height, step = 4
    let sw = w / step, sh = h / step
    guard sw > 0, sh > 0, let ctx = CGContext(data: nil, width: sw, height: sh, bitsPerComponent: 8, bytesPerRow: sw * 4,
                                             space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return (nil, 0) }
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: sw, height: sh))
    guard let data = ctx.data else { return (nil, 0) }
    let px = data.bindMemory(to: UInt8.self, capacity: sw * sh * 4)
    var minX = sw, minY = sh, maxX = -1, maxY = -1
    var sig = 0
    for y in 0..<sh {
        for x in 0..<sw {
            let i = (y * sw + x) * 4
            let a = Int(px[i + 3])
            if a > 40 {
                if x < minX { minX = x }; if x > maxX { maxX = x }
                if y < minY { minY = y }; if y > maxY { maxY = y }
                sig = sig &* 31 &+ (Int(px[i]) >> 4) &+ (x << 8) &+ y
            }
        }
    }
    if maxX < 0 { return (nil, 0) }
    // the bitmap buffer's first row is the top of the image, so rows map directly to top-down pixel coordinates
    let box = CGRect(x: minX * step, y: minY * step, width: (maxX - minX + 1) * step, height: (maxY - minY + 1) * step)
    return (box, sig)
}
func ocr(_ img: CGImage) -> [String] {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.usesLanguageCorrection = true
    try? VNImageRequestHandler(cgImage: img, options: [:]).perform([req])
    let obs = (req.results ?? []).sorted { $0.boundingBox.minY > $1.boundingBox.minY }
    return obs.compactMap { $0.topCandidates(1).first?.string }
}

var reportedFailure = false
var last: [CGWindowID: Int] = [:]
var shown: [CGWindowID: Bool] = [:]
while true {
    if let pid = skydivePid() {
        for (wid, frame) in canvasWindows(pid) {
            guard let img = capture(wid) else {
                if !reportedFailure {
                    emit(["type": "error", "message": "screencapture failed for Skydive's canvas window; grant Screen Recording to the terminal app (System Settings > Privacy & Security > Screen Recording)"])
                    reportedFailure = true
                }
                continue
            }
            let (box, sig) = analyze(img)
            let scale = Double(img.width) / Double(frame.width)
            if let b = box {
                if last[wid] != sig {
                    let pad = 8
                    let crop = CGRect(x: max(0, Int(b.minX) - pad), y: max(0, Int(b.minY) - pad),
                                      width: min(img.width - max(0, Int(b.minX) - pad), Int(b.width) + 2 * pad),
                                      height: min(img.height - max(0, Int(b.minY) - pad), Int(b.height) + 2 * pad))
                    var lines: [String] = []
                    var file: String? = nil
                    if let c = img.cropping(to: crop) {
                        lines = ocr(c)
                        if let d = saveDir {
                            let f = "\(d)/overlay-\(Int(Date().timeIntervalSince1970 * 1000)).png"
                            if let dest = CGImageDestinationCreateWithURL(URL(fileURLWithPath: f) as CFURL, "public.png" as CFString, 1, nil) {
                                CGImageDestinationAddImage(dest, c, nil); CGImageDestinationFinalize(dest); file = f
                            }
                        }
                    }
                    var ev: [String: Any] = ["type": shown[wid] == true ? "overlay_changed" : "overlay_shown", "wid": Int(wid),
                                             "x": frame.minX + b.minX / scale, "y": frame.minY + b.minY / scale,
                                             "w": b.width / scale, "h": b.height / scale,
                                             "text": lines.joined(separator: "\n"), "lines": lines.count]
                    if let f = file { ev["image"] = f }
                    emit(ev)
                    last[wid] = sig; shown[wid] = true
                }
            } else if shown[wid] == true {
                emit(["type": "overlay_hidden", "wid": Int(wid)])
                shown[wid] = false; last[wid] = nil
            }
        }
    }
    if once { break }
    Thread.sleep(forTimeInterval: interval)
}
