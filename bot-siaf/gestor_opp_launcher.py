#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GESTOR OPP — LANZADOR, INSTALADOR Y AUTO-REEMPLAZO (PUNTO DE ENTRADA .EXE)
==========================================================================
Compilado por PyInstaller como Gestor_OPP_SIAF.exe:
  - Caso A (Primera vez en una PC nueva): muestra el asistente compacto
    'Instalar Gestor OPP SIAF' con ruta configurable (por defecto C:\\Gestor_OPP_SIAF\\,
    con respaldo automático en %LOCALAPPDATA%\\Gestor_OPP_SIAF\\), acceso directo en
    el Escritorio e inicio opcional con Windows.
  - Caso B (Re-descarga manual desde Descargas\\ u otra carpeta): solicita cierre
    limpio de la instancia activa vía POST /api/salir con X-Local-Token, reemplaza
    el ejecutable en la ruta instalada, actualiza app\\ si la versión embebida es
    mayor o igual, conserva intactos config.json, datos\\ y logs\\, y relanza.
  - Caso C (Ejecución normal desde <install_dir>\\Gestor_OPP_SIAF.exe): garantiza
    integridad de app\\, exporta GESTOR_OPP_INSTALL_DIR / GESTOR_OPP_DATA_DIR /
    GESTOR_OPP_CORE_VERSION, carga dinámicamente app\\gestor_opp_gui.py y aplica
    rollback automático desde app_backup\\ o copia embebida si ocurre un fallo al
    iniciar.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

# Garantizar resolución del módulo updater tanto empaquetado como en script
if getattr(sys, "frozen", False):
    _MEIPASS_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if str(_MEIPASS_DIR) not in sys.path:
        sys.path.insert(0, str(_MEIPASS_DIR))
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))

import gestor_opp_updater as updater  # noqa: E402

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox
except ImportError:
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None  # type: ignore[assignment]

AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "GestorOPPSIAF"
SHORTCUT_NAME = "Gestor OPP SIAF.lnk"
BRIDGE_BASE_URL = "http://127.0.0.1:8765"

NAVY_HEADER = "#0F2D5C"
NAVY_HOVER = "#173D7A"
GOLD_ACCENT = "#E5B83B"
SURFACE_BG = "#F4F6F9"
CARD_BG = "#FFFFFF"
BORDER_COLOR = "#D8E0EB"
TEXT_DARK = "#0F172A"
TEXT_MUTED = "#475569"


def _get_bundled_dir() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _ensure_data_dirs(data_dir: Path) -> None:
    for sub in (
        Path("datos") / "cola_notas",
        Path("datos") / "reportes_siaf" / "gastos",
        Path("datos") / "reportes_siaf" / "ingresos",
        Path("datos") / "reportes_siaf" / "marco_presupuestal",
        Path("datos") / "reportes_siaf" / "ejecucion_ccp",
        Path("logs"),
    ):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)


def _extract_bundled_app(install_dir: Path, backup_existing: bool = True) -> None:
    """Extrae los archivos de lógica actualizable desde el paquete embebido hacia <install_dir>\\app\\."""
    bundled = _get_bundled_dir()
    app_dir = install_dir / "app"
    backup_dir = install_dir / "app_backup"

    if backup_existing and app_dir.exists():
        tmp_bk = install_dir / f".app_backup_tmp_{os.getpid()}"
        if tmp_bk.exists():
            shutil.rmtree(tmp_bk, ignore_errors=True)
        try:
            shutil.copytree(str(app_dir), str(tmp_bk))
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            os.replace(str(tmp_bk), str(backup_dir))
        except Exception:
            if tmp_bk.exists():
                shutil.rmtree(tmp_bk, ignore_errors=True)

    app_dir.mkdir(parents=True, exist_ok=True)
    for fname in updater.ALLOWED_APP_FILES:
        src = bundled / fname
        if src.exists():
            shutil.copy2(str(src), str(app_dir / fname))

    ver_src = bundled / updater.VERSION_FILENAME
    if ver_src.exists():
        try:
            shutil.copy2(str(ver_src), str(app_dir / updater.VERSION_FILENAME))
        except OSError:
            pass

    ico_src = bundled / "opp_icon.ico"
    if ico_src.exists():
        try:
            shutil.copy2(str(ico_src), str(install_dir / "opp_icon.ico"))
        except OSError:
            pass


def _get_desktop_dir() -> Path:
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    "[Environment]::GetFolderPath('Desktop')",
                ],
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            out = (proc.stdout or "").strip()
            if out and Path(out).exists():
                return Path(out)
        except Exception:
            pass
    return Path.home() / "Desktop"


def _desktop_shortcut_path() -> Path:
    return _get_desktop_dir() / SHORTCUT_NAME


def _create_desktop_shortcut(target_exe: Path, icon_path: Optional[Path] = None) -> bool:
    """Crea o actualiza el acceso directo del Escritorio usando PowerShell + WScript.Shell."""
    if sys.platform != "win32":
        return False
    lnk_path = _desktop_shortcut_path()
    icon_str = str(icon_path) if (icon_path is not None and icon_path.exists()) else f"{target_exe},0"

    def _ps_esc(s: str) -> str:
        return s.replace("'", "''")

    ps_script = (
        "$WshShell = New-Object -ComObject WScript.Shell; "
        f"$Shortcut = $WshShell.CreateShortcut('{_ps_esc(str(lnk_path))}'); "
        f"$Shortcut.TargetPath = '{_ps_esc(str(target_exe))}'; "
        f"$Shortcut.WorkingDirectory = '{_ps_esc(str(target_exe.parent))}'; "
        f"$Shortcut.IconLocation = '{_ps_esc(icon_str)}'; "
        "$Shortcut.Description = 'Gestor OPP — Aplicativo Local SIAF'; "
        "$Shortcut.Save();"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        return proc.returncode == 0 and lnk_path.exists()
    except Exception:
        return False


def _is_windows_autostart_enabled() -> bool:
    if winreg is None or sys.platform != "win32":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(str(val or "").strip())
    except OSError:
        return False


def _set_windows_autostart(target_exe: Path, enable: bool) -> bool:
    if winreg is None or sys.platform != "win32":
        return False
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH) as key:
            if enable:
                cmd = f'"{target_exe}" --oculto'
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def _local_http_opener() -> urllib.request.OpenerDirector:
    """Opener sin proxy para llamadas locales a 127.0.0.1."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_bridge_alive() -> bool:
    try:
        opener = _local_http_opener()
        req = urllib.request.Request(f"{BRIDGE_BASE_URL}/api/health", method="GET")
        with opener.open(req, timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _request_clean_shutdown(install_dir: Path, timeout_sec: float = 10.0) -> bool:
    """
    Solicita apagado limpio a la instancia activa mediante POST /api/salir con
    X-Local-Token leído desde <install_dir>\\.instance_token.
    """
    if not _is_bridge_alive():
        return True

    token = updater.read_instance_token(install_dir)
    if token:
        try:
            opener = _local_http_opener()
            req = urllib.request.Request(
                f"{BRIDGE_BASE_URL}/api/salir",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "X-Local-Token": token,
                },
                method="POST",
            )
            with opener.open(req, timeout=2.5):
                pass
        except Exception:
            pass

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not _is_bridge_alive():
            time.sleep(0.5)
            return True
        time.sleep(0.35)
    return not _is_bridge_alive()


def _launch_detached_exe(target_exe: Path, extra_args: Optional[List[str]] = None) -> None:
    cmd = [str(target_exe)] + list(extra_args or [])
    kwargs: Dict[str, Any] = {"cwd": str(target_exe.parent), "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen(cmd, **kwargs)


def _detect_existing_install() -> Optional[Path]:
    ptr = updater.read_install_path_pointer()
    if ptr is not None and (ptr / updater.EXE_FILENAME).exists():
        return ptr.resolve()
    if sys.platform == "win32" and (updater.DEFAULT_INSTALL_DIR_WIN / updater.EXE_FILENAME).exists():
        return updater.DEFAULT_INSTALL_DIR_WIN.resolve()
    fallback_dir = updater.get_local_appdata_dir()
    if (fallback_dir / updater.EXE_FILENAME).exists():
        return fallback_dir.resolve()
    return None


def _run_first_time_installer_ui(current_exe: Path, forwarded_args: List[str]) -> int:
    """
    Caso A — Primera vez en una PC nueva: abre el asistente compacto institucional
    'Instalar Gestor OPP SIAF' y realiza la instalación en la ruta elegida.
    """
    default_dir = updater.get_default_install_dir()
    bundled_meta = updater.read_bundled_version_metadata([_get_bundled_dir()])
    bundled_ver = str(bundled_meta.get("app_version") or updater.DEFAULT_APP_VERSION)
    bundled_core = str(bundled_meta.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION)

    if tk is None:
        # Respaldo silencioso sin Tkinter
        return _perform_fresh_install(
            current_exe=current_exe,
            install_dir=default_dir,
            create_shortcut=True,
            enable_autostart=False,
            bundled_meta=bundled_meta,
            forwarded_args=forwarded_args,
        )

    root = tk.Tk()
    root.title("Instalar Gestor OPP SIAF")
    root.configure(bg=SURFACE_BG)
    root.resizable(False, False)

    win_w, win_h = 540, 345
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{(sh - win_h) // 2}")

    ico_path = _get_bundled_dir() / "opp_icon.ico"
    if ico_path.exists() and sys.platform == "win32":
        try:
            root.iconbitmap(str(ico_path))
        except Exception:
            pass

    # Cabecera institucional
    header = tk.Frame(root, bg=NAVY_HEADER, height=64)
    header.pack(fill=tk.X)
    header.pack_propagate(False)
    hdr_in = tk.Frame(header, bg=NAVY_HEADER)
    hdr_in.pack(fill=tk.BOTH, expand=True, padx=18, pady=10)
    tk.Label(
        hdr_in,
        text="Instalar Gestor OPP SIAF",
        font=("Segoe UI", 13, "bold"),
        bg=NAVY_HEADER,
        fg="#FFFFFF",
    ).pack(anchor=tk.W)
    tk.Label(
        hdr_in,
        text=f"Aplicativo de escritorio Windows · v{bundled_ver} (actualización interna automática)",
        font=("Segoe UI", 8),
        bg=NAVY_HEADER,
        fg="#CBD5E1",
    ).pack(anchor=tk.W)

    tk.Frame(root, bg=GOLD_ACCENT, height=3).pack(fill=tk.X)

    body = tk.Frame(root, bg=SURFACE_BG)
    body.pack(fill=tk.BOTH, expand=True, padx=18, pady=14)

    card = tk.Frame(body, bg=CARD_BG, highlightbackground=BORDER_COLOR, highlightthickness=1)
    card.pack(fill=tk.BOTH, expand=True)
    card_in = tk.Frame(card, bg=CARD_BG)
    card_in.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

    tk.Label(
        card_in,
        text="Carpeta de instalación fija:",
        font=("Segoe UI", 9, "bold"),
        bg=CARD_BG,
        fg=NAVY_HEADER,
    ).pack(anchor=tk.W)

    path_row = tk.Frame(card_in, bg=CARD_BG)
    path_row.pack(fill=tk.X, pady=(4, 4))

    path_var = tk.StringVar(value=str(default_dir))
    entry_path = tk.Entry(
        path_row,
        textvariable=path_var,
        font=("Segoe UI", 9),
        relief=tk.SOLID,
        bd=1,
    )
    entry_path.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4)

    def _browse_dir() -> None:
        chosen = filedialog.askdirectory(
            title="Seleccionar carpeta de instalación de Gestor OPP SIAF",
            initialdir=path_var.get() or str(default_dir),
            parent=root,
        )
        if chosen:
            p = Path(chosen)
            if p.name.lower() != "gestor_opp_siaf":
                p = p / "Gestor_OPP_SIAF"
            path_var.set(str(p))

    tk.Button(
        path_row,
        text="Cambiar...",
        font=("Segoe UI", 9, "bold"),
        bg="#E8EFF7",
        fg=NAVY_HEADER,
        activebackground="#DCE7F4",
        relief=tk.FLAT,
        padx=12,
        pady=5,
        cursor="hand2",
        command=_browse_dir,
    ).pack(side=tk.RIGHT, padx=(8, 0))

    tk.Label(
        card_in,
        text="Tus reportes SIAF, lotes y logs se conservarán intactos en datos\\ y logs\\ al actualizar.",
        font=("Segoe UI", 8),
        bg=CARD_BG,
        fg=TEXT_MUTED,
    ).pack(anchor=tk.W, pady=(0, 10))

    shortcut_var = tk.BooleanVar(value=True)
    tk.Checkbutton(
        card_in,
        text="Crear acceso directo en el Escritorio",
        variable=shortcut_var,
        bg=CARD_BG,
        fg=TEXT_DARK,
        activebackground=CARD_BG,
        font=("Segoe UI", 9, "bold"),
        cursor="hand2",
    ).pack(anchor=tk.W, pady=2)

    autostart_var = tk.BooleanVar(value=False)
    tk.Checkbutton(
        card_in,
        text="Iniciar con Windows (en íconos ocultos)",
        variable=autostart_var,
        bg=CARD_BG,
        fg=TEXT_DARK,
        activebackground=CARD_BG,
        font=("Segoe UI", 9),
        cursor="hand2",
    ).pack(anchor=tk.W, pady=2)

    result_code = {"code": 0}

    def _on_install() -> None:
        raw_target = path_var.get().strip().strip('"')
        if not raw_target:
            messagebox.showwarning("Ruta requerida", "Indica una carpeta de instalación válida.", parent=root)
            return
        target_dir = Path(raw_target)
        if not updater.is_dir_writable(target_dir):
            fallback = updater.get_local_appdata_dir()
            if messagebox.askyesno(
                "Sin permisos de escritura",
                f"No hay permisos de escritura en:\n{target_dir}\n\n"
                f"¿Deseas instalar en la carpeta de usuario recomendada?\n{fallback}",
                parent=root,
            ):
                target_dir = fallback
                path_var.set(str(fallback))
            else:
                return

        try:
            code = _perform_fresh_install(
                current_exe=current_exe,
                install_dir=target_dir,
                create_shortcut=bool(shortcut_var.get()),
                enable_autostart=bool(autostart_var.get()),
                bundled_meta=bundled_meta,
                forwarded_args=forwarded_args,
            )
            result_code["code"] = code
            root.destroy()
        except Exception as exc:
            messagebox.showerror(
                "Error de instalación",
                f"No se pudo completar la instalación en {target_dir}:\n\n{exc}",
                parent=root,
            )

    def _on_cancel() -> None:
        result_code["code"] = 0
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_cancel)

    btn_row = tk.Frame(body, bg=SURFACE_BG)
    btn_row.pack(fill=tk.X, pady=(12, 0))

    tk.Button(
        btn_row,
        text="Cancelar",
        font=("Segoe UI", 9),
        bg="#E2E8F0",
        fg=TEXT_DARK,
        relief=tk.FLAT,
        padx=14,
        pady=7,
        cursor="hand2",
        command=_on_cancel,
    ).pack(side=tk.RIGHT, padx=(8, 0))

    tk.Button(
        btn_row,
        text="Instalar y abrir",
        font=("Segoe UI", 9, "bold"),
        bg=NAVY_HEADER,
        fg="#FFFFFF",
        activebackground=NAVY_HOVER,
        activeforeground="#FFFFFF",
        relief=tk.FLAT,
        padx=18,
        pady=7,
        cursor="hand2",
        command=_on_install,
    ).pack(side=tk.RIGHT)

    root.lift()
    root.focus_force()
    root.mainloop()
    return result_code["code"]


def _perform_fresh_install(
    current_exe: Path,
    install_dir: Path,
    create_shortcut: bool,
    enable_autostart: bool,
    bundled_meta: Dict[str, Any],
    forwarded_args: List[str],
) -> int:
    install_dir = install_dir.resolve()
    install_dir.mkdir(parents=True, exist_ok=True)
    _ensure_data_dirs(install_dir)

    target_exe = install_dir / updater.EXE_FILENAME
    if current_exe.resolve() != target_exe.resolve():
        shutil.copy2(str(current_exe), str(target_exe))

    _extract_bundled_app(install_dir, backup_existing=False)
    updater.ensure_instance_token(install_dir)

    cfg = {
        "install_dir": str(install_dir),
        "data_dir": str(install_dir),
        "update_manifest_url": str(
            bundled_meta.get("update_manifest_url_default") or updater.DEFAULT_MANIFEST_URL
        ).strip(),
        "installed_app_version": str(
            bundled_meta.get("app_version") or updater.DEFAULT_APP_VERSION
        ).strip(),
        "core_exe_version": str(
            bundled_meta.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION
        ).strip(),
        "auto_check_updates": True,
    }
    updater.save_config(install_dir, cfg)
    updater.save_install_path_pointer(install_dir)

    if create_shortcut:
        _create_desktop_shortcut(target_exe, install_dir / "opp_icon.ico")
    if enable_autostart:
        _set_windows_autostart(target_exe, True)

    _launch_detached_exe(target_exe, forwarded_args)
    return 0


def _perform_manual_redownload_replace(
    current_exe: Path,
    install_dir: Path,
    forwarded_args: List[str],
) -> int:
    """
    Caso B — Re-descarga manual: cierra limpiamente la instancia activa, reemplaza
    <install_dir>\\Gestor_OPP_SIAF.exe, actualiza app\\ si la versión embebida es
    mayor o igual, conserva config.json/datos/logs y relanza.
    """
    install_dir = install_dir.resolve()
    target_exe = install_dir / updater.EXE_FILENAME
    bundled_meta = updater.read_bundled_version_metadata([_get_bundled_dir()])
    bundled_app_ver = str(bundled_meta.get("app_version") or updater.DEFAULT_APP_VERSION).strip()
    bundled_core_ver = str(bundled_meta.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION).strip()

    # 1) Solicitar apagado limpio de instancia activa
    _request_clean_shutdown(install_dir, timeout_sec=10.0)

    # 2) Preservar config.json y actualizar app\ solo si versión embebida >= instalada
    cfg = updater.read_config(install_dir)
    current_app_ver = str(cfg.get("installed_app_version") or updater.DEFAULT_APP_VERSION)
    if updater.parse_semver(bundled_app_ver) >= updater.parse_semver(current_app_ver):
        _extract_bundled_app(install_dir, backup_existing=True)
        cfg["installed_app_version"] = bundled_app_ver
    cfg["core_exe_version"] = bundled_core_ver
    cfg["install_dir"] = str(install_dir)
    updater.save_config(install_dir, cfg)
    updater.save_install_path_pointer(install_dir)
    updater.ensure_instance_token(install_dir)
    _ensure_data_dirs(Path(str(cfg.get("data_dir") or install_dir)))

    # 3) Actualizar acceso directo si existía y autostart si estaba activo
    if _desktop_shortcut_path().exists():
        _create_desktop_shortcut(target_exe, install_dir / "opp_icon.ico")
    if _is_windows_autostart_enabled():
        _set_windows_autostart(target_exe, True)

    relaunch_args = list(forwarded_args)
    if "--actualizado" not in relaunch_args:
        relaunch_args.append("--actualizado")

    # 4) Reemplazar ejecutable directamente (con reintentos) o mediante .cmd temporal si está bloqueado
    copied = False
    for _ in range(6):
        try:
            shutil.copy2(str(current_exe), str(target_exe))
            copied = True
            break
        except OSError:
            time.sleep(0.5)

    if copied:
        _launch_detached_exe(target_exe, relaunch_args)
        return 0

    # Si sigue bloqueado por la instancia anterior, delegar copia + relanzamiento a un .cmd temporal
    if sys.platform == "win32":
        tmp_dir = install_dir / ".update_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        staged_exe = tmp_dir / "Gestor_OPP_SIAF_new.exe"
        try:
            shutil.copy2(str(current_exe), str(staged_exe))
            cmd_content = updater.build_self_update_cmd_script(
                current_pid=os.getpid(),
                source_exe=staged_exe,
                target_exe=target_exe,
                cleanup_dir=tmp_dir,
                relaunch_args=relaunch_args,
            )
            cmd_path = Path(tempfile.gettempdir()) / "gestor_opp_manual_replace.cmd"
            cmd_path.write_bytes(cmd_content.encode("utf-8"))
            subprocess.Popen(
                ["cmd.exe", "/c", str(cmd_path)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                close_fds=True,
            )
            return 0
        except Exception as exc:
            if tk is not None and messagebox is not None:
                root = tk.Tk()
                root.withdraw()
                messagebox.showwarning(
                    "Cierra Gestor OPP SIAF para actualizar",
                    f"El ejecutable instalado en {target_exe} está en uso.\n\n"
                    "Cierra Gestor OPP SIAF desde los Íconos ocultos de Windows y vuelve a abrir "
                    f"el archivo descargado.\n\nDetalle: {exc}",
                )
                root.destroy()
            return 1

    return 1


def _run_normal_from_install_dir(install_dir: Path, forwarded_args: List[str]) -> int:
    """
    Caso C — Ejecución normal: garantiza integridad de app/, exporta variables de entorno,
    carga dinámicamente app/gestor_opp_gui.py y realiza rollback automático en caso de error.
    """
    install_dir = install_dir.resolve()
    install_dir.mkdir(parents=True, exist_ok=True)
    app_dir = install_dir / "app"
    bundled_dir = _get_bundled_dir()
    bundled_meta = updater.read_bundled_version_metadata([bundled_dir, install_dir, app_dir])
    core_ver = str(bundled_meta.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION).strip()

    # Garantizar que app/ exista y sea sintácticamente válido antes de arrancar
    app_ok = True
    try:
        updater._validate_app_dir_files(app_dir, updater.ALLOWED_APP_FILES)
    except Exception:
        app_ok = False

    if not app_ok:
        restored = updater.restore_app_from_backup(install_dir, fallback_bundled_dir=bundled_dir)
        if not restored:
            _extract_bundled_app(install_dir, backup_existing=False)

    os.environ["GESTOR_OPP_INSTALL_DIR"] = str(install_dir)
    os.environ["GESTOR_OPP_CORE_VERSION"] = core_ver

    cfg = updater.read_config(install_dir)
    cfg["install_dir"] = str(install_dir)
    if updater.parse_semver(core_ver) > updater.parse_semver(cfg.get("core_exe_version")):
        cfg["core_exe_version"] = core_ver
    data_dir = Path(str(cfg.get("data_dir") or install_dir))
    _ensure_data_dirs(data_dir)
    os.environ["GESTOR_OPP_DATA_DIR"] = str(data_dir)

    if not (install_dir / updater.CONFIG_FILENAME).exists():
        updater.save_config(install_dir, cfg)
    if getattr(sys, "frozen", False):
        try:
            updater.save_install_path_pointer(install_dir)
        except OSError:
            pass
    updater.ensure_instance_token(install_dir)

    def _import_and_run() -> int:
        app_dir_str = str(app_dir)
        if app_dir_str in sys.path:
            sys.path.remove(app_dir_str)
        sys.path.insert(0, app_dir_str)

        for mod_name in ("gestor_opp_gui", "gestor_opp_siaf", "gestor_opp_updater"):
            sys.modules.pop(mod_name, None)

        gui_mod = importlib.import_module("gestor_opp_gui")
        return int(gui_mod.main(forwarded_args) or 0)

    try:
        return _import_and_run()
    except Exception as first_exc:
        print(f"[ERROR] Fallo al iniciar desde app\\ ({first_exc}). Ejecutando rollback automático...")
        rolled_back = updater.restore_app_from_backup(install_dir, fallback_bundled_dir=bundled_dir)
        if not rolled_back:
            _extract_bundled_app(install_dir, backup_existing=False)
        return _import_and_run()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--sin-instalar", action="store_true")
    known, remaining = parser.parse_known_args(argv)

    is_frozen = bool(getattr(sys, "frozen", False))

    if not is_frozen or known.sin_instalar:
        # Ejecución directa para desarrollo o modo portable explícito
        if is_frozen:
            return _run_normal_from_install_dir(Path(sys.executable).resolve().parent, remaining)
        # Modo script local: arrancar gestor_opp_gui directamente
        gui_mod = importlib.import_module("gestor_opp_gui")
        return int(gui_mod.main(remaining) or 0)

    current_exe = Path(sys.executable).resolve()
    existing_install = _detect_existing_install()

    # Caso C: ya está ejecutándose desde la ruta instalada
    if existing_install is not None and current_exe.parent.resolve() == existing_install.resolve():
        return _run_normal_from_install_dir(existing_install, remaining)

    # Caso B: existe instalación previa en otra carpeta -> reemplazo automático sin asistente
    if existing_install is not None:
        return _perform_manual_redownload_replace(current_exe, existing_install, remaining)

    # Si corre directamente desde C:\Gestor_OPP_SIAF aunque aún no había puntero, tratar como Caso C
    default_dir = updater.get_default_install_dir().resolve()
    if current_exe.parent.resolve() == default_dir:
        return _run_normal_from_install_dir(default_dir, remaining)

    # Caso A: primera vez en una PC nueva -> mostrar asistente de instalación
    return _run_first_time_installer_ui(current_exe, remaining)


if __name__ == "__main__":
    raise SystemExit(main())
