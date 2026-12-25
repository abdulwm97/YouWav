; Inno Setup 6 script for YouWav (Per-User Windows Installer)
; Installs to %LocalAppData%\Programs\YouWav so bundled bin\yt-dlp.exe can self-update cleanly.

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "YouWav"
#define MyAppDisplayName "YouWav - YouTube to WAV & MP4"
#define MyAppPublisher "YouWav Contributors"
#define MyAppExeName "YouWav.exe"

[Setup]
AppId={{7B2F4D9E-3C8A-4E61-9B12-8F5D4A2E7C01}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppDisplayName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
; Strictly per-user install in a user-writable directory (no UAC elevation required)
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\{#MyAppName}
DisableProgramGroupPage=yes
DefaultGroupName={#MyAppName}
LicenseFile=..\LICENSE
OutputDir=..\dist\installer
OutputBaseFilename={#MyAppName}-Setup-{#MyAppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
SetupIconFile=..\assets\youwav.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
; Optional Authenticode signing hook (pass /DEnableSignTool=1 and /Ssigntool=... to ISCC.exe)
#ifdef EnableSignTool
SignTool=signtool $f
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\YouWav\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Flags: nowait skipifnotsilent

[UninstallDelete]
; Remove any yt-dlp self-update backups or temp files created inside the user-writable bin/ folder
Type: files; Name: "{app}\bin\yt-dlp.exe.old"
Type: files; Name: "{app}\bin\*.tmp"
Type: dirifempty; Name: "{app}\bin"
Type: dirifempty; Name: "{app}"
