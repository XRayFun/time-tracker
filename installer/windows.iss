; Time Tracker per-user offline installer for Windows 10/11 x64.
; Build with scripts\build-installers.ps1 (PyInstaller output is embedded).

#ifndef AppVersion
  #define AppVersion "0.1.1"
#endif
#ifndef PayloadDir
  #define PayloadDir "..\dist"
#endif

[Setup]
AppId={{69E44115-62E1-468C-8492-E34D1BBA8D5E}
AppName=Time Tracker
AppVerName=Time Tracker {#AppVersion}
AppVersion={#AppVersion}
AppPublisher=XRayFun
AppComments=Локальный учёт рабочего времени
AppMutex=TimeTrackerInstallerMutex
VersionInfoCompany=XRayFun
VersionInfoDescription=Time Tracker Setup
VersionInfoProductName=Time Tracker
VersionInfoProductTextVersion={#AppVersion}
DefaultDirName={autopf}\Time Tracker
DefaultGroupName=Time Tracker
DisableProgramGroupPage=no
AllowNoIcons=yes
PrivilegesRequired=lowest
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
LicenseFile=..\LICENSE
SetupIconFile=..\assets\time-tracker.ico
UninstallDisplayIcon={app}\ui\ui.exe
OutputDir=..\dist\installers
OutputBaseFilename=TimeTracker-Setup-{#AppVersion}
Compression=lzma2/max
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
UsedUserAreasWarning=no

[Files]
Source: "{#PayloadDir}\backend\*"; DestDir: "{app}\backend"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#PayloadDir}\ui\*"; DestDir: "{app}\ui"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на &рабочем столе"; GroupDescription: "Дополнительно:"; Flags: unchecked

[Icons]
Name: "{autoprograms}\Time Tracker"; Filename: "{app}\ui\ui.exe"; WorkingDir: "{app}\ui"; IconFilename: "{app}\ui\ui.exe"
Name: "{autodesktop}\Time Tracker"; Filename: "{app}\ui\ui.exe"; WorkingDir: "{app}\ui"; IconFilename: "{app}\ui\ui.exe"; Tasks: desktopicon
Name: "{autoprograms}\Удалить Time Tracker"; Filename: "{uninstallexe}"; IconFilename: "{uninstallexe}"

[Run]
Filename: "{app}\ui\ui.exe"; Description: "Запустить Time Tracker"; Flags: postinstall nowait skipifsilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command, InstalledExe: string;
begin
  if CurUninstallStep <> usUninstall then
    exit;
  { Не удалять чужую регистрацию из исходного проекта или другой копии. }
  if RegQueryStringValue(
       HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run',
       'TimeTracker', Command) then
  begin
    InstalledExe := Lowercase(ExpandConstant('{app}\ui\ui.exe'));
    if Pos(InstalledExe, Lowercase(Command)) > 0 then
      RegDeleteValue(
        HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'TimeTracker');
  end;
end;
