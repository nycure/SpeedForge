#define MyAppName "SpeedForge Companion"
#ifndef MyAppVersion
  #define MyAppVersion "1.4.2"
#endif
#define MyAppPublisher "nycure"
#define MyAppURL "https://github.com/nycure/SpeedForge"
#define MyAppExeName "SpeedForgeCompanion.exe"

[Setup]
AppId={{C4D8E2B1-7A3F-4B9E-8C12-9A5D3E7F2B10}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\SpeedForgeCompanion
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=SpeedForgeCompanion-Setup-win64
SetupIconFile=speedforge.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "..\dist\SpeedForgeCompanion\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--install-native-host --owner companion"; Flags: runhidden waituntilterminated

[UninstallRun]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--uninstall-native-host --owner companion"; Flags: runhidden waituntilterminated
