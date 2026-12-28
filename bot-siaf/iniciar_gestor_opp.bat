@echo off
chcp 65001 >nul
title Gestor OPP - Aplicativo Local SIAF
cd /d "%~dp0"

set "SETUP_ONLY=0"
set "CLI_MODE=0"
if /I "%~1"=="--setup-only" set "SETUP_ONLY=1"
if /I "%~1"=="--cli" set "CLI_MODE=1"
if /I "%~1"=="--calibrar" set "CLI_MODE=1"

echo ======================================================================
echo   GESTOR OPP - APLICATIVO LOCAL SIAF PARA WINDOWS
echo ======================================================================
echo.

REM 1. Crear carpetas locales de trabajo si no existen
if not exist "datos\cola_notas" mkdir "datos\cola_notas"
if not exist "datos\reportes_siaf\gastos" mkdir "datos\reportes_siaf\gastos"
if not exist "datos\reportes_siaf\ingresos" mkdir "datos\reportes_siaf\ingresos"
if not exist "datos\reportes_siaf\marco_presupuestal" mkdir "datos\reportes_siaf\marco_presupuestal"
if not exist "datos\reportes_siaf\ejecucion_ccp" mkdir "datos\reportes_siaf\ejecucion_ccp"
if not exist "logs" mkdir "logs"

echo [OK] Carpetas locales verificadas en: %CD%
echo.

:CHECK_PYTHON
set "PY_CMD="
set "PY_ARGS="

python --version >nul 2>&1
if not errorlevel 1 goto :USE_PYTHON

py -3 --version >nul 2>&1
if not errorlevel 1 goto :USE_PY_LAUNCHER

if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" goto :USE_LOCAL_PY312

goto :TRY_WINGET

:USE_PYTHON
set "PY_CMD=python"
set "PY_ARGS="
goto :INSTALL_VENV

:USE_PY_LAUNCHER
set "PY_CMD=py"
set "PY_ARGS=-3"
goto :INSTALL_VENV

:USE_LOCAL_PY312
set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
set "PY_ARGS="
goto :INSTALL_VENV

:TRY_WINGET
echo [AVISO] No se detecto Python 3 instalado en este equipo.
echo Intentando instalar Python 3.12 automaticamente mediante winget...
echo.

where winget >nul 2>&1
if errorlevel 1 goto :MANUAL_PYTHON

winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 goto :MANUAL_PYTHON

echo.
echo [OK] Python 3.12 instalado correctamente. Verificando acceso...

if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" goto :USE_LOCAL_PY312

py -3 --version >nul 2>&1
if not errorlevel 1 goto :USE_PY_LAUNCHER

python --version >nul 2>&1
if not errorlevel 1 goto :USE_PYTHON

echo.
echo [INFO] Python 3.12 se instalo correctamente.
echo Cierre esta ventana y vuelva a abrir Gestor_OPP_SIAF.vbs para cargar el nuevo PATH.
goto :END_PAUSE

:MANUAL_PYTHON
echo.
echo [ATENCION] No se pudo instalar Python automaticamente mediante winget.
echo Se abrira la pagina oficial de descarga de Python para Windows.
echo.
echo Siga estos pasos:
echo   1. Descargue e instale Python 3.12 - Windows installer 64-bit.
echo   2. En la primera pantalla del instalador MARQUE la casilla:
echo      "Add python.exe to PATH"
echo   3. Al finalizar la instalacion haga doble clic nuevamente en Gestor_OPP_SIAF.vbs.
echo.
start "" "https://www.python.org/downloads/windows/"
goto :ERROR_EXIT

:INSTALL_VENV
echo [OK] Python detectado: %PY_CMD% %PY_ARGS%
echo.

if exist ".venv\Scripts\python.exe" goto :INSTALL_DEPS

echo [1/3] Creando entorno virtual local .venv ...
"%PY_CMD%" %PY_ARGS% -m venv .venv
if errorlevel 1 goto :ERR_VENV

:INSTALL_DEPS
echo [2/3] Verificando e instalando librerias de requirements.txt ...
".venv\Scripts\pip.exe" install -r requirements.txt
if errorlevel 1 goto :ERR_DEPS

:INSTALL_CHROMIUM
if exist ".venv\.chromium_ok" goto :AFTER_SETUP

echo.
echo [3/3] Descargando navegador Chromium para Playwright - solo la primera vez ...
".venv\Scripts\playwright.exe" install chromium
if errorlevel 1 goto :ERR_CHROMIUM
echo ok>".venv\.chromium_ok"

:AFTER_SETUP
if "%SETUP_ONLY%"=="1" exit /b 0
if "%CLI_MODE%"=="1" goto :RUN_CLI

echo.
echo Iniciando Aplicativo de Escritorio Gestor OPP SIAF sin consola CMD...
start "" ".venv\Scripts\pythonw.exe" gestor_opp_gui.py
exit /b 0

:RUN_CLI
echo.
echo Iniciando modo consola / calibracion de Gestor OPP SIAF...
echo.
".venv\Scripts\python.exe" gestor_opp_siaf.py %*
goto :END_PAUSE

:ERR_VENV
echo [ERROR] No se pudo crear el entorno virtual .venv.
goto :ERROR_EXIT

:ERR_DEPS
echo [ERROR] Fallo la instalacion de requirements.txt. Verifique su conexion a internet.
goto :ERROR_EXIT

:ERR_CHROMIUM
echo [ERROR] No se pudo instalar Chromium mediante Playwright. Verifique su conexion a internet.
goto :ERROR_EXIT

:END_PAUSE
echo.
echo Ejecucion finalizada.
pause
exit /b 0

:ERROR_EXIT
echo.
pause
exit /b 1
