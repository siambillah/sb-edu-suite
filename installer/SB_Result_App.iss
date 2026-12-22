; SB Result App — Commercial Windows One-Click Installer (Inno Setup 6)
; Compile after running `build_exe.bat` (creates `dist\SB_Result_App\`).

#define MyAppName "SB Result App"
#define MyAppVersion "2.0.0"
#define MyAppPublisher "Siam Billah"
#define MyAppURL "https://github.com/siambillah/sb-result-app"
#define MyAppExeName "SB_Result_App.exe"

[Setup]
AppId={{8E9F4A12-2026-4B7C-9D31-5B7E8F9A0C21}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\release
OutputBaseFilename=SB_Result_App_Setup_v{#MyAppVersion}
SetupIconFile=..\app\static\img\app_icon.ico
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\SB_Result_App\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
