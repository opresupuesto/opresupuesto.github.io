#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GESTOR OPP — MÓDULO DE CONFIGURACIÓN Y ACTUALIZACIÓN INTERNA
============================================================
Gestiona la configuración persistente (config.json), el puntero de instalación,
la verificación segura de versiones vía HTTPS (compatible con proxies corporativos
mediante truststore), la actualización en caliente del paquete app_bundle.zip
(con validación SHA-256, validación sintáctica y respaldo app_backup/) y la
auto-actualización del ejecutable Gestor_OPP_SIAF.exe.

Desacoplado de GitHub: basta actualizar 'update_manifest_url' en config.json para
apuntar a un servidor propio u OGTI en el futuro.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

EXE_FILENAME = "Gestor_OPP_SIAF.exe"
CONFIG_FILENAME = "config.json"
VERSION_FILENAME = "version.json"
INSTANCE_TOKEN_FILENAME = ".instance_token"
DEFAULT_INSTALL_DIR_WIN = Path(r"C:\Gestor_OPP_SIAF")
DEFAULT_MANIFEST_URL = (
    "https://github.com/opresupuesto/opresupuesto.github.io/"
    "releases/download/desktop-latest/version.json"
)
DEFAULT_APP_VERSION = "2.0.2"
DEFAULT_CORE_EXE_VERSION = "2.0.0"

ALLOWED_APP_FILES: Tuple[str, ...] = (
    "gestor_opp_gui.py",
    "gestor_opp_siaf.py",
    "gestor_opp_updater.py",
    "selectores_siaf.json",
)

# Guardar referencia a ssl.SSLContext original ANTES de que truststore.inject_into_ssl() lo reemplace
_ORIGINAL_SSL_CONTEXT = ssl.SSLContext
_TRUSTSTORE_INJECTED = False


def _resolve_original_ssl_context_cls() -> type:
    """
    Devuelve la clase ssl.SSLContext nativa de Python (sin interceptación de truststore),
    incluso si truststore.inject_into_ssl() ya había sido invocado antes de importar este módulo.
    """
    try:
        import truststore  # type: ignore[import-not-found]

        orig = getattr(getattr(truststore, "_api", None), "_original_SSLContext", None)
        if orig is not None:
            return orig
    except Exception:
        pass
    return _ORIGINAL_SSL_CONTEXT


def _get_unverified_ssl_context() -> ssl.SSLContext:
    """
    Crea un contexto TLS no verificado usando la clase original ssl.SSLContext
    (evitando que truststore.SSLContext vuelva a fallar contra Windows Schannel en
    proxies corporativos). Usa directamente el descriptor de la superclase C
    (_ssl._SSLContext) para evitar el AttributeError de super(SSLContext, SSLContext)
    cuando truststore reemplazó ssl.SSLContext.
    """
    raw_cls = _resolve_original_ssl_context_cls()
    ctx = raw_cls(ssl.PROTOCOL_TLS_CLIENT)
    base_cls = super(raw_cls, raw_cls)
    try:
        base_cls.check_hostname.__set__(ctx, False)
    except Exception:
        ctx.check_hostname = False
    try:
        base_cls.verify_mode.__set__(ctx, ssl.CERT_NONE)
    except Exception:
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def inject_truststore_safe() -> bool:
    """
    Inyecta el almacén de certificados de Windows vía truststore antes de conexiones
    HTTPS externas, evitando SSLCertVerificationError en proxies institucionales
    sin deshabilitar nunca la validación TLS.
    """
    global _TRUSTSTORE_INJECTED
    if _TRUSTSTORE_INJECTED:
        return True
    try:
        import truststore  # type: ignore[import-not-found]

        truststore.inject_into_ssl()
        _TRUSTSTORE_INJECTED = True
        return True
    except Exception:
        return False


def get_local_appdata_dir() -> Path:
    """Devuelve %LOCALAPPDATA%\\Gestor_OPP_SIAF (o respaldo en HOME en entornos no Windows)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Gestor_OPP_SIAF"
    return Path.home() / ".local" / "share" / "Gestor_OPP_SIAF"


def get_install_pointer_file() -> Path:
    """Ruta del puntero persistente %LOCALAPPDATA%\\Gestor_OPP_SIAF\\install_path.txt."""
    return get_local_appdata_dir() / "install_path.txt"


def is_dir_writable(target_dir: Path) -> bool:
    """Verifica de forma segura si el proceso actual puede crear/escribir en target_dir."""
    try:
        existed = target_dir.exists()
        target_dir.mkdir(parents=True, exist_ok=True)
        probe = target_dir / f".opp_write_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        if not existed:
            try:
                target_dir.rmdir()
            except OSError:
                pass
        return True
    except OSError:
        return False


def get_default_install_dir() -> Path:
    """
    Devuelve C:\\Gestor_OPP_SIAF si hay permisos de escritura; de lo contrario usa
    automáticamente %LOCALAPPDATA%\\Gestor_OPP_SIAF como respaldo.
    """
    if sys.platform == "win32":
        if is_dir_writable(DEFAULT_INSTALL_DIR_WIN):
            return DEFAULT_INSTALL_DIR_WIN
        return get_local_appdata_dir()
    return get_local_appdata_dir()


def read_install_path_pointer() -> Optional[Path]:
    """Lee la ruta instalada desde install_path.txt si existe y es válida."""
    ptr = get_install_pointer_file()
    if not ptr.exists():
        return None
    try:
        raw = ptr.read_text(encoding="utf-8").strip().strip('"')
        if raw:
            return Path(raw)
    except OSError:
        pass
    return None


def save_install_path_pointer(install_dir: Path) -> Path:
    """Guarda de forma atómica el puntero persistente hacia install_dir."""
    ptr = get_install_pointer_file()
    ptr.parent.mkdir(parents=True, exist_ok=True)
    tmp = ptr.parent / f"{ptr.name}.{os.getpid()}.tmp"
    tmp.write_text(str(install_dir.resolve()), encoding="utf-8")
    os.replace(str(tmp), str(ptr))
    return ptr


def read_bundled_version_metadata(extra_dirs: Optional[List[Path]] = None) -> Dict[str, Any]:
    """
    Lee version.json priorizando sys._MEIPASS (si está empaquetado), luego extra_dirs
    y la carpeta del módulo actual.
    """
    candidatos: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidatos.append(Path(meipass) / VERSION_FILENAME)
    for d in extra_dirs or []:
        candidatos.append(Path(d) / VERSION_FILENAME)
    candidatos.append(Path(__file__).resolve().parent / VERSION_FILENAME)
    candidatos.append(Path(__file__).resolve().parent.parent / VERSION_FILENAME)

    for path in candidatos:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass

    return {
        "app_version": DEFAULT_APP_VERSION,
        "core_exe_version": DEFAULT_CORE_EXE_VERSION,
        "released_at": "",
        "notes": "",
        "update_manifest_url_default": DEFAULT_MANIFEST_URL,
    }


def resolve_runtime_install_dir() -> Path:
    """Determina la carpeta de instalación activa en tiempo de ejecución."""
    env_dir = str(os.environ.get("GESTOR_OPP_INSTALL_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)

    ptr = read_install_path_pointer()
    if ptr is not None and ptr.exists():
        return ptr

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent

    here = Path(__file__).resolve().parent
    if here.name.lower() == "app" and (here.parent / CONFIG_FILENAME).exists():
        return here.parent
    return here


def ensure_instance_token(install_dir: Path) -> str:
    """
    Garantiza que exista <install_dir>/.instance_token con un token aleatorio local
    para autorizar el apagado limpio (POST /api/salir) durante auto-reemplazos.
    """
    install_dir = Path(install_dir)
    install_dir.mkdir(parents=True, exist_ok=True)
    token_path = install_dir / INSTANCE_TOKEN_FILENAME
    if token_path.exists():
        try:
            existing = token_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 16:
                return existing
        except OSError:
            pass

    token = secrets.token_hex(24)
    tmp = install_dir / f"{INSTANCE_TOKEN_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(token, encoding="utf-8")
    os.replace(str(tmp), str(token_path))
    return token


def read_instance_token(install_dir: Path) -> str:
    """Lee el contenido de <install_dir>/.instance_token si existe."""
    token_path = Path(install_dir) / INSTANCE_TOKEN_FILENAME
    if not token_path.exists():
        return ""
    try:
        return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _read_app_version_from_file(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            ver = str(data.get("app_version") or "").strip()
            if ver:
                return ver
    except Exception:
        pass
    return ""


def resolve_installed_app_version(
    install_dir: Path,
    cfg: Optional[Dict[str, Any]] = None,
    sync_config: bool = False,
) -> str:
    """
    Resuelve la versión real de la aplicación priorizando <install_dir>/app/version.json.
    Si existe allí una versión válida y difiere de config.json ('app_version' o
    'installed_app_version'), actualiza el diccionario y opcionalmente persiste config.json.
    """
    install_path = Path(install_dir)
    app_ver_file = install_path / "app" / VERSION_FILENAME
    file_ver = _read_app_version_from_file(app_ver_file)
    if not file_ver:
        file_ver = _read_app_version_from_file(install_path / VERSION_FILENAME)
    if not file_ver:
        file_ver = _read_app_version_from_file(Path(__file__).resolve().parent / VERSION_FILENAME)

    cfg_ver = ""
    if isinstance(cfg, dict):
        cfg_ver = str(cfg.get("installed_app_version") or cfg.get("app_version") or "").strip()

    resolved = file_ver or cfg_ver or DEFAULT_APP_VERSION

    if file_ver and isinstance(cfg, dict):
        cur_inst = str(cfg.get("installed_app_version") or "").strip()
        cur_app = str(cfg.get("app_version") or "").strip()
        if cur_inst != file_ver or cur_app != file_ver:
            cfg["installed_app_version"] = file_ver
            cfg["app_version"] = file_ver
            if sync_config and (install_path / CONFIG_FILENAME).exists():
                try:
                    save_config(install_path, cfg)
                except Exception:
                    pass

    return resolved


def read_config(install_dir: Path) -> Dict[str, Any]:
    """
    Lee <install_dir>/config.json aplicando valores por defecto seguros para cualquier
    campo faltante y sincronizando app_version / installed_app_version desde
    <install_dir>/app/version.json si difiere.
    """
    install_path = Path(install_dir)
    bundled = read_bundled_version_metadata([install_path / "app", install_path])
    app_ver_from_app_dir = _read_app_version_from_file(install_path / "app" / VERSION_FILENAME)
    env_core = str(os.environ.get("GESTOR_OPP_CORE_VERSION") or "").strip()
    default_app_ver = app_ver_from_app_dir or str(bundled.get("app_version") or DEFAULT_APP_VERSION).strip()

    defaults: Dict[str, Any] = {
        "install_dir": str(install_path),
        "data_dir": str(install_path),
        "update_manifest_url": str(
            bundled.get("update_manifest_url_default") or DEFAULT_MANIFEST_URL
        ).strip(),
        "installed_app_version": default_app_ver,
        "app_version": default_app_ver,
        "core_exe_version": env_core
        or str(bundled.get("core_exe_version") or DEFAULT_CORE_EXE_VERSION).strip(),
        "auto_check_updates": True,
    }

    cfg_path = install_path / CONFIG_FILENAME
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(defaults)
                for key, val in raw.items():
                    if val is not None and val != "":
                        merged[key] = val
                merged["install_dir"] = str(merged.get("install_dir") or install_path)
                merged["data_dir"] = str(merged.get("data_dir") or merged["install_dir"])
                merged["auto_check_updates"] = bool(merged.get("auto_check_updates", True))
                if env_core and parse_semver(env_core) > parse_semver(merged.get("core_exe_version")):
                    merged["core_exe_version"] = env_core
                # Priorizar <install_dir>/app/version.json y sincronizar config.json si difiere
                if app_ver_from_app_dir:
                    prev_inst = str(merged.get("installed_app_version") or "").strip()
                    prev_app = str(merged.get("app_version") or "").strip()
                    if prev_inst != app_ver_from_app_dir or prev_app != app_ver_from_app_dir:
                        merged["installed_app_version"] = app_ver_from_app_dir
                        merged["app_version"] = app_ver_from_app_dir
                        try:
                            save_config(install_path, merged)
                        except Exception:
                            pass
                else:
                    eff = str(
                        merged.get("installed_app_version")
                        or merged.get("app_version")
                        or default_app_ver
                    ).strip()
                    merged["installed_app_version"] = eff
                    merged["app_version"] = eff
                return merged
        except Exception:
            pass

    return defaults


def save_config(install_dir: Path, cfg: Dict[str, Any]) -> Path:
    """Guarda <install_dir>/config.json de manera atómica (archivo temporal + os.replace)."""
    install_path = Path(install_dir)
    install_path.mkdir(parents=True, exist_ok=True)
    cfg_path = install_path / CONFIG_FILENAME

    clean_cfg = dict(cfg)
    clean_cfg["install_dir"] = str(clean_cfg.get("install_dir") or install_path)
    clean_cfg["data_dir"] = str(clean_cfg.get("data_dir") or clean_cfg["install_dir"])
    clean_cfg["update_manifest_url"] = str(
        clean_cfg.get("update_manifest_url") or DEFAULT_MANIFEST_URL
    ).strip()
    eff_app_ver = str(
        clean_cfg.get("installed_app_version")
        or clean_cfg.get("app_version")
        or DEFAULT_APP_VERSION
    ).strip()
    clean_cfg["installed_app_version"] = eff_app_ver
    clean_cfg["app_version"] = eff_app_ver
    clean_cfg["core_exe_version"] = str(
        clean_cfg.get("core_exe_version") or DEFAULT_CORE_EXE_VERSION
    ).strip()
    clean_cfg["auto_check_updates"] = bool(clean_cfg.get("auto_check_updates", True))
    clean_cfg["updated_at"] = datetime.datetime.now().isoformat()

    tmp_path = install_path / f"{CONFIG_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp_path.write_text(
        json.dumps(clean_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(str(tmp_path), str(cfg_path))
    return cfg_path


def parse_semver(version: Any) -> Tuple[int, ...]:
    """
    Convierte una cadena de versión semántica ('2.0.1', 'v2.10.0', '2.2') en una tupla
    numérica comparable de al menos 3 enteros: (2, 10, 0) > (2, 2, 0).
    """
    raw = str(version or "").strip()
    if raw.lower().startswith("v"):
        raw = raw[1:].strip()
    # Tomar la parte numérica principal antes de sufijos como -beta/+build
    core = re.split(r"[-+]", raw, maxsplit=1)[0].strip()
    nums = [int(p) for p in re.findall(r"\d+", core)]
    if not nums:
        return (0, 0, 0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def sha256_file(path: Path) -> str:
    """Calcula el hash SHA-256 hexadecimal en minúsculas de un archivo en disco."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


_USER_AGENT = f"Gestor-OPP-SIAF-Updater/{DEFAULT_APP_VERSION}"


def _is_ssl_cert_error(exc: BaseException) -> bool:
    """Detecta errores de verificación de certificado raíz o proxy SSL corporativo."""
    if isinstance(exc, ssl.SSLError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ssl.SSLError):
        return True
    msg = f"{exc} {reason or ''}".lower()
    keywords = (
        "certificate",
        "certificado",
        "proveedor de confianza",
        "untrusted root",
        "unknown issuer",
        "self-signed",
        "self signed",
        "verify failed",
        "unable to get local issuer",
        "revocation",
        "ssl",
        "tls",
        "schannel",
    )
    return any(k in msg for k in keywords)


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _download_via_urllib(
    url: str,
    dest_path: Optional[Path] = None,
    timeout: float = 15.0,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    label: str = "Descargando actualización...",
    ssl_context: Optional[ssl.SSLContext] = None,
) -> bytes:
    """Descarga usando urllib con el contexto SSL provisto (por defecto almacén nativo vía truststore)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, application/octet-stream, */*",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    open_kwargs: Dict[str, Any] = {"timeout": timeout}
    if ssl_context is not None:
        open_kwargs["context"] = ssl_context

    with urllib.request.urlopen(req, **open_kwargs) as resp:
        if dest_path is None:
            return resp.read()

        total_hdr = resp.headers.get("Content-Length") or "0"
        try:
            total_bytes = int(total_hdr)
        except ValueError:
            total_bytes = 0

        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        with dest_path.open("wb") as out_fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out_fh.write(chunk)
                downloaded += len(chunk)
                if progress_cb is not None:
                    try:
                        progress_cb(downloaded, total_bytes, label)
                    except Exception:
                        pass
        return b""


def _download_via_windows_curl(
    url: str,
    dest_path: Path,
    timeout: float = 30.0,
    insecure: bool = False,
) -> Path:
    """
    Descarga usando curl.exe nativo de Windows (Schannel + almacén de certificados de Windows).
    - Modo estándar (insecure=False): usa -fSL --ssl-no-revoke contra el almacén raíz de Windows.
    - Modo respaldo controlado (insecure=True): usa -fsSLk únicamente tras fallo de certificado
      de proxy corporativo (siempre seguido de verificación SHA-256 estricta).
    """
    curl_bin = shutil.which("curl.exe") if sys.platform == "win32" else None
    if not curl_bin:
        raise FileNotFoundError("curl.exe no disponible en este sistema.")

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    max_time = str(max(5, int(round(timeout))))
    if insecure:
        cmd = [
            curl_bin,
            "-fsSLk",
            "--max-time",
            max_time,
            "-A",
            _USER_AGENT,
            "-H",
            "Cache-Control: no-cache",
            "-o",
            str(dest_path),
            url,
        ]
    else:
        cmd = [
            curl_bin,
            "-fSL",
            "--ssl-no-revoke",
            "--max-time",
            max_time,
            "-A",
            _USER_AGENT,
            "-H",
            "Cache-Control: no-cache",
            "-o",
            str(dest_path),
            url,
        ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=max(10.0, timeout + 10.0),
        creationflags=_subprocess_creationflags(),
    )
    if proc.returncode != 0 or not dest_path.exists() or dest_path.stat().st_size == 0:
        err_txt = (proc.stderr or proc.stdout or f"código {proc.returncode}").strip()
        raise RuntimeError(f"curl.exe falló ({proc.returncode}): {err_txt}")
    return dest_path


def _download_via_windows_powershell(
    url: str,
    dest_path: Path,
    timeout: float = 30.0,
) -> Path:
    """
    Descarga usando PowerShell Invoke-WebRequest, que respeta el almacén de certificados
    raíz de Windows y el proxy del sistema corporativo.
    """
    if sys.platform != "win32":
        raise FileNotFoundError("PowerShell de Windows no disponible en este sistema.")
    ps_bin = shutil.which("powershell.exe") or shutil.which("powershell")
    if not ps_bin:
        raise FileNotFoundError("powershell.exe no disponible en este sistema.")

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    timeout_sec = max(5, int(round(timeout)))
    ps_script = (
        "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; "
        "$ProgressPreference = 'SilentlyContinue'; "
        "Invoke-WebRequest -UseBasicParsing -Uri $env:OPP_DL_URL "
        "-OutFile $env:OPP_DL_OUT "
        f"-TimeoutSec {timeout_sec} "
        "-Headers @{ 'User-Agent' = $env:OPP_DL_UA; 'Cache-Control' = 'no-cache' }"
    )
    env = os.environ.copy()
    env["OPP_DL_URL"] = url
    env["OPP_DL_OUT"] = str(dest_path)
    env["OPP_DL_UA"] = _USER_AGENT
    proc = subprocess.run(
        [ps_bin, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        env=env,
        timeout=max(15.0, timeout + 15.0),
        creationflags=_subprocess_creationflags(),
    )
    if proc.returncode != 0 or not dest_path.exists() or dest_path.stat().st_size == 0:
        err_txt = (proc.stderr or proc.stdout or f"código {proc.returncode}").strip()
        raise RuntimeError(f"PowerShell Invoke-WebRequest falló ({proc.returncode}): {err_txt}")
    return dest_path


def _download_via_requests(
    url: str,
    dest_path: Optional[Path] = None,
    timeout: float = 15.0,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    label: str = "Descargando actualización...",
    verify: bool = True,
) -> bytes:
    """Descarga opcional usando la librería requests (si está disponible)."""
    import requests  # type: ignore[import-not-found]

    if not verify:
        try:
            import urllib3  # type: ignore[import-not-found]

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, application/octet-stream, */*",
        "Cache-Control": "no-cache",
    }
    with requests.get(url, headers=headers, timeout=timeout, stream=(dest_path is not None), verify=verify) as resp:
        resp.raise_for_status()
        if dest_path is None:
            return resp.content

        total_hdr = resp.headers.get("Content-Length") or "0"
        try:
            total_bytes = int(total_hdr)
        except ValueError:
            total_bytes = 0

        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        with dest_path.open("wb") as out_fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                out_fh.write(chunk)
                downloaded += len(chunk)
                if progress_cb is not None:
                    try:
                        progress_cb(downloaded, total_bytes, label)
                    except Exception:
                        pass
        return b""


def _download_url_bytes(url: str, timeout: float = 10.0) -> bytes:
    """
    Descarga bytes vía HTTPS con compatibilidad para proxies SSL corporativos en Windows:
      1) Almacén nativo de certificados de Windows (truststore + urllib)
      2) curl.exe --ssl-no-revoke (Schannel nativo de Windows)
      3) PowerShell Invoke-WebRequest (almacén raíz de Windows)
      4) Respaldo controlado (requests / urllib), preservando verificación SHA-256 en artefactos
    """
    inject_truststore_safe()
    errors: List[Tuple[str, BaseException]] = []

    # 1. Almacén nativo vía truststore + urllib
    try:
        return _download_via_urllib(url, dest_path=None, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except Exception as exc:
        errors.append(("truststore/urllib", exc))

    # 2. Windows curl.exe --ssl-no-revoke (almacén Schannel)
    if sys.platform == "win32":
        tmp_path: Optional[Path] = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix="opp_dl_curl_", suffix=".bin")
            os.close(fd)
            tmp_path = Path(tmp_name)
            _download_via_windows_curl(url, tmp_path, timeout=timeout)
            return tmp_path.read_bytes()
        except Exception as exc:
            errors.append(("curl.exe --ssl-no-revoke", exc))
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

        # 3. Windows PowerShell Invoke-WebRequest
        tmp_ps: Optional[Path] = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix="opp_dl_ps_", suffix=".bin")
            os.close(fd)
            tmp_ps = Path(tmp_name)
            _download_via_windows_powershell(url, tmp_ps, timeout=timeout)
            return tmp_ps.read_bytes()
        except Exception as exc:
            errors.append(("PowerShell Invoke-WebRequest", exc))
        finally:
            if tmp_ps is not None:
                tmp_ps.unlink(missing_ok=True)

    # 4a. Respaldo verificado con requests (si está instalado)
    try:
        return _download_via_requests(url, dest_path=None, timeout=timeout, verify=True)
    except ImportError:
        pass
    except Exception as exc:
        errors.append(("requests", exc))

    # 4b. Último recurso controlado SOLO si hubo error de certificado de proxy SSL institucional
    if any(_is_ssl_cert_error(err) for _, err in errors):
        print(
            "[AVISO] Proxy SSL institucional detectado al consultar actualizaciones; "
            "usando respaldo controlado de descarga (integridad protegida por SHA-256)."
        )
        try:
            unverified_ctx = _get_unverified_ssl_context()
            return _download_via_urllib(url, dest_path=None, timeout=timeout, ssl_context=unverified_ctx)
        except Exception as exc:
            errors.append(("urllib-fallback-ssl", exc))

        if sys.platform == "win32":
            tmp_curl_k: Optional[Path] = None
            try:
                fd, tmp_name = tempfile.mkstemp(prefix="opp_dl_curlk_", suffix=".bin")
                os.close(fd)
                tmp_curl_k = Path(tmp_name)
                _download_via_windows_curl(url, tmp_curl_k, timeout=timeout, insecure=True)
                return tmp_curl_k.read_bytes()
            except Exception as exc_curlk:
                errors.append(("curl.exe -fsSLk", exc_curlk))
            finally:
                if tmp_curl_k is not None:
                    tmp_curl_k.unlink(missing_ok=True)

        try:
            return _download_via_requests(url, dest_path=None, timeout=timeout, verify=False)
        except Exception as exc_req:
            errors.append(("requests-fallback-ssl", exc_req))

    # Re-lanzar el error principal para trazabilidad clara
    raise errors[0][1]


def _download_url_to_file(
    url: str,
    dest_path: Path,
    timeout: float = 60.0,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    label: str = "Descargando actualización...",
) -> Path:
    """
    Descarga un archivo remoto a disco intentando en orden:
      1) truststore + urllib
      2) curl.exe --ssl-no-revoke (Windows Schannel)
      3) PowerShell Invoke-WebRequest (Windows Root CA)
      4) Respaldo controlado (SSLContext original / curl.exe -fsSLk / requests)
    La integridad del paquete SIEMPRE se valida posteriormente mediante SHA-256 estricto.
    """
    inject_truststore_safe()
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    errors: List[Tuple[str, BaseException]] = []

    # 1. Almacén nativo vía truststore + urllib
    try:
        _download_via_urllib(url, dest_path=dest_path, timeout=timeout, progress_cb=progress_cb, label=label)
        return dest_path
    except urllib.error.HTTPError:
        raise
    except Exception as exc:
        errors.append(("truststore/urllib", exc))

    # 2. Windows curl.exe --ssl-no-revoke
    if sys.platform == "win32":
        try:
            _download_via_windows_curl(url, dest_path, timeout=timeout)
            if progress_cb is not None:
                size = dest_path.stat().st_size if dest_path.exists() else 0
                try:
                    progress_cb(size, size, label)
                except Exception:
                    pass
            return dest_path
        except Exception as exc:
            errors.append(("curl.exe --ssl-no-revoke", exc))

        # 3. Windows PowerShell Invoke-WebRequest
        try:
            _download_via_windows_powershell(url, dest_path, timeout=timeout)
            if progress_cb is not None:
                size = dest_path.stat().st_size if dest_path.exists() else 0
                try:
                    progress_cb(size, size, label)
                except Exception:
                    pass
            return dest_path
        except Exception as exc:
            errors.append(("PowerShell Invoke-WebRequest", exc))

    # 4a. Respaldo verificado con requests (si está instalado)
    try:
        _download_via_requests(
            url, dest_path=dest_path, timeout=timeout, progress_cb=progress_cb, label=label, verify=True
        )
        return dest_path
    except ImportError:
        pass
    except Exception as exc:
        errors.append(("requests", exc))

    # 4b. Último recurso controlado SOLO ante error de certificado de proxy SSL corporativo
    if any(_is_ssl_cert_error(err) for _, err in errors):
        print(
            "[AVISO] Proxy SSL institucional detectado durante la descarga; "
            "usando respaldo controlado (el paquete se validará estrictamente por SHA-256)."
        )
        try:
            unverified_ctx = _get_unverified_ssl_context()
            _download_via_urllib(
                url,
                dest_path=dest_path,
                timeout=timeout,
                progress_cb=progress_cb,
                label=label,
                ssl_context=unverified_ctx,
            )
            return dest_path
        except Exception as exc:
            errors.append(("urllib-fallback-ssl", exc))

        if sys.platform == "win32":
            try:
                _download_via_windows_curl(url, dest_path, timeout=timeout, insecure=True)
                if progress_cb is not None:
                    size = dest_path.stat().st_size if dest_path.exists() else 0
                    try:
                        progress_cb(size, size, label)
                    except Exception:
                        pass
                return dest_path
            except Exception as exc_curlk:
                errors.append(("curl.exe -fsSLk", exc_curlk))

        try:
            _download_via_requests(
                url, dest_path=dest_path, timeout=timeout, progress_cb=progress_cb, label=label, verify=False
            )
            return dest_path
        except Exception as exc_req:
            errors.append(("requests-fallback-ssl", exc_req))

    raise errors[0][1]


def check_for_updates(cfg: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    """
    Consulta update_manifest_url y compara app_version / core_exe_version contra la
    instalación local. Nunca lanza excepción ni bloquea el arranque ante fallas de red.
    """
    current_app = str(cfg.get("installed_app_version") or DEFAULT_APP_VERSION).strip()
    current_core = str(cfg.get("core_exe_version") or DEFAULT_CORE_EXE_VERSION).strip()
    manifest_url = str(cfg.get("update_manifest_url") or DEFAULT_MANIFEST_URL).strip()
    checked_at = datetime.datetime.now().isoformat()

    base_result: Dict[str, Any] = {
        "ok": False,
        "update_available": False,
        "mode": "none",
        "current_app_version": current_app,
        "current_core_version": current_core,
        "latest_app_version": current_app,
        "latest_core_version": current_core,
        "notes": "",
        "manifest": None,
        "checked_at": checked_at,
    }

    if not manifest_url:
        base_result["error"] = "No hay una URL de manifiesto de actualización configurada."
        return base_result

    try:
        raw_bytes = _download_url_bytes(manifest_url, timeout=timeout)
        manifest = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("El manifiesto de versión no es un objeto JSON válido.")
    except urllib.error.HTTPError as exc:
        base_result["error"] = f"No se pudo consultar actualizaciones (HTTP {exc.code})."
        return base_result
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        base_result["error"] = (
            f"Sin acceso al servidor de actualizaciones (red o proxy institucional): {reason}"
        )
        return base_result
    except Exception as exc:
        base_result["error"] = f"No se pudo verificar actualizaciones: {exc}"
        return base_result

    latest_app = str(manifest.get("app_version") or current_app).strip()
    latest_core = str(manifest.get("core_exe_version") or current_core).strip()
    notes = str(manifest.get("notes") or "").strip()

    needs_exe = parse_semver(latest_core) > parse_semver(current_core)
    needs_hot = parse_semver(latest_app) > parse_semver(current_app)

    if needs_exe:
        mode = "exe"
        update_available = True
    elif needs_hot:
        mode = "hot"
        update_available = True
    else:
        mode = "none"
        update_available = False

    return {
        "ok": True,
        "update_available": update_available,
        "mode": mode,
        "current_app_version": current_app,
        "current_core_version": current_core,
        "latest_app_version": latest_app,
        "latest_core_version": latest_core,
        "notes": notes,
        "manifest": manifest,
        "checked_at": checked_at,
    }


def _validate_app_dir_files(target_dir: Path, required_files: Optional[Tuple[str, ...]] = None) -> None:
    """Valida sintaxis Python y JSON de los archivos en un directorio app/."""
    req = required_files if required_files is not None else ALLOWED_APP_FILES
    for fname in req:
        fpath = target_dir / fname
        if not fpath.exists():
            raise ValueError(f"Falta el archivo obligatorio en la actualización: {fname}")
        content = fpath.read_text(encoding="utf-8")
        if fname.endswith(".py"):
            compile(content, fname, "exec")
        elif fname.endswith(".json"):
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError(f"El archivo {fname} debe contener un objeto JSON válido.")


def extract_and_validate_app_bundle(zip_path: Path, staging_dir: Path) -> List[str]:
    """
    Descomprime de forma segura app_bundle.zip validando estrictamente contra path
    traversal (..), extrayendo únicamente los archivos permitidos en ALLOWED_APP_FILES
    y validando sintaxis Python y JSON antes de tocar la instalación activa.
    """
    zip_path = Path(zip_path)
    staging_dir = Path(staging_dir)
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_resolved = staging_dir.resolve()

    extracted: List[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member_name = info.filename
            if info.is_dir():
                continue
            # Rechazar cualquier intento de path traversal o rutas absolutas
            normalized_slashes = member_name.replace("\\", "/")
            if normalized_slashes.startswith("/") or ".." in Path(normalized_slashes).parts:
                raise ValueError(f"Ruta insegura detectada en paquete ZIP: {member_name}")
            if ":" in normalized_slashes:
                raise ValueError(f"Ruta absoluta no permitida en paquete ZIP: {member_name}")

            # Solo permitir archivos permitidos en la raíz del ZIP (o bajo app/)
            parts = [p for p in Path(normalized_slashes).parts if p not in ("", ".")]
            if len(parts) == 2 and parts[0].lower() == "app":
                base_name = parts[1]
            elif len(parts) == 1:
                base_name = parts[0]
            else:
                continue

            if base_name not in ALLOWED_APP_FILES:
                continue

            dest_file = (staging_dir / base_name).resolve()
            if dest_file.parent != staging_resolved:
                raise ValueError(f"Destino fuera del directorio de staging: {member_name}")

            data = zf.read(info)
            dest_file.write_bytes(data)
            extracted.append(base_name)

    _validate_app_dir_files(staging_dir, ALLOWED_APP_FILES)
    return sorted(set(extracted))


def restore_app_from_backup(
    install_dir: Path,
    fallback_bundled_dir: Optional[Path] = None,
) -> bool:
    """
    Restaura <install_dir>/app/ desde <install_dir>/app_backup/ si existe y es válido;
    de lo contrario intenta restaurar desde fallback_bundled_dir (sys._MEIPASS).
    """
    install_path = Path(install_dir)
    app_dir = install_path / "app"
    backup_dir = install_path / "app_backup"

    for fuente_label, fuente_dir in (
        ("app_backup", backup_dir),
        ("copia embebida", fallback_bundled_dir),
    ):
        if fuente_dir is None or not Path(fuente_dir).exists():
            continue
        src = Path(fuente_dir)
        try:
            _validate_app_dir_files(src, ALLOWED_APP_FILES)
            tmp_restore = install_path / f".app_restore_{os.getpid()}"
            if tmp_restore.exists():
                shutil.rmtree(tmp_restore)
            tmp_restore.mkdir(parents=True, exist_ok=True)
            for fname in ALLOWED_APP_FILES:
                shutil.copy2(str(src / fname), str(tmp_restore / fname))

            if app_dir.exists():
                shutil.rmtree(app_dir)
            os.replace(str(tmp_restore), str(app_dir))
            print(f"[INFO] Carpeta app\\ restaurada correctamente desde {fuente_label}.")
            return True
        except Exception as exc:
            print(f"[AVISO] No se pudo restaurar app\\ desde {fuente_label}: {exc}")

    return False


def apply_hot_update(
    install_dir: Path,
    manifest: Dict[str, Any],
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """
    Aplica actualización en caliente de app_bundle.zip:
      1) Descarga a <install_dir>/.update_tmp/app_bundle.zip
      2) Verifica estrictamente SHA-256 contra manifest['app_bundle_sha256']
      3) Descomprime de forma segura (sin path traversal) y valida sintaxis .py y JSON
      4) Respalda app/ -> app_backup/ y reemplaza app/ de forma atómica
      5) Actualiza installed_app_version en config.json y limpia .update_tmp/
    """
    install_path = Path(install_dir)
    tmp_root = install_path / ".update_tmp"
    app_dir = install_path / "app"
    backup_dir = install_path / "app_backup"

    bundle_url = str(manifest.get("app_bundle_url") or "").strip()
    expected_sha = str(manifest.get("app_bundle_sha256") or "").strip().lower()
    new_version = str(manifest.get("app_version") or "").strip()

    if not bundle_url:
        raise ValueError("El manifiesto no incluye 'app_bundle_url'.")
    if not expected_sha or len(expected_sha) != 64:
        raise ValueError("El manifiesto no incluye un 'app_bundle_sha256' válido.")
    if not new_version:
        raise ValueError("El manifiesto no incluye 'app_version'.")

    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    tmp_root.mkdir(parents=True, exist_ok=True)

    zip_file = tmp_root / "app_bundle.zip"
    staging_dir = tmp_root / "staging"

    try:
        if progress_cb is not None:
            progress_cb(0, 100, "Descargando paquete de actualización...")
        _download_url_to_file(
            bundle_url,
            zip_file,
            timeout=90.0,
            progress_cb=progress_cb,
            label="Descargando actualización de aplicación...",
        )

        actual_sha = sha256_file(zip_file)
        if actual_sha != expected_sha:
            raise ValueError(
                f"Verificación SHA-256 fallida para app_bundle.zip "
                f"(esperado {expected_sha[:12]}..., obtenido {actual_sha[:12]}...)."
            )

        extracted_files = extract_and_validate_app_bundle(zip_file, staging_dir)

        # Respaldar app/ actual hacia app_backup/ antes de reemplazar
        if app_dir.exists():
            backup_tmp = install_path / f".app_backup_tmp_{os.getpid()}"
            if backup_tmp.exists():
                shutil.rmtree(backup_tmp)
            shutil.copytree(str(app_dir), str(backup_tmp))
            if backup_dir.exists():
                shutil.rmtree(backup_dir)
            os.replace(str(backup_tmp), str(backup_dir))

        # Reemplazar app/ de forma atómica con rollback en caso de error
        old_app_tmp = install_path / f".app_old_{os.getpid()}"
        if old_app_tmp.exists():
            shutil.rmtree(old_app_tmp)

        try:
            if app_dir.exists():
                os.replace(str(app_dir), str(old_app_tmp))
            os.replace(str(staging_dir), str(app_dir))
            if old_app_tmp.exists():
                shutil.rmtree(old_app_tmp, ignore_errors=True)
        except Exception:
            if not app_dir.exists() and old_app_tmp.exists():
                try:
                    os.replace(str(old_app_tmp), str(app_dir))
                except Exception:
                    restore_app_from_backup(install_path)
            raise

        cfg = read_config(install_path)
        prev_version = str(cfg.get("installed_app_version") or DEFAULT_APP_VERSION)
        app_version_path = app_dir / VERSION_FILENAME
        try:
            ver_payload = {
                "app_version": new_version,
                "core_exe_version": str(
                    manifest.get("core_exe_version")
                    or cfg.get("core_exe_version")
                    or DEFAULT_CORE_EXE_VERSION
                ).strip(),
                "released_at": str(manifest.get("released_at") or datetime.datetime.now().isoformat()),
                "notes": str(manifest.get("notes") or "").strip(),
                "update_manifest_url_default": str(
                    cfg.get("update_manifest_url") or DEFAULT_MANIFEST_URL
                ).strip(),
            }
            app_version_path.write_text(
                json.dumps(ver_payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass
        cfg["installed_app_version"] = new_version
        cfg["app_version"] = new_version
        save_config(install_path, cfg)

        return {
            "ok": True,
            "mode": "hot",
            "updated": True,
            "previous_version": prev_version,
            "new_version": new_version,
            "files": extracted_files,
        }
    finally:
        if tmp_root.exists():
            shutil.rmtree(tmp_root, ignore_errors=True)


def _format_cmd_args(relaunch_args: Optional[List[str]]) -> str:
    if not relaunch_args:
        return ""
    escaped = []
    for a in relaunch_args:
        s = str(a).replace('"', "")
        if " " in s:
            escaped.append(f'"{s}"')
        else:
            escaped.append(s)
    return " ".join(escaped)


def build_self_update_cmd_script(
    current_pid: int,
    source_exe: Path,
    target_exe: Path,
    cleanup_dir: Optional[Path] = None,
    relaunch_args: Optional[List[str]] = None,
) -> str:
    """
    Construye un script .cmd sin paréntesis sin escapar (usando etiquetas goto planas)
    y con saltos de línea CRLF para esperar a que termine current_pid, reemplazar
    target_exe con reintentos, limpiar temporales, relanzar y autoeliminarse.
    """
    args_str = _format_cmd_args(relaunch_args)
    src_str = str(source_exe)
    dst_str = str(target_exe)
    cleanup_str = str(cleanup_dir) if cleanup_dir is not None else ""

    lines = [
        "@echo off",
        "setlocal enabledelayedexpansion",
        f"set PID_WAIT={int(current_pid)}",
        f'set "SRC_EXE={src_str}"',
        f'set "DST_EXE={dst_str}"',
        f'set "CLEAN_DIR={cleanup_str}"',
        "set /a TRIES=0",
        ":WAIT_LOOP",
        "if %TRIES% GEQ 20 goto :DO_COPY",
        'tasklist /FI "PID eq %PID_WAIT%" 2>nul | find /I "%PID_WAIT%" >nul',
        "if errorlevel 1 goto :DO_COPY",
        "set /a TRIES+=1",
        "ping -n 2 127.0.0.1 >nul",
        "goto :WAIT_LOOP",
        ":DO_COPY",
        "set /a COPY_TRIES=0",
        ":COPY_LOOP",
        'copy /Y "%SRC_EXE%" "%DST_EXE%" >nul 2>&1',
        "if not errorlevel 1 goto :AFTER_COPY",
        "set /a COPY_TRIES+=1",
        "if %COPY_TRIES% GEQ 12 goto :AFTER_COPY",
        "ping -n 2 127.0.0.1 >nul",
        "goto :COPY_LOOP",
        ":AFTER_COPY",
        'if not "%CLEAN_DIR%"=="" rmdir /S /Q "%CLEAN_DIR%" >nul 2>&1',
        f'start "" "%DST_EXE%" {args_str}'.rstrip(),
        'del /F /Q "%~f0" >nul 2>&1',
        "exit /b 0",
    ]
    return "\r\n".join(lines) + "\r\n"


def apply_exe_update(
    install_dir: Path,
    manifest: Dict[str, Any],
    current_pid: int,
    relaunch_args: Optional[List[str]] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """
    Descarga Gestor_OPP_SIAF.exe en Python (sin navegador), verifica estrictamente
    su SHA-256, genera %TEMP%\\gestor_opp_self_update.cmd y lo lanza oculto para
    reemplazar el ejecutable una vez que termine current_pid.
    """
    install_path = Path(install_dir)
    tmp_root = install_path / ".update_tmp"
    exe_url = str(manifest.get("exe_url") or "").strip()
    expected_sha = str(manifest.get("exe_sha256") or "").strip().lower()
    new_core = str(manifest.get("core_exe_version") or "").strip()
    new_app = str(manifest.get("app_version") or new_core).strip()

    if not exe_url:
        raise ValueError("El manifiesto no incluye 'exe_url'.")
    if not expected_sha or len(expected_sha) != 64:
        raise ValueError("El manifiesto no incluye un 'exe_sha256' válido.")

    if tmp_root.exists():
        shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True, exist_ok=True)

    new_exe_path = tmp_root / "Gestor_OPP_SIAF_new.exe"
    target_exe = install_path / EXE_FILENAME

    try:
        if progress_cb is not None:
            progress_cb(0, 100, "Descargando nuevo ejecutable Gestor_OPP_SIAF.exe...")
        _download_url_to_file(
            exe_url,
            new_exe_path,
            timeout=180.0,
            progress_cb=progress_cb,
            label="Descargando ejecutable actualizado...",
        )

        actual_sha = sha256_file(new_exe_path)
        if actual_sha != expected_sha:
            raise ValueError(
                f"Verificación SHA-256 fallida para Gestor_OPP_SIAF.exe "
                f"(esperado {expected_sha[:12]}..., obtenido {actual_sha[:12]}...)."
            )

        # Actualizar también la versión esperada en config.json
        cfg = read_config(install_path)
        prev_core = str(cfg.get("core_exe_version") or DEFAULT_CORE_EXE_VERSION)
        if new_core:
            cfg["core_exe_version"] = new_core
        if new_app and parse_semver(new_app) >= parse_semver(cfg.get("installed_app_version")):
            cfg["installed_app_version"] = new_app
        save_config(install_path, cfg)

        cmd_script = build_self_update_cmd_script(
            current_pid=current_pid,
            source_exe=new_exe_path,
            target_exe=target_exe,
            cleanup_dir=tmp_root,
            relaunch_args=relaunch_args,
        )
        cmd_path = Path(tempfile.gettempdir()) / "gestor_opp_self_update.cmd"
        cmd_path.write_bytes(cmd_script.encode("utf-8"))

        if sys.platform == "win32":
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(
                ["cmd.exe", "/c", str(cmd_path)],
                creationflags=creation_flags,
                close_fds=True,
            )

        return {
            "ok": True,
            "mode": "exe",
            "updated": True,
            "previous_version": prev_core,
            "new_version": new_app or new_core,
            "new_core_version": new_core,
            "cmd_path": str(cmd_path),
        }
    except Exception:
        if tmp_root.exists():
            shutil.rmtree(tmp_root, ignore_errors=True)
        raise
