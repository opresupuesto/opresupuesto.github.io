#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GESTOR OPP — APLICATIVO DE ESCRITORIO SIAF (SIN CONSOLA CMD)
============================================================
Interfaz gráfica independiente en Python (tkinter + ttk) con:
  - Puente HTTP local universal en http://127.0.0.1:8765 (con CORS y
    Access-Control-Allow-Private-Network: true para conexión directa desde
    GitHub Pages HTTPS):
      * GET  /api/health -> estado del aplicativo y cola actual
      * POST /api/lote   -> recibe lote de notas + session_token en memoria,
                            carga la cola y trae la ventana al frente.
  - Pestaña 1: Registro de Notas SIAF (cola de notas, modo simulación --dry-run,
    barra de avance 0%-100% por etapa y visor de progreso en tiempo real).
  - Pestaña 2: Descarga de Reportes SIAF (Gastos, Ingresos, Marco Presupuestal
    y Ejecución CCP con barra de avance 0%-100%).
  - Diálogos gráficos claros (sin input() de consola) para el inicio de sesión
    presencial del analista en SIAF Operaciones en Línea.
  - Reutiliza 100% la lógica calibrada de las 4 etapas de gestor_opp_siaf.py.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hmac
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# Garantizar resolución de módulos tanto en ejecución directa como empaquetado PyInstaller
if getattr(sys, "frozen", False):
    _EXEC_DIR = Path(sys.executable).resolve().parent
    _BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", _EXEC_DIR))
    for _p in (str(_EXEC_DIR / "app"), str(_EXEC_DIR), str(_BUNDLE_DIR)):
        if _p not in sys.path:
            sys.path.insert(0, _p)
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))

import gestor_opp_siaf as siaf_core  # noqa: E402
import gestor_opp_updater as updater  # noqa: E402

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk
except ImportError:
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    scrolledtext = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]

try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    pystray = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None  # type: ignore[assignment]


BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 8765
APP_TITLE = "Gestor OPP — Aplicativo Local SIAF"
APP_VERSION = "2.1"
AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "GestorOPPSIAF"

NAVY_PRIMARY = "#0E2340"
NAVY_HOVER = "#17345E"
GOLD_ACCENT = "#E5B83B"
SURFACE_BG = "#F4F6F9"
CARD_BG = "#FFFFFF"
BORDER_COLOR = "#D8E0EB"
TEXT_DARK = "#0F172A"
TEXT_MUTED = "#475569"


# ============================================================================
# ICONO, INICIO CON WINDOWS (WINREG) Y DETECCIÓN DE INSTANCIA ÚNICA
# ============================================================================

def _resolve_icon_path() -> Optional[Path]:
    """Busca opp_icon.ico junto al ejecutable, en _MEIPASS o en la carpeta del script."""
    candidatos: List[Path] = []
    if getattr(sys, "frozen", False):
        candidatos.append(Path(sys.executable).resolve().parent / "opp_icon.ico")
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidatos.append(Path(meipass) / "opp_icon.ico")
    candidatos.append(Path(__file__).resolve().parent / "opp_icon.ico")
    for path in candidatos:
        if path.exists():
            return path
    return None


def _crear_icono_tray_pil(size: int = 64) -> Any:
    """
    Devuelve una imagen PIL para el ícono de la bandeja del sistema (Íconos ocultos).
    Si opp_icon.ico existe lo carga directamente; de lo contrario dibuja el emblema
    circular azul marino (#0F2D5C) con borde y letras doradas OPP (#E5B83B).
    """
    if Image is None:
        return None
    ico_path = _resolve_icon_path()
    if ico_path is not None:
        try:
            with Image.open(ico_path) as loaded:
                return loaded.convert("RGBA").resize((size, size))
        except Exception:
            pass

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(1, size // 32)
    draw.ellipse((pad, pad, size - pad - 1, size - pad - 1), fill="#0F2D5C")
    ring_pad = max(3, size // 12)
    ring_w = max(2, size // 18)
    draw.ellipse(
        (ring_pad, ring_pad, size - ring_pad - 1, size - ring_pad - 1),
        outline="#E5B83B",
        width=ring_w,
    )
    font = None
    try:
        font = ImageFont.truetype("arialbd.ttf", max(10, int(size * 0.28)))
    except Exception:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
    if font is not None:
        try:
            bbox = draw.textbbox((0, 0), "OPP", font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            draw.text(((size - tw) / 2, (size - th) / 2 - 1), "OPP", fill="#E5B83B", font=font)
        except Exception:
            draw.text((size * 0.2, size * 0.36), "OPP", fill="#E5B83B")
    return img


def _get_autostart_command() -> str:
    """Construye el comando para iniciar silenciosamente en Íconos ocultos con Windows."""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return f'"{exe_path}" --oculto'
    script_path = Path(__file__).resolve()
    py_exe = Path(sys.executable).resolve()
    pythonw = py_exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.exists() else py_exe
    return f'"{launcher}" "{script_path}" --oculto'


def is_windows_autostart_enabled() -> bool:
    """Consulta HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run para GestorOPPSIAF."""
    if winreg is None or sys.platform != "win32":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(str(val or "").strip())
    except OSError:
        return False


def set_windows_autostart(enabled: bool) -> Tuple[bool, str]:
    """Activa o desactiva el inicio automático de Gestor OPP SIAF con Windows (en íconos ocultos)."""
    if winreg is None or sys.platform != "win32":
        return False, "El inicio automático con Windows solo está disponible en Windows."
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            AUTOSTART_REG_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            if enabled:
                cmd = _get_autostart_command()
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                return True, "Inicio automático con Windows activado (en íconos ocultos)."
            try:
                winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                pass
            return True, "Inicio automático con Windows desactivado."
    except OSError as exc:
        return False, f"No se pudo actualizar el inicio con Windows: {exc}"


def _notificar_instancia_existente(oculto: bool = False) -> bool:
    """
    Control de instancia única: verifica si ya existe una instancia escuchando en
    http://127.0.0.1:8765/api/health. Si existe y no se invocó con --oculto, envía
    POST /api/mostrar para restaurar su ventana y retorna True para salir sin duplicar.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    health_url = f"http://{BRIDGE_HOST}:{BRIDGE_PORT}/api/health"
    try:
        req = urllib.request.Request(health_url, method="GET")
        with opener.open(req, timeout=0.6) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8") or "{}")
            if not isinstance(data, dict) or not data.get("ok"):
                return False
    except Exception:
        return False

    if not oculto:
        try:
            show_url = f"http://{BRIDGE_HOST}:{BRIDGE_PORT}/api/mostrar"
            show_req = urllib.request.Request(
                show_url,
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(show_req, timeout=0.8):
                pass
        except Exception:
            pass
    return True


# ============================================================================
# GESTOR DE SESIÓN REUTILIZABLE DE NAVEGADOR SIAF WEB (CHROME / EDGE)
# ============================================================================

class SiafSessionManager:
    """
    Ejecuta operaciones de descarga en SIAF Web dentro de un hilo dedicado
    (requisito de Playwright sync_api), autocompletando credenciales en memoria
    cuando estén disponibles y cerrando automáticamente el navegador al terminar
    sin dejar sesiones abiertas ni reutilizarlas.
    """

    def __init__(self) -> None:
        self._tasks: "queue.Queue[Optional[Tuple[Callable[[Any], Any], Callable[[str], bool], str, str, Dict[str, Any], threading.Event]]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    def _ensure_worker_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="GestorOppSiafSession",
                daemon=True,
            )
            self._thread.start()

    def _close_browser_internal(self) -> None:
        for obj in (self._context, self._browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        self._page = None
        self._context = None
        self._browser = None

    def _open_fresh_page(
        self,
        login_prompt_cb: Callable[[str], bool],
        siaf_user: str = "",
        siaf_password: str = "",
    ) -> Any:
        if siaf_core.sync_playwright is None:
            raise RuntimeError(
                "Playwright no está instalado en este equipo. Ejecute iniciar_gestor_opp.bat."
            )

        self._close_browser_internal()
        if self._pw is None:
            self._pw = siaf_core.sync_playwright().start()

        self._browser = siaf_core.lanzar_navegador_siaf(self._pw, headless=False)
        self._context = self._browser.new_context(accept_downloads=True)
        self._page = self._context.new_page()
        print(f"[INFO] Abriendo SIAF Web para iniciar sesión: {siaf_core.DEFAULT_LOGIN_URL}")
        self._page.goto(siaf_core.DEFAULT_LOGIN_URL, wait_until="domcontentloaded")

        prefilled = False
        try:
            prefilled = siaf_core.autocompletar_login_siaf(self._page, siaf_user, siaf_password)
        except Exception as exc:
            print(f"[AVISO] No se pudo autocompletar el login SIAF: {exc}")

        if prefilled:
            msg_login = (
                "Se autocompletaron su usuario (DNI) y contraseña SIAF.\n\n"
                "Ingrese únicamente el código CAPTCHA e inicie sesión en SIAF Web; "
                "luego haga clic en Continuar para descargar el reporte automáticamente.\n\n"
                "El navegador se cerrará automáticamente al terminar."
            )
        else:
            msg_login = (
                "Inicie sesión en SIAF Web (usuario, clave y captcha) en la ventana del navegador "
                "y haga clic en Continuar para descargar el reporte automáticamente.\n\n"
                "El navegador se cerrará automáticamente al terminar."
            )

        ok_login = login_prompt_cb(msg_login)
        if not ok_login:
            self._close_browser_internal()
            raise RuntimeError("Operación cancelada por el usuario antes de iniciar sesión en SIAF Web.")

        return self._page

    def _worker_loop(self) -> None:
        while True:
            item = self._tasks.get()
            if item is None:
                self._close_browser_internal()
                if self._pw is not None:
                    try:
                        self._pw.stop()
                    except Exception:
                        pass
                    self._pw = None
                break

            task_fn, login_prompt_cb, siaf_user, siaf_password, holder, done_ev = item
            try:
                page = self._open_fresh_page(
                    login_prompt_cb,
                    siaf_user=siaf_user,
                    siaf_password=siaf_password,
                )
                holder["result"] = task_fn(page)
            except Exception as exc:
                holder["error"] = exc
            finally:
                # Cerrar siempre Chromium/Chrome/Edge al concluir la operación (sin reutilizar)
                self._close_browser_internal()
                done_ev.set()

    def run_with_page(
        self,
        task_fn: Callable[[Any], Any],
        login_prompt_cb: Callable[[str], bool],
        timeout: float = 300.0,
        siaf_user: str = "",
        siaf_password: str = "",
    ) -> Any:
        self._ensure_worker_thread()
        holder: Dict[str, Any] = {}
        done_ev = threading.Event()
        self._tasks.put((task_fn, login_prompt_cb, siaf_user, siaf_password, holder, done_ev))
        finished = done_ev.wait(timeout=timeout)
        if not finished:
            raise TimeoutError(
                "Tiempo de espera agotado al ejecutar la descarga en SIAF Web."
            )
        if "error" in holder:
            raise holder["error"]
        return holder.get("result")

    def close(self) -> None:
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            self._tasks.put(None)
            try:
                t.join(timeout=3.0)
            except Exception:
                pass


# ============================================================================
# ESTADO COMPARTIDO + PUENTE HTTP LOCAL UNIVERSAL (127.0.0.1:8765)
# ============================================================================

class BridgeState:
    """Mantiene la cola, el estado de actualización y el session_token únicamente en memoria RAM."""

    def __init__(
        self,
        install_dir: Optional[Path] = None,
        config: Optional[Dict[str, Any]] = None,
        instance_token: str = "",
    ) -> None:
        self.lock = threading.Lock()
        self.install_dir: Path = (
            Path(install_dir) if install_dir is not None else updater.resolve_runtime_install_dir()
        )
        self.config: Dict[str, Any] = (
            dict(config) if config is not None else updater.read_config(self.install_dir)
        )
        resolved_app_ver = updater.resolve_installed_app_version(
            self.install_dir, self.config, sync_config=True
        )
        self.instance_token: str = (
            instance_token or updater.ensure_instance_token(self.install_dir)
        )
        self.update_status: Dict[str, Any] = {
            "ok": False,
            "update_available": False,
            "mode": "none",
            "current_app_version": resolved_app_ver,
            "current_core_version": str(
                self.config.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION
            ),
            "latest_app_version": resolved_app_ver,
            "latest_core_version": str(
                self.config.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION
            ),
            "notes": "",
            "manifest": None,
        }
        self.notas: List[Dict[str, Any]] = []
        self.api_url: str = ""
        self.target_url: str = siaf_core.DEFAULT_LOGIN_URL
        self.session_token: str = ""
        self.siaf_user: str = ""
        self.siaf_password: str = ""
        self.busy: bool = False
        self.on_lote_received: Optional[Callable[[int], None]] = None
        self.on_show_requested: Optional[Callable[[], None]] = None
        self.on_download_reporte: Optional[
            Callable[[str, Optional[str], str, str], Tuple[int, Dict[str, Any]]]
        ] = None
        self.on_check_update: Optional[Callable[[], Dict[str, Any]]] = None
        self.on_apply_update: Optional[Callable[[], Tuple[int, Dict[str, Any]]]] = None
        self.on_shutdown_requested: Optional[Callable[[], None]] = None

    def set_config(self, cfg: Dict[str, Any]) -> None:
        with self.lock:
            self.config = dict(cfg)

    def set_update_status(self, status: Dict[str, Any]) -> None:
        with self.lock:
            self.update_status = dict(status)

    def get_health(self) -> Dict[str, Any]:
        with self.lock:
            cfg = self.config
            upd = self.update_status
            app_ver = updater.resolve_installed_app_version(
                self.install_dir, cfg, sync_config=True
            )
            core_ver = str(cfg.get("core_exe_version") or updater.DEFAULT_CORE_EXE_VERSION)
            return {
                "ok": True,
                "app": "Gestor OPP SIAF",
                "version": app_ver,
                "app_version": app_ver,
                "core_exe_version": core_ver,
                "install_dir": str(self.install_dir),
                "data_dir": str(cfg.get("data_dir") or self.install_dir),
                "busy": self.busy,
                "ocupado": self.busy,
                "queued": len(self.notas),
                "capabilities": ["lote", "descargar_reporte", "auto_update"],
                "update_available": bool(upd.get("update_available", False)),
                "latest_app_version": str(upd.get("latest_app_version") or app_ver),
                "update_mode": str(upd.get("mode") or "none"),
            }

    def verify_local_token(self, provided_token: str) -> bool:
        clean_provided = str(provided_token or "").strip()
        if not clean_provided:
            return False
        with self.lock:
            expected = self.instance_token
            inst_dir = self.install_dir
        if not expected:
            expected = updater.read_instance_token(inst_dir)
        if not expected:
            return False
        return hmac.compare_digest(clean_provided, expected)

    def trigger_show(self) -> None:
        with self.lock:
            cb = self.on_show_requested
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def trigger_shutdown(self) -> None:
        with self.lock:
            cb = self.on_shutdown_requested
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def run_check_update(self) -> Dict[str, Any]:
        with self.lock:
            cb = self.on_check_update
            cfg_copy = dict(self.config)
        if cb is not None:
            return cb()
        res = updater.check_for_updates(cfg_copy)
        self.set_update_status(res)
        return res

    def run_apply_update(self) -> Tuple[int, Dict[str, Any]]:
        with self.lock:
            if self.busy:
                return 409, {
                    "ok": False,
                    "error": "Gestor OPP SIAF está ocupado ejecutando una operación. Intenta al finalizar.",
                }
            cb = self.on_apply_update
        if cb is None:
            return 503, {
                "ok": False,
                "error": "El módulo de actualización interna no está disponible en este momento.",
            }
        return cb()

    def request_download_reporte(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        tipo = str(payload.get("tipo") or "G").strip().upper()
        if tipo not in ("G", "I"):
            return 400, {
                "ok": False,
                "error": f"Parámetro 'tipo' inválido: '{tipo}'. Use 'G' (Gasto) o 'I' (Ingreso).",
            }
        anio_raw = payload.get("anio")
        anio = str(anio_raw).strip() if anio_raw is not None and str(anio_raw).strip() else None
        req_siaf_user = str(payload.get("siaf_user") or "").strip()
        req_siaf_pwd = str(payload.get("siaf_password") or "")

        with self.lock:
            if req_siaf_user:
                self.siaf_user = req_siaf_user
            if req_siaf_pwd:
                self.siaf_password = req_siaf_pwd
            eff_user = req_siaf_user or self.siaf_user
            eff_pwd = req_siaf_pwd or self.siaf_password
            cb = self.on_download_reporte
        if cb is None:
            return 503, {
                "ok": False,
                "error": "El módulo de descarga SIAF no está listo en el aplicativo local.",
            }
        return cb(tipo, anio, eff_user, eff_pwd)

    def receive_lote(self, payload: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        raw_lote = payload.get("lote") if isinstance(payload.get("lote"), dict) else payload
        notas_raw = raw_lote.get("notas")
        if not isinstance(notas_raw, list):
            if isinstance(raw_lote, dict) and "detalle_gasto" in raw_lote:
                notas_raw = [raw_lote]
            else:
                return False, {
                    "ok": False,
                    "error": "El cuerpo JSON no contiene un arreglo válido en 'notas'.",
                }

        notas_clean = [n for n in notas_raw if isinstance(n, dict)]
        if not notas_clean:
            return False, {
                "ok": False,
                "error": "El lote recibido no contiene notas SIAF válidas.",
            }

        token = str(
            payload.get("session_token")
            or payload.get("sessionToken")
            or ""
        ).strip()
        siaf_user = str(
            payload.get("siaf_user")
            or raw_lote.get("siaf_user")
            or ""
        ).strip()
        siaf_password = str(
            payload.get("siaf_password")
            or raw_lote.get("siaf_password")
            or ""
        )
        api_url = str(
            raw_lote.get("gestor_opp_api_url")
            or payload.get("gestor_opp_api_url")
            or ""
        ).strip()
        target_url = str(
            raw_lote.get("target_url")
            or payload.get("target_url")
            or siaf_core.DEFAULT_LOGIN_URL
        ).strip() or siaf_core.DEFAULT_LOGIN_URL

        if target_url.rstrip("/").endswith("/siafadmapp"):
            target_url = f"{target_url.rstrip('/')}/login"

        with self.lock:
            if self.busy:
                return False, {
                    "ok": False,
                    "error": "Gestor OPP SIAF está procesando un envío en curso. Espera a que finalice.",
                }
            self.notas = notas_clean
            if api_url:
                self.api_url = api_url
            self.target_url = target_url
            if token:
                self.session_token = token
            if siaf_user:
                self.siaf_user = siaf_user
            if siaf_password:
                self.siaf_password = siaf_password
            total_queued = len(self.notas)
            callback = self.on_lote_received

        if callback is not None:
            try:
                callback(len(notas_clean))
            except Exception:
                pass

        return True, {
            "ok": True,
            "received": len(notas_clean),
            "queued": total_queued,
            "message": f"Lote cargado correctamente ({len(notas_clean)} nota(s)).",
        }


def create_bridge_server(
    state: BridgeState,
    host: str = BRIDGE_HOST,
    port: int = BRIDGE_PORT,
) -> ThreadingHTTPServer:
    """Construye el servidor HTTP local en 127.0.0.1:8765 con CORS + Private Network Access."""

    class LocalBridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Silenciar logs HTTP estándar para evitar escrituras a stderr bajo pythonw.exe
            return

        def _send_cors_headers(self) -> None:
            origin = self.headers.get("Origin") or "*"
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-Requested-With, X-Local-Token",
            )
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Cache-Control", "no-store")

        def _send_json(self, status_code: int, data: Dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = (self.path or "").split("?", 1)[0].rstrip("/")
            if path == "/api/health":
                self._send_json(200, state.get_health())
                return
            if path == "/api/check-update":
                res = state.run_check_update()
                self._send_json(200, res)
                return
            self._send_json(404, {"ok": False, "error": "Ruta no encontrada."})

        def do_POST(self) -> None:
            path = (self.path or "").split("?", 1)[0].rstrip("/")
            if path == "/api/mostrar":
                state.trigger_show()
                self._send_json(200, {"ok": True, "shown": True})
                return

            if path == "/api/salir":
                token_hdr = self.headers.get("X-Local-Token") or ""
                if not state.verify_local_token(token_hdr):
                    self._send_json(
                        403,
                        {
                            "ok": False,
                            "error": "Autorización local rechazada: cabecera X-Local-Token inválida o ausente.",
                        },
                    )
                    return
                self._send_json(200, {"ok": True, "closing": True})
                threading.Thread(
                    target=lambda: (time.sleep(0.25), state.trigger_shutdown()),
                    name="GestorOppGracefulExit",
                    daemon=True,
                ).start()
                return

            if path == "/api/update":
                status_code, response = state.run_apply_update()
                self._send_json(status_code, response)
                return

            if path == "/api/siaf/descargar-reporte":
                try:
                    content_length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    content_length = 0

                if content_length > 2 * 1024 * 1024:
                    self._send_json(400, {"ok": False, "error": "Tamaño de solicitud inválido."})
                    return

                payload: Dict[str, Any] = {}
                if content_length > 0:
                    try:
                        raw_body = self.rfile.read(content_length)
                        parsed = json.loads(raw_body.decode("utf-8"))
                        if not isinstance(parsed, dict):
                            raise ValueError("JSON raíz debe ser un objeto.")
                        payload = parsed
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": f"JSON inválido: {exc}"})
                        return

                status_code, response = state.request_download_reporte(payload)
                self._send_json(status_code, response)
                return

            if path != "/api/lote":
                self._send_json(404, {"ok": False, "error": "Ruta no encontrada."})
                return

            try:
                content_length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                content_length = 0

            if content_length <= 0 or content_length > 10 * 1024 * 1024:
                self._send_json(400, {"ok": False, "error": "Tamaño de solicitud inválido."})
                return

            try:
                raw_body = self.rfile.read(content_length)
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("JSON raíz debe ser un objeto.")
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"JSON inválido: {exc}"})
                return

            ok, response = state.receive_lote(payload)
            self._send_json(200 if ok else 409, response)

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), LocalBridgeHandler)


# ============================================================================
# REDIRECCIÓN SEGURA DE SALIDA (COMPATIBLE CON PYTHONW.EXE)
# ============================================================================

class QueueStream:
    """Redirige print() de gestor_opp_siaf.py a la cola del visor gráfico sin CMD."""

    def __init__(self, target_queue: "queue.Queue[str]") -> None:
        self._queue = target_queue
        self._buffer = ""

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buffer += str(text)
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._queue.put(line)
        return len(text)

    def flush(self) -> None:
        if self._buffer:
            self._queue.put(self._buffer)
            self._buffer = ""


# ============================================================================
# INTERFAZ GRÁFICA PRINCIPAL (TKINTER + TTK)
# ============================================================================

class GestorOppDesktopApp:
    def __init__(self, start_hidden: bool = False, just_updated: bool = False) -> None:
        if tk is None or ttk is None:
            raise RuntimeError(
                "Tkinter no está disponible en esta instalación de Python."
            )

        self.install_dir: Path = updater.resolve_runtime_install_dir()
        self.config: Dict[str, Any] = updater.read_config(self.install_dir)
        self.instance_token: str = updater.ensure_instance_token(self.install_dir)
        siaf_core.refresh_work_dirs(Path(str(self.config.get("data_dir") or self.install_dir)))

        self.selectores = self._cargar_selectores_seguro()
        self.state = BridgeState(
            install_dir=self.install_dir,
            config=self.config,
            instance_token=self.instance_token,
        )
        self.siaf_session = SiafSessionManager()
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.bridge_server: Optional[ThreadingHTTPServer] = None
        self.bridge_active = False
        self.tray_icon: Any = None
        self.tray_active = False
        self._tray_notified = False
        self._exiting = False
        self._start_hidden = start_hidden
        self._just_updated = just_updated
        self._checking_update = False
        self._applying_update = False

        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("1040x725")
        self.root.minsize(880, 580)
        self.root.configure(bg=SURFACE_BG)

        ico_path = _resolve_icon_path()
        if ico_path is not None and sys.platform == "win32":
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass

        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        sys.stdout = QueueStream(self.log_queue)  # type: ignore[assignment]
        sys.stderr = QueueStream(self.log_queue)  # type: ignore[assignment]

        self.autostart_var = tk.BooleanVar(value=is_windows_autostart_enabled())

        self._configure_styles()
        self._build_ui()
        self._start_bridge_server()
        self._start_tray_icon()

        self.state.on_lote_received = self._handle_bridge_lote_received
        self.state.on_show_requested = self._handle_bridge_show_requested
        self.state.on_download_reporte = self._handle_bridge_download_reporte
        self.state.on_check_update = self._handle_bridge_check_update
        self.state.on_apply_update = self._handle_bridge_apply_update
        self.state.on_shutdown_requested = self._handle_bridge_shutdown
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_click)
        self.root.bind("<Unmap>", self._on_window_unmap)
        self.root.after(120, self._poll_log_queue)

        if self._start_hidden and self.tray_active:
            self.root.withdraw()

        # Verificación automática en segundo plano (3 s tras arrancar, sin bloquear interfaz ni puente)
        if bool(self.config.get("auto_check_updates", True)):
            self.root.after(3000, self._schedule_background_update_check)

        if self._just_updated:
            ver_actual = updater.resolve_installed_app_version(
                self.install_dir, self.config, sync_config=True
            )
            self._append_log(
                f"[OK] Instalación de Gestor OPP SIAF actualizada correctamente a v{ver_actual}."
            )
            self.root.after(
                600,
                lambda: messagebox.showinfo(
                    "Instalación actualizada",
                    f"Gestor OPP SIAF fue actualizado correctamente a v{ver_actual}.\n\n"
                    f"Tus carpetas datos\\, logs\\ y configuración en:\n"
                    f"{self.config.get('data_dir') or self.install_dir}\n"
                    "se conservaron intactas.",
                    parent=self.root,
                ),
            )

    def _cargar_selectores_seguro(self) -> Dict[str, Any]:
        return siaf_core.cargar_selectores()

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
            elif "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        style.configure("TNotebook", background=SURFACE_BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            font=("Segoe UI", 10, "bold"),
            padding=(16, 8),
        )
        style.configure(
            "Treeview",
            font=("Segoe UI", 9),
            rowheight=26,
            background=CARD_BG,
            fieldbackground=CARD_BG,
        )
        style.configure(
            "Treeview.Heading",
            font=("Segoe UI", 9, "bold"),
            background="#DCEBFA",
            foreground=NAVY_PRIMARY,
        )
        style.configure(
            "Opp.Horizontal.TProgressbar",
            troughcolor="#E2E8F0",
            background=NAVY_PRIMARY,
            thickness=16,
        )

    def _build_ui(self) -> None:
        # Cabecera institucional azul marino
        header = tk.Frame(self.root, bg=NAVY_PRIMARY, height=66)
        header.pack(fill=tk.X, side=tk.TOP)
        header.pack_propagate(False)

        left_box = tk.Frame(header, bg=NAVY_PRIMARY)
        left_box.pack(side=tk.LEFT, padx=18, pady=10)

        tk.Label(
            left_box,
            text="GESTOR OPP — APLICATIVO LOCAL SIAF",
            font=("Segoe UI", 13, "bold"),
            bg=NAVY_PRIMARY,
            fg="#FFFFFF",
        ).pack(anchor=tk.W)
        tk.Label(
            left_box,
            text="Registro Automático de Notas Tipo 003 y Descarga de Reportes SIAF Operaciones en Línea",
            font=("Segoe UI", 8),
            bg=NAVY_PRIMARY,
            fg="#CBD5E1",
        ).pack(anchor=tk.W)

        right_box = tk.Frame(header, bg=NAVY_PRIMARY)
        right_box.pack(side=tk.RIGHT, padx=18, pady=14)

        self.bridge_status_var = tk.StringVar(value="Iniciando puente local...")
        self.bridge_status_lbl = tk.Label(
            right_box,
            textvariable=self.bridge_status_var,
            font=("Segoe UI", 8, "bold"),
            bg="#1E3A5F",
            fg=GOLD_ACCENT,
            padx=10,
            pady=4,
        )
        self.bridge_status_lbl.pack(side=tk.RIGHT)

        app_ver = updater.resolve_installed_app_version(
            self.install_dir, self.config, sync_config=True
        )
        self.version_badge_var = tk.StringVar(value=f"v{app_ver}")
        self.version_badge_lbl = tk.Label(
            right_box,
            textvariable=self.version_badge_var,
            font=("Segoe UI", 8, "bold"),
            bg="#152F52",
            fg="#FFFFFF",
            padx=9,
            pady=4,
        )
        self.version_badge_lbl.pack(side=tk.RIGHT, padx=(0, 8))

        # Franja dorada inferior de cabecera
        tk.Frame(self.root, bg=GOLD_ACCENT, height=3).pack(fill=tk.X, side=tk.TOP)

        # Barra inferior fija con "Iniciar con Windows", "Carpeta de datos" y "Buscar actualización"
        footer = tk.Frame(
            self.root,
            bg="#EBF0F6",
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        tk.Checkbutton(
            footer,
            text="Iniciar con Windows (en íconos ocultos)",
            variable=self.autostart_var,
            command=self._on_toggle_autostart_ui,
            bg="#EBF0F6",
            fg=NAVY_PRIMARY,
            activebackground="#EBF0F6",
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=14, pady=6)

        footer_right = tk.Frame(footer, bg="#EBF0F6")
        footer_right.pack(side=tk.RIGHT, padx=12, pady=5)

        self.btn_update_app = tk.Button(
            footer_right,
            text="Buscar actualización",
            font=("Segoe UI", 8, "bold"),
            bg="#FFFFFF",
            fg=NAVY_PRIMARY,
            activebackground="#DCE7F4",
            activeforeground=NAVY_PRIMARY,
            relief=tk.SOLID,
            bd=1,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._on_click_update_button,
        )
        self.btn_update_app.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_data_folder = tk.Button(
            footer_right,
            text="Carpeta de datos",
            font=("Segoe UI", 8, "bold"),
            bg="#FFFFFF",
            fg=NAVY_PRIMARY,
            activebackground="#DCE7F4",
            activeforeground=NAVY_PRIMARY,
            relief=tk.SOLID,
            bd=1,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._open_data_folder_modal,
        )
        self.btn_data_folder.pack(side=tk.RIGHT, padx=(6, 0))

        self.footer_hint_var = tk.StringVar(
            value="Al cerrar (X) o minimizar, permanece activo en Íconos ocultos de Windows."
        )
        tk.Label(
            footer_right,
            textvariable=self.footer_hint_var,
            font=("Segoe UI", 8),
            bg="#EBF0F6",
            fg=TEXT_MUTED,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        # Contenedor principal con pestañas
        main_frame = tk.Frame(self.root, bg=SURFACE_BG)
        main_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=10)

        self.notebook = ttk.Notebook(main_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.tab_notas = tk.Frame(self.notebook, bg=SURFACE_BG)
        self.tab_reportes = tk.Frame(self.notebook, bg=SURFACE_BG)

        self.notebook.add(self.tab_notas, text="  Registro de Notas SIAF  ")
        self.notebook.add(self.tab_reportes, text="  Descarga de Reportes SIAF  ")

        self._build_tab_notas()
        self._build_tab_reportes()

    def _build_tab_notas(self) -> None:
        # Barra superior de controles
        toolbar = tk.Frame(
            self.tab_notas,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        toolbar.pack(fill=tk.X, padx=4, pady=(10, 8))

        left_ctrl = tk.Frame(toolbar, bg=CARD_BG)
        left_ctrl.pack(side=tk.LEFT, padx=12, pady=10)

        self.btn_cargar_json = tk.Button(
            left_ctrl,
            text="Cargar JSON...",
            font=("Segoe UI", 9, "bold"),
            bg="#E8EFF7",
            fg=NAVY_PRIMARY,
            activebackground="#DCE7F4",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
            command=self._cargar_json_manual,
        )
        self.btn_cargar_json.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_limpiar_cola = tk.Button(
            left_ctrl,
            text="Limpiar cola",
            font=("Segoe UI", 9),
            bg="#F1F5F9",
            fg=TEXT_DARK,
            activebackground="#E2E8F0",
            relief=tk.FLAT,
            padx=10,
            pady=6,
            cursor="hand2",
            command=self._limpiar_cola,
        )
        self.btn_limpiar_cola.pack(side=tk.LEFT, padx=(0, 14))

        self.dry_run_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            left_ctrl,
            text="Modo simulación (--dry-run)",
            variable=self.dry_run_var,
            bg=CARD_BG,
            fg=TEXT_DARK,
            activebackground=CARD_BG,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 10))

        self.forzar_e1_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            left_ctrl,
            text="Forzar Etapa 1",
            variable=self.forzar_e1_var,
            bg=CARD_BG,
            fg=TEXT_MUTED,
            activebackground=CARD_BG,
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(side=tk.LEFT)

        right_ctrl = tk.Frame(toolbar, bg=CARD_BG)
        right_ctrl.pack(side=tk.RIGHT, padx=12, pady=10)

        self.btn_iniciar_envio = tk.Button(
            right_ctrl,
            text="Iniciar Envío a SIAF",
            font=("Segoe UI", 9, "bold"),
            bg=NAVY_PRIMARY,
            fg="#FFFFFF",
            activebackground=NAVY_HOVER,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            command=self._iniciar_envio_notas,
        )
        self.btn_iniciar_envio.pack(side=tk.RIGHT)

        # Tabla de cola de notas
        table_card = tk.Frame(
            self.tab_notas,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        table_card.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 8))

        cols = ("req", "rubro", "mes", "partidas", "monto", "etapa1", "nro_nota", "estado")
        self.tree_notas = ttk.Treeview(
            table_card, columns=cols, show="headings", height=7
        )
        headings = [
            ("req", "N° Requerimiento", 165, tk.W),
            ("rubro", "Rubro", 65, tk.CENTER),
            ("mes", "Mes", 55, tk.CENTER),
            ("partidas", "Partidas", 70, tk.CENTER),
            ("monto", "Monto S/", 105, tk.E),
            ("etapa1", "Etapa 1", 95, tk.CENTER),
            ("nro_nota", "N° Nota SIAF", 115, tk.CENTER),
            ("estado", "Estado", 155, tk.CENTER),
        ]
        for key, label, width, anchor in headings:
            self.tree_notas.heading(key, text=label)
            self.tree_notas.column(key, width=width, anchor=anchor)

        y_scroll = ttk.Scrollbar(
            table_card, orient=tk.VERTICAL, command=self.tree_notas.yview
        )
        self.tree_notas.configure(yscrollcommand=y_scroll.set)
        self.tree_notas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Panel de progreso (barra 0%-100% + etiqueta de etapa)
        prog_card = tk.Frame(
            self.tab_notas,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        prog_card.pack(fill=tk.X, padx=4, pady=(0, 8))

        prog_top = tk.Frame(prog_card, bg=CARD_BG)
        prog_top.pack(fill=tk.X, padx=12, pady=(8, 4))

        self.notas_stage_var = tk.StringVar(
            value="En espera de notas desde Gestor OPP Web (127.0.0.1:8765) o archivo JSON..."
        )
        tk.Label(
            prog_top,
            textvariable=self.notas_stage_var,
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(side=tk.LEFT)

        self.notas_pct_var = tk.StringVar(value="0%")
        tk.Label(
            prog_top,
            textvariable=self.notas_pct_var,
            font=("Segoe UI", 10, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(side=tk.RIGHT)

        self.notas_progress = ttk.Progressbar(
            prog_card,
            orient=tk.HORIZONTAL,
            mode="determinate",
            maximum=100,
            style="Opp.Horizontal.TProgressbar",
        )
        self.notas_progress.pack(fill=tk.X, padx=12, pady=(0, 10))

        # Visor de progreso / registro de eventos
        log_card = tk.Frame(
            self.tab_notas,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        log_card.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 4))

        tk.Label(
            log_card,
            text="Visor de Progreso en Tiempo Real",
            font=("Segoe UI", 8, "bold"),
            bg="#EEF2F7",
            fg=NAVY_PRIMARY,
            anchor=tk.W,
            padx=10,
            pady=4,
        ).pack(fill=tk.X)

        self.log_text = scrolledtext.ScrolledText(
            log_card,
            height=9,
            font=("Consolas", 9),
            bg="#0F172A",
            fg="#E2E8F0",
            insertbackground="#FFFFFF",
            state=tk.DISABLED,
            wrap=tk.WORD,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_tab_reportes(self) -> None:
        card = tk.Frame(
            self.tab_reportes,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        card.pack(fill=tk.X, padx=4, pady=(10, 8))

        tk.Label(
            card,
            text="Seleccione los reportes SIAF a descargar automáticamente",
            font=("Segoe UI", 10, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(anchor=tk.W, padx=14, pady=(12, 8))

        checks_frame = tk.Frame(card, bg=CARD_BG)
        checks_frame.pack(fill=tk.X, padx=14, pady=(0, 10))

        self.reportes_vars: Dict[str, tk.BooleanVar] = {}
        for _, clave, label in siaf_core.REPORTES_MENU:
            var = tk.BooleanVar(value=True)
            self.reportes_vars[clave] = var
            tk.Checkbutton(
                checks_frame,
                text=label,
                variable=var,
                bg=CARD_BG,
                fg=TEXT_DARK,
                activebackground=CARD_BG,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
            ).pack(anchor=tk.W, pady=2)

        filtros_frame = tk.Frame(card, bg=CARD_BG)
        filtros_frame.pack(fill=tk.X, padx=14, pady=(4, 14))

        tk.Label(
            filtros_frame,
            text="Ejercicio fiscal:",
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=TEXT_DARK,
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.rep_anio_var = tk.StringVar(value=str(datetime.datetime.now().year))
        ttk.Combobox(
            filtros_frame,
            textvariable=self.rep_anio_var,
            values=["2025", "2026", "2027"],
            width=8,
            state="readonly",
        ).pack(side=tk.LEFT, padx=(0, 16))

        tk.Label(
            filtros_frame,
            text="Mes SIAF (opcional):",
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=TEXT_DARK,
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.rep_mes_var = tk.StringVar(value="Todos")
        ttk.Combobox(
            filtros_frame,
            textvariable=self.rep_mes_var,
            values=["Todos"] + [f"{m:02d}" for m in range(1, 13)],
            width=10,
            state="readonly",
        ).pack(side=tk.LEFT, padx=(0, 16))

        self.btn_descargar_reportes = tk.Button(
            filtros_frame,
            text="Iniciar Descarga de Reportes",
            font=("Segoe UI", 9, "bold"),
            bg=NAVY_PRIMARY,
            fg="#FFFFFF",
            activebackground=NAVY_HOVER,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
            command=self._iniciar_descarga_reportes,
        )
        self.btn_descargar_reportes.pack(side=tk.RIGHT)

        self.btn_descargar_reporte_gasto = tk.Button(
            filtros_frame,
            text="Descargar ReporteGasto (SIAF)",
            font=("Segoe UI", 9, "bold"),
            bg="#0F2D5C",
            fg="#E5B83B",
            activebackground="#173D7A",
            activeforeground="#FDE68A",
            relief=tk.FLAT,
            padx=14,
            pady=7,
            cursor="hand2",
            command=self._iniciar_descarga_reporte_gasto,
        )
        self.btn_descargar_reporte_gasto.pack(side=tk.RIGHT, padx=(0, 8))

        # Barra de progreso de reportes (0% - 100%)
        rep_prog_card = tk.Frame(
            self.tab_reportes,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        rep_prog_card.pack(fill=tk.X, padx=4, pady=(0, 8))

        top_rp = tk.Frame(rep_prog_card, bg=CARD_BG)
        top_rp.pack(fill=tk.X, padx=12, pady=(8, 4))

        self.rep_stage_var = tk.StringVar(
            value="Listo para descargar reportes en datos/reportes_siaf/."
        )
        tk.Label(
            top_rp,
            textvariable=self.rep_stage_var,
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(side=tk.LEFT)

        self.rep_pct_var = tk.StringVar(value="0%")
        tk.Label(
            top_rp,
            textvariable=self.rep_pct_var,
            font=("Segoe UI", 10, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(side=tk.RIGHT)

        self.rep_progress = ttk.Progressbar(
            rep_prog_card,
            orient=tk.HORIZONTAL,
            mode="determinate",
            maximum=100,
            style="Opp.Horizontal.TProgressbar",
        )
        self.rep_progress.pack(fill=tk.X, padx=12, pady=(0, 10))

        # Visor de resultados de reportes
        rep_log_card = tk.Frame(
            self.tab_reportes,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        rep_log_card.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 4))

        tk.Label(
            rep_log_card,
            text="Detalle de Descargas de Reportes SIAF",
            font=("Segoe UI", 8, "bold"),
            bg="#EEF2F7",
            fg=NAVY_PRIMARY,
            anchor=tk.W,
            padx=10,
            pady=4,
        ).pack(fill=tk.X)

        self.rep_log_text = scrolledtext.ScrolledText(
            rep_log_card,
            height=11,
            font=("Consolas", 9),
            bg="#0F172A",
            fg="#E2E8F0",
            state=tk.DISABLED,
            wrap=tk.WORD,
        )
        self.rep_log_text.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # PUENTE HTTP LOCAL Y ACTUALIZACIÓN DE INTERFAZ
    # ------------------------------------------------------------------

    def _start_bridge_server(self) -> None:
        try:
            self.bridge_server = create_bridge_server(
                self.state, host=BRIDGE_HOST, port=BRIDGE_PORT
            )
            t = threading.Thread(
                target=self.bridge_server.serve_forever,
                name="GestorOppLocalBridge",
                daemon=True,
            )
            t.start()
            self.bridge_active = True
            self.bridge_status_var.set(f"Puente local activo · {BRIDGE_HOST}:{BRIDGE_PORT}")
            self._append_log(
                f"[INFO] Puente local HTTP iniciado en http://{BRIDGE_HOST}:{BRIDGE_PORT}"
            )
        except OSError as exc:
            self.bridge_active = False
            self.bridge_status_var.set("Puerto 8765 en uso (modo archivo JSON)")
            self._append_log(
                f"[AVISO] No se pudo abrir 127.0.0.1:8765 ({exc}). Puedes cargar archivos JSON manualmente."
            )

    def _handle_bridge_lote_received(self, count: int) -> None:
        self.root.after(0, lambda: self._on_lote_loaded_ui(count, desde_web=True))

    def _on_lote_loaded_ui(self, count: int, desde_web: bool) -> None:
        self._refresh_tree_notas()
        self.notebook.select(self.tab_notas)
        self._set_notas_progress(
            0,
            f"Lote recibido ({count} nota(s)) — listo para iniciar envío a SIAF.",
        )
        origen = "Gestor OPP Web" if desde_web else "archivo JSON local"
        self._append_log(f"[OK] Se cargaron {count} nota(s) en la cola desde {origen}.")
        # Traer la ventana al frente desde Íconos ocultos cuando llega un lote desde el navegador
        self._mostrar_ventana()

    def _refresh_tree_notas(self) -> None:
        for item_id in self.tree_notas.get_children():
            self.tree_notas.delete(item_id)

        with self.state.lock:
            notas_snapshot = list(self.state.notas)

        for idx, nota in enumerate(notas_snapshot):
            det = nota.get("detalle_gasto") or []
            req_e1 = sum(1 for d in det if bool(d.get("requiere_etapa1")))
            e1_txt = f"Sí ({req_e1})" if req_e1 > 0 else "Omitir"
            monto = float(nota.get("monto_total") or 0)
            self.tree_notas.insert(
                "",
                tk.END,
                iid=f"nota_{idx}",
                values=(
                    str(nota.get("numero_requerimiento") or nota.get("requerimiento_id") or f"Nota {idx + 1}"),
                    str(nota.get("rubro_cod") or "—"),
                    str(nota.get("mes") or "—"),
                    str(len(det)),
                    f"{monto:,.2f}",
                    e1_txt,
                    str(nota.get("_nro_nota_siaf") or "—"),
                    str(nota.get("_estado_ui") or "EN COLA"),
                ),
            )

    def _update_nota_row_ui(self, idx: int, nro_nota: str, estado: str) -> None:
        def _apply() -> None:
            iid = f"nota_{idx}"
            if self.tree_notas.exists(iid):
                vals = list(self.tree_notas.item(iid, "values"))
                if len(vals) >= 8:
                    vals[6] = nro_nota or "—"
                    vals[7] = estado
                    self.tree_notas.item(iid, values=vals)

        self.root.after(0, _apply)

    def _set_notas_progress(self, pct: float, stage_text: str) -> None:
        clamped = max(0, min(100, int(round(pct))))

        def _apply() -> None:
            self.notas_progress["value"] = clamped
            self.notas_pct_var.set(f"{clamped}%")
            self.notas_stage_var.set(stage_text)

        self.root.after(0, _apply)

    def _set_reportes_progress(self, pct: float, stage_text: str) -> None:
        clamped = max(0, min(100, int(round(pct))))

        def _apply() -> None:
            self.rep_progress["value"] = clamped
            self.rep_pct_var.set(f"{clamped}%")
            self.rep_stage_var.set(stage_text)

        self.root.after(0, _apply)

    def _append_log(self, text: str) -> None:
        self.log_queue.put(text)

    def _append_rep_log(self, text: str) -> None:
        def _apply() -> None:
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            self.rep_log_text.configure(state=tk.NORMAL)
            self.rep_log_text.insert(tk.END, f"[{ts}] {text}\n")
            self.rep_log_text.see(tk.END)
            self.rep_log_text.configure(state=tk.DISABLED)

        self.root.after(0, _apply)

    def _poll_log_queue(self) -> None:
        lines: List[str] = []
        while True:
            try:
                lines.append(self.log_queue.get_nowait())
            except queue.Empty:
                break

        if lines:
            self.log_text.configure(state=tk.NORMAL)
            for line in lines:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                self.log_text.insert(tk.END, f"[{ts}] {line}\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.root.after(120, self._poll_log_queue)

    # ------------------------------------------------------------------
    # DIÁLOGO GRÁFICO PARA LOGIN PRESENCIAL (SIN INPUT() DE CONSOLA)
    # ------------------------------------------------------------------

    def _esperar_login_grafico(self, mensaje: str) -> bool:
        """
        Muestra una ventana modal gráfica no bloqueante del loop de Tk y espera
        hasta que el analista haga clic en 'Continuar' (True) o 'Cancelar' (False).
        """
        done_event = threading.Event()
        decision = {"ok": False}

        def _show_dialog() -> None:
            dlg = tk.Toplevel(self.root)
            dlg.title("Inicio de sesión en SIAF Web")
            dlg.geometry("480x210")
            dlg.resizable(False, False)
            dlg.configure(bg=CARD_BG)
            dlg.transient(self.root)
            dlg.grab_set()
            try:
                dlg.attributes("-topmost", True)
            except Exception:
                pass

            top_bar = tk.Frame(dlg, bg=NAVY_PRIMARY, height=44)
            top_bar.pack(fill=tk.X)
            top_bar.pack_propagate(False)
            tk.Label(
                top_bar,
                text="Inicio de sesión presencial requerido",
                font=("Segoe UI", 10, "bold"),
                bg=NAVY_PRIMARY,
                fg="#FFFFFF",
            ).pack(side=tk.LEFT, padx=14, pady=10)

            body = tk.Frame(dlg, bg=CARD_BG)
            body.pack(fill=tk.BOTH, expand=True, padx=18, pady=14)

            tk.Label(
                body,
                text=mensaje,
                font=("Segoe UI", 9),
                bg=CARD_BG,
                fg=TEXT_DARK,
                wraplength=440,
                justify=tk.LEFT,
            ).pack(anchor=tk.W, pady=(0, 12))

            btns = tk.Frame(body, bg=CARD_BG)
            btns.pack(side=tk.BOTTOM, fill=tk.X)

            def _continuar() -> None:
                decision["ok"] = True
                dlg.destroy()
                done_event.set()

            def _cancelar() -> None:
                decision["ok"] = False
                dlg.destroy()
                done_event.set()

            dlg.protocol("WM_DELETE_WINDOW", _cancelar)

            tk.Button(
                btns,
                text="Cancelar",
                font=("Segoe UI", 9),
                bg="#F1F5F9",
                fg=TEXT_DARK,
                relief=tk.FLAT,
                padx=14,
                pady=6,
                cursor="hand2",
                command=_cancelar,
            ).pack(side=tk.RIGHT, padx=(8, 0))

            tk.Button(
                btns,
                text="Continuar",
                font=("Segoe UI", 9, "bold"),
                bg=NAVY_PRIMARY,
                fg="#FFFFFF",
                activebackground=NAVY_HOVER,
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                padx=18,
                pady=6,
                cursor="hand2",
                command=_continuar,
            ).pack(side=tk.RIGHT)

        self.root.after(0, _show_dialog)
        done_event.wait()
        return decision["ok"]

    def _preguntar_continuar_error(self, req_code: str, error_msg: str) -> bool:
        done_event = threading.Event()
        decision = {"ok": False}

        def _ask() -> None:
            decision["ok"] = bool(
                messagebox.askyesno(
                    "Error en nota SIAF",
                    f"Ocurrió un error al procesar {req_code}:\n\n{error_msg}\n\n"
                    "¿Deseas continuar con la siguiente nota de la cola?",
                    parent=self.root,
                )
            )
            done_event.set()

        self.root.after(0, _ask)
        done_event.wait()
        return decision["ok"]

    def confirmar_continuar_ajuste(self, resumen_ajuste: Dict[str, Any]) -> bool:
        """
        Muestra un modal Toplevel centrado y con scroll vertical con el desglose completo
        del ajuste automático de saldo en SIAF (Nota en estado PENDIENTE) y bloquea el hilo
        trabajador mediante root.after + threading.Event hasta que el operador responda.
        """
        done_event = threading.Event()
        decision = {"ok": False}

        def _show_dialog() -> None:
            try:
                self.root.deiconify()
                self.root.lift()
            except Exception:
                pass

            nro_nota = str(resumen_ajuste.get("nro_nota_siaf") or "S/N")
            req_code = str(resumen_ajuste.get("numero_requerimiento") or "S/N")
            rubro_cod = str(resumen_ajuste.get("rubro_cod") or "")
            motivo = str(resumen_ajuste.get("motivo") or "")
            m_plan = int(round(float(resumen_ajuste.get("monto_planificado") or 0)))
            m_grab = int(round(float(resumen_ajuste.get("monto_grabado") or 0)))
            m_dif = int(round(float(resumen_ajuste.get("diferencia_total") or (m_plan - m_grab))))
            anuls = resumen_ajuste.get("anulaciones_ajustadas") or []
            creds = resumen_ajuste.get("creditos_ajustados") or []

            dlg = tk.Toplevel(self.root)
            dlg.title(f"Ajuste de Saldo SIAF — Nota N.° {nro_nota} (PENDIENTE)")
            dlg.configure(bg=SURFACE_BG)
            dlg.transient(self.root)

            sw = dlg.winfo_screenwidth()
            sh = dlg.winfo_screenheight()
            win_w = min(820, max(640, sw - 80))
            win_h = min(620, max(480, sh - 100))
            pos_x = max(0, (sw - win_w) // 2)
            pos_y = max(0, (sh - win_h) // 2)
            dlg.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
            dlg.minsize(640, 440)

            try:
                ico = _resolve_icon_path()
                if ico is not None:
                    dlg.iconbitmap(str(ico))
            except Exception:
                pass

            # 1) Encabezado institucional (#0F2D5C + acento dorado #E5B83B)
            header = tk.Frame(dlg, bg="#0F2D5C")
            header.pack(fill=tk.X)

            gold_line = tk.Frame(dlg, bg="#E5B83B", height=3)
            gold_line.pack(fill=tk.X)

            hdr_inner = tk.Frame(header, bg="#0F2D5C")
            hdr_inner.pack(fill=tk.X, padx=18, pady=12)

            title_row = tk.Frame(hdr_inner, bg="#0F2D5C")
            title_row.pack(fill=tk.X)

            tk.Label(
                title_row,
                text=f"Nota SIAF N.° {nro_nota}  —  Estado: PENDIENTE",
                font=("Segoe UI", 12, "bold"),
                bg="#0F2D5C",
                fg="#FFFFFF",
            ).pack(side=tk.LEFT)

            tk.Label(
                title_row,
                text=f"{req_code} · Rubro {rubro_cod}",
                font=("Segoe UI", 9, "bold"),
                bg="#1A3D75",
                fg="#E5B83B",
                padx=10,
                pady=3,
            ).pack(side=tk.RIGHT)

            tk.Label(
                hdr_inner,
                text=motivo,
                font=("Segoe UI", 9),
                bg="#0F2D5C",
                fg="#E2E8F0",
                wraplength=win_w - 48,
                justify=tk.LEFT,
            ).pack(anchor=tk.W, pady=(6, 0))

            # Pie fijo con los dos botones de decisión (empacado antes del área scrollable)
            footer = tk.Frame(dlg, bg=CARD_BG, highlightbackground=BORDER_COLOR, highlightthickness=1)
            footer.pack(side=tk.BOTTOM, fill=tk.X)
            footer_inner = tk.Frame(footer, bg=CARD_BG)
            footer_inner.pack(fill=tk.X, padx=18, pady=12)

            def _cerrar(valor: bool) -> None:
                decision["ok"] = valor
                try:
                    dlg.unbind_all("<MouseWheel>")
                except Exception:
                    pass
                try:
                    dlg.grab_release()
                except Exception:
                    pass
                try:
                    dlg.destroy()
                except Exception:
                    pass
                done_event.set()

            dlg.protocol("WM_DELETE_WINDOW", lambda: _cerrar(False))

            tk.Button(
                footer_inner,
                text="No, dejar en PENDIENTE",
                font=("Segoe UI", 9, "bold"),
                bg="#F1F5F9",
                fg=TEXT_DARK,
                activebackground="#E2E8F0",
                activeforeground=TEXT_DARK,
                relief=tk.FLAT,
                padx=16,
                pady=8,
                cursor="hand2",
                command=lambda: _cerrar(False),
            ).pack(side=tk.RIGHT, padx=(10, 0))

            tk.Button(
                footer_inner,
                text="Sí, continuar (Verificar, Aprobar y PCA)",
                font=("Segoe UI", 9, "bold"),
                bg="#0F2D5C",
                fg="#FFFFFF",
                activebackground="#173D7A",
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                padx=18,
                pady=8,
                cursor="hand2",
                command=lambda: _cerrar(True),
            ).pack(side=tk.RIGHT)

            # Cuerpo scrollable (Canvas + Scrollbar vertical)
            scroll_wrap = tk.Frame(dlg, bg=SURFACE_BG)
            scroll_wrap.pack(fill=tk.BOTH, expand=True)

            canvas = tk.Canvas(scroll_wrap, bg=SURFACE_BG, highlightthickness=0)
            vbar = ttk.Scrollbar(scroll_wrap, orient=tk.VERTICAL, command=canvas.yview)
            canvas.configure(yscrollcommand=vbar.set)
            vbar.pack(side=tk.RIGHT, fill=tk.Y)
            canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            content = tk.Frame(canvas, bg=SURFACE_BG)
            content_win = canvas.create_window((0, 0), window=content, anchor="nw")

            def _on_content_config(_event: Any = None) -> None:
                canvas.configure(scrollregion=canvas.bbox("all"))

            def _on_canvas_config(event: Any) -> None:
                canvas.itemconfigure(content_win, width=event.width)

            def _on_mousewheel(event: Any) -> None:
                try:
                    if event.delta:
                        canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
                except Exception:
                    pass

            content.bind("<Configure>", _on_content_config)
            canvas.bind("<Configure>", _on_canvas_config)
            dlg.bind_all("<MouseWheel>", _on_mousewheel)

            inner = tk.Frame(content, bg=SURFACE_BG)
            inner.pack(fill=tk.BOTH, expand=True, padx=18, pady=14)

            # 2) Bloque resumen: Monto planificado, Monto grabado y Diferencia total faltante (S/)
            summary_row = tk.Frame(inner, bg=SURFACE_BG)
            summary_row.pack(fill=tk.X, pady=(0, 14))
            for col_i in range(3):
                summary_row.columnconfigure(col_i, weight=1, uniform="resumen")

            def _kpi_card(parent: Any, col: int, titulo: str, valor: str, fg_val: str, accent: str) -> None:
                card = tk.Frame(
                    parent,
                    bg=CARD_BG,
                    highlightbackground=BORDER_COLOR,
                    highlightthickness=1,
                )
                card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 0 if col == 2 else 6))
                tk.Frame(card, bg=accent, height=3).pack(fill=tk.X)
                box = tk.Frame(card, bg=CARD_BG)
                box.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)
                tk.Label(
                    box,
                    text=titulo,
                    font=("Segoe UI", 8, "bold"),
                    bg=CARD_BG,
                    fg=TEXT_MUTED,
                ).pack(anchor=tk.W)
                tk.Label(
                    box,
                    text=valor,
                    font=("Segoe UI", 13, "bold"),
                    bg=CARD_BG,
                    fg=fg_val,
                ).pack(anchor=tk.W, pady=(4, 0))

            _kpi_card(summary_row, 0, "MONTO PLANIFICADO", f"S/ {m_plan:,}", "#0F2D5C", "#0F2D5C")
            _kpi_card(summary_row, 1, "MONTO GRABADO", f"S/ {m_grab:,}", "#047857", "#059669")
            _kpi_card(
                summary_row,
                2,
                "DIFERENCIA TOTAL FALTANTE (S/)",
                f"S/ {m_dif:,}",
                "#B91C1C",
                "#E5B83B",
            )

            # Helper para construir tablas ordenadas por sección
            def _render_tabla(
                parent: Any,
                titulo_sec: str,
                columnas: List[Tuple[str, str]],
                filas: List[List[str]],
                empty_msg: str,
            ) -> None:
                sec = tk.Frame(
                    parent,
                    bg=CARD_BG,
                    highlightbackground=BORDER_COLOR,
                    highlightthickness=1,
                )
                sec.pack(fill=tk.X, pady=(0, 12))

                sec_hdr = tk.Frame(sec, bg="#E8EFF7")
                sec_hdr.pack(fill=tk.X)
                tk.Label(
                    sec_hdr,
                    text=titulo_sec,
                    font=("Segoe UI", 9, "bold"),
                    bg="#E8EFF7",
                    fg="#0F2D5C",
                    padx=12,
                    pady=7,
                ).pack(anchor=tk.W)

                tbl = tk.Frame(sec, bg=CARD_BG)
                tbl.pack(fill=tk.X, padx=10, pady=8)

                for c_idx, (col_lbl, col_anchor) in enumerate(columnas):
                    tbl.columnconfigure(c_idx, weight=(2 if c_idx == 1 else 1))
                    tk.Label(
                        tbl,
                        text=col_lbl,
                        font=("Segoe UI", 8, "bold"),
                        bg="#F1F5F9",
                        fg="#0F2D5C",
                        anchor=col_anchor,
                        padx=6,
                        pady=5,
                    ).grid(row=0, column=c_idx, sticky="ew", padx=1, pady=(0, 2))

                if not filas:
                    tk.Label(
                        tbl,
                        text=empty_msg,
                        font=("Segoe UI", 8),
                        bg=CARD_BG,
                        fg=TEXT_MUTED,
                        pady=8,
                    ).grid(row=1, column=0, columnspan=len(columnas), sticky="ew")
                    return

                for r_idx, fila_vals in enumerate(filas, start=1):
                    row_bg = "#FFFFFF" if r_idx % 2 == 1 else "#F8FAFC"
                    for c_idx, val_txt in enumerate(fila_vals):
                        col_anchor = columnas[c_idx][1]
                        fg_c = TEXT_DARK
                        if c_idx == len(columnas) - 1:
                            fg_c = "#B91C1C"
                        tk.Label(
                            tbl,
                            text=val_txt,
                            font=("Segoe UI", 8, "bold" if c_idx in (0, len(columnas) - 1) else "normal"),
                            bg=row_bg,
                            fg=fg_c,
                            anchor=col_anchor,
                            padx=6,
                            pady=5,
                        ).grid(row=r_idx, column=c_idx, sticky="ew", padx=1, pady=1)

            # 3) Sección "Diferencia hallada en Anulación"
            filas_anul: List[List[str]] = []
            for item in anuls:
                clasif_txt = str(item.get("clasificador_cod") or "")
                if item.get("disparo_alerta_siaf"):
                    clasif_txt = f"{clasif_txt} (Alerta SIAF)"
                filas_anul.append(
                    [
                        str(item.get("sec_func") or ""),
                        clasif_txt,
                        f"S/ {int(round(float(item.get('planificado') or 0))):,}",
                        f"S/ {float(item.get('disponible_siaf') or 0):,.2f}",
                        f"S/ {int(round(float(item.get('aplicado') or 0))):,}",
                        f"S/ {int(round(float(item.get('diferencia') or 0))):,}",
                    ]
                )

            _render_tabla(
                inner,
                "Diferencia hallada en Anulación",
                [
                    ("Meta", "w"),
                    ("Clasificador", "w"),
                    ("Planificado", "e"),
                    ("Disponible SIAF", "e"),
                    ("Aplicado", "e"),
                    ("Diferencia", "e"),
                ],
                filas_anul,
                "No se registraron ajustes en partidas de anulación.",
            )

            # 4) Sección "Ajuste aplicado en Crédito"
            filas_cred: List[List[str]] = []
            for item in creds:
                filas_cred.append(
                    [
                        str(item.get("sec_func") or ""),
                        str(item.get("clasificador_cod") or ""),
                        f"S/ {int(round(float(item.get('planificado') or 0))):,}",
                        f"S/ {int(round(float(item.get('aplicado') or 0))):,}",
                        f"S/ {int(round(float(item.get('reduccion') or 0))):,}",
                    ]
                )

            _render_tabla(
                inner,
                "Ajuste aplicado en Crédito",
                [
                    ("Meta", "w"),
                    ("Clasificador", "w"),
                    ("Planificado", "e"),
                    ("Grabado", "e"),
                    ("Reducción", "e"),
                ],
                filas_cred,
                "No se requirieron reducciones en partidas de crédito.",
            )

            dlg.update_idletasks()
            dlg.lift()
            try:
                dlg.attributes("-topmost", True)
                dlg.after(300, lambda: dlg.attributes("-topmost", False))
            except Exception:
                pass
            dlg.focus_force()
            dlg.grab_set()

        self.root.after(0, _show_dialog)
        done_event.wait()
        return decision["ok"]

    def _set_controls_busy(self, busy: bool) -> None:
        with self.state.lock:
            self.state.busy = busy

        def _apply() -> None:
            st = tk.DISABLED if busy else tk.NORMAL
            self.btn_iniciar_envio.configure(state=st)
            self.btn_cargar_json.configure(state=st)
            self.btn_limpiar_cola.configure(state=st)
            self.btn_descargar_reportes.configure(state=st)
            self.btn_descargar_reporte_gasto.configure(state=st)

        self.root.after(0, _apply)

    # ------------------------------------------------------------------
    # ACCIONES PESTAÑA 1: REGISTRO DE NOTAS SIAF
    # ------------------------------------------------------------------

    def _cargar_json_manual(self) -> None:
        ruta = filedialog.askopenfilename(
            title="Seleccionar archivo lote_notas_siaf.json",
            initialdir=str(siaf_core.WORK_DIRS["cola_notas"]),
            filetypes=[("Archivos JSON", "*.json"), ("Todos los archivos", "*.*")],
        )
        if not ruta:
            return
        try:
            api_url, target_url, notas = siaf_core.cargar_lote_notas(Path(ruta))
            if not notas:
                messagebox.showwarning(
                    "Archivo vacío",
                    "El archivo seleccionado no contiene notas válidas en el campo 'notas'.",
                    parent=self.root,
                )
                return
            with self.state.lock:
                self.state.notas = notas
                if api_url:
                    self.state.api_url = api_url
                self.state.target_url = target_url
            self._on_lote_loaded_ui(len(notas), desde_web=False)
        except Exception as exc:
            messagebox.showerror(
                "Error al leer JSON",
                f"No se pudo cargar el archivo:\n{exc}",
                parent=self.root,
            )

    def _limpiar_cola(self) -> None:
        with self.state.lock:
            if self.state.busy:
                return
            self.state.notas = []
        self._refresh_tree_notas()
        self._set_notas_progress(0, "Cola limpiada. En espera de notas...")

    def _iniciar_envio_notas(self) -> None:
        with self.state.lock:
            if self.state.busy:
                return
            notas = list(self.state.notas)
            api_url = self.state.api_url
            target_url = self.state.target_url
            session_token = self.state.session_token
            siaf_user = self.state.siaf_user
            siaf_password = self.state.siaf_password

        if not notas:
            messagebox.showinfo(
                "Sin notas en cola",
                "Envía un lote desde Gestor OPP Web o carga un archivo JSON primero.",
                parent=self.root,
            )
            return

        if siaf_core.sync_playwright is None:
            messagebox.showerror(
                "Playwright no disponible",
                "No se encontró Playwright en el entorno virtual. Ejecuta iniciar_gestor_opp.bat para completar la instalación.",
                parent=self.root,
            )
            return

        dry_run = bool(self.dry_run_var.get())
        forzar_e1 = bool(self.forzar_e1_var.get())

        self._set_controls_busy(True)
        worker = threading.Thread(
            target=self._worker_enviar_notas,
            args=(notas, api_url, target_url, session_token, dry_run, forzar_e1, siaf_user, siaf_password),
            daemon=True,
        )
        worker.start()

    def _worker_enviar_notas(
        self,
        notas: List[Dict[str, Any]],
        api_url: str,
        target_url: str,
        session_token: str,
        dry_run: bool,
        forzar_e1: bool,
        siaf_user: str = "",
        siaf_password: str = "",
    ) -> None:
        resultados: List[Dict[str, Any]] = []
        ts_lote = siaf_core.timestamp_slug()
        log_path = siaf_core.WORK_DIRS["logs"] / f"resultado_notas_{ts_lote}.json"
        total_notas = len(notas)

        try:
            self._set_notas_progress(
                2, "Abriendo navegador Chromium para iniciar sesión en SIAF Web..."
            )
            with siaf_core.sync_playwright() as pw:
                browser = siaf_core.lanzar_navegador_siaf(pw, headless=False)
                try:
                    context = browser.new_context(accept_downloads=True)
                    page = context.new_page()

                    print(f"[INFO] Abriendo SIAF Web: {target_url}")
                    page.goto(target_url, wait_until="domcontentloaded")

                    prefilled = False
                    try:
                        prefilled = siaf_core.autocompletar_login_siaf(page, siaf_user, siaf_password)
                    except Exception as exc_prefill:
                        print(f"[AVISO] No se pudo autocompletar el login SIAF: {exc_prefill}")

                    if prefilled:
                        msg_login = (
                            "Se autocompletaron su usuario (DNI) y contraseña SIAF.\n\n"
                            "Ingrese únicamente el código CAPTCHA e inicie sesión en SIAF Web; "
                            "luego haga clic en Continuar.\n\n"
                            "El navegador se cerrará automáticamente al finalizar el lote."
                        )
                    else:
                        msg_login = (
                            "Inicie sesión en SIAF Web (usuario, clave y captcha) en la ventana del navegador "
                            "y haga clic en Continuar.\n\n"
                            "El navegador se cerrará automáticamente al finalizar el lote."
                        )

                    ok_login = self._esperar_login_grafico(msg_login)
                    if not ok_login:
                        print("[AVISO] Envío cancelado por el usuario antes de iniciar.")
                        self._set_notas_progress(0, "Envío cancelado por el usuario.")
                        return

                    self._set_notas_progress(5, "Verificando módulo Presupuestal Pliego...")
                    siaf_core.asegurar_modulo_pliego(page, self.selectores)

                    for idx, nota in enumerate(notas):
                        req_code = str(
                            nota.get("numero_requerimiento")
                            or nota.get("requerimiento_id")
                            or f"nota_{idx + 1}"
                        )
                        rubro_cod = str(nota.get("rubro_cod") or "")
                        base_pct = 5.0 + (idx / total_notas) * 95.0
                        span_pct = 95.0 / total_notas

                        def stage_pct(frac: float, label: str) -> None:
                            self._set_notas_progress(
                                base_pct + span_pct * frac,
                                f"[{idx + 1}/{total_notas}] {req_code} (Rubro {rubro_cod}) — {label}",
                            )

                        print(
                            f"\n[{idx + 1}/{total_notas}] Procesando {req_code} (Rubro {rubro_cod})..."
                        )
                        registro: Dict[str, Any] = {
                            "indice": idx + 1,
                            "dry_run": dry_run,
                            "forzar_etapa1": forzar_e1,
                            "requerimiento_id": nota.get("requerimiento_id", ""),
                            "numero_requerimiento": req_code,
                            "rubro_cod": rubro_cod,
                            "monto_total": nota.get("monto_total", 0),
                            "nro_nota_siaf": "",
                            "nro_nota_pca": "",
                            "nro_priorizacion_pca": "",
                            "estado_siaf": "DRY_RUN" if dry_run else "ERROR",
                            "etapa1": {},
                            "etapa2": {},
                            "etapa3": {},
                            "etapa4": {},
                            "api_sync": {},
                            "error": "",
                            "screenshot_error": "",
                            "procesado_at": datetime.datetime.now().isoformat(),
                        }

                        try:
                            # Etapa 1 (0% -> 20% de la nota)
                            stage_pct(0.05, "Etapa 1: Verificando clasificadores de gasto...")
                            self._update_nota_row_ui(idx, "", "Etapa 1...")
                            registro["etapa1"] = siaf_core.ejecutar_etapa1_clasificadores(
                                page,
                                nota,
                                self.selectores,
                                forzar_etapa1=forzar_e1,
                                dry_run=dry_run,
                            )

                            # Etapa 2 (20% -> 50% de la nota)
                            stage_pct(0.25, "Etapa 2: Registrando Nota Tipo 003 y Verificación...")
                            self._update_nota_row_ui(idx, "", "Etapa 2...")

                            def _guardar_resumen_ajuste_gui(resumen: Dict[str, Any]) -> None:
                                nro_tmp = str(resumen.get("nro_nota_siaf") or "")
                                registro["nro_nota_siaf"] = nro_tmp
                                registro["resumen_ajuste"] = resumen
                                self._update_nota_row_ui(idx, nro_tmp, "Esperando confirmación...")
                                stage_pct(
                                    0.45,
                                    f"Pausa previa a Verificación (Nota N.° {nro_tmp} en PENDIENTE)...",
                                )
                                siaf_core._guardar_json_log(
                                    log_path,
                                    {"dry_run": dry_run, "resultados": resultados + [registro]},
                                )

                            nro_nota, info_e2 = siaf_core.ejecutar_etapa2_nota_modificacion(
                                page,
                                nota,
                                self.selectores,
                                dry_run=dry_run,
                                confirmar_continuar_ajuste=self.confirmar_continuar_ajuste,
                                on_resumen_ajuste=_guardar_resumen_ajuste_gui,
                            )
                            registro["nro_nota_siaf"] = nro_nota
                            registro["etapa2"] = info_e2
                            registro["monto_total"] = nota.get("monto_total", registro["monto_total"])
                            if info_e2.get("resumen_ajuste") is not None:
                                registro["resumen_ajuste"] = info_e2["resumen_ajuste"]
                            if "continuar_aprobacion" in info_e2:
                                registro["continuar_aprobacion"] = bool(info_e2["continuar_aprobacion"])

                            if dry_run:
                                self._update_nota_row_ui(idx, nro_nota, "Simulada")
                                stage_pct(0.55, "Etapa 3: Validando Aprobación (simulación)...")
                                registro["etapa3"] = siaf_core.ejecutar_etapa3_aprobacion(
                                    page, nota, nro_nota, self.selectores, dry_run=True
                                )
                                stage_pct(0.80, "Etapa 4: Validando Priorización PCA (simulación)...")
                                registro["etapa4"] = siaf_core.ejecutar_etapa4_priorizacion_pca(
                                    page, nota, self.selectores, dry_run=True
                                )
                                registro["estado_siaf"] = "DRY_RUN_OK"
                                self._update_nota_row_ui(idx, "SIMULACIÓN", "SIMULACIÓN OK")
                            elif info_e2.get("continuar_aprobacion") is False:
                                registro["continuar_aprobacion"] = False
                                registro["estado_siaf"] = "REGISTRADO_SIAF"
                                stage_pct(0.92, "Sincronizando Nota en PENDIENTE con Gestor OPP...")
                                registro["api_sync"] = siaf_core.reportar_a_gestor_opp(
                                    api_url, session_token, nota, nro_nota, "REGISTRADO_SIAF"
                                )
                                self._update_nota_row_ui(idx, nro_nota, "REGISTRADO_SIAF (PENDIENTE)")
                            else:
                                self._update_nota_row_ui(idx, nro_nota, "Verificada" if nro_nota else "Simulada")
                                estado_final = "APROBADO_SIAF"
                                try:
                                    # Etapa 3 (50% -> 70%)
                                    stage_pct(0.55, f"Etapa 3: Aprobando Nota N° {nro_nota}...")
                                    self._update_nota_row_ui(idx, nro_nota, "Etapa 3...")
                                    registro["etapa3"] = siaf_core.ejecutar_etapa3_aprobacion(
                                        page, nota, nro_nota, self.selectores, dry_run=False
                                    )

                                    # Etapa 4 (70% -> 90%)
                                    stage_pct(0.75, "Etapa 4: Priorización y Aprobación PCA...")
                                    self._update_nota_row_ui(idx, nro_nota, "Etapa 4 (PCA)...")
                                    registro["etapa4"] = siaf_core.ejecutar_etapa4_priorizacion_pca(
                                        page, nota, self.selectores, dry_run=False
                                    )
                                except Exception as exc_post:
                                    estado_final = "REGISTRADO_SIAF"
                                    registro["error"] = (
                                        f"Registrada y verificada N° {nro_nota}, pendiente aprobación/PCA: {exc_post}"
                                    )
                                    shot = (
                                        siaf_core.WORK_DIRS["logs"]
                                        / f"error_{siaf_core.sanitize_filename(req_code)}_post.png"
                                    )
                                    try:
                                        page.screenshot(path=str(shot), full_page=True)
                                        registro["screenshot_error"] = str(shot)
                                    except Exception:
                                        pass
                                    print(f"  [AVISO] {registro['error']}")

                                # Sincronización con Gestor OPP (90% -> 100%)
                                nro_nota_pca = str((registro.get("etapa4") or {}).get("nro_nota_pca") or "").strip()
                                registro["nro_nota_pca"] = nro_nota_pca
                                registro["nro_priorizacion_pca"] = nro_nota_pca
                                stage_pct(0.92, "Sincronizando estado con Gestor OPP...")
                                registro["estado_siaf"] = estado_final
                                registro["api_sync"] = siaf_core.reportar_a_gestor_opp(
                                    api_url,
                                    session_token,
                                    nota,
                                    nro_nota,
                                    estado_final,
                                    nro_nota_pca=nro_nota_pca,
                                )
                                self._update_nota_row_ui(idx, nro_nota, estado_final)

                            stage_pct(1.0, "Completado")
                        except Exception as exc:
                            registro["error"] = str(exc)
                            shot = (
                                siaf_core.WORK_DIRS["logs"]
                                / f"error_{siaf_core.sanitize_filename(req_code)}.png"
                            )
                            try:
                                page.screenshot(path=str(shot), full_page=True)
                                registro["screenshot_error"] = str(shot)
                            except Exception:
                                pass
                            print(f"  [ERROR] Falló {req_code}: {exc}")
                            print(f"  [LOG] Captura guardada en: {shot}")
                            self._update_nota_row_ui(idx, registro["nro_nota_siaf"], "ERROR")
                            resultados.append(registro)
                            siaf_core._guardar_json_log(
                                log_path, {"dry_run": dry_run, "resultados": resultados}
                            )
                            if idx + 1 < total_notas:
                                if not self._preguntar_continuar_error(req_code, str(exc)):
                                    break
                            continue

                        resultados.append(registro)
                        siaf_core._guardar_json_log(
                            log_path, {"dry_run": dry_run, "resultados": resultados}
                        )
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass

            siaf_core._guardar_json_log(
                log_path, {"dry_run": dry_run, "resultados": resultados}
            )
            ok_count = sum(
                1
                for r in resultados
                if r.get("estado_siaf") in ("APROBADO_SIAF", "REGISTRADO_SIAF", "DRY_RUN_OK")
            )
            self._set_notas_progress(
                100,
                f"Proceso finalizado: {ok_count}/{len(resultados)} nota(s) procesada(s). Log guardado.",
            )
            print(f"\n[OK] Resumen guardado en: {log_path}")
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "Proceso finalizado",
                    f"Envío SIAF finalizado.\n\n"
                    f"Notas procesadas correctamente: {ok_count} de {len(resultados)}\n"
                    f"Resumen guardado en:\n{log_path}",
                    parent=self.root,
                ),
            )
        except Exception as fatal_exc:
            print(f"[ERROR] Error general en el envío SIAF: {fatal_exc}")
            self._set_notas_progress(0, f"Error general: {fatal_exc}")
            self.root.after(
                0,
                lambda: messagebox.showerror(
                    "Error en envío SIAF",
                    f"Ocurrió un error inesperado:\n\n{fatal_exc}",
                    parent=self.root,
                ),
            )
        finally:
            self._set_controls_busy(False)

    # ------------------------------------------------------------------
    # ACCIONES PESTAÑA 2: DESCARGA DE REPORTES SIAF
    # ------------------------------------------------------------------

    def _ejecutar_descarga_reporte_siaf_core(
        self,
        tipo: str,
        anio: Optional[str],
        desde_web: bool = False,
        incluir_base64: bool = False,
        siaf_user: str = "",
        siaf_password: str = "",
    ) -> Dict[str, Any]:
        """
        Ejecuta descargar_reporte_siaf abriendo una sesión nueva de navegador en SIAF Web
        (autocompletando credenciales en memoria si están disponibles) y cerrando el navegador
        automáticamente al concluir.
        """
        tipo_norm = str(tipo or "G").strip().upper()
        anio_eff = str(anio or self.rep_anio_var.get() or datetime.datetime.now().year).strip()
        etiqueta = "ReporteGasto" if tipo_norm == "G" else "ReporteIngreso"
        origen = "Gestor OPP Web" if desde_web else "botón manual"

        with self.state.lock:
            if self.state.busy:
                raise RuntimeError(
                    "Gestor OPP SIAF está procesando otra operación en curso. Espera a que finalice."
                )
            self.state.busy = True
            eff_user = str(siaf_user or self.state.siaf_user or "").strip()
            eff_pwd = str(siaf_password or self.state.siaf_password or "")

        self._set_controls_busy(True)
        try:
            self.root.after(0, lambda: self.notebook.select(self.tab_reportes))
            if desde_web:
                self.root.after(0, self._mostrar_ventana)

            self._set_reportes_progress(
                10,
                f"Preparando descarga de {etiqueta} {anio_eff} desde SIAF Web ({origen})...",
            )
            self._append_rep_log(
                f"[INFO] Iniciando descarga automática de {etiqueta} (tipo={tipo_norm}, ejercicio={anio_eff}) vía {origen}..."
            )

            def _login_cb(msg: str) -> bool:
                self.root.after(0, self._mostrar_ventana)
                return self._esperar_login_grafico(msg)

            def _task(page: Any) -> Dict[str, Any]:
                self._set_reportes_progress(
                    35,
                    f"Navegando a Exportar Información Presupuestaria ({etiqueta} {anio_eff})...",
                )
                return siaf_core.descargar_reporte_siaf(
                    page,
                    tipo=tipo_norm,
                    anio=anio_eff,
                    selectores=self.selectores,
                )

            res = self.siaf_session.run_with_page(
                _task,
                _login_cb,
                timeout=300.0,
                siaf_user=eff_user,
                siaf_password=eff_pwd,
            )
            ruta = Path(str(res["ruta_archivo"]))

            self._set_reportes_progress(
                100,
                f"{res['nombre_archivo']} descargado ({int(res['tamano_bytes']):,} bytes).",
            )
            self._append_rep_log(
                f"[OK] {res['nombre_archivo']} guardado ({int(res['tamano_bytes']):,} bytes)\n"
                f"     Ruta: {ruta}"
            )
            self._append_log(
                f"[OK] Reporte SIAF descargado: {res['nombre_archivo']} -> {ruta}"
            )

            payload_out: Dict[str, Any] = dict(res)
            ext = ruta.suffix.lower()
            payload_out["mime_type"] = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if ext == ".xlsx"
                else "application/vnd.ms-excel"
            )
            if incluir_base64:
                raw_bytes = ruta.read_bytes()
                payload_out["content_base64"] = base64.b64encode(raw_bytes).decode("ascii")
            return payload_out
        except Exception as exc:
            self._set_reportes_progress(0, f"Error al descargar {etiqueta}: {exc}")
            self._append_rep_log(f"[ERROR] Descarga {etiqueta}: {exc}")
            raise
        finally:
            self._set_controls_busy(False)

    def _handle_bridge_download_reporte(
        self,
        tipo: str,
        anio: Optional[str],
        siaf_user: str = "",
        siaf_password: str = "",
    ) -> Tuple[int, Dict[str, Any]]:
        """Handler HTTP local para POST /api/siaf/descargar-reporte."""
        with self.state.lock:
            if self.state.busy:
                return 409, {
                    "ok": False,
                    "error": "Gestor OPP SIAF está ocupado ejecutando otra operación. Intenta al finalizar.",
                }
        try:
            res = self._ejecutar_descarga_reporte_siaf_core(
                tipo=tipo,
                anio=anio,
                desde_web=True,
                incluir_base64=True,
                siaf_user=siaf_user,
                siaf_password=siaf_password,
            )
            return 200, res
        except Exception as exc:
            return 500, {"ok": False, "error": str(exc)}

    def _iniciar_descarga_reporte_gasto(self) -> None:
        """Dispara manualmente la descarga calibrada de ReporteGasto.xls desde SIAF Web."""
        with self.state.lock:
            if self.state.busy:
                return

        if siaf_core.sync_playwright is None:
            messagebox.showerror(
                "Playwright no disponible",
                "No se encontró Playwright en el entorno virtual. Ejecuta iniciar_gestor_opp.bat para completar la instalación.",
                parent=self.root,
            )
            return

        anio = self.rep_anio_var.get().strip() or str(datetime.datetime.now().year)

        def _worker() -> None:
            try:
                res = self._ejecutar_descarga_reporte_siaf_core(
                    tipo="G",
                    anio=anio,
                    desde_web=False,
                    incluir_base64=False,
                )
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "ReporteGasto descargado",
                        f"ReporteGasto descargado correctamente desde SIAF Web.\n\n"
                        f"Archivo: {res.get('nombre_archivo')}\n"
                        f"Tamaño: {int(res.get('tamano_bytes') or 0):,} bytes\n"
                        f"Ruta:\n{res.get('ruta_archivo')}",
                        parent=self.root,
                    ),
                )
            except Exception as exc:
                self.root.after(
                    0,
                    lambda: messagebox.showerror(
                        "Error al descargar ReporteGasto",
                        f"No se pudo descargar ReporteGasto desde SIAF Web:\n\n{exc}",
                        parent=self.root,
                    ),
                )

        threading.Thread(target=_worker, name="GestorOppDescargarReporteGasto", daemon=True).start()

    def _iniciar_descarga_reportes(self) -> None:
        with self.state.lock:
            if self.state.busy:
                return

        seleccionados = [
            clave for clave, var in self.reportes_vars.items() if var.get()
        ]
        if not seleccionados:
            messagebox.showwarning(
                "Sin selección",
                "Marca al menos un reporte SIAF para descargar.",
                parent=self.root,
            )
            return

        if siaf_core.sync_playwright is None:
            messagebox.showerror(
                "Playwright no disponible",
                "No se encontró Playwright en el entorno virtual. Ejecuta iniciar_gestor_opp.bat para completar la instalación.",
                parent=self.root,
            )
            return

        anio = self.rep_anio_var.get().strip() or str(datetime.datetime.now().year)
        mes_raw = self.rep_mes_var.get().strip()
        mes = "" if mes_raw == "Todos" else mes_raw.zfill(2)

        self._set_controls_busy(True)
        worker = threading.Thread(
            target=self._worker_descargar_reportes,
            args=(seleccionados, anio, mes),
            daemon=True,
        )
        worker.start()

    def _worker_descargar_reportes(
        self,
        seleccionados: List[str],
        anio: str,
        mes: str,
    ) -> None:
        resultados: List[Dict[str, Any]] = []
        log_path = (
            siaf_core.WORK_DIRS["logs"]
            / f"resultado_reportes_{siaf_core.timestamp_slug()}.json"
        )
        total = len(seleccionados)
        with self.state.lock:
            eff_user = self.state.siaf_user
            eff_pwd = self.state.siaf_password

        try:
            self._set_reportes_progress(
                2, "Abriendo navegador Chromium para iniciar sesión en SIAF Web..."
            )
            self._append_rep_log(
                f"Iniciando descarga de {total} reporte(s) (Ejercicio {anio}, Mes {mes or 'Todos'})..."
            )

            with siaf_core.sync_playwright() as pw:
                browser = siaf_core.lanzar_navegador_siaf(pw, headless=False)
                try:
                    context = browser.new_context(accept_downloads=True)
                    page = context.new_page()

                    page.goto(siaf_core.DEFAULT_LOGIN_URL, wait_until="domcontentloaded")
                    prefilled = False
                    try:
                        prefilled = siaf_core.autocompletar_login_siaf(page, eff_user, eff_pwd)
                    except Exception:
                        pass
                    msg_login = (
                        "Se autocompletaron su usuario (DNI) y contraseña SIAF.\n\n"
                        "Ingrese únicamente el código CAPTCHA e inicie sesión en SIAF Web; "
                        "luego haga clic en Continuar para iniciar la descarga de reportes.\n\n"
                        "El navegador se cerrará automáticamente al terminar."
                        if prefilled
                        else "Inicie sesión en SIAF Web (usuario, clave y captcha) en la ventana del navegador "
                        "y haga clic en Continuar para iniciar la descarga de reportes.\n\n"
                        "El navegador se cerrará automáticamente al terminar."
                    )
                    ok_login = self._esperar_login_grafico(msg_login)
                    if not ok_login:
                        self._append_rep_log("Descarga cancelada por el usuario.")
                        self._set_reportes_progress(0, "Descarga cancelada por el usuario.")
                        return

                    self._set_reportes_progress(8, "Verificando módulo Presupuestal Pliego...")
                    siaf_core.asegurar_modulo_pliego(page, self.selectores)

                    for idx, clave in enumerate(seleccionados):
                        pct_ini = 10 + (idx / total) * 88
                        self._set_reportes_progress(
                            pct_ini, f"[{idx + 1}/{total}] Descargando {clave}..."
                        )
                        try:
                            res = siaf_core.descargar_reporte_individual(
                                page, clave, anio, mes, self.selectores
                            )
                            resultados.append(res)
                            self._append_rep_log(f"[OK] {res['nombre']} -> {res['archivo']}")
                        except Exception as exc:
                            shot = (
                                siaf_core.WORK_DIRS["logs"]
                                / f"error_{siaf_core.sanitize_filename(clave)}_{siaf_core.timestamp_slug()}.png"
                            )
                            try:
                                page.screenshot(path=str(shot), full_page=True)
                            except Exception:
                                pass
                            self._append_rep_log(f"[ERROR] {clave}: {exc}")
                            resultados.append(
                                {
                                    "reporte": clave,
                                    "estado": "ERROR",
                                    "error": str(exc),
                                    "screenshot_error": str(shot),
                                    "descargado_at": datetime.datetime.now().isoformat(),
                                }
                            )
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass

            siaf_core._guardar_json_log(
                log_path, {"anio": anio, "mes": mes, "resultados": resultados}
            )
            ok_count = sum(1 for r in resultados if r.get("estado") == "OK")
            self._set_reportes_progress(
                100,
                f"Descarga finalizada: {ok_count}/{total} reporte(s) guardado(s).",
            )
            self._append_rep_log(f"Resumen guardado en: {log_path}")
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "Descarga finalizada",
                    f"Se descargaron {ok_count} de {total} reportes SIAF.\n\n"
                    f"Carpeta: {siaf_core.BASE_DIR / 'datos' / 'reportes_siaf'}",
                    parent=self.root,
                ),
            )
        except Exception as fatal_exc:
            self._append_rep_log(f"[ERROR] Error general: {fatal_exc}")
            self._set_reportes_progress(0, f"Error general: {fatal_exc}")
            self.root.after(
                0,
                lambda: messagebox.showerror(
                    "Error al descargar reportes",
                    f"Ocurrió un error inesperado:\n\n{fatal_exc}",
                    parent=self.root,
                ),
            )
        finally:
            self._set_controls_busy(False)

    # ------------------------------------------------------------------
    # BANDEJA DEL SISTEMA (ÍCONOS OCULTOS), AUTOSTART Y CIERRE LIMPIO
    # ------------------------------------------------------------------

    def _start_tray_icon(self) -> None:
        if pystray is None:
            self.tray_active = False
            self._append_log(
                "[AVISO] pystray no está instalado; el aplicativo correrá en ventana estándar."
            )
            return

        icon_img = _crear_icono_tray_pil(64)
        if icon_img is None:
            self.tray_active = False
            return

        def _menu_abrir(icon: Any, item: Any) -> None:
            self.root.after(0, self._mostrar_ventana)

        def _menu_toggle_autostart(icon: Any, item: Any) -> None:
            self.root.after(0, self._toggle_autostart_from_tray)

        def _menu_salir(icon: Any, item: Any) -> None:
            self.root.after(0, self._salir_definitivo)

        menu = pystray.Menu(
            pystray.MenuItem("Abrir Gestor OPP", _menu_abrir, default=True),
            pystray.MenuItem(
                "Iniciar con Windows",
                _menu_toggle_autostart,
                checked=lambda _: bool(self.autostart_var.get()),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Salir", _menu_salir),
        )
        self.tray_icon = pystray.Icon(
            "GestorOPPSIAF",
            icon_img,
            "Gestor OPP — Aplicativo Local SIAF",
            menu,
        )
        self.tray_active = True
        tray_thread = threading.Thread(
            target=self._run_tray_thread,
            name="GestorOppSystemTray",
            daemon=True,
        )
        tray_thread.start()

    def _run_tray_thread(self) -> None:
        try:
            if self.tray_icon is not None:
                self.tray_icon.run()
        except Exception as exc:
            self.tray_active = False
            self._append_log(f"[AVISO] Bandeja del sistema no disponible: {exc}")

    def _handle_bridge_show_requested(self) -> None:
        self.root.after(0, self._mostrar_ventana)

    def _mostrar_ventana(self) -> None:
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(250, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:
            pass

    def _ocultar_en_bandeja(self) -> None:
        if self._exiting:
            return
        if not self.tray_active:
            self._salir_definitivo()
            return
        try:
            self.root.withdraw()
        except Exception:
            pass
        if not self._tray_notified and self.tray_icon is not None:
            self._tray_notified = True
            try:
                self.tray_icon.notify(
                    "Gestor OPP sigue activo en íconos ocultos",
                    "Gestor OPP — Aplicativo Local SIAF",
                )
            except Exception:
                pass

    def _on_window_unmap(self, event: Any) -> None:
        if event.widget is self.root and not self._exiting and self.tray_active:
            try:
                if self.root.state() == "iconic":
                    self.root.after(50, self._ocultar_en_bandeja)
            except Exception:
                pass

    def _on_window_close_click(self) -> None:
        if self.tray_active:
            self._ocultar_en_bandeja()
        else:
            self._salir_definitivo()

    def _on_toggle_autostart_ui(self) -> None:
        desired = bool(self.autostart_var.get())
        ok, msg = set_windows_autostart(desired)
        if not ok:
            self.autostart_var.set(is_windows_autostart_enabled())
            messagebox.showwarning("Inicio con Windows", msg, parent=self.root)
        else:
            self._append_log(f"[INFO] {msg}")
            if self.tray_icon is not None:
                try:
                    self.tray_icon.update_menu()
                except Exception:
                    pass

    def _toggle_autostart_from_tray(self) -> None:
        next_val = not bool(self.autostart_var.get())
        self.autostart_var.set(next_val)
        self._on_toggle_autostart_ui()

    # ------------------------------------------------------------------
    # ACTUALIZACIÓN INTERNA Y CONFIGURACIÓN DE CARPETA DE DATOS
    # ------------------------------------------------------------------

    def _refresh_update_button_ui(self, status: Dict[str, Any]) -> None:
        def _apply() -> None:
            app_ver = updater.resolve_installed_app_version(
                self.install_dir, self.config, sync_config=True
            )
            self.version_badge_var.set(f"v{app_ver}")
            if status.get("update_available"):
                latest = str(status.get("latest_app_version") or app_ver)
                self.btn_update_app.configure(
                    text=f"Actualizar ahora (v{latest})",
                    bg=GOLD_ACCENT,
                    fg=NAVY_PRIMARY,
                    activebackground="#FDE68A",
                    activeforeground=NAVY_PRIMARY,
                )
            else:
                self.btn_update_app.configure(
                    text="Buscar actualización",
                    bg="#FFFFFF",
                    fg=NAVY_PRIMARY,
                    activebackground="#DCE7F4",
                    activeforeground=NAVY_PRIMARY,
                )

        self.root.after(0, _apply)

    def _schedule_background_update_check(self) -> None:
        if self._exiting or self._checking_update:
            return

        def _worker() -> None:
            res = self._handle_bridge_check_update()
            if res.get("ok") and res.get("update_available"):
                latest = res.get("latest_app_version") or res.get("latest_core_version")
                self._append_log(
                    f"[INFO] Nueva versión disponible de Gestor OPP SIAF: v{latest} "
                    f"(modo: {res.get('mode')}). Haz clic en 'Actualizar ahora' para aplicarla."
                )

        threading.Thread(target=_worker, name="GestorOppAutoCheckUpdate", daemon=True).start()

    def _handle_bridge_check_update(self) -> Dict[str, Any]:
        with self.state.lock:
            cfg_copy = dict(self.config)
        self._checking_update = True
        try:
            res = updater.check_for_updates(cfg_copy)
            self.state.set_update_status(res)
            self._refresh_update_button_ui(res)
            return res
        finally:
            self._checking_update = False

    def _relaunch_current_process(self) -> None:
        """Relanza el aplicativo desde <install_dir>\\Gestor_OPP_SIAF.exe (o script Python en desarrollo)."""
        relaunch_args: List[str] = ["--actualizado"]
        if getattr(sys, "frozen", False):
            target_exe = self.install_dir / updater.EXE_FILENAME
            if not target_exe.exists():
                target_exe = Path(sys.executable).resolve()
            cmd = [str(target_exe)] + relaunch_args
            cwd = str(target_exe.parent)
        else:
            py_exe = Path(sys.executable).resolve()
            script = Path(__file__).resolve()
            cmd = [str(py_exe), str(script)] + relaunch_args
            cwd = str(script.parent)

        kwargs: Dict[str, Any] = {"cwd": cwd, "close_fds": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        try:
            subprocess.Popen(cmd, **kwargs)
        except Exception as exc:
            print(f"[AVISO] No se pudo relanzar automáticamente el aplicativo: {exc}")

    def _schedule_exit_and_optional_relaunch(self, relaunch: bool, delay_sec: float = 0.8) -> None:
        def _do() -> None:
            time.sleep(delay_sec)
            if relaunch:
                self._relaunch_current_process()
            self.root.after(0, self._salir_silencioso)

        threading.Thread(target=_do, name="GestorOppRestartWorker", daemon=True).start()

    def _apply_update_core(self, from_web: bool = False) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            if self.state.busy or self._applying_update:
                return 409, {
                    "ok": False,
                    "error": "Gestor OPP SIAF está ocupado ejecutando otra operación. Intenta al finalizar.",
                }
            self._applying_update = True
            cfg_copy = dict(self.config)

        try:
            check_res = updater.check_for_updates(cfg_copy)
            self.state.set_update_status(check_res)
            self._refresh_update_button_ui(check_res)

            if not check_res.get("ok"):
                return 502, {
                    "ok": False,
                    "mode": "none",
                    "updated": False,
                    "restarting": False,
                    "error": str(
                        check_res.get("error") or "No se pudo consultar el servidor de actualizaciones."
                    ),
                }

            mode = str(check_res.get("mode") or "none")
            current_ver = str(check_res.get("current_app_version") or updater.DEFAULT_APP_VERSION)
            latest_ver = str(check_res.get("latest_app_version") or current_ver)
            manifest = check_res.get("manifest")

            if mode == "none" or not check_res.get("update_available") or not isinstance(manifest, dict):
                return 200, {
                    "ok": True,
                    "mode": "none",
                    "updated": False,
                    "current_version": current_ver,
                    "latest_version": latest_ver,
                    "restarting": False,
                    "message": f"Ya cuentas con la última versión instalada (v{current_ver}).",
                }

            def _progress(downloaded: int, total: int, label: str) -> None:
                if total > 0:
                    pct = min(99.0, (downloaded / total) * 100.0)
                    self._set_notas_progress(pct, f"{label} ({pct:.0f}%)")
                else:
                    self._set_notas_progress(50.0, label)

            self._append_log(
                f"[INFO] Iniciando actualización interna ({mode}) v{current_ver} -> v{latest_ver}..."
            )
            self._set_notas_progress(10.0, f"Descargando actualización v{latest_ver}...")

            if mode == "hot":
                updater.apply_hot_update(self.install_dir, manifest, progress_cb=_progress)
                self.config = updater.read_config(self.install_dir)
                self.state.set_config(self.config)
                self._set_notas_progress(100.0, f"Actualización v{latest_ver} lista. Reiniciando...")
                self._append_log(
                    f"[OK] Actualización v{latest_ver} aplicada correctamente. Reiniciando aplicativo..."
                )
                self._schedule_exit_and_optional_relaunch(relaunch=True, delay_sec=0.8)
                return 200, {
                    "ok": True,
                    "mode": "hot",
                    "updated": True,
                    "current_version": current_ver,
                    "latest_version": latest_ver,
                    "restarting": True,
                    "message": f"Actualizado a v{latest_ver}. Reiniciando Gestor OPP SIAF...",
                }

            # mode == "exe"
            updater.apply_exe_update(
                install_dir=self.install_dir,
                manifest=manifest,
                current_pid=os.getpid(),
                relaunch_args=["--actualizado"],
                progress_cb=_progress,
            )
            self._set_notas_progress(
                100.0, f"Nuevo ejecutable v{latest_ver} verificado. Reiniciando..."
            )
            self._append_log(
                f"[OK] Nuevo ejecutable v{latest_ver} verificado por SHA-256. Reemplazando y reiniciando..."
            )
            self._schedule_exit_and_optional_relaunch(relaunch=False, delay_sec=0.8)
            return 200, {
                "ok": True,
                "mode": "exe",
                "updated": True,
                "current_version": current_ver,
                "latest_version": latest_ver,
                "restarting": True,
                "message": f"Nuevo ejecutable v{latest_ver} descargado y verificado. Reiniciando...",
            }
        except Exception as exc:
            self._set_notas_progress(0.0, f"Error de actualización: {exc}")
            self._append_log(f"[ERROR] No se pudo completar la actualización: {exc}")
            return 500, {
                "ok": False,
                "mode": "none",
                "updated": False,
                "restarting": False,
                "error": str(exc),
            }
        finally:
            self._applying_update = False

    def _handle_bridge_apply_update(self) -> Tuple[int, Dict[str, Any]]:
        return self._apply_update_core(from_web=True)

    def _handle_bridge_shutdown(self) -> None:
        self.root.after(0, self._salir_silencioso)

    def _on_click_update_button(self) -> None:
        with self.state.lock:
            is_busy = self.state.busy or self._applying_update
            cached_avail = bool(self.state.update_status.get("update_available", False))
            cached_latest = str(self.state.update_status.get("latest_app_version") or "")
            cached_notes = str(self.state.update_status.get("notes") or "")

        if is_busy:
            messagebox.showwarning(
                "Operación en curso",
                "Espera a que finalice la operación actual antes de actualizar.",
                parent=self.root,
            )
            return

        if cached_avail:
            notes_block = f"\n\nNovedades:\n{cached_notes}" if cached_notes else ""
            if not messagebox.askyesno(
                "Actualizar Gestor OPP SIAF",
                f"Se instalará la versión v{cached_latest} manteniendo intactos tus datos, "
                f"reportes y configuración.{notes_block}\n\n¿Deseas actualizar ahora?",
                parent=self.root,
            ):
                return

            def _apply_worker() -> None:
                status_code, res = self._apply_update_core(from_web=False)
                if not res.get("ok"):
                    self.root.after(
                        0,
                        lambda: messagebox.showerror(
                            "Error al actualizar",
                            f"No se pudo aplicar la actualización (HTTP {status_code}):\n\n"
                            f"{res.get('error', 'Error desconocido')}",
                            parent=self.root,
                        ),
                    )

            threading.Thread(target=_apply_worker, name="GestorOppApplyUpdate", daemon=True).start()
            return

        # Si aún no hay actualización detectada, consultar primero al servidor
        self.btn_update_app.configure(state=tk.DISABLED, text="Verificando...")

        def _check_worker() -> None:
            res = self._handle_bridge_check_update()
            self.root.after(0, lambda: self.btn_update_app.configure(state=tk.NORMAL))
            if not res.get("ok"):
                self.root.after(
                    0,
                    lambda: messagebox.showwarning(
                        "Sin conexión al servidor de actualizaciones",
                        str(res.get("error") or "No se pudo verificar actualizaciones."),
                        parent=self.root,
                    ),
                )
                return

            if res.get("update_available"):
                latest = str(res.get("latest_app_version") or res.get("latest_core_version") or "")
                notes = str(res.get("notes") or "")
                notes_block = f"\n\nNovedades:\n{notes}" if notes else ""

                def _prompt_now() -> None:
                    if messagebox.askyesno(
                        "Nueva versión disponible",
                        f"Hay una nueva versión disponible: v{latest} "
                        f"(actual: v{res.get('current_app_version')}).{notes_block}\n\n"
                        "¿Deseas descargar y aplicar la actualización ahora?",
                        parent=self.root,
                    ):
                        threading.Thread(
                            target=self._apply_update_core,
                            kwargs={"from_web": False},
                            name="GestorOppApplyUpdate",
                            daemon=True,
                        ).start()

                self.root.after(0, _prompt_now)
            else:
                ver_now = str(res.get("current_app_version") or updater.DEFAULT_APP_VERSION)
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "Actualizaciones",
                        f"Gestor OPP SIAF está actualizado (v{ver_now}).",
                        parent=self.root,
                    ),
                )

        threading.Thread(target=_check_worker, name="GestorOppCheckUpdate", daemon=True).start()

    def _open_data_folder_modal(self) -> None:
        """Mini-modal para ver install_dir, cambiar data_dir y editar update_manifest_url."""
        dlg = tk.Toplevel(self.root)
        dlg.title("Carpeta de datos y configuración")
        dlg.configure(bg=SURFACE_BG)
        dlg.transient(self.root)
        dlg.resizable(False, False)

        win_w, win_h = 600, 370
        sw = dlg.winfo_screenwidth()
        sh = dlg.winfo_screenheight()
        dlg.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{(sh - win_h) // 2}")

        hdr = tk.Frame(dlg, bg=NAVY_PRIMARY, height=48)
        hdr.pack(fill=tk.X)
        hdr.pack_propagate(False)
        tk.Label(
            hdr,
            text="Carpeta de datos y origen de actualizaciones",
            font=("Segoe UI", 10, "bold"),
            bg=NAVY_PRIMARY,
            fg="#FFFFFF",
        ).pack(side=tk.LEFT, padx=16, pady=12)
        tk.Frame(dlg, bg=GOLD_ACCENT, height=3).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=SURFACE_BG)
        body.pack(fill=tk.BOTH, expand=True, padx=16, pady=14)

        card = tk.Frame(body, bg=CARD_BG, highlightbackground=BORDER_COLOR, highlightthickness=1)
        card.pack(fill=tk.BOTH, expand=True)
        cin = tk.Frame(card, bg=CARD_BG)
        cin.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

        # 1) install_dir (solo lectura)
        tk.Label(
            cin,
            text="Carpeta del programa (install_dir):",
            font=("Segoe UI", 8, "bold"),
            bg=CARD_BG,
            fg=TEXT_MUTED,
        ).pack(anchor=tk.W)
        inst_entry = tk.Entry(cin, font=("Segoe UI", 9), relief=tk.SOLID, bd=1)
        inst_entry.insert(0, str(self.install_dir))
        inst_entry.configure(state="readonly")
        inst_entry.pack(fill=tk.X, pady=(2, 10), ipady=3)

        # 2) data_dir (editable + selector)
        tk.Label(
            cin,
            text="Carpeta de datos (almacena datos\\ y logs\\):",
            font=("Segoe UI", 8, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(anchor=tk.W)
        dd_row = tk.Frame(cin, bg=CARD_BG)
        dd_row.pack(fill=tk.X, pady=(2, 10))
        data_dir_var = tk.StringVar(value=str(self.config.get("data_dir") or self.install_dir))
        tk.Entry(dd_row, textvariable=data_dir_var, font=("Segoe UI", 9), relief=tk.SOLID, bd=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True, ipady=3
        )

        def _pick_data_dir() -> None:
            chosen = filedialog.askdirectory(
                title="Seleccionar carpeta de datos (datos\\ y logs\\)",
                initialdir=data_dir_var.get() or str(self.install_dir),
                parent=dlg,
            )
            if chosen:
                data_dir_var.set(str(Path(chosen)))

        tk.Button(
            dd_row,
            text="Cambiar...",
            font=("Segoe UI", 8, "bold"),
            bg="#E8EFF7",
            fg=NAVY_PRIMARY,
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
            command=_pick_data_dir,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        # 3) update_manifest_url (editable para futura migración a servidor propio)
        tk.Label(
            cin,
            text="URL del manifiesto de actualizaciones (version.json):",
            font=("Segoe UI", 8, "bold"),
            bg=CARD_BG,
            fg=NAVY_PRIMARY,
        ).pack(anchor=tk.W)
        url_var = tk.StringVar(
            value=str(self.config.get("update_manifest_url") or updater.DEFAULT_MANIFEST_URL)
        )
        tk.Entry(cin, textvariable=url_var, font=("Segoe UI", 8), relief=tk.SOLID, bd=1).pack(
            fill=tk.X, pady=(2, 10), ipady=3
        )

        auto_upd_var = tk.BooleanVar(value=bool(self.config.get("auto_check_updates", True)))
        tk.Checkbutton(
            cin,
            text="Buscar actualizaciones automáticamente al iniciar",
            variable=auto_upd_var,
            bg=CARD_BG,
            fg=TEXT_DARK,
            activebackground=CARD_BG,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(anchor=tk.W)

        def _save_cfg() -> None:
            new_dd = data_dir_var.get().strip().strip('"')
            new_url = url_var.get().strip()
            if not new_dd:
                messagebox.showwarning("Ruta requerida", "Indica una carpeta de datos válida.", parent=dlg)
                return
            dd_path = Path(new_dd)
            if not updater.is_dir_writable(dd_path):
                messagebox.showerror(
                    "Sin permisos de escritura",
                    f"No se puede escribir en la carpeta de datos seleccionada:\n{dd_path}",
                    parent=dlg,
                )
                return
            if not new_url:
                new_url = updater.DEFAULT_MANIFEST_URL

            updated_cfg = dict(self.config)
            updated_cfg["data_dir"] = str(dd_path.resolve())
            updated_cfg["update_manifest_url"] = new_url
            updated_cfg["auto_check_updates"] = bool(auto_upd_var.get())
            updater.save_config(self.install_dir, updated_cfg)
            self.config = updated_cfg
            self.state.set_config(updated_cfg)
            siaf_core.refresh_work_dirs(dd_path.resolve())
            self._append_log(f"[OK] Carpeta de datos actualizada: {dd_path.resolve()}")
            dlg.destroy()

        btn_bar = tk.Frame(body, bg=SURFACE_BG)
        btn_bar.pack(fill=tk.X, pady=(10, 0))
        tk.Button(
            btn_bar,
            text="Cancelar",
            font=("Segoe UI", 9),
            bg="#E2E8F0",
            fg=TEXT_DARK,
            relief=tk.FLAT,
            padx=14,
            pady=6,
            cursor="hand2",
            command=dlg.destroy,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(
            btn_bar,
            text="Guardar cambios",
            font=("Segoe UI", 9, "bold"),
            bg=NAVY_PRIMARY,
            fg="#FFFFFF",
            activebackground=NAVY_HOVER,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            padx=16,
            pady=6,
            cursor="hand2",
            command=_save_cfg,
        ).pack(side=tk.RIGHT)

        dlg.grab_set()
        dlg.focus_force()

    def _salir_silencioso(self) -> None:
        """Apagado limpio inmediato (usado por POST /api/salir y reinicios post-actualización)."""
        self._exiting = True
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass

        if self.bridge_server is not None:
            try:
                self.bridge_server.shutdown()
                self.bridge_server.server_close()
            except Exception:
                pass

        try:
            self.siaf_session.close()
        except Exception:
            pass

        sys.stdout = self._orig_stdout
        sys.stderr = self._orig_stderr
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def _salir_definitivo(self) -> None:
        with self.state.lock:
            is_busy = self.state.busy
        if is_busy:
            self._mostrar_ventana()
            if not messagebox.askyesno(
                "Operación en curso",
                "Hay una operación SIAF en ejecución. ¿Seguro que deseas salir de Gestor OPP SIAF?",
                parent=self.root,
            ):
                return

        self._salir_silencioso()

    def run(self) -> None:
        self.root.mainloop()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Gestor OPP — Aplicativo Local SIAF (bandeja del sistema Windows)."
    )
    parser.add_argument(
        "--oculto",
        action="store_true",
        help="Inicia oculto en los Íconos ocultos de Windows con el puente local activo.",
    )
    parser.add_argument(
        "--actualizado",
        action="store_true",
        help="Indica que la instancia se relanzó tras completar una actualización.",
    )
    args, _ = parser.parse_known_args(argv)

    # Control de instancia única: si ya está ejecutándose, mostrar la ventana existente y salir
    if _notificar_instancia_existente(oculto=bool(args.oculto)):
        return 0

    app = GestorOppDesktopApp(
        start_hidden=bool(args.oculto),
        just_updated=bool(args.actualizado),
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
