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
; Setup asks StageRig to quit first. This is the fallback for a copy that doesn't answer.
CloseApplications=force
RestartApplications=no
WizardStyle=modern dynamic

[Files]
Source: "..\dist\StageRig.exe"; DestDir: "{app}"; Flags: replacesameversion
Source: "..\THIRD-PARTY-NOTICES.txt"; DestDir: "{app}"
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"

[Icons]
Name: "{userprograms}\StageRig"; Filename: "{app}\StageRig.exe"
Name: "{userdesktop}\StageRig"; Filename: "{app}\StageRig.exe"

[Run]
Filename: "{app}\StageRig.exe"; Flags: nowait skipifsilent

; Uninstalling takes what can be downloaded or made again, and the phones' pairing keys.
; The player's work stays: recordings, song list, chords typed over charts, setlists and rig_data.json.
[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\StageRig\runtime"
Type: filesandordirs; Name: "{localappdata}\StageRig\cache"
Type: filesandordirs; Name: "{app}\runtime"
Type: dirifempty; Name: "{localappdata}\StageRig"
Type: dirifempty; Name: "{app}"

[Messages]
ConfirmUninstall=Remove %1 from this PC?%n%nStudio, its downloads and the phone pairing are removed. Your recordings, songs, chord corrections and rig stay.
UninstalledAll=%1 was removed. Your recordings stay in Music\StageRig.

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

// Places where people keep the portable StageRig 1.
function OldFolder(Index: Integer): String;
begin
  case Index of
    0: Result := ExpandConstant('{src}');
    1: Result := ExpandConstant('{userdesktop}');
  else
    Result := ExpandConstant('{%USERPROFILE}\Downloads');
  end;
end;

// Both versions answer on this PC only. Port 8766 is the demo.
procedure AskToQuit;
var
  Http: Variant;
  Port: Integer;
  Url: String;
begin
  for Port := 8765 to 8766 do
    try
      Url := 'http://127.0.0.1:' + IntToStr(Port) + '/api/';
      Http := CreateOleObject('WinHttp.WinHttpRequest.5.1');
      Http.SetProxy(1);
      Http.SetTimeouts(2000, 2000, 2000, 10000);
      Http.Open('GET', Url + 'health', False);
      Http.Send('');
      if Pos('"osc_install"', Http.ResponseText) > 0 then begin
        Http.Open('POST', Url + 'local/shutdown', False);
        Http.SetRequestHeader('Content-Type', 'application/json');
        Http.Send('{}');
        Log('Asked StageRig to quit on port ' + IntToStr(Port));
      end;
    except
      Log('No StageRig on port ' + IntToStr(Port));
    end;
end;

function InUse(const Filename: String): Boolean;
var
  Stream: TFileStream;
begin
  Result := False;
  if not FileExists(Filename) then Exit;
  try
    Stream := TFileStream.Create(Filename, fmOpenReadWrite or fmShareExclusive);
    Stream.Free;
  except
    Result := True;
  end;
end;

procedure StopStageRig;
var
  Attempt: Integer;
begin
  AskToQuit;
  for Attempt := 1 to 50 do begin
    if not InUse(ExpandConstant('{app}\StageRig.exe')) then Exit;
    Sleep(200);
  end;
  Log('StageRig is still running.');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Exe, Version: String;
  Current, Incoming: Int64;
begin
  Result := '';
  Exe := ExpandConstant('{app}\StageRig.exe');
  if FileExists(Exe) then begin
    if GetVersionNumbersString(Exe, Version) and StrToVersion(Version, Current)
        and StrToVersion('{#AppVersion}', Incoming) then begin
      if ComparePackedVersion(Current, Incoming) > 0 then
        Result := 'A newer StageRig version is already installed. Open it from Start.';
    end else if not IsLegacy(Exe) then
      Result := 'Setup cannot identify the existing StageRig.exe. Move that file before installing.';
  end;
  if Result = '' then StopStageRig;
end;

function InitializeUninstall: Boolean;
begin
  StopStageRig;
  Result := True;
end;

procedure RegisterExtraCloseApplicationsResources;
var
  Index: Integer;
  Exe: String;
begin
  for Index := 0 to 2 do begin
    Exe := OldFolder(Index) + '\StageRig.exe';
    if IsLegacy(Exe) then RegisterExtraCloseApplicationsResource(Exe);
  end;
end;

procedure MoveOldVersion(const Folder: String);
var
  Exe, OldData, NewData: String;
begin
  Exe := Folder + '\StageRig.exe';
  if not IsLegacy(Exe) then Exit;
  OldData := Folder + '\rig_data.json';
  NewData := ExpandConstant('{app}\rig_data.json');
  if FileExists(OldData) then begin
    // Another rig is already in use here. Leave this copy and its rig alone.
    if FileExists(NewData) then Exit;
    if not CopyFile(OldData, NewData, True) then begin
      SuppressibleMsgBox('StageRig installed, but your previous rig could not be copied. ' +
        'Your portable app and rig_data.json are still in ' + Folder + '.', mbError, MB_OK, IDOK);
      Exit;
    end;
  end;
  // Keep the exact v1 file for rollback. Never replace an existing backup.
  if not FileExists(Exe + '.bak') and not RenameFile(Exe, Exe + '.bak') then
    Log('Left portable StageRig 1 in ' + Folder);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Index: Integer;
begin
  if CurStep = ssPostInstall then
    for Index := 0 to 2 do MoveOldVersion(OldFolder(Index));
end;
