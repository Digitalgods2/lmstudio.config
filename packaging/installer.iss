; Windows installer. Built by: build-desktop.ps1 -Installer
; The app also runs it silently to update itself (update_windows.go).
#ifndef Version
  #error Give the version, for example /DVersion=1.0.0
#endif

[Setup]
AppId={{B7E0A3D4-52C1-4C0B-8F5E-6D1F4C9A7E21}
AppName=lmstudio.config
AppVersion={#Version}
AppPublisher=Digital Gods
AppPublisherURL=https://lmstudioconfig.digitalgods.ai
DefaultDirName={autopf}\LMStudioConfig
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
DisableDirPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
LicenseFile=..\LICENSE
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\LMStudioConfig.exe
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
CloseApplications=force
OutputDir=..\dist
OutputBaseFilename=LMStudioConfig-Setup-{#Version}-windows-x64

[Tasks]
Name: desktopicon; Description: "Create a desktop icon"

[InstallDelete]
; Each version unpacks its own benchmark worker, so clear out the ones before it.
Type: filesandordirs; Name: "{localappdata}\LMStudioConfig\sdk-*"

[Files]
Source: "..\build\bin\LMStudioConfig.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "..\dist\NOTICES.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\lmstudio.config"; Filename: "{app}\LMStudioConfig.exe"
Name: "{autodesktop}\lmstudio.config"; Filename: "{app}\LMStudioConfig.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\LMStudioConfig.exe"; Description: "Start lmstudio.config"; Flags: nowait postinstall skipifsilent
; After an update, start again without asking.
Filename: "{app}\LMStudioConfig.exe"; Flags: nowait skipifnotsilent; Check: not WizardVerySilent

[UninstallDelete]
; The unpacked benchmark worker. Settings and history in %APPDATA% are kept.
Type: filesandordirs; Name: "{localappdata}\LMStudioConfig"

[Code]
function OpenProcess(Access: DWORD; Inherit: BOOL; Pid: DWORD): THandle; external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Milliseconds: DWORD): DWORD; external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): BOOL; external 'CloseHandle@kernel32.dll stdcall';

function WizardVerySilent(): Boolean;
var I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/VERYSILENT') = 0 then Result := True;
end;

// An update is started by the running app, which then quits: wait for that.
function InitializeSetup(): Boolean;
var Handle: THandle;
begin
  Handle := OpenProcess($100000, False, StrToIntDef(ExpandConstant('{param:waitpid|0}'), 0));
  if Handle <> 0 then begin
    WaitForSingleObject(Handle, 30000);
    CloseHandle(Handle);
  end;
  Result := True;
end;
