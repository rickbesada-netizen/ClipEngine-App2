; Install the packaged ClipEngine while preserving the existing application entry point.
[Setup]
AppId={{9A4F68E2-5D77-4232-BD9A-11C84A451E66}
AppName=ClipEngine
AppVersion={#GetEnv("CLIPENGINE_VERSION")}
AppPublisher=ClipEngine
DefaultDirName={localappdata}\Programs\ClipEngine
DefaultGroupName=ClipEngine
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=ClipEngineSetup
SetupIconFile=assets\ClipEngine.ico
UninstallDisplayIcon={app}\ClipEngine.exe
Compression=lzma2
SolidCompression=yes
DisableProgramGroupPage=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: checkedonce

[Files]
Source: "dist\ClipEngine.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\ClipEngine"; Filename: "{app}\ClipEngine.exe"
Name: "{autodesktop}\ClipEngine"; Filename: "{app}\ClipEngine.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ClipEngine.exe"; Description: "Launch ClipEngine"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Do not delete clips or settings from %LOCALAPPDATA%\ClipEngine data.

[Registry]
Root: HKCU; Subkey: "Software\ClipEngine"; ValueType: string; ValueName: "InstallPath"; ValueData: "{app}"; Flags: uninsdeletekey

[Code]
{ Before replacing a running Clip Engine, ask it whether clips are being made. If so, let it update itself
  the moment they finish instead of stopping them. Silent installs (the in-app updater) only run when idle. }
function AskClipEngine(const Method, Url: String; var Body: String): Boolean;
var
  W: Variant;
begin
  Result := False;
  try
    W := CreateOleObject('WinHttp.WinHttpRequest.5.1');
    W.SetTimeouts(700, 700, 700, 2000);
    W.Open(Method, Url, False);
    W.Send('');
    if W.Status = 200 then begin
      Body := W.ResponseText;
      Result := True;
    end;
  except
    Result := False;
  end;
end;

function InitializeSetup(): Boolean;
var
  P: Integer;
  Body, Base: String;
  Choice: Integer;
begin
  Result := True;
  if WizardSilent then Exit;
  for P := 5050 to 5059 do begin
    Base := 'http://127.0.0.1:' + IntToStr(P);
    if AskClipEngine('GET', Base + '/api/busy', Body) then begin
      if (Pos('"busy":true', Body) > 0) or (Pos('"busy": true', Body) > 0) then begin
        if (Pos('"can_update_itself":true', Body) > 0) or (Pos('"can_update_itself": true', Body) > 0) then begin
          Choice := MsgBox('Clip Engine is making clips right now, and installing now would stop them.' + #13#10#13#10 +
            'Yes (recommended): close this installer and let Clip Engine update itself the moment those clips finish. Nothing gets stopped.' + #13#10#13#10 +
            'No: install now anyway. The clips stop, then carry on by themselves when Clip Engine restarts.',
            mbConfirmation, MB_YESNOCANCEL);
          if Choice = IDYES then begin
            AskClipEngine('POST', Base + '/api/update/soon', Body);
            MsgBox('Done. Clip Engine will update by itself as soon as the current clips finish.', mbInformation, MB_OK);
            Result := False;
          end else if Choice = IDCANCEL then
            Result := False;
        end else begin
          if MsgBox('Clip Engine is making clips right now, and installing now would stop them (they carry on after it restarts).' + #13#10#13#10 +
                    'Install now anyway?', mbConfirmation, MB_YESNO) = IDNO then
            Result := False;
        end;
      end;
      Exit;
    end;
  end;
end;
