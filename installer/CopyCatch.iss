; CopyCatch 学术图源核查 — Inno Setup 安装脚本（Tauri 2 壳）
; 构建：pwsh -File installer\build_installer.ps1（生成 installer\stage 后调用 ISCC）
; 安装布局：{app}\CopyCatch.exe（Tauri 壳）+ {app}\dist\ + {app}\dist_onedir\（引擎）

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#ifndef MyAppVersion4
  #define MyAppVersion4 "1.0.0.0"
#endif
#define MyAppName "CopyCatch 学术图源核查"
#define MyAppShortName "CopyCatch"
#define MyAppPublisher "CopyCatch"
#define MyAppExeName "CopyCatch.exe"

[Setup]
AppId={{8E6F2A31-5C4B-4E7D-9F0A-3B2D1C4E5F60}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
VersionInfoVersion={#MyAppVersion4}
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion4}
VersionInfoDescription={#MyAppName} 安装程序
VersionInfoCompany={#MyAppPublisher}
VersionInfoCopyright=Copyright (C) 2026 CopyCatch
DefaultDirName={autopf}\CopyCatch
DefaultGroupName={#MyAppShortName}
DisableProgramGroupPage=yes
DisableWelcomePage=yes
AllowNoIcons=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist_installer
OutputBaseFilename=CopyCatch-Setup-{#MyAppVersion}-x64
SetupIconFile=assets\CopyCatch.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes
WizardStyle=modern
SetupLogging=yes
CloseApplications=yes
RestartApplications=no
UsePreviousAppDir=yes
UsePreviousTasks=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce

[Files]
Source: "stage\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppShortName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Comment: "学术论文图源核查"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Comment: "学术论文图源核查"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallDelete]
; 引擎运行期产物不落安装目录；这里兜底清残留（Tauri 布局无 resources\app）
Type: filesandordirs; Name: "{app}\dist"
Type: filesandordirs; Name: "{app}\dist_onedir"

[Code]
{ Tauri 2 在 Windows 上依赖 Microsoft Edge WebView2 运行时（Win11 自带；
  Win10 1809+ 多数随 Edge 安装）。缺失时壳起不来，这里在安装前拦一道。
  注意：本版 Inno Setup 6（2026）的 InitializeSetup 是**返回 Boolean 的函数**
  （官方示例 CodeExample1.iss 同款），返回 False 即中止安装。 }
function WebView2Version(): String;
var
  v: String;
begin
  v := '';
  if RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', v) then
  begin
    Result := v; exit;
  end;
  if RegQueryStringValue(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', v) then
  begin
    Result := v; exit;
  end;
  if RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', v) then
  begin
    Result := v; exit;
  end;
  Result := '';
end;

function InitializeSetup(): Boolean;
var
  ver: String;
  ResultCode: Integer;
begin
  ver := WebView2Version();
  if ver <> '' then
  begin
    Log('WebView2 runtime found: ' + ver);
    Result := True;
    exit;
  end;
  if MsgBox('未检测到 Microsoft Edge WebView2 运行时。' + #13#10 +
            'CopyCatch（桌面壳）需要它才能运行（Windows 11 自带；Windows 10 可随 Edge 安装）。' + #13#10#13#10 +
            '是否现在打开官方下载页？' + #13#10 +
            'https://developer.microsoft.com/microsoft-edge/webview2/',
            mbConfirmation, MB_YESNO) = IDYES then
    ShellExec('open', 'https://developer.microsoft.com/microsoft-edge/webview2/', '', '', SW_SHOW, ewNoWait, ResultCode);
  Result := False;
end;
