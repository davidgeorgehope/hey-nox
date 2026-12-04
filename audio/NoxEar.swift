// nox-ear: always-on microphone for hey-nox's wake-word detector.
//
// macOS ties microphone permission to the binary that opens the mic, and to
// the process tree under it. So this small binary owns the permission: it
// captures the mic (mono PCM16, 24 kHz), pipes it to `python -m heynox.wake`
// (which spawns conversations), and restarts that child if it dies. Everything
// under it, including nox-audio, inherits the permission.
//
// usage: nox-ear <repo dir> [python]
import AVFoundation
import AudioToolbox
import Foundation

setvbuf(stdout, nil, _IONBF, 0)
let args = CommandLine.arguments
guard args.count >= 2 else { FileHandle.standardError.write(Data("usage: nox-ear <repo> [python]\n".utf8)); exit(2) }
let repo = args[1]
let python = args.count > 2 ? args[2] : repo + "/.venv/bin/python"
let home = NSHomeDirectory()
let logPath = home + "/Library/Logs/hey-nox-wake.log"

func log(_ s: String) {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = "\(f.string(from: Date())) ear: \(s)\n"
    if let h = FileHandle(forWritingAtPath: logPath) { h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close() }
    else { try? line.write(toFile: logPath, atomically: false, encoding: .utf8) }
}

// Ask for the microphone explicitly so the permission prompt appears right away.
let status = AVCaptureDevice.authorizationStatus(for: .audio)
log("microphone authorization status \(status.rawValue) (0 ask, 2 denied, 3 allowed)")
if status == .notDetermined {
    // Do not block on the prompt: the retry loop in startEngine() picks the answer up and reports the wait.
    AVCaptureDevice.requestAccess(for: .audio) { ok in log("microphone access prompt answered: \(ok)") }
}

var child: Process?
var childIn: FileHandle?
let childLock = NSLock()
var lastStart = Date.distantPast

func startChild() {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: python)
    p.arguments = ["-m", "heynox.wake"]
    p.currentDirectoryURL = URL(fileURLWithPath: repo)
    var env = ProcessInfo.processInfo.environment
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    p.environment = env
    let pipe = Pipe()
    p.standardInput = pipe
    if let out = FileHandle(forWritingAtPath: logPath) ?? { FileManager.default.createFile(atPath: logPath, contents: nil); return FileHandle(forWritingAtPath: logPath) }() {
        out.seekToEndOfFile(); p.standardOutput = out; p.standardError = out
    }
    p.terminationHandler = { proc in
        log("wake process exited status \(proc.terminationStatus); restarting in 3 s")
        childLock.lock(); childIn = nil; child = nil; childLock.unlock()
        DispatchQueue.global().asyncAfter(deadline: .now() + 3) { startChild() }
    }
    do {
        try p.run()
        childLock.lock(); child = p; childIn = pipe.fileHandleForWriting; lastStart = Date(); childLock.unlock()
        log("wake process started pid \(p.processIdentifier)")
    } catch {
        log("could not start wake process: \(error)")
        DispatchQueue.global().asyncAfter(deadline: .now() + 5) { startChild() }
    }
}
signal(SIGPIPE, SIG_IGN)

let rate = 24000.0
let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true)!
var engine = AVAudioEngine()

var micState = MicStateTracker()

/// Log and record (once per state change) why there is no capture; retry later instead of crashing.
func micUnavailable(_ state: String, _ detail: String) {
    if micState.changed(state) {
        log("MIC UNAVAILABLE (\(state)): \(detail); retrying every \(Int(micRetrySeconds)) s")
        recordVoiceError(state, detail)
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + micRetrySeconds) { startEngine() }
}

func recordVoiceError(_ reason: String, _ detail: String) {
    let path = ProcessInfo.processInfo.environment["HEYNOX_OUTCOMES"] ?? home + "/.local/state/hey-nox/outcomes.jsonl"
    let iso = ISO8601DateFormatter(); iso.timeZone = TimeZone.current
    let rec: [String: Any] = ["ts": iso.string(from: Date()), "kind": "voice_error", "request": NSNull(),
                              "reason": reason, "error": "nox-ear: \(reason): \(detail)"]
    guard let d = try? JSONSerialization.data(withJSONObject: rec), var line = String(data: d, encoding: .utf8) else { return }
    line += "\n"
    try? FileManager.default.createDirectory(atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
    if let h = FileHandle(forWritingAtPath: path) { h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close() }
    else { try? line.write(toFile: path, atomically: false, encoding: .utf8) }
}

func startEngine() {
    let auth = AVCaptureDevice.authorizationStatus(for: .audio)
    if auth == .notDetermined || auth == .denied || auth == .restricted {
        micUnavailable("microphone permission \(auth == .notDetermined ? "pending" : "denied")",
                       "allow nox-ear under System Settings > Privacy & Security > Microphone (authorization status \(auth.rawValue))")
        return
    }
    let devices = allInputDevices()
    guard let mic = MicPolicy.pick(devices, defaultID: defaultInputDeviceID()) else {
        let seen = devices.map { "\($0.name) [\($0.transport)]" }.joined(separator: ", ")
        micUnavailable("no usable microphone", "only virtual or no input devices (\(seen.isEmpty ? "none" : seen))")
        return
    }
    engine = AVAudioEngine()
    let input = engine.inputNode
    // Pin the engine to the real mic even when the system default input is a virtual device (Zoom, Teams).
    if let unit = input.audioUnit {
        var dev = mic.id
        let st = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &dev, UInt32(MemoryLayout<UInt32>.size))
        if st != 0 { log("could not select \(mic.name) (status \(st)); using system default input") }
    }
    let inFmt = input.outputFormat(forBus: 0)
    let hwFmt = input.inputFormat(forBus: 0)
    guard MicPolicy.formatsMatch(inRate: hwFmt.sampleRate, inChannels: Int(hwFmt.channelCount),
                                 outRate: inFmt.sampleRate, outChannels: Int(inFmt.channelCount)) else {
        micUnavailable("input format mismatch", "\(mic.name): input \(hwFmt.sampleRate) Hz x\(hwFmt.channelCount) vs tap \(inFmt.sampleRate) Hz x\(inFmt.channelCount)")
        return
    }
    let monoIn = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFmt.sampleRate, channels: 1, interleaved: false)!
    let conv = AVAudioConverter(from: monoIn, to: outFmt)!
    input.installTap(onBus: 0, bufferSize: AVAudioFrameCount(inFmt.sampleRate / 20), format: inFmt) { buf, _ in
        guard let src = buf.floatChannelData, let mono = AVAudioPCMBuffer(pcmFormat: monoIn, frameCapacity: buf.frameLength) else { return }
        mono.frameLength = buf.frameLength
        memcpy(mono.floatChannelData![0], src[0], Int(buf.frameLength) * 4)
        guard let ob = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: AVAudioFrameCount(Double(buf.frameLength) * rate / inFmt.sampleRate) + 64) else { return }
        var fed = false
        var err: NSError?
        conv.convert(to: ob, error: &err) { _, st in
            if fed { st.pointee = .noDataNow; return nil }
            fed = true; st.pointee = .haveData; return mono
        }
        guard ob.frameLength > 0 else { return }
        let data = Data(bytes: ob.int16ChannelData![0], count: Int(ob.frameLength) * 2)
        childLock.lock(); let h = childIn; childLock.unlock()
        try? h?.write(contentsOf: data)
    }
    NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { _ in
        log("audio configuration changed; restarting capture")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { engine.inputNode.removeTap(onBus: 0); engine.stop(); startEngine() }
    }
    do {
        engine.prepare(); try engine.start()
        _ = micState.changed("capturing")
        log("capturing \(inFmt.sampleRate) Hz x\(inFmt.channelCount) from \(mic.name) [\(mic.transport)]")
    } catch {
        log("engine start failed: \(error); retrying in \(Int(micRetrySeconds)) s")
        engine.stop()
        micUnavailable("engine start failed", "\(error)")
    }
}

signal(SIGTERM) { _ in child?.terminate(); exit(0) }
startChild()
startEngine()
RunLoop.main.run()
