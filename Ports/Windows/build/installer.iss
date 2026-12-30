; Inno Setup script for the Python build of LemmingsStudio.
; Compiled by build.ps1:  ISCC.exe /DAppVersion=2.0.0 /DRuntime=win-x64 /DSourceDir=... /DOutputDir=... installer.iss
#define MyAppName "LemmingsStudio"
#define MyAppPublisher "MagmaVance LLC"
#define MyAppExe "LemmingsStudio.exe"
#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#ifndef Runtime
  #define Runtime "win-x64"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\win-x64\LemmingsStudio"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist\installer"
#endif

[Setup]
; Same AppId as the retired C# port so this upgrades it in place.
AppId={{7C497365-B7B3-4C6B-B15E-A09B940D0F01}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppVerName={#MyAppName} {#AppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL=https://lemmingsstudio.online
DefaultDirName={autopf}\LemmingsStudio
DefaultGroupName=LemmingsStudio
AllowNoIcons=yes
OutputDir={#OutputDir}
OutputBaseFilename=LemmingsStudio-{#AppVersion}-{#Runtime}-Setup
SetupIconFile={#SourceDir}\_internal\lemmingsstudio\assets\LemmingsStudio.ico
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
#if Runtime == "win-arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
; x64 build also installs on Windows 11 on ARM (runs under x64 emulation).
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#endif
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ChangesAssociations=yes
UninstallDisplayIcon={app}\{#MyAppExe}
UninstallDisplayName={#MyAppName} {#AppVersion}
VersionInfoVersion={#AppVersion}.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription=LemmingsStudio installer
VersionInfoProductName={#MyAppName}
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked
Name: "assoc"; Description: "Open .lemmingsproject files with LemmingsStudio"; GroupDescription: "File types:"
Name: "stembackend"; Description: "Set up the optional stem-splitting backend (Demucs, large download)"; GroupDescription: "Optional:"; Flags: unchecked

[InstallDelete]
; Remove the retired .NET build's files on upgrade.
Type: filesandordirs; Name: "{app}\*.dll"
Type: filesandordirs; Name: "{app}\runtimes"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\LemmingsStudio"; Filename: "{app}\{#MyAppExe}"
Name: "{group}\LemmingsStudio Self-Test"; Filename: "{app}\LemmingsStudioCLI.exe"; Parameters: "--self-test --pause"
Name: "{group}\Stem Backend Setup"; Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\_internal\scripts\setup-backend.ps1"" -Runtime ""{#Runtime}"""; WorkingDir: "{app}"
Name: "{group}\Uninstall LemmingsStudio"; Filename: "{uninstallexe}"
Name: "{autodesktop}\LemmingsStudio"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\.lemmingsproject"; ValueType: string; ValueName: ""; ValueData: "LemmingsStudio.Project"; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\LemmingsStudio.Project"; ValueType: string; ValueName: ""; ValueData: "LemmingsStudio Project"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\LemmingsStudio.Project\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyAppExe},0"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\LemmingsStudio.Project\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExe}"" ""%1"""; Tasks: assoc

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "Launch LemmingsStudio"; Flags: nowait postinstall skipifsilent
Filename: "powershell.exe"; Parameters: "-ExecutionPolicy Bypass -File ""{app}\_internal\scripts\setup-backend.ps1"" -Runtime ""{#Runtime}"""; Description: "Set up stem-splitting backend now"; Flags: postinstall skipifsilent; Tasks: stembackend
