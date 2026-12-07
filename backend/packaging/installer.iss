; JingYuan Windows Standard Installer Script (PyInstaller + Inno Setup 6)
; Invoked by scripts/build_windows.ps1:
;   ISCC.exe /DAppVersion=0.1.1 /DSourceDir=... /DOutputDir=... backend/packaging/installer.iss

#ifndef AppVersion
  #define AppVersion "0.1.1"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\dist\JingYuan"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\release"
#endif

[Setup]
AppId={{7B4E2F8A-4D93-4C12-9F05-8A6D1C2E3F40}
AppName=JingYuan
AppVersion={#AppVersion}
AppVerName=JingYuan {#AppVersion}
AppPublisher=JingYuan
AppPublisherURL=https://github.com/lryoooow/Financial-AI-Agent-Platform-
AppSupportURL=https://github.com/lryoooow/Financial-AI-Agent-Platform-/issues
DefaultDirName={autopf}\JingYuan
DefaultGroupName=JingYuan
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=JingYuan-Setup-{#AppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\JingYuan.exe
UninstallDisplayName=JingYuan {#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll
ChangesEnvironment=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"

[InstallDelete]
; Clean previous PyInstaller runtime files so upgrades never accumulate stale dependencies
Type: filesandordirs; Name: "{app}\_internal"
; Clean residual legacy Electron (NSIS) files if upgrading over an older installation
Type: filesandordirs; Name: "{app}\resources"
Type: filesandordirs; Name: "{app}\locales"
Type: files; Name: "{app}\*.pak"
Type: files; Name: "{app}\icudtl.dat"
Type: files; Name: "{app}\v8_context_snapshot.bin"
Type: files; Name: "{app}\snapshot_blob.bin"
Type: files; Name: "{app}\d3dcompiler_47.dll"
Type: files; Name: "{app}\ffmpeg.dll"
Type: files; Name: "{app}\libEGL.dll"
Type: files; Name: "{app}\libGLESv2.dll"
Type: files; Name: "{app}\vk_swiftshader.dll"
Type: files; Name: "{app}\vk_swiftshader_icd.json"
Type: files; Name: "{app}\vulkan-1.dll"
Type: files; Name: "{app}\Uninstall JingYuan.exe"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: ".portable"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\JingYuan"; Filename: "{app}\JingYuan.exe"; IconFilename: "{app}\JingYuan.exe"
Name: "{autodesktop}\JingYuan"; Filename: "{app}\JingYuan.exe"; IconFilename: "{app}\JingYuan.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\JingYuan.exe"; Description: "Launch JingYuan now"; Flags: nowait postinstall skipifsilent

[Code]
function ExtractExePath(const Cmd: string): string;
var
  S: string;
  P: Integer;
begin
  S := Trim(Cmd);
  if S = '' then
  begin
    Result := '';
    Exit;
  end;
  if S[1] = '"' then
  begin
    Delete(S, 1, 1);
    P := Pos('"', S);
    if P > 0 then
      Result := Copy(S, 1, P - 1)
    else
      Result := S;
  end
  else
  begin
    P := Pos('.exe', LowerCase(S));
    if P > 0 then
      Result := Copy(S, 1, P + 3)
    else
      Result := S;
  end;
end;

procedure RemoveLegacyElectronInRoot(RootKey: Integer);
var
  BaseKey, KeyPath, DisplayName, UninstallCmd, ExePath: string;
  SubKeys: TArrayOfString;
  I, ResultCode: Integer;
begin
  BaseKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall';
  if not RegGetSubkeyNames(RootKey, BaseKey, SubKeys) then
    Exit;
  for I := 0 to GetArrayLength(SubKeys) - 1 do
  begin
    if CompareText(SubKeys[I], '{7B4E2F8A-4D93-4C12-9F05-8A6D1C2E3F40}_is1') = 0 then
      Continue;
    KeyPath := BaseKey + '\' + SubKeys[I];
    DisplayName := '';
    UninstallCmd := '';
    if RegQueryStringValue(RootKey, KeyPath, 'DisplayName', DisplayName) and
       RegQueryStringValue(RootKey, KeyPath, 'UninstallString', UninstallCmd) then
    begin
      if (Pos('JingYuan', DisplayName) = 1) and
         (Pos('uninstall jingyuan.exe', LowerCase(UninstallCmd)) > 0) then
      begin
        ExePath := ExtractExePath(UninstallCmd);
        if (ExePath <> '') and FileExists(ExePath) then
        begin
          Log('Removing legacy Electron JingYuan installation via: ' + ExePath);
          Exec(ExePath, '/S', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
          Sleep(500);
        end;
      end;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    { Uninstall legacy Electron (NSIS) app before laying down PyInstaller files.
      User research data in %APPDATA%\FinResearch is untouched by the legacy uninstaller. }
    RemoveLegacyElectronInRoot(HKCU);
    if IsAdmin then
      RemoveLegacyElectronInRoot(HKLM);
  end;
end;
