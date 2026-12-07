; Inno Setup 6 script for Tapo Desktop. Normally compiled by build.bat,
; which first creates dist\TapoDesktop\ with PyInstaller.

#define AppName "Tapo Desktop"
; build.bat runs write_version.py, which writes version.iss from __version__ in tapo_desktop.py
#ifexist "version.iss"
  #include "version.iss"
#endif
#ifndef AppVersion
  #define AppVersion "0.0"
#endif

[Setup]
AppId={{B3C1A4E2-6D4F-4B0E-9A57-7C1E2F3A9D10}
AppName={#AppName}
AppVersion={#AppVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=Output
OutputBaseFilename=TapoDesktop-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\TapoDesktop.exe
#ifexist "app.ico"
SetupIconFile=app.ico
#endif

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\TapoDesktop\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\TapoDesktop.exe"; Tasks: desktopicon
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\TapoDesktop.exe"

[Run]
Filename: "{app}\TapoDesktop.exe"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

[Code]
{ The app keeps running in the tray, so make sure it is closed before files are
  replaced during an update or removed during uninstall. }
procedure KillRunningApp;
var
  rc: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM TapoDesktop.exe', '', SW_HIDE, ewWaitUntilTerminated, rc);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  KillRunningApp;
  Result := '';
end;

function InitializeUninstall: Boolean;
begin
  KillRunningApp;
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'TapoDesktop');
end;
