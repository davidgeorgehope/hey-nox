// CoreAudio device enumeration for nox-ear: feeds MicPolicy.
import CoreAudio
import Foundation

private func fourCC(_ v: UInt32) -> String {
    let b = [UInt8((v >> 24) & 255), UInt8((v >> 16) & 255), UInt8((v >> 8) & 255), UInt8(v & 255)]
    return String(bytes: b, encoding: .ascii) ?? "?"
}

private func addr(_ sel: AudioObjectPropertySelector, _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

func allInputDevices() -> [MicDevice] {
    var a = addr(kAudioHardwarePropertyDevices)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size) == 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size, &ids) == 0 else { return [] }
    var out: [MicDevice] = []
    for id in ids {
        var s = addr(kAudioDevicePropertyStreamConfiguration, kAudioObjectPropertyScopeInput)
        var sz: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &s, 0, nil, &sz) == 0, sz > 0 else { continue }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(sz), alignment: 16)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &s, 0, nil, &sz, raw) == 0 else { continue }
        let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        let ch = list.reduce(0) { $0 + Int($1.mNumberChannels) }
        guard ch > 0 else { continue }
        var nameRef: Unmanaged<CFString>?
        var ns = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        var na = addr(kAudioObjectPropertyName)
        let name: String = AudioObjectGetPropertyData(id, &na, 0, nil, &ns, &nameRef) == 0 ? (nameRef?.takeRetainedValue() as String? ?? "?") : "?"
        var tr: UInt32 = 0
        var ts = UInt32(4)
        var ta = addr(kAudioDevicePropertyTransportType)
        _ = AudioObjectGetPropertyData(id, &ta, 0, nil, &ts, &tr)
        out.append(MicDevice(id: id, name: name, transport: fourCC(tr), inputChannels: ch))
    }
    return out
}

func defaultInputDeviceID() -> UInt32? {
    var a = addr(kAudioHardwarePropertyDefaultInputDevice)
    var id: AudioObjectID = 0
    var sz = UInt32(4)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &sz, &id) == 0, id != 0 else { return nil }
    return id
}
