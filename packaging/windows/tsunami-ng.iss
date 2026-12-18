; Inno Setup script for the Tsunami NG installer. build.ps1 runs it after
; PyInstaller as
;   iscc /DVersion=3.5 /DBuild=34 /DSource=<the PyInstaller folder> /DIcon=<.ico> /DOutput=<folder> tsunami-ng.iss
; Version is packaging/VERSION; Build counts the git commits, so a later build is always higher.

#ifndef Version
  #define Version "0.0"
#endif
#ifndef Build
  #define Build "0"
#endif

[Setup]
; Keep AppId: Windows recognises an installed Tsunami NG by it, so a new version replaces the old.
AppId={{5C8A1D2E-7B3F-4E6A-9C41-2D7F0B8E6A13}
AppName=Tsunami NG
AppVersion={#Version} (build {#Build})
AppVerName=Tsunami NG {#Version}
VersionInfoVersion={#Version}.{#Build}
AppPublisher=Tsunami NG
AppPublisherURL=https://github.com/krg3/tsunami-ng
DefaultDirName={autopf}\Tsunami NG
DefaultGroupName=Tsunami NG
DisableProgramGroupPage=yes
LicenseFile={#Source}\_internal\LICENSE
OutputDir={#Output}
OutputBaseFilename=tsunami-ng-{#Version}-build{#Build}-windows-x64-setup
SetupIconFile={#Icon}
UninstallDisplayIcon={app}\Tsunami NG.exe
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequiredOverridesAllowed=dialog
WizardStyle=modern

[Files]
Source: "{#Source}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Tsunami NG"; Filename: "{app}\Tsunami NG.exe"
Name: "{autoprograms}\Tsunami NG (debug log)"; Filename: "{app}\Tsunami NG.exe"; Parameters: "--debug"; Comment: "Tsunami NG, writing a debug log to %USERPROFILE%\.config\tsunami-ng\debug.log"
Name: "{autodesktop}\Tsunami NG"; Filename: "{app}\Tsunami NG.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Run]
Filename: "{app}\Tsunami NG.exe"; Description: "{cm:LaunchProgram,Tsunami NG}"; Flags: nowait postinstall skipifsilent runasoriginaluser
