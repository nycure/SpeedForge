#define MyAppName "SpeedForge"
#ifndef MyAppVersion
  #define MyAppVersion "1.4.2"
#endif
#define MyAppPublisher "nycure"
#define MyAppURL "https://github.com/nycure/SpeedForge"
#define MyAppExeName "SpeedForge.exe"
#define MyAppGuiExeName "SpeedForgeGUI.exe"

[Setup]
AppId={{8F6E2F9A-4D2C-4E1B-9F1A-62E8C01D4E31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
OutputDir=..\dist
OutputBaseFilename=SpeedForge-Setup-{#MyAppVersion}-win64
SetupIconFile=speedforge.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=yes
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "addtopath"; Description: "Add SpeedForge CLI to user PATH"; GroupDescription: "Integration:"
Name: "autostart"; Description: "Launch SpeedForge Tray Daemon on Windows sign-in"; GroupDescription: "Integration:"; Flags: unchecked
Name: "nativehost"; Description: "Register Chrome, Edge & Firefox Native Messaging host (com.dualdl.host)"; GroupDescription: "Integration:"

[Files]
Source: "..\dist\SpeedForge\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppGuiExeName}"
Name: "{group}\{#MyAppName} CLI Prompt"; Filename: "{cmd}"; Parameters: "/k ""{app}\{#MyAppExeName}"" --help"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppGuiExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "SpeedForge"; ValueData: """{app}\{#MyAppGuiExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; ValueData: "{olddata};{app}"; Check: NeedsAddPath(ExpandConstant('{app}')); Tasks: addtopath

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--install-native-host --owner full"; Flags: runhidden waituntilterminated; Tasks: nativehost
Filename: "{app}\{#MyAppGuiExeName}"; Description: "Launch SpeedForge Desktop App"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--uninstall-native-host --owner full"; Flags: runhidden waituntilterminated

[Code]
function NeedsAddPath(Param: string): boolean;
var
  OrigPath: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OrigPath) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + UpperCase(Param) + ';', ';' + UpperCase(OrigPath) + ';') = 0;
end;
