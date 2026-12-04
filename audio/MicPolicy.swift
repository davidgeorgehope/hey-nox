// Pure microphone-selection policy shared by nox-ear and nox-audio (no CoreAudio calls, so it is unit-testable).
import Foundation

struct MicDevice: Equatable {
    var id: UInt32
    var name: String
    var transport: String   // four-char CoreAudio transport code, e.g. "usb ", "bltn", "virt", "grup"
    var inputChannels: Int
}

enum MicPolicy {
    static let virtualTransports: Set<String> = ["virt", "grup", "airp"]
    static let virtualNames = ["zoom", "teams", "multi-output", "aggregate", "blackhole", "loopback", "soundflower", "background music", "ndi", "obs", "vb-cable"]

    static func isVirtual(_ d: MicDevice) -> Bool {
        if virtualTransports.contains(d.transport) { return true }
        let n = d.name.lowercased()
        return virtualNames.contains { n.contains($0) }
    }

    static func isUsable(_ d: MicDevice) -> Bool { d.inputChannels > 0 && !isVirtual(d) }

    /// The default input when it is a real microphone, else the first real one, else nil.
    static func pick(_ devices: [MicDevice], defaultID: UInt32?) -> MicDevice? {
        let real = devices.filter(isUsable)
        if let d = defaultID, let hit = real.first(where: { $0.id == d }) { return hit }
        return real.first
    }

    static func formatsMatch(inRate: Double, inChannels: Int, outRate: Double, outChannels: Int) -> Bool {
        inRate > 0 && outRate > 0 && inChannels > 0 && outChannels > 0 && inRate == outRate && inChannels == outChannels
    }
}

/// Remembers the last mic state so a condition is logged and reported once per change, not every retry.
struct MicStateTracker {
    private(set) var last: String?
    /// True when `state` differs from the previous one.
    mutating func changed(_ state: String) -> Bool {
        if state == last { return false }
        last = state
        return true
    }
}

let micRetrySeconds = 30.0
