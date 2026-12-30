# Plug-in delay compensation (PDC)

Playback alignment for hosted plug-ins on Windows, macOS and visionOS. A plug-in that
reports latency (look-ahead limiters, linear-phase EQs, many mastering tools, some
synths) no longer pushes its track, its sends or its sidechains out of time.

## Contract (identical on all platforms)

* **Latency source:** hosted plug-ins report latency (VST3 `reported_latency_samples`
  on Windows, `AUAudioUnit.latency` on macOS, `AVAudioNode.latency` on visionOS).
  Stock LemmingsStudio devices report 0 (out of scope for this pass).
* **Track path latency** `L(track)` = instrument latency + insert latencies + any
  delay added to line a compressor's program up with a later-arriving sidechain key.
* **M** = worst path latency to master, including track → send → return paths.
* **Compensation:** each track output is delayed by `M − L(track)`, each send by
  `M − L(return) − L(track)`. Every path reaches master exactly M samples late.
* **Sidechains:** whichever of key/program arrives first is delayed inside the
  destination chain; sources are rendered before the tracks they key.
* **Bypass keeps latency:** bypassing a hosted plug-in swaps it for an equal delay, so
  toggling it never shifts the track.
* **Timeline:** sources keep rendering at the transport position. The metronome, device
  automation (evaluated for the audio that is actually reaching each device), the UI
  playhead and offline exports/bounces are shifted by M, so the mix lands on the grid.
* **Live playing** through a project with latent plug-ins is delayed by M (same as other
  DAWs without a low-latency monitoring mode, which is out of scope for this pass).
* Latencies are re-read every render block (Windows/macOS), so plug-ins that change
  latency at runtime are followed.

## Where it lives

| Platform | Files |
|---|---|
| Windows (Python) | `Ports/Windows/lemmingsstudio/audio/engine.py` (`compute_latencies`, `StereoDelay`), `audio/export.py` (pre-roll trim), `plugins/vst3.py` (`current_latency_samples`, shared FIFO), `dsp/kernels.py` (`k_delay_line`), tests in `Ports/Windows/tests/test_pdc.py` |
| macOS | `Sources/LemmingsStudio/Audio/DelayCompensation.swift` (protocol, delay line, ordering), `Audio/AudioEngine.swift` (`computeLatencies`, per-track/send/sidechain/bypass delays, metronome), `Audio/Export.swift` (pre-roll trim), `Plugins/AUHosting.swift` (`LatencyReporting`) |
| visionOS | `Ports/visionOS/LemmingsStudioVision/Audio/VisionDelayCompensation.swift`, `Audio/VisionAudioEngine.swift` (`updateDelayCompensation`, two-stage compensation nodes) |

### visionOS specifics
The visionOS engine is an `AVAudioEngine` node graph, so compensation uses dedicated
`AVAudioUnitDelay` nodes (wet 100 %, no feedback, filter at Nyquist, bypassed at 0):
stage 1 aligns everything entering the fan-out (live/sequencer voice, hosted AUv3
instrument, each track's insert chain); stage 2 aligns master (shared FX + a hosted
AUv3 effect) with Return A/B. It is re-solved when the project graph is scheduled and
when an AUv3 is hosted/removed. visionOS export renders without hosted plug-ins, so it
has no latency to compensate. The Mac-companion plug-in session still carries a
placeholder `latencySamples` (no live audio return yet).

## Known limitations
* macOS schedules MIDI per render block (pre-existing); with PDC active, clicks and
  block-quantized notes can differ by up to one buffer. Windows is sample-accurate.
* The Windows VST3 invariant (node output delayed by exactly its reported latency) is
  enforced by the wrapper's FIFO and covered by tests with a simulated plug-in; verify
  with a real high-latency plug-in (below).
* No UI/readouts, recording latency compensation or stock-device latency yet.

## Verify
Put an impulse/click loop on two tracks, add a look-ahead plug-in (e.g. a limiter with
~5 ms look-ahead, or a linear-phase EQ) to one, export, and check the transients still
coincide and sit on the grid. Toggle the plug-in's bypass during playback: nothing
should shift.

Build commands (no Xcode GUI needed; Xcode must be installed for the visionOS SDK):

```bash
# macOS (repo root)
swift build -c release            # or ./build.sh

# visionOS (Ports/visionOS)
brew install xcodegen             # once
xcodegen generate
xcodebuild -project LemmingsStudioVision.xcodeproj -scheme LemmingsStudioVision \
  -configuration Debug -destination 'generic/platform=visionOS Simulator' \
  -skipPackagePluginValidation -skipMacroValidation CODE_SIGNING_ALLOWED=NO build
# or ./build-visionos.sh simulator
```
