import Foundation
import AppKit
import CoreGraphics
import ApplicationServices
import IOKit.hid

setvbuf(stdout, nil, _IOLBF, 0)
let args = CommandLine.arguments
var skyPid: pid_t = 0

func now() -> Double { Date().timeIntervalSince1970 }
let outLock = NSLock()
func emit(_ d: [String: Any]) {
    var o = d; o["t"] = o["t"] ?? now()
    if let data = try? JSONSerialization.data(withJSONObject: o), let s = String(data: data, encoding: .utf8) { outLock.lock(); print(s); outLock.unlock() }
}
func frontApp() -> NSRunningApplication? { NSWorkspace.shared.frontmostApplication }
func refreshPid() {
    if skyPid != 0, NSRunningApplication(processIdentifier: skyPid) != nil { return }
    if let a = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == "com.openai.sky.dive" || $0.localizedName == "Skydive" }) {
        skyPid = a.processIdentifier; emit(["src":"probe","type":"skydive_pid","pid":Int(skyPid)])
    }
}
refreshPid()
let axTrusted = AXIsProcessTrusted()
let inputAccess = IOHIDCheckAccess(kIOHIDRequestTypeListenEvent) == kIOHIDAccessTypeGranted
emit(["src":"probe","type":"started","pid":Int(skyPid),"ax_trusted":axTrusted,"input_monitoring":inputAccess,"screen_capture":CGPreflightScreenCaptureAccess()])

// ---------- Accessibility helpers ----------
let sysWide = AXUIElementCreateSystemWide()
func axStr(_ e: AXUIElement, _ attr: String) -> String? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, attr as CFString, &v) == .success, let val = v else { return nil }
    if let s = val as? String { return s.isEmpty ? nil : String(s.prefix(160)) }
    if let n = val as? NSNumber { return n.stringValue }
    return nil
}
func axParent(_ e: AXUIElement) -> AXUIElement? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, kAXParentAttribute as CFString, &v) == .success, let p = v else { return nil }
    return (p as! AXUIElement)
}
func describe(_ e: AXUIElement) -> [String: Any] {
    var d: [String: Any] = [:]
    var pid: pid_t = 0; AXUIElementGetPid(e, &pid)
    d["app"] = NSRunningApplication(processIdentifier: pid)?.localizedName ?? ""
    d["role"] = axStr(e, kAXRoleAttribute) ?? ""
    if let s = axStr(e, kAXSubroleAttribute) { d["subrole"] = s }
    var label = axStr(e, kAXTitleAttribute) ?? axStr(e, kAXDescriptionAttribute) ?? axStr(e, "AXLabel") ?? axStr(e, kAXHelpAttribute)
    if label == nil, let v = axStr(e, kAXValueAttribute), (d["role"] as? String) != "AXTextArea" { label = v }
    // climb up to two parents to find a readable label (e.g. text inside a button)
    var cur: AXUIElement? = e; var hops = 0
    while label == nil, hops < 3, let p = cur.flatMap(axParent) {
        label = axStr(p, kAXTitleAttribute) ?? axStr(p, kAXDescriptionAttribute); if label != nil { d["label_from"] = axStr(p, kAXRoleAttribute) ?? "" }
        cur = p; hops += 1
    }
    if let l = label { d["label"] = l }
    return d
}
func elementAt(_ p: CGPoint) -> [String: Any]? {
    guard axTrusted else { return nil }
    var el: AXUIElement?
    guard AXUIElementCopyElementAtPosition(sysWide, Float(p.x), Float(p.y), &el) == .success, let e = el else { return nil }
    return describe(e)
}
func windowTitle(_ app: NSRunningApplication?) -> String? {
    guard axTrusted, let a = app else { return nil }
    let ae = AXUIElementCreateApplication(a.processIdentifier)
    var w: CFTypeRef?
    guard AXUIElementCopyAttributeValue(ae, kAXFocusedWindowAttribute as CFString, &w) == .success, let win = w else { return nil }
    return axStr(win as! AXUIElement, kAXTitleAttribute)
}

// ---------- Frontmost app + focused element ----------
var lastWinTitle = ""
NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { n in
    if let a = n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication {
        emit(["src":"app","type":"app_activated","app":a.localizedName ?? "","bundle":a.bundleIdentifier ?? "","pid":Int(a.processIdentifier)])
    }
}
var lastFocus = ""
Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { _ in
    guard axTrusted else { return }
    let fa = frontApp()
    if let t = windowTitle(fa), t != lastWinTitle { lastWinTitle = t; emit(["src":"app","type":"window_title","app":fa?.localizedName ?? "","title":t]) }
    guard let a = fa, a.processIdentifier != skyPid else { return }
    let ae = AXUIElementCreateApplication(a.processIdentifier)
    var f: CFTypeRef?
    guard AXUIElementCopyAttributeValue(ae, kAXFocusedUIElementAttribute as CFString, &f) == .success, let fe = f else { return }
    var d = describe(fe as! AXUIElement)
    let key = "\(d["app"] ?? "")|\(d["role"] ?? "")|\(d["label"] ?? "")"
    if key != lastFocus { lastFocus = key; d["src"] = "ax"; d["type"] = "focus_changed"; emit(d) }
}

// ---------- Pointer & keyboard state polling (no Input Monitoring needed) ----------
var lastButtons = 0
var lastPos = NSEvent.mouseLocation
var lastMoveEmit = 0.0
var moving = false
var moveStart = CGPoint.zero
var keyDown = Set<UInt16>()
let mainH = NSScreen.screens.first?.frame.height ?? 0
func toCG(_ p: NSPoint) -> CGPoint { CGPoint(x: p.x, y: mainH - p.y) }   // Cocoa (bottom-left) -> CG (top-left) global coords
let keyNames: [UInt16: String] = [36:"Return",48:"Tab",49:"Space",51:"Delete",53:"Escape",123:"Left",124:"Right",125:"Down",126:"Up",116:"PageUp",121:"PageDown",115:"Home",119:"End",117:"ForwardDelete",76:"Enter"]
Timer.scheduledTimer(withTimeInterval: 1.0/120.0, repeats: true) { _ in
    let t = now()
    let pos = NSEvent.mouseLocation
    let cg = toCG(pos)
    let dist = hypot(pos.x - lastPos.x, pos.y - lastPos.y)
    if dist > 0.5 {
        if !moving { moving = true; moveStart = toCG(lastPos); emit(["src":"pointer","type":"move_start","x":moveStart.x,"y":moveStart.y]) }
        if t - lastMoveEmit > 0.05 { lastMoveEmit = t; emit(["src":"pointer","type":"move","x":cg.x,"y":cg.y]) }
        lastPos = pos
    } else if moving && t - lastMoveEmit > 0.12 {
        moving = false; emit(["src":"pointer","type":"move_end","x":cg.x,"y":cg.y,"from_x":moveStart.x,"from_y":moveStart.y])
    }
    let b = NSEvent.pressedMouseButtons
    if b != lastButtons {
        let down = b & ~lastButtons, up = lastButtons & ~b
        for (bit, name) in [(1,"left"),(2,"right"),(4,"middle")] {
            if down & bit != 0 {
                var d: [String: Any] = ["src":"pointer","type":"mouse_down","button":name,"x":cg.x,"y":cg.y,"front_app":frontApp()?.localizedName ?? ""]
                if let e = elementAt(cg) { d["element"] = e }
                emit(d)
            }
            if up & bit != 0 { emit(["src":"pointer","type":"mouse_up","button":name,"x":cg.x,"y":cg.y]) }
        }
        lastButtons = b
    }
    // keyboard: report key presses (key codes / named keys only, never typed characters)
    var mods: [String] = []
    let fl = CGEventSource.flagsState(.combinedSessionState)
    if fl.contains(.maskCommand) { mods.append("cmd") }; if fl.contains(.maskShift) { mods.append("shift") }
    if fl.contains(.maskAlternate) { mods.append("opt") }; if fl.contains(.maskControl) { mods.append("ctrl") }
    for k in UInt16(0)..<UInt16(128) where k < 54 || k > 63 {
        let isDown = CGEventSource.keyState(.combinedSessionState, key: CGKeyCode(k))
        if isDown && !keyDown.contains(k) {
            keyDown.insert(k)
            var d: [String: Any] = ["src":"keyboard","type":"key_down","keycode":Int(k),"mods":mods,"front_app":frontApp()?.localizedName ?? ""]
            if let n = keyNames[k] { d["key"] = n } else if !mods.filter({ $0 != "shift" }).isEmpty { d["key"] = "keycode \(k)" } else { d["key"] = "char" }
            emit(d)
        } else if !isDown && keyDown.contains(k) { keyDown.remove(k) }
    }
}
// scroll wheel cannot be polled; scrolls show up as AX value / visible-area changes.

// ---------- Skydive overlay windows ----------
struct Win: Equatable { let id: Int; let x, y, w, h: Double; let layer: Int; let alpha: Double; let name: String }
var known: [Int: Win] = [:]
Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in
    refreshPid()
    guard skyPid != 0, let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] else { return }
    var seen: [Int: Win] = [:]
    for w in list where (w[kCGWindowOwnerPID as String] as? Int32) == skyPid {
        let b = w[kCGWindowBounds as String] as? [String: Double] ?? [:]
        let win = Win(id: w[kCGWindowNumber as String] as? Int ?? 0, x: b["X"] ?? 0, y: b["Y"] ?? 0, w: b["Width"] ?? 0, h: b["Height"] ?? 0,
                      layer: w[kCGWindowLayer as String] as? Int ?? 0, alpha: w[kCGWindowAlpha as String] as? Double ?? 1,
                      name: w[kCGWindowName as String] as? String ?? "")
        if win.alpha <= 0.01 || win.w < 2 || win.h < 2 { continue }
        seen[win.id] = win
    }
    for (id, w) in seen where known[id] != w {
        emit(["src":"overlay","type": known[id] == nil ? "window_shown" : "window_changed","wid":id,"x":w.x,"y":w.y,"w":w.w,"h":w.h,"layer":w.layer,"alpha":w.alpha,"name":w.name])
    }
    for (id, w) in known where seen[id] == nil {
        emit(["src":"overlay","type":"window_hidden","wid":id,"x":w.x,"y":w.y,"w":w.w,"h":w.h,"layer":w.layer,"name":w.name])
    }
    known = seen
}
for (i, s) in NSScreen.screens.enumerated() {
    let num = s.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? Int ?? 0
    emit(["src":"probe","type":"screen","index":i,"display_id":num,"x":s.frame.origin.x,"y":mainH - s.frame.origin.y - s.frame.height,"w":s.frame.width,"h":s.frame.height,"scale":s.backingScaleFactor,"main":i==0])
}
signal(SIGTERM) { _ in exit(0) }
signal(SIGPIPE, SIG_IGN)
RunLoop.main.run()

