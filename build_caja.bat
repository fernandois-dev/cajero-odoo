@echo off
REM ==========================================================================
REM  Compila la app de caja y arma el instalador.
REM  Requisitos: uv  y  Inno Setup 6 (winget install JRSoftware.InnoSetup)
REM  Resultado:  dist\installer\CajaOdoo-Setup-<version>.exe
REM ==========================================================================
setlocal
cd /d "%~dp0"

for /f "usebackq delims=" %%v in (`uv run python -c "from caja_version import __version__;print(__version__)"`) do set VERSION=%%v
if "%VERSION%"=="" (
    echo [ERROR] No se pudo leer la version desde caja_version.py. ^(Esta instalado uv?^)
    goto :fail
)
echo.
echo === Caja Odoo %VERSION% ===

echo.
echo [1/4] Instalando dependencias...
uv sync --group dev || goto :fail

echo.
echo [2/4] Corriendo pruebas...
uv run pytest -q || goto :fail

echo.
echo [3/4] Compilando con PyInstaller...
if exist build rmdir /s /q build
if exist dist\Caja rmdir /s /q dist\Caja
uv run pyinstaller --noconfirm caja.spec || goto :fail

REM Configuracion inicial que lleva el instalador: tu .env si existe, si no el ejemplo.
if not exist dist\config mkdir dist\config
if exist .env (
    REM Nunca empaquetar credenciales: se quitan ODOO_USER y ODOO_PASSWORD si estuvieran.
    findstr /v /b /i /c:"ODOO_USER" /c:"ODOO_PASSWORD" .env > dist\config\.env
    echo     Configuracion inicial: .env ^(sin credenciales^)
) else (
    copy /y .env.example dist\config\.env >nul
    echo     Configuracion inicial: .env.example
)

echo.
echo [4/4] Armando el instalador...
set ISCC=
for %%p in ("%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe") do (
    if exist %%p set ISCC=%%p
)
if not defined ISCC (
    where iscc >nul 2>nul && set ISCC=iscc
)
if not defined ISCC (
    echo [ERROR] No encontre Inno Setup 6. Instalalo con:  winget install JRSoftware.InnoSetup
    echo         La app compilada igual quedo en dist\Caja\Caja.exe
    goto :fail
)
%ISCC% /Q /DAppVersion=%VERSION% installer\caja.iss || goto :fail

echo.
echo Listo:  dist\installer\CajaOdoo-Setup-%VERSION%.exe
endlocal
exit /b 0

:fail
echo.
echo *** La compilacion fallo. Revisa los mensajes de arriba. ***
endlocal
exit /b 1
