// Run by tests/test_micpolicy.py: swiftc audio/MicPolicy.swift tests/swift/micpolicy_tests.swift
import Foundation

var failed = 0
func check(_ c: Bool, _ m: String) { if !c { print("FAIL: \(m)"); failed += 1 } }
let usb = MicDevice(id: 5, name: "IT-CEO USB Device", transport: "usb ", inputChannels: 1)
let builtin = MicDevice(id: 6, name: "MacBook Microphone", transport: "bltn", inputChannels: 1)
let zoom = MicDevice(id: 7, name: "ZoomAudioDevice", transport: "virt", inputChannels: 2)
let teams = MicDevice(id: 8, name: "Microsoft Teams Audio", transport: "virt", inputChannels: 1)
let agg = MicDevice(id: 9, name: "Aggregate Device", transport: "grup", inputChannels: 2)
let namedVirtual = MicDevice(id: 10, name: "BlackHole 2ch", transport: "usb ", inputChannels: 2)
let outputOnly = MicDevice(id: 11, name: "TV MONITOR", transport: "hdmi", inputChannels: 0)

check(MicPolicy.isVirtual(zoom) && MicPolicy.isVirtual(teams) && MicPolicy.isVirtual(agg) && MicPolicy.isVirtual(namedVirtual), "virtual detection")
check(!MicPolicy.isVirtual(usb) && !MicPolicy.isVirtual(builtin), "real devices are not virtual")
check(!MicPolicy.isUsable(outputOnly), "output-only is unusable")
check(MicPolicy.pick([zoom, teams], defaultID: 7) == nil, "only virtual -> nil")
check(MicPolicy.pick([], defaultID: nil) == nil, "empty -> nil")
check(MicPolicy.pick([zoom, usb], defaultID: 7) == usb, "skip virtual default for real mic")
check(MicPolicy.pick([usb, builtin], defaultID: 6) == builtin, "prefer real default")
check(MicPolicy.pick([usb, builtin], defaultID: nil) == usb, "first real without default")
check(MicPolicy.formatsMatch(inRate: 48000, inChannels: 2, outRate: 48000, outChannels: 2), "match")
check(!MicPolicy.formatsMatch(inRate: 48000, inChannels: 2, outRate: 44100, outChannels: 2), "rate mismatch")
check(!MicPolicy.formatsMatch(inRate: 48000, inChannels: 1, outRate: 48000, outChannels: 2), "channel mismatch")
check(!MicPolicy.formatsMatch(inRate: 0, inChannels: 0, outRate: 0, outChannels: 0), "zero formats")
var t = MicStateTracker()
check(t.changed("no usable microphone"), "first state is a change")
check(!t.changed("no usable microphone"), "repeat is not a change")
check(t.changed("capturing"), "new state is a change")
check(t.changed("no usable microphone"), "back again is a change")
if failed == 0 { print("ok") }
exit(failed == 0 ? 0 : 1)
