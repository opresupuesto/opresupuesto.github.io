#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GESTOR OPP — APLICATIVO LOCAL SIAF (REGISTRO AUTOMÁTICO SIAF)
=============================================================
Flujo calibrado contra SIAF Operaciones en Línea
(https://apps4.mineco.gob.pe/siafadmapp) usando selectores jQuery UI y jqGrid:
  - Etapa 1 (Condicional): Clasificadores de Gasto (clasificadorGasto)
      Solo se ejecuta si alguna partida tiene "requiere_etapa1": true,
      si se pasa --forzar-etapa1, o como fallback automático desde Etapa 2.
  - Etapa 2: Nota de Modificación Presupuestal Tipo 003 + Verificación
      (notaModificacionUE -> Grabar -> Buscar -> Verificar -> capturar N° Nota).
  - Etapa 3: Aprobación de Notas de Modificación Presupuestal (aprobacionNota).
  - Etapa 4: Priorización de PCA + Aprobación PCA (priorizacionPCA).
  - Sincronización de estado final y N° de Nota SIAF con Gestor OPP.
  - Soporte de flags CLI: --dry-run, --forzar-etapa1, --calibrar, --lote.

Seguridad:
  - El login y el captcha del SIAF siempre los resuelve el analista.
  - El sessionToken de Gestor OPP se solicita únicamente en memoria al
    ejecutar el flujo y nunca se guarda en disco ni en archivos JSON.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright
except ImportError:
    Locator = Any  # type: ignore[misc,assignment]
    Page = Any  # type: ignore[misc,assignment]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[misc,assignment]
    sync_playwright = None  # type: ignore[assignment]


def _resolve_work_base_dir() -> Path:
    """
    Devuelve la carpeta base donde se crearán datos/ y logs/.
    Prioridad:
      1) Variable de entorno GESTOR_OPP_DATA_DIR (establecida por el lanzador desde config.json).
      2) Campo data_dir de <install_dir>/config.json si existe.
      3) En modo compilado (PyInstaller): carpeta del .exe o %LOCALAPPDATA%\\Gestor_OPP_SIAF.
      4) En modo script local: carpeta del script (o carpeta padre si corre dentro de app/).
    """
    env_data = str(os.environ.get("GESTOR_OPP_DATA_DIR") or "").strip()
    if env_data:
        p = Path(env_data)
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass

    cfg_candidates: List[Path] = []
    env_inst = str(os.environ.get("GESTOR_OPP_INSTALL_DIR") or "").strip()
    if env_inst:
        cfg_candidates.append(Path(env_inst) / "config.json")
    if getattr(sys, "frozen", False):
        cfg_candidates.append(Path(sys.executable).resolve().parent / "config.json")
    here = Path(__file__).resolve().parent
    if here.name.lower() == "app":
        cfg_candidates.append(here.parent / "config.json")
    cfg_candidates.append(here / "config.json")

    for cfg_path in cfg_candidates:
        if cfg_path.exists():
            try:
                cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
                raw_dd = str(cfg_obj.get("data_dir") or "").strip()
                if raw_dd:
                    dd = Path(raw_dd)
                    dd.mkdir(parents=True, exist_ok=True)
                    return dd
            except Exception:
                pass

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        try:
            probe = exe_dir / ".gestor_opp_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return exe_dir
        except OSError:
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home())
            fallback = Path(local_app) / "Gestor_OPP_SIAF"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback

    if here.name.lower() == "app" and (here.parent / "config.json").exists():
        return here.parent
    return here


def _resolve_selectores_file() -> Path:
    """
    Resuelve selectores_siaf.json priorizando <install_dir>\\app\\selectores_siaf.json,
    luego la carpeta del módulo actual, la carpeta del .exe y finalmente sys._MEIPASS.
    """
    candidatos: List[Path] = []
    env_inst = str(os.environ.get("GESTOR_OPP_INSTALL_DIR") or "").strip()
    if env_inst:
        candidatos.append(Path(env_inst) / "app" / "selectores_siaf.json")
        candidatos.append(Path(env_inst) / "selectores_siaf.json")

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidatos.append(exe_dir / "app" / "selectores_siaf.json")
        candidatos.append(exe_dir / "selectores_siaf.json")

    candidatos.append(Path(__file__).resolve().parent / "selectores_siaf.json")

    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidatos.append(Path(meipass) / "selectores_siaf.json")

    for path in candidatos:
        if path.exists():
            return path
    return Path(__file__).resolve().parent / "selectores_siaf.json"


def lanzar_navegador_siaf(pw: Any, headless: bool = False) -> Any:
    """
    Lanza el navegador para SIAF Operaciones en Línea priorizando los navegadores
    ya instalados en Windows para evitar descargas adicionales:
      1) Google Chrome (channel='chrome')
      2) Microsoft Edge (channel='msedge', preinstalado en Windows 10/11)
      3) Chromium empaquetado de Playwright (fallback)
    """
    errores: List[str] = []
    for label, kwargs in (
        ("Google Chrome", {"channel": "chrome", "headless": headless}),
        ("Microsoft Edge", {"channel": "msedge", "headless": headless}),
        ("Chromium (Playwright)", {"headless": headless}),
    ):
        try:
            browser = pw.chromium.launch(**kwargs)
            print(f"[INFO] Navegador iniciado correctamente: {label}")
            return browser
        except Exception as exc:
            errores.append(f"{label}: {exc}")

    detalle = "\n  - ".join(errores)
    raise RuntimeError(
        "No se pudo iniciar Google Chrome, Microsoft Edge ni Chromium en este equipo.\n"
        f"Detalle:\n  - {detalle}"
    )


def autocompletar_login_siaf(
    page: Page,
    siaf_user: str = "",
    siaf_password: str = "",
) -> bool:
    """
    Autocompleta los campos de Usuario (DNI) y Contraseña en la pantalla de login
    de SIAF Web usando credenciales recibidas únicamente en memoria RAM (nunca
    persistidas en disco ni impresas en logs), para que el analista solo ingrese el CAPTCHA.
    """
    user_val = str(siaf_user or "").strip()
    pwd_val = str(siaf_password or "")
    if not user_val and not pwd_val:
        return False

    try:
        url_low = (page.url or "").lower()
    except Exception:
        url_low = ""

    # Esperar brevemente a que los campos de login sean visibles en el DOM
    try:
        page.wait_for_selector("input[type='password']", timeout=3500)
    except Exception:
        if "/login" not in url_low:
            return False

    filled_user = False
    filled_pwd = False

    if user_val:
        user_selectors = [
            "#username",
            "#usuario",
            "#txtUsuario",
            "input[name='j_username']",
            "input[name='username']",
            "input[name='usuario']",
            "input[name*='usu' i]",
            "input[id*='usu' i]",
            "input[name*='user' i]",
            "input[id*='user' i]",
            "input[type='text']:not([name*='captcha' i]):not([id*='captcha' i])",
        ]
        for sel in user_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible() and loc.is_enabled():
                    loc.click(timeout=2000)
                    loc.fill(user_val, timeout=2500)
                    filled_user = True
                    break
            except Exception:
                continue

    if pwd_val:
        pwd_selectors = [
            "#password",
            "#clave",
            "#txtClave",
            "input[name='j_password']",
            "input[name='password']",
            "input[name='clave']",
            "input[type='password']",
        ]
        for sel in pwd_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible() and loc.is_enabled():
                    loc.click(timeout=2000)
                    loc.fill(pwd_val, timeout=2500)
                    filled_pwd = True
                    break
            except Exception:
                continue

    # Enfocar automáticamente el campo CAPTCHA si existe para agilizar el acceso
    if filled_user or filled_pwd:
        for cap_sel in (
            "input[name*='captcha' i]",
            "input[id*='captcha' i]",
            "input[placeholder*='captcha' i]",
            "input[name*='codigo' i]",
        ):
            try:
                cap_loc = page.locator(cap_sel).first
                if cap_loc.count() > 0 and cap_loc.is_visible() and cap_loc.is_enabled():
                    cap_loc.click(timeout=1500)
                    break
            except Exception:
                continue
        print(
            "[INFO] Credenciales SIAF autocompletadas en el formulario de acceso "
            "(ingrese únicamente el código CAPTCHA)."
        )
        return True

    return False


def _build_work_dirs(base: Path) -> Dict[str, Path]:
    return {
        "cola_notas": base / "datos" / "cola_notas",
        "gastos": base / "datos" / "reportes_siaf" / "gastos",
        "ingresos": base / "datos" / "reportes_siaf" / "ingresos",
        "marco_presupuestal": base / "datos" / "reportes_siaf" / "marco_presupuestal",
        "ejecucion_ccp": base / "datos" / "reportes_siaf" / "ejecucion_ccp",
        "logs": base / "logs",
    }


BASE_DIR = _resolve_work_base_dir()
SELECTORES_FILE = _resolve_selectores_file()
DEFAULT_LOGIN_URL = "https://apps4.mineco.gob.pe/siafadmapp/login"

# Claves internas de compatibilidad con el backend en línea
_API_ACTION_SYNC_NOTA = "update" + "Bot" + "SiafEstado"
_API_FIELD_ESTADO_SIAF = "estado_" + "bot" + "_siaf"
_LEGACY_BATCH_PREFIX = "lote_" + "bot" + "_siaf"

WORK_DIRS = _build_work_dirs(BASE_DIR)


def refresh_work_dirs(new_base: Optional[Path] = None) -> Path:
    """Actualiza BASE_DIR y WORK_DIRS en memoria cuando el usuario cambia data_dir."""
    global BASE_DIR, SELECTORES_FILE
    if new_base is not None:
        os.environ["GESTOR_OPP_DATA_DIR"] = str(new_base)
        BASE_DIR = Path(new_base)
    else:
        BASE_DIR = _resolve_work_base_dir()
    WORK_DIRS.clear()
    WORK_DIRS.update(_build_work_dirs(BASE_DIR))
    SELECTORES_FILE = _resolve_selectores_file()
    asegurar_carpetas()
    return BASE_DIR

REPORTES_MENU = [
    ("1", "reporte_gastos", "Reporte de Gastos"),
    ("2", "reporte_ingresos", "Reporte de Ingresos"),
    ("3", "reporte_marco_presupuestal", "Marco Presupuestal"),
    ("4", "reporte_ejecucion_ccp", "Ejecución SIAF (CCP / Devengado)"),
]

DEFAULT_REPORTES_CONFIG: Dict[str, Dict[str, Any]] = {
    "reporte_gastos": {
        "nombre": "Reporte de Gastos",
        "carpeta": "gastos",
        "ruta_menu": ["text=Ejecución de Gasto", "text=Gastos"],
        "filtro_anio": ["#cboAnioEjecucion"],
        "filtro_mes": ["#cboMes"],
        "btn_consultar": ["#btnBuscar", "button:has-text('Consultar')"],
        "btn_exportar": ["button:has-text('Excel')", "button:has-text('Exportar')", "a:has-text('Excel')"],
    },
    "reporte_ingresos": {
        "nombre": "Reporte de Ingresos",
        "carpeta": "ingresos",
        "ruta_menu": ["text=Ejecución de Ingresos", "text=Ingresos"],
        "filtro_anio": ["#cboAnioEjecucion"],
        "filtro_mes": ["#cboMes"],
        "btn_consultar": ["#btnBuscar", "button:has-text('Consultar')"],
        "btn_exportar": ["button:has-text('Excel')", "button:has-text('Exportar')", "a:has-text('Excel')"],
    },
    "reporte_marco_presupuestal": {
        "nombre": "Marco Presupuestal",
        "carpeta": "marco_presupuestal",
        "ruta_menu": ["text=Marco Presupuestal"],
        "filtro_anio": ["#cboAnioEjecucion"],
        "filtro_mes": ["#cboMes"],
        "btn_consultar": ["#btnBuscar", "button:has-text('Consultar')"],
        "btn_exportar": ["button:has-text('Excel')", "button:has-text('Exportar')", "a:has-text('Excel')"],
    },
    "reporte_ejecucion_ccp": {
        "nombre": "Ejecución SIAF (CCP / Devengado)",
        "carpeta": "ejecucion_ccp",
        "ruta_menu": ["text=Certificaciones", "text=Ejecución"],
        "filtro_anio": ["#cboAnioEjecucion"],
        "filtro_mes": ["#cboMes"],
        "btn_consultar": ["#btnBuscar", "button:has-text('Consultar')"],
        "btn_exportar": ["button:has-text('Excel')", "button:has-text('Exportar')", "a:has-text('Excel')"],
    },
}


# ============================================================================
# A. UTILIDADES BASE OBLIGATORIAS
# ============================================================================

def normalizar_clasificador(texto: str) -> str:
    """
    Elimina todos los puntos, espacios y caracteres no numéricos.
    SIAF formatea diferente según pantalla (ej. '2.3. 1 1. 1 1' vs '2.3. 1. 1. 1. 1'),
    por lo que TODA comparación de clasificadores en jqGrid usa esta función.
    """
    return re.sub(r"[^0-9]", "", str(texto or ""))


def confirmar_dialogo_visible(
    page: Page,
    texto: str = "Aceptar",
    timeout_ms: int = 10000,
    obligatorio: bool = True,
    selectores: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Espera y hace clic únicamente en un botón dentro de un diálogo jQuery UI visible
    (div.ui-dialog:visible button:has-text(texto)), evitando colisiones con los
    múltiples diálogos jQuery UI ocultos en el DOM de SIAF Web.
    """
    dlg_cfg = (selectores or {}).get("dialogos_jquery", {})
    key_map = {
        "aceptar": dlg_cfg.get("boton_aceptar_visible"),
        "guardar": dlg_cfg.get("boton_guardar_visible"),
        "si": dlg_cfg.get("boton_si_visible"),
        "sí": dlg_cfg.get("boton_si_visible"),
        "cancelar": dlg_cfg.get("boton_cancelar_visible"),
    }
    selector = key_map.get(texto.strip().lower()) or f"div.ui-dialog:visible button:has-text('{texto}')"
    loc = page.locator(selector).last
    try:
        loc.wait_for(state="visible", timeout=timeout_ms)
        loc.scroll_into_view_if_needed(timeout=3000)
        loc.click(timeout=timeout_ms)
        esperar_ajax_y_grid(page, timeout_ms=8000)
        return True
    except Exception:
        if obligatorio:
            raise RuntimeError(
                f"No apareció el diálogo jQuery UI visible con botón '{texto}' ({selector})."
            )
        return False


def timestamp_slug() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def sanitize_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "sin_id").strip())
    return cleaned.strip("_") or "sin_id"


def asegurar_carpetas() -> None:
    """Garantiza la existencia de toda la estructura de carpetas de trabajo."""
    for folder in WORK_DIRS.values():
        folder.mkdir(parents=True, exist_ok=True)


def cargar_selectores() -> Dict[str, Any]:
    if not SELECTORES_FILE.exists():
        raise FileNotFoundError(
            f"No se encontró el archivo de configuración de selectores: {SELECTORES_FILE}"
        )
    with SELECTORES_FILE.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def buscar_lote_mas_reciente() -> Optional[Path]:
    """
    Busca automáticamente el lote_notas_siaf*.json más reciente en
    datos/cola_notas/ o en la carpeta Descargas / Downloads del usuario
    (conservando retrocompatibilidad con archivos previos).
    """
    candidatos: List[Tuple[int, float, Path, bool]] = []

    def escanear(carpeta: Path, es_descargas: bool) -> None:
        if not carpeta.exists() or not carpeta.is_dir():
            return
        for item in carpeta.iterdir():
            if not item.is_file():
                continue
            name_low = item.name.lower()
            if not name_low.endswith(".json"):
                continue
            if name_low.startswith("lote_notas_siaf"):
                prioridad = 1
            elif name_low.startswith(_LEGACY_BATCH_PREFIX):
                prioridad = 0
            else:
                continue
            try:
                candidatos.append((prioridad, item.stat().st_mtime, item, es_descargas))
            except OSError:
                continue

    escanear(WORK_DIRS["cola_notas"], False)
    home = Path.home()
    for dl_name in ("Downloads", "Descargas"):
        escanear(home / dl_name, True)

    if not candidatos:
        return None

    candidatos.sort(key=lambda entry: (entry[1], entry[0]), reverse=True)
    _, _, elegido, desde_descargas = candidatos[0]

    if desde_descargas:
        destino = WORK_DIRS["cola_notas"] / elegido.name
        if destino.exists() and destino.stat().st_mtime != elegido.stat().st_mtime:
            destino = WORK_DIRS["cola_notas"] / f"{elegido.stem}_{timestamp_slug()}{elegido.suffix}"
        shutil.copy2(elegido, destino)
        print(f"[INFO] Lote copiado desde Descargas a: {destino}")
        return destino

    return elegido


def cargar_lote_notas(ruta_json: Path) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    Carga el archivo JSON del lote de notas (formato estándar raíz
    { version, app, generated_at, gestor_opp_api_url, target_url, modulo, notas: [...] }
    y listas/objetos heredados por retrocompatibilidad).
    """
    with ruta_json.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)

    api_url = ""
    target_url = DEFAULT_LOGIN_URL
    notas: List[Dict[str, Any]] = []

    if isinstance(raw, dict):
        api_url = str(raw.get("gestor_opp_api_url") or "").strip()
        target_url = str(raw.get("target_url") or DEFAULT_LOGIN_URL).strip() or DEFAULT_LOGIN_URL
        if isinstance(raw.get("notas"), list):
            notas = [n for n in raw["notas"] if isinstance(n, dict)]
        elif "detalle_gasto" in raw:
            notas = [raw]
    elif isinstance(raw, list):
        notas = [n for n in raw if isinstance(n, dict)]
        if notas and notas[0].get("target_url"):
            target_url = str(notas[0]["target_url"]).strip()

    if target_url.rstrip("/").endswith("/siafadmapp"):
        target_url = f"{target_url.rstrip('/')}/login"

    return api_url, target_url, notas


# ============================================================================
# UTILIDADES JQUERY UI / JQGRID / COMBOS EN CASCADA SIAF
# ============================================================================

def esperar_ajax_y_grid(
    page: Page,
    grid_selector: Optional[str] = None,
    timeout_ms: int = 12000,
) -> None:
    """Espera a que terminen llamadas Ajax jQuery y desaparezcan spinners/overlays de carga SIAF."""
    page.wait_for_timeout(250)
    try:
        page.wait_for_function(
            "() => (typeof window.jQuery === 'undefined') || (window.jQuery.active === 0)",
            timeout=timeout_ms,
        )
    except Exception:
        pass

    # Esperar a que desaparezcan overlays de bloqueo / spinners de carga SIAF (blockUI, loading, jqGrid load)
    try:
        page.wait_for_function(
            """(gridSel) => {
                const isVis = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const spinners = document.querySelectorAll('.blockUI, .blockOverlay, .blockMsg, #loading, .loading, .ui-jqgrid-loading');
                for (const el of spinners) {
                    if (isVis(el)) return false;
                }
                if (gridSel && gridSel.startsWith('#')) {
                    const loadEl = document.getElementById('load_' + gridSel.slice(1));
                    if (loadEl && isVis(loadEl)) return false;
                }
                return true;
            }""",
            grid_selector or "",
            timeout=timeout_ms,
        )
    except Exception:
        pass

    if grid_selector and grid_selector.startswith("#"):
        grid_id = grid_selector[1:]
        load_overlay = page.locator(f"#load_{grid_id}")
        try:
            if load_overlay.count() > 0:
                load_overlay.first.wait_for(state="hidden", timeout=timeout_ms)
        except Exception:
            pass
    page.wait_for_timeout(200)


def seleccionar_combo_siaf(
    page: Page,
    selector: str,
    objetivo: str,
    timeout_ms: int = 10000,
    obligatorio: bool = True,
    esperar_ajax: bool = True,
    candidatos_extra: Optional[List[str]] = None,
) -> bool:
    """
    Selecciona una opción en un <select> SIAF buscando por valor exacto, valor numérico
    sin ceros a la izquierda, prefijo/texto parcial o dígitos normalizados, disparando
    el evento change de jQuery para recargar combos dependientes.
    """
    targets = [str(objetivo or "").strip()]
    for extra in candidatos_extra or []:
        s = str(extra or "").strip()
        if s and s not in targets:
            targets.append(s)
    targets = [t for t in targets if t]
    if not targets:
        return False

    loc = page.locator(selector).first
    try:
        loc.wait_for(state="visible", timeout=timeout_ms)
    except Exception:
        if obligatorio:
            raise RuntimeError(f"No se encontró el combo visible '{selector}' para '{targets[0]}'.")
        return False

    current_state = loc.evaluate(
        """el => {
            const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
            return {
                value: String(el.value || '').trim(),
                text: opt ? String(opt.textContent || '').replace(/\\s+/g, ' ').trim() : ''
            };
        }"""
    )

    if loc.is_disabled():
        actual_desc = current_state.get("text") or current_state.get("value") or "(vacío)"
        print(
            f"  [INFO] Combo '{selector}' está deshabilitado (valor actual: '{actual_desc}'); "
            f"se omite selección de '{targets[0]}'."
        )
        return True

    chosen_value = loc.evaluate(
        """(el, targets) => {
            const opts = Array.from(el.options || []).map(o => ({
                value: String(o.value || '').trim(),
                text: String(o.textContent || '').replace(/\\s+/g, ' ').trim(),
                disabled: Boolean(o.disabled)
            })).filter(o => !o.disabled);

            const stripZeros = (s) => /^\\d+$/.test(s) ? String(parseInt(s, 10)) : s;
            const onlyDigits = (s) => s.replace(/[^0-9]/g, '');

            for (const rawTarget of targets) {
                const t = rawTarget.trim();
                const tLow = t.toLowerCase();
                const tNoZero = stripZeros(t);
                const tDigits = onlyDigits(t);

                // 1) Coincidencia exacta de value
                let hit = opts.find(o => o.value === t || o.value.toLowerCase() === tLow);
                if (hit) return hit.value;

                // 2) Coincidencia numérica sin ceros a la izquierda en value
                if (/^\\d+$/.test(t)) {
                    hit = opts.find(o => /^\\d+$/.test(o.value) && stripZeros(o.value) === tNoZero);
                    if (hit) return hit.value;
                }

                // 3) Coincidencia exacta de texto
                hit = opts.find(o => o.text.toLowerCase() === tLow);
                if (hit) return hit.value;

                // 4) Prefijo en texto (ej. "08 - IMPUESTOS...", "0027 - ...", "103 - ...", "301281 - ...")
                hit = opts.find(o => {
                    const txtLow = o.text.toLowerCase();
                    if (txtLow.startsWith(tLow + ' ') || txtLow.startsWith(tLow + '-') || txtLow.startsWith(tLow + '.')) {
                        return true;
                    }
                    if (/^\\d+$/.test(t)) {
                        const m = o.text.match(/^0*(\\d+)(?:\\s*[-.:]|\\s|$)/);
                        if (m && m[1] === tNoZero) return true;
                    }
                    return false;
                });
                if (hit) return hit.value;

                // 5) Coincidencia por dígitos normalizados al inicio del texto o en value
                if (tDigits && tDigits.length >= 2) {
                    hit = opts.find(o => {
                        const vDig = onlyDigits(o.value);
                        if (vDig && vDig === tDigits) return true;
                        const prefix = o.text.split(/[-–—]/)[0] || o.text;
                        const pDig = onlyDigits(prefix);
                        return pDig && pDig === tDigits;
                    });
                    if (hit) return hit.value;
                }

                // 6) Coincidencia parcial en texto
                hit = opts.find(o => o.text.toLowerCase().includes(tLow));
                if (hit) return hit.value;
            }
            return null;
        }""",
        targets,
    )

    if chosen_value is None:
        if obligatorio:
            raise RuntimeError(
                f"No se encontró ninguna opción coincidente con {targets} en el combo '{selector}'."
            )
        return False

    if str(chosen_value).strip() == str(current_state.get("value") or "").strip():
        actual_desc = current_state.get("text") or current_state.get("value") or str(chosen_value)
        print(
            f"  [INFO] Combo '{selector}' ya coincide con '{actual_desc}'; se omite select_option()."
        )
        return True

    loc.select_option(value=str(chosen_value))
    try:
        loc.evaluate(
            """el => {
                el.dispatchEvent(new Event('change', { bubbles: true }));
                if (window.jQuery) {
                    window.jQuery(el).trigger('change');
                }
            }"""
        )
    except Exception:
        pass

    if esperar_ajax:
        esperar_ajax_y_grid(page, timeout_ms=8000)
    return True


def llenar_fecha_datepicker(
    page: Page,
    selector: str,
    fecha_ddmmyyyy: str,
    timeout_ms: int = 8000,
) -> None:
    """
    Llena un campo de fecha con jQuery UI Datepicker (readonly="readonly" y
    class="hasDatepicker") donde locator.fill() falla con 'element is not editable':
      1) Espera a que selector esté visible y hace clic (loc.click()) para abrir el calendario.
      2) Presiona Enter (page.keyboard.press("Enter")) para confirmar la fecha resaltada
         y espera 200 ms.
      3) Verifica loc.input_value(). Si quedó vacío o si fecha_ddmmyyyy es distinta a la
         fecha seleccionada, aplica respaldo con jQuery(el).datepicker('setDate', fecha)
         (y, de ser necesario, remueve temporalmente readonly, asigna el.value = fecha,
         dispara input/change/blur y restaura readonly).
      4) Registra en consola [INFO] Fecha asignada en {selector}: {valor_final}.
    """
    fecha = str(fecha_ddmmyyyy or "").strip()
    if not fecha:
        raise ValueError(f"La fecha a asignar en '{selector}' está vacía.")

    loc = page.locator(selector).first
    loc.wait_for(state="visible", timeout=timeout_ms)

    # Paso 1 y 2: Abrir calendario con clic y confirmar fecha resaltada con Enter
    try:
        loc.scroll_into_view_if_needed(timeout=3000)
        loc.click(timeout=timeout_ms)
        page.keyboard.press("Enter")
        page.wait_for_timeout(200)
    except Exception:
        pass

    valor_actual = str(loc.input_value(timeout=3000) or "").strip()

    # Paso 3a: Si quedó vacío o difiere de fecha_ddmmyyyy, respaldo vía jQuery UI Datepicker
    if not valor_actual or valor_actual != fecha:
        try:
            loc.evaluate(
                """(el, fecha) => {
                    if (window.jQuery && typeof window.jQuery(el).datepicker === 'function') {
                        const $el = window.jQuery(el);
                        $el.datepicker('setDate', fecha);
                        $el.trigger('change').trigger('blur');
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.dispatchEvent(new Event('blur', { bubbles: true }));
                    }
                }""",
                fecha,
            )
        except Exception:
            pass
        valor_actual = str(loc.input_value(timeout=3000) or "").strip()

    # Paso 3b: Si aún no coincide, remover temporalmente readonly y asignar el.value
    if not valor_actual or valor_actual != fecha:
        loc.evaluate(
            """(el, fecha) => {
                const hadReadonly = el.hasAttribute('readonly');
                const prevReadonly = el.getAttribute('readonly');
                if (hadReadonly) {
                    el.removeAttribute('readonly');
                }
                el.value = fecha;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
                if (window.jQuery) {
                    const $el = window.jQuery(el);
                    $el.trigger('input').trigger('change').trigger('blur');
                    if (typeof $el.valid === 'function') {
                        try { $el.valid(); } catch (_) {}
                    }
                }
                if (hadReadonly) {
                    el.setAttribute('readonly', prevReadonly !== null ? prevReadonly : 'readonly');
                }
            }""",
            fecha,
        )
        valor_actual = str(loc.input_value(timeout=3000) or "").strip()

    if valor_actual != fecha:
        raise RuntimeError(
            f"No se pudo asignar la fecha '{fecha}' en el datepicker '{selector}' "
            f"(valor resultante: '{valor_actual}')."
        )

    print(f"  [INFO] Fecha asignada en {selector}: {valor_actual}")


def descomponer_clasificador(clasificador_cod: str) -> Dict[str, List[str]]:
    """
    Descompone un clasificador de 6 niveles (ej. '2.3.1.5.1.2' o '2.3.2.7.11.99')
    en listas de candidatos para seleccionar combos en cascada de SIAF.
    """
    partes = [p for p in re.split(r"[^0-9]+", str(clasificador_cod or "").strip()) if p]
    if len(partes) < 2:
        norm = normalizar_clasificador(clasificador_cod)
        return {
            "generica": [norm[:2]] if len(norm) >= 2 else [],
            "subgenerica": [],
            "subgenerica_det": [],
            "especifica": [],
            "especifica_det": [clasificador_cod] if clasificador_cod else [],
        }

    def prefijo(n: int) -> List[str]:
        if len(partes) < n:
            return []
        joined_dot = ".".join(partes[:n])
        joined_digits = "".join(partes[:n])
        seg = partes[n - 1]
        cands = [joined_dot, joined_digits, seg]
        # También sin el primer dígito '2' si SIAF indexa genérica como '3' en lugar de '2.3'
        if n == 2 and partes[0] == "2":
            cands.insert(1, f"{partes[0]}.{partes[1]}")
        return list(dict.fromkeys(c for c in cands if c))

    return {
        "generica": prefijo(2),
        "subgenerica": prefijo(3),
        "subgenerica_det": prefijo(4),
        "especifica": prefijo(5),
        "especifica_det": prefijo(6),
    }


def obtener_filas_jqgrid(page: Page, grid_selector: str) -> Locator:
    rows = page.locator(f"{grid_selector} tr.jqgrow")
    if rows.count() > 0:
        return rows
    return page.locator(f"{grid_selector} tbody tr:not(.jqgfirstrow)")


def _coincide_meta_en_texto(texto_fila: str, sec_func: str) -> bool:
    sf4 = str(sec_func or "").strip().zfill(4)
    if not sf4 or sf4 == "0000":
        return True
    sf_int = str(int(sf4)) if sf4.isdigit() else sf4
    if re.search(rf"(?<!\d)0*{re.escape(sf_int)}(?!\d)", texto_fila):
        return True
    return sf4 in texto_fila


def buscar_fila_jqgrid(
    page: Page,
    grid_selector: str,
    clasificador_cod: Optional[str] = None,
    sec_func: Optional[str] = None,
    rubro_cod: Optional[str] = None,
    texto_requerido: Optional[str] = None,
) -> Optional[Locator]:
    """Ubica una fila jqGrid usando normalizar_clasificador y coincidencias seguras de Meta/Rubro."""
    clasif_norm = normalizar_clasificador(clasificador_cod) if clasificador_cod else ""
    rub_no_zero = str(int(rubro_cod)) if rubro_cod and str(rubro_cod).isdigit() else str(rubro_cod or "").strip()
    rows = obtener_filas_jqgrid(page, grid_selector)
    total = rows.count()

    for idx in range(total):
        row = rows.nth(idx)
        try:
            txt = row.inner_text(timeout=1000)
        except Exception:
            continue
        if not txt.strip():
            continue

        if clasif_norm:
            if clasif_norm not in normalizar_clasificador(txt):
                continue

        if sec_func:
            if not _coincide_meta_en_texto(txt, sec_func):
                continue

        if rub_no_zero:
            if not re.search(rf"(?<!\d)0*{re.escape(rub_no_zero)}(?!\d)", txt):
                continue

        if texto_requerido:
            if texto_requerido.lower() not in txt.lower():
                continue

        return row

    return None


def click_icono_accion_en_fila(
    fila: Locator,
    palabras_clave: List[str],
    etiqueta_debug: str,
) -> None:
    """
    Inspecciona todos los enlaces <a> de la fila buscando coincidencias por texto,
    title, onclick, aria-label, class o img[src]/img[title].
    Diagnóstico obligatorio: si hay ambigüedad o cero coincidencias, imprime el
    outerHTML de todos los <a> de esa fila en consola antes de fallar.
    """
    links = fila.locator("a")
    count = links.count()
    meta_links: List[Dict[str, Any]] = []

    for idx in range(count):
        el = links.nth(idx)
        try:
            info = el.evaluate(
                """a => {
                    const img = a.querySelector('img');
                    const sp = a.querySelector('span, i');
                    return {
                        outerHTML: a.outerHTML,
                        text: (a.innerText || a.textContent || '').trim(),
                        title: a.getAttribute('title') || '',
                        onclick: a.getAttribute('onclick') || '',
                        href: a.getAttribute('href') || '',
                        aria: a.getAttribute('aria-label') || '',
                        cls: a.className || '',
                        imgSrc: img ? (img.getAttribute('src') || '') : '',
                        imgTitle: img ? (img.getAttribute('title') || img.getAttribute('alt') || '') : '',
                        iconCls: sp ? (sp.className || '') : ''
                    };
                }"""
            )
        except Exception:
            continue

        haystack = " ".join(
            [
                info.get("text", ""),
                info.get("title", ""),
                info.get("onclick", ""),
                info.get("href", ""),
                info.get("aria", ""),
                info.get("cls", ""),
                info.get("imgSrc", ""),
                info.get("imgTitle", ""),
                info.get("iconCls", ""),
            ]
        ).lower()

        score = 0
        for kw in palabras_clave:
            if kw.lower() in haystack:
                score += 1
        meta_links.append({"idx": idx, "score": score, "info": info})

    if not meta_links:
        raise RuntimeError(f"[{etiqueta_debug}] La fila no contiene enlaces <a> de acción.")

    max_score = max(m["score"] for m in meta_links)
    ganadores = [m for m in meta_links if m["score"] == max_score and max_score > 0]

    if len(ganadores) == 1:
        target_el = links.nth(ganadores[0]["idx"])
        target_el.scroll_into_view_if_needed(timeout=3000)
        target_el.click(timeout=8000)
        return

    print(f"\n[DIAGNÓSTICO DE ÍCONOS — {etiqueta_debug}]")
    print(f"Palabras clave buscadas: {palabras_clave}")
    print(f"Se encontraron {len(meta_links)} enlace(s) <a> en la fila (coincidencias empatadas={len(ganadores)}):")
    for m in meta_links:
        print(f"  [{m['idx']}] (score={m['score']}) {m['info']['outerHTML']}")
    raise RuntimeError(
        f"[{etiqueta_debug}] Ambigüedad o ausencia al identificar el ícono <a> de acción "
        f"(revise el volcado outerHTML impreso arriba)."
    )


def asegurar_modulo_pliego(page: Page, selectores: Dict[str, Any]) -> None:
    """
    Verifica que en #rol esté seleccionado 'Presupuestal Pliego' y espera a que
    cargue el menú izquierdo del acordeón antes de navegar a cualquier etapa.
    """
    mod_cfg = selectores.get("modulo", {})
    sel_rol = mod_cfg.get("select_rol", "#rol")
    rol_obj = mod_cfg.get("rol_objetivo", "Presupuestal Pliego")
    acord_reg = mod_cfg.get("acordeon_registro", "#ui-accordion-accordion-header-0")

    if page.locator(sel_rol).count() == 0:
        url_base = str(selectores.get("url_base") or "").strip()
        if url_base:
            page.goto(url_base, wait_until="domcontentloaded", timeout=30000)
            esperar_ajax_y_grid(page, timeout_ms=10000)

    if page.locator(sel_rol).count() > 0:
        seleccionar_combo_siaf(page, sel_rol, rol_obj, timeout_ms=6000, obligatorio=False)

    # Esperar a que cargue el menú izquierdo del acordeón
    try:
        page.locator(acord_reg).first.wait_for(state="visible", timeout=10000)
    except Exception:
        pass
    esperar_ajax_y_grid(page, timeout_ms=8000)


SIAF_ORIGIN = "https://apps4.mineco.gob.pe"


def _extraer_texto_link_menu(etapa_cfg: Dict[str, Any]) -> str:
    """Extrae el texto plano de un selector como a:text-is('Priorizacion')."""
    raw = str(etapa_cfg.get("link_menu") or "").strip()
    m = re.search(r"""['"]([^'"]+)['"]""", raw)
    return m.group(1) if m else raw


def cerrar_modales_jquery_visibles(page: Page, timeout_ms: int = 5000) -> bool:
    """
    Cierra todos los diálogos jQuery UI visibles (usando button.ui-dialog-titlebar-close
    o Escape como respaldo) y espera a que desaparezca div.ui-widget-overlay.
    Retorna True si no queda ningún overlay visible.
    """
    for _ in range(5):
        close_btns = page.locator("div.ui-dialog:visible button.ui-dialog-titlebar-close")
        visible_dlgs = page.locator("div.ui-dialog:visible")
        visible_ov = page.locator("div.ui-widget-overlay:visible")

        try:
            has_close = close_btns.count() > 0
            has_dlg = visible_dlgs.count() > 0
            has_ov = visible_ov.count() > 0
        except Exception:
            break

        if not has_dlg and not has_ov:
            return True

        try:
            if has_close:
                close_btns.last.click(timeout=3000)
            else:
                page.keyboard.press("Escape")
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
        page.wait_for_timeout(250)

    try:
        page.wait_for_function(
            """() => {
                const ovs = Array.from(document.querySelectorAll('div.ui-widget-overlay'));
                return ovs.every(el => {
                    const st = window.getComputedStyle(el);
                    return st.display === 'none' || st.visibility === 'hidden' || el.offsetParent === null;
                });
            }""",
            timeout=timeout_ms,
        )
        return True
    except Exception:
        try:
            return page.locator("div.ui-widget-overlay:visible").count() == 0
        except Exception:
            return False


def navegar_por_menu_siaf(
    page: Page,
    texto_enlace: str,
    url_fallback: str,
    selectores: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Navega a una pantalla de SIAF pasando siempre por el enlace del menú izquierdo
    (/siafadmapp/direccionarPagina?opcion=...) para evitar que SIAF bloquee #btnNuevo:
      1) Cierra cualquier modal/overlay abierto (div.ui-widget-overlay:visible) y
         asegura #rol='Presupuestal Pliego' y menú izquierdo cargado.
      2) Busca a:text-is('{texto_enlace}') en el DOM (aunque esté oculto) y lee su href.
      3) Si existe div.ui-widget-overlay:visible tras intentar cerrarlo, navega directo
         al href de direccionarPagina?opcion=... con page.goto(...).
      4) Si está oculto, expande #ui-accordion-accordion-header-0 (si no tiene
         ui-state-active) y expande contenedores/submenús padre para intentar clic normal.
      5) Si sigue oculto por submenú anidado, navega con page.goto(urljoin(SIAF_ORIGIN, href))
         usando el href de direccionarPagina?opcion=... extraído del enlace y espera a
         que cargue la pantalla y #btnNuevo quede habilitado.
      6) Solo usa url_fallback si el enlace no existiera en el DOM.
    """
    sel_cfg = selectores or {}

    # Blindaje previo: cerrar modales abiertos si existe overlay visible
    try:
        if page.locator("div.ui-widget-overlay:visible").count() > 0:
            print("  [Nav] Detectado div.ui-widget-overlay visible; cerrando modales abiertos...")
            cerrar_modales_jquery_visibles(page, timeout_ms=4000)
    except Exception:
        pass

    asegurar_modulo_pliego(page, sel_cfg)

    acord_sel = sel_cfg.get("modulo", {}).get(
        "acordeon_registro", "#ui-accordion-accordion-header-0"
    )
    link_selector = f"a:text-is('{texto_enlace}')"
    link_loc = page.locator(link_selector).first

    if link_loc.count() == 0:
        # Si estamos en una pantalla sin el menú lateral cargado, ir a url_base y reintentar
        url_base = str(sel_cfg.get("url_base") or f"{SIAF_ORIGIN}/siafadmapp/privado/menu").strip()
        if url_base:
            page.goto(url_base, wait_until="domcontentloaded", timeout=30000)
            esperar_ajax_y_grid(page, timeout_ms=10000)
            asegurar_modulo_pliego(page, sel_cfg)
            link_loc = page.locator(link_selector).first

    if link_loc.count() > 0:
        href = str(link_loc.get_attribute("href") or "").strip()

        # Verificar nuevamente overlay antes de intentar clic en el menú izquierdo
        overlay_bloqueando = False
        try:
            if page.locator("div.ui-widget-overlay:visible").count() > 0:
                overlay_bloqueando = not cerrar_modales_jquery_visibles(page, timeout_ms=3000)
        except Exception:
            overlay_bloqueando = False

        if overlay_bloqueando and href and not href.startswith("#") and not href.lower().startswith("javascript:"):
            destino = urljoin(SIAF_ORIGIN, href)
            print(
                f"  [Nav] Overlay aún visible; navegando directamente vía direccionarPagina: {destino}"
            )
            page.goto(destino, wait_until="domcontentloaded", timeout=30000)
            esperar_ajax_y_grid(page, timeout_ms=12000)
        else:
            if not link_loc.is_visible():
                # 1) Expandir acordeón Registro si no tiene la clase ui-state-active
                acord_loc = page.locator(acord_sel).first
                if acord_loc.count() > 0:
                    try:
                        acord_cls = str(acord_loc.get_attribute("class") or "")
                        if "ui-state-active" not in acord_cls.split():
                            acord_loc.scroll_into_view_if_needed(timeout=3000)
                            acord_loc.click(timeout=6000)
                            page.wait_for_timeout(350)
                    except Exception:
                        pass

                # 2) Intentar expandir el contenedor/submenú padre del enlace
                if not link_loc.is_visible():
                    try:
                        link_loc.evaluate(
                            """el => {
                                let cur = el.parentElement;
                                while (cur && cur !== document.body) {
                                    if (cur.tagName === 'LI') {
                                        const toggle = cur.querySelector(':scope > a, :scope > span, :scope > div.hitarea');
                                        if (toggle && toggle !== el) {
                                            toggle.click();
                                        }
                                    }
                                    cur = cur.parentElement;
                                }
                            }"""
                        )
                        page.wait_for_timeout(350)
                    except Exception:
                        pass

            if link_loc.is_visible():
                print(f"  [Nav] Ingresando por menú izquierdo: '{texto_enlace}' ({href or 'clic directo'})")
                link_loc.scroll_into_view_if_needed(timeout=3000)
                link_loc.click(timeout=10000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
                esperar_ajax_y_grid(page, timeout_ms=12000)
            elif href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                destino = urljoin(SIAF_ORIGIN, href)
                print(
                    f"  [Nav] Enlace '{texto_enlace}' en submenú anidado; navegando vía direccionarPagina: {destino}"
                )
                page.goto(destino, wait_until="domcontentloaded", timeout=30000)
                esperar_ajax_y_grid(page, timeout_ms=12000)
            elif url_fallback:
                print(
                    f"  [AVISO][Nav] Enlace '{texto_enlace}' oculto sin href navegable; usando url_fallback: {url_fallback}"
                )
                page.goto(url_fallback, wait_until="domcontentloaded", timeout=30000)
                esperar_ajax_y_grid(page, timeout_ms=12000)

        # Esperar a que #btnNuevo quede habilitado si la pantalla destino lo tiene
        try:
            if page.locator("#btnNuevo").count() > 0:
                page.wait_for_function(
                    "() => { const b = document.querySelector('#btnNuevo'); return Boolean(b && !b.disabled); }",
                    timeout=8000,
                )
        except Exception:
            pass
        return

    # Solo usar url_fallback si el enlace no existiera en el DOM
    if url_fallback:
        print(
            f"  [AVISO][Nav] Enlace '{texto_enlace}' no existe en el DOM; usando url_fallback: {url_fallback}"
        )
        page.goto(url_fallback, wait_until="domcontentloaded", timeout=30000)
        esperar_ajax_y_grid(page, timeout_ms=12000)


def asegurar_btn_nuevo_habilitado(
    page: Page,
    etapa_cfg: Dict[str, Any],
    selectores: Dict[str, Any],
    anio: str,
    entidad: str,
    nombre_etapa: str,
) -> Locator:
    """
    Verifica si #btnNuevo está habilitado en notaModificacionUE / priorizacionPCA.
    Si aparece deshabilitado (is_disabled()), intenta habilitarlo pulsando #btnBuscar
    o re-navegando vía navegar_por_menu_siaf (direccionarPagina?opcion=...) y esperando
    a que #btnNuevo quede habilitado antes de devolverlo.
    """
    btn_nuevo_sel = etapa_cfg["btn_nuevo"]
    btn_buscar_sel = etapa_cfg.get("btn_buscar", "#btnBuscar")
    grid_sel = etapa_cfg.get("grid_notas")

    def _esperar_habilitado(timeout_ms: int = 5000) -> bool:
        try:
            page.wait_for_function(
                "(sel) => { const b = document.querySelector(sel); return Boolean(b && !b.disabled); }",
                arg=btn_nuevo_sel,
                timeout=timeout_ms,
            )
            return True
        except Exception:
            return False

    btn_nuevo = page.locator(btn_nuevo_sel).first
    btn_nuevo.wait_for(state="visible", timeout=10000)

    if not btn_nuevo.is_disabled():
        return btn_nuevo

    print(f"  [INFO][{nombre_etapa}] '{btn_nuevo_sel}' aparece deshabilitado; intentando habilitar vía #btnBuscar...")
    if btn_buscar_sel and page.locator(btn_buscar_sel).count() > 0:
        try:
            btn_buscar = page.locator(btn_buscar_sel).first
            if not btn_buscar.is_disabled():
                btn_buscar.click(timeout=10000)
                esperar_ajax_y_grid(page, grid_sel, timeout_ms=12000)
                if _esperar_habilitado(timeout_ms=4000):
                    print(f"  [OK][{nombre_etapa}] '{btn_nuevo_sel}' quedó habilitado tras #btnBuscar.")
                    return page.locator(btn_nuevo_sel).first
        except Exception:
            pass

    texto_link = _extraer_texto_link_menu(etapa_cfg)
    if texto_link:
        print(
            f"  [INFO][{nombre_etapa}] '{btn_nuevo_sel}' sigue deshabilitado; "
            f"re-ingresando vía navegar_por_menu_siaf('{texto_link}')..."
        )
        navegar_por_menu_siaf(
            page,
            texto_link,
            str(etapa_cfg.get("url_directa") or ""),
            selectores=selectores,
        )
        if etapa_cfg.get("anio"):
            seleccionar_combo_siaf(page, etapa_cfg["anio"], anio, obligatorio=False)
        if etapa_cfg.get("entidad"):
            seleccionar_combo_siaf(page, etapa_cfg["entidad"], entidad, obligatorio=False)
        btn_nuevo = page.locator(btn_nuevo_sel).first
        btn_nuevo.wait_for(state="visible", timeout=10000)
        if not btn_nuevo.is_disabled():
            print(f"  [OK][{nombre_etapa}] '{btn_nuevo_sel}' habilitado tras navegar por menú izquierdo.")
            return btn_nuevo

        if btn_buscar_sel and page.locator(btn_buscar_sel).count() > 0:
            try:
                btn_buscar = page.locator(btn_buscar_sel).first
                if not btn_buscar.is_disabled():
                    btn_buscar.click(timeout=10000)
                    esperar_ajax_y_grid(page, grid_sel, timeout_ms=12000)
            except Exception:
                pass

    if _esperar_habilitado(timeout_ms=8000):
        print(f"  [OK][{nombre_etapa}] '{btn_nuevo_sel}' habilitado correctamente.")
        return page.locator(btn_nuevo_sel).first

    raise RuntimeError(
        f"[{nombre_etapa}] El botón '{btn_nuevo_sel}' continúa deshabilitado tras #btnBuscar y "
        "navegación por menú izquierdo. Verifique el rol 'Presupuestal Pliego' y permisos en SIAF."
    )


# ============================================================================
# B. ETAPA 1 CONDICIONAL — CLASIFICADORES DE GASTO (clasificadorGasto)
# ============================================================================

def _existe_clasificador_en_grid_etapa1(
    page: Page,
    grid_selector: str,
    rubro_cod: str,
    clasificador_cod: str,
    max_paginas: int = 50,
) -> bool:
    """
    Verifica en #gridClasificadoresGasto si existe una fila donde coincidan
    OBLIGATORIAMENTE:
      1) La columna Rb (Rubro) de esa misma fila == rubro_cod (ej. '09' y nunca '00').
      2) El clasificador normalizado (solo dígitos) == normalizar_clasificador(clasificador_cod).
    Si el jqGrid tiene más de una página (Página 1 de N), recorre todas las páginas
    antes de concluir si existe o no.
    """
    clasif_norm = normalizar_clasificador(clasificador_cod)
    rub_clean = str(rubro_cod or "").strip()
    rub_no_zero = str(int(rub_clean)) if rub_clean.isdigit() else rub_clean
    if not clasif_norm or not rub_no_zero:
        return False

    grid_id = grid_selector[1:] if grid_selector.startswith("#") else grid_selector
    gbox_sel = f"#gbox_{grid_id}"

    # Volver a la página 1 si el paginador no está en la primera página
    try:
        first_btn = page.locator(f"{gbox_sel} td[id^='first_']").first
        if first_btn.count() > 0:
            cls = str(first_btn.get_attribute("class") or "")
            if "ui-state-disabled" not in cls.split():
                first_btn.click(timeout=5000)
                esperar_ajax_y_grid(page, grid_selector, timeout_ms=12000)
    except Exception:
        pass

    js_check_page = """({ gridSelector, gboxSel, rubNoZero, clasifNorm }) => {
        const onlyDigits = (s) => String(s || '').replace(/[^0-9]/g, '');
        const normCode = (s) => {
            const m = String(s || '').trim().match(/^0*(\\d+)(?:\\s*[-.:]|\\s|$)/);
            return m ? m[1] : '';
        };

        const table = document.querySelector(gridSelector);
        if (!table) return false;

        // Identificar índice de columna Rb (Rubro) en encabezados del jqGrid
        let rbIdx = -1;
        const gbox = document.querySelector(gboxSel);
        if (gbox) {
            const ths = Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead th'));
            for (let i = 0; i < ths.length; i++) {
                const txt = String(ths[i].textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const idAttr = String(ths[i].id || '').toLowerCase();
                if (
                    txt === 'rb' ||
                    txt === 'rb.' ||
                    txt === 'rubro' ||
                    txt.startsWith('rb ') ||
                    txt.includes('rubro') ||
                    idAttr.includes('rubro') ||
                    idAttr.endsWith('_rb')
                ) {
                    rbIdx = i;
                    break;
                }
            }
        }

        const rows = Array.from(table.querySelectorAll('tr.jqgrow'));
        for (const row of rows) {
            const rowTxt = String(row.innerText || row.textContent || '');
            if (!onlyDigits(rowTxt).includes(clasifNorm)) {
                continue;
            }

            const cells = Array.from(row.querySelectorAll('td'));
            let rbColChecked = false;
            let rbMatched = false;

            // 1) Coincidencia exacta por columna Rb (por aria-describedby o índice de encabezado)
            for (let i = 0; i < cells.length; i++) {
                const desc = String(cells[i].getAttribute('aria-describedby') || '').toLowerCase();
                const isRbCol = (i === rbIdx) || desc.includes('rubro') || desc.endsWith('_rb') || desc.includes('fuente_financ');
                if (isRbCol) {
                    rbColChecked = true;
                    const cellCode = normCode(cells[i].textContent || '');
                    if (cellCode !== '' && cellCode === rubNoZero) {
                        rbMatched = true;
                    }
                    break;
                }
            }

            if (rbMatched) {
                return true;
            }
            if (rbColChecked) {
                // La columna Rb existía en esta fila pero era otro rubro (ej. '00' vs '09'): pasar a la siguiente fila
                continue;
            }

            // 2) Respaldo estricto si no se detectó encabezado Rb: buscar una celda dedicada de 1-2 dígitos
            if (rbIdx < 0) {
                for (const td of cells) {
                    const raw = String(td.textContent || '').trim();
                    if (/^\\d{1,2}$/.test(raw) && String(parseInt(raw, 10)) === rubNoZero) {
                        return true;
                    }
                }
            }
        }
        return false;
    }"""

    for _pagina in range(max_paginas):
        try:
            encontrado = bool(
                page.evaluate(
                    js_check_page,
                    {
                        "gridSelector": grid_selector,
                        "gboxSel": gbox_sel,
                        "rubNoZero": rub_no_zero,
                        "clasifNorm": clasif_norm,
                    },
                )
            )
            if encontrado:
                return True
        except Exception:
            pass

        # Verificar si existe página siguiente habilitada en el paginador jqGrid
        try:
            next_btn = page.locator(f"{gbox_sel} td[id^='next_']").first
            if next_btn.count() == 0:
                break
            next_cls = str(next_btn.get_attribute("class") or "")
            if "ui-state-disabled" in next_cls.split():
                break
            next_btn.click(timeout=5000)
            esperar_ajax_y_grid(page, grid_selector, timeout_ms=12000)
        except Exception:
            break

    return False


def _buscar_fila_meta_en_cadena_programatica(
    page: Page,
    grid_selector: str,
    sec_func: str,
    max_paginas: int = 100,
) -> Tuple[Optional[Locator], Dict[str, str]]:
    """
    Busca una Meta en #gridCadenaProgramatica leyendo EXCLUSIVAMENTE la columna 'Sec Func.'
    (excluyendo explícitamente la columna 'Meta' que contiene '00001').
    Estrategia de paginación:
      1) Intenta seleccionar el valor máximo disponible en select.ui-pg-selbox.
      2) Calcula pag_estimada = max(1, (int(sec_func) - 1) // filas_por_pagina + 1),
         salta directamente escribiendo en input.ui-pg-input + Enter y evalúa la página.
      3) Si no aparece en pag_estimada, compara int(sec_func) contra el primer y último
         Sec Func. de la página actual para retroceder (pag - 1) o avanzar (pag + 1).
      4) Lleva un conjunto paginas_visitadas y, si aún no aparece (por ordenamiento distinto),
         recorre las páginas faltantes desde la 1 hasta sp_1_... usando el botón Siguiente
         (td.ui-pg-button[id^='next_']:not(.ui-state-disabled)) o input.ui-pg-input + Enter
         esperando a que cambie el valor de input.ui-pg-input antes de leer cada página.
    """
    target_sf = str(sec_func or "").strip().zfill(4)
    if not target_sf:
        return None, {}
    target_int: Optional[int] = int(target_sf) if target_sf.isdigit() else None

    grid_id = grid_selector[1:] if grid_selector.startswith("#") else grid_selector
    gbox_sel = f"#gbox_{grid_id}"

    # 1) Intentar ampliar el tamaño de página en select.ui-pg-selbox al máximo disponible
    try:
        sel_box = page.locator(f"{gbox_sel} select.ui-pg-selbox").first
        if sel_box.count() > 0 and sel_box.is_visible():
            max_opt = page.evaluate(
                """(gboxSel) => {
                    const sel = document.querySelector(gboxSel + ' select.ui-pg-selbox');
                    if (!sel) return null;
                    const cur = String(sel.value || '').trim();
                    let bestVal = '';
                    let bestNum = -1;
                    for (const opt of Array.from(sel.options)) {
                        const raw = String(opt.value || opt.textContent || '').trim();
                        const n = parseInt(raw, 10);
                        if (!isNaN(n) && n > bestNum) {
                            bestNum = n;
                            bestVal = String(opt.value);
                        }
                    }
                    return { cur, bestVal, bestNum };
                }""",
                gbox_sel,
            )
            if isinstance(max_opt, dict) and max_opt.get("bestVal") and max_opt.get("bestVal") != max_opt.get("cur"):
                sel_box.select_option(str(max_opt["bestVal"]), timeout=5000)
                esperar_ajax_y_grid(page, grid_selector, timeout_ms=12000)
                page.wait_for_timeout(200)
    except Exception:
        pass

    js_inspect_page = """({ gridSelector, gboxSel, targetSf }) => {
        const table = document.querySelector(gridSelector);
        if (!table) return null;

        let secIdx = -1;
        let prgIdx = -1;
        let finIdx = -1;
        let secThId = '';

        const gbox = document.querySelector(gboxSel);
        if (gbox) {
            const ths = Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead th'));
            for (let i = 0; i < ths.length; i++) {
                const idAttr = String(ths[i].id || '').trim();
                const idLow = idAttr.toLowerCase();
                const normTxt = String(ths[i].textContent || '')
                    .replace(/[\\s\\r\\n.]+/g, '')
                    .toLowerCase();

                // Excluir explícitamente la columna 'Meta' (contiene 00001, no Sec Func.)
                const isExcludedMeta = (normTxt === 'meta' || idLow.endsWith('_meta'));
                if (
                    secIdx < 0 &&
                    !isExcludedMeta &&
                    idAttr &&
                    (
                        normTxt === 'secfunc' ||
                        idLow.includes('secfunc') ||
                        idLow.includes('sec_func')
                    )
                ) {
                    secIdx = i;
                    secThId = idAttr;
                }
                if (
                    prgIdx < 0 && (
                        normTxt === 'prg' ||
                        normTxt.startsWith('programa') ||
                        idLow.includes('programa') ||
                        idLow.endsWith('_prg')
                    )
                ) {
                    prgIdx = i;
                }
                if (
                    finIdx < 0 && (
                        normTxt === 'finalidad' ||
                        normTxt.includes('finalidad') ||
                        idLow.includes('finalidad')
                    )
                ) {
                    finIdx = i;
                }
            }
        }

        // Leer estado del paginador actual
        let curPage = 1;
        let totalPages = 1;
        let rowsPerPage = 10;
        if (gbox) {
            const inp = gbox.querySelector('input.ui-pg-input');
            if (inp) {
                const p = parseInt(String(inp.value || '').trim(), 10);
                if (!isNaN(p) && p >= 1) curPage = p;
            }
            const sp = gbox.querySelector("span[id^='sp_1_']");
            if (sp) {
                const tp = parseInt(String(sp.textContent || '').replace(/[^0-9]/g, ''), 10);
                if (!isNaN(tp) && tp >= 1) totalPages = tp;
            }
            const sel = gbox.querySelector('select.ui-pg-selbox');
            if (sel) {
                const rpp = parseInt(String(sel.value || '').trim(), 10);
                if (!isNaN(rpp) && rpp >= 1) rowsPerPage = rpp;
            }
        }

        const rows = Array.from(table.querySelectorAll('tr.jqgrow'));
        const firstRowSig = rows.length > 0 ? String(rows[0].id || rows[0].textContent || '').slice(0, 80) : '';
        let firstSecInt = null;
        let lastSecInt = null;
        let foundMatch = null;

        for (let rIdx = 0; rIdx < rows.length; rIdx++) {
            const row = rows[rIdx];
            const cells = Array.from(row.querySelectorAll('td'));
            let secCell = null;

            // 1) Coincidencia exacta por aria-describedby igual al th[id] de Sec Func. (excluyendo _meta)
            for (let c = 0; c < cells.length; c++) {
                const desc = String(cells[c].getAttribute('aria-describedby') || '').trim();
                const descLow = desc.toLowerCase();
                if (descLow.endsWith('_meta')) continue;
                if (
                    (secThId && desc === secThId) ||
                    descLow.includes('secfunc') ||
                    descLow.includes('sec_func')
                ) {
                    secCell = cells[c];
                    break;
                }
            }
            // 2) Fallback exclusivo al índice del encabezado Sec Func.
            if (!secCell && secIdx >= 0 && secIdx < cells.length) {
                secCell = cells[secIdx];
            }
            if (!secCell) continue;

            const rawSec = String(secCell.textContent || '').trim();
            if (!rawSec) continue;
            const isDigits = /^\\d+$/.test(rawSec);
            const normSec = isDigits ? rawSec.padStart(4, '0') : rawSec;
            if (isDigits) {
                const secNum = parseInt(rawSec, 10);
                if (firstSecInt === null) firstSecInt = secNum;
                lastSecInt = secNum;
            }

            if (normSec === targetSf && !foundMatch) {
                let prgVal = '';
                let finVal = '';
                for (let c = 0; c < cells.length; c++) {
                    const desc = String(cells[c].getAttribute('aria-describedby') || '').toLowerCase();
                    const val = String(cells[c].textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!prgVal && (c === prgIdx || desc.includes('programa') || desc.endsWith('_prg'))) {
                        prgVal = val;
                    }
                    if (!finVal && (c === finIdx || desc.includes('finalidad'))) {
                        finVal = val;
                    }
                }
                foundMatch = {
                    rowIndex: rIdx,
                    rowId: String(row.id || ''),
                    sec_func: normSec,
                    prg: prgVal,
                    finalidad: finVal,
                };
            }
        }

        return {
            found: Boolean(foundMatch),
            match: foundMatch,
            curPage,
            totalPages,
            rowsPerPage: rowsPerPage || rows.length || 10,
            rowCount: rows.length,
            firstSecInt,
            lastSecInt,
            firstRowSig,
        };
    }"""

    def _leer_pagina_actual() -> Dict[str, Any]:
        data = page.evaluate(
            js_inspect_page,
            {
                "gridSelector": grid_selector,
                "gboxSel": gbox_sel,
                "targetSf": target_sf,
            },
        )
        return data if isinstance(data, dict) else {}

    def _construir_resultado(data: Dict[str, Any]) -> Tuple[Locator, Dict[str, str]]:
        match = data.get("match") or {}
        row_id = str(match.get("rowId") or "").strip()
        row_idx = int(match.get("rowIndex") or 0)
        info = {
            "sec_func": str(match.get("sec_func") or target_sf),
            "prg": str(match.get("prg") or ""),
            "finalidad": str(match.get("finalidad") or ""),
        }
        if row_id:
            loc = page.locator(f"{grid_selector} tr.jqgrow[id='{row_id}']").first
            if loc.count() > 0:
                return loc, info
        return page.locator(f"{grid_selector} tr.jqgrow").nth(row_idx), info

    def _esperar_cambio_pagina(pagina_anterior: int, sig_anterior: str, pagina_esperada: Optional[int] = None) -> None:
        esperar_ajax_y_grid(page, grid_selector, timeout_ms=12000)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = page.evaluate(
                """({ gridSelector, gboxSel }) => {
                    const gbox = document.querySelector(gboxSel);
                    const inp = gbox ? gbox.querySelector('input.ui-pg-input') : null;
                    const p = inp ? parseInt(String(inp.value || '').trim(), 10) : NaN;
                    const firstRow = document.querySelector(gridSelector + ' tr.jqgrow');
                    const sig = firstRow ? String(firstRow.id || firstRow.textContent || '').slice(0, 80) : '';
                    return { page: isNaN(p) ? null : p, sig };
                }""",
                {"gridSelector": grid_selector, "gboxSel": gbox_sel},
            )
            cur_p = snap.get("page") if isinstance(snap, dict) else None
            cur_sig = str(snap.get("sig") or "") if isinstance(snap, dict) else ""
            if pagina_esperada is not None and cur_p == pagina_esperada:
                if cur_p == pagina_anterior or cur_sig != sig_anterior:
                    break
            elif cur_p is not None and cur_p != pagina_anterior:
                break
            elif cur_sig and cur_sig != sig_anterior:
                break
            page.wait_for_timeout(120)
        esperar_ajax_y_grid(page, grid_selector, timeout_ms=8000)

    def _ir_a_pagina(destino: int, cur_data: Dict[str, Any], usar_boton_next: bool = False) -> Dict[str, Any]:
        cur_p = int(cur_data.get("curPage") or 1)
        sig_prev = str(cur_data.get("firstRowSig") or "")
        if cur_p == destino:
            return cur_data

        if usar_boton_next and destino == cur_p + 1:
            next_btn = page.locator(f"{gbox_sel} td.ui-pg-button[id^='next_']:not(.ui-state-disabled)").first
            if next_btn.count() > 0:
                next_btn.click(timeout=5000)
                _esperar_cambio_pagina(cur_p, sig_prev, pagina_esperada=destino)
                return _leer_pagina_actual()

        pg_input = page.locator(f"{gbox_sel} input.ui-pg-input").first
        if pg_input.count() > 0 and pg_input.is_visible():
            pg_input.click(timeout=4000)
            pg_input.fill(str(destino), timeout=4000)
            pg_input.press("Enter", timeout=4000)
            _esperar_cambio_pagina(cur_p, sig_prev, pagina_esperada=destino)
            return _leer_pagina_actual()

        # Fallback por botón Siguiente si no hay input.ui-pg-input visible
        if destino > cur_p:
            next_btn = page.locator(f"{gbox_sel} td.ui-pg-button[id^='next_']:not(.ui-state-disabled)").first
            if next_btn.count() > 0:
                next_btn.click(timeout=5000)
                _esperar_cambio_pagina(cur_p, sig_prev)
                return _leer_pagina_actual()

        return _leer_pagina_actual()

    # Leer estado inicial (filas por página, total de páginas, página actual)
    cur_data = _leer_pagina_actual()
    if not cur_data:
        return None, {}

    total_paginas = min(max_paginas, max(1, int(cur_data.get("totalPages") or 1)))
    filas_por_pagina = max(1, int(cur_data.get("rowsPerPage") or cur_data.get("rowCount") or 10))
    paginas_visitadas: set[int] = set()

    # 2) Salto directo a página estimada
    if target_int is not None and total_paginas > 1:
        pag_estimada = min(total_paginas, max(1, (target_int - 1) // filas_por_pagina + 1))
        if int(cur_data.get("curPage") or 1) != pag_estimada:
            print(
                f"    [Etapa 1] Saltando a página estimada {pag_estimada}/{total_paginas} "
                f"en {grid_selector} (Sec Func={target_sf}, {filas_por_pagina} filas/pág.)..."
            )
            cur_data = _ir_a_pagina(pag_estimada, cur_data)

    cur_p = int(cur_data.get("curPage") or 1)
    paginas_visitadas.add(cur_p)
    if cur_data.get("found"):
        return _construir_resultado(cur_data)

    # 3) Búsqueda direccional comparando int(sec_func) contra primer y último Sec Func. de la página actual
    first_sec = cur_data.get("firstSecInt")
    last_sec = cur_data.get("lastSecInt")
    if target_int is not None and total_paginas > 1:
        if isinstance(first_sec, int) and target_int < first_sec:
            # Retroceder página por página (pag - 1) hasta llegar a la página 1
            for p_dest in range(cur_p - 1, 0, -1):
                if p_dest in paginas_visitadas:
                    continue
                cur_data = _ir_a_pagina(p_dest, cur_data)
                cur_p = int(cur_data.get("curPage") or p_dest)
                paginas_visitadas.add(cur_p)
                if cur_data.get("found"):
                    return _construir_resultado(cur_data)
        elif isinstance(last_sec, int) and target_int > last_sec:
            # Avanzar página por página (pag + 1) hasta total_paginas
            for p_dest in range(cur_p + 1, total_paginas + 1):
                if p_dest in paginas_visitadas:
                    continue
                cur_data = _ir_a_pagina(p_dest, cur_data, usar_boton_next=True)
                cur_p = int(cur_data.get("curPage") or p_dest)
                paginas_visitadas.add(cur_p)
                if cur_data.get("found"):
                    return _construir_resultado(cur_data)

    # 4) Fallback completo: revisar cualquier página faltante desde la 1 hasta total_paginas
    paginas_faltantes = [p for p in range(1, total_paginas + 1) if p not in paginas_visitadas]
    for p_dest in paginas_faltantes:
        cur_p_now = int(cur_data.get("curPage") or 1)
        cur_data = _ir_a_pagina(p_dest, cur_data, usar_boton_next=(p_dest == cur_p_now + 1))
        cur_p_after = int(cur_data.get("curPage") or p_dest)
        paginas_visitadas.add(cur_p_after)
        paginas_visitadas.add(p_dest)
        if cur_data.get("found"):
            return _construir_resultado(cur_data)

    return None, {}


def ejecutar_etapa1_clasificadores(
    page: Page,
    nota: Dict[str, Any],
    selectores: Dict[str, Any],
    forzar_etapa1: bool = False,
    partidas_objetivo: Optional[List[Dict[str, Any]]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Etapa 1 Condicional:
      - No se ejecuta por defecto si todas las partidas traen requiere_etapa1=False
        y no se pasó --forzar-etapa1.
      - Si una o más partidas requieren Etapa 1 (o en fallback automático desde Etapa 2),
        ubica la fila de la Meta en #gridCadenaProgramatica por coincidencia exacta en
        la columna 'Sec Func' (recorriendo páginas), verifica primero
        #gridClasificadoresGasto validando Rubro (Rb) + Clasificador y solo incorpora
        las que realmente falten.
      - Cierra siempre el modal "Clasificadores de Gasto" en bloque finally al terminar
        cada meta y al salir de Etapa 1.
    """
    detalle = nota.get("detalle_gasto") or []
    if partidas_objetivo is not None:
        a_procesar = list(partidas_objetivo)
    elif forzar_etapa1:
        a_procesar = list(detalle)
    else:
        a_procesar = [d for d in detalle if bool(d.get("requiere_etapa1"))]

    if not a_procesar:
        print("  [Etapa 1] Omitida: todas las partidas tienen requiere_etapa1=false (ya existen en MarcoPresupuestal).")
        return {"ejecutada": False, "verificados": 0, "incorporados": [], "ya_existentes": []}

    cfg = selectores["etapa1_clasificadores_gasto"]
    anio = str(nota.get("anio") or datetime.datetime.now().year)
    entidad = str(nota.get("entidad") or selectores.get("entidad_default") or "301281").strip()
    rubro_cod = str(nota.get("rubro_cod") or "").strip()

    por_meta: Dict[str, List[str]] = {}
    for item in a_procesar:
        sf = str(item.get("sec_func") or "").strip().zfill(4)
        clasif = str(item.get("clasificador_cod") or "").strip()
        if not sf or not clasif:
            continue
        por_meta.setdefault(sf, [])
        if all(normalizar_clasificador(c) != normalizar_clasificador(clasif) for c in por_meta[sf]):
            por_meta[sf].append(clasif)

    print(
        f"  [Etapa 1] Ejecutando incorporación condicional de clasificadores "
        f"({sum(len(v) for v in por_meta.values())} partida(s) en {len(por_meta)} meta(s))..."
    )

    navegar_por_menu_siaf(page, "Gastos", cfg.get("url_directa", ""), selectores=selectores)
    seleccionar_combo_siaf(page, cfg["anio"], anio, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["entidad"], entidad, obligatorio=False)
    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_metas"], timeout_ms=15000)

    incorporados: List[str] = []
    ya_existentes: List[str] = []
    verificados = 0

    try:
        for sec_func, clasificadores in por_meta.items():
            fila_meta, meta_info = _buscar_fila_meta_en_cadena_programatica(
                page, cfg["grid_metas"], sec_func=sec_func
            )
            if fila_meta is None:
                raise RuntimeError(
                    f"[Etapa 1] No se encontró la Meta (Sec Func={sec_func}) en {cfg['grid_metas']}."
                )

            print(
                f"  [Etapa 1] Abriendo Clasif. de "
                f"SecFunc={meta_info.get('sec_func', sec_func)}, "
                f"Prg={meta_info.get('prg', '')}, "
                f"Finalidad={meta_info.get('finalidad', '')}"
            )

            link_clasif = fila_meta.locator(cfg["link_clasif_en_fila"]).first
            link_clasif.scroll_into_view_if_needed(timeout=3000)
            link_clasif.click(timeout=8000)
            esperar_ajax_y_grid(page, cfg["grid_clasificadores_existentes"], timeout_ms=15000)

            try:
                for clasif in clasificadores:
                    verificados += 1
                    existe_en_rubro = _existe_clasificador_en_grid_etapa1(
                        page,
                        cfg["grid_clasificadores_existentes"],
                        rubro_cod=rubro_cod,
                        clasificador_cod=clasif,
                    )

                    if existe_en_rubro:
                        print(
                            f"    - [Etapa 1] Meta {sec_func} / Rubro {rubro_cod} / {clasif}: "
                            f"ya figura en {cfg['grid_clasificadores_existentes']} (omitido)."
                        )
                        ya_existentes.append(f"{sec_func}:{rubro_cod}:{clasif}")
                        continue

                    print(
                        f"    - [Etapa 1] Meta {sec_func} / Rubro {rubro_cod} / {clasif}: "
                        "faltante en este rubro -> abriendo #btnNuevoClasificador..."
                    )
                    page.locator(cfg["btn_nuevo_clasificador"]).first.click(timeout=8000)
                    esperar_ajax_y_grid(page, timeout_ms=10000)

                    descomp = descomponer_clasificador(clasif)
                    seleccionar_combo_siaf(page, cfg["modal_rubro"], rubro_cod, obligatorio=False)
                    if descomp["generica"]:
                        seleccionar_combo_siaf(
                            page, cfg["modal_generica"], descomp["generica"][0],
                            candidatos_extra=descomp["generica"][1:], obligatorio=False
                        )
                    if descomp["subgenerica"]:
                        seleccionar_combo_siaf(
                            page, cfg["modal_subgenerica"], descomp["subgenerica"][0],
                            candidatos_extra=descomp["subgenerica"][1:], obligatorio=False
                        )
                    if descomp["subgenerica_det"]:
                        seleccionar_combo_siaf(
                            page, cfg["modal_subgenerica_det"], descomp["subgenerica_det"][0],
                            candidatos_extra=descomp["subgenerica_det"][1:], obligatorio=False
                        )
                    if descomp["especifica"]:
                        seleccionar_combo_siaf(
                            page, cfg["modal_especifica"], descomp["especifica"][0],
                            candidatos_extra=descomp["especifica"][1:], obligatorio=False
                        )

                    page.locator(cfg["modal_btn_buscar"]).first.click(timeout=10000)
                    esperar_ajax_y_grid(page, cfg["modal_grid_agregar"], timeout_ms=15000)

                    fila_add = buscar_fila_jqgrid(page, cfg["modal_grid_agregar"], clasificador_cod=clasif)
                    if fila_add is None:
                        raise RuntimeError(
                            f"[Etapa 1] No se encontró el clasificador {clasif} en {cfg['modal_grid_agregar']}."
                        )

                    chk = fila_add.locator(cfg["modal_checkbox"]).first
                    chk.scroll_into_view_if_needed(timeout=3000)
                    try:
                        chk.check(force=True, timeout=5000)
                    except Exception:
                        chk.click(force=True, timeout=5000)
                    page.wait_for_timeout(150)

                    if not chk.is_checked():
                        print(
                            f"    [AVISO][Etapa 1] Checkbox no quedó marcado en el primer intento para {clasif}; "
                            "reintentando clic directo en celda/input..."
                        )
                        try:
                            chk.click(force=True, timeout=5000)
                        except Exception:
                            pass
                        page.wait_for_timeout(150)

                    if not chk.is_checked():
                        try:
                            chk.locator("xpath=..").click(force=True, timeout=5000)
                        except Exception:
                            pass
                        page.wait_for_timeout(150)

                    if not chk.is_checked():
                        raise RuntimeError(
                            f"[Etapa 1] No se pudo marcar el checkbox {cfg['modal_checkbox']} "
                            f"para Meta {sec_func} / Rubro {rubro_cod} / {clasif} en {cfg['modal_grid_agregar']}."
                        )
                    print(
                        f"    [INFO][Etapa 1] Checkbox confirmado marcado para {clasif} "
                        f"en {cfg['modal_grid_agregar']}."
                    )

                    if dry_run:
                        print(
                            f"    [DRY-RUN][Etapa 1] Clasificador {clasif} (Meta {sec_func}, Rubro {rubro_cod}) "
                            "validado y marcado en #gridAddClasificadorGasto. Detenido antes de Guardar."
                        )
                        confirmar_dialogo_visible(page, "Cancelar", timeout_ms=4000, obligatorio=False, selectores=selectores)
                        incorporados.append(f"DRYRUN:{sec_func}:{rubro_cod}:{clasif}")
                    else:
                        # 1) Pulsar botón Guardar del diálogo superior activo (.last)
                        btn_guardar = page.locator("div.ui-dialog:visible button:has-text('Guardar')").last
                        btn_guardar.wait_for(state="visible", timeout=6000)
                        btn_guardar.scroll_into_view_if_needed(timeout=3000)
                        btn_guardar.click(timeout=8000)
                        print(
                            f"    [INFO][Etapa 1] Clic en Guardar ejecutado para "
                            f"Meta {sec_func} / Rubro {rubro_cod} / {clasif}."
                        )

                        # 2) Esperar hasta 5 s por diálogo de confirmación/alerta del SIAF,
                        #    imprimir texto visible y confirmar popups sucesivos (Si -> Aceptar o Aceptar)
                        modal_add_grid = page.locator(cfg["modal_grid_agregar"]).first
                        deadline_popup = time.monotonic() + 5.0
                        popup_atendido = False

                        for _paso_dlg in range(5):
                            # Esperar aparición de popup de confirmación/alerta distinto al modal de agregar/listado
                            top_popup_btn = None
                            top_popup_text = ""
                            wait_limit = deadline_popup if _paso_dlg == 0 else (time.monotonic() + 3.0)

                            while time.monotonic() < wait_limit:
                                info_dlg = page.evaluate(
                                    """({ gridExistSel, gridAddSel }) => {
                                        const dialogs = Array.from(document.querySelectorAll('div.ui-dialog'))
                                            .filter((d) => {
                                                const st = window.getComputedStyle(d);
                                                return st.display !== 'none' && st.visibility !== 'hidden' && d.offsetParent !== null;
                                            });
                                        if (dialogs.length === 0) return null;
                                        // Ordenar por z-index ascendente y tomar el superior
                                        dialogs.sort((a, b) => (parseInt(window.getComputedStyle(a).zIndex || '0', 10) || 0) - (parseInt(window.getComputedStyle(b).zIndex || '0', 10) || 0));
                                        const top = dialogs[dialogs.length - 1];
                                        const isMainGrid = Boolean(top.querySelector(gridExistSel));
                                        const isAddGrid = Boolean(top.querySelector(gridAddSel));
                                        if (isMainGrid || isAddGrid) return null;
                                        const contentEl = top.querySelector('.ui-dialog-content') || top;
                                        const msg = String(contentEl.innerText || contentEl.textContent || '')
                                            .replace(/\\s+/g, ' ').trim();
                                        const btns = Array.from(top.querySelectorAll('button')).map((b) =>
                                            String(b.innerText || b.textContent || '').trim()
                                        );
                                        return { msg, btns };
                                    }""",
                                    {
                                        "gridExistSel": cfg["grid_clasificadores_existentes"],
                                        "gridAddSel": cfg["modal_grid_agregar"],
                                    },
                                )
                                if info_dlg:
                                    top_popup_text = str(info_dlg.get("msg") or "").strip()
                                    btns_list = [str(b).strip() for b in (info_dlg.get("btns") or [])]
                                    for objetivo in ("Si", "Sí", "Aceptar"):
                                        if any(b.lower() == objetivo.lower() for b in btns_list):
                                            top_popup_btn = objetivo
                                            break
                                    if top_popup_btn is None and btns_list:
                                        for objetivo in ("Si", "Sí", "Aceptar"):
                                            if any(objetivo.lower() in b.lower() for b in btns_list):
                                                top_popup_btn = objetivo
                                                break
                                    break
                                # Si el modal de agregar ya cerró y no hay popup pendiente tras 1s, continuar
                                try:
                                    if _paso_dlg > 0 and not modal_add_grid.is_visible():
                                        break
                                except Exception:
                                    pass
                                page.wait_for_timeout(150)

                            if top_popup_text:
                                print(f"    [INFO][Etapa 1] Mensaje SIAF: {top_popup_text}")

                            if top_popup_btn:
                                popup_atendido = True
                                loc_btn = page.locator(
                                    f"div.ui-dialog:visible button:has-text('{top_popup_btn}')"
                                ).last
                                loc_btn.wait_for(state="visible", timeout=4000)
                                loc_btn.click(timeout=6000)
                                try:
                                    page.wait_for_load_state("networkidle", timeout=4000)
                                except Exception:
                                    pass
                                esperar_ajax_y_grid(page, timeout_ms=8000)
                                page.wait_for_timeout(200)
                            else:
                                break

                        if not popup_atendido:
                            try:
                                page.wait_for_load_state("networkidle", timeout=4000)
                            except Exception:
                                pass
                            esperar_ajax_y_grid(page, timeout_ms=8000)

                        # Esperar cierre del modal de agregar clasificador (#gridAddClasificadorGasto)
                        try:
                            modal_add_grid.wait_for(state="hidden", timeout=6000)
                        except Exception:
                            # Si el modal de agregar quedó abierto (p. ej. alerta de validación SIAF), cerrarlo para verificar el grid principal
                            try:
                                top_cancel = page.locator("div.ui-dialog:visible button:has-text('Cancelar')").last
                                if top_cancel.is_visible():
                                    top_cancel.click(timeout=3000)
                                    modal_add_grid.wait_for(state="hidden", timeout=4000)
                            except Exception:
                                pass

                        esperar_ajax_y_grid(page, cfg["grid_clasificadores_existentes"], timeout_ms=12000)

                        # 3) Verificación obligatoria post-guardado en #gridClasificadoresGasto (todas las páginas)
                        confirmado_en_grid = _existe_clasificador_en_grid_etapa1(
                            page,
                            cfg["grid_clasificadores_existentes"],
                            rubro_cod=rubro_cod,
                            clasificador_cod=clasif,
                        )
                        if not confirmado_en_grid:
                            req_code_err = str(
                                nota.get("numero_requerimiento")
                                or nota.get("requerimiento_id")
                                or sec_func
                            )
                            WORK_DIRS["logs"].mkdir(parents=True, exist_ok=True)
                            shot_path = (
                                WORK_DIRS["logs"]
                                / f"error_etapa1_{sanitize_filename(req_code_err)}.png"
                            )
                            try:
                                page.screenshot(path=str(shot_path), full_page=True)
                                print(f"    [ERROR][Etapa 1] Captura guardada en: {shot_path}")
                            except Exception:
                                pass
                            raise RuntimeError(
                                f"[Etapa 1] La partida Meta {sec_func} / Rubro {rubro_cod} / {clasif} "
                                "no quedó grabada tras pulsar Guardar"
                            )

                        print(
                            f"    [OK][Etapa 1] Confirmado en {cfg['grid_clasificadores_existentes']}: "
                            f"Clasificador {clasif} incorporado a Meta {sec_func} (Rubro {rubro_cod})."
                        )
                        incorporados.append(f"{sec_func}:{rubro_cod}:{clasif}")
            finally:
                # Cerrar siempre el modal "Clasificadores de Gasto" y esperar desaparición del overlay
                cerrar_modales_jquery_visibles(page, timeout_ms=5000)
    finally:
        cerrar_modales_jquery_visibles(page, timeout_ms=5000)

    return {
        "ejecutada": True,
        "verificados": verificados,
        "incorporados": incorporados,
        "ya_existentes": ya_existentes,
    }


# ============================================================================
# C. ETAPA 2 — NOTA DE MODIFICACIÓN PRESUPUESTAL + VERIFICACIÓN
# ============================================================================

def _extraer_nro_nota_de_fila(texto_fila: str) -> str:
    # Priorizar secuencia de 10 dígitos (ej. 0000001998)
    m10 = re.search(r"\b(\d{10})\b", texto_fila)
    if m10:
        return m10.group(1)
    # Fallback: primer número de 4 a 9 dígitos que no sea el año fiscal ni fecha dd/mm/yyyy
    for m in re.finditer(r"(?<![/\d])(\d{4,9})(?![/\d])", texto_fila):
        cand = m.group(1)
        if cand in ("2024", "2025", "2026", "2027", "2028"):
            continue
        return cand
    return ""


def _agregar_partida_en_submodal_etapa2(
    page: Page,
    linea: Dict[str, Any],
    nota: Dict[str, Any],
    selectores: Dict[str, Any],
    dry_run: bool,
) -> bool:
    """
    Ejecuta la búsqueda y selección de una partida dentro del submodal de Etapa 2
    (#btnAgregarGasto -> #cboMetaBusGasto / combos clasificador -> #btnBuscarClasifGasto
    -> #gridGastoClasificador -> input.checkGasto -> Aceptar).
    Incluye fallback automático a Etapa 1 en pestaña auxiliar si la partida venía con
    requiere_etapa1=False y no apareció en #gridGastoClasificador.
    """
    cfg = selectores["etapa2_nota_modificacion"]
    sf = str(linea.get("sec_func") or "").strip().zfill(4)
    clasif = str(linea.get("clasificador_cod") or "").strip()
    descomp = descomponer_clasificador(clasif)

    page.locator(cfg["modal_btn_agregar_gasto"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, timeout_ms=10000)

    seleccionar_combo_siaf(page, cfg["submodal_meta"], sf, obligatorio=True)

    for key_combo, key_part in (
        ("submodal_generica", "generica"),
        ("submodal_subgenerica", "subgenerica"),
        ("submodal_subgenerica_det", "subgenerica_det"),
        ("submodal_especifica", "especifica"),
        ("submodal_especifica_det", "especifica_det"),
    ):
        cands = descomp.get(key_part) or []
        if cands:
            seleccionar_combo_siaf(
                page,
                cfg[key_combo],
                cands[0],
                candidatos_extra=cands[1:],
                obligatorio=False,
            )

    page.locator(cfg["submodal_btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["submodal_grid_partidas"], timeout_ms=15000)

    fila_partida = buscar_fila_jqgrid(
        page,
        cfg["submodal_grid_partidas"],
        clasificador_cod=clasif,
        sec_func=sf,
    )
    if fila_partida is None:
        fila_partida = buscar_fila_jqgrid(
            page,
            cfg["submodal_grid_partidas"],
            clasificador_cod=clasif,
        )

    used_fallback = False
    if fila_partida is None and not bool(linea.get("requiere_etapa1")):
        print(
            f"  [FALLBACK Etapa 1] La partida Meta {sf} / {clasif} (requiere_etapa1=false) "
            "no apareció en #gridGastoClasificador. Ejecutando Etapa 1 en pestaña auxiliar..."
        )
        aux_page = page.context.new_page()
        try:
            ejecutar_etapa1_clasificadores(
                aux_page,
                nota,
                selectores,
                partidas_objetivo=[{**linea, "requiere_etapa1": True}],
                dry_run=dry_run,
            )
            used_fallback = True
        finally:
            try:
                aux_page.close()
            except Exception:
                pass

        if not dry_run:
            # Reintentar búsqueda en el submodal ya abierto
            page.locator(cfg["submodal_btn_buscar"]).first.click(timeout=10000)
            esperar_ajax_y_grid(page, cfg["submodal_grid_partidas"], timeout_ms=15000)
            fila_partida = buscar_fila_jqgrid(
                page,
                cfg["submodal_grid_partidas"],
                clasificador_cod=clasif,
                sec_func=sf,
            ) or buscar_fila_jqgrid(
                page,
                cfg["submodal_grid_partidas"],
                clasificador_cod=clasif,
            )

    if fila_partida is None:
        if dry_run and used_fallback:
            print(
                f"  [DRY-RUN][Etapa 2] Partida {sf}/{clasif} requirió fallback Etapa 1 "
                "(no se guardó en dry-run; cerrando submodal)."
            )
            confirmar_dialogo_visible(page, "Cancelar", timeout_ms=4000, obligatorio=False, selectores=selectores)
            return True
        raise RuntimeError(
            f"[Etapa 2] No se encontró la partida Meta {sf} / {clasif} en {cfg['submodal_grid_partidas']}."
        )

    chk = fila_partida.locator(cfg["submodal_checkbox"]).first
    chk.scroll_into_view_if_needed(timeout=3000)
    chk.check(timeout=5000)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=8000, obligatorio=True, selectores=selectores)
    esperar_ajax_y_grid(page, cfg["grid_gasto"], timeout_ms=12000)
    return used_fallback


def _monto_entero_puro(valor: Any) -> str:
    """Convierte cualquier monto numérico a cadena de entero puro (sin decimales ni separadores)."""
    return str(int(round(float(valor or 0))))


def _leer_marco_disponible_fila_grid_gasto(
    page: Page,
    grid_selector: str,
    fila_loc: Locator,
) -> Optional[float]:
    """
    Lee el valor numérico real de la columna 'Marco Disponible' para una fila de #gridGasto
    usando los encabezados th[id] / aria-describedby de #gbox_gridGasto.
    """
    grid_id = grid_selector[1:] if grid_selector.startswith("#") else grid_selector
    gbox_sel = f"#gbox_{grid_id}"
    try:
        res = fila_loc.evaluate(
            """(tr, gboxSel) => {
                const normText = (s) =>
                    String(s || '')
                        .normalize('NFD')
                        .replace(/[\\u0300-\\u036f]/g, '')
                        .replace(/\\s+/g, ' ')
                        .trim()
                        .toLowerCase();

                const parseSiafNumber = (raw) => {
                    let s = String(raw || '').trim();
                    if (!s) return null;
                    let neg = false;
                    if (s.startsWith('(') && s.endsWith(')')) {
                        neg = true;
                        s = s.slice(1, -1).trim();
                    }
                    s = s.replace(/[\\u2212\\u2013\\u2014]/g, '-');
                    s = s.replace(/S\\//gi, '').replace(/[\\s\\u00A0]/g, '');
                    if (s.startsWith('-')) {
                        neg = true;
                        s = s.slice(1);
                    } else if (s.endsWith('-')) {
                        neg = true;
                        s = s.slice(0, -1);
                    }
                    if (!s || !/[0-9]/.test(s)) return null;

                    const hasComma = s.includes(',');
                    const hasDot = s.includes('.');
                    if (hasComma && hasDot) {
                        if (s.lastIndexOf(',') > s.lastIndexOf('.')) {
                            s = s.replace(/\\./g, '').replace(',', '.');
                        } else {
                            s = s.replace(/,/g, '');
                        }
                    } else if (hasComma) {
                        const parts = s.split(',');
                        if (parts.length === 2 && parts[1].length <= 2) {
                            s = parts[0] + '.' + parts[1];
                        } else {
                            s = s.replace(/,/g, '');
                        }
                    }
                    const num = parseFloat(s);
                    if (!Number.isFinite(num)) return null;
                    return neg ? -Math.abs(num) : num;
                };

                let colId = '';
                let colIdx = -1;
                const gbox = document.querySelector(gboxSel);
                if (gbox) {
                    const ths = Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead th'));
                    // Prioridad 1: coincidencia explícita "marco disponible" / "marco disp"
                    for (let i = 0; i < ths.length; i++) {
                        const txt = normText(ths[i].textContent || '');
                        const idLow = String(ths[i].id || '').toLowerCase();
                        if (
                            (txt.includes('marco') && (txt.includes('disponible') || txt.includes('disp'))) ||
                            idLow.includes('marcodisp') ||
                            idLow.includes('marco_disp') ||
                            idLow.includes('saldomarco')
                        ) {
                            colId = String(ths[i].id || '');
                            colIdx = i;
                            break;
                        }
                    }
                    // Prioridad 2: cualquier columna "disponible"
                    if (colIdx < 0) {
                        for (let i = 0; i < ths.length; i++) {
                            const txt = normText(ths[i].textContent || '');
                            const idLow = String(ths[i].id || '').toLowerCase();
                            if (txt.includes('disponible') || idLow.includes('disponible') || idLow.includes('saldodisp')) {
                                colId = String(ths[i].id || '');
                                colIdx = i;
                                break;
                            }
                        }
                    }
                }

                const tds = Array.from(tr.querySelectorAll('td'));
                let cell = null;
                if (colId) {
                    cell = tds.find((td) => String(td.getAttribute('aria-describedby') || '') === colId) || null;
                }
                if (!cell) {
                    cell = tds.find((td) => {
                        const desc = String(td.getAttribute('aria-describedby') || '').toLowerCase();
                        return (
                            desc.includes('marcodisp') ||
                            desc.includes('marco_disp') ||
                            desc.includes('disponible') ||
                            desc.includes('saldomarco') ||
                            desc.includes('saldodisp')
                        );
                    }) || null;
                }
                if (!cell && colIdx >= 0 && colIdx < tds.length) {
                    cell = tds[colIdx];
                }
                if (!cell) return null;
                const val = parseSiafNumber(cell.textContent || '');
                return val;
            }""",
            gbox_sel,
        )
        if res is None:
            return None
        return float(res)
    except Exception:
        return None


def _inspeccionar_dialogo_alerta_etapa2(page: Page) -> Optional[Dict[str, str]]:
    """
    Verifica si existe un diálogo modal jQuery UI visible (div.ui-dialog:visible)
    distinto del modal principal de Nota de Modificación Presupuestal.
    """
    try:
        alerta = page.evaluate(
            """() => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const dlgs = Array.from(document.querySelectorAll('div.ui-dialog')).filter(isVisible);
                for (let i = dlgs.length - 1; i >= 0; i--) {
                    const dlg = dlgs[i];
                    if (
                        dlg.querySelector(
                            '#gridGasto, #btnGuardarNotaModificatoria, #txtJustificacion, #gridGastoClasificador'
                        )
                    ) {
                        continue;
                    }
                    const titleEl = dlg.querySelector('.ui-dialog-title');
                    const contentEl = dlg.querySelector('.ui-dialog-content');
                    const title = String(titleEl ? (titleEl.innerText || titleEl.textContent || '') : '')
                        .replace(/\\s+/g, ' ')
                        .trim();
                    const body = String(
                        contentEl ? (contentEl.innerText || contentEl.textContent || '') : (dlg.innerText || '')
                    )
                        .replace(/\\s+/g, ' ')
                        .trim();
                    if (title || body) {
                        return { title: title || 'Alerta SIAF', body: body || title };
                    }
                }
                return null;
            }"""
        )
        return alerta if isinstance(alerta, dict) else None
    except Exception:
        return None


def _es_alerta_marco_disponible(alerta: Optional[Dict[str, str]]) -> bool:
    """Devuelve True si el diálogo SIAF corresponde a exceso sobre Marco Disponible."""
    if not alerta:
        return False
    raw = f"{alerta.get('title', '')} {alerta.get('body', '')}"
    norm = (
        raw.lower()
        .replace("á", "a")
        .replace("é", "e")
        .replace("í", "i")
        .replace("ó", "o")
        .replace("ú", "u")
    )
    return "marco disponible" in norm and (
        "menor o igual" in norm or "anulacion" in norm or "monto" in norm
    )


def _es_alerta_error_etapa2(alerta: Optional[Dict[str, str]]) -> bool:
    """Devuelve True si el diálogo SIAF es de error o validación (y no una confirmación normal)."""
    if not alerta:
        return False
    title_norm = (
        str(alerta.get("title") or "")
        .lower()
        .replace("á", "a")
        .replace("é", "e")
        .replace("í", "i")
        .replace("ó", "o")
        .replace("ú", "u")
    )
    body_norm = (
        str(alerta.get("body") or "")
        .lower()
        .replace("á", "a")
        .replace("é", "e")
        .replace("í", "i")
        .replace("ó", "o")
        .replace("ú", "u")
    )
    if re.search(r"(error|alerta|advertencia|validac)", title_norm):
        return True
    if re.search(
        r"(debe ser|no puede|excede|insuficiente|invalido|supera|negativo|obligatorio|error|desbalance|no coinciden|diferencia|marco disponible)",
        body_norm,
    ):
        return True
    return False


def _cerrar_alerta_aceptar_etapa2(page: Page, selectores: Dict[str, Any]) -> None:
    """Cierra el diálogo de alerta visible en Etapa 2 haciendo clic en Aceptar."""
    sel_aceptar = selectores.get("dialogos_jquery", {}).get(
        "boton_aceptar_visible", "div.ui-dialog:visible button:has-text('Aceptar')"
    )
    try:
        btn = page.locator(sel_aceptar).last
        if btn.count() > 0 and btn.is_visible():
            btn.click(timeout=5000)
            page.wait_for_timeout(250)
            return
    except Exception:
        pass
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=4000, obligatorio=False, selectores=selectores)
    page.wait_for_timeout(250)


def _fallar_por_error_siaf_etapa2(
    page: Page,
    req_code: str,
    contexto: str,
    alerta: Dict[str, str],
) -> None:
    """Captura pantalla y falla de inmediato con el texto exacto del diálogo de error SIAF."""
    titulo = str(alerta.get("title") or "Error SIAF").strip()
    cuerpo = str(alerta.get("body") or "").strip()
    detalle_msg = f"{titulo}: {cuerpo}" if cuerpo and cuerpo.lower() != titulo.lower() else (cuerpo or titulo)
    shot = WORK_DIRS["logs"] / f"error_etapa2_{sanitize_filename(req_code)}_{timestamp_slug()}.png"
    try:
        page.screenshot(path=str(shot), full_page=True)
        print(f"  [LOG][Etapa 2] Captura de error SIAF guardada en: {shot}")
    except Exception:
        pass
    print(f"  [ERROR][{contexto}] Diálogo SIAF detectado: {detalle_msg}")
    raise RuntimeError(f"[{contexto}] SIAF devolvió error — {detalle_msg}")


def _extraer_codigo_clasificador_celda(texto_celda: str) -> str:
    """
    Extrae el código numérico inicial de la celda Clasificador en #gridGasto y lo normaliza
    con normalizar_clasificador(), evitando colisiones con números presentes en la descripción.
    """
    raw = str(texto_celda or "").strip()
    if not raw:
        return ""
    m = re.match(r"^\s*[^0-9]*([0-9][0-9.\s]*[0-9]|[0-9]+)", raw)
    if m:
        return normalizar_clasificador(m.group(1))
    return normalizar_clasificador(raw)


def _buscar_fila_grid_gasto(
    page: Page,
    grid_selector: str,
    sec_func: str,
    clasificador_cod: str,
) -> Optional[Locator]:
    """
    Ubica una fila exacta en #gridGasto comparando las columnas 'SecFun' (normalizada a
    4 dígitos) y 'Clasificador' (normalizada con normalizar_clasificador) según los
    encabezados de #gbox_gridGasto, priorizando siempre td[aria-describedby === th.id]
    y columnas visibles. Si la búsqueda por columnas exactas devuelve None, recurre
    automáticamente a buscar_fila_jqgrid y, si tampoco encuentra la fila, imprime
    diagnóstico detallado de encabezados y filas leídas de #gridGasto.
    """
    grid_id = grid_selector[1:] if grid_selector.startswith("#") else grid_selector
    gbox_sel = f"#gbox_{grid_id}"
    sf4 = str(sec_func or "").strip().zfill(4)
    clasif_norm = normalizar_clasificador(clasificador_cod)

    col_info: Dict[str, Any] = {}
    try:
        col_info = page.evaluate(
            """(gboxSel) => {
                const norm = (s) =>
                    String(s || '')
                        .normalize('NFD')
                        .replace(/[\\u0300-\\u036f]/g, '')
                        .replace(/[^a-z0-9]+/gi, '')
                        .toLowerCase();

                const normKeepUnderscore = (s) =>
                    String(s || '')
                        .normalize('NFD')
                        .replace(/[\\u0300-\\u036f]/g, '')
                        .replace(/[^a-z0-9_]+/gi, '')
                        .toLowerCase();

                const isVisibleTh = (el) => {
                    if (!el) return false;
                    if (el.style && el.style.display === 'none') return false;
                    try {
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden') return false;
                    } catch (e) {}
                    return true;
                };

                const gbox = document.querySelector(gboxSel);
                if (!gbox) return { found: false, thsCount: 0, headers: [] };

                // En jqGrid, usar tr.ui-jqgrid-labels th (fila real de columnas) para evitar
                // desfases por filas de encabezados agrupados (colspan).
                let ths = Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead tr.ui-jqgrid-labels th'));
                if (!ths.length) {
                    ths = Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead th'));
                }
                if (!ths.length) return { found: false, thsCount: 0, headers: [] };

                const headers = ths.map((th, idx) => ({
                    idx,
                    id: String(th.id || ''),
                    text: String(th.textContent || '').replace(/\\s+/g, ' ').trim(),
                    visible: isVisibleTh(th),
                }));

                const isSecFunHeader = (h) => {
                    const idNorm = norm(h.id);
                    const idUnder = normKeepUnderscore(h.id);
                    const txtNorm = norm(h.text);
                    const isCadena = txtNorm.includes('cadena') || idNorm.includes('cadena');
                    const isRowNum =
                        idNorm === 'rn' ||
                        idUnder.endsWith('_rn') ||
                        idNorm.endsWith('rownum') ||
                        (txtNorm === '' && idNorm.endsWith('rn'));
                    if (isCadena || isRowNum) return false;

                    const matchTxt =
                        txtNorm === 'secfun' ||
                        txtNorm === 'secfunc' ||
                        txtNorm === 'secuenciafuncional' ||
                        txtNorm.startsWith('secfun');
                    const matchId =
                        idNorm.includes('secfun') ||
                        idNorm.includes('secfunc') ||
                        idUnder.includes('sec_fun') ||
                        idUnder.includes('sec_func');
                    return matchTxt || matchId;
                };

                const isClasifHeader = (h) => {
                    const idNorm = norm(h.id);
                    const txtNorm = norm(h.text);
                    const matchTxt =
                        txtNorm === 'clasificador' ||
                        txtNorm === 'clasif' ||
                        txtNorm.includes('clasificador') ||
                        txtNorm.includes('especifica');
                    const matchId =
                        idNorm.includes('clasificador') ||
                        idNorm.includes('clasif') ||
                        idNorm.includes('especifica');
                    return matchTxt || matchId;
                };

                // Priorizar columnas visibles y coincidencia exacta de texto sobre columnas ocultas/IDs internos
                const pickBest = (predicate, preferExactTexts) => {
                    const candidates = headers.filter(predicate);
                    if (!candidates.length) return null;
                    const scored = candidates.map((h) => {
                        const t = norm(h.text);
                        const idN = norm(h.id);
                        let score = 0;
                        if (h.visible) score += 100;
                        if (h.id) score += 30;
                        if (preferExactTexts.includes(t)) score += 50;
                        else if (t) score += 20;
                        if (idN.includes('idclasif') || idN.includes('tipoclasif')) score -= 40;
                        return { h, score };
                    });
                    scored.sort((a, b) => b.score - a.score);
                    return scored[0].h;
                };

                const secBest = pickBest(isSecFunHeader, ['secfun', 'secfunc', 'secuenciafuncional']);
                const clasifBest = pickBest(isClasifHeader, ['clasificador', 'clasif', 'especifica']);

                return {
                    found: Boolean(secBest && clasifBest),
                    secId: secBest ? secBest.id : '',
                    secIdx: secBest ? secBest.idx : -1,
                    clasifId: clasifBest ? clasifBest.id : '',
                    clasifIdx: clasifBest ? clasifBest.idx : -1,
                    thsCount: ths.length,
                    headers,
                };
            }""",
            gbox_sel,
        ) or {}
    except Exception:
        col_info = {}

    sec_id = str(col_info.get("secId") or "")
    sec_idx = int(col_info.get("secIdx", -1))
    clasif_id = str(col_info.get("clasifId") or "")
    clasif_idx = int(col_info.get("clasifIdx", -1))
    ths_count = int(col_info.get("thsCount", 0))

    rows = obtener_filas_jqgrid(page, grid_selector)
    total = rows.count()
    filas_diagnostico: List[str] = []

    if col_info.get("found"):
        for idx in range(total):
            row = rows.nth(idx)
            try:
                celdas = row.evaluate(
                    """(tr, params) => {
                        const norm = (s) =>
                            String(s || '')
                                .normalize('NFD')
                                .replace(/[\\u0300-\\u036f]/g, '')
                                .replace(/[^a-z0-9]+/gi, '')
                                .toLowerCase();
                        const normUnder = (s) =>
                            String(s || '')
                                .normalize('NFD')
                                .replace(/[\\u0300-\\u036f]/g, '')
                                .replace(/[^a-z0-9_]+/gi, '')
                                .toLowerCase();
                        const isVisibleTd = (td) => {
                            if (!td) return false;
                            if (td.style && td.style.display === 'none') return false;
                            try {
                                const st = window.getComputedStyle(td);
                                if (st.display === 'none' || st.visibility === 'hidden') return false;
                            } catch (e) {}
                            return true;
                        };

                        const tds = Array.from(tr.querySelectorAll('td'));
                        const sameCount = params.thsCount > 0 && tds.length === params.thsCount;

                        const pick = (colId, colIdx, kind) => {
                            let td = null;
                            // 1. Prioridad absoluta: aria-describedby === th.id
                            if (colId) {
                                td = tds.find((c) => String(c.getAttribute('aria-describedby') || '') === colId) || null;
                            }
                            // 2. Respaldo por aria-describedby semántico en <td> (priorizando visibles)
                            if (!td) {
                                const matchTd = (c) => {
                                    const desc = String(c.getAttribute('aria-describedby') || '');
                                    const dNorm = norm(desc);
                                    const dUnder = normUnder(desc);
                                    if (kind === 'sec') {
                                        if (dNorm.includes('cadena') || dUnder.endsWith('_rn') || dNorm === 'rn') return false;
                                        return (
                                            dNorm.includes('secfun') ||
                                            dNorm.includes('secfunc') ||
                                            dUnder.includes('sec_fun') ||
                                            dUnder.includes('sec_func')
                                        );
                                    }
                                    return (
                                        dNorm.includes('clasificador') ||
                                        dNorm.includes('clasif') ||
                                        dNorm.includes('especifica')
                                    );
                                };
                                td =
                                    tds.find((c) => isVisibleTd(c) && matchTd(c)) ||
                                    tds.find(matchTd) ||
                                    null;
                            }
                            // 3. Índice posicional SOLO si el total de <td> coincide con el total de <th>
                            if (!td && sameCount && colIdx >= 0 && colIdx < tds.length) {
                                td = tds[colIdx];
                            }
                            return td ? String(td.textContent || '').trim() : '';
                        };

                        return {
                            sec: pick(params.secId, params.secIdx, 'sec'),
                            clasif: pick(params.clasifId, params.clasifIdx, 'clasif'),
                            tdCount: tds.length,
                        };
                    }""",
                    {
                        "secId": sec_id,
                        "secIdx": sec_idx,
                        "clasifId": clasif_id,
                        "clasifIdx": clasif_idx,
                        "thsCount": ths_count,
                    },
                )
            except Exception:
                continue

            if not isinstance(celdas, dict):
                continue

            sec_raw = str(celdas.get("sec") or "").strip()
            clasif_raw = str(celdas.get("clasif") or "").strip()
            filas_diagnostico.append(f"fila[{idx}] SecFun='{sec_raw}' | Clasif='{clasif_raw}'")

            sec_digits = re.sub(r"[^0-9]", "", sec_raw)
            if not sec_digits or sec_digits.zfill(4) != sf4:
                continue

            clasif_cell_norm = _extraer_codigo_clasificador_celda(clasif_raw)
            clasif_full_norm = normalizar_clasificador(clasif_raw)
            if clasif_cell_norm != clasif_norm and clasif_full_norm != clasif_norm:
                continue

            return row

    # Fallback automático seguro a buscar_fila_jqgrid ante cualquier fallo de búsqueda por columnas
    print(
        f"  [WARN][Etapa 2] Búsqueda por columnas exactas en {gbox_sel} devolvió None "
        f"para Meta {sf4} / {clasificador_cod} (secId='{sec_id}', clasifId='{clasif_id}'). "
        f"Ejecutando respaldo buscar_fila_jqgrid..."
    )
    fila_fallback = buscar_fila_jqgrid(
        page,
        grid_selector,
        clasificador_cod=clasificador_cod,
        sec_func=sf4,
    )
    if fila_fallback is not None:
        return fila_fallback

    # Diagnóstico inmediato si tampoco el respaldo ubicó la fila
    headers_diag = col_info.get("headers") if isinstance(col_info, dict) else []
    print(f"  [DIAG][Etapa 2] No se encontró Meta {sf4} / {clasificador_cod} en {grid_selector}.")
    print(f"  [DIAG][Etapa 2] Encabezados detectados ({len(headers_diag or [])}) en {gbox_sel}:")
    for h in headers_diag or []:
        vis = "visible" if h.get("visible") else "oculto"
        print(f"    - th[{h.get('idx')}] id='{h.get('id')}' text='{h.get('text')}' ({vis})")
    if not filas_diagnostico:
        for idx in range(total):
            try:
                txt = rows.nth(idx).inner_text(timeout=1000).replace("\n", " | ").strip()
            except Exception:
                txt = "<no legible>"
            filas_diagnostico.append(f"fila[{idx}] {txt}")
    print(f"  [DIAG][Etapa 2] Filas leídas ({len(filas_diagnostico)}) en {grid_selector}:")
    for line in filas_diagnostico:
        print(f"    - {line}")

    return None


def _digitar_entero_grid_gasto(
    page: Page,
    fila_loc: Locator,
    input_selector: str,
    monto_entero: int,
    etiqueta: str,
) -> None:
    """
    Digita un entero puro en una celda de #gridGasto emulando escritura humana exacta
    (un único disparo nativo de change/blur al salir con Tab):
      scroll_into_view -> click -> Control+A -> Backspace (y Delete si queda texto)
      -> press_sequentially(monto_str, delay=35) -> verifica solo dígitos == monto_str
      -> único Tab -> espera jQuery AJAX (jQuery.active === 0).
    """
    monto_str = _monto_entero_puro(monto_entero)
    inp = fila_loc.locator(input_selector).first
    inp.scroll_into_view_if_needed(timeout=3000)

    valor_antes_tab = ""
    verificado = False

    for intento in range(2):
        inp.click(timeout=5000)
        inp.press("Control+A")
        inp.press("Backspace")
        restante = str(inp.input_value(timeout=3000) or "").strip()
        if restante:
            inp.press("Control+A")
            inp.press("Delete")

        inp.press_sequentially(monto_str, delay=35)
        valor_antes_tab = str(inp.input_value(timeout=3000) or "").strip()
        digitos_leidos = re.sub(r"[^0-9]", "", valor_antes_tab)
        if digitos_leidos == monto_str:
            verificado = True
            break

        print(
            f"  [WARN][{etiqueta}] Intento {intento + 1}: monto digitado='{monto_str}', "
            f"valor leído antes de Tab='{valor_antes_tab}' (dígitos='{digitos_leidos}'). Reintentando..."
        )

    if not verificado:
        raise RuntimeError(
            f"[{etiqueta}] No se pudo digitar el entero '{monto_str}' en '{input_selector}' "
            f"(valor leído: '{valor_antes_tab}')."
        )

    print(
        f"  [INFO][{etiqueta}] Antes de Tab -> digitado='{monto_str}' | input='{valor_antes_tab}'"
    )

    inp.press("Tab")
    page.wait_for_timeout(250)
    try:
        page.wait_for_function(
            "() => !window.jQuery || window.jQuery.active === 0",
            timeout=2500,
        )
    except Exception:
        pass
    page.wait_for_timeout(120)

    try:
        valor_despues_tab = str(inp.input_value(timeout=2000) or "").strip()
    except Exception:
        valor_despues_tab = "<no disponible>"
    print(
        f"  [INFO][{etiqueta}] Después de Tab -> digitado='{monto_str}' | input='{valor_despues_tab}'"
    )


def confirmar_continuar_ajuste_cli(resumen_ajuste: Dict[str, Any]) -> bool:
    """
    Respaldo en consola (sin GUI): imprime el desglose completo por partida del ajuste
    de saldo SIAF y consulta al operador si desea continuar con Verificación, Aprobación y PCA.
    """
    nro_nota = resumen_ajuste.get("nro_nota_siaf") or "S/N"
    req_code = resumen_ajuste.get("numero_requerimiento") or "S/N"
    rubro_cod = resumen_ajuste.get("rubro_cod") or ""
    motivo = resumen_ajuste.get("motivo") or ""
    m_plan = int(round(float(resumen_ajuste.get("monto_planificado") or 0)))
    m_grab = int(round(float(resumen_ajuste.get("monto_grabado") or 0)))
    m_dif = int(round(float(resumen_ajuste.get("diferencia_total") or (m_plan - m_grab))))
    anuls = resumen_ajuste.get("anulaciones_ajustadas") or []
    creds = resumen_ajuste.get("creditos_ajustados") or []

    print("\n" + "=" * 78)
    print(f"  PAUSA PREVIA A VERIFICACIÓN — NOTA SIAF N.° {nro_nota} (ESTADO: PENDIENTE)")
    print("=" * 78)
    print(f"  Requerimiento : {req_code} | Rubro: {rubro_cod}")
    print(f"  Motivo        : {motivo}")
    print("-" * 78)
    print(
        f"  RESUMEN       : Planificado = S/ {m_plan:,} | "
        f"Grabado = S/ {m_grab:,} | Diferencia faltante = S/ {m_dif:,}"
    )

    print("\n  [DIFERENCIA HALLADA EN ANULACIÓN]")
    print("  Meta | Clasificador | Planificado | Disponible SIAF | Aplicado | Diferencia")
    print("  " + "-" * 74)
    for item in anuls:
        alerta_txt = " [Alerta SIAF]" if item.get("disparo_alerta_siaf") else ""
        print(
            f"  {item.get('sec_func', '')} | {item.get('clasificador_cod', '')} | "
            f"S/ {int(item.get('planificado', 0)):,} | "
            f"S/ {float(item.get('disponible_siaf', 0)):,.2f} | "
            f"S/ {int(item.get('aplicado', 0)):,} | "
            f"S/ {int(item.get('diferencia', 0)):,}{alerta_txt}"
        )

    print("\n  [AJUSTE APLICADO EN CRÉDITO]")
    print("  Meta | Clasificador | Planificado | Grabado | Reducción")
    print("  " + "-" * 74)
    for item in creds:
        print(
            f"  {item.get('sec_func', '')} | {item.get('clasificador_cod', '')} | "
            f"S/ {int(item.get('planificado', 0)):,} | "
            f"S/ {int(item.get('aplicado', 0)):,} | "
            f"S/ {int(item.get('reduccion', 0)):,}"
        )
    print("=" * 78)

    resp = input(
        "  ¿Desea continuar (Verificar, Aprobar y Priorización PCA)? [s/N]: "
    ).strip().lower()
    return resp in ("s", "si", "sí", "y", "yes")


def ejecutar_etapa2_nota_modificacion(
    page: Page,
    nota: Dict[str, Any],
    selectores: Dict[str, Any],
    dry_run: bool = False,
    confirmar_continuar_ajuste: Optional[Callable[[Dict[str, Any]], bool]] = None,
    on_resumen_ajuste: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Etapa 2: Nota de Modificación Presupuestal (notaModificacionUE) + Verificación.
      - Digitación entera estricta en #gridGasto (limpiando el '0' inicial).
      - Anulaciones primero verificando Marco Disponible real en SIAF y ajustando al tope entero
        cuando el saldo sea menor (o ante alerta de saldo insuficiente).
      - Créditos después recalculando el faltante en orden inverso (últimas partidas primero).
      - Si hubo ajuste de saldo, graba en PENDIENTE, captura nro_nota_siaf y solicita
        confirmación al operador ANTES de ejecutar el check de Verificación.
    Retorna (nro_nota_siaf, detalle_etapa2).
    """
    cfg = selectores["etapa2_nota_modificacion"]
    anio = str(nota.get("anio") or datetime.datetime.now().year)
    entidad = str(nota.get("entidad") or selectores.get("entidad_default") or "301281").strip()
    mes = str(nota.get("mes") or datetime.datetime.now().strftime("%m")).zfill(2)
    fecha = str(nota.get("fecha") or datetime.datetime.now().strftime("%d/%m/%Y")).strip()
    tipo_mod = str(nota.get("tipo_modificacion") or "003").strip()
    rubro_cod = str(nota.get("rubro_cod") or "").strip()
    justificacion = str(nota.get("justificacion") or "").strip().upper()
    req_code = str(nota.get("numero_requerimiento") or nota.get("requerimiento_id") or "S/N").strip()
    detalle = nota.get("detalle_gasto") or []

    print(
        f"  [Etapa 2] Abriendo notaModificacionUE | Tipo {tipo_mod} | Mes {mes} | "
        f"Rubro {rubro_cod} ({len(detalle)} partidas)..."
    )

    navegar_por_menu_siaf(
        page, "Nota de Modificación Presupuestal", cfg.get("url_directa", ""), selectores=selectores
    )
    seleccionar_combo_siaf(page, cfg["anio"], anio, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["entidad"], entidad, obligatorio=False)

    btn_nuevo = asegurar_btn_nuevo_habilitado(
        page, cfg, selectores, anio=anio, entidad=entidad, nombre_etapa="Etapa 2"
    )
    btn_nuevo.click(timeout=10000)
    esperar_ajax_y_grid(page, timeout_ms=10000)

    # Completar cabecera del modal
    seleccionar_combo_siaf(page, cfg["modal_tipo"], tipo_mod, obligatorio=True)
    seleccionar_combo_siaf(page, cfg["modal_rubro"], rubro_cod, obligatorio=True)
    seleccionar_combo_siaf(page, cfg["modal_mes"], mes, obligatorio=True)

    llenar_fecha_datepicker(page, cfg["modal_fecha"], fecha)

    just_loc = page.locator(cfg["modal_justificacion"]).first
    just_loc.wait_for(state="visible", timeout=6000)
    just_loc.fill(justificacion)

    fallbacks_ejecutados: List[str] = []
    # Agregar partidas desde submodal
    for linea in detalle:
        sf = str(linea.get("sec_func") or "").strip().zfill(4)
        clasif = str(linea.get("clasificador_cod") or "").strip()
        used_fb = _agregar_partida_en_submodal_etapa2(page, linea, nota, selectores, dry_run=dry_run)
        if used_fb:
            fallbacks_ejecutados.append(f"{sf}:{clasif}")

    # =========================================================================
    # FASE 1 EN #gridGasto: PROCESAR PRIMERO TODAS LAS ANULACIONES (anulacion > 0)
    # =========================================================================
    hubo_ajuste_saldo = False
    anulaciones_ajustadas: List[Dict[str, Any]] = []
    anulaciones_reales_por_idx: Dict[int, int] = {}
    total_anulado_planeado = 0
    total_anulado_real = 0

    for idx_l, linea in enumerate(detalle):
        anulacion_plan = int(round(float(linea.get("anulacion") or 0)))
        if anulacion_plan <= 0:
            continue
        total_anulado_planeado += anulacion_plan
        sf = str(linea.get("sec_func") or "").strip().zfill(4)
        clasif = str(linea.get("clasificador_cod") or "").strip()

        fila_gasto = _buscar_fila_grid_gasto(
            page,
            cfg["grid_gasto"],
            sf,
            clasif,
        )
        if fila_gasto is None:
            if dry_run and f"{sf}:{clasif}" in fallbacks_ejecutados:
                anulaciones_reales_por_idx[idx_l] = anulacion_plan
                total_anulado_real += anulacion_plan
                continue
            raise RuntimeError(
                f"[Etapa 2] No se ubicó la fila de anulación Meta {sf} / {clasif} en {cfg['grid_gasto']}."
            )

        marco_disp = _leer_marco_disponible_fila_grid_gasto(page, cfg["grid_gasto"], fila_gasto)
        max_disp = max(0, int(math.floor(marco_disp))) if marco_disp is not None else None
        disparo_alerta = False
        aplicado = anulacion_plan

        if max_disp is not None and anulacion_plan > max_disp:
            hubo_ajuste_saldo = True
            aplicado = max_disp
            print(
                f"  [AJUSTE SALDO][Etapa 2] Meta {sf} / {clasif}: "
                f"Planificado={anulacion_plan} > Marco Disponible SIAF={marco_disp:.2f} "
                f"(tope entero={max_disp}). Digitando {aplicado}."
            )
            _digitar_entero_grid_gasto(
                page,
                fila_gasto,
                cfg["input_anulacion"],
                aplicado,
                etiqueta=f"Etapa 2 Anulación ajustada {sf}/{clasif}",
            )
            alerta = _inspeccionar_dialogo_alerta_etapa2(page)
            if alerta:
                if _es_alerta_marco_disponible(alerta):
                    disparo_alerta = True
                    _cerrar_alerta_aceptar_etapa2(page, selectores)
                    marco_disp_re = _leer_marco_disponible_fila_grid_gasto(page, cfg["grid_gasto"], fila_gasto)
                    if marco_disp_re is not None:
                        marco_disp = marco_disp_re
                        aplicado = max(0, int(math.floor(marco_disp_re)))
                    _digitar_entero_grid_gasto(
                        page,
                        fila_gasto,
                        cfg["input_anulacion"],
                        aplicado,
                        etiqueta=f"Etapa 2 Reintento Anulación {sf}/{clasif}",
                    )
                    alerta2 = _inspeccionar_dialogo_alerta_etapa2(page)
                    if alerta2:
                        _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Anulación", alerta2)
                else:
                    _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Anulación", alerta)

            anulaciones_ajustadas.append(
                {
                    "sec_func": sf,
                    "clasificador_cod": clasif,
                    "planificado": anulacion_plan,
                    "disponible_siaf": round(float(marco_disp or 0.0), 2),
                    "aplicado": aplicado,
                    "diferencia": anulacion_plan - aplicado,
                    "disparo_alerta_siaf": disparo_alerta,
                }
            )
        else:
            _digitar_entero_grid_gasto(
                page,
                fila_gasto,
                cfg["input_anulacion"],
                anulacion_plan,
                etiqueta=f"Etapa 2 Anulación {sf}/{clasif}",
            )
            alerta = _inspeccionar_dialogo_alerta_etapa2(page)
            if alerta:
                if _es_alerta_marco_disponible(alerta):
                    disparo_alerta = True
                    hubo_ajuste_saldo = True
                    print(
                        f"  [ALERTA SIAF][Etapa 2] {alerta.get('body', '')} "
                        f"en Meta {sf} / {clasif}. Cerrando diálogo y ajustando a Marco Disponible..."
                    )
                    _cerrar_alerta_aceptar_etapa2(page, selectores)
                    marco_disp_re = _leer_marco_disponible_fila_grid_gasto(page, cfg["grid_gasto"], fila_gasto)
                    if marco_disp_re is not None:
                        marco_disp = marco_disp_re
                    disp_num = float(marco_disp) if marco_disp is not None else 0.0
                    aplicado = max(0, int(math.floor(disp_num)))
                    _digitar_entero_grid_gasto(
                        page,
                        fila_gasto,
                        cfg["input_anulacion"],
                        aplicado,
                        etiqueta=f"Etapa 2 Anulación post-alerta {sf}/{clasif}",
                    )
                    alerta2 = _inspeccionar_dialogo_alerta_etapa2(page)
                    if alerta2:
                        _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Anulación post-alerta", alerta2)
                    anulaciones_ajustadas.append(
                        {
                            "sec_func": sf,
                            "clasificador_cod": clasif,
                            "planificado": anulacion_plan,
                            "disponible_siaf": round(disp_num, 2),
                            "aplicado": aplicado,
                            "diferencia": anulacion_plan - aplicado,
                            "disparo_alerta_siaf": True,
                        }
                    )
                else:
                    _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Anulación", alerta)

        anulaciones_reales_por_idx[idx_l] = aplicado
        total_anulado_real += aplicado

    if total_anulado_planeado > 0 and total_anulado_real <= 0:
        raise RuntimeError(
            f"[Etapa 2] Sin saldo disponible en SIAF para anular en {req_code} (Rubro {rubro_cod}): "
            f"total_anulado_real=0 de S/ {total_anulado_planeado} planificados."
        )

    # =========================================================================
    # FASE 2 EN #gridGasto: RECALCULAR CRÉDITOS (DESDE ÚLTIMAS PARTIDAS) Y DIGITAR
    # =========================================================================
    creditos_indices = [
        idx_l
        for idx_l, linea in enumerate(detalle)
        if int(round(float(linea.get("credito") or 0))) > 0
    ]
    total_credito_planeado = sum(
        int(round(float(detalle[i].get("credito") or 0))) for i in creditos_indices
    )
    creditos_reales_por_idx: Dict[int, int] = {
        i: int(round(float(detalle[i].get("credito") or 0))) for i in creditos_indices
    }
    creditos_ajustados: List[Dict[str, Any]] = []

    faltante = total_credito_planeado - total_anulado_real
    if faltante > 0:
        restante = faltante
        for idx_c in reversed(creditos_indices):
            if restante <= 0:
                break
            plan_c = creditos_reales_por_idx[idx_c]
            reduccion = min(plan_c, restante)
            aplicado_c = plan_c - reduccion
            creditos_reales_por_idx[idx_c] = aplicado_c
            restante -= reduccion

            sf_c = str(detalle[idx_c].get("sec_func") or "").strip().zfill(4)
            clasif_c = str(detalle[idx_c].get("clasificador_cod") or "").strip()
            creditos_ajustados.append(
                {
                    "sec_func": sf_c,
                    "clasificador_cod": clasif_c,
                    "planificado": plan_c,
                    "aplicado": aplicado_c,
                    "reduccion": reduccion,
                }
            )
            print(
                f"  [AJUSTE CRÉDITO][Etapa 2] Meta {sf_c} / {clasif_c}: "
                f"Planificado={plan_c} -> Grabado={aplicado_c} (Reducción={reduccion})."
            )

    for idx_c in creditos_indices:
        linea = detalle[idx_c]
        sf = str(linea.get("sec_func") or "").strip().zfill(4)
        clasif = str(linea.get("clasificador_cod") or "").strip()
        monto_c = creditos_reales_por_idx[idx_c]

        fila_gasto = _buscar_fila_grid_gasto(
            page,
            cfg["grid_gasto"],
            sf,
            clasif,
        )
        if fila_gasto is None:
            if dry_run and f"{sf}:{clasif}" in fallbacks_ejecutados:
                continue
            raise RuntimeError(
                f"[Etapa 2] No se ubicó la fila de crédito Meta {sf} / {clasif} en {cfg['grid_gasto']}."
            )

        _digitar_entero_grid_gasto(
            page,
            fila_gasto,
            cfg["input_credito"],
            monto_c,
            etiqueta=f"Etapa 2 Crédito {sf}/{clasif}",
        )
        alerta_c = _inspeccionar_dialogo_alerta_etapa2(page)
        if alerta_c:
            _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Crédito", alerta_c)

    # Verificar cuadre exacto: sum(anulaciones_reales) == sum(creditos_reales) == total_anulado_real
    suma_anulaciones_reales = sum(anulaciones_reales_por_idx.values())
    suma_creditos_reales = sum(creditos_reales_por_idx.values())
    if suma_anulaciones_reales != suma_creditos_reales or suma_anulaciones_reales != total_anulado_real:
        raise RuntimeError(
            f"[Etapa 2] Descuadre en #gridGasto: Anulaciones={suma_anulaciones_reales}, "
            f"Créditos={suma_creditos_reales}, Total Anulado Real={total_anulado_real}."
        )

    partidas_llenadas: List[Dict[str, Any]] = []
    detalle_gasto_ajustado: List[Dict[str, Any]] = []
    for idx_l, linea in enumerate(detalle):
        sf = str(linea.get("sec_func") or "").strip().zfill(4)
        clasif = str(linea.get("clasificador_cod") or "").strip()
        a_real = anulaciones_reales_por_idx.get(idx_l, 0)
        c_real = creditos_reales_por_idx.get(idx_l, 0)
        partidas_llenadas.append(
            {
                "sec_func": sf,
                "clasificador_cod": clasif,
                "anulacion": a_real,
                "credito": c_real,
            }
        )
        if a_real > 0 or c_real > 0:
            nueva_linea = dict(linea)
            nueva_linea["anulacion"] = a_real
            nueva_linea["credito"] = c_real
            detalle_gasto_ajustado.append(nueva_linea)

    if dry_run:
        print("\n  [DRY-RUN][Etapa 2] Formulario y grilla #gridGasto validados correctamente:")
        print(f"    Cabecera: Año={anio} | Entidad={entidad} | Tipo={tipo_mod} | Rubro={rubro_cod} | Mes={mes} | Fecha={fecha}")
        print(f"    Justificación: {justificacion}")
        print(
            f"    Totales: Planificado={total_anulado_planeado} | Real={total_anulado_real} "
            f"| Ajuste saldo={'SI' if hubo_ajuste_saldo else 'NO'}"
        )
        for p_item in partidas_llenadas:
            print(
                f"    - Meta {p_item['sec_func']} | {p_item['clasificador_cod']} | "
                f"Anulación: {p_item['anulacion']} | Crédito: {p_item['credito']}"
            )
        print("  [DRY-RUN][Etapa 2] Detenido justo antes de #btnGuardarNotaModificatoria (Grabar) y Verificación.\n")
        return "", {
            "dry_run": True,
            "hubo_ajuste_saldo": hubo_ajuste_saldo,
            "anulaciones_ajustadas": anulaciones_ajustadas,
            "creditos_ajustados": creditos_ajustados,
            "partidas_llenadas": partidas_llenadas,
            "fallbacks_etapa1": fallbacks_ejecutados,
        }

    # Modo normal: Grabar nota en estado PENDIENTE y confirmar diálogos visibles
    alerta_pre = _inspeccionar_dialogo_alerta_etapa2(page)
    if alerta_pre and _es_alerta_error_etapa2(alerta_pre):
        _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Pre-Grabado", alerta_pre)

    page.locator(cfg["btn_grabar_nota"]).first.click(timeout=10000)
    page.wait_for_timeout(350)
    alerta_post_save = _inspeccionar_dialogo_alerta_etapa2(page)
    if alerta_post_save and _es_alerta_error_etapa2(alerta_post_save):
        _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Al Grabar", alerta_post_save)

    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=45000, obligatorio=True, selectores=selectores)
    page.wait_for_timeout(300)
    alerta_post_ok = _inspeccionar_dialogo_alerta_etapa2(page)
    if alerta_post_ok and _es_alerta_error_etapa2(alerta_post_ok):
        _fallar_por_error_siaf_etapa2(page, req_code, "Etapa 2 Confirmación Grabar", alerta_post_ok)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=45000, obligatorio=False, selectores=selectores)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    # Ubicar nota recién creada en estado PENDIENTE y capturar N° Nota ANTES del check de Verificación
    print("  [Etapa 2] Buscando nota recién creada en #gridNotaModificatoria (PENDIENTE)...")
    seleccionar_combo_siaf(page, cfg["mes_filtro"], mes, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["tipo_filtro"], tipo_mod, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["estado_filtro"], "P", candidatos_extra=["PENDIENTE"], obligatorio=False)
    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    fila_nota = _ubicar_nota_reciente_en_grid(page, cfg["grid_notas"], justificacion, estado_esperado="PENDIENTE")
    if fila_nota is None:
        raise RuntimeError(
            "[Etapa 2] No se ubicó la nota recién creada (PENDIENTE) en #gridNotaModificatoria."
        )

    texto_fila = fila_nota.inner_text(timeout=2000)
    nro_nota = _extraer_nro_nota_de_fila(texto_fila)
    if not nro_nota:
        raise RuntimeError(
            f"[Etapa 2] No se pudo extraer el N° Nota de la fila en #gridNotaModificatoria: {texto_fila}"
        )

    resumen_ajuste: Optional[Dict[str, Any]] = None
    continuar_aprobacion: Optional[bool] = None

    if hubo_ajuste_saldo:
        resumen_ajuste = {
            "nro_nota_siaf": nro_nota,
            "numero_requerimiento": req_code,
            "rubro_cod": rubro_cod,
            "motivo": (
                "Se detuvo antes de la Verificación porque SIAF presentó un Marco Disponible "
                "menor al planificado (o disparó la alerta de saldo insuficiente) al registrar la anulación."
            ),
            "monto_planificado": total_anulado_planeado,
            "monto_grabado": total_anulado_real,
            "diferencia_total": total_anulado_planeado - total_anulado_real,
            "anulaciones_ajustadas": anulaciones_ajustadas,
            "creditos_ajustados": creditos_ajustados,
        }
        print(
            f"  [PAUSA][Etapa 2] Nota N° {nro_nota} grabada en PENDIENTE con ajuste de saldo "
            f"(Planificado={total_anulado_planeado}, Grabado={total_anulado_real}, "
            f"Diferencia={total_anulado_planeado - total_anulado_real}). Esperando confirmación del operador..."
        )
        if on_resumen_ajuste is not None:
            try:
                on_resumen_ajuste(resumen_ajuste)
            except Exception as exc_cb:
                print(f"  [AVISO][Etapa 2] No se pudo persistir resumen_ajuste previo a pausa: {exc_cb}")

        cb_confirmar = confirmar_continuar_ajuste or confirmar_continuar_ajuste_cli
        continuar_aprobacion = bool(cb_confirmar(resumen_ajuste))

        if not continuar_aprobacion:
            print(
                f"  [DETENIDO][Etapa 2] El operador eligió dejar la Nota N° {nro_nota} en PENDIENTE "
                "(sin Verificación, sin Etapa 3 y sin Etapa 4)."
            )
            return nro_nota, {
                "dry_run": False,
                "nro_nota_siaf": nro_nota,
                "estado_post_etapa2": "PENDIENTE",
                "hubo_ajuste_saldo": True,
                "continuar_aprobacion": False,
                "resumen_ajuste": resumen_ajuste,
                "partidas_llenadas": partidas_llenadas,
                "fallbacks_etapa1": fallbacks_ejecutados,
            }

        # El operador decidió continuar: actualizar detalle_gasto y monto_total en memoria para Etapa 4 (PCA)
        nota["detalle_gasto"] = detalle_gasto_ajustado
        nota["monto_total"] = total_anulado_real
        print(
            f"  [OK][Etapa 2] Operador confirmó continuar con monto grabado S/ {total_anulado_real:,}. "
            "Actualizando detalle en memoria y ejecutando Verificación..."
        )

    print(f"  [OK][Etapa 2] Nota creada con N° {nro_nota}. Ejecutando Verificación obligatoria...")
    click_icono_accion_en_fila(
        fila_nota,
        palabras_clave=["verif", "confirm", "visto", "check", "aceptar", "ok", "enviar", "aprob"],
        etiqueta_debug=f"Etapa 2 — Verificar Nota {nro_nota}",
    )
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=45000, obligatorio=True, selectores=selectores)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=60000, obligatorio=True, selectores=selectores)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    # Confirmar paso a VERIFICADO (PENDIENTE)
    seleccionar_combo_siaf(page, cfg["estado_filtro"], "V", candidatos_extra=["VERIFICADO", "TODOS", ""], obligatorio=False)
    if page.locator(cfg["sec_nota_filtro"]).count() > 0:
        page.locator(cfg["sec_nota_filtro"]).first.fill(nro_nota)
    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    fila_verif = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=nro_nota)
    if fila_verif is None:
        fila_verif = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=str(int(nro_nota)) if nro_nota.isdigit() else nro_nota)
    verif_txt = fila_verif.inner_text(timeout=1500) if fila_verif is not None else ""
    if "VERIFICADO" not in verif_txt.upper():
        raise RuntimeError(
            f"[Etapa 2] La Nota N° {nro_nota} no confirmó transición a estado VERIFICADO (fila='{verif_txt}')."
        )

    print(f"  [OK][Etapa 2] Nota N° {nro_nota} verificada correctamente (VERIFICADO).")
    resultado_e2: Dict[str, Any] = {
        "dry_run": False,
        "nro_nota_siaf": nro_nota,
        "estado_post_etapa2": "VERIFICADO",
        "hubo_ajuste_saldo": hubo_ajuste_saldo,
        "partidas_llenadas": partidas_llenadas,
        "fallbacks_etapa1": fallbacks_ejecutados,
    }
    if resumen_ajuste is not None:
        resultado_e2["resumen_ajuste"] = resumen_ajuste
    if continuar_aprobacion is not None:
        resultado_e2["continuar_aprobacion"] = continuar_aprobacion
    return nro_nota, resultado_e2


def _ubicar_nota_reciente_en_grid(
    page: Page,
    grid_selector: str,
    justificacion: str,
    estado_esperado: str = "PENDIENTE",
) -> Optional[Locator]:
    rows = obtener_filas_jqgrid(page, grid_selector)
    total = rows.count()
    candidatas: List[Tuple[int, int, Locator]] = []
    just_snippet = (justificacion or "").strip().upper()[:28]

    for idx in range(total):
        row = rows.nth(idx)
        try:
            txt = row.inner_text(timeout=1000)
        except Exception:
            continue
        up = txt.upper()
        if estado_esperado and estado_esperado.upper() not in up:
            continue
        nro = _extraer_nro_nota_de_fila(txt)
        nro_num = int(nro) if nro.isdigit() else idx
        match_just = 1 if (just_snippet and just_snippet in up) else 0
        candidatas.append((match_just, nro_num, row))

    if not candidatas:
        return None
    candidatas.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return candidatas[0][2]


# ============================================================================
# D. ETAPA 3 — APROBACIÓN DE NOTAS (aprobacionNota)
# ============================================================================

def ejecutar_etapa3_aprobacion(
    page: Page,
    nota: Dict[str, Any],
    nro_nota_siaf: str,
    selectores: Dict[str, Any],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Etapa 3: Aprobación de Notas de Modificación Presupuestal (aprobacionNota).
    """
    cfg = selectores["etapa3_aprobacion_nota"]
    anio = str(nota.get("anio") or datetime.datetime.now().year)
    mes = str(nota.get("mes") or datetime.datetime.now().strftime("%m")).zfill(2)
    fecha = str(nota.get("fecha") or datetime.datetime.now().strftime("%d/%m/%Y")).strip()
    tipo_mod = str(nota.get("tipo_modificacion") or "003").strip()
    pliego = str(nota.get("pliego") or nota.get("entidad") or selectores.get("entidad_default") or "301281").strip()
    tipo_doc_cod = str(nota.get("tipo_doc_aprobacion") or nota.get("codigo_doc_aprobacion") or "103").strip()
    nro_doc = str(nota.get("numero_doc_aprobacion") or nro_nota_siaf or "").strip()
    observacion = str(nota.get("observacion_aprobacion") or "").strip()

    if dry_run and not nro_nota_siaf:
        print(
            "  [DRY-RUN][Etapa 3] Validando acceso a aprobacionNota (sin N° Nota grabado en Etapa 2)."
        )
        navegar_por_menu_siaf(
            page,
            "Aprobación de Notas de Modificación Presupuestal",
            cfg.get("url_directa", ""),
            selectores=selectores,
        )
        seleccionar_combo_siaf(page, cfg["anio"], anio, obligatorio=False)
        seleccionar_combo_siaf(page, cfg["pliego"], pliego, obligatorio=False)
        seleccionar_combo_siaf(page, cfg["mes"], mes, obligatorio=False)
        seleccionar_combo_siaf(page, cfg["tipo_modificacion"], tipo_mod, obligatorio=False)
        seleccionar_combo_siaf(page, cfg["estado"], "V", candidatos_extra=["VERIFICADO"], obligatorio=False)
        print(
            f"  [DRY-RUN][Etapa 3] Filtros validados (Tipo Doc={tipo_doc_cod}, Fecha={fecha}). "
            "Detenido antes de Aprobar/Grabar."
        )
        return {"dry_run": True, "aprobada": False}

    print(f"  [Etapa 3] Aprobando Nota N° {nro_nota_siaf} en aprobacionNota...")
    navegar_por_menu_siaf(
        page,
        "Aprobación de Notas de Modificación Presupuestal",
        cfg.get("url_directa", ""),
        selectores=selectores,
    )
    seleccionar_combo_siaf(page, cfg["anio"], anio, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["pliego"], pliego, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["mes"], mes, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["tipo_modificacion"], tipo_mod, obligatorio=False)
    page.locator(cfg["txt_nota"]).first.fill(nro_nota_siaf)
    seleccionar_combo_siaf(page, cfg["estado"], "V", candidatos_extra=["VERIFICADO"], obligatorio=False)

    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=15000)

    fila_nota = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=nro_nota_siaf)
    if fila_nota is None and nro_nota_siaf.isdigit():
        fila_nota = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=str(int(nro_nota_siaf)))
    if fila_nota is None:
        raise RuntimeError(
            f"[Etapa 3] No se encontró la Nota N° {nro_nota_siaf} en estado V dentro de {cfg['grid_notas']}."
        )

    chk = fila_nota.locator(cfg["checkbox_aprobar"]).first
    chk.scroll_into_view_if_needed(timeout=3000)
    chk.check(timeout=5000)

    page.locator(cfg["btn_aprobar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, timeout_ms=10000)

    # Modal de documento de aprobación
    radio_nuevo = page.locator(cfg["modal_radio_doc_nuevo"]).first
    radio_nuevo.wait_for(state="visible", timeout=8000)
    radio_nuevo.check(timeout=5000)
    esperar_ajax_y_grid(page, timeout_ms=6000)

    seleccionar_combo_siaf(page, cfg["modal_tipo_doc"], tipo_doc_cod, obligatorio=True)
    page.locator(cfg["modal_numero_doc"]).first.fill(nro_doc)
    llenar_fecha_datepicker(page, cfg["modal_fecha_doc"], fecha)
    if observacion and page.locator(cfg["modal_observacion"]).count() > 0:
        page.locator(cfg["modal_observacion"]).first.fill(observacion)

    if dry_run:
        print(
            f"  [DRY-RUN][Etapa 3] Modal de aprobación completado (Doc={tipo_doc_cod} N° {nro_doc}, Fecha={fecha}). "
            "Detenido antes de #btnGrabar."
        )
        return {"dry_run": True, "aprobada": False}

    page.locator(cfg["modal_btn_grabar"]).first.click(timeout=10000)

    demora_dialogo_err: Optional[Exception] = None
    try:
        confirmar_dialogo_visible(page, "Aceptar", timeout_ms=60000, obligatorio=True, selectores=selectores)
        confirmar_dialogo_visible(page, "Aceptar", timeout_ms=60000, obligatorio=True, selectores=selectores)
        esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)
    except Exception as exc_dlg:
        demora_dialogo_err = exc_dlg
        print(
            f"  [AVISO][Etapa 3] Demora del servidor SIAF tras #btnGrabar para Nota N° {nro_nota_siaf} "
            f"({exc_dlg}). Esperando fin de petición AJAX y verificando estado real en {cfg['grid_notas']}..."
        )
        try:
            page.wait_for_function(
                "() => (typeof window.jQuery === 'undefined') || (window.jQuery.active === 0)",
                timeout=30000,
            )
        except Exception:
            pass
        esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)
        # Aceptar cualquier diálogo Aceptar tardío que haya aparecido mientras SIAF respondía
        for _ in range(3):
            if not confirmar_dialogo_visible(page, "Aceptar", timeout_ms=4000, obligatorio=False, selectores=selectores):
                break
        # Cerrar cualquier modal abierto residual antes de consultar la grilla principal
        try:
            cerrar_modales_jquery_visibles(page)
        except Exception:
            pass
        esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    # Verificar transición a APROBADO (también sirve como recuperación automática si hubo demora en diálogos)
    if page.locator(cfg["txt_nota"]).count() > 0:
        try:
            page.locator(cfg["txt_nota"]).first.fill(nro_nota_siaf)
        except Exception:
            pass
    seleccionar_combo_siaf(page, cfg["estado"], "A", candidatos_extra=["APROBADO", "TODOS", ""], obligatorio=False)
    page.locator(cfg["btn_buscar"]).first.click(timeout=15000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    fila_aprob = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=nro_nota_siaf)
    if fila_aprob is None and nro_nota_siaf.isdigit():
        fila_aprob = buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=str(int(nro_nota_siaf)))
    aprob_txt = fila_aprob.inner_text(timeout=2000) if fila_aprob is not None else ""
    if "APROBADO" not in aprob_txt.upper():
        detalle_demora = f" | Error previo de diálogo: {demora_dialogo_err}" if demora_dialogo_err else ""
        raise RuntimeError(
            f"[Etapa 3] La Nota N° {nro_nota_siaf} no confirmó transición a APROBADO "
            f"(fila='{aprob_txt}'){detalle_demora}."
        )

    if demora_dialogo_err is not None:
        print(
            f"  [OK][Etapa 3] Nota N° {nro_nota_siaf} confirmada APROBADO tras demora del servidor SIAF."
        )
    else:
        print(f"  [OK][Etapa 3] Nota N° {nro_nota_siaf} aprobada correctamente (APROBADO).")
    return {
        "dry_run": False,
        "aprobada": True,
        "tipo_doc": tipo_doc_cod,
        "nro_doc": nro_doc,
        "recuperada_tras_demora": demora_dialogo_err is not None,
    }


# ============================================================================
# E. ETAPA 4 — PRIORIZACIÓN DE PCA + APROBACIÓN PCA (priorizacionPCA)
# ============================================================================

def _inferir_generica_nota(nota: Dict[str, Any]) -> str:
    for linea in nota.get("detalle_gasto") or []:
        partes = [p for p in re.split(r"[^0-9]+", str(linea.get("clasificador_cod") or "")) if p]
        if len(partes) >= 2:
            return f"{partes[0]}.{partes[1]}"
    return "2.3"


def _formatear_monto_pca(valor: float) -> str:
    """Formatea un monto numérico positivo para los inputs de #gridNotaPca."""
    val = abs(float(valor or 0.0))
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}"


def _verificar_alerta_error_siaf_etapa4(
    page: Page,
    contexto: str = "Etapa 4",
    solo_error_explicito: bool = False,
) -> None:
    """
    Detecta de inmediato cualquier diálogo visible div.ui-dialog:visible de Error o
    validación de SIAF (excluyendo el modal principal que contiene #gridNotaPca /
    #gridInformacionReferencia) y lanza RuntimeError con el mensaje exacto para
    evitar timeouts innecesarios por .ui-widget-overlay.
    """
    try:
        alerta = page.evaluate(
            """(soloErrorExplicito) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                const dlgs = Array.from(document.querySelectorAll('div.ui-dialog')).filter(isVisible);
                for (let i = dlgs.length - 1; i >= 0; i--) {
                    const dlg = dlgs[i];
                    // Ignorar el modal contenedor de Priorización PCA
                    if (dlg.querySelector('#gridNotaPca, #gridInformacionReferencia, #btnGuardar')) {
                        continue;
                    }
                    const titleEl = dlg.querySelector('.ui-dialog-title');
                    const contentEl = dlg.querySelector('.ui-dialog-content');
                    const title = String(titleEl ? (titleEl.innerText || titleEl.textContent || '') : '').replace(/\\s+/g, ' ').trim();
                    const body = String(contentEl ? (contentEl.innerText || contentEl.textContent || '') : (dlg.innerText || '')).replace(/\\s+/g, ' ').trim();
                    const titleNorm = title.normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase();
                    const bodyNorm = body.normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase();

                    const isErrorTitle = /(error|alerta|advertencia|validac|aviso|atencion)/.test(titleNorm);
                    const isErrorBody = /(mayor al saldo|marco presupuestal|priorizacion total|no puede|excede|insuficiente|invalido|supera|negativo|obligatorio|error|debe ser|no cuenta con saldo|saldo insuficiente)/.test(bodyNorm);

                    if (isErrorTitle || isErrorBody || (!soloErrorExplicito && (title || body))) {
                        return { title: title || 'Alerta SIAF', body: body || title || 'Error de validación en SIAF.' };
                    }
                }
                return null;
            }""",
            solo_error_explicito,
        )
    except Exception:
        return

    if alerta:
        titulo = str(alerta.get("title") or "Error").strip()
        mensaje = str(alerta.get("body") or "").strip()
        detalle_msg = f"{titulo}: {mensaje}" if mensaje and mensaje.lower() != titulo.lower() else (mensaje or titulo)
        print(f"  [ERROR][{contexto}] Diálogo de validación SIAF detectado: {detalle_msg}")
        raise RuntimeError(f"[{contexto}] SIAF rechazó la operación — {detalle_msg}")


def _inspeccionar_filas_grid_nota_pca(
    page: Page,
    grid_selector: str,
) -> Dict[str, Any]:
    """
    Inspecciona #gridNotaPca usando los encabezados th[id] / aria-describedby de
    #gbox_gridNotaPca para ubicar dinámicamente la columna 'PIM - Priorizado' y leer
    todas las filas con sus valores numéricos reales (incluyendo negativos).
    """
    grid_id = grid_selector[1:] if grid_selector.startswith("#") else grid_selector
    gbox_sel = f"#gbox_{grid_id}"

    return page.evaluate(
        """({ gridSelector, gboxSel }) => {
            const normText = (s) =>
                String(s || '')
                    .normalize('NFD')
                    .replace(/[\\u0300-\\u036f]/g, '')
                    .replace(/\\s+/g, ' ')
                    .trim()
                    .toLowerCase();

            const onlyDigits = (s) => String(s || '').replace(/[^0-9]/g, '');

            const parseSiafNumber = (raw) => {
                let s = String(raw || '').trim();
                if (!s) return null;
                let neg = false;
                if (s.startsWith('(') && s.endsWith(')')) {
                    neg = true;
                    s = s.slice(1, -1).trim();
                }
                s = s.replace(/[\\u2212\\u2013\\u2014]/g, '-');
                s = s.replace(/S\\//gi, '').replace(/[\\s\\u00A0]/g, '');
                if (s.startsWith('-')) {
                    neg = true;
                    s = s.slice(1);
                } else if (s.endsWith('-')) {
                    neg = true;
                    s = s.slice(0, -1);
                }
                if (!s || !/[0-9]/.test(s)) return null;

                const hasComma = s.includes(',');
                const hasDot = s.includes('.');
                if (hasComma && hasDot) {
                    if (s.lastIndexOf(',') > s.lastIndexOf('.')) {
                        s = s.replace(/\\./g, '').replace(',', '.');
                    } else {
                        s = s.replace(/,/g, '');
                    }
                } else if (hasComma) {
                    const parts = s.split(',');
                    if (parts.length === 2 && parts[1].length <= 2) {
                        s = parts[0] + '.' + parts[1];
                    } else {
                        s = s.replace(/,/g, '');
                    }
                }
                const num = parseFloat(s);
                if (!Number.isFinite(num)) return null;
                return neg ? -Math.abs(num) : num;
            };

            const table = document.querySelector(gridSelector);
            if (!table) {
                return { pimColHeader: '', pimColId: '', pimColIdx: -1, rows: [] };
            }

            // 1) Ubicar dinámicamente la columna 'PIM - Priorizado' mediante th[id] en #gbox_gridNotaPca
            let pimColId = '';
            let pimColHeader = '';
            let pimColIdx = -1;
            let clasifColId = '';
            let clasifColIdx = -1;

            const gbox = document.querySelector(gboxSel);
            const ths = gbox
                ? Array.from(gbox.querySelectorAll('.ui-jqgrid-htable thead th[id], .ui-jqgrid-htable thead th'))
                : [];

            // Deduplicar manteniendo orden del DOM
            const seenTh = new Set();
            const uniqueThs = [];
            for (const th of ths) {
                if (!seenTh.has(th)) {
                    seenTh.add(th);
                    uniqueThs.push(th);
                }
            }

            for (let i = 0; i < uniqueThs.length; i++) {
                const th = uniqueThs[i];
                const txtNorm = normText(th.textContent || '');
                const idRaw = String(th.id || '');
                const idLow = idRaw.toLowerCase();

                const isPimPriorizadoText =
                    (txtNorm.includes('pim') && (txtNorm.includes('prioriz') || txtNorm.includes('saldo'))) ||
                    /pim\\s*[-\\u2212]\\s*prioriz/.test(txtNorm);
                const isPimPriorizadoId =
                    (idLow.includes('pim') && idLow.includes('prioriz')) ||
                    idLow.includes('saldopim') ||
                    idLow.includes('saldo_pim') ||
                    idLow.includes('diferencia') ||
                    idLow.includes('saldomarco');

                if (pimColIdx < 0 && (isPimPriorizadoText || isPimPriorizadoId)) {
                    pimColId = idRaw;
                    pimColHeader = String(th.textContent || '').replace(/\\s+/g, ' ').trim();
                    pimColIdx = i;
                }

                if (
                    clasifColIdx < 0 &&
                    (txtNorm.includes('clasif') || txtNorm.includes('especif') || idLow.includes('clasif') || idLow.includes('especif'))
                ) {
                    clasifColId = idRaw;
                    clasifColIdx = i;
                }
            }

            let trs = Array.from(table.querySelectorAll('tr.jqgrow'));
            if (trs.length === 0) {
                trs = Array.from(table.querySelectorAll('tbody tr:not(.jqgfirstrow)'));
            }

            const rows = [];
            for (let rIdx = 0; rIdx < trs.length; rIdx++) {
                const tr = trs[rIdx];
                const tds = Array.from(tr.querySelectorAll('td'));
                let pimCell = null;

                // Prioridad 1: coincidencia exacta por aria-describedby === th.id
                if (pimColId) {
                    pimCell = tds.find((td) => String(td.getAttribute('aria-describedby') || '') === pimColId) || null;
                }
                // Prioridad 2: aria-describedby con patrones de PIM - Priorizado
                if (!pimCell) {
                    pimCell =
                        tds.find((td) => {
                            const desc = String(td.getAttribute('aria-describedby') || '').toLowerCase();
                            return (
                                (desc.includes('pim') && desc.includes('prioriz')) ||
                                desc.includes('saldopim') ||
                                desc.includes('saldo_pim') ||
                                desc.includes('diferencia') ||
                                desc.includes('saldomarco')
                            );
                        }) || null;
                }
                // Prioridad 3: índice del th detectado dinámicamente
                if (!pimCell && pimColIdx >= 0 && pimColIdx < tds.length) {
                    pimCell = tds[pimColIdx];
                }

                const pimRaw = pimCell ? String(pimCell.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                const pimVal = parseSiafNumber(pimRaw);

                let clasifCell = null;
                if (clasifColId) {
                    clasifCell = tds.find((td) => String(td.getAttribute('aria-describedby') || '') === clasifColId) || null;
                }
                if (!clasifCell && clasifColIdx >= 0 && clasifColIdx < tds.length) {
                    clasifCell = tds[clasifColIdx];
                }

                const rowText = String(tr.innerText || tr.textContent || '').replace(/\\s+/g, ' ').trim();
                const clasifText = clasifCell
                    ? String(clasifCell.textContent || '').replace(/\\s+/g, ' ').trim()
                    : rowText;

                const inpDism = tr.querySelector("input[name='disminucion']");
                const inpInc = tr.querySelector("input[name='incremento']");

                rows.push({
                    rowIndex: rIdx,
                    rowId: String(tr.id || ''),
                    rowText: rowText.slice(0, 180),
                    clasifText: clasifText.slice(0, 120),
                    clasifDigits: onlyDigits(clasifText) || onlyDigits(rowText),
                    rowDigits: onlyDigits(rowText),
                    pimRaw,
                    pimVal,
                    hasDisminucion: Boolean(inpDism),
                    hasIncremento: Boolean(inpInc),
                    disminucionDisabled: Boolean(
                        inpDism && (inpDism.disabled || inpDism.readOnly || inpDism.hasAttribute('disabled') || inpDism.hasAttribute('readonly'))
                    ),
                    incrementoDisabled: Boolean(
                        inpInc && (inpInc.disabled || inpInc.readOnly || inpInc.hasAttribute('disabled') || inpInc.hasAttribute('readonly'))
                    ),
                    disminucionVal: inpDism ? String(inpDism.value || '').trim() : '',
                    incrementoVal: inpInc ? String(inpInc.value || '').trim() : '',
                });
            }

            return { pimColHeader, pimColId, pimColIdx, rows };
        }""",
        {"gridSelector": grid_selector, "gboxSel": gbox_sel},
    )


def _localizar_fila_grid_nota_pca(
    page: Page,
    grid_selector: str,
    row_id: str,
    row_index: int,
) -> Locator:
    """Ubica de forma estable una fila de #gridNotaPca por tr[id] o por índice."""
    if row_id:
        safe_id = row_id.replace("\\", "\\\\").replace("'", "\\'")
        loc = page.locator(f"{grid_selector} tr[id='{safe_id}']").first
        if loc.count() > 0:
            return loc
    return obtener_filas_jqgrid(page, grid_selector).nth(row_index)


def _ingresar_monto_grid_pca(
    page: Page,
    fila_loc: Locator,
    input_selector: str,
    monto_str: str,
    etiqueta: str,
) -> None:
    """
    Ingresa un monto en input[name='disminucion'] o input[name='incremento'], dispara
    Tab/blur para que SIAF recalcule totales y saldos PCA, y verifica inmediatamente
    si apareció una alerta/error modal de SIAF.
    """
    inp = fila_loc.locator(input_selector).first
    inp.scroll_into_view_if_needed(timeout=3000)
    inp.click(timeout=5000)
    inp.fill(monto_str)
    try:
        inp.evaluate(
            """el => {
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }"""
        )
    except Exception:
        pass

    try:
        inp.press("Tab", timeout=3000)
    except Exception:
        try:
            inp.evaluate("el => el.blur()")
        except Exception:
            pass

    try:
        inp.evaluate(
            """el => {
                el.dispatchEvent(new Event('blur', { bubbles: true }));
                if (window.jQuery) {
                    window.jQuery(el).trigger('change').trigger('blur');
                }
            }"""
        )
    except Exception:
        pass

    # Esperar breve recálculo de totales / AJAX en SIAF
    page.wait_for_timeout(300)
    try:
        page.wait_for_function(
            "() => !window.jQuery || window.jQuery.active === 0",
            timeout=3000,
        )
    except Exception:
        pass
    page.wait_for_timeout(150)

    # Detección inmediata de alertas SIAF tras ingresar el monto
    _verificar_alerta_error_siaf_etapa4(page, contexto=etiqueta, solo_error_explicito=False)


def ejecutar_etapa4_priorizacion_pca(
    page: Page,
    nota: Dict[str, Any],
    selectores: Dict[str, Any],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Etapa 4: Priorización de PCA (priorizacionPCA) + Aprobación PCA obligatoria.
    Orden estricto en #gridNotaPca para evitar 'Priorización total es mayor al saldo del marco presupuestal':
      - Fase 1: Registrar primero TODOS los valores negativos (< 0) de 'PIM - Priorizado' en Disminución
                (y cualquier disminución adicional de la nota que aún no figure como negativa).
      - Fase 2: Registrar después los Incrementos correspondientes a los créditos de la nota.
    """
    cfg = selectores["etapa4_priorizacion_pca"]
    anio = str(nota.get("anio") or datetime.datetime.now().year)
    entidad = str(nota.get("entidad") or selectores.get("entidad_default") or "301281").strip()
    mes = str(nota.get("mes") or datetime.datetime.now().strftime("%m")).zfill(2)
    rubro_cod = str(nota.get("rubro_cod") or "").strip()
    generica_cod = _inferir_generica_nota(nota)
    detalle = nota.get("detalle_gasto") or []

    print(
        f"  [Etapa 4] Abriendo priorizacionPCA | Rubro {rubro_cod} | Genérica {generica_cod}..."
    )

    navegar_por_menu_siaf(page, "Priorizacion", cfg.get("url_directa", ""), selectores=selectores)
    seleccionar_combo_siaf(page, cfg["anio"], anio, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["entidad"], entidad, obligatorio=False)

    btn_nuevo = asegurar_btn_nuevo_habilitado(
        page, cfg, selectores, anio=anio, entidad=entidad, nombre_etapa="Etapa 4"
    )
    btn_nuevo.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["modal_grid_referencia"], timeout_ms=15000)

    # Ubicar fila en #gridInformacionReferencia correspondiente al Rubro y Genérica
    fila_ref = buscar_fila_jqgrid(
        page,
        cfg["modal_grid_referencia"],
        clasificador_cod=generica_cod,
        rubro_cod=rubro_cod,
    )
    if fila_ref is None:
        fila_ref = buscar_fila_jqgrid(
            page,
            cfg["modal_grid_referencia"],
            rubro_cod=rubro_cod,
            texto_requerido=generica_cod,
        )
    if fila_ref is None:
        fila_ref = buscar_fila_jqgrid(page, cfg["modal_grid_referencia"], rubro_cod=rubro_cod)
    if fila_ref is None:
        raise RuntimeError(
            f"[Etapa 4] No se encontró fila para Rubro {rubro_cod} / Genérica {generica_cod} "
            f"en {cfg['modal_grid_referencia']}."
        )

    fila_ref.scroll_into_view_if_needed(timeout=3000)
    fila_ref.click(timeout=8000)
    esperar_ajax_y_grid(page, cfg["modal_grid_pca"], timeout_ms=15000)

    # Construir conjunto de clasificadores normalizados involucrados en la nota
    clasifs_nota: set = set()
    clasif_label_by_norm: Dict[str, str] = {}
    for linea in detalle:
        clasif = str(linea.get("clasificador_cod") or "").strip()
        norm = normalizar_clasificador(clasif)
        if not norm:
            continue
        clasifs_nota.add(norm)
        clasif_label_by_norm.setdefault(norm, clasif)

    def _coincidir_clasifs_fila(r_info: Dict[str, Any]) -> List[str]:
        clasif_digits = str(r_info.get("clasifDigits") or "").strip()
        row_digits = str(r_info.get("rowDigits") or "").strip()
        matches: List[str] = []
        for norm_cod in sorted(clasifs_nota):
            if not norm_cod:
                continue
            if (
                (clasif_digits and (norm_cod == clasif_digits or norm_cod in clasif_digits))
                or (row_digits and norm_cod in row_digits)
                or (
                    clasif_digits
                    and len(clasif_digits) >= 4
                    and clasif_digits.startswith("2")
                    and norm_cod.startswith(clasif_digits)
                )
            ):
                matches.append(norm_cod)
        return matches

    # ------------------------------------------------------------------------
    # FASE 1 — DISMINUCIONES PRIMERO (solo filas de la nota con PIM - Priorizado < 0)
    # ------------------------------------------------------------------------
    inspeccion_f1 = _inspeccionar_filas_grid_nota_pca(page, cfg["modal_grid_pca"])
    pim_header = inspeccion_f1.get("pimColHeader") or inspeccion_f1.get("pimColId") or "(no detectada)"
    filas_pca_f1 = inspeccion_f1.get("rows") or []
    print(
        f"  [Etapa 4][Fase 1] Columna 'PIM - Priorizado' detectada: '{pim_header}' "
        f"(id='{inspeccion_f1.get('pimColId') or ''}', filas={len(filas_pca_f1)})."
    )

    pca_llenadas: List[Dict[str, Any]] = []
    rows_con_disminucion: set = set()
    clasifs_disminuidos: set = set()

    for r_info in filas_pca_f1:
        matched_norms = _coincidir_clasifs_fila(r_info)
        if not matched_norms:
            continue
        pim_val = r_info.get("pimVal")
        if pim_val is None or float(pim_val) >= 0:
            continue

        row_key = r_info.get("rowId") or f"idx:{r_info.get('rowIndex')}"
        clasif_label = r_info.get("clasifText") or clasif_label_by_norm.get(matched_norms[0], matched_norms[0])

        if not r_info.get("hasDisminucion") or r_info.get("disminucionDisabled"):
            print(
                f"  [AVISO][Etapa 4][Fase 1] Input de Disminución deshabilitado o ausente "
                f"para '{clasif_label}' (PIM - Priorizado={r_info.get('pimRaw')}); se omite sin error."
            )
            continue

        monto_abs = abs(float(pim_val))
        monto_str = _formatear_monto_pca(monto_abs)

        print(
            f"  [Etapa 4][Fase 1] Negativo en PIM - Priorizado ({r_info.get('pimRaw')}) "
            f"para '{clasif_label}' → Disminución={monto_str}"
        )
        fila_loc = _localizar_fila_grid_nota_pca(
            page,
            cfg["modal_grid_pca"],
            str(r_info.get("rowId") or ""),
            int(r_info.get("rowIndex") or 0),
        )
        _ingresar_monto_grid_pca(
            page,
            fila_loc,
            cfg["input_disminucion"],
            monto_str,
            etiqueta=f"Etapa 4 Fase 1 Disminución ({clasif_label})",
        )
        rows_con_disminucion.add(row_key)
        for m_cod in matched_norms:
            clasifs_disminuidos.add(m_cod)
        pca_llenadas.append(
            {
                "clasificador_cod": clasif_label,
                "incremento": 0,
                "disminucion": int(round(monto_abs)) if abs(monto_abs - round(monto_abs)) < 1e-6 else round(monto_abs, 2),
                "origen": "PIM_PRIORIZADO_NEGATIVO",
            }
        )

    # ------------------------------------------------------------------------
    # FASE 2 — INCREMENTOS DESPUÉS (solo filas de la nota NO disminuidas y con PIM - Priorizado > 0)
    # ------------------------------------------------------------------------
    inspeccion_f2 = _inspeccionar_filas_grid_nota_pca(page, cfg["modal_grid_pca"])
    filas_pca_f2 = inspeccion_f2.get("rows") or []
    rows_con_incremento: set = set()

    for r_info in filas_pca_f2:
        matched_norms = _coincidir_clasifs_fila(r_info)
        if not matched_norms:
            continue

        row_key = r_info.get("rowId") or f"idx:{r_info.get('rowIndex')}"
        clasif_label = r_info.get("clasifText") or clasif_label_by_norm.get(matched_norms[0], matched_norms[0])

        if row_key in rows_con_disminucion or any(m_cod in clasifs_disminuidos for m_cod in matched_norms):
            print(
                f"  [INFO][Etapa 4][Fase 2] Clasificador '{clasif_label}' ya disminuido en Fase 1; "
                f"se omite Incremento para no disminuir e incrementar el mismo clasificador."
            )
            continue

        if row_key in rows_con_incremento:
            continue

        pim_val = r_info.get("pimVal")
        if pim_val is None or float(pim_val) <= 0:
            print(
                f"  [AVISO][Etapa 4][Fase 2] Saldo PIM - Priorizado={r_info.get('pimRaw') or '0'} <= 0 "
                f"para '{clasif_label}'; se omite Incremento."
            )
            continue

        if not r_info.get("hasIncremento") or r_info.get("incrementoDisabled"):
            print(
                f"  [AVISO][Etapa 4][Fase 2] Input de Incremento deshabilitado o ausente "
                f"para '{clasif_label}' (PIM - Priorizado={r_info.get('pimRaw')}); se omite sin error."
            )
            continue

        monto_inc = float(pim_val)
        monto_str = _formatear_monto_pca(monto_inc)
        print(
            f"  [Etapa 4][Fase 2] Incremento para '{clasif_label}' "
            f"(PIM - Priorizado={r_info.get('pimRaw')}) → Incremento={monto_str}"
        )
        fila_pca = _localizar_fila_grid_nota_pca(
            page,
            cfg["modal_grid_pca"],
            str(r_info.get("rowId") or ""),
            int(r_info.get("rowIndex") or 0),
        )
        _ingresar_monto_grid_pca(
            page,
            fila_pca,
            cfg["input_incremento"],
            monto_str,
            etiqueta=f"Etapa 4 Fase 2 Incremento ({clasif_label})",
        )
        rows_con_incremento.add(row_key)
        pca_llenadas.append(
            {
                "clasificador_cod": clasif_label,
                "incremento": int(round(monto_inc)) if abs(monto_inc - round(monto_inc)) < 1e-6 else round(monto_inc, 2),
                "disminucion": 0,
                "origen": "PIM_PRIORIZADO_POSITIVO",
            }
        )

    # Si no hubo ningún movimiento aplicable en #gridNotaPca, cerrar modal sin guardar
    if not pca_llenadas:
        print(
            "  [INFO][Etapa 4] Ningún clasificador de la nota requirió Disminución ni Incremento "
            "de Priorización PCA. Se cierra el modal sin guardar."
        )
        cerrar_modales_jquery_visibles(page)
        return {
            "dry_run": dry_run,
            "pca_aprobada": True,
            "pca_omitida": True,
            "nro_nota_pca": "",
            "lineas_pca": [],
        }

    # Detección inmediata de alertas SIAF antes de pulsar #btnGuardar
    _verificar_alerta_error_siaf_etapa4(page, contexto="Etapa 4 — Antes de Guardar", solo_error_explicito=False)

    if dry_run:
        print("\n  [DRY-RUN][Etapa 4] Grillas #gridInformacionReferencia y #gridNotaPca validadas:")
        print(f"    Rubro={rubro_cod} | Genérica={generica_cod}")
        for p_row in pca_llenadas:
            print(
                f"    - {p_row['clasificador_cod']} | Disminución: {p_row['disminucion']} | "
                f"Incremento: {p_row['incremento']} ({p_row.get('origen', '')})"
            )
        print("  [DRY-RUN][Etapa 4] Detenido justo antes de #btnGuardar y Aprobación PCA.\n")
        return {"dry_run": True, "pca_aprobada": False, "nro_nota_pca": "", "lineas_pca": pca_llenadas}

    # Modo normal: Grabar PCA + verificar alertas de error + confirmar (Aceptar -> Aceptar)
    page.locator(cfg["modal_btn_grabar"]).first.click(timeout=10000)
    page.wait_for_timeout(350)
    _verificar_alerta_error_siaf_etapa4(page, contexto="Etapa 4 — Al Guardar", solo_error_explicito=True)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=45000, obligatorio=True, selectores=selectores)
    page.wait_for_timeout(350)
    _verificar_alerta_error_siaf_etapa4(page, contexto="Etapa 4 — Confirmación Guardar", solo_error_explicito=True)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=60000, obligatorio=True, selectores=selectores)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    # Paso obligatorio de Aprobación PCA en #gridNotasPriorizacion
    print("  [Etapa 4] Buscando nota de Priorización PCA (PENDIENTE) en #gridNotasPriorizacion para Aprobar...")
    seleccionar_combo_siaf(page, cfg["mes"], mes, obligatorio=False)
    seleccionar_combo_siaf(page, cfg["estado"], "P", candidatos_extra=["PENDIENTE"], obligatorio=False)
    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    fila_pca_pend = _ubicar_nota_reciente_en_grid(page, cfg["grid_notas"], "", estado_esperado="PENDIENTE")
    if fila_pca_pend is None:
        raise RuntimeError(
            f"[Etapa 4] No se encontró la nota PCA recién creada en estado PENDIENTE dentro de {cfg['grid_notas']}."
        )

    pca_row_txt = fila_pca_pend.inner_text(timeout=1500)
    nro_nota_pca = _extraer_nro_nota_de_fila(pca_row_txt)

    click_icono_accion_en_fila(
        fila_pca_pend,
        palabras_clave=["aprob", "confirm", "verif", "check", "ok", "visto"],
        etiqueta_debug=f"Etapa 4 — Aprobar Priorización PCA {nro_nota_pca}",
    )
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=45000, obligatorio=True, selectores=selectores)
    confirmar_dialogo_visible(page, "Aceptar", timeout_ms=60000, obligatorio=True, selectores=selectores)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    # Confirmar estado APROBADO
    seleccionar_combo_siaf(page, cfg["estado"], "A", candidatos_extra=["APROBADO", "TODOS", ""], obligatorio=False)
    if nro_nota_pca and page.locator(cfg["sec_nota"]).count() > 0:
        page.locator(cfg["sec_nota"]).first.fill(nro_nota_pca)
    page.locator(cfg["btn_buscar"]).first.click(timeout=10000)
    esperar_ajax_y_grid(page, cfg["grid_notas"], timeout_ms=30000)

    fila_pca_aprob = (
        buscar_fila_jqgrid(page, cfg["grid_notas"], texto_requerido=nro_nota_pca)
        if nro_nota_pca
        else _ubicar_nota_reciente_en_grid(page, cfg["grid_notas"], "", estado_esperado="APROBADO")
    )
    aprob_txt = fila_pca_aprob.inner_text(timeout=1500) if fila_pca_aprob is not None else ""
    if "APROBADO" not in aprob_txt.upper():
        raise RuntimeError(
            f"[Etapa 4] La Priorización PCA {nro_nota_pca} no confirmó estado APROBADO (fila='{aprob_txt}')."
        )

    print(f"  [OK][Etapa 4] Priorización PCA {nro_nota_pca} aprobada correctamente (APROBADO).")
    return {
        "dry_run": False,
        "pca_aprobada": True,
        "nro_nota_pca": nro_nota_pca,
        "lineas_pca": pca_llenadas,
    }


# ============================================================================
# SINCRONIZACIÓN CON GESTOR OPP
# ============================================================================

def reportar_a_gestor_opp(
    api_url: str,
    session_token: str,
    nota: Dict[str, Any],
    nro_nota_siaf: str,
    estado_siaf: str,
    nro_nota_pca: str = "",
) -> Dict[str, Any]:
    """
    Reporta el N° de Nota SIAF, el N° de Priorización PCA (si existe) y el estado final
    a Gestor OPP mediante POST autenticado con sessionToken.
    """
    if not api_url or not session_token:
        print("  [Sync] Sin URL API o sessionToken: resultado guardado solo en log local.")
        return {"enviado": False, "motivo": "sin_token_o_url"}

    if requests is None:
        print("  [Sync] Librería 'requests' no instalada: resultado guardado solo en log local.")
        return {"enviado": False, "motivo": "sin_requests"}

    clean_pca = str(nro_nota_pca or "").strip()
    payload: Dict[str, Any] = {
        "action": _API_ACTION_SYNC_NOTA,
        "sessionToken": session_token,
        "id": str(nota.get("requerimiento_id") or "").strip(),
        "nro_nota_siaf": nro_nota_siaf,
        _API_FIELD_ESTADO_SIAF: estado_siaf,
        "tipo_modificacion": str(nota.get("tipo_modificacion") or "003").strip(),
    }
    if clean_pca:
        payload["nro_priorizacion_pca"] = clean_pca
        payload["nro_nota_pca"] = clean_pca

    pca_log = f", PCA N° {clean_pca}" if clean_pca else ""
    print(f"  [Sync] Actualizando Gestor OPP ({payload['id']} -> {estado_siaf}, N° {nro_nota_siaf}{pca_log})...")
    try:
        resp = requests.post(
            api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "text/plain;charset=utf-8"},
            timeout=30,
            allow_redirects=True,
        )
        data = resp.json()
        if data.get("ok"):
            print("  [OK] Gestor OPP actualizado correctamente.")
            return {"enviado": True, "ok": True}
        err_msg = str(data.get("error") or "Error desconocido en Gestor OPP")
        print(f"  [AVISO] Gestor OPP respondió con error: {err_msg}")
        return {"enviado": True, "ok": False, "error": err_msg}
    except Exception as exc:
        print(f"  [AVISO] No se pudo comunicar con Gestor OPP: {exc}")
        return {"enviado": False, "ok": False, "error": str(exc)}


# ============================================================================
# ORQUESTADOR FLUJO 1: NOTAS DE MODIFICACIÓN (ETAPAS 1-4)
# ============================================================================

def ejecutar_flujo_notas(
    selectores: Dict[str, Any],
    dry_run: bool = False,
    forzar_etapa1: bool = False,
    lote_cli: Optional[str] = None,
) -> None:
    modo_txt = " [MODO --dry-run (SOLO SIMULACIÓN)]" if dry_run else ""
    et1_txt = " [--forzar-etapa1]" if forzar_etapa1 else ""
    print(f"\n--- OPCIÓN 1: REGISTRAR NOTAS DE MODIFICACIÓN PRESUPUESTARIA (TIPO 003){modo_txt}{et1_txt} ---")

    if lote_cli:
        ruta_lote = Path(lote_cli).expanduser()
    else:
        ruta_auto = buscar_lote_mas_reciente()
        if ruta_auto:
            print(f"Lote detectado automáticamente: {ruta_auto}")
            otra = input("Presione ENTER para usar este lote o pegue otra ruta .json: ").strip().strip('"')
            ruta_lote = Path(otra) if otra else ruta_auto
        else:
            print("No se encontró lote_notas_siaf*.json en datos/cola_notas/ ni en Descargas.")
            ruta_manual = input(
                "Pegue la ruta completa del archivo lote_notas_siaf.json (o ENTER para volver): "
            ).strip().strip('"')
            if not ruta_manual:
                return
            ruta_lote = Path(ruta_manual)

    if not ruta_lote.exists():
        print(f"[ERROR] El archivo no existe: {ruta_lote}")
        return

    api_url, target_url, notas = cargar_lote_notas(ruta_lote)
    if not notas:
        print("[ERROR] El archivo JSON no contiene notas válidas en el campo 'notas'.")
        return

    print(f"\n[OK] Lote cargado: {len(notas)} nota(s) por rubro listas para procesar.")
    for idx, n in enumerate(notas, start=1):
        det = n.get("detalle_gasto") or []
        req_e1 = sum(1 for d in det if bool(d.get("requiere_etapa1")))
        print(
            f"  {idx}. {n.get('numero_requerimiento', 'S/N')} | Rubro {n.get('rubro_cod', '?')} | "
            f"Mes {n.get('mes', '?')} | S/ {float(n.get('monto_total') or 0):,.2f} "
            f"({len(det)} partidas; requiere_etapa1={req_e1})"
        )

    session_token = ""
    if not dry_run:
        if api_url:
            print(f"\nAPI Gestor OPP detectada: {api_url[:75]}...")
        else:
            api_url = input("\nURL API de Gestor OPP (opcional, ENTER para solo log local): ").strip()

        session_token = input(
            "Pegue el token de sesión copiado desde Gestor OPP (opcional, ENTER para solo log local): "
        ).strip()
    else:
        print("\n[DRY-RUN] No se grabará ninguna nota ni se enviará actualización a Gestor OPP.")

    if sync_playwright is None:
        print("[ERROR] Playwright no está instalado. Ejecute iniciar_gestor_opp.bat.")
        return

    resultados: List[Dict[str, Any]] = []
    ts_lote = timestamp_slug()
    log_path = WORK_DIRS["logs"] / f"resultado_notas_{ts_lote}.json"

    with sync_playwright() as pw:
        browser = lanzar_navegador_siaf(pw, headless=False)
        try:
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()

            print(f"\nAbriendo SIAF Web: {target_url}")
            page.goto(target_url, wait_until="domcontentloaded")
            print("\n>>> Ingrese su USUARIO, CLAVE y CAPTCHA en la ventana del navegador.")
            input(">>> Cuando haya iniciado sesión en SIAF Web, presione ENTER aquí para continuar... ")

            asegurar_modulo_pliego(page, selectores)

            for idx, nota in enumerate(notas, start=1):
                req_code = str(nota.get("numero_requerimiento") or nota.get("requerimiento_id") or f"nota_{idx}")
                rubro_cod = str(nota.get("rubro_cod") or "")
                print(f"\n[{idx}/{len(notas)}] Procesando {req_code} (Rubro {rubro_cod})...")

                registro: Dict[str, Any] = {
                    "indice": idx,
                    "dry_run": dry_run,
                    "forzar_etapa1": forzar_etapa1,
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
                    # Etapa 1 condicional
                    registro["etapa1"] = ejecutar_etapa1_clasificadores(
                        page, nota, selectores, forzar_etapa1=forzar_etapa1, dry_run=dry_run
                    )

                    # Etapa 2: Nota 003 (+ pausa antes de Verificación si hubo ajuste de saldo)
                    def _guardar_resumen_ajuste_cli(resumen: Dict[str, Any]) -> None:
                        registro["nro_nota_siaf"] = str(resumen.get("nro_nota_siaf") or "")
                        registro["resumen_ajuste"] = resumen
                        _guardar_json_log(
                            log_path,
                            {"lote": str(ruta_lote), "dry_run": dry_run, "resultados": resultados + [registro]},
                        )

                    nro_nota, info_e2 = ejecutar_etapa2_nota_modificacion(
                        page,
                        nota,
                        selectores,
                        dry_run=dry_run,
                        confirmar_continuar_ajuste=confirmar_continuar_ajuste_cli,
                        on_resumen_ajuste=_guardar_resumen_ajuste_cli,
                    )
                    registro["nro_nota_siaf"] = nro_nota
                    registro["etapa2"] = info_e2
                    registro["monto_total"] = nota.get("monto_total", registro["monto_total"])
                    if info_e2.get("resumen_ajuste") is not None:
                        registro["resumen_ajuste"] = info_e2["resumen_ajuste"]
                    if "continuar_aprobacion" in info_e2:
                        registro["continuar_aprobacion"] = bool(info_e2["continuar_aprobacion"])

                    if dry_run:
                        registro["etapa3"] = ejecutar_etapa3_aprobacion(
                            page, nota, nro_nota, selectores, dry_run=True
                        )
                        registro["etapa4"] = ejecutar_etapa4_priorizacion_pca(
                            page, nota, selectores, dry_run=True
                        )
                        registro["estado_siaf"] = "DRY_RUN_OK"
                    elif info_e2.get("continuar_aprobacion") is False:
                        registro["continuar_aprobacion"] = False
                        registro["estado_siaf"] = "REGISTRADO_SIAF"
                        registro["api_sync"] = reportar_a_gestor_opp(
                            api_url, session_token, nota, nro_nota, "REGISTRADO_SIAF"
                        )
                    else:
                        estado_final = "APROBADO_SIAF"
                        try:
                            registro["etapa3"] = ejecutar_etapa3_aprobacion(
                                page, nota, nro_nota, selectores, dry_run=False
                            )
                            registro["etapa4"] = ejecutar_etapa4_priorizacion_pca(
                                page, nota, selectores, dry_run=False
                            )
                        except Exception as exc_post:
                            estado_final = "REGISTRADO_SIAF"
                            registro["error"] = f"Registrada y verificada N° {nro_nota}, pendiente aprobación/PCA: {exc_post}"
                            shot = WORK_DIRS["logs"] / f"error_{sanitize_filename(req_code)}_post.png"
                            try:
                                page.screenshot(path=str(shot), full_page=True)
                                registro["screenshot_error"] = str(shot)
                            except Exception:
                                pass
                            print(f"  [AVISO] {registro['error']}")

                        nro_nota_pca = str((registro.get("etapa4") or {}).get("nro_nota_pca") or "").strip()
                        registro["nro_nota_pca"] = nro_nota_pca
                        registro["nro_priorizacion_pca"] = nro_nota_pca
                        registro["estado_siaf"] = estado_final
                        registro["api_sync"] = reportar_a_gestor_opp(
                            api_url,
                            session_token,
                            nota,
                            nro_nota,
                            estado_final,
                            nro_nota_pca=nro_nota_pca,
                        )
                except Exception as exc:
                    registro["error"] = str(exc)
                    shot = WORK_DIRS["logs"] / f"error_{sanitize_filename(req_code)}.png"
                    try:
                        page.screenshot(path=str(shot), full_page=True)
                        registro["screenshot_error"] = str(shot)
                    except Exception:
                        pass
                    print(f"  [ERROR] Falló {req_code}: {exc}")
                    print(f"  [LOG] Captura guardada en: {shot}")

                    resultados.append(registro)
                    _guardar_json_log(log_path, {"lote": str(ruta_lote), "dry_run": dry_run, "resultados": resultados})

                    if idx < len(notas):
                        seguir = input("  ¿Desea continuar con la siguiente nota del lote? [S/n]: ").strip().lower()
                        if seguir == "n":
                            break
                    continue

                resultados.append(registro)
                _guardar_json_log(log_path, {"lote": str(ruta_lote), "dry_run": dry_run, "resultados": resultados})
        finally:
            try:
                browser.close()
            except Exception:
                pass

    _guardar_json_log(log_path, {"lote": str(ruta_lote), "dry_run": dry_run, "resultados": resultados})
    print(f"\n[OK] Resumen guardado en: {log_path}")


# ============================================================================
# FLUJO 2: DESCARGA AUTOMÁTICA DE REPORTES SIAF
# ============================================================================

def _click_primero_generico(page: Page, candidatos: List[str], timeout_ms: int = 8000, obligatorio: bool = True) -> bool:
    for sel in candidatos:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.scroll_into_view_if_needed(timeout=3000)
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    if obligatorio:
        raise RuntimeError(f"No se encontró elemento visible entre: {candidatos}")
    return False


def descargar_reporte_siaf(
    page: Page,
    tipo: str = "G",
    anio: Optional[str] = None,
    carpeta_destino: Optional[Path] = None,
    selectores: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Descarga automáticamente ReporteGasto.xls (tipo='G') o ReporteIngreso.xls (tipo='I')
    desde SIAF Web -> Reportes -> Exportar Información Presupuestaria (opcion=16232).

    Pasos calibrados:
      1) Asegura módulo activo 'Presupuestal Pliego' (#rol = '187').
      2) Navega a Exportar Información Presupuestaria vía a[href*='opcion=16232'] (o URL directa).
      3) Selecciona #cboAnioEjecucion si se especifica (o año vigente).
      4) Selecciona #cboTipo ('G' o 'I').
      5) Captura la descarga con page.expect_download(timeout=120000) al pulsar #btnExport.
      6) Guarda con timestamp y copia a *_latest.xls en datos/reportes_siaf/marco_presupuestal/.
    """
    tipo_norm = str(tipo or "G").strip().upper()
    if tipo_norm not in ("G", "I"):
        raise ValueError(f"Tipo de reporte SIAF inválido: '{tipo}'. Usa 'G' (Gasto) o 'I' (Ingreso).")

    anio_str = str(anio or datetime.datetime.now().year).strip()
    sel_cfg = selectores if selectores is not None else cargar_selectores()
    exp_cfg = sel_cfg.get("exportar_informacion_presupuestaria") or {}
    mod_cfg = sel_cfg.get("modulo") or {}

    menu_href_sel = str(exp_cfg.get("menu_href") or "a[href*='opcion=16232']")
    menu_texto = str(exp_cfg.get("menu_texto") or "Exportar Información Presupuestaria")
    url_parcial = str(
        exp_cfg.get("url_parcial") or "privado/reportes/certificacion/informacionPresupuestaria"
    ).lstrip("/")
    cbo_anio_sel = str(exp_cfg.get("cbo_anio") or "#cboAnioEjecucion")
    cbo_tipo_sel = str(exp_cfg.get("cbo_tipo") or "#cboTipo")
    btn_export_sel = str(exp_cfg.get("btn_exportar") or "#btnExport")
    sel_rol = str(mod_cfg.get("select_rol") or "#rol")
    rol_obj = str(mod_cfg.get("rol_objetivo") or "Presupuestal Pliego")
    acord_rep_sel = str(mod_cfg.get("acordeon_reportes") or "#ui-accordion-accordion-header-2")
    url_directa = f"{SIAF_ORIGIN}/siafadmapp/{url_parcial}"

    etiqueta_tipo = "ReporteGasto" if tipo_norm == "G" else "ReporteIngreso"
    print(
        f"\n  [Reportes SIAF] Descargando {etiqueta_tipo} (tipo={tipo_norm}, año={anio_str}) "
        "desde Exportar Información Presupuestaria..."
    )

    # Cerrar cualquier modal jQuery UI residual
    try:
        if page.locator("div.ui-widget-overlay:visible").count() > 0:
            cerrar_modales_jquery_visibles(page, timeout_ms=4000)
    except Exception:
        pass

    # 1) Asegurar módulo activo 'Presupuestal Pliego' (#rol = '187')
    if page.locator(sel_rol).count() == 0:
        url_base = str(sel_cfg.get("url_base") or f"{SIAF_ORIGIN}/siafadmapp/privado/menu").strip()
        if url_base:
            page.goto(url_base, wait_until="domcontentloaded", timeout=30000)
            esperar_ajax_y_grid(page, timeout_ms=10000)

    if page.locator(sel_rol).count() > 0:
        seleccionar_combo_siaf(
            page,
            sel_rol,
            "187",
            candidatos_extra=[rol_obj],
            timeout_ms=8000,
            obligatorio=False,
        )
    asegurar_modulo_pliego(page, sel_cfg)

    # 2) Navegar a Reportes -> Exportar Información Presupuestaria
    ya_en_pantalla = False
    try:
        if (
            url_parcial.lower() in (page.url or "").lower()
            and page.locator(cbo_tipo_sel).count() > 0
            and page.locator(cbo_tipo_sel).first.is_visible()
            and page.locator(btn_export_sel).count() > 0
            and page.locator(btn_export_sel).first.is_visible()
        ):
            ya_en_pantalla = True
    except Exception:
        ya_en_pantalla = False

    if not ya_en_pantalla:
        link_loc = page.locator(menu_href_sel).first
        if link_loc.count() == 0:
            link_loc = page.locator(f"a:has-text('{menu_texto}')").first

        if link_loc.count() > 0:
            href = str(link_loc.get_attribute("href") or "").strip()
            if not link_loc.is_visible():
                # Expandir acordeón de Reportes (#ui-accordion-accordion-header-2)
                acord_loc = page.locator(acord_rep_sel).first
                if acord_loc.count() > 0:
                    try:
                        acord_cls = str(acord_loc.get_attribute("class") or "")
                        if "ui-state-active" not in acord_cls.split():
                            acord_loc.scroll_into_view_if_needed(timeout=3000)
                            acord_loc.click(timeout=6000)
                            page.wait_for_timeout(350)
                    except Exception:
                        pass

                # Expandir contenedores/submenús padre si el enlace sigue oculto
                if not link_loc.is_visible():
                    try:
                        link_loc.evaluate(
                            """el => {
                                let cur = el.parentElement;
                                while (cur && cur !== document.body) {
                                    if (cur.tagName === 'LI') {
                                        const toggle = cur.querySelector(':scope > a, :scope > span, :scope > div.hitarea');
                                        if (toggle && toggle !== el) {
                                            toggle.click();
                                        }
                                    }
                                    cur = cur.parentElement;
                                }
                            }"""
                        )
                        page.wait_for_timeout(350)
                    except Exception:
                        pass

            if link_loc.is_visible():
                print(f"  [Nav] Clic en menú Reportes -> '{menu_texto}' ({href or menu_href_sel})")
                link_loc.scroll_into_view_if_needed(timeout=3000)
                link_loc.click(timeout=10000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
                esperar_ajax_y_grid(page, timeout_ms=12000)
            elif href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                destino_url = urljoin(SIAF_ORIGIN, href)
                print(f"  [Nav] Enlace en acordeón colapsado; abriendo href: {destino_url}")
                page.goto(destino_url, wait_until="domcontentloaded", timeout=30000)
                esperar_ajax_y_grid(page, timeout_ms=12000)
            else:
                print(f"  [Nav] Abriendo URL directa: {url_directa}")
                page.goto(url_directa, wait_until="domcontentloaded", timeout=30000)
                esperar_ajax_y_grid(page, timeout_ms=12000)
        else:
            print(f"  [Nav] Enlace '{menu_href_sel}' no encontrado en menú; abriendo URL directa: {url_directa}")
            page.goto(url_directa, wait_until="domcontentloaded", timeout=30000)
            esperar_ajax_y_grid(page, timeout_ms=12000)

    # Esperar a que #cboTipo y #btnExport estén visibles
    page.locator(cbo_tipo_sel).first.wait_for(state="visible", timeout=15000)
    page.locator(btn_export_sel).first.wait_for(state="visible", timeout=15000)

    # 3) Seleccionar año en #cboAnioEjecucion
    if anio_str:
        seleccionar_combo_siaf(page, cbo_anio_sel, anio_str, obligatorio=False)

    # 4) Seleccionar tipo en #cboTipo ('G' = Gasto, 'I' = Ingreso)
    cands_tipo = ["Gasto", "GASTO"] if tipo_norm == "G" else ["Ingreso", "INGRESO"]
    seleccionar_combo_siaf(
        page,
        cbo_tipo_sel,
        tipo_norm,
        candidatos_extra=cands_tipo,
        obligatorio=True,
    )

    # 5) Capturar descarga al pulsar #btnExport (timeout 120s)
    print(f"  [Reportes SIAF] Pulsando {btn_export_sel} y esperando descarga de {etiqueta_tipo}...")
    with page.expect_download(timeout=120000) as download_info:
        page.locator(btn_export_sel).first.click(timeout=10000)

    download = download_info.value
    suggested_name = str(download.suggested_filename or f"{etiqueta_tipo}.xls").strip()
    ext = Path(suggested_name).suffix.lower() or ".xls"
    if ext not in (".xls", ".xlsx", ".csv"):
        ext = ".xls"

    # 6) Guardar en datos/reportes_siaf/marco_presupuestal/ con timestamp + copia *_latest.xls
    dest_dir = Path(carpeta_destino) if carpeta_destino is not None else WORK_DIRS["marco_presupuestal"]
    dest_dir.mkdir(parents=True, exist_ok=True)

    ts = timestamp_slug()
    nombre_archivo = f"{etiqueta_tipo}_{ts}{ext}"
    ruta_archivo = dest_dir / nombre_archivo
    ruta_latest = dest_dir / f"{etiqueta_tipo}_latest{ext}"

    download.save_as(str(ruta_archivo))
    shutil.copy2(str(ruta_archivo), str(ruta_latest))

    tamano_bytes = ruta_archivo.stat().st_size
    descargado_at = datetime.datetime.now().isoformat()

    print(
        f"  [OK][Reportes SIAF] {nombre_archivo} guardado ({tamano_bytes:,} bytes)\n"
        f"       Ruta  : {ruta_archivo}\n"
        f"       Último: {ruta_latest}"
    )

    return {
        "ok": True,
        "tipo": tipo_norm,
        "anio": anio_str,
        "ruta_archivo": str(ruta_archivo),
        "ruta_latest": str(ruta_latest),
        "nombre_archivo": nombre_archivo,
        "tamano_bytes": tamano_bytes,
        "descargado_at": descargado_at,
    }


def ejecutar_descarga_reporte_cli(
    selectores: Dict[str, Any],
    tipo: str = "G",
    anio: Optional[str] = None,
) -> Dict[str, Any]:
    """Ejecuta en modo CLI la descarga de ReporteGasto ('G') o ReporteIngreso ('I')."""
    tipo_norm = str(tipo or "G").strip().upper()
    etiqueta = "ReporteGasto" if tipo_norm == "G" else "ReporteIngreso"
    print(f"\n--- DESCARGA AUTOMÁTICA SIAF: {etiqueta} (tipo={tipo_norm}) ---")
    if sync_playwright is None:
        raise RuntimeError("Playwright no está instalado. Ejecute iniciar_gestor_opp.bat.")

    with sync_playwright() as pw:
        browser = lanzar_navegador_siaf(pw, headless=False)
        try:
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            print(f"Abriendo SIAF Web: {DEFAULT_LOGIN_URL}")
            page.goto(DEFAULT_LOGIN_URL, wait_until="domcontentloaded")
            input(">>> Inicie sesión en SIAF Web y presione ENTER para descargar el reporte... ")
            res = descargar_reporte_siaf(page, tipo=tipo_norm, anio=anio, selectores=selectores)
        finally:
            try:
                browser.close()
            except Exception:
                pass

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return res


def descargar_reporte_individual(
    page: Page,
    clave_reporte: str,
    anio: str,
    mes: str,
    selectores: Dict[str, Any],
) -> Dict[str, Any]:
    # Usar flujo calibrado Exportar Información Presupuestaria para Gasto / Marco / Ingreso
    if clave_reporte in ("reporte_marco_presupuestal", "reporte_gastos", "reporte_ingresos"):
        tipo_export = "I" if clave_reporte == "reporte_ingresos" else "G"
        carpeta_key = (
            "ingresos"
            if clave_reporte == "reporte_ingresos"
            else "marco_presupuestal"
        )
        res = descargar_reporte_siaf(
            page,
            tipo=tipo_export,
            anio=anio,
            carpeta_destino=WORK_DIRS.get(carpeta_key, WORK_DIRS["marco_presupuestal"]),
            selectores=selectores,
        )
        nombre_map = {
            "reporte_marco_presupuestal": "Marco Presupuestal (ReporteGasto)",
            "reporte_gastos": "Reporte de Gastos (ReporteGasto)",
            "reporte_ingresos": "Reporte de Ingresos (ReporteIngreso)",
        }
        return {
            "reporte": clave_reporte,
            "nombre": nombre_map.get(clave_reporte, clave_reporte),
            "archivo": res["ruta_archivo"],
            "nombre_archivo": res["nombre_archivo"],
            "tamano_bytes": res["tamano_bytes"],
            "estado": "OK",
            "descargado_at": res["descargado_at"],
        }

    reportes_map = selectores.get("reportes_siaf") or DEFAULT_REPORTES_CONFIG
    cfg = reportes_map.get(clave_reporte) or DEFAULT_REPORTES_CONFIG.get(clave_reporte)
    if not cfg:
        raise ValueError(f"Reporte no configurado: {clave_reporte}")

    nombre = cfg.get("nombre", clave_reporte)
    carpeta_key = cfg.get("carpeta", "gastos")
    carpeta_destino = WORK_DIRS.get(carpeta_key, BASE_DIR / "datos" / "reportes_siaf" / carpeta_key)
    carpeta_destino.mkdir(parents=True, exist_ok=True)

    print(f"\n  -> Descargando {nombre} (Ejercicio {anio}{f', Mes {mes}' if mes else ''})...")

    acord_rep = selectores.get("modulo", {}).get("acordeon_reportes", "#ui-accordion-accordion-header-2")
    if page.locator(acord_rep).count() > 0:
        try:
            page.locator(acord_rep).first.click(timeout=4000)
            page.wait_for_timeout(300)
        except Exception:
            pass

    for paso in cfg.get("ruta_menu") or []:
        _click_primero_generico(page, [paso], timeout_ms=8000, obligatorio=True)
        esperar_ajax_y_grid(page, timeout_ms=8000)

    for sel_a in cfg.get("filtro_anio") or []:
        if seleccionar_combo_siaf(page, sel_a, anio, obligatorio=False):
            break
    if mes:
        for sel_m in cfg.get("filtro_mes") or []:
            if seleccionar_combo_siaf(page, sel_m, mes, obligatorio=False):
                break

    _click_primero_generico(page, cfg.get("btn_consultar") or [], timeout_ms=5000, obligatorio=False)
    esperar_ajax_y_grid(page, timeout_ms=10000)

    with page.expect_download(timeout=30000) as download_info:
        _click_primero_generico(page, cfg.get("btn_exportar") or [], timeout_ms=10000, obligatorio=True)

    download = download_info.value
    suggested = sanitize_filename(download.suggested_filename or f"{clave_reporte}.xlsx")
    destino = carpeta_destino / f"{timestamp_slug()}_{suggested}"
    download.save_as(str(destino))
    print(f"  [OK] Guardado en: {destino}")

    return {
        "reporte": clave_reporte,
        "nombre": nombre,
        "archivo": str(destino),
        "estado": "OK",
        "descargado_at": datetime.datetime.now().isoformat(),
    }


def ejecutar_flujo_reportes(selectores: Dict[str, Any]) -> None:
    print("\n--- OPCIÓN 2: DESCARGAR REPORTES SIAF ---")
    print("  0) Descargar TODOS los reportes SIAF")
    for num, _, label in REPORTES_MENU:
        print(f"  {num}) {label}")
    print("  9) Volver al menú principal")

    elec = input("\nSeleccione una opción [0-4 / 9]: ").strip()
    if elec == "9" or not elec:
        return

    if elec == "0":
        seleccionados = [clave for _, clave, _ in REPORTES_MENU]
    else:
        mapa = {num: clave for num, clave, _ in REPORTES_MENU}
        if elec not in mapa:
            print("[ERROR] Opción no válida.")
            return
        seleccionados = [mapa[elec]]

    anio_default = str(datetime.datetime.now().year)
    anio = input(f"Ejercicio fiscal [{anio_default}]: ").strip() or anio_default
    mes = input("Mes SIAF (01-12, o ENTER para todos / acumulado): ").strip()
    if mes and mes.isdigit():
        mes = mes.zfill(2)

    if sync_playwright is None:
        print("[ERROR] Playwright no está instalado. Ejecute iniciar_gestor_opp.bat.")
        return

    resultados: List[Dict[str, Any]] = []
    log_path = WORK_DIRS["logs"] / f"resultado_reportes_{timestamp_slug()}.json"

    with sync_playwright() as pw:
        browser = lanzar_navegador_siaf(pw, headless=False)
        try:
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()

            print(f"\nAbriendo SIAF Web: {DEFAULT_LOGIN_URL}")
            page.goto(DEFAULT_LOGIN_URL, wait_until="domcontentloaded")
            print("\n>>> Ingrese su USUARIO, CLAVE y CAPTCHA en la ventana del navegador.")
            input(">>> Cuando haya iniciado sesión en SIAF Web, presione ENTER aquí para iniciar las descargas... ")

            asegurar_modulo_pliego(page, selectores)

            for clave in seleccionados:
                try:
                    res = descargar_reporte_individual(page, clave, anio, mes, selectores)
                    resultados.append(res)
                except Exception as exc:
                    shot = WORK_DIRS["logs"] / f"error_{sanitize_filename(clave)}_{timestamp_slug()}.png"
                    try:
                        page.screenshot(path=str(shot), full_page=True)
                    except Exception:
                        pass
                    print(f"  [ERROR] No se pudo descargar {clave}: {exc}")
                    print(f"  [LOG] Captura guardada en: {shot}")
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

    _guardar_json_log(log_path, {"anio": anio, "mes": mes, "resultados": resultados})
    print(f"\n[OK] Resumen de reportes guardado en: {log_path}")


# ============================================================================
# FLUJO 3: MODO CALIBRACIÓN DE SELECTORES (--calibrar)
# ============================================================================

DOM_EXTRACTOR_JS = """() => {
    const items = [];
    const nodes = document.querySelectorAll('a, button, input, select, textarea, [role="button"], [role="menuitem"], [role="tab"], table');
    for (const el of nodes) {
        const rect = el.getBoundingClientRect();
        const visible = rect.width > 0 && rect.height > 0;
        items.push({
            tag: el.tagName.toLowerCase(),
            type: el.getAttribute('type') || '',
            id: el.id || '',
            name: el.getAttribute('name') || '',
            role: el.getAttribute('role') || '',
            placeholder: el.getAttribute('placeholder') || '',
            aria_label: el.getAttribute('aria-label') || '',
            title: el.getAttribute('title') || '',
            onclick: el.getAttribute('onclick') || '',
            classes: (typeof el.className === 'string' ? el.className : '').trim().slice(0, 120),
            text: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
            visible: visible
        });
    }
    return items;
}"""


def volcar_dom_pantalla(page: Page, nombre_pantalla: str) -> Path:
    frames = [page.main_frame] + [fr for fr in page.frames if fr != page.main_frame]
    dump_frames: List[Dict[str, Any]] = []
    for idx, fr in enumerate(frames):
        try:
            controles = fr.evaluate(DOM_EXTRACTOR_JS)
        except Exception as exc:
            controles = [{"error": str(exc)}]
        dump_frames.append(
            {
                "frame_index": idx,
                "frame_name": fr.name,
                "frame_url": fr.url,
                "total_controles": len(controles),
                "controles": controles,
            }
        )

    out_path = (
        WORK_DIRS["logs"]
        / f"dom_dump_{sanitize_filename(nombre_pantalla)}_{timestamp_slug()}.json"
    )
    _guardar_json_log(
        out_path,
        {
            "pantalla": nombre_pantalla,
            "page_url": page.url,
            "page_title": page.title(),
            "captured_at": datetime.datetime.now().isoformat(),
            "frames": dump_frames,
        },
    )
    return out_path


def ejecutar_modo_calibracion(selectores: Dict[str, Any]) -> None:
    print("\n--- OPCIÓN 3: MODO CALIBRACIÓN DE SELECTORES (--calibrar) ---")
    if sync_playwright is None:
        print("[ERROR] Playwright no está instalado. Ejecute iniciar_gestor_opp.bat.")
        return

    pantallas_sugeridas = [
        "etapa1_clasificadores_gasto",
        "etapa2_nota_modificacion",
        "etapa3_aprobacion_nota",
        "etapa4_priorizacion_pca",
        "reporte_gastos",
        "reporte_ingresos",
        "reporte_marco_presupuestal",
        "reporte_ejecucion_ccp",
    ]

    with sync_playwright() as pw:
        browser = lanzar_navegador_siaf(pw, headless=False)
        page = browser.new_page()
        print(f"Abriendo SIAF Web: {DEFAULT_LOGIN_URL}")
        page.goto(DEFAULT_LOGIN_URL, wait_until="domcontentloaded")
        print("\n>>> Inicie sesión en SIAF Web y navegue manualmente a cada pantalla.")
        print("Pantallas sugeridas:", ", ".join(pantallas_sugeridas))

        while True:
            nombre = input("\nNombre de la pantalla a volcar (o 'salir' para terminar): ").strip()
            if not nombre or nombre.lower() in ("salir", "exit", "q", "0"):
                break
            input(f"  Coloque el navegador en '{nombre}' y presione ENTER para volcar el DOM... ")
            out_file = volcar_dom_pantalla(page, nombre)
            print(f"  [OK] Volcado DOM guardado en: {out_file}")

        browser.close()


def _guardar_json_log(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)


# ============================================================================
# MENÚ PRINCIPAL Y CLI
# ============================================================================

def mostrar_menu_principal(
    selectores: Dict[str, Any],
    dry_run: bool = False,
    forzar_etapa1: bool = False,
    lote_cli: Optional[str] = None,
) -> None:
    while True:
        print("\n" + "=" * 72)
        print("  GESTOR OPP — REGISTRO AUTOMÁTICO SIAF (CALIBRADO)")
        print("=" * 72)
        print("  1) Registrar Notas de Modificación Presupuestaria (Etapas 1-4)")
        print("  2) Simular Notas en modo --dry-run (valida grillas sin grabar)")
        print("  3) Descargar Reportes SIAF (Gastos / Ingresos / Marco / Ejecución CCP)")
        print("  4) Modo Calibración de Selectores (--calibrar)")
        print("  0) Salir")
        print("=" * 72)

        opcion = input("Seleccione una opción [0-4]: ").strip()
        if opcion == "1":
            ejecutar_flujo_notas(
                selectores,
                dry_run=dry_run,
                forzar_etapa1=forzar_etapa1,
                lote_cli=lote_cli,
            )
        elif opcion == "2":
            ejecutar_flujo_notas(
                selectores,
                dry_run=True,
                forzar_etapa1=forzar_etapa1,
                lote_cli=lote_cli,
            )
        elif opcion == "3":
            ejecutar_flujo_reportes(selectores)
        elif opcion == "4":
            ejecutar_modo_calibracion(selectores)
        elif opcion == "0":
            print("Hasta pronto.")
            break
        else:
            print("[AVISO] Opción no reconocida. Ingrese 0, 1, 2, 3 o 4.")


def main() -> int:
    asegurar_carpetas()
    parser = argparse.ArgumentParser(
        description="Gestor OPP — Aplicativo Local de Registro Automático SIAF"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Llena formularios y valida grillas jqGrid sin pulsar Grabar, Verificar ni Aprobar.",
    )
    parser.add_argument(
        "--forzar-etapa1",
        action="store_true",
        help="Fuerza la ejecución de Etapa 1 (Clasificadores de Gasto) aunque requiere_etapa1 sea false.",
    )
    parser.add_argument(
        "--calibrar",
        action="store_true",
        help="Inicia directamente el Modo Calibración de Selectores DOM.",
    )
    parser.add_argument(
        "--lote",
        type=str,
        default="",
        help="Ruta directa al archivo lote_notas_siaf.json (ejecuta el flujo de notas directamente).",
    )
    parser.add_argument(
        "--descargar-reporte-gasto",
        action="store_true",
        help="Descarga ReporteGasto.xls (tipo='G') desde Exportar Información Presupuestaria de SIAF Web.",
    )
    parser.add_argument(
        "--descargar-reporte-ingreso",
        action="store_true",
        help="Descarga ReporteIngreso.xls (tipo='I') desde Exportar Información Presupuestaria de SIAF Web.",
    )
    parser.add_argument(
        "--anio",
        type=str,
        default="",
        help="Ejercicio fiscal para descargas de reportes SIAF (por defecto el año vigente).",
    )
    args = parser.parse_args()

    try:
        selectores = cargar_selectores()
    except Exception as exc:
        print(f"[ERROR] {exc}")
        return 1

    if args.calibrar:
        ejecutar_modo_calibracion(selectores)
        return 0

    if args.descargar_reporte_gasto or args.descargar_reporte_ingreso:
        tipo_cli = "I" if (args.descargar_reporte_ingreso and not args.descargar_reporte_gasto) else "G"
        try:
            ejecutar_descarga_reporte_cli(
                selectores,
                tipo=tipo_cli,
                anio=args.anio.strip() or None,
            )
            return 0
        except Exception as exc:
            print(f"[ERROR] No se pudo descargar el reporte SIAF: {exc}")
            return 1

    if args.lote or args.dry_run or args.forzar_etapa1:
        ejecutar_flujo_notas(
            selectores,
            dry_run=args.dry_run,
            forzar_etapa1=args.forzar_etapa1,
            lote_cli=args.lote or None,
        )
        return 0

    mostrar_menu_principal(selectores)
    return 0


if __name__ == "__main__":
    sys.exit(main())
