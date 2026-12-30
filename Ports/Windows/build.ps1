<#
.SYNOPSIS
    Builds LemmingsStudio for Windows (Python/PySide6) into a portable folder, a ZIP and an Inno Setup installer.

.DESCRIPTION
    Steps:
      1. Locate (or with -InstallTools, download) a Python 3.12 interpreter matching -Runtime.
      2. Create an isolated build venv and install pinned dependencies.
      3. Run the test-suite (headless Qt).
      4. Fetch/bundle ffmpeg (MP3/AAC export, exotic import formats).
      5. Freeze with PyInstaller (LemmingsStudio.exe + LemmingsStudioCLI.exe).
      6. Smoke-test the frozen app (LemmingsStudioCLI.exe --self-test).
      7. Write windows-build-manifest.json, a portable ZIP, the installer and SHA-256 hashes.

    Build on the architecture you target: win-x64 needs x64 Python (works on Windows-on-ARM through
    emulation too), win-arm64 needs native ARM64 Python.

.EXAMPLE
    .\build.ps1                                  # x64 build, installer included
.EXAMPLE
    .\build.ps1 -InstallTools                    # also downloads Python 3.12 + Inno Setup if missing
.EXAMPLE
    .\build.ps1 -Runtime win-arm64 -SkipInstaller
#>
[CmdletBinding()]
param(
    [ValidateSet("win-x64", "win-arm64")]
    [string]$Runtime = "win-x64",
    [string]$Version = "2.0.0",
    [string]$Python = "",
    [switch]$InstallTools,
    [switch]$Clean,
    [switch]$SkipTests,
    [switch]$SkipSmokeTest,
    [switch]$SkipInstaller,
    [switch]$SkipFfmpeg,
    [string]$FfmpegSource = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # makes Invoke-WebRequest fast on PS 5.1
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$PythonFullVersion = "3.12.10"   # last 3.12 release with official Windows installers (x64 + ARM64)
$ExpectedMachine = if ($Runtime -eq "win-arm64") { "ARM64" } else { "AMD64" }
$ToolsDir = Join-Path $Root "build\tools"
$VenvDir = Join-Path $Root "build\.venv-$Runtime"
$WorkDir = Join-Path $Root "build\work-$Runtime"
$DistRoot = Join-Path $Root "dist\$Runtime"
$AppDir = Join-Path $DistRoot "LemmingsStudio"
$OutDir = Join-Path $Root "dist\release"
$started = Get-Date

function Step([string]$Text) { Write-Host ""; Write-Host "==> $Text" -ForegroundColor Cyan }
function Warn([string]$Text) { Write-Host "WARNING: $Text" -ForegroundColor Yellow }
function Fail([string]$Text) { Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

function Invoke-Checked([string]$Exe, [string[]]$ArgList, [string]$What) {
    & $Exe @ArgList
    if ($LASTEXITCODE -ne 0) { Fail "$What failed (exit $LASTEXITCODE)." }
}

function Invoke-Probe([scriptblock]$Block) {
    # PS 5.1 turns redirected native stderr into terminating errors under EAP=Stop; probes must never abort.
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { return (& $Block) } catch { return $null } finally { $ErrorActionPreference = $old }
}

function Get-PythonInfo([string]$Exe) {
    try {
        $out = Invoke-Probe { & $Exe -c "import platform,sys; print(platform.machine().upper()); print('%d.%d' % sys.version_info[:2])" 2>$null }
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $lines = @($out)
        return @{ Machine = $lines[0].Trim(); Version = $lines[1].Trim(); Exe = $Exe }
    } catch { return $null }
}

function Find-Python {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($Python) { $candidates.Add($Python) }
    $candidates.Add((Join-Path $ToolsDir "python-$Runtime\python.exe"))
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        foreach ($line in @(Invoke-Probe { & py.exe -0p 2>$null })) {
            if ($line -match '(\S+\\python\.exe)\s*$') { $candidates.Add($Matches[1]) }
        }
    }
    foreach ($base in @($env:LOCALAPPDATA, $env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $base) { continue }
        foreach ($dir in @("Programs\Python\Python312", "Python312", "Programs\Python\Python312-arm64", "Python312-arm64")) {
            $candidates.Add((Join-Path $base "$dir\python.exe"))
        }
    }
    $onPath = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($onPath) { $candidates.Add($onPath.Source) }
    foreach ($c in $candidates) {
        if (-not (Test-Path $c)) { continue }
        if ($c -like "*WindowsApps*") { continue }   # Microsoft Store stub
        $info = Get-PythonInfo $c
        if ($info -and $info.Version -eq "3.12" -and $info.Machine -eq $ExpectedMachine) { return $info }
    }
    return $null
}

function Install-Python {
    $arch = if ($Runtime -eq "win-arm64") { "arm64" } else { "amd64" }
    $url = "https://www.python.org/ftp/python/$PythonFullVersion/python-$PythonFullVersion-$arch.exe"
    $target = Join-Path $ToolsDir "python-$Runtime"
    $installer = Join-Path $ToolsDir "python-$PythonFullVersion-$arch.exe"
    New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
    Step "Downloading Python $PythonFullVersion ($arch)"
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    Step "Installing Python privately into $target (PATH untouched)"
    $p = Start-Process -FilePath $installer -Wait -PassThru -ArgumentList @(
        "/quiet", "InstallAllUsers=0", "TargetDir=`"$target`"", "PrependPath=0", "Include_launcher=0",
        "Include_test=0", "Include_doc=0", "Shortcuts=0", "AssociateFiles=0")
    if ($p.ExitCode -ne 0) { Fail "Python installer exited with $($p.ExitCode)." }
}

function Find-ISCC {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($base in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, (Join-Path $env:LOCALAPPDATA "Programs"))) {
        if (-not $base) { continue }
        $hit = Get-ChildItem -Path $base -Filter ISCC.exe -Recurse -Depth 2 -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    foreach ($key in @("HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
                       "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
                       "HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1")) {
        $loc = (Get-ItemProperty -Path $key -ErrorAction SilentlyContinue).InstallLocation
        if ($loc -and (Test-Path (Join-Path $loc "ISCC.exe"))) { return (Join-Path $loc "ISCC.exe") }
    }
    return $null
}

function Install-InnoSetup {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        Step "Installing Inno Setup via winget"
        & winget.exe install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements | Out-Host
        return
    }
    $installer = Join-Path $ToolsDir "innosetup.exe"
    New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
    Step "Downloading Inno Setup"
    Invoke-WebRequest -Uri "https://jrsoftware.org/download.php/is.exe" -OutFile $installer -UseBasicParsing
    $p = Start-Process -FilePath $installer -Wait -PassThru -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER")
    if ($p.ExitCode -ne 0) { Warn "Inno Setup installer exited with $($p.ExitCode)." }
}

function Get-Ffmpeg {
    if ($SkipFfmpeg) { return $null }
    $cands = @($FfmpegSource, $env:LEMMINGS_FFMPEG_SRC, (Join-Path $ToolsDir "ffmpeg-$Runtime\ffmpeg.exe"))
    foreach ($c in $cands) { if ($c -and (Test-Path $c)) { return (Resolve-Path $c).Path } }
    $zipName = if ($Runtime -eq "win-arm64") { "ffmpeg-master-latest-winarm64-gpl.zip" } else { "ffmpeg-master-latest-win64-gpl.zip" }
    $url = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/$zipName"
    $dest = Join-Path $ToolsDir "ffmpeg-$Runtime"
    $zip = Join-Path $ToolsDir $zipName
    try {
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        Step "Downloading ffmpeg ($zipName)"
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        $extract = Join-Path $ToolsDir "ffmpeg-extract-$Runtime"
        if (Test-Path $extract) { Remove-Item -Recurse -Force $extract }
        Expand-Archive -Path $zip -DestinationPath $extract -Force
        $exe = Get-ChildItem -Path $extract -Filter ffmpeg.exe -Recurse | Select-Object -First 1
        if (-not $exe) { throw "ffmpeg.exe not found in archive" }
        Copy-Item $exe.FullName (Join-Path $dest "ffmpeg.exe") -Force
        return (Join-Path $dest "ffmpeg.exe")
    } catch {
        $sys = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
        if ($sys) { Warn "ffmpeg download failed ($_); bundling the ffmpeg on PATH."; return $sys.Source }
        Warn "ffmpeg unavailable ($_). MP3/AAC export will ask users to install ffmpeg. Use -FfmpegSource to bundle one."
        return $null
    }
}

# ---------------------------------------------------------------- 0. sanity
if ($env:OS -ne "Windows_NT") { Fail "build.ps1 must run on Windows." }
$hostArch = $env:PROCESSOR_ARCHITECTURE
if ($env:PROCESSOR_ARCHITEW6432) { $hostArch = $env:PROCESSOR_ARCHITEW6432 }
Write-Host "LemmingsStudio $Version - target $Runtime - host $hostArch - PowerShell $($PSVersionTable.PSVersion)"
if ($Runtime -eq "win-arm64" -and $hostArch -ne "ARM64") { Fail "win-arm64 builds need an ARM64 Windows machine (native ARM64 Python)." }
if ($Clean) {
    Step "Cleaning previous build outputs"
    foreach ($p in @($VenvDir, $WorkDir, $DistRoot)) { if (Test-Path $p) { Remove-Item -Recurse -Force $p } }
}

# ---------------------------------------------------------------- 1. python
Step "Locating Python 3.12 ($ExpectedMachine)"
$pyInfo = Find-Python
if (-not $pyInfo) {
    if ($InstallTools) { Install-Python; $pyInfo = Find-Python }
    if (-not $pyInfo) {
        Fail ("Python 3.12 ($ExpectedMachine) not found. Re-run with -InstallTools, or install it from " +
              "https://www.python.org/downloads/release/python-31210/ and pass -Python <path\python.exe>.")
    }
}
Write-Host "Using $($pyInfo.Exe) ($($pyInfo.Machine), $($pyInfo.Version))"

# ---------------------------------------------------------------- 2. venv + deps
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    Step "Creating build venv $VenvDir"
    Invoke-Checked $pyInfo.Exe @("-m", "venv", $VenvDir) "venv creation"
}
$VPy = Join-Path $VenvDir "Scripts\python.exe"
Step "Installing dependencies"
Invoke-Checked $VPy @("-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade", "pip", "wheel") "pip upgrade"
Invoke-Checked $VPy @("-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", (Join-Path $Root "requirements-dev.txt")) "dependency install"
$null = Invoke-Probe { & $VPy -c "import pedalboard" 2>$null }
$hasVst3 = ($LASTEXITCODE -eq 0)
if (-not $hasVst3) { Warn "pedalboard (VST3 hosting) is not available for $Runtime; the build runs without third-party plug-ins." }

# ---------------------------------------------------------------- 3. tests
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONPATH = $Root
$env:LEMMINGS_APPDATA_DIR = Join-Path $WorkDir "appdata"
if (-not $SkipTests) {
    Step "Running test-suite"
    Invoke-Checked $VPy @("-m", "pytest", "-q", "-p", "no:cacheprovider", (Join-Path $Root "tests")) "Test-suite"
}
Remove-Item Env:\QT_QPA_PLATFORM -ErrorAction SilentlyContinue

# ---------------------------------------------------------------- 4. ffmpeg
$ffmpeg = Get-Ffmpeg
if ($ffmpeg) { $env:LEMMINGS_BUNDLE_FFMPEG = $ffmpeg; Write-Host "Bundling ffmpeg: $ffmpeg" } else { Remove-Item Env:\LEMMINGS_BUNDLE_FFMPEG -ErrorAction SilentlyContinue }

# ---------------------------------------------------------------- 5. freeze
Step "Writing version resource"
$vparts = ($Version.Split(".") + @("0", "0", "0", "0"))[0..3] -join ", "
$vdots = ($Version.Split(".") + @("0", "0", "0", "0"))[0..3] -join "."
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($vparts), prodvers=($vparts), mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'MagmaVance LLC'), StringStruct('FileDescription', 'LemmingsStudio'),
      StringStruct('FileVersion', '$vdots'), StringStruct('InternalName', 'LemmingsStudio'),
      StringStruct('LegalCopyright', '(c) MagmaVance LLC'), StringStruct('OriginalFilename', 'LemmingsStudio.exe'),
      StringStruct('ProductName', 'LemmingsStudio'), StringStruct('ProductVersion', '$vdots')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
"@ | Set-Content -Encoding UTF8 (Join-Path $Root "build\version_info.txt")

Step "Freezing with PyInstaller"
if (Test-Path $AppDir) { Remove-Item -Recurse -Force $AppDir }
Invoke-Checked $VPy @("-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
                      "--distpath", $DistRoot, "--workpath", $WorkDir, (Join-Path $Root "build\LemmingsStudio.spec")) "PyInstaller"
if (-not (Test-Path (Join-Path $AppDir "LemmingsStudio.exe"))) { Fail "PyInstaller did not produce LemmingsStudio.exe" }

$gitRev = ""
$gitRev = Invoke-Probe { & git -C $Root rev-parse --short HEAD 2>$null }
if (-not $gitRev) { $gitRev = "" }
$manifest = [ordered]@{
    app = "LemmingsStudio"; version = $Version; runtime = $Runtime; implementation = "python"
    python = $pyInfo.Version; builtAt = (Get-Date).ToUniversalTime().ToString("o"); builtOn = $hostArch
    vst3Hosting = $hasVst3; ffmpegBundled = [bool]$ffmpeg; gitRevision = $gitRev
}
$manifest | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $AppDir "windows-build-manifest.json")

# ---------------------------------------------------------------- 6. smoke test
if (-not $SkipSmokeTest) {
    Step "Smoke-testing the frozen app (LemmingsStudioCLI.exe --self-test)"
    $report = Join-Path $WorkDir "selftest.json"
    $env:LEMMINGS_APPDATA_DIR = Join-Path $WorkDir "appdata-frozen"
    & (Join-Path $AppDir "LemmingsStudioCLI.exe") --self-test --json $report
    $code = $LASTEXITCODE
    Remove-Item Env:\LEMMINGS_APPDATA_DIR -ErrorAction SilentlyContinue
    if ($code -ne 0) { Fail "Frozen self-test failed (exit $code). See $report" }
    Write-Host "Self-test passed - report: $report" -ForegroundColor Green
}
Remove-Item Env:\LEMMINGS_APPDATA_DIR -ErrorAction SilentlyContinue

# ---------------------------------------------------------------- 7. packaging
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$zipPath = Join-Path $OutDir "LemmingsStudio-$Version-$Runtime-portable.zip"
Step "Creating portable ZIP"
if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
Compress-Archive -Path $AppDir -DestinationPath $zipPath -CompressionLevel Optimal

$artifacts = @($zipPath)
if (-not $SkipInstaller) {
    Step "Building installer (Inno Setup)"
    $iscc = Find-ISCC
    if (-not $iscc -and $InstallTools) { Install-InnoSetup; $iscc = Find-ISCC }
    if (-not $iscc) {
        Warn "Inno Setup 6 (ISCC.exe) not found - skipping installer. Install it (winget install JRSoftware.InnoSetup) or re-run with -InstallTools."
    } else {
        Invoke-Checked $iscc @("/Q", "/DAppVersion=$Version", "/DRuntime=$Runtime", "/DSourceDir=$AppDir", "/DOutputDir=$OutDir",
                               (Join-Path $Root "build\installer.iss")) "Inno Setup"
        $artifacts += (Join-Path $OutDir "LemmingsStudio-$Version-$Runtime-Setup.exe")
    }
}

Step "Hashing artifacts"
$hashFile = Join-Path $OutDir "LemmingsStudio-$Version-$Runtime.sha256.txt"
$lines = foreach ($a in $artifacts) {
    if (Test-Path $a) { "{0}  {1}" -f (Get-FileHash -Algorithm SHA256 -LiteralPath $a).Hash.ToLowerInvariant(), (Split-Path $a -Leaf) }
}
$lines | Set-Content -Encoding ASCII $hashFile

$elapsed = [int]((Get-Date) - $started).TotalSeconds
Write-Host ""
Write-Host "Build complete in ${elapsed}s" -ForegroundColor Green
Write-Host "  App folder : $AppDir"
foreach ($a in $artifacts) { if (Test-Path $a) { Write-Host "  Artifact   : $a" } }
Write-Host "  Hashes     : $hashFile"
