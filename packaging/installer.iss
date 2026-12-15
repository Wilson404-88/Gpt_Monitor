; Inno Setup 6 安装脚本：把 dist\AIMonitor 打成 dist\AIMonitor-Setup-<版本>.exe
; 用法：在项目根目录运行 build.ps1（会先用 PyInstaller 生成 dist\AIMonitor），
; 或  ISCC.exe /DMyAppVersion=1.0.0 packaging\installer.iss
; 按当前用户安装，不需要管理员权限；默认装到 %LOCALAPPDATA%\Programs\AI Monitor。

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#define MyAppName "AI Monitor"
#define MyAppExe "AIMonitor.exe"

[Setup]
AppId={{797952E8-7A3E-49E4-ABB2-814CB6462794}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=AI Monitor contributors
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=AIMonitor-Setup-{#MyAppVersion}
SetupIconFile=..\assets\aimon.ico
UninstallDisplayIcon={app}\{#MyAppExe}
UninstallDisplayName={#MyAppName}
LicenseFile=..\LICENSE
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; 托盘程序运行中时，安装 / 卸载会提示先退出它（退出时会恢复系统代理）
AppMutex=Local\AIMonitorTray

[Languages]
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chinesesimplified.AutoStart=开机自动启动
english.AutoStart=Start automatically when I sign in
chinesesimplified.OtherTasks=其他选项：
english.OtherTasks=Other options:

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:OtherTasks}"; Flags: unchecked

[Files]
Source: "..\dist\AIMonitor\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Registry]
; 与托盘菜单「开机自动启动」写的是同一个值（tray_app.autostart_cmd），菜单里能看到勾选状态
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "AIMonitor"; ValueData: """{app}\{#MyAppExe}"""; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; 恢复系统代理和环境变量、删除开机启动项、删除根证书（Windows 会弹窗确认删除证书）
Filename: "{app}\{#MyAppExe}"; Parameters: "--cleanup"; Flags: waituntilterminated; RunOnceId: "AIMonitorCleanup"

[UninstallDelete]
; 删除根证书私钥和状态文件；保留 logs 和 config.json，便于重装后继续使用
Type: filesandordirs; Name: "{localappdata}\AIMonitor\certs"
Type: filesandordirs; Name: "{localappdata}\AIMonitor\state"
