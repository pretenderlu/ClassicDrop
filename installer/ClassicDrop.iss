; Build with: ISCC installer\ClassicDrop.iss   (after build.ps1 has produced dist\ClassicDrop)
#ifndef MyAppVersion
  #define VersionFile FileOpen(AddBackslash(SourcePath) + "..\version.py")
  #define VersionLine FileRead(VersionFile)
  #expr FileClose(VersionFile)
  #define MyAppVersion Copy(VersionLine, Pos('"', VersionLine) + 1, RPos('"', VersionLine) - Pos('"', VersionLine) - 1)
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\ClassicDrop"
#endif
; The Windows version resource takes four numbers only, so "2.1.0-beta.1" is recorded there as 2.1.0.0.
#if Pos("-", MyAppVersion) > 0
  #define MyAppNumericVersion Copy(MyAppVersion, 1, Pos("-", MyAppVersion) - 1)
#else
  #define MyAppNumericVersion MyAppVersion
#endif
#define MyAppName "ClassicDrop"
#define MyAppPublisher "pretenderlu"
#define MyAppURL "https://github.com/pretenderlu/ClassicDrop"

[Setup]
AppId={{CA5BFAD3-452D-4355-A542-394534B8F732}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
VersionInfoVersion={#MyAppNumericVersion}.0
DefaultDirName={localappdata}\Programs\ClassicDrop
DefaultGroupName=ClassicDrop
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=ClassicDropSetup-v{#MyAppVersion}
SetupIconFile=..\ClassicDrop.ico
LicenseFile=..\LICENSE
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\ClassicDrop.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
; English, or Chinese when Windows is in Chinese (Inno matches the primary language, so Traditional Chinese too).
ShowLanguageDialog=no
LanguageDetectionMethod=uilanguage

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
; Not bundled with Inno Setup 6: the translation from issrc tag is-6_7_4, Files/Languages/Unofficial.
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Files of an older version that the new one no longer ships.
Type: filesandordirs; Name: "{app}\_internal"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Icons]
Name: "{autoprograms}\ClassicDrop"; Filename: "{app}\ClassicDrop.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\ClassicDrop"; Filename: "{app}\ClassicDrop.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\ClassicDrop.exe"; Description: "{cm:LaunchProgram,ClassicDrop}"; Flags: postinstall nowait
