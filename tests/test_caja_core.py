import json
from datetime import datetime, timezone

import pytest

from caja_core import (
    API_LEGACY,
    API_SYNC,
    AlreadyPaidError,
    net_payments,
    parse_pos_result,
    pos_api_for_version,
    AuditLog,
    CajaService,
    PaymentLine,
    build_pos_payload,
    display_lines,
    format_qty,
    is_anonymous_partner,
    order_origin,
    origin_label,
    parse_origin_mapping,
    summarize_payments,
)

CASH = dict(method_id=1, method_name="Efectivo", is_cash=True)
CARD = dict(method_id=2, method_name="Débito", is_cash=False)
TRANSFER = dict(method_id=3, method_name="Transferencia", is_cash=False)


# ── Cálculo de pagos ─────────────────────────────────────────────────────────

def test_exact_cash_payment():
    s = summarize_payments(10000, [PaymentLine(amount=10000, **CASH)])
    assert s.ok and s.change == 0 and s.remaining == 0


def test_cash_with_change():
    s = summarize_payments(8500, [PaymentLine(amount=10000, **CASH)])
    assert s.ok and s.change == 1500


def test_mixed_card_and_cash_with_change():
    s = summarize_payments(15000, [PaymentLine(amount=10000, **CARD), PaymentLine(amount=10000, **CASH)])
    assert s.ok and s.change == 5000


def test_partial_payment_is_not_ok():
    s = summarize_payments(15000, [PaymentLine(amount=10000, **CARD)])
    assert not s.ok and s.remaining == 5000


def test_card_over_total_is_rejected():
    s = summarize_payments(15000, [PaymentLine(amount=20000, **CARD)])
    assert not s.ok and s.errors


def test_change_larger_than_cash_is_rejected():
    # 14.000 tarjeta + 2.000 efectivo = 16.000 → vuelto 1.000 sale del efectivo: válido
    ok = summarize_payments(15000, [PaymentLine(amount=14000, **CARD), PaymentLine(amount=2000, **CASH)])
    assert ok.ok and ok.change == 1000
    # 16.000 tarjeta + 1.000 efectivo: la tarjeta supera el total
    bad = summarize_payments(15000, [PaymentLine(amount=16000, **CARD), PaymentLine(amount=1000, **CASH)])
    assert not bad.ok


def test_zero_amount_is_rejected():
    s = summarize_payments(1000, [PaymentLine(amount=1000, **CASH), PaymentLine(amount=0, **CARD)])
    assert not s.ok


def test_no_payments():
    assert not summarize_payments(1000, []).ok


# ── Origen ───────────────────────────────────────────────────────────────────

def test_origin_mapping():
    m = parse_origin_mapping("CAJA-01=Ferretería, caja-02 = Frenos ,basura")
    assert m == {"CAJA-01": "Ferretería", "CAJA-02": "Frenos"}
    assert origin_label("caja-01", m) == "Ferretería"
    assert origin_label("CAJA-09", m) == "CAJA-09"
    assert origin_label(False, m) == "Sin origen"


# ── Payload ──────────────────────────────────────────────────────────────────

SO = {"id": 7, "name": "S00007", "amount_total": 11900, "partner_id": [8, "Consumidor final"]}
LINES = [{
    "id": 70, "product_id": [5, "Pastilla freno"], "product_uom_qty": 1,
    "price_unit": 11900, "price_subtotal": 10000, "price_total": 11900,
    "discount": 0, "tax_ids": [1],
}]
NOW = datetime(2026, 12, 17, 15, 0, 0, tzinfo=timezone.utc)


def test_format_qty():
    assert format_qty(3) == "3"
    assert format_qty(3.0) == "3"
    assert format_qty(1.5) == "1,5"
    assert format_qty(0.25) == "0,25"


def test_display_lines():
    rows = display_lines(LINES + [{"product_id": False, "name": "Servicio\ndetalle",
                                   "product_uom_qty": 2.5, "price_total": 5000}])
    assert [(r.qty, r.name, r.total) for r in rows] == [
        ("1", "Pastilla freno", 11900), ("2,5", "Servicio", 5000)]


def test_net_payments_takes_change_from_cash():
    payments = [PaymentLine(amount=5000, reference="123456", **CARD), PaymentLine(amount=10000, **CASH)]
    net = net_payments(11900, payments)
    assert [(p.method_name, p.amount) for p in net] == [("Débito", 5000), ("Efectivo", 6900)]
    assert payments[1].amount == 10000  # no modifica lo que ingresó el cajero


def test_net_payments_drops_fully_returned_cash():
    payments = [PaymentLine(amount=11900, **CARD), PaymentLine(amount=1000, **CASH)]
    # tarjeta cubre todo y el efectivo entregado vuelve completo como vuelto
    assert [p.method_name for p in net_payments(11900, payments)] == ["Débito"]


def test_api_by_version():
    assert pos_api_for_version("17.0+e") == API_LEGACY
    assert pos_api_for_version("18.0") == API_SYNC
    assert pos_api_for_version("saas~18.4+e") == API_SYNC
    assert pos_api_for_version("19.0") == API_SYNC
    assert pos_api_for_version("") == API_LEGACY


def test_payload_legacy_odoo17():
    payments = [PaymentLine(amount=5000, reference="123456", **CARD), PaymentLine(amount=10000, **CASH)]
    p = build_pos_payload(SO, LINES, session_id=3, cashier_uid=42, payments=payments,
                          to_invoice=False, now=NOW, api=API_LEGACY)
    assert p["user_id"] == 42 and p["pos_session_id"] == 3
    assert p["amount_paid"] == 11900 and p["amount_return"] == 0
    assert p["amount_tax"] == 1900
    stmts = [s[2] for s in p["statement_ids"]]
    assert [(s["payment_method_id"], s["amount"]) for s in stmts] == [(2, 5000), (1, 6900)]
    assert stmts[0]["transaction_id"] == "123456" and "transaction_id" not in stmts[1]
    assert p["lines"][0][2]["sale_order_origin_id"] == {"id": 7}
    assert p["lines"][0][2]["tax_ids"] == [[6, False, [1]]]
    assert p["date_order"] == "2026-12-17T15:00:00.000Z"


def test_payload_sync_odoo18_plus():
    payments = [PaymentLine(amount=20000, **CASH)]
    p = build_pos_payload(SO, LINES, 3, 42, payments, True, NOW, api=API_SYNC)
    assert p["session_id"] == 3 and p["user_id"] == 42 and p["to_invoice"] is True
    assert p["uuid"] and "statement_ids" not in p and "pos_session_id" not in p
    assert p["amount_paid"] == 11900 and p["amount_return"] == 0
    line = p["lines"][0][2]
    assert line["sale_order_origin_id"] == 7 and line["sale_order_line_id"] == 70
    assert line["full_product_name"] == "Pastilla freno" and line["uuid"]
    pay = p["payment_ids"][0][2]
    assert pay == {"payment_method_id": 1, "amount": 11900, "payment_date": "2026-12-17 15:00:00"}
    assert p["date_order"] == "2026-12-17 15:00:00"


def test_parse_results():
    assert parse_pos_result([{"id": 5, "pos_reference": "R1"}], API_LEGACY) == {"id": 5, "pos_reference": "R1"}
    assert parse_pos_result({"pos.order": [{"id": 6, "pos_reference": "R2"}]}, API_SYNC) == {"id": 6, "pos_reference": "R2"}
    assert parse_pos_result({}, API_SYNC) == {"id": None, "pos_reference": None}


def test_payload_refuses_incomplete_payment():
    with pytest.raises(ValueError):
        build_pos_payload(SO, LINES, 3, 42, [PaymentLine(amount=100, **CASH)], False, NOW)


# ── Servicio con un Odoo falso ───────────────────────────────────────────────

class FakeRPC:
    uid = 42

    def __init__(self, pos_lines=None, vat="76.123.456-7", state="sale",
                 version="19.0", tax_field="tax_ids"):
        self.version = version
        self.tax_field = tax_field
        self.pos_lines = pos_lines or []
        self.vat = vat
        self.state = state
        self.created = []
        self.create_kwargs = None
        self.partner = SO["partner_id"]

    def search_read(self, model, domain, fields, **kw):
        if model == "pos.order.line":
            ids = domain[0][2]
            return [{"sale_order_origin_id": [i, "x"]} for i in ids if i in self.pos_lines]
        if model == "sale.order.line":
            assert self.tax_field in fields, "pidió un campo de impuestos que no existe"
            return [{k: v for k, v in dict(l, **{self.tax_field: [1]}).items()
                     if k != ("tax_id" if self.tax_field == "tax_ids" else "tax_ids")} for l in LINES]
        if model == "sale.order":
            if domain[0] == ("state", "=", "sale"):
                return [dict(SO, client_order_ref="CAJA-02", state="sale"),
                        dict(SO, id=8, name="S00008", client_order_ref="CAJA-01", state="sale")]
            return []
        raise AssertionError(model)

    def read(self, model, ids, fields):
        if model == "sale.order":
            return [dict(SO, client_order_ref="CAJA-02", state=self.state, partner_id=self.partner)]
        if model == "res.partner":
            return [{"vat": self.vat}]
        raise AssertionError(model)

    def version_info(self):
        return {"server_version": self.version}

    def execute(self, model, method, args, kwargs=None):
        if method == "fields_get":
            return {self.tax_field: {"type": "many2many"}}
        self.created.append((method, args))
        self.create_kwargs = kwargs
        if method == "sync_from_ui":
            return {"pos.order": [{"id": 99, "pos_reference": "Caja X"}]}
        assert method == "create_from_ui"
        return [{"id": 99, "pos_reference": "Caja X"}]


@pytest.fixture
def audit(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl")


MAP = {"CAJA-01": "Ferretería", "CAJA-02": "Frenos"}
SESSION = {"id": 3, "name": "POS/0001"}


def test_list_pending_excludes_already_paid(audit):
    svc = CajaService(FakeRPC(pos_lines=[8]), audit, MAP)
    pending = svc.list_pending()
    assert [o["name"] for o in pending] == ["S00007"]
    assert pending[0]["origin"] == "Frenos"


@pytest.mark.parametrize("version,tax_field,method", [
    ("17.0+e", "tax_id", "create_from_ui"),
    ("18.0", "tax_id", "sync_from_ui"),
    ("saas~18.4+e", "tax_ids", "sync_from_ui"),
    ("19.0", "tax_ids", "sync_from_ui"),
])
def test_charge_ok_writes_audit(audit, version, tax_field, method):
    rpc = FakeRPC(version=version, tax_field=tax_field)
    svc = CajaService(rpc, audit, MAP)
    res = svc.charge(7, SESSION, [PaymentLine(amount=20000, **CASH)], False, "ana")
    assert res["id"] == 99
    assert len(rpc.created) == 1 and rpc.created[0][0] == method
    rec = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["event"] == "cobro_ok"
    assert rec["cajero"] == "ana" and rec["vuelto"] == 8100 and rec["origen"] == "Frenos"
    assert rec["pagos"][0]["method_name"] == "Efectivo" and rec["pagos"][0]["amount"] == 20000


def test_charge_refuses_double_payment(audit):
    rpc = FakeRPC(pos_lines=[7])
    svc = CajaService(rpc, audit, MAP)
    with pytest.raises(AlreadyPaidError):
        svc.charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], False, "ana")
    assert rpc.created == []
    assert json.loads(audit.path.read_text(encoding="utf-8"))["event"] == "cobro_error"


def test_invoice_requires_vat(audit):
    rpc = FakeRPC(vat=False)
    svc = CajaService(rpc, audit, MAP)
    with pytest.raises(RuntimeError, match="RUT"):
        svc.charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], True, "ana")
    assert rpc.created == []


@pytest.mark.parametrize("name,vat,expected", [
    ("Consumidor Final Anónimo", None, True),
    ("CONSUMIDOR FINAL ANONIMO", "", True),
    ("Cliente mostrador", "66666666-6", True),
    ("Cliente mostrador", "66.666.666-6", True),
    ("Ferretería Sur", "76.123.456-7", False),
    ("", None, False),
])
def test_is_anonymous_partner(name, vat, expected):
    assert is_anonymous_partner(name, vat) is expected


@pytest.mark.parametrize("version", ["17.0", "19.0"])
@pytest.mark.parametrize("name,vat,to_invoice,sends", [
    ("Consumidor Final Anónimo", "66666666-6", True, False),
    ("Consumidor Final Anónimo", "66666666-6", False, False),
    ("Ferretería Sur", "76.123.456-7", True, True),
])
def test_anonymous_invoice_is_not_emailed(audit, version, name, vat, to_invoice, sends):
    rpc = FakeRPC(version=version, vat=vat)
    rpc.partner = [8, name]
    svc = CajaService(rpc, audit, MAP)
    svc.charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], to_invoice, "ana")
    payload = rpc.created[0][1][0][0]
    assert payload["to_invoice"] is to_invoice      # el documento se emite igual
    assert rpc.create_kwargs == ({} if sends else {"context": {"generate_pdf": False}})


def test_cancelled_order_is_refused(audit):
    rpc = FakeRPC(state="cancel")
    svc = CajaService(rpc, audit, MAP)
    with pytest.raises(RuntimeError, match="estado"):
        svc.charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], False, "ana")
    assert rpc.created == []


def test_audit_read_today(audit):
    audit.write("login", cajero="ana")
    assert audit.read_today()[0]["cajero"] == "ana"


# ── Origen por vendedor / equipo ─────────────────────────────────────────────

def test_origin_by_salesperson_matching_label():
    m = parse_origin_mapping("CAJA-01=Ventas Ferreteria,CAJA-02=Venta Frenos")
    order = {"client_order_ref": False, "user_id": [12, "Ventas Ferreteria"]}
    assert order_origin(order, m) == "Ventas Ferreteria"
    order = {"client_order_ref": "", "user_id": [13, "venta frenos"]}
    assert order_origin(order, m) == "Venta Frenos"


def test_origin_by_salesperson_matching_key_with_accents():
    m = parse_origin_mapping("Ventas Ferretería=Ferretería,Venta Frenos=Frenos")
    assert order_origin({"user_id": [12, "Ventas Ferreteria"]}, m) == "Ferretería"


def test_origin_prefers_cash_register_ref():
    m = parse_origin_mapping("CAJA-01=Ferretería,CAJA-02=Frenos")
    order = {"client_order_ref": "CAJA-02", "user_id": [12, "Ferretería"]}
    assert order_origin(order, m) == "Frenos"


def test_origin_by_sales_team_and_fallback():
    m = parse_origin_mapping("CAJA-01=Ferretería,CAJA-02=Frenos")
    assert order_origin({"user_id": [1, "Juan"], "team_id": [3, "Frenos"]}, m) == "Frenos"
    assert order_origin({"user_id": [1, "Juan"], "team_id": False}, m) == "Sin origen"


def test_sort_pending_newest_first():
    from caja_core import sort_pending
    orders = [{"name": "A", "create_date": "2026-12-08 10:00:00"},
              {"name": "B", "create_date": "2026-12-18 09:00:00"},
              {"name": "C", "create_date": False, "date_order": "2026-12-17 12:00:00"}]
    assert [o["name"] for o in sort_pending(orders)] == ["B", "C", "A"]


# ── Anular ───────────────────────────────────────────────────────────────────

class CancelRPC(FakeRPC):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.calls = []

    def read(self, model, ids, fields):
        if model == "sale.order" and fields == ["state"]:
            return [{"state": "cancel" if any(c[0] == "action_cancel" for c in self.calls) else self.state}]
        return super().read(model, ids, fields)

    def execute(self, model, method, args, kwargs=None):
        if model == "sale.order":
            self.calls.append((method, args, kwargs))
            return True
        return super().execute(model, method, args, kwargs)


def test_cancel_order(audit):
    rpc = CancelRPC()
    CajaService(rpc, audit, MAP).cancel(7, "ana")
    methods = [c[0] for c in rpc.calls]
    assert methods == ["action_cancel", "message_post"]
    assert rpc.calls[0][2] == {"context": {"disable_cancel_warning": True}}
    assert "ana" in rpc.calls[1][2]["body"]
    rec = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["event"] == "anulado" and rec["pedido"] == "S00007"


def test_cancel_refuses_paid_order(audit):
    rpc = CancelRPC(pos_lines=[7])
    with pytest.raises(AlreadyPaidError):
        CajaService(rpc, audit, MAP).cancel(7, "ana")
    assert rpc.calls == []


def test_cancel_refuses_already_cancelled(audit):
    rpc = CancelRPC(state="cancel")
    with pytest.raises(RuntimeError, match="ya estaba anulado"):
        CajaService(rpc, audit, MAP).cancel(7, "ana")
    assert rpc.calls == []


# ── Cobro con la fecha de la venta ───────────────────────────────────────

def test_past_sale_date():
    from datetime import date
    from caja_core import past_sale_date
    order = {"create_date": "2026-12-29 15:00:00"}
    assert past_sale_date(order, today=date(2026, 12, 31)).date() == date(2026, 12, 29)
    assert past_sale_date(order, today=date(2026, 12, 29)) is None
    assert past_sale_date({"create_date": False}) is None
    assert past_sale_date({"create_date": "basura"}) is None


@pytest.mark.parametrize("version", ["19.0", "17.0+e"])
def test_charge_on_sale_date(audit, version, monkeypatch):
    rpc = FakeRPC(version=version)
    monkeypatch.setitem(SO, "create_date", "2026-12-29 20:42:10")
    svc = CajaService(rpc, audit, MAP)
    svc.charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], False, "ana", 198402, True)
    payload = rpc.created[-1][1][0][0]
    if version.startswith("17"):
        payload = payload["data"]
        assert payload["date_order"] == "2026-12-29T20:42:10.000Z"
        assert payload["statement_ids"][0][2]["name"] == "2026-12-29 20:42:10"
    else:
        assert payload["date_order"] == "2026-12-29 20:42:10"
        assert payload["payment_ids"][0][2]["payment_date"] == "2026-12-29 20:42:10"
    assert '"fecha_venta": "2026-12-29 20:42:10"' in audit.path.read_text(encoding="utf-8")


def test_charge_today_by_default_even_if_the_order_is_old(audit, monkeypatch):
    rpc = FakeRPC(version="19.0")
    monkeypatch.setitem(SO, "create_date", "2020-01-02 12:00:00")
    CajaService(rpc, audit, MAP).charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], False, "ana")
    assert not rpc.created[-1][1][0][0]["date_order"].startswith("2020")


def test_charge_on_sale_date_needs_a_date(audit, monkeypatch):
    rpc = FakeRPC(version="19.0")
    monkeypatch.setitem(SO, "create_date", False)
    with pytest.raises(RuntimeError, match="fecha"):
        CajaService(rpc, audit, MAP).charge(7, SESSION, [PaymentLine(amount=11900, **CASH)], False, "ana", None, True)
    assert not rpc.created
