"""
Actualización automática desde GitHub Releases (mismo esquema que el Gestor La Loba).

Flujo (solo en la app instalada en Windows; desde el código fuente no hace nada):
1. buscar()     consulta el último Release del repo y lo compara con la versión actual.
2. descargar()  baja el instalador (CajaOdoo-Setup-X.Y.Z.exe) a %LOCALAPPDATA%\\CajeroOdoo\\updates
                y verifica su SHA-256 si GitHub lo informa.
3. aplicar()    lanza el instalador en modo silencioso y la app se cierra; el
                instalador reemplaza el programa y vuelve a abrir la caja.

La configuración (.env) y los logs viven en otra carpeta, así que no se tocan.
Este módulo no depende de Qt: la interfaz está en caja_app.py.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import requests

log = logging.getLogger("caja.actualizador")

REPO = os.getenv("CAJA_REPO", "fernandois-dev/cajero-odoo")
# CAJA_ACTUALIZADOR_API permite probar contra otro servidor.
API_LATEST = os.getenv("CAJA_ACTUALIZADOR_API") or f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_PATTERN = re.compile(r"^CajaOdoo-Setup-.*\.exe$", re.IGNORECASE)
TIMEOUT = 10


@dataclass
class Actualizacion:
    version: str
    notas: str
    url: str
    tamano: int
    nombre: str
    sha256: str = ""
    pagina: str = ""


# ── Versiones ────────────────────────────────────────────────────────────────

def _numeros(version: str) -> tuple[int, ...]:
    base = version.strip().lstrip("vV").split("-")[0].split("+")[0]
    return tuple(int(n) for n in re.findall(r"\d+", base)) or (0,)


def es_mas_nueva(candidata: str, actual: str) -> bool:
    a, b = _numeros(candidata), _numeros(actual)
    largo = max(len(a), len(b))
    return a + (0,) * (largo - len(a)) > b + (0,) * (largo - len(b))


# ── Consulta ─────────────────────────────────────────────────────────────────

def disponible() -> bool:
    """Solo el programa instalado en Windows se actualiza solo."""
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"


def interpretar_release(datos: dict, version_actual: str) -> Actualizacion | None:
    """Convierte la respuesta de GitHub en una Actualizacion si es más nueva y trae instalador."""
    if not datos or datos.get("draft") or datos.get("prerelease"):
        return None
    version = (datos.get("tag_name") or "").lstrip("vV")
    if not version or not es_mas_nueva(version, version_actual):
        return None
    asset = next((a for a in datos.get("assets") or [] if ASSET_PATTERN.match(a.get("name", ""))), None)
    if not asset:
        log.warning("El release %s no trae instalador", version)
        return None
    digest = asset.get("digest") or ""
    return Actualizacion(
        version=version,
        notas=(datos.get("body") or "").strip(),
        url=asset["browser_download_url"],
        tamano=int(asset.get("size") or 0),
        nombre=asset["name"],
        sha256=digest.split(":", 1)[1] if digest.startswith("sha256:") else "",
        pagina=datos.get("html_url", ""),
    )


def buscar(version_actual: str) -> Actualizacion | None:
    """Devuelve la actualización disponible o None. Lanza excepción si no hay conexión."""
    resp = requests.get(API_LATEST, timeout=TIMEOUT,
                        headers={"Accept": "application/vnd.github+json",
                                 "User-Agent": "cajero-odoo-actualizador"})
    if resp.status_code == 404:   # repo sin releases todavía
        return None
    resp.raise_for_status()
    return interpretar_release(resp.json(), version_actual)


# ── Descarga ─────────────────────────────────────────────────────────────────

def descargar(act: Actualizacion, carpeta: Path, progreso=None) -> Path:
    """
    Descarga el instalador. `progreso(bajado, total)` se llama a medida que avanza.
    Verifica el SHA-256 si GitHub lo informó.
    """
    carpeta.mkdir(parents=True, exist_ok=True)
    destino = carpeta / act.nombre
    parcial = destino.with_suffix(".part")
    h = hashlib.sha256()
    bajado = 0
    with requests.get(act.url, stream=True, timeout=TIMEOUT,
                      headers={"User-Agent": "cajero-odoo-actualizador"}) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or act.tamano or 0)
        with parcial.open("wb") as fh:
            for bloque in resp.iter_content(chunk_size=256 * 1024):
                if not bloque:
                    continue
                fh.write(bloque)
                h.update(bloque)
                bajado += len(bloque)
                if progreso:
                    progreso(bajado, total)
    if act.tamano and bajado != act.tamano:
        parcial.unlink(missing_ok=True)
        raise RuntimeError("La descarga quedó incompleta. Intenta de nuevo.")
    if act.sha256 and h.hexdigest().lower() != act.sha256.lower():
        parcial.unlink(missing_ok=True)
        raise RuntimeError("El instalador descargado no coincide con el publicado (SHA-256).")
    parcial.replace(destino)
    log.info("Descargado %s (%d bytes)", destino, bajado)
    return destino


# ── Aplicar ──────────────────────────────────────────────────────────────────

def argumentos_instalador(instalador: Path) -> list[str]:
    """Instalación silenciosa de Inno Setup; el propio instalador vuelve a abrir la caja."""
    return [str(instalador), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
            "/CLOSEAPPLICATIONS", f"/LOG={instalador.with_suffix('.log')}"]


def aplicar(instalador: Path) -> None:
    """Lanza el instalador separado de la app. Después hay que cerrar la app."""
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(argumentos_instalador(instalador), creationflags=flags, close_fds=True)
    log.info("Instalador lanzado: %s", instalador)


def limpiar_descargas(carpeta: Path) -> None:
    """Borra instaladores viejos (se llama al abrir la app)."""
    if not carpeta.exists():
        return
    for f in carpeta.glob("CajaOdoo-Setup-*"):
        try:
            f.unlink()
        except OSError:
            pass
