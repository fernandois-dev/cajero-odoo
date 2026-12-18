; Instalador de la app de caja (Inno Setup 6).
; Lo compila build_caja.bat:  ISCC.exe /DAppVersion=x.y.z installer\caja.iss
;
; Se instala por usuario (no pide administrador) en %LOCALAPPDATA%\Programs\Caja Odoo.
; La configuración queda en %LOCALAPPDATA%\CajeroOdoo\.env y NO se pisa al actualizar.

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{6B1E3C1A-4F2D-4E8B-9C57-CA7A0D00D0B1}
AppName=Caja Odoo
AppVersion={#AppVersion}
AppPublisher=Empresas La Loba
DefaultDirName={localappdata}\Programs\Caja Odoo
DefaultGroupName=Caja Odoo
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=CajaOdoo-Setup-{#AppVersion}
SetupIconFile=..\assets\caja.ico
UninstallDisplayIcon={app}\Caja.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "desktopicon"; Description: "Crear acceso directo en el escritorio"; GroupDescription: "Accesos directos:"
Name: "startup"; Description: "Abrir la caja al iniciar Windows"; GroupDescription: "Inicio:"; Flags: unchecked

[Files]
Source: "..\dist\Caja\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Configuración inicial: solo si el equipo aún no tiene una.
Source: "..\dist\config\.env"; DestDir: "{localappdata}\CajeroOdoo"; Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\Caja Odoo"; Filename: "{app}\Caja.exe"
Name: "{group}\Configuración de la caja"; Filename: "notepad.exe"; Parameters: """{localappdata}\CajeroOdoo\.env"""
Name: "{group}\Desinstalar Caja Odoo"; Filename: "{uninstallexe}"
Name: "{userdesktop}\Caja Odoo"; Filename: "{app}\Caja.exe"; Tasks: desktopicon
Name: "{userstartup}\Caja Odoo"; Filename: "{app}\Caja.exe"; Tasks: startup

[Run]
Filename: "{app}\Caja.exe"; Description: "Abrir Caja Odoo"; Flags: nowait postinstall skipifsilent
; Actualización automática (la app lanza el Setup con /VERYSILENT): volver a abrir la caja.
Filename: "{app}\Caja.exe"; Flags: nowait; Check: WizardSilent
