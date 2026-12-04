// nox-audio: full-duplex audio for Nox voice with macOS voice processing (AEC).
// stdout: mic audio, PCM16 mono 24 kHz, echo-cancelled against what we play.
// stdin:  frames of [1 byte kind][UInt32 LE length][payload]
//           'A' = PCM16 mono 24 kHz to play, 'F' = flush playback now (barge-in).
// stderr: one JSON event per line: ready, drained, error.
import AVFoundation
import Foundation

setvbuf(stdout, nil, _IONBF, 0)
let args = CommandLine.arguments
let useVP = !args.contains("--no-vp")
let rate = 24000.0

func emit(_ obj: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: obj), var s = String(data: d, encoding: .utf8) {
        s += "\n"
        FileHandle.standardError.write(s.data(using: .utf8)!)
    }
}

let playFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 1, interleaved: false)!
let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true)!
let stdoutFH = FileHandle.standardOutput
var engine = AVAudioEngine()
var player = AVAudioPlayerNode()

// Build and start the engine. Returns nil on success, or the error text.
func startEngine(voiceProcessing: Bool) -> String? {
    engine = AVAudioEngine()
    player = AVAudioPlayerNode()
    let input = engine.inputNode
    _ = engine.outputNode
    _ = engine.mainMixerNode
    if voiceProcessing {
        do {
            try input.setVoiceProcessingEnabled(true)
            if #available(macOS 14.0, *) {
                input.voiceProcessingOtherAudioDuckingConfiguration =
                    AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)
            }
        } catch {
            return "voice processing unavailable: \(error)"
        }
    }
    engine.attach(player)
    engine.connect(player, to: engine.mainMixerNode, format: playFmt)
    let inFmt = input.outputFormat(forBus: 0)
    guard inFmt.sampleRate > 0, inFmt.channelCount > 0 else { return "no input device" }
    let hwFmt = input.inputFormat(forBus: 0)
    guard MicPolicy.formatsMatch(inRate: hwFmt.sampleRate, inChannels: Int(hwFmt.channelCount),
                                 outRate: inFmt.sampleRate, outChannels: Int(inFmt.channelCount)) else {
        return "input format mismatch: input \(hwFmt.sampleRate) Hz x\(hwFmt.channelCount) vs tap \(inFmt.sampleRate) Hz x\(inFmt.channelCount)"
    }
    let monoIn = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFmt.sampleRate, channels: 1, interleaved: false)!
    guard let conv = AVAudioConverter(from: monoIn, to: outFmt) else { return "no converter from \(inFmt)" }
    input.installTap(onBus: 0, bufferSize: AVAudioFrameCount(inFmt.sampleRate / 20), format: inFmt) { buf, _ in
        // Channel 0 carries the (echo-cancelled, when VP is on) mic signal.
        guard let src = buf.floatChannelData,
              let mono = AVAudioPCMBuffer(pcmFormat: monoIn, frameCapacity: buf.frameLength) else { return }
        mono.frameLength = buf.frameLength
        memcpy(mono.floatChannelData![0], src[0], Int(buf.frameLength) * 4)
        let cap = AVAudioFrameCount(Double(buf.frameLength) * rate / inFmt.sampleRate) + 64
        guard let ob = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return }
        var fed = false
        var err: NSError?
        conv.convert(to: ob, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return mono
        }
        if ob.frameLength > 0 {
            stdoutFH.write(Data(bytes: ob.int16ChannelData![0], count: Int(ob.frameLength) * 2))
        }
    }
    do {
        engine.prepare()
        try engine.start()
        player.play()
    } catch {
        input.removeTap(onBus: 0)
        engine.stop()
        return "engine start failed (vp=\(voiceProcessing)): \(error)"
    }
    emit(["ev": "ready", "vp": voiceProcessing, "in_rate": inFmt.sampleRate, "in_ch": inFmt.channelCount])
    return nil
}

let lock = NSLock()
var pending = 0
var generation = 0

func schedule(_ data: Data) {
    let n = data.count / 2
    guard n > 0, let b = AVAudioPCMBuffer(pcmFormat: playFmt, frameCapacity: AVAudioFrameCount(n)) else { return }
    b.frameLength = AVAudioFrameCount(n)
    let dst = b.floatChannelData![0]
    data.withUnsafeBytes { raw in
        let s = raw.bindMemory(to: Int16.self)
        for i in 0..<n { dst[i] = Float(s[i]) / 32768.0 }
    }
    lock.lock(); pending += 1; let gen = generation; lock.unlock()
    player.scheduleBuffer(b, completionCallbackType: .dataPlayedBack) { _ in
        lock.lock()
        var drained = false
        if gen == generation { pending -= 1; drained = pending == 0 }
        lock.unlock()
        if drained { emit(["ev": "drained"]) }
    }
}

func flush() {
    lock.lock(); generation += 1; pending = 0; lock.unlock()
    player.stop()
    player.play()
    emit(["ev": "drained", "flushed": true])
}

if let err = startEngine(voiceProcessing: useVP) {
    emit(["ev": "error", "msg": err])
    if !useVP { exit(3) }
    // Echo cancellation failed (e.g. device combination); run plain so voice still works.
    if let err2 = startEngine(voiceProcessing: false) {
        emit(["ev": "error", "msg": err2]); exit(3)
    }
}

let stdinFH = FileHandle.standardInput
func readExact(_ n: Int) -> Data? {
    var out = Data()
    while out.count < n {
        let chunk = stdinFH.readData(ofLength: n - out.count)
        if chunk.isEmpty { return nil }
        out.append(chunk)
    }
    return out
}
Thread.detachNewThread {
    while true {
        guard let hdr = readExact(5) else { exit(0) }
        let kind = hdr[0]
        let len = Int(hdr[1]) | Int(hdr[2]) << 8 | Int(hdr[3]) << 16 | Int(hdr[4]) << 24
        let payload = len > 0 ? (readExact(len) ?? Data()) : Data()
        switch kind {
        case UInt8(ascii: "A"): schedule(payload)
        case UInt8(ascii: "F"): flush()
        default: break
        }
    }
}
signal(SIGTERM) { _ in exit(0) }
RunLoop.main.run()
