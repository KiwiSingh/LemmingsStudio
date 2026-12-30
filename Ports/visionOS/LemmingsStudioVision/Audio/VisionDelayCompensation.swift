import AVFoundation

// MARK: - Plug-in delay compensation (visionOS node graph)
//
// Same contract as the macOS/Windows engines (see Sources/LemmingsStudio/Audio/
// DelayCompensation.swift): every path to the output is delayed to the worst path
// latency so hosted AUv3 plug-ins never push tracks, sends or returns out of time.
//
// The visionOS engine is an AVAudioEngine node graph, so latency is read from each
// node's `AVAudioNode.latency` and compensated with dedicated delay nodes in two
// stages:
//   Stage 1 — everything feeding the fan-out (live/sequencer voice, hosted
//             instrument, each project track's insert chain) is aligned.
//   Stage 2 — the branches after the fan-out (master chain incl. a hosted effect,
//             Return A, Return B) are aligned.
// Total added latency = stage 1 worst + stage 2 worst; with only Apple's stock
// units (zero latency) every compensation node stays bypassed.

/// A pure delay used only for compensation: wet 100 %, no feedback, filter opened to
/// Nyquist, and bypassed whenever no delay is needed.
final class VisionPDCDelayNode {
    let node = AVAudioUnitDelay()
    private(set) var samples = 0

    init() {
        node.wetDryMix = 100
        node.feedback = 0
        node.delayTime = 0
        node.bypass = true
    }

    func set(samples requested: Int, sampleRate: Double) {
        let sr = sampleRate > 0 ? sampleRate : 48_000
        let clamped = max(0, min(requested, Int(sr * 1.9)))  // AUDelay tops out at 2 s
        samples = clamped
        node.lowPassCutoff = Float(sr / 2)
        node.delayTime = TimeInterval(clamped) / sr
        node.bypass = clamped == 0
    }
}

enum VisionPDC {
    /// Summed processing latency of `nodes`, in samples.
    static func latencySamples(_ nodes: [AVAudioNode?], sampleRate: Double) -> Int {
        let seconds = nodes.compactMap { $0 }.reduce(0.0) { $0 + max(0, $1.latency) }
        guard seconds.isFinite else { return 0 }
        return Int((seconds * sampleRate).rounded())
    }
}
