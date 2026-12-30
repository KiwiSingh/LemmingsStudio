import Foundation

// MARK: - Plug-in delay compensation (PDC)
//
// Shared design across the macOS, Windows and visionOS engines:
//
// * Every node that delays its output (hosted AU/AUv3/VST3 plug-ins) reports the
//   delay through `LatencyReporting`. Stock LemmingsStudio DSP reports nothing (0).
// * A track's path latency L(track) = instrument latency + insert latencies
//   (+ any delay inserted to line a compressor's program up with a later-arriving
//   sidechain key).
// * M = the worst path to master, including track → send → return paths.
// * Sources keep rendering at the transport position. Each track output is delayed
//   by M − L(track), each send by M − L(return) − L(track), so every path reaches
//   master exactly M samples late. The metronome, device automation, the UI
//   playhead and offline renders are shifted by M to match, so the mix lines up
//   with the timeline.

/// Adopted by nodes whose output lags their input (hosted plug-ins).
public protocol LatencyReporting: AnyObject {
    /// Current output latency in samples (plug-ins may change it at runtime).
    var latencySamples: Int { get }
}

/// Reported latency of an instrument/effect node; 0 for anything that doesn't report.
@inline(__always) func pdcLatency(of node: AnyObject?) -> Int {
    guard let reporting = node as? LatencyReporting else { return 0 }
    return max(0, reporting.latencySamples)
}

/// Variable-length stereo compensation delay. Capacity grows on demand (rare: only
/// when a larger plug-in latency first appears), so steady-state rendering never
/// allocates.
public final class StereoCompensationDelay {
    private var bufL: UnsafeMutablePointer<Float>
    private var bufR: UnsafeMutablePointer<Float>
    private var capacity: Int
    private var writeIndex = 0
    private let blockCapacity: Int
    public private(set) var delay = 0

    public init(blockCapacity: Int = 4096) {
        self.blockCapacity = blockCapacity
        capacity = blockCapacity * 2
        bufL = UnsafeMutablePointer<Float>.allocate(capacity: capacity)
        bufR = UnsafeMutablePointer<Float>.allocate(capacity: capacity)
        bufL.initialize(repeating: 0, count: capacity)
        bufR.initialize(repeating: 0, count: capacity)
    }

    deinit {
        bufL.deallocate()
        bufR.deallocate()
    }

    private func grow(toAtLeast needed: Int) {
        var cap = capacity
        while cap < needed { cap *= 2 }
        bufL.deallocate()
        bufR.deallocate()
        bufL = UnsafeMutablePointer<Float>.allocate(capacity: cap)
        bufR = UnsafeMutablePointer<Float>.allocate(capacity: cap)
        bufL.initialize(repeating: 0, count: cap)
        bufR.initialize(repeating: 0, count: cap)
        capacity = cap
        writeIndex = 0
    }

    /// Delay `frames` samples of input by `delay` samples into the output.
    /// Input and output may be the same buffers (in-place).
    public func process(inL: UnsafePointer<Float>, inR: UnsafePointer<Float>,
                        outL: UnsafeMutablePointer<Float>, outR: UnsafeMutablePointer<Float>,
                        frames n: Int, delay requested: Int) {
        let d = max(0, requested)
        if d == 0 && delay == 0 {
            if UnsafePointer(outL) != inL {
                outL.update(from: inL, count: n)
                outR.update(from: inR, count: n)
            }
            return
        }
        if d + max(n, blockCapacity) + 1 > capacity { grow(toAtLeast: d + max(n, blockCapacity) + 1) }
        delay = d
        let cap = capacity
        var w = writeIndex
        for i in 0..<n {
            bufL[w] = inL[i]
            bufR[w] = inR[i]
            let r = (w - d + cap) % cap
            outL[i] = bufL[r]
            outR[i] = bufR[r]
            w = (w + 1) % cap
        }
        writeIndex = w
    }
}

/// Lazily created compensation delays keyed by UUID (no per-block allocation once created).
final class CompensationDelayBank {
    private var delays: [UUID: StereoCompensationDelay] = [:]
    private let blockCapacity: Int

    init(blockCapacity: Int) { self.blockCapacity = blockCapacity }

    func line(_ key: UUID) -> StereoCompensationDelay {
        if let existing = delays[key] { return existing }
        let created = StereoCompensationDelay(blockCapacity: blockCapacity)
        delays[key] = created
        return created
    }

    func has(_ key: UUID) -> Bool { delays[key] != nil }
}

/// Orders tracks so sidechain sources come before the tracks keyed by them
/// (so a key signal is always from the same render cycle). Cycles fall back to
/// project order.
func sidechainSourcesFirst(_ tracks: [Track]) -> [Track] {
    var byID: [UUID: Track] = [:]
    for t in tracks { byID[t.id] = t }
    var ordered: [Track] = []
    var done = Set<UUID>()
    var visiting = Set<UUID>()
    func visit(_ t: Track) {
        if done.contains(t.id) || visiting.contains(t.id) { return }
        visiting.insert(t.id)
        for d in t.devices where d.sidechainEnabled {
            if let sid = d.sidechainInputTrackID, let src = byID[sid] { visit(src) }
        }
        visiting.remove(t.id)
        done.insert(t.id)
        ordered.append(t)
    }
    for t in tracks { visit(t) }
    return ordered
}
