// NoxMusic: drives Music.app for hey-nox's music_* skills.
//
// It is a tiny background app (NoxMusic.app), always started through `open`, so macOS
// grants Automation (Apple Events to Music) and Accessibility to NoxMusic itself, the
// same whether a skill, a test or an ssh session runs it.
//
// usage (via music/nox-music.sh, which wraps `open -W -g -n`):
//   NoxMusic osa <file>                      run AppleScript against Music, print the result
//   NoxMusic open <url> <play|shuffle> [s]   open an Apple Music page, press its Play/Shuffle
//                                            button, wait up to s seconds for playback
//   NoxMusic dump [depth]                    print Music's accessibility tree (debugging)
//   NoxMusic trust                           print whether Accessibility is granted (prompts once)
import Cocoa
import ApplicationServices

let musicID = "com.apple.Music"
var out = ""
func emit(_ s: String) { out += s + "\n" }
func finish(_ code: Int32) -> Never {
    if let path = ProcessInfo.processInfo.environment["NOXMUSIC_OUT"] ?? argValue("--out") {
        try? out.write(toFile: path, atomically: true, encoding: .utf8)
    } else {
        FileHandle.standardOutput.write(Data(out.utf8))
    }
    exit(code)
}
func argValue(_ flag: String) -> String? {
    let a = CommandLine.arguments
    guard let i = a.firstIndex(of: flag), i + 1 < a.count else { return nil }
    return a[i + 1]
}
var args = CommandLine.arguments.dropFirst().map { $0 }
if let i = args.firstIndex(of: "--out") { args.removeSubrange(i...min(i + 1, args.count - 1)) }

func osa(_ source: String) -> (ok: Bool, text: String) {
    var err: NSDictionary?
    guard let script = NSAppleScript(source: source) else { return (false, "bad script") }
    let r = script.executeAndReturnError(&err)
    if let err = err {
        return (false, "\(err[NSAppleScript.errorNumber] ?? "?"): \(err[NSAppleScript.errorMessage] ?? "")")
    }
    return (true, r.stringValue ?? listText(r))
}
func listText(_ d: NSAppleEventDescriptor) -> String {
    guard d.numberOfItems > 0 else { return "" }
    return (1...d.numberOfItems).map { d.atIndex($0)?.stringValue ?? "" }.joined(separator: "\t")
}

func attr(_ e: AXUIElement, _ name: String) -> AnyObject? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, name as CFString, &v) == .success ? v : nil
}
func str(_ e: AXUIElement, _ name: String) -> String { (attr(e, name) as? String) ?? "" }
func children(_ e: AXUIElement) -> [AXUIElement] { (attr(e, kAXChildrenAttribute) as? [AXUIElement]) ?? [] }
func label(_ e: AXUIElement) -> String {
    [str(e, kAXDescriptionAttribute), str(e, kAXTitleAttribute), str(e, kAXIdentifierAttribute)]
        .filter { !$0.isEmpty }.joined(separator: " | ")
}

func musicApp(launch: Bool) -> AXUIElement? {
    if NSRunningApplication.runningApplications(withBundleIdentifier: musicID).isEmpty && launch {
        _ = osa("tell application \"Music\" to launch")
    }
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: musicID).first else { return nil }
    return AXUIElementCreateApplication(app.processIdentifier)
}

func dump(_ e: AXUIElement, _ depth: Int, _ maxDepth: Int) {
    let role = str(e, kAXRoleAttribute)
    emit(String(repeating: "  ", count: depth) + role + "  " + label(e))
    if depth < maxDepth { for c in children(e) { dump(c, depth + 1, maxDepth) } }
}

/// The lockup for the item a URL points at: a page header
/// (`…DetailHeaderLockup[id=playlist-detail-header-pl.2b57…`) for playlists, albums and
/// artists, or the highlighted row (`…AlbumTrackLockup[id=track-lockup-<album>-<song>`) for a
/// song link (`album/…/<album>?i=<song>`). Matching the id proves the page really navigated,
/// so a stale page or a shelf's Play button is never pressed.
func findLockup(_ root: AXUIElement, _ key: String) -> AXUIElement? {
    var queue = [root]
    var seen = 0
    while !queue.isEmpty && seen < 8000 {
        let e = queue.removeFirst()
        seen += 1
        let ident = str(e, kAXIdentifierAttribute) + " " + str(e, kAXTitleAttribute)
        if ident.contains("Lockup[id=") && ident.contains(key) { return e }
        queue.append(contentsOf: children(e))
    }
    return nil
}

/// A Play / Shuffle control inside the lockup (a button in headers, a checkbox in track rows).
func control(_ lockup: AXUIElement, _ name: String) -> AXUIElement? {
    var queue = children(lockup)
    while !queue.isEmpty {
        let e = queue.removeFirst()
        if ["AXButton", "AXCheckBox"].contains(str(e, kAXRoleAttribute))
            && [kAXIdentifierAttribute, kAXTitleAttribute, kAXDescriptionAttribute].contains(where: { str(e, $0).lowercased() == name }) {
            return e
        }
        queue.append(contentsOf: children(e))
    }
    return nil
}

/// What to look for on the page an Apple Music URL opens.
func lockupKey(_ url: URL) -> String {
    if let i = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.first(where: { $0.name == "i" })?.value {
        return "track-lockup-\(url.lastPathComponent)-\(i)"
    }
    return "detail-header-\(url.lastPathComponent)"
}

func playerState() -> String {
    osa("tell application \"Music\" to get player state as text").text
}

func nowPlaying() -> String {
    let r = osa("""
    tell application "Music"
      if player state is stopped then return "stopped"
      set t to current track
      return (player state as text) & tab & (name of t) & tab & (artist of t) & tab & (genre of t) & tab & (player position as text)
    end tell
    """)
    return r.ok ? r.text : "error\t" + r.text
}

/// A song row only shows its play control while the pointer is over it: move the pointer
/// there for a moment (no click), press the control, and put the pointer back.
func hoverControl(_ row: AXUIElement, _ name: String) -> AXUIElement? {
    var pos = CGPoint.zero, size = CGSize.zero
    guard let p = attr(row, kAXPositionAttribute), let z = attr(row, kAXSizeAttribute) else { return nil }
    AXValueGetValue(p as! AXValue, .cgPoint, &pos)
    AXValueGetValue(z as! AXValue, .cgSize, &size)
    guard size.width > 0 else { return nil }
    let back = CGEvent(source: nil)?.location ?? .zero
    let target = CGPoint(x: pos.x + size.width * 0.5, y: pos.y + size.height * 0.5)
    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: target, mouseButton: .left)?.post(tap: .cghidEventTap)
    var found: AXUIElement? = nil
    for _ in 0..<10 {
        Thread.sleep(forTimeInterval: 0.1)
        if let c = control(row, name) { found = c; break }
    }
    if let c = found { _ = AXUIElementPerformAction(c, kAXPressAction as CFString) }
    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: back, mouseButton: .left)?.post(tap: .cghidEventTap)
    return found
}

func trackKey() -> String {
    osa("tell application \"Music\" to get {player state as text, (persistent ID of current track) as text}").text
}

func openAndPlay(_ url: String, _ button: String, _ timeout: Double) -> Int32 {
    guard AXIsProcessTrusted() else { emit("error\tNoxMusic needs Accessibility"); return 3 }
    guard let u = URL(string: url) else { emit("error\tbad url"); return 2 }
    let key = lockupKey(u)
    let before = trackKey()
    let front = NSWorkspace.shared.frontmostApplication
    guard let musicURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: musicID) else {
        emit("error\tMusic.app missing"); return 2
    }
    // Music only navigates to a URL when it is activated; focus goes back afterwards.
    let cfg = NSWorkspace.OpenConfiguration()
    cfg.activates = true
    let sem = DispatchSemaphore(value: 0)
    NSWorkspace.shared.open([u], withApplicationAt: musicURL, configuration: cfg) { _, _ in sem.signal() }
    _ = sem.wait(timeout: .now() + 20)
    let deadline = Date().addingTimeInterval(timeout)
    var pressed = false
    var rowSince: Date? = nil
    defer {
        if let front = front, front.bundleIdentifier != musicID { front.activate() }
    }
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.4)
        if !pressed {
            guard let app = musicApp(launch: false) else { continue }
            for w in (attr(app, kAXWindowsAttribute) as? [AXUIElement]) ?? [] {
                guard let header = findLockup(w, key) else { continue }
                // Shuffle falls back to Play where there is none (artists, songs).
                guard let b = control(header, button) ?? control(header, "play") else {
                    if key.hasPrefix("track-lockup") {
                        rowSince = rowSince ?? Date()
                        if Date().timeIntervalSince(rowSince!) > 1, hoverControl(header, "play") != nil {
                            pressed = true
                            emit("pressed\thovered play on \(label(header).prefix(80))")
                            if let front = front, front.bundleIdentifier != musicID { front.activate() }
                            break
                        }
                    }
                    continue
                }
                if AXUIElementPerformAction(b, kAXPressAction as CFString) == .success {
                    pressed = true
                    emit("pressed\t\(label(b)) on \(label(header).prefix(80))")
                    if let front = front, front.bundleIdentifier != musicID { front.activate() }
                    break
                }
            }
            continue
        }
        let now = trackKey()
        if now.hasPrefix("playing") && now != before {
            emit(nowPlaying())
            return 0
        }
    }
    emit(pressed ? "error\tpressed Play but Music never started (\(nowPlaying()))"
                 : "error\tthe page never showed a Play button for \(key)")
    return 1
}

guard let cmd = args.first else { emit("usage: NoxMusic osa|open|dump|trust ..."); finish(2) }
switch cmd {
case "osa":
    guard args.count >= 2, let src = try? String(contentsOfFile: args[1], encoding: .utf8) else { emit("error\tno script"); finish(2) }
    let r = osa(src)
    emit(r.ok ? r.text : "error\t" + r.text)
    finish(r.ok ? 0 : 1)
case "open":
    guard args.count >= 2 else { emit("error\tno url"); finish(2) }
    let button = args.count >= 3 ? args[2].lowercased() : "play"
    let t = args.count >= 4 ? Double(args[3]) ?? 25 : 25
    finish(openAndPlay(args[1], button, t))
case "dump":
    guard let app = musicApp(launch: true) else { emit("error\tMusic not running"); finish(1) }
    dump(app, 0, args.count >= 2 ? Int(args[1]) ?? 12 : 12)
    finish(0)
case "trust":
    let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
    emit(AXIsProcessTrustedWithOptions(opts) ? "trusted" : "not trusted")
    finish(0)
default:
    emit("error\tunknown command \(cmd)")
    finish(2)
}
