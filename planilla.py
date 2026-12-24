"""
Planilla de ventas diarias (Google Sheets).

Anota cada venta cobrada en la pestaña del día (dd-mm-aa): Ferretería en A:F y
Frenos en H:M, desde la fila 5, con Folio, Monto total, Transferencia, Klap,
Efectivo y Documento (B/F). Nunca pisa una fila que ya tiene datos.

`plan_write` decide qué escribir y no usa red; `SheetClient` habla con Google
mediante gspread y una cuenta de servicio.
"""

from __future__ import annotations

import json
import logging
import random
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger(__name__)

TEMPLATE = "Plantilla"
HEADER_ROW = 4
FIRST_ROW = 5
LAST_ROW = 1000
HEADERS = ["folio", "monto total", "transferencia", "klap", "efectivo", "documento"]
SIDES = {"ferreter": 0, "freno": 7}          # talonario → primera columna (A o H)
METHOD_COLUMNS = {"transferencia": 2, "tarjeta": 3, "efectivo": 4}
FILL_GAP = 10       # folios intermedios que se dejan anotados sin monto, como lo hace el cajero
TIMEOUT = 20

_ID = r"[A-Za-z0-9_-]{25,}"


class SheetError(RuntimeError):
    """Problema general (sin internet, permisos, planilla cambiada): se reintenta más tarde."""


class EntryError(RuntimeError):
    """Esta venta no se puede anotar sola: la tiene que revisar una persona."""


# ── Configuración ────────────────────────────────────────────────────────────

def parse_sheet_id(text: str) -> str | None:
    """Código de la planilla desde el enlace completo o el código suelto; None si no es válido."""
    text = (text or "").strip()
    match = re.search(rf"/spreadsheets/(?:u/\d+/)?d/({_ID})", text) or re.fullmatch(rf"({_ID})", text)
    return match.group(1) if match else None


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def key_email(path: str | Path) -> str:
    """Correo de la cuenta de servicio de un archivo de clave; "" si el archivo no sirve."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data["type"] == "service_account" and data["private_key"]:
            return str(data["client_email"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ""


# ── Qué escribir (sin red) ───────────────────────────────────────────────────

def _norm(text) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).lower()
    return " ".join("".join(ch for ch in text if not unicodedata.combining(ch)).split())


def side_column(book: str) -> int:
    for word, column in SIDES.items():
        if word in _norm(book):
            return column
    raise EntryError(f"No sé en qué lado de la planilla va «{book}».")


def _number(value) -> int | None:
    """Número de una celda de folio, que puede venir como texto o como número."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdecimal() else None


def entry_row(entry: dict) -> list:
    """Las seis celdas de la venta. None = no tocar la celda."""
    folio = entry.get("folio")
    row: list = [None if folio is None else str(folio), None, None, None, None, None]
    if entry["evento"] == "nulo":
        row[1] = 0
        return row
    total = round(entry["total"])
    row[1] = total
    pays = entry["pagos"]
    for p in pays:
        column = METHOD_COLUMNS.get(p.get("clave") or "")
        if column is None:
            raise EntryError(f"El medio de pago «{p.get('medio')}» no tiene columna en la planilla.")
        row[column] = (row[column] or 0) + round(p["monto"])
    # Que el redondeo de un pago mixto no descuadre la fila.
    used = [c for c in METHOD_COLUMNS.values() if row[c] is not None]
    if used:
        biggest = max(used, key=lambda c: row[c])
        row[biggest] += total - sum(row[c] for c in used)
    row[5] = "F" if entry.get("documento") == "factura" else "B"
    return row


def _same(cells: list, row: list) -> bool:
    """True si la fila ya dice lo mismo (se escribió antes, o la anotó el cajero)."""
    amounts = [(cells[i] or 0) == (row[i] or 0) for i in range(1, 5)]
    return all(amounts) and str(cells[5] or "").strip().upper()[:1] == (row[5] or "")


def plan_write(rows: list[list], entry: dict) -> tuple[int, list[list]] | None:
    """
    `rows`: celdas de un lado de la pestaña desde la fila 5.
    Devuelve (fila inicial, filas a escribir), o None si la venta ya está anotada.
    """
    row = entry_row(entry)
    rows = [(list(r) + [""] * 6)[:6] for r in rows]
    folio = entry.get("folio")
    last = max((i for i, r in enumerate(rows) if any(c not in ("", None) for c in r)), default=-1)

    if folio is not None:
        found = [i for i, r in enumerate(rows) if _number(r[0]) == folio]
        free = [i for i in found if all(c in ("", None) for c in rows[i][1:])]
        if any(_same(rows[i], row) for i in found if i not in free):
            return None
        if free:
            return FIRST_ROW + free[0], [[None] + row[1:]]
        if found:
            raise EntryError(f"El folio {folio} ya tiene otros datos en la fila {FIRST_ROW + found[0]}.")

    new = [row]
    if folio is not None:
        top = max((n for r in rows if (n := _number(r[0])) is not None), default=None)
        if top is not None and 1 < folio - top <= FILL_GAP:
            new = [[str(n), None, None, None, None, None] for n in range(top + 1, folio)] + new
    start = FIRST_ROW + last + 1
    if start + len(new) - 1 > LAST_ROW:
        raise EntryError("No quedan filas libres en la pestaña del día.")
    return start, new


def day_title(day: date) -> str:
    return f"{day:%d-%m-%y}"


# ── Google ───────────────────────────────────────────────────────────────────

class SheetClient:
    """Una planilla, abierta con la cuenta de servicio. Se usa desde un solo hilo a la vez."""

    def __init__(self, key_path: str | Path, sheet_id: str):
        self.key_path = Path(key_path)
        self.sheet_id = sheet_id
        self._book = None

    def check(self) -> str:
        """Comprueba acceso, permiso de edición y estructura. Devuelve el nombre de la planilla."""
        def work():
            template = self._template()
            self._check_headers(template.get(f"A{HEADER_ROW}:M{HEADER_ROW}"))
            # Reescribe el mismo nombre: no cambia nada, pero falla si solo puede leer.
            self._open().batch_update({"requests": [{"updateSheetProperties": {
                "properties": {"sheetId": template.id, "title": template.title}, "fields": "title"}}]})
            return self._open().title
        return self._guard(work)

    def write(self, entry: dict) -> str:
        """Anota una venta o un recibo nulo. Se puede repetir sin duplicar si tiene folio."""
        return self._guard(lambda: self._write(entry))

    def used_folios(self, today: date) -> dict[int, list[int]]:
        """
        Folios que ya tienen monto (los nulos llevan 0) en la pestaña de hoy y en la del día
        anterior con ventas, por lado (0 = Ferretería, 7 = Frenos). Los folios escritos de
        antemano, sin monto, no cuentan. Solo lee: no crea la pestaña de hoy.
        """
        return self._guard(lambda: self._used_folios(today))

    def _used_folios(self, today: date) -> dict[int, list[int]]:
        from gspread.utils import ValueRenderOption

        days = {}
        for tab in self._open().worksheets():
            try:
                day = datetime.strptime(tab.title, "%d-%m-%y").date()
            except ValueError:
                continue
            if day <= today:
                days[day] = tab
        found: dict[int, list[int]] = {side: [] for side in SIDES.values()}
        for day in sorted(days, reverse=True)[:2]:
            cells = days[day].get(f"A{HEADER_ROW}:M{LAST_ROW}", value_render_option=ValueRenderOption.unformatted)
            self._check_headers(cells[:1])
            for row in cells[1:]:
                row = list(row) + [""] * 13
                for side, folios in found.items():
                    folio = _number(row[side])
                    if folio is not None and row[side + 1] not in ("", None):
                        folios.append(folio)
        return found

    def _write(self, entry: dict) -> str:
        from gspread.utils import ValueRenderOption, rowcol_to_a1

        side = side_column(entry["talonario"])
        entry_row(entry)   # valida antes de tocar la planilla
        tab = self._day_tab(datetime.fromisoformat(entry["ts"]).date())
        cells = tab.get(f"A{HEADER_ROW}:M{LAST_ROW}", value_render_option=ValueRenderOption.unformatted)
        self._check_headers(cells[:1])
        plan = plan_write([(list(r) + [""] * 13)[side:side + 6] for r in cells[1:]], entry)
        if plan is None:
            return f"{tab.title}: ya estaba"
        start, rows = plan
        area = f"{rowcol_to_a1(start, side + 1)}:{rowcol_to_a1(start + len(rows) - 1, side + 6)}"
        try:
            tab.update(rows, area, raw=True)
        except Exception as exc:
            if entry.get("folio") is None:
                # Sin folio no hay cómo saber si alcanzó a escribirse: no arriesgar un duplicado.
                raise EntryError("Se cortó la conexión al anotar una venta sin folio. "
                                 "Revisa si quedó en la planilla.") from exc
            raise
        return f"{tab.title}: fila {start + len(rows) - 1}"

    def _open(self):
        if self._book is None:
            import gspread
            client = gspread.service_account(
                filename=str(self.key_path), scopes=["https://www.googleapis.com/auth/spreadsheets"])
            client.set_timeout(TIMEOUT)
            self._book = client.open_by_key(self.sheet_id)
        return self._book

    def _template(self):
        tab = next((t for t in self._open().worksheets() if t.title == TEMPLATE), None)
        if tab is None:
            raise SheetError(f"La planilla no tiene la pestaña «{TEMPLATE}».")
        return tab

    def _day_tab(self, day: date):
        title = day_title(day)
        find = lambda: next((t for t in self._open().worksheets() if t.title == title), None)
        tab = find()
        if tab:
            return tab
        template = self._template()
        new_id = random.randint(1, 2**31 - 1)
        # Copia y fecha van juntas: o quedan las dos o ninguna.
        requests = [
            {"duplicateSheet": {"sourceSheetId": template.id, "insertSheetIndex": template.index + 1,
                                "newSheetId": new_id, "newSheetName": title}},
            {"updateSheetProperties": {"properties": {"sheetId": new_id, "hidden": False}, "fields": "hidden"}},
            {"updateCells": {"start": {"sheetId": new_id, "rowIndex": 0, "columnIndex": 15},
                             "rows": [{"values": [{"userEnteredValue": {
                                 "numberValue": (day - date(1899, 12, 30)).days}}]}],
                             "fields": "userEnteredValue"}},
        ]
        try:
            self._open().batch_update({"requests": requests})
        except Exception:
            tab = find()      # alguien la creó al mismo tiempo desde el menú
            if tab:
                return tab
            raise
        return find()

    @staticmethod
    def _check_headers(rows: list[list]) -> None:
        cells = (list(rows[0]) if rows else []) + [""] * 13
        for side in SIDES.values():
            if not all(_norm(c).startswith(h) for c, h in zip(cells[side:side + 6], HEADERS)):
                raise SheetError("Los encabezados de la planilla cambiaron (fila 4). No se anota nada "
                                 "hasta que vuelvan a su lugar.")

    def _guard(self, work):
        """Traduce los errores de Google a mensajes para el cajero."""
        import gspread
        import requests
        from google.auth import exceptions as auth
        try:
            return work()
        except (SheetError, EntryError):
            raise
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SheetError("Google no encuentra la planilla. Revisa el código en Configuración.") from exc
        except PermissionError as exc:
            raise SheetError(self._no_permission()) from exc
        except gspread.exceptions.APIError as exc:
            self._book = None
            code = getattr(exc.response, "status_code", 0)
            if code == 403:
                raise SheetError(self._no_permission()) from exc
            if code == 400:
                raise EntryError(f"Google rechazó la anotación: {exc}") from exc
            raise SheetError(f"Google no respondió bien (error {code}).") from exc
        except auth.RefreshError as exc:
            raise SheetError("La credencial de Google ya no sirve. Sube una nueva en Configuración.") from exc
        except (requests.exceptions.RequestException, auth.TransportError, ConnectionError, TimeoutError) as exc:
            self._book = None
            raise SheetError("Sin conexión con Google.") from exc
        except (OSError, ValueError) as exc:
            raise SheetError(f"No se pudo usar la credencial de Google: {exc}") from exc

    def _no_permission(self) -> str:
        return f"Falta compartir la planilla como Editor con {key_email(self.key_path) or 'la cuenta de Google'}."
