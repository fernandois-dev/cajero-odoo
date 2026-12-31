"""
Caja — cobra las cotizaciones de los puntos de venta (ferretería y frenos).

Pantalla única y simple:
  izquierda  → cotizaciones por cobrar (tarjetas, filtro por punto de venta)
  derecha    → total, medio de pago (Efectivo / Transferencia / Tarjeta),
               vuelto si es efectivo, Boleta o Factura, y botón Cobrar.

Cada cajero entra con su propio usuario de Odoo: el pedido POS queda a su
nombre y con el medio de pago real.

Uso:
    python caja_app.py

Configuración (.env):
    ODOO_URL, ODOO_DB              conexión a Odoo
    CAJA_ORIGENES                  ej. "CAJA-01=Ferretería,CAJA-02=Frenos"
    CAJA_POS_CONFIG                (opcional) Punto de Venta de la caja si hay varios abiertos
    CAJA_METODO_EFECTIVO           (opcional) nombre del medio de pago en Odoo
    CAJA_METODO_TRANSFERENCIA      (opcional)
    CAJA_METODO_TARJETA            (opcional)
    CAJA_LOG                       (opcional) log de auditoría local
    CAJA_REFRESCO_SEG              (opcional) segundos entre refrescos (15)
"""

from __future__ import annotations

import logging
import logging.handlers
import math
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

try:
    import keyring
except ImportError:  # la app funciona igual, solo no recuerda la sesión
    keyring = None
from PyQt6.QtCore import QEvent, QLocale, QObject, QPointF, QRectF, QRunnable, QSettings, QSize, Qt, QThreadPool, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from caja_core import (
    AuditLog,
    CajaService,
    ClosingSummary,
    Expense,
    needs_opening_cash,
    net_payments,
    parse_expenses,
    PaymentLine,
    PaymentMethod,
    display_lines,
    parse_origin_mapping,
    past_sale_date,
    session_local_start,
    session_needs_closing,
    summarize_payments,
)
from odoo_rpc import OdooRPC
import actualizador
from planilla import EntryError, SheetClient, SheetError, key_email, parse_sheet_id, sheet_url, side_column
from recibos import DONE, REVIEW, SOLVED, ReceiptLedger, parse_number
from caja_version import __version__

# ── Rutas ────────────────────────────────────────────────────────────────────
# Instalada (PyInstaller) la app vive en una carpeta de solo lectura; la
# configuración y los logs van a %LOCALAPPDATA%\CajeroOdoo.
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
DATA_DIR = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "CajeroOdoo"
ICON_PATH = RESOURCE_DIR / "assets" / "caja.ico"

# Primero la config del usuario (AppData), luego la que viene junto a la app.
load_dotenv(DATA_DIR / ".env")
load_dotenv(APP_DIR / ".env")
if not FROZEN:
    load_dotenv()   # desarrollo: .env de la carpeta actual

ODOO_URL = os.getenv("ODOO_URL", "http://localhost:8069").rstrip("/")
ODOO_DB = os.getenv("ODOO_DB", "odoo")
ORIGINS = parse_origin_mapping(os.getenv("CAJA_ORIGENES", "CAJA-01=Ferretería,CAJA-02=Frenos"))
POS_CONFIG = os.getenv("CAJA_POS_CONFIG", "")
EXPENSE_ACCOUNT = os.getenv("CAJA_CUENTA_GASTOS", "410165").strip()   # Papelería-Aseo-Gastos Diversos; vacío = cuenta transitoria
AUDIT_PATH = os.getenv("CAJA_LOG") or str(DATA_DIR / "caja_auditoria.jsonl" if FROZEN else "caja_auditoria.jsonl")
RECEIPTS_PATH = DATA_DIR / "caja_recibos.jsonl" if FROZEN else Path("caja_recibos.jsonl")
SHEET_KEY_PATH = DATA_DIR / "google_planilla.json"   # clave de la cuenta de servicio
BOOKS = list(dict.fromkeys(ORIGINS.values()))   # un talonario de recibos por punto de venta
REFRESH_SECONDS = int(os.getenv("CAJA_REFRESCO_SEG", "15"))
METHOD_NAMES = {
    "efectivo": os.getenv("CAJA_METODO_EFECTIVO", ""),
    "transferencia": os.getenv("CAJA_METODO_TRANSFERENCIA", ""),
    "tarjeta": os.getenv("CAJA_METODO_TARJETA", ""),
}

def _setup_logging():
    handlers: list[logging.Handler] = []
    if FROZEN:   # sin consola: los errores quedan en AppData\CajeroOdoo\caja.log
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            DATA_DIR / "caja.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"))
    else:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")


_setup_logging()
log = logging.getLogger("caja")

# ── Tema ─────────────────────────────────────────────────────────────────────

FONT = "'Segoe UI Variable Text', 'Segoe UI', 'Inter', sans-serif"
BG = "#f4f5f7"
CARD = "#ffffff"
INK = "#111827"
MUTED = "#6b7280"
LINE = "#e5e7eb"
PRIMARY = "#4f46e5"
PRIMARY_DARK = "#4338ca"
PRIMARY_SOFT = "#eef2ff"
GREEN = "#10b981"
RED = "#ef4444"
# Colores de los chips de origen (texto, fondo), en orden de CAJA_ORIGENES
CHIP_COLORS = [("#b45309", "#fef3c7"), ("#b91c1c", "#fee2e2"), ("#047857", "#d1fae5"),
               ("#1d4ed8", "#dbeafe"), ("#7e22ce", "#f3e8ff")]
CHIP_DEFAULT = ("#374151", "#f3f4f6")

QSS = f"""
* {{ font-family: {FONT}; color: {INK}; }}
QWidget#root, QDialog {{ background: {BG}; }}
QFrame#panel {{ background: {CARD}; border-radius: 18px; }}
QLabel#muted {{ color: {MUTED}; font-size: 13px; }}
QLabel#h1 {{ font-size: 22px; font-weight: 700; }}
QLabel#total {{ font-size: 46px; font-weight: 800; }}
QLabel#section {{ color: {MUTED}; font-size: 12px; font-weight: 600; letter-spacing: 1px; }}
QLabel#change {{ font-size: 30px; font-weight: 800; color: {GREEN}; }}
QLabel#error {{ color: {RED}; font-size: 13px; font-weight: 600; }}
QLabel#chip {{ border-radius: 9px; padding: 3px 10px; font-size: 12px; font-weight: 600; }}
QListWidget {{ background: transparent; border: none; outline: none; }}
QListWidget::item, QListWidget::item:selected, QListWidget::item:hover {{
    background: transparent; border: none; }}
QFrame#order {{ background: {CARD}; border-radius: 16px; border: 2px solid transparent; }}
QFrame#order[selected="true"] {{ border: 2px solid {PRIMARY}; }}
QPushButton#method {{ background: {CARD}; border: 2px solid {LINE}; border-radius: 16px; }}
QPushButton#method:hover {{ border-color: #c7d2fe; }}
QPushButton#method:checked {{ border: 2px solid {PRIMARY}; background: {PRIMARY_SOFT}; }}
QPushButton#method:disabled {{ background: #f9fafb; }}
QFrame#segwrap {{ background: #eceef1; border-radius: 12px; }}
QPushButton#seg {{ background: transparent; border: none; border-radius: 10px; font-size: 14px;
    font-weight: 600; padding: 10px 0; color: {MUTED}; }}
QPushButton#seg:checked {{ background: {CARD}; color: {INK}; }}
QLineEdit {{ background: {BG}; border: 2px solid {LINE}; border-radius: 12px; padding: 12px 14px;
    font-size: 20px; font-weight: 600; }}
QLineEdit:focus {{ border-color: {PRIMARY}; background: {CARD}; }}
QLineEdit#small {{ font-size: 15px; font-weight: 500; padding: 10px 12px; }}
QPushButton#pay {{ background: {PRIMARY}; color: white; border: none; border-radius: 16px;
    font-size: 18px; font-weight: 700; padding: 20px; }}
QPushButton#pay:hover {{ background: {PRIMARY_DARK}; }}
QPushButton#pay:disabled {{ background: #c7d2fe; }}
QPushButton#secondary {{ background: {CARD}; color: {INK}; border: 2px solid {LINE};
    border-radius: 16px; font-size: 16px; font-weight: 600; padding: 18px; }}
QPushButton#secondary:hover {{ background: {BG}; }}
QPushButton#danger {{ background: {RED}; color: white; border: none; border-radius: 16px;
    font-size: 16px; font-weight: 700; padding: 18px; }}
QPushButton#dangerlink {{ background: transparent; border: none; color: {MUTED}; font-size: 13px;
    font-weight: 600; padding: 8px 14px; border-radius: 8px; }}
QPushButton#dangerlink:hover {{ background: #fef2f2; color: {RED}; }}
QProgressBar {{ background: #eceef1; border: none; border-radius: 6px; height: 12px;
    text-align: center; font-size: 11px; color: {MUTED}; }}
QProgressBar::chunk {{ background: {PRIMARY}; border-radius: 6px; }}
QPushButton#version {{ background: transparent; border: none; color: {MUTED}; font-size: 12px;
    padding: 2px 6px; border-radius: 6px; text-align: left; }}
QPushButton#version:hover {{ background: #e5e7eb; color: {INK}; }}
QFrame#payrow {{ background: {CARD}; border: 2px solid {LINE}; border-radius: 14px; }}
QFrame#payrow[active="true"] {{ border: 2px solid {PRIMARY}; background: {PRIMARY_SOFT}; }}
QFrame#payrow[missing="true"] {{ background: #f9fafb; }}
QPushButton#rest {{ background: {CARD}; border: 1px solid #c7d2fe; color: {PRIMARY}; border-radius: 9px;
    font-size: 12px; font-weight: 600; padding: 6px 10px; }}
QPushButton#rest:hover {{ background: {PRIMARY_SOFT}; }}
QPushButton#toggle {{ background: transparent; border: none; color: {PRIMARY}; font-size: 13px;
    font-weight: 600; padding: 2px 4px; }}
QPushButton#toggle:hover {{ text-decoration: underline; }}
QPushButton#ghost {{ background: transparent; border: none; color: {MUTED}; font-size: 13px;
    font-weight: 600; padding: 6px 10px; border-radius: 8px; }}
QFrame#banner_warn {{ background: #fffbeb; border: 1px solid #fcd34d; border-radius: 12px; }}
QFrame#banner_closed {{ background: {PRIMARY_SOFT}; border: 1px solid #c7d2fe; border-radius: 12px; }}
QPushButton#bannerbtn {{ background: {INK}; color: white; border: none; border-radius: 8px;
    padding: 6px 12px; font-size: 13px; font-weight: 600; }}
QPushButton#bannerbtn:hover {{ background: #374151; }}
QLabel#countpill {{ background: {PRIMARY_SOFT}; color: {PRIMARY_DARK}; border-radius: 12px;
    padding: 0 10px; font-size: 12px; font-weight: 700; }}
QPushButton#headbtn {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 10px; color: {INK};
    padding: 8px 12px; font-size: 13px; font-weight: 600; }}
QPushButton#headbtn:hover {{ background: {PRIMARY_SOFT}; border-color: #c7d2fe; color: {PRIMARY_DARK}; }}
QPushButton#headbtn:pressed, QPushButton#headicon:pressed {{ background: #e0e7ff; }}
QPushButton#headicon {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 10px; color: {PRIMARY};
    font-size: 20px; font-weight: 700; padding: 0; }}
QPushButton#headicon:hover {{ background: {PRIMARY_SOFT}; border-color: #c7d2fe; }}
QPushButton#ghost:hover {{ background: #e5e7eb; color: {INK}; }}
QScrollArea#lines, QWidget#linesbody {{ background: transparent; border: none; }}
"""


def money(value: float) -> str:
    """Peso chileno: $12.345"""
    return "$" + f"{value:,.0f}".replace(",", ".")


def parse_money(text: str) -> float:
    digits = "".join(ch for ch in text if ch.isdigit())
    return float(digits) if digits else 0.0


def created_text(odoo_dt) -> str:
    """Fecha y hora de creación en hora local: "Hoy 14:32", "Ayer 09:10" o "08/12 16:05"."""
    if not odoo_dt:
        return ""
    try:
        dt = datetime.strptime(str(odoo_dt)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    local = dt.astimezone()
    days = (datetime.now().astimezone().date() - local.date()).days
    if days == 0:
        return f"Hoy {local:%H:%M}"
    if days == 1:
        return f"Ayer {local:%H:%M}"
    return f"{local:%d/%m %H:%M}"


def age_text(odoo_dt) -> str:
    if not odoo_dt:
        return ""
    try:
        dt = datetime.strptime(str(odoo_dt)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        minutes = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    except ValueError:
        return ""
    if minutes < 1:
        return "recién"
    if minutes < 60:
        return f"hace {minutes} min"
    return f"hace {minutes // 60} h {minutes % 60} min"


def chip_colors(origin: str) -> tuple[str, str]:
    labels = list(dict.fromkeys(ORIGINS.values()))
    if origin in labels:
        return CHIP_COLORS[labels.index(origin) % len(CHIP_COLORS)]
    return CHIP_DEFAULT


def make_chip(text: str) -> QLabel:
    fg, bg = chip_colors(text)
    label = QLabel(text)
    label.setObjectName("chip")
    label.setStyleSheet(f"color:{fg}; background:{bg};")
    return label


def add_shadow(widget: QWidget, strong: bool = False):
    effect = QGraphicsDropShadowEffect(widget)
    if strong:   # diálogos: tienen que despegarse de lo que hay detrás
        effect.setBlurRadius(60)
        effect.setOffset(0, 16)
        effect.setColor(QColor(17, 24, 39, 90))
    else:
        effect.setBlurRadius(30)
        effect.setOffset(0, 6)
        effect.setColor(QColor(17, 24, 39, 22))
    widget.setGraphicsEffect(effect)


DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def when_text(dt: datetime | None) -> str:
    """'hoy a las 09:12', 'ayer a las 18:40' o 'vie 19/12 a las 09:12'."""
    if not dt:
        return "sin fecha"
    days = (datetime.now().date() - dt.date()).days
    day = "hoy" if days == 0 else "ayer" if days == 1 else f"{DIAS[dt.weekday()]} {dt:%d/%m}"
    return f"{day} a las {dt:%H:%M}"


def refresh_icon(color: str, size: int = 20) -> QIcon:
    """Ícono de actualizar dibujado a mano (el glifo ↻ se ve mal en algunas fuentes de Windows)."""
    icon = QIcon()
    for scale in (1, 2, 3):
        pm = QPixmap(size * scale, size * scale)
        pm.setDevicePixelRatio(scale)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color), size * 0.11, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        m = size * 0.2
        rect = QRectF(m, m, size - 2 * m, size - 2 * m)
        # Arco de ~300°, abierto arriba a la derecha.
        p.drawArc(rect, 70 * 16, 290 * 16)
        # Punta de flecha en el extremo del arco (arriba, apuntando a la derecha).
        cx, cy, r = size / 2, size / 2, (size - 2 * m) / 2
        ang = math.radians(70)
        tip = QPointF(cx + r * math.cos(ang), cy - r * math.sin(ang))
        a = size * 0.2
        path = QPainterPath()
        path.moveTo(tip.x() + a * 0.9, tip.y())
        path.lineTo(tip.x() - a * 0.35, tip.y() - a * 0.75)
        path.lineTo(tip.x() - a * 0.35, tip.y() + a * 0.75)
        path.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawPath(path)
        p.end()
        icon.addPixmap(pm)
    return icon


def section(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setObjectName("section")
    return label


# ── Credenciales guardadas (Administrador de credenciales de Windows) ────────

KEYRING_SERVICE = f"cajero_odoo:{ODOO_URL}:{ODOO_DB}"
KEYRING_LAST_USER = "__ultimo_usuario__"


def load_credentials() -> tuple[str, str]:
    """Usuario y contraseña recordados en este equipo ('' si no hay)."""
    if not keyring:
        return "", ""
    try:
        user = keyring.get_password(KEYRING_SERVICE, KEYRING_LAST_USER) or ""
        password = keyring.get_password(KEYRING_SERVICE, user) if user else ""
        return user, password or ""
    except Exception as exc:
        log.warning("No se pudieron leer las credenciales guardadas: %s", exc)
        return "", ""


def save_credentials(user: str, password: str) -> None:
    if not keyring:
        return
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_LAST_USER, user)
        keyring.set_password(KEYRING_SERVICE, user, password)
    except Exception as exc:
        log.warning("No se pudieron guardar las credenciales: %s", exc)


def forget_password(user: str) -> None:
    """Olvida la contraseña (deja el usuario sugerido para el próximo ingreso)."""
    if not keyring or not user:
        return
    try:
        keyring.delete_password(KEYRING_SERVICE, user)
    except Exception:
        pass


CARD_WORDS = ["tarjeta", "débito", "debito", "crédito", "credito", "card", "transbank",
              "redcompra", "pos ", "getnet", "mercado pago", "sumup", "visa", "master"]
TRANSFER_WORDS = ["transf", "depósito", "deposito", "banco", "bank", "cuenta"]


def classify_methods(methods: list[PaymentMethod]) -> dict[str, PaymentMethod | None]:
    """
    Asocia los tres botones a los medios de pago de la sesión POS.
    Usa los nombres del .env si están; si no, los adivina por el nombre.
    Un mismo medio nunca queda en dos botones, y uno de tarjeta (ej. "Transbank",
    que contiene "bank") nunca se toma como transferencia.
    """
    used: set[int] = set()

    def by_name(name: str):
        name = name.lower().strip()
        return next((m for m in methods if m.name.lower().strip() == name), None) if name else None

    def guess(words, exclude=()):
        for m in methods:
            low = m.name.lower() + " "
            if m.id in used or any(x in low for x in exclude):
                continue
            if any(w in low for w in words):
                return m
        return None

    def take(method):
        if method:
            used.add(method.id)
        return method

    result: dict[str, PaymentMethod | None] = {}
    result["efectivo"] = take(by_name(METHOD_NAMES["efectivo"])
                              or next((m for m in methods if m.is_cash), None)
                              or guess(["efectivo", "cash"]))
    result["tarjeta"] = take(by_name(METHOD_NAMES["tarjeta"]) or guess(CARD_WORDS))
    result["transferencia"] = take(by_name(METHOD_NAMES["transferencia"])
                                   or guess(TRANSFER_WORDS, exclude=CARD_WORDS))
    return {k: result[k] for k in ("efectivo", "transferencia", "tarjeta")}


# ── Diálogos con el estilo de la app ─────────────────────────────────────────

class StyledDialog(QDialog):
    """Diálogo sin marco de Windows: tarjeta blanca redondeada con sombra."""

    def __init__(self, parent: QWidget | None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setModal(True)
        self.card = QFrame()
        self.card.setObjectName("panel")
        self.card.setStyleSheet(f"QFrame#panel {{ border: 1px solid {LINE}; }}")
        add_shadow(self.card, strong=True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(40, 40, 40, 40)
        outer.addWidget(self.card)
        self.body = QVBoxLayout(self.card)
        self.body.setContentsMargins(32, 28, 32, 28)
        self.body.setSpacing(10)

    def event(self, event) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:   # cambió un texto o apareció un aviso
            self._fit()
        return handled

    def _fit(self):
        """
        Alto suficiente para todo el contenido: Qt no agranda la ventana cuando un texto
        pasa a ocupar más líneas, y aplastaba los botones.
        """
        layout = self.layout()
        if layout is None:
            return
        needed = self.sizeHint().height()
        if layout.hasHeightForWidth():
            needed = max(needed, layout.totalHeightForWidth(self.width()))
        screen = self.screen().availableGeometry().height() if self.screen() else 2000
        needed = min(needed, screen)
        if needed != self.minimumHeight():
            self.setMinimumHeight(needed)

    def exec(self) -> int:
        """Oscurece la ventana de atrás mientras el diálogo está abierto."""
        self._fit()
        overlay = None
        host = self.parentWidget().window() if self.parentWidget() else None
        if host:
            overlay = QWidget(host)
            overlay.setStyleSheet("background: rgba(17, 24, 39, 0.45);")
            overlay.setGeometry(host.rect())
            overlay.show()
            overlay.raise_()
        try:
            return super().exec()
        finally:
            if overlay:
                overlay.deleteLater()

    def add_buttons(self, ok_text: str, cancel_text: str | None = None, ok_style: str = "pay"):
        row = QHBoxLayout()
        row.setSpacing(12)
        if cancel_text:
            cancel = QPushButton(cancel_text)
            cancel.setObjectName("secondary")
            cancel.setCursor(Qt.CursorShape.PointingHandCursor)
            cancel.clicked.connect(self.reject)
            row.addWidget(cancel, 1)
            self.cancel_btn = cancel
        ok = QPushButton(ok_text)
        ok.setObjectName(ok_style)
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ok_btn = ok
        ok.setDefault(True)
        ok.setAutoDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(ok, 2 if cancel_text else 1)
        self.body.addSpacing(8)
        self.body.addLayout(row)
        if cancel_text and ok_style == "danger":
            # Acción destructiva: Enter no debe ejecutarla por accidente.
            ok.setDefault(False)
            ok.setAutoDefault(False)
            cancel.setDefault(True)
            cancel.setFocus()
        else:
            ok.setFocus()


def _detail_row(label: str, value: str, value_style: str = "") -> QHBoxLayout:
    row = QHBoxLayout()
    left = QLabel(label)
    left.setObjectName("muted")
    left.setStyleSheet("font-size:14px;")
    right = QLabel(value)
    right.setStyleSheet(f"font-size:15px; font-weight:600; {value_style}")
    row.addWidget(left)
    row.addStretch()
    row.addWidget(right)
    return row


class ReceiptInput(QLineEdit):
    """Número de recibo del talonario (solo dígitos)."""

    def __init__(self, number: int | None = None):
        super().__init__("" if number is None else str(number))
        self.setPlaceholderText("N° de recibo")
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.setMaxLength(12)
        self.textEdited.connect(self._digits)

    def _digits(self, text: str):
        number = parse_number(text)
        self.setText("" if number is None else str(number))

    def number(self) -> int | None:
        return parse_number(self.text())


class BookPicker(QFrame):
    """Botones para elegir el talonario."""
    changed = pyqtSignal(str)

    def __init__(self, books: list[str], current: str = ""):
        super().__init__()
        self.setObjectName("segwrap")
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(4)
        self.group = QButtonGroup(self)
        self.book = current
        for book in books:
            b = QPushButton(book)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setChecked(book == current)
            b.setAutoDefault(False)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, val=book: self._pick(val))
            self.group.addButton(b)
            row.addWidget(b)

    def _pick(self, book: str):
        self.book = book
        self.changed.emit(book)


class BookNumbers(QWidget):
    """Un campo por talonario con el último número usado."""
    changed = pyqtSignal()

    def __init__(self, ledger: ReceiptLedger):
        super().__init__()
        grid = QVBoxLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(8)
        self.ledger = ledger
        self.inputs: dict[str, ReceiptInput] = {}
        self._proposed = {book: ledger.last(book) for book in ledger.books}
        for book in ledger.books:
            row = QHBoxLayout()
            label = QLabel(book)
            label.setStyleSheet("font-size:15px; font-weight:600;")
            field = ReceiptInput(ledger.last(book))
            field.setObjectName("small")
            field.setFixedWidth(170)
            field.textChanged.connect(lambda _: self.changed.emit())
            row.addWidget(label, 1)
            row.addWidget(field)
            grid.addLayout(row)
            self.inputs[book] = field

    def refresh_numbers(self):
        """Llegaron folios de la planilla: actualiza los campos que el cajero no ha tocado."""
        for book, field in self.inputs.items():
            last = self.ledger.last(book)
            if last != self._proposed[book] and field.number() == self._proposed[book]:
                field.setText(str(last))
            self._proposed[book] = last

    def complete(self) -> bool:
        return all(f.number() is not None for f in self.inputs.values())

    def values(self) -> dict[str, int]:
        return {book: f.number() for book, f in self.inputs.items() if f.number() is not None}


class ConfirmChargeDialog(StyledDialog):
    def __init__(self, parent, order: dict, payments: list[PaymentLine], to_invoice: bool, change: float,
                 ledger: ReceiptLedger, sheet: bool = False):
        super().__init__(parent)
        self.setFixedWidth(510)
        self.body.addWidget(section("Confirmar cobro"))
        total = QLabel(money(order["amount_total"]))
        total.setObjectName("total")
        self.body.addWidget(total)
        self.body.addSpacing(4)
        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{LINE};")
        self.body.addWidget(sep)
        self.body.addLayout(_detail_row("Pedido", order["name"]))
        if len(payments) == 1:
            payment = payments[0]
            self.body.addLayout(_detail_row("Medio de pago", payment.method_name))
            if payment.is_cash:
                self.body.addLayout(_detail_row("Recibido", money(payment.amount)))
            elif payment.reference:
                self.body.addLayout(_detail_row("N° de operación", payment.reference))
        else:
            self.body.addLayout(_detail_row("Medio de pago", "Pago mixto"))
            for p in payments:
                label = f"   {p.method_name}" + (f"  ·  {p.reference}" if p.reference else "")
                self.body.addLayout(_detail_row(label, money(p.amount)))
        self.body.addLayout(_detail_row("Documento", "Factura" if to_invoice else "Boleta"))
        if change:
            box = QFrame()
            box.setStyleSheet("background:#ecfdf5; border-radius:12px;")
            bl = QHBoxLayout(box)
            bl.setContentsMargins(16, 12, 16, 12)
            lab = QLabel("Vuelto a entregar")
            lab.setStyleSheet("color:#047857; font-size:14px; font-weight:600; background:transparent;")
            val = QLabel(money(change))
            val.setStyleSheet(f"color:{GREEN}; font-size:24px; font-weight:800; background:transparent;")
            bl.addWidget(lab)
            bl.addStretch()
            bl.addWidget(val)
            self.body.addSpacing(4)
            self.body.addWidget(box)
        # Recibo del talonario: se propone el que toca y el cajero lo compara con el papel.
        self.ledger = ledger
        self._warned: tuple | None = None
        origin = order.get("origin") or ""
        self.book = origin if origin in ledger.books else ""
        self.body.addSpacing(4)
        self.body.addWidget(_separator())
        if ledger.books and not self.book:   # pedido sin punto de venta conocido: elegir el talonario
            picker = BookPicker(ledger.books)
            picker.changed.connect(self._set_book)
            self.body.addWidget(picker)
        row = QHBoxLayout()
        self.receipt_label = QLabel("")
        self.receipt_label.setStyleSheet("font-size:15px; font-weight:700;")
        self.receipt = ReceiptInput()
        self.receipt.setFixedWidth(150)
        self.receipt.textChanged.connect(lambda _: self._reset_warning())
        row.addWidget(self.receipt_label, 1)
        row.addWidget(self.receipt)
        self.body.addLayout(row)
        # Los que quedaron atrás porque otro cliente pagó antes: se eligen con un clic.
        self.pending_box = QWidget()
        self.pending_row = QHBoxLayout(self.pending_box)
        self.pending_row.setContentsMargins(0, 0, 0, 0)
        self.pending_row.setSpacing(6)
        self.body.addWidget(self.pending_box)
        # Pedido de un día anterior: puede haberse pagado ese día (no se cobró en Odoo) o pagarse
        # recién hoy. Nunca viene marcado: lo decide el cajero.
        self.sale_date = past_sale_date(order)
        self.on_sale_date = QCheckBox("")
        self.on_sale_date.setCursor(Qt.CursorShape.PointingHandCursor)
        self.on_sale_date.setStyleSheet("font-size:14px; font-weight:700;")
        self.on_sale_date.setVisible(self.sale_date is not None)
        self.past_note = QLabel("")
        self.past_note.setWordWrap(True)
        self.past_note.setStyleSheet("background:#fffbeb; color:#92400e; border-radius:10px; padding:10px 12px;"
                                     "font-size:13px;")
        self.past_note.setVisible(False)
        if self.sale_date:
            day = f"{DIAS[self.sale_date.weekday()]} {self.sale_date:%d/%m}"
            self.on_sale_date.setText(f"Ya se pagó el {day}: cobrar con esa fecha")
            note = (f"En Odoo quedará como venta del {day}, no de hoy, y no se anota en la planilla de hoy. "
                    "El pago sí entra en la caja que está abierta ahora.")
            if to_invoice:
                note += f" La factura también saldrá con fecha {self.sale_date:%d/%m/%Y}."
            self.past_note.setText(note)
        self.body.addWidget(self.on_sale_date)
        self.body.addWidget(self.past_note)
        self.to_sheet = QCheckBox("Anotar en la planilla")
        self.to_sheet.setChecked(True)
        self.to_sheet.setCursor(Qt.CursorShape.PointingHandCursor)
        self.to_sheet.setToolTip("Desmárcala si esta venta la anotas a mano")
        self.to_sheet.setStyleSheet("font-size:14px;")
        self.to_sheet.setVisible(sheet)
        self.body.addWidget(self.to_sheet)
        self.warning = QLabel("")
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("background:#fffbeb; color:#92400e; border-radius:10px; padding:10px 12px;"
                                   "font-size:13px; font-weight:600;")
        self.warning.setVisible(False)
        self.body.addWidget(self.warning)
        if not ledger.books:   # sin puntos de venta configurados no hay talonarios que seguir
            self.receipt_label.setVisible(False)
            self.receipt.setVisible(False)
        self._pay_text = f"Cobrar {money(order['amount_total'])}"
        self.add_buttons(self._pay_text, "Cancelar")
        self.on_sale_date.toggled.connect(self._past_changed)
        self._set_book(self.book)

    @property
    def is_past(self) -> bool:
        return self.sale_date is not None and self.on_sale_date.isChecked()

    def _past_changed(self, past: bool):
        self.past_note.setVisible(past)
        self.to_sheet.setChecked(not past)
        self.to_sheet.setEnabled(not past)
        self._set_book(self.book)
        self.adjustSize()

    def _set_book(self, book: str):
        self.book = book
        self.receipt_label.setText(f"Recibo {book}" if book else "Elige el talonario")
        # De una venta antigua no se propone el que toca hoy: se escribe el folio de ese día, si se sabe.
        number = self.ledger.next(book) if book and not self.is_past else None
        self.receipt.setPlaceholderText("folio de ese día" if self.is_past else "")
        self._proposed = number
        self.receipt.setText("" if number is None else str(number))
        self.receipt.setEnabled(bool(book))
        self.ok_btn.setEnabled(bool(book) or not self.ledger.books)
        self._reset_warning()
        self._show_pending()
        self.receipt.setFocus()
        self.receipt.selectAll()

    def refresh_numbers(self):
        """Llegaron folios de la planilla: corrige la propuesta si el cajero no la ha cambiado."""
        if not self.book or self.is_past:
            return
        if self.ledger.next(self.book) != self._proposed and self.receipt.number() == self._proposed:
            self._set_book(self.book)
        else:
            self._show_pending()

    def _show_pending(self):
        while self.pending_row.count():
            widget = self.pending_row.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        pending = self.ledger.pending(self.book) if self.book else []
        self.pending_box.setVisible(bool(pending))
        if not pending:
            return
        hidden = len(pending) - 3
        label = QLabel("Pendientes" + (f" (y {hidden} más)" if hidden > 0 else ""))
        label.setObjectName("muted")
        self.pending_row.addWidget(label)
        self.pending_row.addStretch()
        for number in pending[-3:]:
            btn = QPushButton(str(number))
            btn.setObjectName("rest")
            btn.setAutoDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, n=number: self._use(n))
            self.pending_row.addWidget(btn)

    def _use(self, number: int):
        self.receipt.setText(str(number))
        self.receipt.setFocus()

    def _reset_warning(self):
        self._warned = None
        self.warning.setVisible(False)
        if hasattr(self, "ok_btn"):
            self.ok_btn.setText(self._pay_text)

    def accept(self):
        """Si el número parece un error, avisa una vez; el segundo Enter cobra igual."""
        if not self.ledger.books:
            return super().accept()
        if not self.book:
            return
        key = (self.book, self.receipt.number())
        text = self.ledger.warning(*key, past=self.is_past)
        if text and self._warned != key:
            self._warned = key
            self.warning.setText(f"⚠  {text} Corrígelo, o confirma si el papel dice eso.")
            self.warning.setVisible(True)
            self.ok_btn.setText("Cobrar igual")
            # Que un doble Enter no se salte el aviso.
            self.ok_btn.setEnabled(False)
            QTimer.singleShot(700, lambda: self.ok_btn.setEnabled(True))
            return
        super().accept()


class CancelOrderDialog(StyledDialog):
    def __init__(self, parent, order: dict):
        super().__init__(parent)
        self.setFixedWidth(460)
        self.body.addWidget(section("Anular pedido"))
        title = QLabel(f"¿Anular {order['name']}?")
        title.setObjectName("h1")
        self.body.addWidget(title)
        partner = (order.get("partner_id") or [0, "Sin cliente"])[1]
        self.body.addLayout(_detail_row("Cliente", partner))
        self.body.addLayout(_detail_row("Total", money(order["amount_total"])))
        note = QLabel("Se cancela en Odoo y sale de la lista. Si fue un error, "
                      "se puede reactivar desde Odoo > Ventas.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        self.body.addSpacing(4)
        self.body.addWidget(note)
        self.add_buttons("Anular", "Volver", ok_style="danger")


class MoneyInput(QLineEdit):
    """Campo de monto en pesos: muestra $12.345 mientras se escribe."""

    def __init__(self, value: float | None = None, big: bool = True):
        super().__init__()
        self.setPlaceholderText("$0")
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if big:
            self.setStyleSheet("font-size:26px; font-weight:700; padding:6px 14px;")
            self.setMinimumHeight(60)
        self.textEdited.connect(self._format)
        if value:
            self.setText(money(value))

    def _format(self, text: str):
        v = parse_money(text)
        self.setText(money(v) if v else ("$0" if text.strip("$ ") == "0" else ""))

    def value(self) -> float | None:
        """None si está vacío (todavía no se ingresa)."""
        return parse_money(self.text()) if self.text().strip() else None


def _separator() -> QFrame:
    sep = QFrame()
    sep.setFixedHeight(1)
    sep.setStyleSheet(f"background:{LINE};")
    return sep


class CloseCashDialog(StyledDialog):
    """Cierre de caja con arqueo: muestra lo esperado y pide el efectivo contado."""

    def __init__(self, parent, session: dict, summary: ClosingSummary, pending: bool,
                 receipts: dict[str, list[int]] | None = None, not_in_sheet: int = 0):
        super().__init__(parent)
        self.setFixedWidth(540)
        self.summary = summary
        self.body.setSpacing(6)
        self.body.setContentsMargins(32, 24, 32, 22)
        self.body.addWidget(section("Cierre de caja"))
        head = QHBoxLayout()
        title = QLabel(f"Sesión {session.get('name', '')}")
        title.setObjectName("h1")
        head.addWidget(title)
        head.addStretch()
        opened = QLabel(f"abierta {when_text(session_local_start(session))}")
        opened.setObjectName("muted")
        head.addWidget(opened)
        self.body.addLayout(head)
        if pending:
            box = QFrame()
            box.setStyleSheet("background:#fffbeb; border-radius:10px;")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(12, 10, 12, 10)
            warn = QLabel("Esta caja quedó sin cerrar. Ciérrala antes de cobrar hoy para que "
                          "las ventas de cada día queden separadas.")
            warn.setWordWrap(True)
            warn.setStyleSheet("background:transparent; color:#92400e; font-size:13px;")
            bl.addWidget(warn)
            self.body.addWidget(box)
        self.body.addSpacing(2)
        n = summary.orders_count
        self.body.addLayout(_detail_row("Ventas", f"{n} pedido{'s' if n != 1 else ''}  ·  {money(summary.orders_amount)}"))
        for m in summary.other_methods:
            if m["count"] or m["amount"]:
                self.body.addLayout(_detail_row(f"{m['name']} ({m['count']})", money(m["amount"])))
        self.body.addWidget(_separator())

        if summary.has_cash:
            self.body.addWidget(section("Efectivo"))
            self.body.addLayout(_detail_row("Fondo inicial", money(summary.cash_opening)))
            self.body.addLayout(_detail_row("Cobros en efectivo", money(summary.cash_payments)))
            if summary.cash_moves:
                sign = "+" if summary.cash_moves > 0 else "-"
                self.body.addLayout(_detail_row("Ingresos / retiros", sign + money(abs(summary.cash_moves))))
            self.body.addLayout(_detail_row("Debería haber en caja", money(summary.expected_cash),
                                            "font-size:17px; font-weight:800;"))
        self.body.addSpacing(6)
        label = QLabel("¿Cuánto efectivo hay en la caja?")
        label.setStyleSheet("font-size:15px; font-weight:700;")
        self.body.addWidget(label)
        self.counted = MoneyInput()
        self.counted.textChanged.connect(self._update)
        self.body.addWidget(self.counted)
        self.diff = QLabel("")
        self.diff.setMinimumHeight(42)
        self.body.addWidget(self.diff)
        self.notes = QLineEdit()
        self.notes.setObjectName("small")
        self.notes.setPlaceholderText("Nota (opcional)")
        self.body.addWidget(self.notes)
        lines = [f"{book}: {short_list(numbers)}" for book, numbers in (receipts or {}).items() if numbers]
        if lines:
            lines.insert(0, "Recibos sin cobrar ni anular")
        if not_in_sheet:
            lines.append(f"Planilla: falta anotar {not_in_sheet}")
        if lines:
            missing = QLabel("\n".join(lines))
            missing.setWordWrap(True)
            missing.setStyleSheet("background:#fffbeb; color:#92400e; border-radius:10px; padding:8px 12px;"
                                  "font-size:13px; font-weight:600;")
            self.body.addWidget(missing)
        foot = QLabel("Al cerrar, Odoo contabiliza las ventas y pagos. No se puede deshacer.")
        foot.setObjectName("muted")
        foot.setWordWrap(True)
        foot.setStyleSheet("font-size:12px;")
        self.body.addWidget(foot)
        self.add_buttons("Cerrar caja", "Ahora no")
        # Cerrar no se deshace: Enter no lo ejecuta, hay que hacer clic.
        self.ok_btn.setDefault(False)
        self.ok_btn.setAutoDefault(False)
        self.counted.setFocus()
        self._update()

    def _update(self):
        counted = self.counted.value()
        self.ok_btn.setEnabled(counted is not None)
        if counted is None:
            self.diff.setText("")
            self.diff.setStyleSheet("")
            return
        if not self.summary.has_cash:
            text, fg, bg = "Queda anotado en el cierre.", MUTED, BG
        else:
            d = self.summary.difference(counted)
            if abs(d) < 1:
                text, fg, bg = "✓ Cuadra", "#047857", "#ecfdf5"
            elif d > 0:
                text, fg, bg = f"Sobran {money(d)}", "#b45309", "#fffbeb"
            else:
                text, fg, bg = f"Faltan {money(-d)}", "#b91c1c", "#fef2f2"
            self.notes.setPlaceholderText("Nota (opcional)" if abs(d) < 1 else "¿Por qué la diferencia? (opcional)")
        self.diff.setText(text)
        self.diff.setStyleSheet(f"border-radius:10px; padding:10px 14px; font-size:15px; font-weight:700;"
                                f"color:{fg}; background:{bg};")

    def values(self) -> tuple[float, str]:
        return self.counted.value() or 0.0, self.notes.text().strip()


class DaySummaryDialog(StyledDialog):
    """Parciales de la sesión abierta (sin cerrar la caja)."""

    def __init__(self, parent, session: dict, summary: ClosingSummary):
        super().__init__(parent)
        self.setFixedWidth(500)
        self.body.setSpacing(6)
        self.body.addWidget(section("Resumen del día"))
        head = QHBoxLayout()
        title = QLabel(money(summary.orders_amount))
        title.setObjectName("total")
        head.addWidget(title)
        head.addStretch()
        n = summary.orders_count
        cnt = QLabel(f"{n} venta{'s' if n != 1 else ''}")
        cnt.setObjectName("muted")
        cnt.setStyleSheet("font-size:15px;")
        head.addWidget(cnt)
        self.body.addLayout(head)
        opened = QLabel(f"Sesión {session.get('name', '')} · abierta {when_text(session_local_start(session))}")
        opened.setObjectName("muted")
        self.body.addWidget(opened)
        self.body.addWidget(_separator())
        self.body.addWidget(section("Por medio de pago"))
        if summary.has_cash:
            self.body.addLayout(_detail_row(summary.cash_method, money(summary.cash_payments)))
        for m in summary.other_methods:
            self.body.addLayout(_detail_row(f"{m['name']} ({m['count']})", money(m["amount"])))
        if summary.has_cash:
            self.body.addWidget(_separator())
            self.body.addWidget(section("Efectivo en caja"))
            self.body.addLayout(_detail_row("Fondo inicial", money(summary.cash_opening)))
            self.body.addLayout(_detail_row("Cobros en efectivo", money(summary.cash_payments)))
            expenses = [e for e in parse_expenses(summary.moves) if not e.cancelled]
            other = [mv for mv in summary.moves
                     if "-Gasto menor" not in mv["name"] and "-Anula gasto" not in mv["name"]]
            for mv in other:
                name = mv["name"].split("-", 2)[-1] if mv["name"].count("-") >= 2 else mv["name"]
                sign = "+" if mv["amount"] > 0 else "-"
                self.body.addLayout(_detail_row(name[:42], sign + money(abs(mv["amount"]))))
            if expenses:
                n = len(expenses)
                self.body.addLayout(_detail_row(f"Gastos menores ({n})",
                                                "-" + money(sum(e.amount for e in expenses))))
            box = QFrame()
            box.setStyleSheet(f"background:{PRIMARY_SOFT}; border-radius:12px;")
            bl = QHBoxLayout(box)
            bl.setContentsMargins(16, 12, 16, 12)
            lab = QLabel("Debería haber en caja")
            lab.setStyleSheet(f"color:{PRIMARY_DARK}; font-size:14px; font-weight:600; background:transparent;")
            val = QLabel(money(summary.expected_cash))
            val.setStyleSheet(f"color:{PRIMARY_DARK}; font-size:24px; font-weight:800; background:transparent;")
            bl.addWidget(lab)
            bl.addStretch()
            bl.addWidget(val)
            self.body.addSpacing(4)
            self.body.addWidget(box)
        note = QLabel("Solo consulta: la caja sigue abierta.")
        note.setObjectName("muted")
        note.setStyleSheet("font-size:12px;")
        self.body.addWidget(note)
        self.add_buttons("Listo")


class MissingFundDialog(StyledDialog):
    """La sesión se abrió (en Odoo) sin fondo inicial: pedirlo ahora."""

    def __init__(self, parent, session: dict):
        super().__init__(parent)
        self.setFixedWidth(520)
        self.no_fund = False
        self.body.addWidget(section("Fondo inicial"))
        title = QLabel("La caja se abrió sin fondo")
        title.setObjectName("h1")
        self.body.addWidget(title)
        hint = QLabel(f"La sesión {session.get('name', '')} se abrió {when_text(session_local_start(session))} "
                      "con $0 de efectivo inicial. Si la caja partió con dinero, ingrésalo para que el "
                      "cierre cuadre.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        self.body.addSpacing(4)
        self.amount = MoneyInput()
        self.body.addWidget(self.amount)
        self.add_buttons("Registrar", "Sin fondo")
        self.cancel_btn.clicked.disconnect()
        self.cancel_btn.clicked.connect(self._no_fund)
        self.ok_btn.setEnabled(False)
        self.amount.textChanged.connect(lambda: self.ok_btn.setEnabled((self.amount.value() or 0) > 0))
        self.amount.setFocus()

    def _no_fund(self):
        self.no_fund = True
        self.reject()


class ExpenseDialog(StyledDialog):
    """Gasto menor: dinero que sale de la caja (bolsas, encomienda, etc.) y lista de los de hoy."""

    def __init__(self, parent, expenses: list[Expense]):
        super().__init__(parent)
        self.setFixedWidth(500)
        self.to_cancel: Expense | None = None
        self.body.addWidget(section("Gasto menor"))
        title = QLabel("Sacar dinero de la caja")
        title.setObjectName("h1")
        self.body.addWidget(title)
        hint = QLabel("Para compras chicas pagadas con el efectivo de la caja. "
                      "Se descuenta de lo que debería haber al cerrar.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        self.body.addSpacing(4)
        self.amount = MoneyInput()
        self.body.addWidget(self.amount)
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("¿En qué se usó? Ej: bolsas, encomienda")
        self.reason.setMaxLength(80)
        self.body.addWidget(self.reason)
        self.add_buttons("Registrar gasto", "Cerrar")
        self.ok_btn.setEnabled(False)
        self.amount.textChanged.connect(self._update)
        self.reason.textChanged.connect(self._update)
        self.reason.returnPressed.connect(lambda: self.ok_btn.isEnabled() and self.accept())

        if expenses:
            self.body.addSpacing(10)
            self.body.addWidget(_separator())
            active = sum(e.amount for e in expenses if not e.cancelled)
            head = QHBoxLayout()
            head.addWidget(section("Gastos de esta caja"))
            head.addStretch()
            tot = QLabel(money(active))
            tot.setStyleSheet("font-size:14px; font-weight:700;")
            head.addWidget(tot)
            self.body.addLayout(head)
            for e in expenses[-8:]:
                row = QHBoxLayout()
                row.setSpacing(10)
                name = QLabel(e.description)
                name.setMinimumWidth(10)
                val = QLabel(money(e.amount))
                if e.cancelled:
                    name.setStyleSheet(f"color:{MUTED}; text-decoration: line-through; font-size:14px;")
                    val.setStyleSheet(f"color:{MUTED}; text-decoration: line-through; font-size:14px;")
                else:
                    name.setStyleSheet("font-size:14px;")
                    val.setStyleSheet("font-size:14px; font-weight:600;")
                row.addWidget(name, 1)
                row.addWidget(val)
                if e.cancelled:
                    tag = QLabel("Anulado")
                    tag.setFixedWidth(64)
                    tag.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    tag.setStyleSheet(f"color:{MUTED}; font-size:12px;")
                    row.addWidget(tag)
                else:
                    rm = QPushButton("Quitar")
                    rm.setObjectName("rest")
                    rm.setFixedWidth(64)
                    rm.setCursor(Qt.CursorShape.PointingHandCursor)
                    rm.setToolTip("Anular este gasto (el dinero vuelve a la caja)")
                    rm.clicked.connect(lambda _=False, ex=e: self._cancel(ex))
                    row.addWidget(rm)
                self.body.addLayout(row)
        self.amount.setFocus()

    def _cancel(self, expense: Expense):
        self.to_cancel = expense
        self.done(2)

    def _update(self):
        self.ok_btn.setEnabled((self.amount.value() or 0) > 0 and bool(self.reason.text().strip()))

    def values(self) -> tuple[float, str]:
        return self.amount.value() or 0.0, self.reason.text().strip()


class CancelExpenseDialog(StyledDialog):
    def __init__(self, parent, expense: Expense):
        super().__init__(parent)
        self.setFixedWidth(460)
        self.body.addWidget(section("Quitar gasto"))
        title = QLabel(f"¿Anular {money(expense.amount)}?")
        title.setObjectName("h1")
        self.body.addWidget(title)
        self.body.addLayout(_detail_row("Gasto", expense.description))
        note = QLabel("El dinero vuelve a contar como efectivo en la caja. En Odoo queda el gasto "
                      "y su anulación, como rastro.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        self.body.addWidget(note)
        self.add_buttons("Anular gasto", "Volver", ok_style="danger")


def add_book_numbers(body: QVBoxLayout, ledger: ReceiptLedger) -> BookNumbers:
    """Título, campos y ayuda para confirmar el último recibo de cada talonario."""
    if not ledger.books:
        return BookNumbers(ledger)
    label = QLabel("Último recibo usado")
    label.setStyleSheet("font-size:15px; font-weight:700;")
    body.addWidget(label)
    numbers = BookNumbers(ledger)
    body.addWidget(numbers)
    hint = QLabel("La app propone el último registrado. Compáralo con cada talonario.")
    hint.setObjectName("muted")
    hint.setWordWrap(True)
    hint.setStyleSheet("font-size:12px;")
    body.addWidget(hint)
    return numbers


class StartReceiptsDialog(StyledDialog):
    """La caja ya estaba abierta y falta confirmar por dónde van los talonarios."""

    def __init__(self, parent, ledger: ReceiptLedger):
        super().__init__(parent)
        self.setFixedWidth(480)
        self.body.addWidget(section("Talonarios"))
        title = QLabel("¿Por dónde van los recibos?")
        title.setObjectName("h1")
        self.body.addWidget(title)
        self.body.addSpacing(4)
        self.numbers = add_book_numbers(self.body, ledger)
        self.add_buttons("Confirmar", "Ahora no")
        self.numbers.changed.connect(lambda: self.ok_btn.setEnabled(self.numbers.complete()))
        self.ok_btn.setEnabled(self.numbers.complete())


def short_list(numbers: list[int], limit: int = 8) -> str:
    extra = len(numbers) - limit
    return ", ".join(map(str, numbers[:limit])) + (f" y {extra} más" if extra > 0 else "")


class SettingsDialog(StyledDialog):
    """Configuración de la caja: la planilla de ventas diarias y la clave para escribir en ella."""

    def __init__(self, parent, sheet_id: str = "", key_path: Path = SHEET_KEY_PATH):
        super().__init__(parent)
        self.setFixedWidth(580)
        self.sheet_id = sheet_id
        self.key_path = key_path          # clave en uso, o la recién elegida
        self.body.addWidget(section("Configuración"))
        title = QLabel("Planilla de ventas")
        title.setObjectName("h1")
        self.body.addWidget(title)
        self._heading("1. Enlace o código de la planilla")
        self.sheet = QLineEdit(sheet_id)
        self.sheet.setObjectName("small")
        self.sheet.setPlaceholderText("https://docs.google.com/spreadsheets/d/…")
        self.sheet.setCursorPosition(0)
        self.sheet.textChanged.connect(self._check)
        self.body.addWidget(self.sheet)
        self.state, self.open_btn = self._line("Abrir para revisar")
        self.open_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(sheet_url(self.sheet_id))))
        self._heading("2. Credencial de Google (archivo .json)")
        self.key_state, self.key_btn = self._line("Subir credencial…")
        self.key_btn.clicked.connect(self._pick_key)
        self._heading("3. Planilla compartida como Editor con")
        self.share_state, self.copy_btn = self._line("Copiar correo")
        self.copy_btn.clicked.connect(self._copy_email)
        self.test_state, self.test_btn = self._line("Probar conexión")
        self.test_btn.clicked.connect(self._test)
        self.add_buttons("Guardar", "Cancelar")
        self._check()
        self.sheet.setFocus()

    def _heading(self, text: str):
        label = QLabel(text)
        label.setStyleSheet("font-size:14px; font-weight:700; padding-top:6px;")
        self.body.addWidget(label)

    def _line(self, button: str) -> tuple[QLabel, QPushButton]:
        row = QHBoxLayout()
        label = QLabel("")
        label.setWordWrap(True)
        btn = QPushButton(button)
        btn.setObjectName("toggle")
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        row.addWidget(label, 1)
        row.addWidget(btn)
        self.body.addLayout(row)
        return label, btn

    @staticmethod
    def _say(label: QLabel, text: str, color: str):
        label.setText(text)
        label.setStyleSheet(f"font-size:13px; font-weight:600; color:{color};")

    def _check(self):
        text = self.sheet.text().strip()
        self.sheet_id = parse_sheet_id(text) or ""
        ok = bool(self.sheet_id) or not text   # vacío = no anotar en ninguna planilla
        self.ok_btn.setEnabled(ok)
        self.open_btn.setVisible(bool(self.sheet_id))
        self._say(self.state, "✓ Código reconocido" if self.sheet_id
                  else "Sin planilla: la app no anota en ninguna." if ok
                  else "Eso no parece una planilla de Google.", GREEN if self.sheet_id else MUTED if ok else RED)
        email = key_email(self.key_path)
        self._say(self.key_state, "✓ Credencial cargada" if email else "Falta la credencial.", GREEN if email else MUTED)
        self._say(self.share_state, email or "Primero sube la credencial.", INK if email else MUTED)
        self.copy_btn.setVisible(bool(email))
        self.test_btn.setEnabled(bool(email and self.sheet_id))
        self._say(self.test_state, "", MUTED)

    def _pick_key(self):
        path, _ = QFileDialog.getOpenFileName(self, "Credencial de Google", "", "Credencial (*.json)")
        if path:
            self.use_key(Path(path))

    def use_key(self, path: Path):
        if key_email(path):
            self.key_path = path
            self._check()
        else:
            self._say(self.key_state, "Ese archivo no es la credencial de una cuenta de servicio.", RED)

    def _copy_email(self):
        QApplication.clipboard().setText(key_email(self.key_path))
        self.copy_btn.setText("Copiado ✓")

    def _test(self):
        self.test_btn.setEnabled(False)
        self._say(self.test_state, "Probando…", MUTED)
        task = Task(SheetClient(self.key_path, self.sheet_id).check)
        task.signals.done.connect(lambda name: self._tested(f"✓ Conectada: {name}", GREEN))
        task.signals.failed.connect(lambda msg: self._tested(msg, RED))
        self._task = task
        QThreadPool.globalInstance().start(task)

    def _tested(self, text: str, color: str):
        self.test_btn.setEnabled(True)
        self._say(self.test_state, text, color)


def entry_text(entry: dict) -> str:
    folio = f"Recibo {entry['folio']}" if entry.get("folio") else "Sin recibo"
    if entry["evento"] == "nulo":
        return f"{folio} (nulo)  ·  {entry['talonario']}"
    pays = " + ".join(f"{p['medio']} {money(p['monto'])}" for p in entry["pagos"])
    return f"{folio}  ·  {entry['talonario']}  ·  {pays}  ·  {entry['documento']}"


class SheetStatusDialog(StyledDialog):
    """Lo que falta anotar en la planilla y lo que tiene que revisar una persona."""

    def __init__(self, parent, ledger: ReceiptLedger, error: str = ""):
        super().__init__(parent)
        self.setFixedWidth(600)
        self.ledger = ledger
        self.body.addWidget(section("Planilla"))
        queued, review = ledger.queued(), ledger.to_review()
        title = QLabel("Todo anotado" if not queued and not review else "Ventas en la planilla")
        title.setObjectName("h1")
        self.body.addWidget(title)
        if queued:
            n = len(queued)
            text = QLabel(f"{n} venta{'s' if n != 1 else ''} por anotar. La app lo reintenta sola cada minuto."
                          + (f"\n{error}" if error else ""))
            text.setWordWrap(True)
            text.setStyleSheet("font-size:14px;")
            self.body.addWidget(text)
        if review:
            self.body.addSpacing(4)
            self.body.addWidget(section("Anótalas a mano"))
            for entry, why in review[:5]:
                self._review_row(entry, why)
            if len(review) > 5:
                more = QLabel(f"… y {len(review) - 5} más")
                more.setObjectName("muted")
                self.body.addWidget(more)
        self.add_buttons("Listo")

    def _review_row(self, entry: dict, why: str):
        row = QHBoxLayout()
        text = QLabel(f"<b>{entry_text(entry)}</b><br><span style='color:#92400e'>{why}</span>")
        text.setWordWrap(True)
        text.setStyleSheet("font-size:13px;")
        btn = QPushButton("Ya está")
        btn.setObjectName("headbtn")
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        def solved():
            self.ledger.sheet_result(entry["id"], SOLVED)
            btn.setText("✓")
            btn.setEnabled(False)

        btn.clicked.connect(solved)
        row.addWidget(text, 1)
        row.addWidget(btn)
        self.body.addLayout(row)


class ReceiptsDialog(StyledDialog):
    """Estado de los talonarios: marcar un recibo nulo o corregir el último número."""

    def __init__(self, parent, ledger: ReceiptLedger, cashier: str, book: str = ""):
        super().__init__(parent)
        self.setFixedWidth(560)
        self.ledger, self.cashier = ledger, cashier
        self.body.addWidget(section("Recibos"))
        title = QLabel("Talonarios")
        title.setObjectName("h1")
        self.body.addWidget(title)
        self.picker = BookPicker(ledger.books, book or ledger.books[0])
        self.picker.changed.connect(lambda _: self._load())
        self.body.addWidget(self.picker)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setStyleSheet("font-size:14px;")
        self.body.addWidget(self.info)
        self.body.addSpacing(4)
        self.void_input, self.void_btn = self._action("Recibo nulo", "Marcar nulo", self._void)
        self.fix_input, self.fix_btn = self._action("Último usado", "Corregir", self._fix)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        self.message.setStyleSheet("font-size:13px; font-weight:600;")
        self.body.addWidget(self.message)
        self.add_buttons("Listo")
        # Enter en un campo no debe cerrar la ventana: ejecuta la acción de su fila.
        self.ok_btn.setDefault(False)
        self.ok_btn.setAutoDefault(False)
        self._load()
        self.void_input.setFocus()

    def _action(self, label: str, button: str, slot) -> tuple[ReceiptInput, QPushButton]:
        row = QHBoxLayout()
        text = QLabel(label)
        text.setStyleSheet("font-size:14px; font-weight:600;")
        field = ReceiptInput()
        field.setObjectName("small")
        field.setFixedWidth(150)
        field.returnPressed.connect(slot)
        btn = QPushButton(button)
        btn.setObjectName("headbtn")
        btn.setFixedSize(120, 42)
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        row.addWidget(text, 1)
        row.addWidget(field)
        row.addWidget(btn)
        self.body.addLayout(row)
        return field, btn

    def _load(self, message: str = "", error: bool = False):
        book = self.picker.book
        last, pending = self.ledger.last(book), self.ledger.pending(book)
        text = "Todavía no hay recibos registrados." if last is None else f"Último usado: <b>{last}</b>  ·  sigue el <b>{last + 1}</b>"
        if pending:
            text += f"<br><span style='color:#92400e'>Pendientes: {short_list(pending)}</span>"
        self.info.setText(text)
        self.void_input.setText(str(pending[0]) if pending else "" if last is None else str(last + 1))
        self.fix_input.setText("" if last is None else str(last))
        self.message.setText(message)
        self.message.setStyleSheet(f"font-size:13px; font-weight:600; color:{RED if error else GREEN};")

    def _void(self):
        number, book = self.void_input.number(), self.picker.book
        if number is None:
            return
        try:
            self.ledger.void(book, number, self.cashier)
        except ValueError as exc:
            return self._load(str(exc), error=True)
        self._load(f"Recibo {number} de {book} marcado como nulo.")

    def _fix(self):
        number, book = self.fix_input.number(), self.picker.book
        if number is None or number == self.ledger.last(book):
            return
        self.ledger.start({book: number}, self.cashier)
        self._load(f"Listo: en {book} sigue el {number + 1}.")


class OpenCashDialog(StyledDialog):
    """Apertura del día: pide el fondo inicial (efectivo con que parte la caja)."""

    def __init__(self, parent, suggested: float, ledger: ReceiptLedger):
        super().__init__(parent)
        self.setFixedWidth(480)
        self.body.addWidget(section("Abrir caja"))
        now = datetime.now()
        title = QLabel(f"Caja de hoy, {DIAS[now.weekday()]} {now:%d/%m}")
        title.setObjectName("h1")
        self.body.addWidget(title)
        hint = QLabel("La caja está cerrada. Cuenta el efectivo con que parte el día (fondo inicial).")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        self.body.addSpacing(4)
        label = QLabel("Fondo inicial")
        label.setStyleSheet("font-size:15px; font-weight:700;")
        self.body.addWidget(label)
        self.amount = MoneyInput(suggested)
        if not suggested:
            self.amount.setText("$0")
        self.body.addWidget(self.amount)
        if suggested:
            s = QLabel(f"Sugerido: lo contado en el último cierre ({money(suggested)}).")
            s.setObjectName("muted")
            s.setStyleSheet("font-size:12px;")
            self.body.addWidget(s)
        self.body.addSpacing(6)
        self.numbers = add_book_numbers(self.body, ledger)
        self.add_buttons("Abrir caja", "Ahora no")
        self.amount.setFocus()
        self.amount.selectAll()
        self.amount.textChanged.connect(lambda: self._check())
        self.numbers.changed.connect(self._check)
        self._check()

    def _check(self):
        self.ok_btn.setEnabled(self.amount.value() is not None and self.numbers.complete())

    def value(self) -> float:
        return self.amount.value() or 0.0


class UpdateDialog(StyledDialog):
    """Aviso de versión nueva: muestra novedades, descarga con progreso e instala."""

    def __init__(self, parent, act: "actualizador.Actualizacion"):
        super().__init__(parent)
        self.setFixedWidth(500)
        self.act = act
        self.installer: Path | None = None
        self.body.addWidget(section("Actualización disponible"))
        title = QLabel(f"Caja {act.version}")
        title.setObjectName("h1")
        self.body.addWidget(title)
        current = QLabel(f"Tienes la versión {__version__}")
        current.setObjectName("muted")
        self.body.addWidget(current)
        if act.notas:
            notes = QLabel(act.notas[:800])
            notes.setWordWrap(True)
            notes.setTextFormat(Qt.TextFormat.MarkdownText)
            notes.setStyleSheet(f"background:{BG}; border-radius:12px; padding:12px; font-size:13px;")
            self.body.addSpacing(4)
            self.body.addWidget(notes)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.body.addWidget(self.progress)
        self.error = QLabel("")
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.body.addWidget(self.error)
        self.add_buttons("Actualizar", "Más tarde")
        self.ok_button = self.ok_btn
        self.later_button = self.cancel_btn
        note = QLabel("La caja se cierra unos segundos y vuelve a abrirse sola.")
        note.setObjectName("muted")
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(note)

    def accept(self):   # "Actualizar": primero descargar, después cerrar el diálogo
        if self.installer:
            return super().accept()
        self.ok_button.setEnabled(False)
        self.later_button.setEnabled(False)
        self.ok_button.setText("Descargando…")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.error.clear()

        signals = _Signals()
        progress_signal = _Progress()
        progress_signal.changed.connect(self._on_progress)

        def work():
            return actualizador.descargar(
                self.act, DATA_DIR / "updates",
                lambda done, total: progress_signal.changed.emit(done, total))

        def done(path):
            self.installer = path
            super(UpdateDialog, self).accept()

        def failed(msg):
            self.progress.setVisible(False)
            self.ok_button.setEnabled(True)
            self.later_button.setEnabled(True)
            self.ok_button.setText("Reintentar")
            self.error.setText(f"No se pudo descargar: {msg}")

        task = Task(work)
        task.signals.done.connect(done)
        task.signals.failed.connect(failed)
        self._task = task          # que no lo recolecte el GC
        self._progress_signal = progress_signal
        QThreadPool.globalInstance().start(task)

    def _on_progress(self, done: int, total: int):
        if total:
            self.progress.setRange(0, 100)
            self.progress.setValue(int(done * 100 / total))
            self.progress.setFormat(f"{done / 1_048_576:.1f} de {total / 1_048_576:.1f} MB")


class NoticeDialog(StyledDialog):
    """Aviso simple (éxito o error) con un solo botón."""

    def __init__(self, parent, title: str, message: str, kind: str = "ok", big: str = ""):
        super().__init__(parent)
        self.setFixedWidth(440)
        color, soft, icon = {
            "ok": (GREEN, "#ecfdf5", "✓"),
            "error": (RED, "#fef2f2", "!"),
        }.get(kind, (PRIMARY, PRIMARY_SOFT, "i"))
        badge = QLabel(icon)
        badge.setFixedSize(52, 52)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setStyleSheet(f"background:{soft}; color:{color}; border-radius:26px;"
                            "font-size:24px; font-weight:800;")
        self.body.addWidget(badge, alignment=Qt.AlignmentFlag.AlignHCenter)
        head = QLabel(title)
        head.setObjectName("h1")
        head.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(head)
        if big:
            b = QLabel(big)
            b.setAlignment(Qt.AlignmentFlag.AlignCenter)
            b.setStyleSheet(f"font-size:40px; font-weight:800; color:{color};")
            self.body.addWidget(b)
        text = QLabel(message)
        text.setObjectName("muted")
        text.setStyleSheet("font-size:14px;")
        text.setWordWrap(True)
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(text)
        self.add_buttons("Entendido", ok_style="pay" if kind != "error" else "danger")


# ── Tareas en segundo plano ──────────────────────────────────────────────────

class _Signals(QObject):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)


class _Progress(QObject):
    changed = pyqtSignal(int, int)


class Task(QRunnable):
    def __init__(self, fn, *args):
        super().__init__()
        self.fn, self.args = fn, args
        self.signals = _Signals()

    def run(self):
        try:
            result = self.fn(*self.args)
        except Exception as exc:
            log.exception("Error en tarea")
            self.signals.failed.emit(str(exc))
        else:
            self.signals.done.emit(result)


# ── Login ────────────────────────────────────────────────────────────────────

class LoginDialog(QDialog):
    def __init__(self, user: str = "", error: str = ""):
        super().__init__()
        self.setWindowTitle("Caja")
        self.setFixedWidth(420)
        self.rpc: OdooRPC | None = None

        panel = QFrame()
        panel.setObjectName("panel")
        add_shadow(panel)
        v = QVBoxLayout(panel)
        v.setContentsMargins(32, 30, 32, 30)
        v.setSpacing(10)
        title = QLabel("Caja")
        title.setObjectName("h1")
        v.addWidget(title)
        sub = QLabel("Entra con tu usuario de Odoo")
        sub.setObjectName("muted")
        v.addWidget(sub)
        v.addSpacing(10)

        v.addWidget(section("Usuario"))
        self.user = QLineEdit()
        self.user.setObjectName("small")
        self.user.setPlaceholderText("correo@empresa.cl")
        v.addWidget(self.user)
        v.addWidget(section("Contraseña"))
        self.password = QLineEdit()
        self.password.setObjectName("small")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.returnPressed.connect(self._login)
        v.addWidget(self.password)

        self.remember = QCheckBox("Recordar en este equipo")
        self.remember.setChecked(True)
        self.remember.setEnabled(keyring is not None)
        v.addWidget(self.remember)

        self.error = QLabel("")
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        v.addWidget(self.error)

        self.button = QPushButton("Entrar")
        self.button.setObjectName("pay")
        self.button.clicked.connect(self._login)
        v.addWidget(self.button)

        self.user.setText(user)
        self.error.setText(error)
        if user:
            self.password.setFocus()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addWidget(panel)

    def _login(self):
        if not self.user.text().strip() or not self.password.text():
            self.error.setText("Ingresa usuario y contraseña.")
            return
        self.button.setEnabled(False)
        self.button.setText("Entrando…")
        QApplication.processEvents()
        rpc = OdooRPC(ODOO_URL, ODOO_DB, self.user.text().strip(), self.password.text())
        try:
            rpc.authenticate()
        except Exception as exc:
            self.error.setText(f"No se pudo entrar: {exc}")
            self.button.setEnabled(True)
            self.button.setText("Entrar")
            return
        if self.remember.isChecked():
            save_credentials(self.user.text().strip(), self.password.text())
        else:
            forget_password(self.user.text().strip())
        self.rpc = rpc
        self.accept()


# ── Tarjeta de cotización (lista izquierda) ──────────────────────────────────

class OrderCard(QFrame):
    def __init__(self, order: dict):
        super().__init__()
        self.setObjectName("order")
        self.setProperty("selected", False)
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 14, 18, 14)
        v.setSpacing(6)

        top = QHBoxLayout()
        name = QLabel(order["name"])
        name.setStyleSheet("font-size:16px; font-weight:700;")
        top.addWidget(name)
        top.addStretch()
        top.addWidget(make_chip(order.get("origin", "")))
        v.addLayout(top)

        bottom = QHBoxLayout()
        partner = (order.get("partner_id") or [0, "Sin cliente"])[1]
        info = QLabel(f"{partner}  ·  {created_text(order.get('create_date') or order.get('date_order'))}")
        info.setObjectName("muted")
        info.setMinimumWidth(1)  # que el nombre largo no empuje el total
        info.setToolTip(info.text())
        total = QLabel(money(order["amount_total"]))
        total.setStyleSheet("font-size:18px; font-weight:700;")
        bottom.addWidget(info, 1)
        bottom.addWidget(total)
        v.addLayout(bottom)

    def set_selected(self, selected: bool):
        self.setProperty("selected", selected)
        self.style().unpolish(self)
        self.style().polish(self)


# ── Botón de medio de pago ───────────────────────────────────────────────────

class MethodButton(QPushButton):
    def __init__(self, icon: str, text: str, key: str):
        super().__init__()
        self.setObjectName("method")
        self.setCheckable(True)
        self.setMinimumHeight(104)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        v = QVBoxLayout(self)
        v.setSpacing(2)
        self.icon = QLabel(icon)
        self.icon.setStyleSheet("font-size:28px; background:transparent;")
        self.text = QLabel(text)
        self.text.setStyleSheet("font-size:15px; font-weight:600; background:transparent;")
        self.hint = QLabel(key)
        self.hint.setStyleSheet(f"font-size:11px; color:{MUTED}; background:transparent;")
        for w in (self.icon, self.text, self.hint):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            v.addWidget(w)
        self.toggled.connect(self._restyle)
        self.missing = False
        self.key_hint = key

    def set_missing(self, missing: bool):
        self.missing = missing
        self.hint.setText("No configurado" if missing else self.key_hint)
        self._restyle(self.isChecked())

    def _restyle(self, checked: bool):
        color = PRIMARY if checked else (MUTED if getattr(self, "missing", False) else INK)
        self.text.setStyleSheet(f"font-size:15px; font-weight:600; background:transparent; color:{color};")


# ── Panel de cobro (derecha) ─────────────────────────────────────────────────

# ── Productos de la venta ──────────────────────────────────────────────────────

class ProductsList(QWidget):
    """Productos de la venta: columna izquierda dentro del panel de la venta."""
    QTY_WIDTH = 56
    TOTAL_WIDTH = 96

    def __init__(self):
        super().__init__()
        self.order_id: int | None = None

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        header = QHBoxLayout()
        header.addWidget(section("Productos"))
        header.addStretch()
        self.count = QLabel("")
        self.count.setObjectName("muted")
        header.addWidget(self.count)
        v.addLayout(header)

        self.stack = QStackedWidget()
        self.message = QLabel("")
        self.message.setObjectName("muted")
        self.message.setWordWrap(True)
        self.message.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.stack.addWidget(self.message)

        table = QWidget()
        tv = QVBoxLayout(table)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(0)
        tv.addWidget(self._row("Cant.", "Producto", "Total", header=True))
        self.scroll = QScrollArea()
        self.scroll.setObjectName("lines")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        tv.addWidget(self.scroll, 1)
        self.stack.addWidget(table)
        v.addWidget(self.stack, 1)
        self.clear()

    def _row(self, qty: str, name: str, total: str, header: bool = False) -> QFrame:
        row = QFrame()
        row.setObjectName("linehead" if header else "line")
        row.setStyleSheet(f"QFrame#{row.objectName()} {{ border: none; "
                          f"border-bottom: {2 if header else 1}px solid {LINE}; }}")
        h = QHBoxLayout(row)
        h.setContentsMargins(6, 6 if header else 10, 6, 6 if header else 10)
        h.setSpacing(12)
        labels = []
        for text, width, align in (
            (qty, self.QTY_WIDTH, Qt.AlignmentFlag.AlignRight),
            (name, None, Qt.AlignmentFlag.AlignLeft),
            (total, self.TOTAL_WIDTH, Qt.AlignmentFlag.AlignRight),
        ):
            label = QLabel(text)
            label.setAlignment(align | Qt.AlignmentFlag.AlignTop)
            if width:
                label.setFixedWidth(width)
            else:
                label.setWordWrap(True)
                label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            h.addWidget(label, 0 if width else 1)
            labels.append(label)
        if header:
            for label in labels:
                label.setObjectName("section")
        else:
            labels[0].setStyleSheet("font-size:15px; font-weight:700;")
            labels[1].setStyleSheet("font-size:15px;")
            labels[2].setStyleSheet("font-size:15px;")
        return row

    def _show_message(self, text: str):
        self.message.setText(text)
        self.stack.setCurrentIndex(0)

    def clear(self):
        self.order_id = None
        self.count.setText("")
        self._show_message("Elige una cotización para ver sus productos")

    def load(self, order: dict):
        self.order_id = order["id"]
        self.count.setText("")
        self._show_message("Cargando productos…")

    def set_lines(self, order_id: int, rows: list[dict]):
        """Muestra los productos del pedido (llegan en segundo plano)."""
        if self.order_id != order_id:
            return   # el cajero ya eligió otro pedido
        items = display_lines(rows)
        if not items:
            self._show_message("El pedido no tiene productos.")
            return
        body = QWidget()
        body.setObjectName("linesbody")
        bv = QVBoxLayout(body)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(0)
        for line in items:
            bv.addWidget(self._row(line.qty, line.name, money(line.total)))
        bv.addStretch()
        self.scroll.setWidget(body)   # reemplaza (y libera) las filas anteriores
        self.stack.setCurrentIndex(1)
        n = len(items)
        self.count.setText(f"{n} línea{'s' if n != 1 else ''}")

    def set_error(self, order_id: int, msg: str):
        if self.order_id == order_id:
            self._show_message(f"No se pudieron cargar los productos:\n{msg}")


class SplitRow(QFrame):
    """Una fila del pago mixto: medio, N° de operación (si no es efectivo), monto y botón Resto."""

    changed = pyqtSignal()
    rest_requested = pyqtSignal(object)
    submit = pyqtSignal()

    def __init__(self, key: str, icon: str, label: str):
        super().__init__()
        self.key = key
        self.method: PaymentMethod | None = None
        self.setObjectName("payrow")
        self.setProperty("active", False)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 12, 8)
        outer.setSpacing(6)
        h = QHBoxLayout()
        h.setSpacing(10)
        outer.addLayout(h)
        ic = QLabel(icon)
        ic.setStyleSheet("font-size:20px; background:transparent;")
        h.addWidget(ic)
        self.name = QLabel(label)
        self.name.setMinimumWidth(90)
        h.addWidget(self.name, 1)
        self.amount = QLineEdit()
        self.amount.setPlaceholderText("$0")
        self.amount.setMinimumWidth(110)
        self.amount.setMaximumWidth(150)
        self.amount.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.amount.setStyleSheet("font-size:17px; padding:6px 10px;")
        self.amount.textEdited.connect(self._on_edit)
        self.amount.returnPressed.connect(self.submit.emit)
        h.addWidget(self.amount)
        self.rest = QPushButton("Resto")
        self.rest.setObjectName("rest")
        self.rest.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rest.setToolTip("Completar con lo que falta")
        self.rest.clicked.connect(lambda: self.rest_requested.emit(self))
        h.addWidget(self.rest)
        # N° de operación en una segunda línea (no aplica al efectivo).
        self.reference = QLineEdit()
        self.reference.setObjectName("small")
        self.reference.setPlaceholderText("N° de operación (opcional)")
        self.reference.returnPressed.connect(self.submit.emit)
        if key == "efectivo":
            self.reference.setVisible(False)
        else:
            outer.addWidget(self.reference)
        self._restyle()

    def set_method(self, method: PaymentMethod | None):
        self.method = method
        missing = method is None
        for w in (self.amount, self.rest, self.reference):
            w.setEnabled(not missing)
        self.setProperty("missing", missing)
        self.setToolTip("No configurado en la sesión POS" if missing else f"Medio en Odoo: {method.name}")
        self._restyle()

    def value(self) -> float:
        return parse_money(self.amount.text())

    def set_value(self, value: float):
        self.amount.setText(money(value) if value > 0 else "")
        self._restyle()
        self.changed.emit()

    def clear(self):
        self.amount.clear()
        self.reference.clear()
        self._restyle()

    def _on_edit(self, text: str):
        value = parse_money(text)
        self.amount.setText(money(value) if value else "")
        self._restyle()
        self.changed.emit()

    def _restyle(self):
        active = self.value() > 0
        self.setProperty("active", active)
        color = PRIMARY if active else (MUTED if self.method is None else INK)
        self.name.setStyleSheet(f"font-size:15px; font-weight:600; background:transparent; color:{color};")
        self.style().unpolish(self)
        self.style().polish(self)

    def payment(self) -> PaymentLine | None:
        if not self.method or self.value() <= 0:
            return None
        return PaymentLine(self.method.id, self.method.name, self.method.is_cash, self.value(),
                           "" if self.method.is_cash else self.reference.text().strip())


class SalePanel(QFrame):
    """La venta seleccionada: encabezado, productos (izquierda) y cobro (derecha)."""
    charge_requested = pyqtSignal(list, bool)   # list[PaymentLine], factura?
    cancel_requested = pyqtSignal()

    def __init__(self, cashier: str):
        super().__init__()
        self.setObjectName("panel")
        add_shadow(self)
        self.order: dict | None = None
        self.methods: dict[str, PaymentMethod | None] = {}
        self.all_methods: list[PaymentMethod] = []
        self._selected_key: str | None = None

        self.stack = QStackedWidget()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.stack)

        # Estado vacío
        empty = QWidget()
        ev = QVBoxLayout(empty)
        ev.addStretch()
        icon = QLabel("🧾")
        icon.setStyleSheet("font-size:48px;")
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        msg = QLabel("Elige una cotización para cobrarla")
        msg.setStyleSheet(f"font-size:17px; font-weight:600; color:{MUTED};")
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ev.addWidget(icon)
        ev.addWidget(msg)
        ev.addStretch()
        self.stack.addWidget(empty)

        # Cobro
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(36, 30, 36, 30)
        v.setSpacing(10)

        top = QHBoxLayout()
        self.title = QLabel("")
        self.title.setObjectName("h1")
        self.chip_holder = QHBoxLayout()
        top.addWidget(self.title)
        top.addSpacing(10)
        top.addLayout(self.chip_holder)
        top.addStretch()
        cashier_label = QLabel(f"Cajero: {cashier}")
        cashier_label.setObjectName("muted")
        top.addWidget(cashier_label)
        v.addLayout(top)
        self.subtitle = QLabel("")
        self.subtitle.setObjectName("muted")
        v.addWidget(self.subtitle)
        v.addSpacing(14)

        cols = QHBoxLayout()
        cols.setSpacing(28)
        v.addLayout(cols, 1)
        self.products = ProductsList()
        cols.addWidget(self.products, 1)
        divider = QFrame()
        divider.setFixedWidth(1)
        divider.setStyleSheet(f"background:{LINE};")
        cols.addWidget(divider)
        pay_col = QWidget()
        pay_col.setMinimumWidth(400)
        cols.addWidget(pay_col, 1)
        v = QVBoxLayout(pay_col)   # desde aquí, la columna de cobro
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)

        v.addWidget(section("Total a pagar"))
        self.total = QLabel("")
        self.total.setObjectName("total")
        v.addWidget(self.total)
        v.addSpacing(8)

        head = QHBoxLayout()
        head.addWidget(section("Medio de pago"))
        head.addStretch()
        self.split_toggle = QPushButton("＋  Pago mixto (dividir)")
        self.split_toggle.setObjectName("toggle")
        self.split_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.split_toggle.setToolTip("Pagar con más de un medio, por ejemplo efectivo + tarjeta  (F4)")
        self.split_toggle.clicked.connect(lambda: self.set_split(not self.split))
        head.addWidget(self.split_toggle)
        v.addLayout(head)

        # Página 0: un medio (botones grandes) · Página 1: pago mixto (filas con monto)
        self.mode_stack = QStackedWidget()
        single = QWidget()
        sv = QVBoxLayout(single)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(10)
        self.mode_stack.addWidget(single)
        v.addWidget(self.mode_stack)
        outer_v = v
        v = sv

        row = QHBoxLayout()
        row.setSpacing(14)
        self.method_group = QButtonGroup(self)
        self.method_group.setExclusive(True)
        self.buttons = {
            "efectivo": MethodButton("💵", "Efectivo", "F1"),
            "transferencia": MethodButton("🏦", "Transferencia", "F2"),
            "tarjeta": MethodButton("💳", "Tarjeta", "F3"),
        }
        for key, btn in self.buttons.items():
            self.method_group.addButton(btn)
            btn.clicked.connect(lambda _=False, k=key: self.select_method(k))
            row.addWidget(btn)
        v.addLayout(row)
        v.addSpacing(8)

        # Detalle según medio: efectivo → recibido/vuelto ; otros → N° de operación
        self.detail = QStackedWidget()
        self.detail.setFixedHeight(100)
        cash = QWidget()
        ch = QHBoxLayout(cash)
        ch.setContentsMargins(0, 0, 0, 0)
        ch.setSpacing(18)
        col_a = QVBoxLayout()
        col_a.addWidget(section("Recibido"))
        self.received = QLineEdit()
        self.received.setPlaceholderText("$0")
        self.received.textEdited.connect(self._on_received_edited)
        self.received.returnPressed.connect(self._emit_charge)
        col_a.addWidget(self.received)
        col_a.addStretch()
        col_b = QVBoxLayout()
        col_b.addWidget(section("Vuelto"))
        self.change = QLabel("$0")
        self.change.setObjectName("change")
        col_b.addWidget(self.change)
        col_b.addStretch()
        ch.addLayout(col_a, 1)
        ch.addLayout(col_b, 1)
        self.detail.addWidget(cash)

        ref = QWidget()
        rv = QVBoxLayout(ref)
        rv.setContentsMargins(0, 0, 0, 0)
        self.ref_label = section("N° de operación (opcional)")
        rv.addWidget(self.ref_label)
        self.reference = QLineEdit()
        self.reference.setObjectName("small")
        self.reference.setPlaceholderText("Voucher o comprobante")
        self.reference.returnPressed.connect(self._emit_charge)
        rv.addWidget(self.reference)
        rv.addStretch()
        self.detail.addWidget(ref)
        pick = QLabel("Elige cómo pagó el cliente  (F1 · F2 · F3)")
        pick.setObjectName("muted")
        pick.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.detail.addWidget(pick)
        v.addWidget(self.detail)

        split = QWidget()
        spv = QVBoxLayout(split)
        spv.setContentsMargins(0, 0, 0, 0)
        spv.setSpacing(8)
        self.split = False
        self.split_rows: dict[str, SplitRow] = {}
        for key, icon, label in (("efectivo", "💵", "Efectivo"), ("tarjeta", "💳", "Tarjeta"),
                                 ("transferencia", "🏦", "Transferencia")):
            r = SplitRow(key, icon, label)
            r.changed.connect(self._update)
            r.rest_requested.connect(self._fill_rest)
            r.submit.connect(self._emit_charge)
            self.split_rows[key] = r
            spv.addWidget(r)
        self.split_summary = QLabel("")
        self.split_summary.setStyleSheet("border-radius:12px; padding:10px 14px; font-weight:600;")
        spv.addWidget(self.split_summary)
        self.mode_stack.addWidget(split)
        v = outer_v

        v.addWidget(section("Documento"))
        seg = QFrame()
        seg.setObjectName("segwrap")
        sh = QHBoxLayout(seg)
        sh.setContentsMargins(4, 4, 4, 4)
        sh.setSpacing(4)
        self.doc_group = QButtonGroup(seg)
        self.rb_boleta = QPushButton("Boleta")
        self.rb_factura = QPushButton("Factura")
        for b in (self.rb_boleta, self.rb_factura):
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            self.doc_group.addButton(b)
            sh.addWidget(b)
        self.rb_boleta.setChecked(True)
        v.addWidget(seg)

        v.addStretch()
        self.error = QLabel("")
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        v.addWidget(self.error)
        self.pay = QPushButton("Cobrar")
        self.pay.setObjectName("pay")
        self.pay.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pay.clicked.connect(self._emit_charge)
        v.addWidget(self.pay)
        self.cancel_btn = QPushButton("Anular pedido")
        self.cancel_btn.setObjectName("dangerlink")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setToolTip("El cliente no paga: cancela la cotización en Odoo")
        self.cancel_btn.clicked.connect(lambda: self.order and self.cancel_requested.emit())
        v.addWidget(self.cancel_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.stack.addWidget(body)

        for key, shortcut in (("efectivo", "F1"), ("transferencia", "F2"), ("tarjeta", "F3")):
            QShortcut(QKeySequence(shortcut), self, activated=lambda k=key: self._shortcut_method(k))
        QShortcut(QKeySequence("F4"), self, activated=lambda: self.order and self.set_split(not self.split))

    # ── Configuración ────────────────────────────────────────────────────

    def set_methods(self, methods: list[PaymentMethod]):
        self.all_methods = methods
        self.methods = classify_methods(methods)
        log.info("Medios de pago de la sesión: %s  ->  botones: %s",
                 [m.name for m in methods],
                 {k: (m.name if m else None) for k, m in self.methods.items()})
        for key, btn in self.buttons.items():
            method = self.methods.get(key)
            # Queda clicable aunque falte: al hacer clic explica qué configurar.
            btn.set_missing(method is None)
            btn.setToolTip(f"Medio en Odoo: {method.name}" if method else
                           "No hay un medio de pago así en la sesión POS (clic para ver por qué)")
        for key, r in self.split_rows.items():
            r.set_method(self.methods.get(key))

    def _explain_missing(self, key: str):
        label = self.buttons[key].text.text()
        if not getattr(self, "all_methods", None):
            NoticeDialog(self.window(), "La caja está cerrada",
                         "Abre la caja (botón «Abrir caja» a la izquierda) para empezar a cobrar.",
                         kind="info").exec()
            return
        names = ", ".join(m.name for m in getattr(self, "all_methods", [])) or "ninguno"
        NoticeDialog(
            self.window(), f"{label} no está disponible",
            f"La sesión de Punto de Venta abierta en Odoo no tiene un medio de pago de "
            f"{label.lower()}.\n\nMedios en la sesión: {names}.\n\n"
            f"Agrégalo en Odoo > Punto de Venta > Configuración > Puntos de venta > "
            f"(tu caja) > Métodos de pago, y vuelve a abrir la caja. Si ya existe con otro "
            f"nombre, indícalo en la configuración: CAJA_METODO_{key.upper()}=<nombre>.",
            kind="info").exec()

    # ── Pedido ───────────────────────────────────────────────────────────

    def clear(self):
        self.order = None
        self.stack.setCurrentIndex(0)

    def load(self, order: dict):
        self.order = order
        self.stack.setCurrentIndex(1)
        self.title.setText(order["name"])
        while self.chip_holder.count():
            w = self.chip_holder.takeAt(0).widget()
            if w:
                w.deleteLater()
        self.chip_holder.addWidget(make_chip(order.get("origin", "")))
        partner = (order.get("partner_id") or [0, "Sin cliente"])[1]
        seller = (order.get("user_id") or order.get("create_uid") or [0, "—"])[1]
        self.subtitle.setText(f"{partner}  ·  Vendedor: {seller}")
        self.total.setText(money(order["amount_total"]))
        self.received.clear()
        self.reference.clear()
        self.error.clear()
        self.rb_boleta.setChecked(True)
        # Sin medio preseleccionado: el cajero siempre debe elegir cómo pagó el cliente.
        self._selected_key = None
        self.method_group.setExclusive(False)
        for b in self.buttons.values():
            b.setChecked(False)
        self.method_group.setExclusive(True)
        self.detail.setCurrentIndex(2)
        for r in self.split_rows.values():
            r.clear()
        self.set_split(False)

    def set_split(self, on: bool):
        """Cambia entre un medio de pago y pago mixto."""
        self.split = on
        self.mode_stack.setCurrentIndex(1 if on else 0)
        self.split_toggle.setText("✕  Un solo medio" if on else "＋  Pago mixto (dividir)")
        if on:
            first = next((r for r in self.split_rows.values() if r.method), None)
            if first:
                first.amount.setFocus()
        self.error.clear()
        self._update()

    def _shortcut_method(self, key: str):
        if self.split:   # en pago mixto F1-F3 llevan al monto de ese medio
            r = self.split_rows.get(key)
            if r and r.method:
                r.amount.setFocus()
                r.amount.selectAll()
            return
        self.select_method(key)

    def _fill_rest(self, row: "SplitRow"):
        if not self.order:
            return
        others = sum(r.value() for r in self.split_rows.values() if r is not row and r.method)
        row.set_value(max(self.order["amount_total"] - others, 0))
        row.amount.setFocus()

    def select_method(self, key: str):
        if not self.order:
            return
        if not self.methods.get(key):
            # Deshacer el check que puso el clic y dejar el medio que estaba elegido.
            self.method_group.setExclusive(False)
            for k, b in self.buttons.items():
                b.setChecked(k == self._selected_key)
            self.method_group.setExclusive(True)
            self._explain_missing(key)
            return
        self._selected_key = key
        self.buttons[key].setChecked(True)
        is_cash = key == "efectivo"
        self.detail.setCurrentIndex(0 if is_cash else 1)
        (self.received if is_cash else self.reference).setFocus()
        self.error.clear()
        self._update()

    def current_key(self) -> str | None:
        return next((k for k, b in self.buttons.items() if b.isChecked()), None)

    def _on_received_edited(self, text: str):
        value = parse_money(text)
        self.received.setText(money(value) if value else "")
        self._update()

    def _update(self):
        if not self.order:
            return
        total = self.order["amount_total"]
        if self.split:
            payments = self.build_payments()
            summary = summarize_payments(total, payments)
            if summary.errors and payments:
                text, fg, bg = summary.errors[0], RED, "#fef2f2"
            elif not payments or summary.remaining > 0:
                text = f"Pagado {money(summary.paid)} de {money(total)}   ·   Falta {money(summary.remaining)}"
                fg, bg = "#b45309", "#fffbeb"
            elif summary.change > 0:
                text = f"Pagado {money(summary.paid)}   ·   Vuelto {money(summary.change)}"
                fg, bg = "#047857", "#ecfdf5"
            else:
                text, fg, bg = f"Pagado {money(summary.paid)} de {money(total)}   ·   ✓ Completo", "#047857", "#ecfdf5"
            self.split_summary.setText(text)
            self.split_summary.setStyleSheet(
                f"border-radius:12px; padding:10px 14px; font-weight:600; color:{fg}; background:{bg};")
            ok = bool(payments) and summary.ok
            if ok:
                self.pay.setText(f"Cobrar {money(total)}")
            elif not payments:
                self.pay.setText("Ingresa los montos")
            elif summary.remaining > 0:
                self.pay.setText(f"Faltan {money(summary.remaining)}")
            else:
                self.pay.setText("Revisa los montos")
            self.pay.setEnabled(ok)
            return
        key = self.current_key()
        if key == "efectivo":
            received = parse_money(self.received.text()) or total
            change = received - total
            self.change.setText(money(max(change, 0)))
            self.change.setStyleSheet(f"color:{GREEN if change >= 0 else RED};")
            ok = change >= 0
            self.pay.setText(f"Cobrar {money(total)}" if ok else f"Faltan {money(-change)}")
        elif key:
            ok = True
            self.pay.setText(f"Cobrar {money(total)}")
        else:
            ok = False
            self.pay.setText("Elige el medio de pago")
        self.pay.setEnabled(ok)

    def build_payment(self) -> PaymentLine | None:
        key = self.current_key()
        method = self.methods.get(key) if key else None
        if not self.order or not method:
            return None
        total = self.order["amount_total"]
        if key == "efectivo":
            amount = parse_money(self.received.text()) or total   # vacío = pago exacto
            return PaymentLine(method.id, method.name, True, amount)
        return PaymentLine(method.id, method.name, False, total, self.reference.text().strip())

    def build_payments(self) -> list[PaymentLine]:
        """Pagos a registrar: uno en modo normal, varios en pago mixto."""
        if self.split:
            return [p for p in (r.payment() for r in self.split_rows.values()) if p]
        p = self.build_payment()
        return [p] if p else []

    def _emit_charge(self):
        payments = self.build_payments()
        if payments and self.pay.isEnabled():
            self.charge_requested.emit(payments, self.rb_factura.isChecked())

    def set_busy(self, busy: bool, text: str = "Cobrando…"):
        self.pay.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)
        if busy:
            self.pay.setText(text)
        else:
            self._update()


# ── Ventana principal ────────────────────────────────────────────────────────

class CajaWindow(QWidget):
    logged_out = pyqtSignal()

    def __init__(self, rpc: OdooRPC, cashier: str):
        super().__init__()
        self.setObjectName("root")
        self.rpc = rpc
        self.cashier = cashier
        self.audit = AuditLog(AUDIT_PATH)
        self.service = CajaService(rpc, self.audit, ORIGINS)
        self.receipts = ReceiptLedger(RECEIPTS_PATH, BOOKS)
        self.receipts.sheet_id = self._active_sheet()
        self.sheet_client: SheetClient | None = None
        self.sheet_busy = False                 # se está leyendo o escribiendo
        self.sheet_due = False                  # falta releer los folios usados
        self.numbers_view = None                # diálogo abierto que muestra números de recibo
        self.sheet_error = ""
        self.pool = QThreadPool.globalInstance()
        self.session: dict | None = None        # sesión abierta donde se cobra
        self.live_session: dict | None = None   # sesión sin cerrar (abierta o a medio cerrar)
        self.prompted = False                   # ya se ofreció cerrar/abrir al entrar
        self.pending: list[dict] = []
        self.cards: dict[int, OrderCard] = {}
        self.busy = False
        self.filter_value = ""
        self.last_charge = ""

        self.setWindowTitle(f"Caja — {cashier}")
        self.resize(1440, 860)

        root = QHBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 24)
        root.setSpacing(24)

        # Izquierda
        left = QVBoxLayout()
        left.setSpacing(14)
        header = QHBoxLayout()
        title = QLabel("Por cobrar")
        title.setObjectName("h1")
        header.addWidget(title)
        self.count = QLabel("…")
        self.count.setObjectName("countpill")
        self.count.setFixedHeight(24)
        header.addWidget(self.count, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addStretch()
        refresh = QPushButton()
        refresh.setIcon(refresh_icon(PRIMARY, 20))
        refresh.setIconSize(QSize(20, 20))
        refresh.setObjectName("headicon")
        refresh.setFixedSize(40, 36)
        refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh.setToolTip("Actualizar la lista (F5)")
        refresh.clicked.connect(self.refresh_queue)
        header.addWidget(refresh)
        logout = QPushButton("Salir")
        logout.setObjectName("headbtn")
        logout.setFixedHeight(36)
        logout.setCursor(Qt.CursorShape.PointingHandCursor)
        logout.setToolTip("Salir y olvidar la contraseña guardada (para cambiar de cajero)")
        logout.clicked.connect(self._logout)
        header.addWidget(logout)
        left.addLayout(header)

        seg = QFrame()
        seg.setObjectName("segwrap")
        sh = QHBoxLayout(seg)
        sh.setContentsMargins(4, 4, 4, 4)
        sh.setSpacing(4)
        self.filter_group = QButtonGroup(seg)
        for i, (label, value) in enumerate([("Todos", "")] + [(o, o) for o in dict.fromkeys(ORIGINS.values())]):
            b = QPushButton(label)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, val=value: self._set_filter(val))
            self.filter_group.addButton(b)
            sh.addWidget(b)
        left.addWidget(seg)

        # Aviso de caja sin cerrar / caja cerrada
        self.banner = QFrame()
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(14, 10, 10, 10)
        bl.setSpacing(10)
        self.banner_text = QLabel("")
        self.banner_text.setWordWrap(True)
        self.banner_text.setStyleSheet("background:transparent; font-size:13px; font-weight:600;")
        bl.addWidget(self.banner_text, 1)
        self.banner_btn = QPushButton("")
        self.banner_btn.setObjectName("bannerbtn")
        self.banner_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.banner_btn.clicked.connect(self._banner_action)
        bl.addWidget(self.banner_btn)
        self.banner.setVisible(False)
        left.addWidget(self.banner)

        self.list = QListWidget()
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.setSpacing(5)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentItemChanged.connect(self._on_select)
        left.addWidget(self.list, 1)

        self.status = QLabel("Conectando…")
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        left.addWidget(self.status)
        self.sheet_btn = QPushButton("")
        self.sheet_btn.setObjectName("ghost")
        self.sheet_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sheet_btn.setToolTip("Ventas anotadas en la planilla")
        self.sheet_btn.clicked.connect(self._show_sheet_status)
        left.addWidget(self.sheet_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        self.version_btn = QPushButton(f"Versión {__version__}")
        self.version_btn.setObjectName("version")
        self.version_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.version_btn.setToolTip("Buscar actualizaciones")
        self.version_btn.clicked.connect(lambda: self.check_updates(manual=True))
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.expense_btn = QPushButton("Gasto menor")
        self.expense_btn.setObjectName("headbtn")
        self.expense_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expense_btn.setToolTip("Sacar dinero de la caja para un gasto (bolsas, encomienda…) (F7)")
        self.expense_btn.setEnabled(False)
        self.expense_btn.clicked.connect(self._record_expense)
        actions.addWidget(self.expense_btn, 1)
        bottom = QHBoxLayout()
        bottom.addWidget(self.version_btn)
        bottom.addStretch()
        self.receipts_btn = QPushButton("Recibos")
        self.receipts_btn.setObjectName("ghost")
        self.receipts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.receipts_btn.setToolTip("Marcar un recibo nulo o corregir el número del talonario (F9)")
        self.receipts_btn.clicked.connect(self._show_receipts)
        bottom.addWidget(self.receipts_btn)
        self.settings_btn = QPushButton("Configuración")
        self.settings_btn.setObjectName("ghost")
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.setToolTip("Planilla de ventas diarias")
        self.settings_btn.clicked.connect(self._show_settings)
        bottom.addWidget(self.settings_btn)
        self.summary_btn = QPushButton("Resumen")
        self.summary_btn.setObjectName("headbtn")
        self.summary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.summary_btn.setToolTip("Ventas y totales por medio de pago de la caja abierta (F8)")
        self.summary_btn.setEnabled(False)
        self.summary_btn.clicked.connect(self._show_summary)
        actions.addWidget(self.summary_btn, 1)
        self.close_btn = QPushButton("Cerrar caja")
        self.close_btn.setObjectName("headbtn")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Cierre del día con arqueo de efectivo")
        self.close_btn.setEnabled(False)
        self.close_btn.clicked.connect(lambda: self._close_cash())
        actions.addWidget(self.close_btn, 1)
        left.insertLayout(left.indexOf(self.status), actions)
        left.addLayout(bottom)

        left_widget = QWidget()
        left_widget.setLayout(left)
        left_widget.setFixedWidth(380)
        root.addWidget(left_widget)


        # Derecha
        self.panel = SalePanel(cashier)
        self.panel.charge_requested.connect(self._charge)
        self.panel.cancel_requested.connect(self._cancel)
        self.products = self.panel.products
        root.addWidget(self.panel, 1)

        QShortcut(QKeySequence("F5"), self, activated=self.refresh_queue)
        QShortcut(QKeySequence("F8"), self, activated=self._show_summary)
        QShortcut(QKeySequence("F9"), self, activated=self._show_receipts)
        QShortcut(QKeySequence("F7"), self, activated=self._record_expense)
        QShortcut(QKeySequence("F12"), self, activated=self.panel._emit_charge)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_queue)
        self.timer.start(REFRESH_SECONDS * 1000)

        self.sheet_timer = QTimer(self)
        self.sheet_timer.timeout.connect(self._refresh_folios)
        self.sheet_timer.start(60_000)
        self._refresh_folios()

        self.audit.write("login", cajero=cashier, cajero_uid=rpc.uid)
        self._load_session()

    def _logout(self):
        if self.busy:
            return
        self._logging_out = True
        self.timer.stop()
        self.sheet_timer.stop()
        forget_password(self.rpc.user)
        self.audit.write("logout", cajero=self.cashier, cajero_uid=self.rpc.uid)
        self.logged_out.emit()
        self.close()

    def closeEvent(self, event):
        event.accept()
        if not getattr(self, "_logging_out", False):
            QApplication.quit()   # cerrar la ventana cierra la app

    # ── Utilidades ───────────────────────────────────────────────────────

    def _run(self, fn, on_done, *args, on_fail=None):
        task = Task(fn, *args)
        task.signals.done.connect(on_done)
        task.signals.failed.connect(on_fail or (lambda m: NoticeDialog(self, "Algo salió mal", m, "error").exec()))
        self.pool.start(task)

    # ── Sesión POS ───────────────────────────────────────────────────────

    def _load_session(self):
        def work():
            self.service.detect_version()
            session = self.service.find_session(POS_CONFIG)
            methods = (self.service.get_payment_methods(session)
                       if session and session["state"] == "opened" else None)
            return session, methods

        def done(result):
            session, methods = result
            first = not self.prompted
            self.prompted = True
            self.live_session = session if session and session["state"] != "opening_control" else None
            self.session = session if methods is not None else None
            if methods is not None:
                self.panel.set_methods(methods)
            self.close_btn.setEnabled(self.live_session is not None)
            self.summary_btn.setEnabled(self.live_session is not None)
            self.expense_btn.setEnabled(self.session is not None)
            self._update_banner()
            self.refresh_queue()
            if first:
                if self.live_session and session_needs_closing(self.live_session):
                    QTimer.singleShot(300, lambda: self._close_cash(pending=True))
                elif not self.live_session:
                    QTimer.singleShot(300, self._open_cash)
                else:
                    QTimer.singleShot(300, self._check_start)
                    QTimer.singleShot(4000, self.check_updates)

        def failed(msg):
            self.status.setText(f"⚠ {msg.splitlines()[0]}  Reintentando en 30 s…")
            QTimer.singleShot(30_000, self._load_session)

        self._run(work, done, on_fail=failed)

    def _update_banner(self):
        if self.live_session and session_needs_closing(self.live_session):
            when = when_text(session_local_start(self.live_session))
            self.banner.setObjectName("banner_warn")
            self.banner_text.setText(f"⚠  La caja abierta {when} no se ha cerrado.")
            self.banner_text.setStyleSheet("background:transparent; font-size:13px; font-weight:600; color:#92400e;")
            self.banner_btn.setText("Cerrar ahora")
            self.banner.setVisible(True)
        elif not self.live_session:
            self.banner.setObjectName("banner_closed")
            self.banner_text.setText("Caja cerrada. Ábrela para empezar a cobrar.")
            self.banner_text.setStyleSheet(f"background:transparent; font-size:13px; font-weight:600; color:{PRIMARY_DARK};")
            self.banner_btn.setText("Abrir caja")
            self.banner.setVisible(True)
        else:
            self.banner.setVisible(False)
        self.banner.style().unpolish(self.banner)
        self.banner.style().polish(self.banner)

    def _banner_action(self):
        if self.live_session:
            self._close_cash(pending=True)
        else:
            self._open_cash()

    # ── Cierre y apertura de caja ────────────────────────────────────────

    def _close_cash(self, pending: bool | None = None):
        session = self.live_session
        if not session or self.busy:
            return
        if pending is None:
            pending = session_needs_closing(session)
        self.busy = True
        self.close_btn.setEnabled(False)

        def got_summary(summary):
            dialog = CloseCashDialog(self, session, summary, pending,
                                     {b: self.receipts.pending(b) for b in self.receipts.books},
                                     len(self.receipts.queued()) + len(self.receipts.to_review()))
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.busy = False
                self.close_btn.setEnabled(True)
                return
            counted, notes = dialog.values()
            self._counted = counted
            self.status.setText("Cerrando la caja en Odoo…")
            self._run(self.service.close_session, closed, session, counted, self.cashier, notes,
                      on_fail=failed)

        def closed(summary):
            self.busy = False
            self.session = None
            self.live_session = None
            self.summary_btn.setEnabled(False)
            self.expense_btn.setEnabled(False)
            self.panel.clear()
            self.products.clear()
            counted = self._counted
            d = summary.difference(counted) if summary.has_cash else None
            if d is None or abs(d) < 1:
                big, msg = "Cuadra", f"Efectivo contado {money(counted)}."
            elif d > 0:
                big, msg = f"+{money(d)}", f"Sobraron {money(d)}. Quedó registrado en Odoo."
            else:
                big, msg = f"-{money(-d)}", f"Faltaron {money(-d)}. Quedó registrado en Odoo."
            NoticeDialog(self, f"Caja {session.get('name', '')} cerrada", msg,
                         "ok" if d is None or abs(d) < 1 else "info", big=big).exec()
            self._update_banner()
            self._render()
            self._open_cash()

        def failed(msg):
            self.busy = False
            self.close_btn.setEnabled(True)
            NoticeDialog(self, "No se pudo cerrar la caja", msg, "error").exec()
            self._load_session()

        self._run(self.service.closing_summary, got_summary, session["id"], on_fail=failed)

    def _check_start(self):
        """Con la caja ya abierta: confirmar los talonarios (una vez por sesión) y el fondo."""
        session = self.session
        if session and not self.busy and self.receipts.books and not self.receipts.started(session["id"]):
            self.busy = True
            try:
                dialog = StartReceiptsDialog(self, self.receipts)
                if self._exec_with_numbers(dialog, dialog.numbers) == QDialog.DialogCode.Accepted:
                    self.receipts.start(dialog.numbers.values(), self.cashier, session["id"])
            finally:
                self.busy = False
        self._check_opening_cash()

    def _show_receipts(self):
        if self.busy or not self.receipts.books:
            return
        order = self.panel.order or {}
        book = order.get("origin") if order.get("origin") in self.receipts.books else ""
        ReceiptsDialog(self, self.receipts, self.cashier, book).exec()
        self._sync_sheet()   # los nulos también se anotan

    def _show_settings(self):
        if self.busy:
            return
        settings = QSettings("CajeroOdoo", "Caja")
        current = settings.value("planilla_id", "", type=str)
        dialog = SettingsDialog(self, current)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.key_path != SHEET_KEY_PATH:
            try:
                SHEET_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dialog.key_path, SHEET_KEY_PATH)
            except OSError as exc:
                NoticeDialog(self, "No se pudo guardar la credencial", str(exc), "error").exec()
                return
        settings.setValue("planilla_id", dialog.sheet_id)
        if dialog.sheet_id != current:
            self.audit.write("config_planilla", cajero=self.cashier, planilla=dialog.sheet_id)
        self.receipts.sheet_id = self._active_sheet()
        self.sheet_client = None
        self.sheet_error = ""
        self.status.setText("✓ Configuración guardada")
        self._refresh_folios()

    # ── Planilla de ventas ───────────────────────────────────────────────

    @staticmethod
    def _active_sheet() -> str:
        """Planilla donde anotar las ventas nuevas; "" si falta el código o la clave."""
        sheet_id = QSettings("CajeroOdoo", "Caja").value("planilla_id", "", type=str)
        return sheet_id if sheet_id and key_email(SHEET_KEY_PATH) else ""

    def _sync_sheet(self):
        """Anota la siguiente venta de la cola. El cobro ya está hecho: aquí nada lo afecta."""
        self._update_sheet_btn()
        queue = self.receipts.queued()
        if self.sheet_busy:
            return
        if not queue:
            return self._read_folios()
        entry = queue[0]
        client = self._client(entry["planilla_id"])
        self.sheet_busy = True

        def work():
            try:
                return DONE, client.write(entry)
            except EntryError as exc:
                return REVIEW, str(exc)
            except SheetError as exc:
                return "", str(exc)

        def done(result):
            self.sheet_busy = False
            state, detail = result
            if state:
                self.sheet_error = ""
                self.receipts.sheet_result(entry["id"], state, detail)
                self._sync_sheet()          # sigue con la próxima
            else:
                failed(detail)

        def failed(msg):
            self.sheet_busy = False
            if msg != self.sheet_error:
                log.warning("Planilla: %s", msg)
            self.sheet_error = msg          # queda en la cola; el reloj reintenta
            self._update_sheet_btn()

        self._run(work, done, on_fail=failed)

    def _client(self, sheet_id: str) -> SheetClient:
        if not self.sheet_client or self.sheet_client.sheet_id != sheet_id:
            self.sheet_client = SheetClient(SHEET_KEY_PATH, sheet_id)
        return self.sheet_client

    def _refresh_folios(self):
        """Relee los folios usados apenas se pueda (primero va lo que falta anotar)."""
        self.sheet_due = True
        self._sync_sheet()

    def _read_folios(self):
        """Suma los folios que alguien anotó a mano, para proponer bien el que sigue."""
        sheet_id = self.receipts.sheet_id
        if not self.sheet_due or not sheet_id:
            return
        self.sheet_due = False
        self.sheet_busy = True
        client = self._client(sheet_id)

        def work():
            try:
                return client.used_folios(datetime.now().date())
            except (SheetError, EntryError) as exc:   # sin planilla se sigue con el registro propio
                log.info("No se pudieron leer los folios de la planilla: %s", exc)
                return {}

        def done(found):
            self.sheet_busy = False
            changed = False
            for book in self.receipts.books:
                try:
                    changed |= self.receipts.add_from_sheet(book, found.get(side_column(book), []))
                except EntryError:
                    continue
            if changed and self.numbers_view:
                self.numbers_view.refresh_numbers()
            self._sync_sheet()

        def failed(msg):
            self.sheet_busy = False

        self._run(work, done, on_fail=failed)

    def _exec_with_numbers(self, dialog: QDialog, view) -> int:
        """Abre un diálogo con números de recibo y los actualiza si la planilla trae otros."""
        self.numbers_view = view
        self._refresh_folios()
        try:
            return dialog.exec()
        finally:
            self.numbers_view = None

    def _update_sheet_btn(self):
        queued, review = len(self.receipts.queued()), len(self.receipts.to_review())
        color = MUTED
        if review:
            text, color = f"⚠  Planilla: {review} por anotar a mano", "#92400e"
        elif queued and self.sheet_error:
            text, color = f"⚠  Planilla: {queued} por anotar", "#92400e"
        elif queued:
            text = "Planilla: anotando…"
        else:
            text = "✓  Planilla al día"
        self.sheet_btn.setText(text)
        self.sheet_btn.setStyleSheet(f"color:{color};")
        self.sheet_btn.setVisible(bool(self.receipts.sheet_id or queued or review))

    def _show_sheet_status(self):
        SheetStatusDialog(self, self.receipts, self.sheet_error).exec()
        self._sync_sheet()

    def _check_opening_cash(self):
        """Si la sesión se abrió sin fondo inicial (p. ej. desde Odoo), pedirlo una vez."""
        session = self.session
        settings = QSettings("CajeroOdoo", "Caja")
        if not session or self.busy or settings.value(f"fondo_ok/{session['id']}", False, type=bool):
            return

        def got_summary(summary):
            if not needs_opening_cash(session, summary) or self.busy:
                return
            dialog = MissingFundDialog(self, session)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                amount = dialog.amount.value() or 0
                self._run(self.service.add_opening_cash, lambda _: done(amount), session, amount, self.cashier,
                          on_fail=lambda m: NoticeDialog(self, "No se pudo registrar el fondo", m, "error").exec())
            elif dialog.no_fund:
                settings.setValue(f"fondo_ok/{session['id']}", True)

        def done(amount):
            settings.setValue(f"fondo_ok/{session['id']}", True)
            self.status.setText(f"✓ Fondo inicial {money(amount)} registrado")

        self._run(self.service.closing_summary, got_summary, session["id"], on_fail=lambda m: None)

    def _record_expense(self):
        session = self.session
        if not session or self.busy:
            return
        self.expense_btn.setEnabled(False)

        def reenable():
            self.expense_btn.setEnabled(self.session is not None)

        def got_list(expenses):
            reenable()
            dialog = ExpenseDialog(self, expenses)
            result = dialog.exec()
            if result == 2 and dialog.to_cancel:
                self._cancel_expense(session, dialog.to_cancel)
            elif result == QDialog.DialogCode.Accepted:
                self._save_expense(session, *dialog.values())

        def failed(msg):   # sin lista igual se puede registrar
            log.warning("No se pudo leer la lista de gastos: %s", msg)
            got_list([])

        self._run(self.service.list_expenses, got_list, session, on_fail=failed)

    def _save_expense(self, session: dict, amount: float, reason: str):
        self.expense_btn.setEnabled(False)

        def done(mode):
            self.expense_btn.setEnabled(self.session is not None)
            msg = f"Se descuenta del efectivo de la caja: {reason}."
            if mode == "transitoria" and EXPENSE_ACCOUNT:
                msg += ("\n\nNo se pudo cargar directo a la cuenta de gastos (falta permiso contable); "
                        "quedó como salida de efectivo para que contabilidad la clasifique.")
            self.status.setText(f"✓ Gasto menor {money(amount)}: {reason}  ({datetime.now():%H:%M})")
            NoticeDialog(self, "Gasto registrado", msg, big=money(amount)).exec()

        def failed(msg):
            self.expense_btn.setEnabled(self.session is not None)
            NoticeDialog(self, "No se pudo registrar el gasto", msg, "error").exec()

        self._run(self.service.record_expense, done, session, amount, reason, self.cashier, EXPENSE_ACCOUNT,
                  on_fail=failed)

    def _cancel_expense(self, session: dict, expense: Expense):
        if CancelExpenseDialog(self, expense).exec() != QDialog.DialogCode.Accepted:
            return self._record_expense()
        self.expense_btn.setEnabled(False)

        def done(_):
            self.status.setText(f"✓ Gasto anulado: {expense.description} {money(expense.amount)}")
            self._record_expense()   # vuelve a la lista actualizada

        def failed(msg):
            self.expense_btn.setEnabled(self.session is not None)
            NoticeDialog(self, "No se pudo anular el gasto", msg, "error").exec()

        self._run(self.service.cancel_expense, done, session, expense, self.cashier, EXPENSE_ACCOUNT,
                  on_fail=failed)

    def _show_summary(self):
        session = self.live_session
        if not session:
            return
        self.summary_btn.setEnabled(False)

        def done(summary):
            self.summary_btn.setEnabled(self.live_session is not None)
            DaySummaryDialog(self, session, summary).exec()

        def failed(msg):
            self.summary_btn.setEnabled(self.live_session is not None)
            NoticeDialog(self, "No se pudo leer el resumen", msg, "error").exec()

        self._run(self.service.closing_summary, done, session["id"], on_fail=failed)

    def _open_cash(self):
        if self.live_session or self.busy:
            return
        self.busy = True

        def got_suggested(suggested):
            dialog = OpenCashDialog(self, suggested, self.receipts)
            if self._exec_with_numbers(dialog, dialog.numbers) != QDialog.DialogCode.Accepted:
                self.busy = False
                return
            numbers = dialog.numbers.values()
            self.status.setText("Abriendo la caja en Odoo…")
            self._run(self.service.open_session, lambda s: opened(s, numbers), POS_CONFIG, dialog.value(), self.cashier,
                      on_fail=failed)

        def opened(session, numbers):
            self.busy = False
            self.receipts.start(numbers, self.cashier, session["id"])
            QSettings("CajeroOdoo", "Caja").setValue(f"fondo_ok/{session['id']}", True)
            self._load_session()

        def failed(msg):
            self.busy = False
            NoticeDialog(self, "No se pudo abrir la caja", msg, "error").exec()
            self._load_session()

        self._run(self.service.suggested_opening_cash, got_suggested, POS_CONFIG, on_fail=failed)

    # ── Actualizaciones ──────────────────────────────────────────────────

    def check_updates(self, manual: bool = False):
        if not actualizador.disponible():
            if manual:
                NoticeDialog(self, "Actualizaciones",
                             "Las actualizaciones automáticas funcionan en la caja instalada. "
                             "Desde el código fuente usa git pull.", kind="info").exec()
            return
        if manual:
            self.version_btn.setText("Buscando…")

        def done(act):
            self.version_btn.setText(f"Versión {__version__}")
            if act:
                self.version_btn.setText(f"Versión {__version__}  ·  hay {act.version}")
                self._offer_update(act)
            elif manual:
                NoticeDialog(self, "Estás al día", f"Tienes la última versión ({__version__}).").exec()

        def failed(msg):
            self.version_btn.setText(f"Versión {__version__}")
            log.info("No se pudo buscar actualizaciones: %s", msg)
            if manual:
                NoticeDialog(self, "Sin conexión con GitHub", msg, "error").exec()

        self._run(actualizador.buscar, done, __version__, on_fail=failed)

    def _offer_update(self, act):
        if self.busy:   # no interrumpir un cobro: preguntar en la próxima revisión
            QTimer.singleShot(60_000, self.check_updates)
            return
        dialog = UpdateDialog(self, act)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.installer:
            return
        self.audit.write("actualizacion", cajero=self.cashier, desde=__version__, hacia=act.version)
        try:
            actualizador.aplicar(dialog.installer)
        except Exception as exc:
            NoticeDialog(self, "No se pudo instalar", str(exc), "error").exec()
            return
        self._logging_out = True     # cerrar sin pasar por el cierre normal
        QApplication.quit()

    # ── Cola ─────────────────────────────────────────────────────────────

    def refresh_queue(self):
        if not self.prompted or self.busy:
            return
        self._run(self.service.list_pending, self._set_queue,
                  on_fail=lambda m: self.status.setText(f"⚠ No se pudo actualizar: {m}"))

    def _set_queue(self, orders: list[dict]):
        self.pending = orders
        self._render()

    def _set_filter(self, value: str):
        self.filter_value = value
        self._render()

    def _render(self):
        selected_id = self.panel.order["id"] if self.panel.order else None
        orders = [o for o in self.pending if not self.filter_value or o.get("origin") == self.filter_value]

        self.list.blockSignals(True)
        self.list.clear()
        self.cards = {}
        for o in orders:
            card = OrderCard(o)
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, o["id"])
            item.setSizeHint(QSize(self.list.viewport().width() - 2 * self.list.spacing(), 84))
            self.list.addItem(item)
            self.list.setItemWidget(item, card)
            self.cards[o["id"]] = card
            if o["id"] == selected_id:
                self.list.setCurrentItem(item)
                card.set_selected(True)
        self.list.blockSignals(False)

        n = len(orders)
        self.count.setText(f"{n} pendiente{'s' if n != 1 else ''}")
        self.status.setText(
            f"Sesión {self.session['name'] if self.session else '— (caja cerrada)'}  ·  Odoo {self.service.server_version or '?'}  ·  "
            f"actualizado {datetime.now():%H:%M}"
            + (f"\n{self.last_charge}" if self.last_charge else "")
        )
        if selected_id and selected_id not in self.cards:
            self.panel.clear()   # ya no está pendiente (cobrado o anulado)
            self.products.clear()

    def _on_select(self, current: QListWidgetItem, _previous):
        if not current:
            return
        order_id = current.data(Qt.ItemDataRole.UserRole)
        for oid, card in self.cards.items():
            card.set_selected(oid == order_id)
        order = next((o for o in self.pending if o["id"] == order_id), None)
        if order:
            self.panel.load(order)
            self.products.load(order)
            oid = order["id"]
            self._run(self.service.get_order_lines,
                      lambda rows: self.products.set_lines(oid, rows), oid,
                      on_fail=lambda m: self.products.set_error(oid, m))

    # ── Anular ───────────────────────────────────────────────────────────

    def _cancel(self):
        order = self.panel.order
        if not order or self.busy:
            return
        if CancelOrderDialog(self, order).exec() != QDialog.DialogCode.Accepted:
            return
        self.busy = True
        self.panel.set_busy(True, "Anulando…")

        def done(_result):
            self.busy = False
            self.panel.set_busy(False)
            self.panel.clear()
            if hasattr(self, "products"):
                self.products.clear()
            self.last_charge = f"✕ {order['name']} anulado  ({datetime.now():%H:%M})"
            self.status.setText(self.last_charge)
            self.refresh_queue()

        def failed(msg):
            self.busy = False
            self.panel.set_busy(False)
            NoticeDialog(self, "No se pudo anular", msg, "error").exec()
            self.refresh_queue()

        self._run(self.service.cancel, done, order["id"], self.cashier, on_fail=failed)

    # ── Cobro ────────────────────────────────────────────────────────────

    def _charge(self, payments: list[PaymentLine], to_invoice: bool):
        order = self.panel.order
        if not order or self.busy or not payments:
            return
        if not self.session:
            self.panel.error.setText("La caja está cerrada. Ábrela para cobrar." if not self.live_session
                                     else "La sesión de la caja quedó a medio cerrar. Termina el cierre.")
            return
        summary = summarize_payments(order["amount_total"], payments)
        if not summary.ok:
            self.panel.error.setText("; ".join(summary.errors) or "El pago no cubre el total.")
            return
        change = summary.change
        dialog = ConfirmChargeDialog(self, order, payments, to_invoice, change, self.receipts,
                                     sheet=bool(self.receipts.sheet_id))
        if self._exec_with_numbers(dialog, dialog) != QDialog.DialogCode.Accepted:
            return
        book, number = dialog.book, dialog.receipt.number()
        past = dialog.is_past
        to_sheet = dialog.to_sheet.isChecked() and not past

        self.busy = True
        self.panel.set_busy(True)

        def done(created):
            keys = {m.id: key for key, m in self.panel.methods.items() if m}
            self.receipts.record_sale(
                book, number, self.cashier, to_sheet, pedido=order["name"], pos_order_id=created.get("id"),
                total=order["amount_total"], documento="factura" if to_invoice else "boleta",
                pagos=[{"medio": p.method_name, "clave": keys.get(p.method_id, ""), "monto": p.amount}
                       for p in net_payments(order["amount_total"], payments)])
            self._sync_sheet()
            self.busy = False
            self.panel.set_busy(False)
            self.panel.clear()
            self.products.clear()
            msg = f"{order['name']} cobrado" + (f"  ·  recibo {number}" if number else "")
            if past:
                msg += f"  ·  con fecha {dialog.sale_date:%d/%m}"
            if change:
                msg += f"  ·  entregar vuelto {money(change)}"
            self.last_charge = f"✓ {msg}  ({datetime.now():%H:%M})"
            self.status.setText(self.last_charge)
            if change:
                NoticeDialog(self, "Cobro registrado", f"{order['name']} · entrega el vuelto al cliente",
                             big=money(change)).exec()
            self.refresh_queue()

        def failed(msg):
            self.busy = False
            self.panel.set_busy(False)
            self.panel.error.setText(msg)
            self.refresh_queue()

        self._run(self.service.charge, done,
                  order["id"], self.session, payments, to_invoice, self.cashier, number, past,
                  on_fail=failed)


def auto_login() -> tuple[OdooRPC | None, str, str]:
    """Entra con las credenciales guardadas. Devuelve (rpc, usuario, error)."""
    user, password = load_credentials()
    if not (user and password):
        return None, user, ""
    rpc = OdooRPC(ODOO_URL, ODOO_DB, user, password)
    try:
        rpc.authenticate()
        return rpc, user, ""
    except Exception as exc:
        log.warning("Ingreso automático falló: %s", exc)
        return None, user, f"No se pudo entrar con la contraseña guardada: {exc}"


def main():
    QLocale.setDefault(QLocale(QLocale.Language.Spanish, QLocale.Country.Chile))
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    if ICON_PATH.exists():
        from PyQt6.QtGui import QIcon
        app.setWindowIcon(QIcon(str(ICON_PATH)))
    sys.excepthook = lambda *exc: log.critical("Error no controlado", exc_info=exc)
    actualizador.limpiar_descargas(DATA_DIR / "updates")
    log.info("Caja %s iniciada (config: %s)", __version__, DATA_DIR / ".env" if (DATA_DIR / ".env").exists() else APP_DIR / ".env")
    app.setStyleSheet(QSS)
    app.setQuitOnLastWindowClosed(False)
    state = {"window": None}

    def start(try_saved: bool):
        rpc, user, error = auto_login() if try_saved else (None, load_credentials()[0], "")
        if not rpc:
            login = LoginDialog(user, error)
            if login.exec() != QDialog.DialogCode.Accepted or not login.rpc:
                app.quit()
                return
            rpc, user = login.rpc, login.user.text().strip()
        window = CajaWindow(rpc, user)
        window.logged_out.connect(lambda: QTimer.singleShot(0, lambda: start(False)))
        state["window"] = window
        window.show()

    QTimer.singleShot(0, lambda: start(True))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
