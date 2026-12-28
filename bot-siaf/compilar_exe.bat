@echo off
chcp 65001 >nul
title Gestor OPP - Compilar Ejecutable Independiente Windows
cd /d "%~dp0"

echo ======================================================================
echo   GESTOR OPP - COMPILADOR DE EJECUTABLE WINDOWS (.EXE)
echo ======================================================================
echo.

if not exist ".venv\Scripts\python.exe" goto :RUN_SETUP
goto :INSTALL_PYINSTALLER

:RUN_SETUP
echo [INFO] Entorno virtual no encontrado. Ejecutando instalacion inicial...
call "%~dp0iniciar_gestor_opp.bat" --setup-only
if errorlevel 1 goto :ERR_SETUP

:INSTALL_PYINSTALLER
echo [1/2] Verificando dependencias y PyInstaller en .venv ...
".venv\Scripts\pip.exe" install -r requirements.txt pyinstaller
if errorlevel 1 goto :ERR_PYINSTALLER

echo.
echo [2/2] Generando dist\Gestor_OPP_SIAF.exe con icono y bandeja del sistema ...
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --noconsole --onefile --name Gestor_OPP_SIAF --icon=opp_icon.ico --add-data "selectores_siaf.json;." --add-data "opp_icon.ico;." --hidden-import gestor_opp_siaf --collect-all pystray --collect-all playwright gestor_opp_gui.py
if errorlevel 1 goto :ERR_BUILD

echo.
echo ======================================================================
echo   [OK] Ejecutable generado en: %CD%\dist\Gestor_OPP_SIAF.exe
echo   Ejecutelo directamente. Se alojara en Iconos ocultos de Windows.
echo ======================================================================
echo.
pause
exit /b 0

:ERR_SETUP
echo [ERROR] No se pudo completar la configuracion del entorno .venv.
pause
exit /b 1

:ERR_PYINSTALLER
echo [ERROR] No se pudo instalar PyInstaller. Verifique su conexion a internet.
pause
exit /b 1

:ERR_BUILD
echo [ERROR] Fallo la compilacion del ejecutable con PyInstaller.
pause
exit /b 1
