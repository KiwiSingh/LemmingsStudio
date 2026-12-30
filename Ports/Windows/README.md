# LemmingsStudio for Windows (Python)

Python/PySide6 rewrite of the Windows port. The retired C# port is kept in `legacy-csharp/` for
reference and is not used by the build; it can be deleted.

**Status: this build has never been run on real Windows.** It was developed and tested on Linux.
`build.ps1`, the PyInstaller spec and the installer script have not been executed yet.

## Build

Run on Windows 10/11, from this folder:

```powershell
.\build.ps1 -InstallTools                    # full build; fetches Python 3.12 + Inno Setup if missing
.\build.ps1 -InstallTools -SkipTests -SkipSmokeTest   # fastest, no checks
.\build.ps1 -Runtime win-arm64 -SkipInstaller         # native ARM64: no VST3 hosting
```

`build.cmd` is a double-click wrapper. Other options: `-Clean`, `-SkipInstaller`, `-SkipFfmpeg`,
`-FfmpegSource <path>`, `-Python <path>`, `-Version <x.y.z>`.

Output:

| Path | Contents |
|---|---|
| `dist\<runtime>\LemmingsStudio\` | Runnable app (`LemmingsStudio.exe`, `LemmingsStudioCLI.exe`) |
| `dist\release\LemmingsStudio-<ver>-<runtime>-portable.zip` | Portable ZIP |
| `dist\release\LemmingsStudio-<ver>-<runtime>-Setup.exe` | Installer (needs Inno Setup 6) |
| `dist\release\LemmingsStudio-<ver>-<runtime>.sha256.txt` | Hashes |

Build on the architecture you target; there is no cross-compiling. Network access is needed for
pip, and for Python, Inno Setup and ffmpeg when they are downloaded. Without ffmpeg, MP3/AAC export
is unavailable.

## Validate on an Apple Silicon Mac

Windows for x86 will not boot on an M-series Mac, so use **Windows 11 ARM in a VM**. The recommended
`win-x64` build runs there under Microsoft's x64 emulation, and x64 VST3 plug-ins load in it.

1. **VM:** UTM (free) is the lightweight choice; Parallels or VMware Fusion also work. Give it
   4 cores, 8 GB RAM and 64 GB disk. Use Windows 11 ARM64, version 24H2 or later.
2. **Source:** copy this folder to a local path such as `C:\src\LemmingsStudio`. Don't build from a
   shared Mac folder.
3. **Build:** in PowerShell, run `.\build.cmd -InstallTools`.
4. **Headless check:** `dist\win-x64\LemmingsStudio\LemmingsStudioCLI.exe --self-test --pause`
5. **Launch** `LemmingsStudio.exe`. The first launch is slower while the DSP code compiles; it is
   cached afterwards.
6. **Audio:** in Settings > Audio, try a 1024 or 2048 buffer. VM audio plus emulation is much slower
   than real hardware, so judge crackle and latency on a real PC, not in the VM.

### Checklist

- [ ] Splash, main window, all 7 workspaces, theme switch
- [ ] Step Sequencer: load a kit, press Play, hear it; Print to Arrangement
- [ ] Arrangement: create, move, resize, split, copy/paste clips; undo/redo
- [ ] Piano Roll: add, drag and delete notes; Fit to Scale
- [ ] Import WAV and MIDI by drag and drop; warp follows tempo
- [ ] Mixer: fader, pan, mute/solo, send to return; add and automate a device
- [ ] Export WAV, FLAC, MP3; transients sit on the grid
- [ ] Save, close, reopen. Also open a project saved by the macOS build, and open this one on macOS
- [ ] Record audio (allow microphone access in Windows and the VM); MIDI overdub (USB passthrough)
- [ ] VST3: scan, load an instrument and an effect, open the editor, save and reload state
- [ ] PDC: see `Docs/PluginDelayCompensation.md` (click loop + look-ahead plug-in)
- [ ] Force-quit with unsaved work after 60 s: recovery is offered on relaunch
- [ ] AI chat with Ollama, or a Claude key; Splice login; stems after "Stem Backend Setup"
- [ ] Real Windows PC: latency, ASIO/WASAPI devices, heavy plug-ins

### If something fails

- **Crash at "JIT-compile" or first Play:** set `NUMBA_CPU_NAME=generic` and retry. Emulated CPU
  features are the first suspect. A JIT crash was seen in an earlier experiment under Wine and its
  cause was never established.
- **Windows SmartScreen warning:** expected; the build is unsigned.
- **`win-arm64` build:** faster in the VM, but has no VST3 hosting.
- **Reports:** Help > Create Diagnostics Bundle, plus logs in
  `%LOCALAPPDATA%\MagmaVance\LemmingsStudio\Logs`.

## Known gaps vs macOS

- Host Mode server for the visionOS client and the Carla-bridged sound-agent target: not ported.
- Plug-ins added to an individual audio clip are listed but not rendered; use track inserts.
- Splice preview opens in the browser in packaged builds (QtMultimedia isn't bundled).
- Voices: no in-panel vocal recording; training is a folder picker only.
- A second app instance warns but doesn't forward files to the first.
- Switching themes freezes the UI for seconds on large projects (about 4.6 s at 29 tracks).
- The native plug-in editor runs a second plug-in instance in a child process and streams its state
  back, so licence prompts may appear twice. Untested with real plug-ins.

## Intentional differences from macOS

- Exports exclude the metronome by default (macOS always includes it).
- Note timing is sample-accurate; clip and group FX keep their tails.
- Adds autosave/recovery, saved MIDI mappings and VST3 state in projects. Projects gain extra JSON
  keys that macOS should ignore.
