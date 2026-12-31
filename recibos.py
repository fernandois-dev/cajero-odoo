"""
Correlativos de los talonarios de recibos (control interno en papel).

Cada punto de venta tiene su talonario con su propio correlativo. La app no
genera los números: los sigue. Al abrir la caja se confirma el último número
usado, en cada cobro se propone el que toca y el cajero lo compara con el papel.

Los clientes llegan a pagar en cualquier orden, así que un número adelantado es
normal: los que quedan atrás pasan a "pendientes" hasta que se cobran o se anulan.
La propuesta es siempre el siguiente al más alto ya usado.

Todo queda en un archivo local (JSON por línea) que solo crece; el estado
(último número, usados, pendientes) se arma releyéndolo al iniciar.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

# Un salto mayor que esto se toma como cambio de talonario, no como recibos perdidos.
IN_SHEET = "está anotado en la planilla"   # folio usado que alguien anotó a mano
MAX_GAP = 50
# Hasta aquí es gente en la fila; más que esto puede ser un error de tipeo y se confirma.
QUEUE_GAP = 10
# Pendientes que se conservan al abrir otro día (los más viejos son de otro talonario).
KEEP_PENDING = 200

START = "inicio"     # el cajero indicó cuál es el último número usado
SALE = "venta"       # recibo usado en un cobro
VOID = "nulo"        # recibo anulado o inutilizado
MANUAL = "a_mano"    # folio que apareció en la planilla sin pasar por la app
SHEET = "planilla"   # resultado de anotar una venta o un nulo en la planilla

# Resultados de SHEET
DONE = "ok"
REVIEW = "revisar"   # no se pudo anotar sola: la revisa una persona
SOLVED = "resuelto"  # una persona la revisó


def parse_number(text) -> int | None:
    """Número de recibo escrito por el cajero ("198.150" → 198150); None si no hay."""
    digits = "".join(ch for ch in str(text or "") if ch.isdecimal())
    return int(digits) if digits else None


def reliable_top(numbers: list[int]) -> int | None:
    """
    El folio más alto que se puede creer: con otro cerca por debajo. Uno suelto muy
    arriba es un error de tipeo o un recibo del otro talonario.
    """
    numbers = sorted(set(numbers))
    while len(numbers) > 1 and numbers[-1] - numbers[-2] > MAX_GAP:
        numbers.pop()
    return numbers[-1] if numbers else None


@dataclass
class BookState:
    last: int | None = None                             # último número usado
    used: dict[int, str] = field(default_factory=dict)  # número → en qué se usó
    pending: set[int] = field(default_factory=set)      # quedaron atrás sin cobrarse ni anularse


class ReceiptLedger:
    """Registro de recibos por talonario (uno por punto de venta)."""

    def __init__(self, path: str | os.PathLike, books: list[str]):
        self.path = Path(path)
        self.books = list(books)
        self._state: dict[str, BookState] = {}
        self._sessions: set[int] = set()
        # Planilla donde se anotan las ventas nuevas; "" = no anotar. Cada registro guarda la suya,
        # así cambiar de planilla no manda ventas viejas a la nueva.
        self.sheet_id = ""
        self._queue: dict[str, dict] = {}                 # por anotar en la planilla
        self._review: dict[str, tuple[dict, str]] = {}    # (registro, motivo)
        self._load()

    # ── Consultas ────────────────────────────────────────────────────────

    def _book(self, book: str) -> BookState:
        return self._state.setdefault(book, BookState())

    def last(self, book: str) -> int | None:
        return self._book(book).last

    def next(self, book: str) -> int | None:
        """Número que toca, o None si aún no se sabe por dónde va el talonario."""
        last = self.last(book)
        return None if last is None else last + 1

    def pending(self, book: str) -> list[int]:
        """Recibos anteriores al último usado que aún no se cobran ni se anulan."""
        return sorted(self._book(book).pending)

    def started(self, session_id: int) -> bool:
        """True si ya se confirmaron los números en esta sesión de caja."""
        return session_id in self._sessions

    def owner(self, book: str, number: int) -> str:
        """
        Talonario al que pertenece el número. A veces una venta de Ferretería sale con un
        recibo de Frenos (o al revés): ese número no debe mover el correlativo equivocado.
        """
        last = self.last(book)
        if last is not None and abs(number - last) <= MAX_GAP:
            return book
        for other in self.books:
            other_last = self.last(other)
            if other != book and other_last is not None and abs(number - other_last) <= MAX_GAP:
                return other
        return book

    def warning(self, book: str, number: int | None, past: bool = False) -> str:
        """
        Aviso si el número parece un error (repetido, lejano o vacío); "" si está bien.
        `past`: venta de un día anterior; es normal que el folio sea antiguo, que ya esté
        en la planilla o que no se sepa.
        """
        if number is None:
            return "" if past else "No ingresaste el número de recibo."
        owner = self.owner(book, number)
        state = self._book(owner)
        if number in state.used and not (past and state.used[number] == IN_SHEET):
            return f"El recibo {number} ya está registrado: {state.used[number]}."
        if owner != book:
            return f"El recibo {number} parece del talonario {owner}."
        expected = self.next(book)
        if expected is None or number == expected or number in state.pending:
            return ""
        if number < expected:
            if past:
                return ""
            return f"El recibo {number} es anterior al que toca ({expected})."
        if number - expected <= QUEUE_GAP:
            return ""
        return f"El recibo {number} está lejos del que toca ({expected})."

    def queued(self) -> list[dict]:
        """Ventas y nulos que falta anotar en la planilla, en orden."""
        return list(self._queue.values())

    def to_review(self) -> list[tuple[dict, str]]:
        return list(self._review.values())

    # ── Registro ─────────────────────────────────────────────────────────

    def start(self, numbers: dict[str, int], cashier: str, session_id: int | None = None) -> None:
        """Fija el último número usado de cada talonario (al abrir la caja o al corregirlo)."""
        for book, number in numbers.items():
            self._write({"evento": START, "talonario": book, "folio": number,
                         "cajero": cashier, "sesion_id": session_id})

    def add_from_sheet(self, book: str, numbers: list[int]) -> bool:
        """
        Suma los folios que ya tienen monto en la planilla. Los que la app no conocía los
        anotó alguien a mano: cuentan como usados. Devuelve True si había alguno nuevo.
        """
        top = reliable_top([n for n in numbers if self.owner(book, n) == book])
        changed = False
        for number in sorted(set(numbers)):
            owner = self.owner(book, number)
            if number in self._book(owner).used or (owner == book and top is not None and number > top):
                continue
            self._write({"evento": MANUAL, "talonario": book, "folio": number})
            changed = True
        return changed

    def record_sale(self, book: str, number: int | None, cashier: str, to_sheet: bool = True, **data) -> None:
        """`to_sheet=False`: el cajero la anota a mano; el folio igual queda como usado."""
        self._write({"evento": SALE, "talonario": book, "folio": number, "cajero": cashier,
                     "id": uuid.uuid4().hex, "planilla_id": self.sheet_id if to_sheet else "", **data})

    def void(self, book: str, number: int, cashier: str) -> None:
        if number in self._book(self.owner(book, number)).used:
            raise ValueError(self.warning(book, number))
        self._write({"evento": VOID, "talonario": book, "folio": number, "cajero": cashier,
                     "id": uuid.uuid4().hex, "planilla_id": self.sheet_id})

    def sheet_result(self, entry_id: str, result: str, detail: str = "") -> None:
        """Anota cómo terminó un registro en la planilla (DONE, REVIEW o SOLVED)."""
        self._write({"evento": SHEET, "id": entry_id, "estado": result, "detalle": detail})

    def _write(self, record: dict) -> None:
        record = {"ts": datetime.now().isoformat(timespec="seconds"), **record}
        self._apply(record)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:   # el registro nunca debe impedir cobrar
            log.error("No se pudo guardar el recibo: %s", exc)

    # ── Estado ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as fh:
            for raw in fh:
                try:
                    self._apply(json.loads(raw))
                except (ValueError, KeyError, TypeError):
                    log.warning("Línea ilegible en %s", self.path)

    def _apply(self, record: dict) -> None:
        if record["evento"] == SHEET:
            entry = self._queue.pop(record["id"], None)
            if record["estado"] == REVIEW and entry:
                self._review[record["id"]] = (entry, record.get("detalle") or "")
            elif record["estado"] == SOLVED:
                self._review.pop(record["id"], None)
            return
        if record.get("planilla_id"):
            self._queue[record["id"]] = record
        state = self._book(record["talonario"])
        number = record["folio"]
        if record["evento"] == START:
            state.last = number
            state.pending = {n for n in state.pending if number - KEEP_PENDING < n < number}
            if record.get("sesion_id") is not None:
                self._sessions.add(record["sesion_id"])
            return
        if number is None:
            return
        state = self._book(self.owner(record["talonario"], number))
        day = str(record.get("ts", ""))[:10]
        if record["evento"] == MANUAL:
            state.used[number] = IN_SHEET
        else:
            what = "nulo" if record["evento"] == VOID else str(record.get("pedido") or "venta")
            state.used[number] = f"{what} del {day[8:10]}/{day[5:7]}"
        state.pending.discard(number)
        # Un número anterior al más alto (cliente que pagó después) no mueve el correlativo.
        if state.last is None:
            state.last = number
        elif number > state.last:
            if number - state.last - 1 <= MAX_GAP:
                state.pending.update(n for n in range(state.last + 1, number) if n not in state.used)
            state.last = number
