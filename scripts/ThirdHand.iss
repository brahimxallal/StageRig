; Third Hand runs this Setup by itself with /UPDATE=reopen (it comes back afterwards) or /UPDATE=quit (it was closed).
#ifndef AppRelease
  #define AppRelease AppVersion
#endif
; Keep AppId and the install scope unchanged across releases. Until version 2.0 this was called StageRig, and Setup
; finds that copy by its AppId.
[Setup]
AppId=StageRig
AppName=Third Hand
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}.0
; Third Hand compares this with the release it downloaded Setup from.
VersionInfoProductTextVersion={#AppRelease}
AppPublisher=Third Hand
AppPublisherURL=https://github.com/brahimxallal/Third-Hand
SetupIconFile=..\stagerig.ico
UninstallDisplayIcon={app}\ThirdHand.exe
OutputDir=..\dist
OutputBaseFilename=ThirdHand-Setup
ArchitecturesAllowed=x64compatible
PrivilegesRequired=lowest
DefaultDirName={code:Place}
UsePreviousAppDir=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
; Setup asks Third Hand to quit first. This is the fallback for a copy that doesn't answer.
CloseApplications=force
RestartApplications=no
WizardStyle=modern dynamic

[Files]
Source: "..\dist\ThirdHand.exe"; DestDir: "{app}"; Flags: replacesameversion
Source: "..\THIRD-PARTY-NOTICES.txt"; DestDir: "{app}"
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"

[Icons]
; An update doesn't bring back a shortcut that the player deleted.
Name: "{userprograms}\Third Hand"; Filename: "{app}\ThirdHand.exe"; Check: Wanted('{userprograms}\StageRig')
Name: "{userdesktop}\Third Hand"; Filename: "{app}\ThirdHand.exe"; Check: Wanted('{userdesktop}\StageRig')
; For people who want to look around before they open Live.
Name: "{userprograms}\Third Hand demo"; Filename: "{app}\ThirdHand.exe"; Parameters: "--demo"; Check: Wanted('{userprograms}\StageRig demo')

[Run]
Filename: "{app}\ThirdHand.exe"; Flags: nowait skipifsilent

; Uninstalling takes what can be downloaded or made again, and the phones' pairing keys.
; The player's work stays: recordings, song list, chords typed over charts, lists and rig_data.json.
[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\StageRig\runtime"
Type: filesandordirs; Name: "{localappdata}\StageRig\cache"
Type: filesandordirs; Name: "{app}\runtime"
Type: dirifempty; Name: "{localappdata}\StageRig"
Type: dirifempty; Name: "{app}"

[Messages]
ConfirmUninstall=Remove %1 from this PC?%n%nThe download tools and the phone pairing are removed. Your recordings, songs, chord corrections and rig stay.
UninstalledAll=%1 was removed. Your recordings stay in your Music folder.

[Code]
var
  Stopped: Boolean;

function IsUpdate: Boolean;
begin
  Result := ExpandConstant('{param:UPDATE|}') <> '';
end;

// Where a first install goes. Somebody may uninstall StageRig before this, and that leaves the saved rig in its folder.
function Place(Param: String): String;
var
  Old: String;
begin
  Result := ExpandConstant('{localappdata}\Programs\Third Hand');
  Old := ExpandConstant('{localappdata}\Programs\StageRig');
  if FileExists(Old + '\rig_data.json') and not FileExists(Result + '\rig_data.json') then Result := Old;
end;

// A shortcut under the old name gets the new one, also in an update.
function Wanted(const OldLink: String): Boolean;
begin
  Result := not IsUpdate or FileExists(ExpandConstant(OldLink) + '.lnk');
end;

// The copy that is here now. Until version 2.0 it was StageRig.exe.
function Installed: String;
begin
  Result := ExpandConstant('{app}\ThirdHand.exe');
  if not FileExists(Result) then Result := ExpandConstant('{app}\StageRig.exe');
end;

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

// Both versions answer on this PC only. Port 8766 is the demo. An update may be told to come another time.
function AskToQuit: Boolean;
var
  Http: Variant;
  Port: Integer;
  Url: String;
begin
  Result := True;
  for Port := 8766 downto 8765 do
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
        if IsUpdate then Http.Send('{"update": true}') else Http.Send('{}');
        Log('Asked Third Hand to quit on port ' + IntToStr(Port) + ': ' + Http.ResponseText);
        if Pos('"ok": true', Http.ResponseText) > 0 then
          Stopped := True
        else if IsUpdate then begin
          Result := False;
          Exit;
        end;
      end;
    except
      Log('No Third Hand on port ' + IntToStr(Port));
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

function StopThirdHand: Boolean;
var
  Attempt: Integer;
begin
  Result := AskToQuit;
  if not Result then Exit;
  for Attempt := 1 to 50 do begin
    if not InUse(Installed) then Exit;
    Sleep(200);
  end;
  Log('Third Hand is still running.');
  Result := False;
end;

// A version that this PC blocks or can't run must not replace one that works.
function Starts: Boolean;
var
  Code: Integer;
begin
  Result := False;
  try
    ExtractTemporaryFile('ThirdHand.exe');
    Result := Exec(ExpandConstant('{tmp}\ThirdHand.exe'), '--self-test', '', SW_HIDE, ewWaitUntilTerminated, Code)
      and (Code = 0);
    Log('The new ThirdHand.exe ended with code ' + IntToStr(Code));
  except
    Log('The new ThirdHand.exe could not be unpacked: ' + GetExceptionMessage);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Exe, Version: String;
  Current, Incoming: Int64;
begin
  Result := '';
  Exe := Installed;
  if FileExists(Exe) then begin
    if GetVersionNumbersString(Exe, Version) and StrToVersion(Version, Current)
        and StrToVersion('{#AppVersion}', Incoming) then begin
      if ComparePackedVersion(Current, Incoming) > 0 then
        Result := 'A newer Third Hand version is already installed. Open it from Start.';
    end else if not IsLegacy(Exe) then
      Result := 'Setup cannot identify the existing ' + ExtractFileName(Exe) + '. Move that file before installing.';
  end;
  if Result <> '' then Exit;
  if IsUpdate and not Starts then
    Result := 'The new Third Hand does not start on this PC.'
  else if not StopThirdHand and IsUpdate then
    Result := 'Third Hand is in use.';
end;

// Also after an update that failed, so that Third Hand is there again in any case.
procedure DeinitializeSetup;
var
  Code: Integer;
begin
  if Stopped and (ExpandConstant('{param:UPDATE|}') = 'reopen') and
      not Exec(ExpandConstant('{app}\ThirdHand.exe'), '--background --no-uac', '', SW_SHOWNORMAL, ewNoWait, Code) then
    Log('Third Hand did not start again: ' + SysErrorMessage(Code));
end;

function InitializeUninstall: Boolean;
begin
  StopThirdHand;
  Result := True;
end;

procedure RegisterExtraCloseApplicationsResources;
var
  Index: Integer;
  Exe: String;
begin
  Exe := ExpandConstant('{app}\StageRig.exe');  // Setup only watches the files that it replaces.
  if FileExists(Exe) then RegisterExtraCloseApplicationsResource(Exe);
  if IsUpdate then Exit;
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
      SuppressibleMsgBox('Third Hand installed, but your previous rig could not be copied. ' +
        'Your portable app and rig_data.json are still in ' + Folder + '.', mbError, MB_OK, IDOK);
      Exit;
    end;
  end;
  // Keep the exact v1 file for rollback. Never replace an existing backup.
  if not FileExists(Exe + '.bak') and not RenameFile(Exe, Exe + '.bak') then
    Log('Left portable StageRig 1 in ' + Folder);
end;

// A portable copy of version 2 stays, because somebody may want it on a stick. A first install starts with its rig and phones.
procedure BringRig(const Folder: String);
var
  Version, App: String;
begin
  App := ExpandConstant('{app}');
  if FileExists(App + '\rig_data.json') or not FileExists(Folder + '\rig_data.json') then Exit;
  if not GetVersionNumbersString(Folder + '\ThirdHand.exe', Version) and
      not GetVersionNumbersString(Folder + '\StageRig.exe', Version) then Exit;
  if not CopyFile(Folder + '\rig_data.json', App + '\rig_data.json', True) then begin
    SuppressibleMsgBox('Third Hand installed, but your previous rig could not be copied. ' +
      'It is still in ' + Folder + '.', mbError, MB_OK, IDOK);
    Exit;
  end;
  if FileExists(Folder + '\runtime\pairing.json') and ForceDirectories(App + '\runtime') then
    CopyFile(Folder + '\runtime\pairing.json', App + '\runtime\pairing.json', True);
  Log('Brought the rig of the portable copy in ' + Folder);
end;

// Last, so that the old copy is still there if anything before this fails.
procedure RemoveOldName;
begin
  if not DeleteFile(ExpandConstant('{app}\StageRig.exe')) then Exit;
  DeleteFile(ExpandConstant('{userprograms}\StageRig.lnk'));
  DeleteFile(ExpandConstant('{userprograms}\StageRig demo.lnk'));
  DeleteFile(ExpandConstant('{userdesktop}\StageRig.lnk'));
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Index, Code: Integer;
begin
  if CurStep <> ssPostInstall then Exit;
  if IsUpdate then
    // Live is closed now. Next time it may be open before Third Hand, and then its script couldn't be replaced.
    Exec(ExpandConstant('{app}\ThirdHand.exe'), '--install-bridge', '', SW_HIDE, ewWaitUntilTerminated, Code)
  else
    for Index := 0 to 2 do begin
      MoveOldVersion(OldFolder(Index));
      BringRig(OldFolder(Index));
    end;
  RemoveOldName;
end;
