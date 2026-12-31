"""
Lógica de la app de caja (sin interfaz gráfica).

Cobra los presupuestos/pedidos (sale.order) creados en los puntos de venta
convirtiéndolos en pos.order pagados (Odoo 17, 18 y 19) en la sesión POS abierta, con los medios
de pago reales que eligió el cajero y a nombre del usuario del cajero.

Todo lo que toca Odoo pasa por `CajaService`; los cálculos de pago y el armado
del payload son funciones puras para poder probarlas sin Odoo.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Diferencia máxima que se considera "cero" al comparar montos.
EPSILON = 0.005


# ---------------------------------------------------------------------------
# Modelos simples
# ---------------------------------------------------------------------------

@dataclass
class PaymentMethod:
    id: int
    name: str
    is_cash: bool


@dataclass
class PaymentLine:
    method_id: int
    method_name: str
    is_cash: bool
    amount: float
    reference: str = ""          # N° de voucher / transferencia (no aplica a efectivo)


@dataclass
class PaymentSummary:
    total: float
    paid: float                  # suma de lo entregado por el cliente
    remaining: float             # lo que falta por pagar (0 si está cubierto)
    change: float                # vuelto a entregar (solo efectivo)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and self.remaining <= EPSILON


# ---------------------------------------------------------------------------
# Cálculos de pago (puros)
# ---------------------------------------------------------------------------

def summarize_payments(total: float, payments: list[PaymentLine]) -> PaymentSummary:
    """
    Calcula pagado, saldo y vuelto, y valida la combinación de pagos.

    Reglas:
      - Ningún pago puede ser cero o negativo.
      - Los medios que no son efectivo no pueden superar el total
        (no se da vuelto de una tarjeta o transferencia).
      - El vuelto sale solo del efectivo y no puede superar el efectivo entregado.
    """
    errors: list[str] = []
    for p in payments:
        if p.amount <= EPSILON:
            errors.append(f"El monto de '{p.method_name}' debe ser mayor a 0.")

    paid = sum(p.amount for p in payments)
    non_cash = sum(p.amount for p in payments if not p.is_cash)
    cash = paid - non_cash

    if non_cash - total > EPSILON:
        errors.append(
            "Los pagos con tarjeta/transferencia superan el total. "
            "Solo el efectivo puede tener vuelto."
        )

    remaining = max(total - paid, 0.0)
    change = max(paid - total, 0.0)
    if change > EPSILON and change - cash > EPSILON:
        # Ya cubierto por el error anterior, pero lo dejamos explícito.
        errors.append("El vuelto no puede ser mayor al efectivo recibido.")

    return PaymentSummary(
        total=total,
        paid=paid,
        remaining=0.0 if remaining <= EPSILON else remaining,
        change=0.0 if change <= EPSILON else change,
        errors=errors,
    )


def origin_label(client_order_ref: str | bool | None, mapping: dict[str, str]) -> str:
    """Traduce la referencia de caja del punto de venta (ej. CAJA-01) a un nombre legible."""
    ref = (client_order_ref or "").strip() if isinstance(client_order_ref, str) else ""
    if not ref:
        return "Sin origen"
    return mapping.get(ref.upper(), ref)


def _norm(text) -> str:
    """Texto comparable: minúsculas, sin tildes ni espacios extra."""
    import unicodedata
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().split())


def order_origin(order: dict, mapping: dict[str, str]) -> str:
    """
    Punto de venta de origen de un pedido, según CAJA_ORIGENES.

    Prueba, en orden:
      1. la referencia de caja (client_order_ref, ej. CAJA-01) que pone pos_odoo;
      2. el vendedor (user_id) o quien lo creó (create_uid);
      3. el equipo de ventas (team_id).
    En 2 y 3 calza si el nombre es igual a la clave o a la etiqueta del mapeo
    (sin importar mayúsculas ni tildes). Así sirve "Ventas Ferreteria=Ferretería"
    o simplemente "CAJA-01=Ventas Ferreteria".
    """
    ref = order.get("client_order_ref")
    if isinstance(ref, str) and ref.strip().upper() in mapping:
        return mapping[ref.strip().upper()]

    lookup = {}
    for key, label in mapping.items():
        lookup.setdefault(_norm(key), label)
        lookup.setdefault(_norm(label), label)
    for field_name in ("user_id", "create_uid", "team_id"):
        value = order.get(field_name)
        if isinstance(value, (list, tuple)) and len(value) > 1:
            label = lookup.get(_norm(value[1]))
            if label:
                return label

    return origin_label(ref, mapping)


def sort_pending(orders: list[dict]) -> list[dict]:
    """Más recientes primero, por fecha de creación (o fecha del pedido si falta)."""
    return sorted(orders, key=lambda o: str(o.get("create_date") or o.get("date_order") or ""),
                  reverse=True)


def format_qty(qty: float) -> str:
    """Cantidad legible: 3 → "3", 1.5 → "1,5", 0.25 → "0,25"."""
    text = f"{qty:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


@dataclass
class DisplayLine:
    qty: str
    name: str
    total: float


def display_lines(sale_lines: list[dict]) -> list[DisplayLine]:
    """Líneas del pedido para mostrar al cajero: cantidad, producto y total con impuestos."""
    out = []
    for line in sale_lines:
        product = line.get("product_id")
        name = product[1] if product else (line.get("name") or "").split("\n")[0]
        out.append(DisplayLine(format_qty(line.get("product_uom_qty") or 0), name,
                               line.get("price_total") or 0.0))
    return out


def parse_origin_mapping(raw: str) -> dict[str, str]:
    """
    Lee el mapeo de cajas de los puntos de venta desde el .env.
    Formato: "CAJA-01=Ferretería,CAJA-02=Frenos"
    """
    mapping: dict[str, str] = {}
    for chunk in (raw or "").split(","):
        if "=" in chunk:
            key, value = chunk.split("=", 1)
            if key.strip() and value.strip():
                mapping[key.strip().upper()] = value.strip()
    return mapping


# ---------------------------------------------------------------------------
# Payload del pedido POS (Odoo 17: create_from_ui · Odoo 18+: sync_from_ui)
# ---------------------------------------------------------------------------

API_LEGACY = "create_from_ui"   # Odoo 17
API_SYNC = "sync_from_ui"       # Odoo 18, saas-18.x, 19 y posteriores


def pos_api_for_version(server_version: str) -> str:
    """Elige la API del POS según la versión de Odoo ('17.0', 'saas~18.4+e', '19.0'...)."""
    import re
    m = re.search(r"(\d+)", server_version or "")
    major = int(m.group(1)) if m else 17
    return API_SYNC if major >= 18 else API_LEGACY


# Cliente genérico de la localización chilena para ventas sin identificar.
ANONYMOUS_VAT = "666666666"
ANONYMOUS_NAME = "consumidor final anonimo"


def is_anonymous_partner(name: str | None, vat: str | None = None) -> bool:
    """True si el cliente es el "Consumidor Final Anónimo" de Odoo (por RUT o por nombre)."""
    digits = "".join(c for c in (vat or "").upper() if c.isdigit() or c == "K")
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return digits == ANONYMOUS_VAT or ANONYMOUS_NAME in plain


def net_payments(total: float, payments: list[PaymentLine]) -> list[PaymentLine]:
    """
    Pagos tal como se registran en Odoo: al efectivo se le descuenta el vuelto,
    así queda registrado solo lo que realmente entra a caja.

    Se hace así (y no con `amount_return`) porque el signo de `amount_return`
    cambió entre versiones de Odoo (positivo en 17/18, negativo en 19). El monto
    entregado y el vuelto quedan en el log de auditoría local.
    """
    change = summarize_payments(total, payments).change
    out = [PaymentLine(**asdict(p)) for p in payments]
    for p in reversed(out):            # el vuelto sale del último efectivo ingresado
        if change <= EPSILON:
            break
        if p.is_cash:
            taken = min(p.amount, change)
            p.amount -= taken
            change -= taken
    return [p for p in out if p.amount > EPSILON]


def build_pos_payload(
    sale_order: dict,
    sale_lines: list[dict],
    session_id: int,
    cashier_uid: int,
    payments: list[PaymentLine],
    to_invoice: bool,
    now: datetime | None = None,
    api: str = API_LEGACY,
) -> dict:
    """
    Arma el pedido POS igual que el frontend de Odoo.

    - Un pago por cada medio real (efectivo neto del vuelto).
    - `user_id` es el cajero que cobró: queda registrado en el pedido POS.
    - Cada línea queda enlazada a la línea del pedido de venta de origen.
    - `sale_lines` deben traer los impuestos en la clave `tax_ids`.
    """
    now = now or datetime.now(timezone.utc)
    pay_date = now.strftime("%Y-%m-%d %H:%M:%S")

    summary = summarize_payments(sale_order["amount_total"], payments)
    if not summary.ok:
        raise ValueError("; ".join(summary.errors) or "El pago no cubre el total.")

    amount_total = sale_order["amount_total"]
    amount_tax = round(sum((l["price_total"] - l["price_subtotal"]) for l in sale_lines), 2)
    registered = net_payments(amount_total, payments)
    partner = sale_order.get("partner_id")
    partner_id = partner[0] if partner else False

    lines = []
    for line in sale_lines:
        product = line.get("product_id")
        if not product:
            continue
        vals = {
            "product_id": product[0],
            "qty": line["product_uom_qty"],
            "price_unit": line["price_unit"],
            "discount": line.get("discount", 0.0),
            "price_subtotal": line["price_subtotal"],
            "price_subtotal_incl": line["price_total"],
            "tax_ids": [[6, False, line.get("tax_ids", [])]],
        }
        if api == API_SYNC:
            vals.update({
                "full_product_name": product[1],
                "uuid": str(uuid.uuid4()),
                "sale_order_origin_id": sale_order["id"],
                "sale_order_line_id": line["id"],
            })
        else:
            vals.update({
                "pack_lot_ids": [],
                "sale_order_origin_id": {"id": sale_order["id"]},
                "sale_order_line_id": {"id": line["id"]},
            })
        lines.append([0, 0, vals])

    pays = []
    for p in registered:
        vals = {"payment_method_id": p.method_id, "amount": p.amount}
        if p.reference and not p.is_cash:
            vals["transaction_id"] = p.reference.strip()
        if api == API_SYNC:
            vals["payment_date"] = pay_date
        else:
            vals["name"] = pay_date
        pays.append([0, 0, vals])

    if api == API_SYNC:
        return {
            "uuid": str(uuid.uuid4()),
            "session_id": session_id,
            "partner_id": partner_id,
            "user_id": cashier_uid,
            "date_order": pay_date,
            "amount_paid": amount_total,
            "amount_total": amount_total,
            "amount_tax": amount_tax,
            "amount_return": 0.0,
            "to_invoice": bool(to_invoice),
            "lines": lines,
            "payment_ids": pays,
        }

    now_iso = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {
        "name": f"Caja {uuid.uuid4()}",
        "pos_session_id": session_id,
        "partner_id": partner_id,
        "user_id": cashier_uid,
        "uid": str(uuid.uuid4()),
        "sequence_number": int(now.timestamp()),
        "creation_date": now_iso,
        "date_order": now_iso,
        "fiscal_position_id": False,
        "amount_paid": amount_total,
        "amount_total": amount_total,
        "amount_tax": amount_tax,
        "amount_return": 0.0,
        "to_invoice": bool(to_invoice),
        "lines": lines,
        "statement_ids": pays,
    }


def parse_pos_result(result, api: str) -> dict:
    """Normaliza la respuesta de Odoo a {'id', 'pos_reference'}."""
    if api == API_SYNC:
        rows = (result or {}).get("pos.order") or [] if isinstance(result, dict) else []
    else:
        rows = result or []
    row = rows[0] if rows else {}
    return {"id": row.get("id"), "pos_reference": row.get("pos_reference") or row.get("name")}


# ---------------------------------------------------------------------------
# Registro de auditoría local
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Sesión POS: apertura, cierre y arqueo
# ---------------------------------------------------------------------------

# Estados de una sesión que todavía no se ha cerrado.
LIVE_SESSION_STATES = ("opening_control", "opened", "closing_control")


def _clp(value: float) -> str:
    return "$" + f"{value:,.0f}".replace(",", ".")


def session_local_start(session: dict) -> datetime | None:
    """Fecha y hora local en que se abrió la sesión (Odoo la guarda en UTC)."""
    raw = session.get("start_at")
    if not raw:
        return None
    start = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return start.astimezone().replace(tzinfo=None)


def order_created_utc(order: dict) -> datetime | None:
    """Fecha y hora (UTC) en que el vendedor creó el pedido."""
    raw = order.get("create_date")
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def past_sale_date(order: dict, today=None) -> datetime | None:
    """Fecha y hora local del pedido si es de un día anterior; None si es de hoy."""
    created = order_created_utc(order)
    if not created:
        return None
    local = created.astimezone().replace(tzinfo=None)
    return local if local.date() < (today or datetime.now().date()) else None


def session_needs_closing(session: dict | None, today=None) -> bool:
    """
    True si la sesión quedó pendiente de un día anterior (no se cerró al
    terminar la jornada) o quedó a medio cerrar.
    """
    if not session:
        return False
    if session.get("state") == "closing_control":
        return True
    start = session_local_start(session)
    today = today or datetime.now().date()
    return bool(start and start.date() < today)


@dataclass
class ClosingSummary:
    """Resumen para el arqueo, a partir de pos.session.get_closing_control_data."""
    orders_count: int = 0
    orders_amount: float = 0.0
    has_cash: bool = False
    cash_method: str = "Efectivo"
    cash_opening: float = 0.0       # fondo inicial
    cash_payments: float = 0.0      # cobros en efectivo (ya netos del vuelto)
    cash_moves: float = 0.0         # ingresos/retiros de efectivo hechos en Odoo
    expected_cash: float = 0.0      # lo que debería haber en la caja
    other_methods: list = field(default_factory=list)   # [{"name", "amount", "count"}]
    moves: list = field(default_factory=list)           # [{"name", "amount"}] entradas/salidas de efectivo

    def difference(self, counted: float) -> float:
        """Positivo = sobra efectivo; negativo = falta."""
        return round(counted - self.expected_cash, 2)


def parse_closing_data(data: dict) -> ClosingSummary:
    """Odoo 17 usa 'other_payment_methods'; 18+ 'non_cash_payment_methods'."""
    orders = data.get("orders_details") or {}
    cash = data.get("default_cash_details") or {}
    others = data.get("non_cash_payment_methods") or data.get("other_payment_methods") or []
    return ClosingSummary(
        orders_count=int(orders.get("quantity") or 0),
        orders_amount=float(orders.get("amount") or 0),
        has_cash=bool(cash),
        cash_method=cash.get("name") or "Efectivo",
        cash_opening=float(cash.get("opening") or 0),
        cash_payments=float(cash.get("payment_amount") or 0),
        cash_moves=float(sum(m.get("amount") or 0 for m in cash.get("moves") or [])),
        moves=[{"name": m.get("name") or "", "amount": float(m.get("amount") or 0)} for m in cash.get("moves") or []],
        expected_cash=float(cash.get("amount") or 0),
        other_methods=[
            {"name": m.get("name") or "", "amount": float(m.get("amount") or 0), "count": int(m.get("number") or 0)}
            for m in others if (m.get("type") or "") != "pay_later"
        ],
    )


EXPENSE_LABEL = "Gasto menor"
CANCEL_LABEL = "Anula gasto"
LEGACY_DIRECT = "*"   # cuenta de gastos configurada (gastos de la 0.1.3)
_MOVE_RE = re.compile(
    r"^.*?-(?P<kind>Gasto menor|Anula gasto)(?: (?P<account>\S+))?-"
    r"(?:#(?P<tag>[0-9a-f]{5}) )?(?P<transit>Gasto menor: )?(?P<desc>.*)$"
)


@dataclass
class Expense:
    tag: str             # código corto que une el gasto con su anulación
    description: str     # "bolsas (ana)"
    amount: float        # positivo
    account: str = ""    # código de cuenta si se contabilizó directo
    cancelled: bool = False


def parse_expenses(moves: list[dict]) -> list[Expense]:
    """Arma la lista de gastos menores a partir de los movimientos de efectivo de la sesión."""
    expenses: list[Expense] = []
    cancels: list[tuple[str, str]] = []
    for mv in moves:
        m = _MOVE_RE.match(mv.get("name") or "")
        if not m:
            continue
        desc = m["desc"].strip()
        if m["kind"] == CANCEL_LABEL:
            cancels.append((m["tag"] or "", desc))
        elif (mv.get("amount") or 0) < 0:
            account = m["account"] or ""
            if not m["tag"] and not account and not m["transit"]:
                account = LEGACY_DIRECT   # 0.1.3: contabilizado directo sin anotar la cuenta en la glosa
            expenses.append(Expense(m["tag"] or "", desc, abs(float(mv["amount"])), account))
    for tag, desc in cancels:
        for e in expenses:
            if not e.cancelled and ((tag and e.tag == tag) or (not tag and desc.startswith(e.description))):
                e.cancelled = True
                break
    return expenses


def needs_opening_cash(session: dict | None, summary: "ClosingSummary") -> bool:
    """La sesión está abierta, maneja efectivo y no tiene fondo inicial ni ingresos de efectivo."""
    return bool(session and session.get("state") == "opened" and summary.has_cash
                and abs(summary.cash_opening) < 1 and abs(summary.cash_moves) < 1)


def closing_note(cashier: str, summary: ClosingSummary, counted: float, notes: str = "") -> str:
    """Texto que queda en las notas de cierre de la sesión en Odoo."""
    diff = summary.difference(counted)
    lines = [
        f"Cierre desde la app Caja por {cashier}.",
        f"Efectivo contado: {_clp(counted)} · esperado: {_clp(summary.expected_cash)} · "
        f"diferencia: {'+' if diff > 0 else ''}{_clp(diff) if diff >= 0 else '-' + _clp(-diff)}",
    ]
    if notes.strip():
        lines.append(notes.strip())
    return "\n".join(lines)


def _odoo_result_error(result) -> str | None:
    """Los métodos *_from_ui devuelven {'successful': False, 'message': ...} si no pueden."""
    if isinstance(result, dict) and result.get("successful") is False:
        msg = result.get("message") or "Odoo no dejó cerrar la sesión."
        if "draft" in msg.lower():
            msg = "Hay pedidos POS en borrador en la sesión. Págalos o elimínalos en Odoo y vuelve a intentar."
        return msg
    return None


class AuditLog:
    """
    Registro local (JSON por línea) de cada intento de cobro, exitoso o no.
    Complementa lo que queda en Odoo: sirve para revisar errores y reintentos.
    """

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def write(self, event: str, **data) -> None:
        record = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, **data}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:  # el log nunca debe impedir cobrar
            log.error("No se pudo escribir el log de auditoría: %s", exc)

    def read_today(self) -> list[dict]:
        if not self.path.exists():
            return []
        today = datetime.now().date().isoformat()
        out = []
        with self.path.open(encoding="utf-8") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if str(rec.get("ts", "")).startswith(today):
                    out.append(rec)
        return out


# ---------------------------------------------------------------------------
# Servicio contra Odoo
# ---------------------------------------------------------------------------

class AlreadyPaidError(RuntimeError):
    pass


class CajaService:
    """Operaciones de la caja contra Odoo. `rpc` es un `OdooRPC` autenticado."""

    ORDER_FIELDS = [
        "id", "name", "amount_total", "partner_id", "date_order", "create_date",
        "client_order_ref", "user_id", "create_uid", "team_id", "state",
    ]

    def __init__(self, rpc, audit: AuditLog, origin_mapping: dict[str, str]):
        self.rpc = rpc
        self.audit = audit
        self.origin_mapping = origin_mapping
        self._tax_field: str | None = None
        self._api: str | None = None
        self.server_version = ""

    # ── Compatibilidad entre versiones de Odoo ───────────────────────────

    def detect_version(self) -> str:
        """Lee la versión de Odoo y decide qué API del POS usar."""
        if self._api is None:
            try:
                info = self.rpc.version_info()
                self.server_version = str(info.get("server_version", ""))
            except Exception as exc:
                log.warning("No se pudo leer la versión de Odoo: %s", exc)
            self._api = pos_api_for_version(self.server_version)
            log.info("Odoo %s  ->  API POS %s", self.server_version or "?", self._api)
        return self._api

    def tax_field(self) -> str:
        """Odoo 17/18 usa `tax_id` en sale.order.line; desde saas-18.2 es `tax_ids`."""
        if self._tax_field is None:
            fields = self.rpc.execute("sale.order.line", "fields_get", [["tax_id", "tax_ids"]],
                                      {"attributes": ["type"]})
            self._tax_field = "tax_ids" if "tax_ids" in fields else "tax_id"
        return self._tax_field

    # ── Sesión y medios de pago ──────────────────────────────────────────

    def get_open_session(self, config_name: str = "") -> dict:
        domain = [("state", "=", "opened")]
        if config_name:
            domain.append(("config_id.name", "ilike", config_name))
        sessions = self.rpc.search_read(
            "pos.session", domain, ["id", "name", "config_id", "payment_method_ids"],
        )
        if not sessions:
            raise RuntimeError(
                "No hay una sesión de Punto de Venta abierta en Odoo.\n"
                "Abre la sesión de la caja en Odoo > Punto de Venta y vuelve a intentar."
            )
        return sessions[0]

    def get_payment_methods(self, session: dict) -> list[PaymentMethod]:
        ids = session.get("payment_method_ids") or []
        if not ids:
            raise RuntimeError("La sesión POS no tiene medios de pago configurados.")
        rows = self.rpc.read("pos.payment.method", ids, ["id", "name", "is_cash_count"])
        return [PaymentMethod(r["id"], r["name"], bool(r.get("is_cash_count"))) for r in rows]

    # ── Cola de pendientes ───────────────────────────────────────────────

    def list_pending(self) -> list[dict]:
        """
        Pedidos de los puntos de venta que falta cobrar:
          - confirmados y por facturar, o
          - presupuestos en borrador con total > 0.
        Excluye los que ya tienen un pedido POS asociado (ya cobrados).
        """
        confirmed = self.rpc.search_read(
            "sale.order",
            [("state", "=", "sale"), ("invoice_status", "=", "to invoice")],
            self.ORDER_FIELDS, order="create_date desc",
        )
        drafts = self.rpc.search_read(
            "sale.order",
            [("state", "=", "draft"), ("amount_total", ">", 0)],
            self.ORDER_FIELDS, order="create_date desc",
        )
        orders = sort_pending(confirmed + drafts)
        if not orders:
            return []

        paid_ids = self._orders_with_pos_lines([o["id"] for o in orders])
        pending = [o for o in orders if o["id"] not in paid_ids]
        for o in pending:
            o["origin"] = order_origin(o, self.origin_mapping)
        return pending

    def _orders_with_pos_lines(self, order_ids: list[int]) -> set[int]:
        if not order_ids:
            return set()
        rows = self.rpc.search_read(
            "pos.order.line",
            [("sale_order_origin_id", "in", order_ids)],
            ["sale_order_origin_id"],
        )
        return {r["sale_order_origin_id"][0] for r in rows if r.get("sale_order_origin_id")}

    def get_order_lines(self, order_id: int) -> list[dict]:
        """Líneas con producto. Los impuestos vienen siempre en la clave `tax_ids`."""
        tax = self.tax_field()
        rows = self.rpc.search_read(
            "sale.order.line",
            [("order_id", "=", order_id), ("display_type", "=", False)],
            ["id", "product_id", "name", "product_uom_qty", "price_unit",
             "price_subtotal", "price_total", "discount", tax],
        )
        for r in rows:
            r["tax_ids"] = r.pop(tax, []) or []
        return rows

    def partner_vat(self, partner_id: int) -> str:
        rows = self.rpc.read("res.partner", [partner_id], ["vat"])
        return (rows[0].get("vat") or "") if rows else ""

    # ── Cobro ────────────────────────────────────────────────────────────

    def charge(
        self,
        order_id: int,
        session: dict,
        payments: list[PaymentLine],
        to_invoice: bool,
        cashier_name: str,
        receipt: int | None = None,
        on_sale_date: bool = False,
    ) -> dict:
        """
        Cobra un pedido. Vuelve a leerlo desde Odoo justo antes de cobrar
        para no usar datos viejos ni cobrar dos veces.
        `receipt` es el número del recibo en papel: solo queda en la auditoría.
        `on_sale_date`: la venta se pagó el día en que se hizo el pedido y no se cobró en
        Odoo ese día; el pedido POS y sus pagos quedan con la fecha del pedido.
        Devuelve {'id', 'pos_reference'} del pedido POS creado.
        """
        orders = self.rpc.read("sale.order", [order_id], self.ORDER_FIELDS)
        if not orders:
            raise RuntimeError("El pedido ya no existe en Odoo.")
        order = orders[0]
        base = {
            "cajero": cashier_name,
            "cajero_uid": self.rpc.uid,
            "pedido": order["name"],
            "origen": order_origin(order, self.origin_mapping),
            "total": order["amount_total"],
            "documento": "factura" if to_invoice else "boleta",
            "pagos": [asdict(p) for p in payments],
            "recibo": receipt,
        }
        paid_at = None
        if on_sale_date:
            paid_at = order_created_utc(order)
            base["fecha_venta"] = str(order.get("create_date") or "")

        try:
            if on_sale_date and not paid_at:
                raise RuntimeError("El pedido no tiene fecha de creación: no se puede cobrar con la fecha de la venta.")
            if order["state"] not in ("draft", "sent", "sale"):
                raise RuntimeError(f"El pedido está en estado '{order['state']}', no se puede cobrar.")
            if self._orders_with_pos_lines([order_id]):
                raise AlreadyPaidError(f"{order['name']} ya fue cobrado en el POS.")
            partner_id, partner_name = order.get("partner_id") or (False, "")
            vat = ""
            if to_invoice:
                vat = self.partner_vat(partner_id) if partner_id else ""
                if not vat:
                    raise RuntimeError(
                        "Para factura el cliente del pedido debe tener RUT. "
                        "Corrige el cliente en Odoo o emite boleta."
                    )

            lines = self.get_order_lines(order_id)
            if not lines:
                raise RuntimeError("El pedido no tiene líneas de producto.")

            api = self.detect_version()
            payload = build_pos_payload(
                order, lines, session["id"], self.rpc.uid, payments, to_invoice, now=paid_at, api=api,
            )
            # Al facturar, Odoo genera el PDF y lo envía al correo del cliente. Con el
            # cliente anónimo no hay a quién enviarlo: se omite ese paso (la factura se
            # emite igual y el PDF se puede imprimir después desde Odoo).
            kwargs = {}
            if is_anonymous_partner(partner_name, vat):
                kwargs = {"context": {"generate_pdf": False}}
            if api == API_SYNC:
                result = self.rpc.execute("pos.order", "sync_from_ui", [[payload]], kwargs)
            else:
                result = self.rpc.execute(
                    "pos.order", "create_from_ui",
                    [[{"data": payload, "to_invoice": bool(to_invoice)}]],
                    kwargs,
                )
            created = parse_pos_result(result, api)
            summary = summarize_payments(order["amount_total"], payments)
            self.audit.write(
                "cobro_ok", **base,
                vuelto=summary.change,
                pos_order_id=created.get("id"),
                pos_reference=created.get("pos_reference"),
                odoo=self.server_version,
                sesion=session.get("name"),
            )
            return created
        except Exception as exc:
            self.audit.write("cobro_error", **base, error=str(exc))
            raise

    # ── Anulación ────────────────────────────────────────────────────────

    def cancel(self, order_id: int, cashier_name: str) -> None:
        """
        Anula (cancela) un pedido que el cliente no pagó.
        Se niega si ya fue cobrado. Deja nota en el historial del pedido en Odoo
        y un registro en el log local.
        """
        orders = self.rpc.read("sale.order", [order_id], self.ORDER_FIELDS)
        if not orders:
            raise RuntimeError("El pedido ya no existe en Odoo.")
        order = orders[0]
        base = {
            "cajero": cashier_name,
            "cajero_uid": self.rpc.uid,
            "pedido": order["name"],
            "origen": order_origin(order, self.origin_mapping),
            "total": order["amount_total"],
        }
        try:
            if order["state"] == "cancel":
                raise RuntimeError(f"{order['name']} ya estaba anulado.")
            if order["state"] not in ("draft", "sent", "sale"):
                raise RuntimeError(f"El pedido está en estado '{order['state']}', no se puede anular.")
            if self._orders_with_pos_lines([order_id]):
                raise AlreadyPaidError(f"{order['name']} ya fue cobrado; no se puede anular desde la caja.")

            # disable_cancel_warning: en Odoo 17 evita el asistente de "enviar correo de cancelación".
            self.rpc.execute("sale.order", "action_cancel", [[order_id]],
                             {"context": {"disable_cancel_warning": True}})
            state = self.rpc.read("sale.order", [order_id], ["state"])[0]["state"]
            if state != "cancel":
                raise RuntimeError("Odoo no dejó anular el pedido. Revísalo en Odoo > Ventas.")

            try:
                self.rpc.execute("sale.order", "message_post", [[order_id]],
                                 {"body": f"Anulado desde la caja por {cashier_name}."})
            except Exception as exc:  # la nota es un extra: no debe revertir la anulación
                log.warning("No se pudo dejar la nota de anulación en Odoo: %s", exc)

            self.audit.write("anulado", **base)
        except Exception as exc:
            self.audit.write("anulado_error", **base, error=str(exc))
            raise


    # ── Sesión: buscar, abrir y cerrar ───────────────────────────────────

    SESSION_FIELDS = ["id", "name", "state", "start_at", "config_id", "payment_method_ids",
                      "cash_register_balance_start", "cash_register_balance_end_real"]

    def _session_domain(self, config_name: str) -> list:
        return [("config_id.name", "ilike", config_name)] if config_name else []

    def find_session(self, config_name: str = "") -> dict | None:
        """La sesión de la caja que aún no se cierra (abierta, por abrir o a medio cerrar)."""
        rows = self.rpc.search_read(
            "pos.session",
            [("state", "in", list(LIVE_SESSION_STATES)), ("rescue", "=", False)]
            + self._session_domain(config_name),
            self.SESSION_FIELDS, order="id desc", limit=1,
        )
        return rows[0] if rows else None

    def last_session(self, config_name: str = "") -> dict | None:
        """La última sesión de la caja, en cualquier estado (para saber el punto de venta y el fondo)."""
        rows = self.rpc.search_read("pos.session", self._session_domain(config_name),
                                    self.SESSION_FIELDS, order="id desc", limit=1)
        return rows[0] if rows else None

    def find_config_id(self, config_name: str = "") -> int:
        last = self.last_session(config_name)
        if last and last.get("config_id"):
            return last["config_id"][0]
        domain = [("name", "ilike", config_name)] if config_name else []
        configs = self.rpc.search_read("pos.config", domain, ["id", "name"], limit=1)
        if not configs:
            raise RuntimeError("No encontré el Punto de Venta en Odoo. Revisa CAJA_POS_CONFIG en la configuración.")
        return configs[0]["id"]

    def suggested_opening_cash(self, config_name: str = "") -> float:
        """Fondo sugerido: el efectivo contado en el último cierre (igual que Odoo)."""
        last = self.last_session(config_name)
        return float((last or {}).get("cash_register_balance_end_real") or 0)

    def closing_summary(self, session_id: int) -> ClosingSummary:
        data = self.rpc.execute("pos.session", "get_closing_control_data", [[session_id]])
        return parse_closing_data(data or {})

    def _read_session(self, session_id: int) -> dict:
        rows = self.rpc.read("pos.session", [session_id], self.SESSION_FIELDS)
        if not rows:
            raise RuntimeError("La sesión ya no existe en Odoo.")
        return rows[0]

    def close_session(self, session: dict, counted_cash: float, cashier_name: str, notes: str = "") -> ClosingSummary:
        """
        Cierra la sesión POS con arqueo, igual que el botón "Cerrar caja" de Odoo:
        guarda el efectivo contado, deja la nota de cierre y valida la sesión
        (Odoo genera ahí los asientos de ventas y pagos y la diferencia de caja).
        """
        sid = session["id"]
        summary = self.closing_summary(sid)
        base = {
            "cajero": cashier_name,
            "cajero_uid": self.rpc.uid,
            "sesion": session.get("name"),
            "abierta": str(session_local_start(session) or ""),
            "pedidos": summary.orders_count,
            "total_ventas": summary.orders_amount,
            "efectivo_esperado": summary.expected_cash,
            "efectivo_contado": counted_cash,
            "diferencia": summary.difference(counted_cash),
            "otros_medios": summary.other_methods,
        }
        try:
            if counted_cash < 0:
                raise ValueError("El efectivo contado no puede ser negativo.")
            if self._read_session(sid)["state"] == "closed":
                raise RuntimeError("Esa sesión ya estaba cerrada.")
            if summary.has_cash:
                error = _odoo_result_error(self.rpc.execute(
                    "pos.session", "post_closing_cash_details", [[sid], counted_cash]))
                if error:
                    raise RuntimeError(error)
            self.rpc.execute("pos.session", "update_closing_control_state_session",
                             [[sid], closing_note(cashier_name, summary, counted_cash, notes)])
            error = _odoo_result_error(self.rpc.execute("pos.session", "close_session_from_ui", [[sid]]))
            if error:
                raise RuntimeError(error + "\nPuedes terminar el cierre en Odoo > Punto de Venta.")
            if self._read_session(sid)["state"] != "closed":
                raise RuntimeError("Odoo no terminó de cerrar la sesión. Revísala en Odoo > Punto de Venta.")
            self.audit.write("cierre_caja", **base)
            return summary
        except Exception as exc:
            self.audit.write("cierre_caja_error", **base, error=str(exc))
            raise

    def _cash_move(self, session: dict, kind: str, amount: float, reason: str, label: str) -> None:
        """Entrada/salida de efectivo del POS (queda en la cuenta transitoria del diario de caja)."""
        sid = session["id"]
        extras = {"translatedType": label, "formattedAmount": _clp(amount)}
        try:   # Odoo 19 agregó partner_id antes de extras
            self.rpc.execute("pos.session", "try_cash_in_out", [[sid], kind, amount, reason, False, extras])
        except Exception as exc:
            if "argument" not in str(exc):
                raise
            self.rpc.execute("pos.session", "try_cash_in_out", [[sid], kind, amount, reason, extras])

    def add_opening_cash(self, session: dict, amount: float, cashier_name: str) -> None:
        """
        Registra el fondo inicial de una sesión que ya se abrió sin él (por ejemplo,
        abierta desde Odoo). Como la apertura ya pasó, entra como "ingreso de efectivo",
        igual que el botón Entrada/Salida de efectivo del POS.
        """
        base = {"cajero": cashier_name, "cajero_uid": self.rpc.uid, "sesion": session.get("name"),
                "fondo_inicial": amount}
        try:
            if amount <= 0:
                raise ValueError("El fondo inicial debe ser mayor que cero.")
            self._cash_move(session, "in", amount, f"Fondo inicial (caja, {cashier_name})", "Fondo")
            self.audit.write("fondo_inicial", **base)
        except Exception as exc:
            self.audit.write("fondo_inicial_error", **base, error=str(exc))
            raise

    def _expense_account_id(self, code: str) -> int:
        rows = self.rpc.search_read("account.account", [("code", "=", code)], ["id", "name"], limit=1)
        if not rows:
            raise RuntimeError(f"No existe la cuenta contable {code} en Odoo (CAJA_CUENTA_GASTOS).")
        return rows[0]["id"]

    def _expense_line(self, session: dict, amount: float, label: str, reason: str, account_code: str) -> None:
        """Movimiento de caja contabilizado directo contra una cuenta (sin pasar por la transitoria)."""
        account_id = self._expense_account_id(account_code)
        journal = self.rpc.read("pos.session", [session["id"]], ["cash_journal_id"])[0]["cash_journal_id"]
        if not journal:
            raise RuntimeError("La sesión no tiene diario de efectivo.")
        self.rpc.execute("account.bank.statement.line", "create", [{
            "pos_session_id": session["id"],
            "journal_id": journal[0],
            "amount": amount,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "payment_ref": f"{session.get('name', '')}-{label} {account_code}-{reason}",
            "counterpart_account_id": account_id,
        }])

    def record_expense(self, session: dict, amount: float, reason: str, cashier_name: str,
                       expense_account: str = "") -> str:
        """
        Gasto menor: saca efectivo de la caja (bolsas, encomienda…). Se descuenta del
        efectivo esperado en el resumen y en el cierre.

        Con `expense_account` (código de cuenta de gasto) la salida queda contabilizada
        directo contra esa cuenta. Sin ella, o si el usuario no tiene permiso contable,
        se registra como salida de efectivo normal del POS, que Odoo deja en la cuenta
        transitoria del diario de caja hasta que contabilidad la clasifique.
        Devuelve "gasto" o "transitoria".
        """
        reason = " ".join(reason.split())
        tag = uuid.uuid4().hex[:5]
        text = f"#{tag} {reason} ({cashier_name})"
        base = {"cajero": cashier_name, "cajero_uid": self.rpc.uid, "sesion": session.get("name"),
                "monto": amount, "motivo": reason, "cuenta": expense_account or None, "codigo": tag}
        try:
            if amount <= 0:
                raise ValueError("El monto debe ser mayor que cero.")
            if not reason:
                raise ValueError("Indica en qué se usó el dinero.")
            if self._read_session(session["id"])["state"] != "opened":
                raise RuntimeError("La caja no está abierta.")
            mode = "transitoria"
            if expense_account:
                try:
                    self._expense_line(session, -amount, EXPENSE_LABEL, text, expense_account)
                    mode = "gasto"
                except Exception as exc:
                    log.warning("No se pudo contabilizar el gasto directo (%s); va como salida de efectivo.", exc)
                    base["aviso"] = str(exc)
            if mode == "transitoria":
                self._cash_move(session, "out", amount, text, EXPENSE_LABEL)
            self.audit.write("gasto_menor", **base, registro=mode)
            return mode
        except Exception as exc:
            self.audit.write("gasto_menor_error", **base, error=str(exc))
            raise

    def list_expenses(self, session: dict) -> list["Expense"]:
        """Gastos menores de la sesión (los anulados vienen marcados)."""
        return parse_expenses(self.closing_summary(session["id"]).moves)

    def cancel_expense(self, session: dict, expense: "Expense", cashier_name: str,
                       expense_account: str = "") -> None:
        """
        Quita un gasto ingresado por error. No se borra: se registra el movimiento
        contrario (el dinero vuelve a la caja y la cuenta de gasto se compensa),
        así en Odoo quedan los dos registros como rastro.
        """
        base = {"cajero": cashier_name, "cajero_uid": self.rpc.uid, "sesion": session.get("name"),
                "monto": expense.amount, "motivo": expense.description, "codigo": expense.tag}
        try:
            if expense.cancelled:
                raise RuntimeError("Ese gasto ya estaba anulado.")
            if self._read_session(session["id"])["state"] != "opened":
                raise RuntimeError("La caja no está abierta.")
            key = f"#{expense.tag}" if expense.tag else expense.description
            text = f"{key} {expense.description if expense.tag else ''}".strip() + f" (anuló {cashier_name})"
            account = expense_account if expense.account == LEGACY_DIRECT else expense.account
            if account:
                self._expense_line(session, expense.amount, CANCEL_LABEL, text, account)
            else:
                self._cash_move(session, "in", expense.amount, text, CANCEL_LABEL)
            try:
                self.rpc.execute("pos.session", "message_post", [[session["id"]]], {
                    "body": f"Gasto menor anulado desde la caja por {cashier_name}: "
                            f"{expense.description} ({_clp(expense.amount)})."})
            except Exception as exc:   # la nota es un extra
                log.warning("No se pudo dejar la nota en la sesión: %s", exc)
            self.audit.write("gasto_menor_anulado", **base)
        except Exception as exc:
            self.audit.write("gasto_menor_anulado_error", **base, error=str(exc))
            raise

    def open_session(self, config_name: str, opening_cash: float, cashier_name: str, notes: str = "") -> dict:
        """Abre la sesión del día con el fondo inicial contado."""
        base = {"cajero": cashier_name, "cajero_uid": self.rpc.uid, "fondo_inicial": opening_cash}
        try:
            if opening_cash < 0:
                raise ValueError("El fondo inicial no puede ser negativo.")
            session = self.find_session(config_name)
            if session and session["state"] != "opening_control":
                raise RuntimeError(f"Ya hay una sesión sin cerrar ({session['name']}). Ciérrala primero.")
            if session:
                sid = session["id"]
            else:
                created = self.rpc.execute("pos.session", "create", [
                    {"config_id": self.find_config_id(config_name), "user_id": self.rpc.uid}])
                sid = created[0] if isinstance(created, list) else created
            # Odoo 17: set_cashbox_pos; 18+: set_opening_control (misma firma).
            method = "set_opening_control" if self.detect_version() == "sync_from_ui" else "set_cashbox_pos"
            if self._read_session(sid)["state"] == "opening_control":
                self.rpc.execute("pos.session", method, [[sid], opening_cash, notes or ""])
            session = self._read_session(sid)
            if session["state"] != "opened":
                raise RuntimeError("Odoo no abrió la sesión. Ábrela en Odoo > Punto de Venta.")
            self.audit.write("apertura_caja", **base, sesion=session["name"])
            return session
        except Exception as exc:
            self.audit.write("apertura_caja_error", **base, error=str(exc))
            raise
