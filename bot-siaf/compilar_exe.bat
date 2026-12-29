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
echo [1/3] Verificando dependencias y PyInstaller en .venv ...
".venv\Scripts\pip.exe" install -r requirements.txt pyinstaller
if errorlevel 1 goto :ERR_PYINSTALLER

echo.
echo [2/3] Generando dist\Gestor_OPP_SIAF.exe con instalador y actualizacion interna ...
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --noconsole --onefile --name Gestor_OPP_SIAF --icon=opp_icon.ico --add-data "gestor_opp_gui.py;." --add-data "gestor_opp_siaf.py;." --add-data "gestor_opp_updater.py;." --add-data "selectores_siaf.json;." --add-data "version.json;." --add-data "opp_icon.ico;." --collect-all pystray --collect-all playwright --collect-all truststore --hidden-import gestor_opp_gui --hidden-import gestor_opp_siaf --hidden-import gestor_opp_updater --hidden-import requests --hidden-import PIL --hidden-import PIL.Image --hidden-import PIL.ImageDraw --hidden-import tkinter --hidden-import tkinter.ttk --hidden-import tkinter.filedialog --hidden-import tkinter.messagebox --hidden-import winreg --hidden-import http.server --hidden-import socketserver --hidden-import urllib.request --hidden-import urllib.error --hidden-import ssl --hidden-import hashlib --hidden-import zipfile --hidden-import shutil --hidden-import subprocess --hidden-import threading --hidden-import queue --hidden-import base64 --hidden-import csv gestor_opp_launcher.py
if errorlevel 1 goto :ERR_BUILD

echo.
echo [3/3] Empaquetando dist\app_bundle.zip y generando dist\version.json ...
".venv\Scripts\python.exe" -c "import hashlib, json, zipfile; from pathlib import Path; dist=Path('dist'); files=['gestor_opp_gui.py','gestor_opp_siaf.py','gestor_opp_updater.py','selectores_siaf.json']; zpath=dist/'app_bundle.zip'; zf=zipfile.ZipFile(zpath,'w',zipfile.ZIP_DEFLATED); [zf.write(f, f) for f in files]; zf.close(); sha=lambda p: hashlib.sha256(p.read_bytes()).hexdigest(); exe=dist/'Gestor_OPP_SIAF.exe'; v=json.loads(Path('version.json').read_text(encoding='utf-8')); base='https://github.com/opresupuesto/opresupuesto.github.io/releases/download/desktop-latest'; v.update({'exe_url':f'{base}/Gestor_OPP_SIAF.exe','exe_sha256':sha(exe),'exe_size':exe.stat().st_size,'app_bundle_url':f'{base}/app_bundle.zip','app_bundle_sha256':sha(zpath),'app_bundle_size':zpath.stat().st_size}); (dist/'version.json').write_text(json.dumps(v,indent=2,ensure_ascii=False)+'\n',encoding='utf-8'); print('[OK] Artefactos generados en dist\\')"
if errorlevel 1 goto :ERR_BUILD

echo.
echo ======================================================================
echo   [OK] Ejecutable generado en: %CD%\dist\Gestor_OPP_SIAF.exe
echo   Artefactos de actualizacion: dist\app_bundle.zip y dist\version.json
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
