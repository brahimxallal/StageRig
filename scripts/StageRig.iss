; Keep AppId and the install scope unchanged across releases.
[Setup]
AppId=StageRig
AppName=StageRig
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}.0
AppPublisher=StageRig
AppPublisherURL=https://github.com/brahimxallal/StageRig
SetupIconFile=..\stagerig.ico
UninstallDisplayIcon={app}\StageRig.exe
OutputDir=..\dist
OutputBaseFilename=StageRig-Setup
ArchitecturesAllowed=x64compatible
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\StageRig
UsePreviousAppDir=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
CloseApplications=yes
RestartApplications=no
WizardStyle=modern dynamic

[Files]
Source: "..\dist\StageRig.exe"; DestDir: "{app}"; Flags: replacesameversion

[Icons]
Name: "{userprograms}\StageRig"; Filename: "{app}\StageRig.exe"
Name: "{userdesktop}\StageRig"; Filename: "{app}\StageRig.exe"

[Run]
Filename: "{app}\StageRig.exe"; Flags: nowait skipifsilent

[Code]
// The original portable release had no version resource or installer registration.
function IsLegacy(const Filename: String): Boolean;
begin
  Result := False;
  if not FileExists(Filename) then Exit;
  try
    Result := CompareText(GetSHA256OfFile(Filename),
      'dd96f77988fb4f66427175a7c3f65214893a9dfedc28713cae7f9ccb18fd1105') = 0;
  except
    Log('Could not verify the older executable.');
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Exe, Version: String;
  Current, Incoming: Int64;
begin
  Result := '';
  Exe := ExpandConstant('{app}\StageRig.exe');
  if not FileExists(Exe) then Exit;
  if GetVersionNumbersString(Exe, Version) and StrToVersion(Version, Current)
      and StrToVersion('{#AppVersion}', Incoming) then begin
    if ComparePackedVersion(Current, Incoming) > 0 then
      Result := 'A newer StageRig version is already installed. Open it from Start.';
  end else if not IsLegacy(Exe) then
    Result := 'Setup cannot identify the existing StageRig.exe. Move that file before installing.';
end;

procedure RegisterExtraCloseApplicationsResources;
var
  Exe: String;
begin
  Exe := ExpandConstant('{src}\StageRig.exe');
  if IsLegacy(Exe) then RegisterExtraCloseApplicationsResource(Exe);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Exe, OldData, NewData: String;
begin
  if CurStep <> ssPostInstall then Exit;
  Exe := ExpandConstant('{src}\StageRig.exe');
  if not IsLegacy(Exe) then Exit;
  OldData := ExpandConstant('{src}\rig_data.json');
  NewData := ExpandConstant('{app}\rig_data.json');
  if FileExists(OldData) then begin
    if FileExists(NewData) then Exit;
    if not CopyFile(OldData, NewData, True) then begin
      SuppressibleMsgBox('StageRig installed, but your previous rig could not be copied. ' +
        'Your portable app and rig_data.json are still in their original folder.', mbError, MB_OK, IDOK);
      Exit;
    end;
  end;
  // Keep the exact v1 file for rollback. Never replace an existing backup.
  if not FileExists(Exe + '.bak') and not RenameFile(Exe, Exe + '.bak') then
    Log('Left portable StageRig 1 in place.');
end;
