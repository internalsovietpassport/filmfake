; Built by the GitHub workflow. GPU option appears only if the "gpu" folder exists.
#ifndef OutName
  #define OutName "Filmfake-Setup"
#endif
#define AppName "Filmfake"
#ifndef AppVer
  #define AppVer "1.0"
#endif
#ifexist "..\gpu\cupy\__init__.py"
  #define HAVEGPU
#endif

[Setup]
AppName={#AppName}
AppVersion={#AppVer}
DefaultDirName={localappdata}\Programs\{#AppName}
PrivilegesRequired=lowest
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputBaseFilename={#OutName}
OutputDir=..\out
Compression=lzma2/ultra
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern

[Components]
Name: "main"; Description: "Filmfake"; Flags: fixed
#ifdef HAVEGPU
Name: "gpu"; Description: "NVIDIA GPU acceleration (needs an NVIDIA card, driver 527.41 or newer; adds several hundred MB)"
#endif

[Files]
Source: "..\dist\Filmfake\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion; Components: main
#ifdef HAVEGPU
Source: "..\gpu\*"; DestDir: "{app}\gpu"; Flags: recursesubdirs ignoreversion; Components: gpu
#endif

[Tasks]
Name: "desktopicon"; Description: "Desktop shortcut"

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\Filmfake.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\Filmfake.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Filmfake.exe"; Description: "Start Filmfake"; Flags: nowait postinstall skipifsilent
