"""Pruebas del cierre y apertura de caja (sesión POS)."""
from datetime import date, datetime, timezone

import pytest

from caja_core import (
    AuditLog,
    CajaService,
    closing_note,
    parse_closing_data,
    session_local_start,
    session_needs_closing,
)

DATA_19 = {
    "orders_details": {"quantity": 12, "amount": 250000},
    "default_cash_details": {
        "name": "Efectivo", "amount": 130000, "opening": 20000, "payment_amount": 115000,
        "moves": [{"name": "Retiro", "amount": -5000}], "id": 1,
    },
    "non_cash_payment_methods": [
        {"name": "Tarjeta", "amount": 90000, "number": 5, "id": 2, "type": "bank"},
        {"name": "Transferencia", "amount": 45000, "number": 2, "id": 3, "type": "bank"},
        {"name": "Customer Account", "amount": 0, "number": 0, "id": 4, "type": "pay_later"},
    ],
}


def _utc(local: datetime) -> str:
    """start_at como lo guarda Odoo (UTC) para una hora local dada."""
    return local.astimezone().astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_parse_closing_data_odoo19():
    s = parse_closing_data(DATA_19)
    assert (s.orders_count, s.orders_amount) == (12, 250000)
    assert s.has_cash and s.cash_opening == 20000 and s.cash_payments == 115000
    assert s.cash_moves == -5000 and s.expected_cash == 130000
    assert [m["name"] for m in s.other_methods] == ["Tarjeta", "Transferencia"]
    assert s.difference(128000) == -2000
    assert s.difference(130000) == 0


def test_parse_closing_data_odoo17_and_no_cash():
    s = parse_closing_data({"orders_details": {"quantity": 1, "amount": 10},
                            "default_cash_details": {},
                            "other_payment_methods": [{"name": "Tarjeta", "amount": 10, "number": 1}]})
    assert not s.has_cash
    assert s.other_methods == [{"name": "Tarjeta", "amount": 10.0, "count": 1}]


def test_session_needs_closing():
    yesterday_noon = datetime.combine(date(2026, 12, 19), datetime.min.time()).replace(hour=12)
    today_9 = datetime(2026, 12, 21, 9, 0)
    old = {"state": "opened", "start_at": _utc(yesterday_noon)}
    new = {"state": "opened", "start_at": _utc(today_9)}
    assert session_local_start(new) == today_9
    assert session_needs_closing(old, today=date(2026, 12, 21))
    assert not session_needs_closing(new, today=date(2026, 12, 21))
    assert session_needs_closing({"state": "closing_control", "start_at": _utc(today_9)}, today=date(2026, 12, 21))
    assert not session_needs_closing(None)
    assert not session_needs_closing({"state": "opening_control", "start_at": False})


def test_closing_note():
    s = parse_closing_data(DATA_19)
    note = closing_note("ana", s, 128000, "faltó vuelto")
    assert "ana" in note and "$128.000" in note and "$130.000" in note and "-$2.000" in note
    assert note.endswith("faltó vuelto")


class SessionRPC:
    uid = 42

    def __init__(self, state="opened", version="19.0", close_result=None, cash=True):
        self.state = state
        self.version = version
        self.close_result = close_result if close_result is not None else {"successful": True}
        self.cash = cash
        self.calls = []

    def version_info(self):
        return {"server_version": self.version}

    def search_read(self, model, domain, fields, **kw):
        if model == "pos.session":
            if domain and domain[0][0] == "state":
                return [] if self.state == "closed" else [self._row()]
            return [dict(self._row(), state="closed", cash_register_balance_end_real=30000)]
        if model == "pos.config":
            return [{"id": 1, "name": "Caja"}]
        raise AssertionError(model)

    def _row(self):
        return {"id": 7, "name": "POS/0007", "state": self.state, "start_at": "2026-12-19 12:00:00",
                "config_id": [1, "Caja"], "payment_method_ids": [1, 2], "cash_register_balance_end_real": 0}

    def read(self, model, ids, fields):
        return [self._row()]

    def execute(self, model, method, args, kwargs=None):
        self.calls.append((method, args))
        if method == "get_closing_control_data":
            data = dict(DATA_19)
            if not self.cash:
                data["default_cash_details"] = {}
            return data
        if method == "post_closing_cash_details":
            return {"successful": True}
        if method == "update_closing_control_state_session":
            self.state = "closing_control"
            return None
        if method == "close_session_from_ui":
            if self.close_result.get("successful"):
                self.state = "closed"
            return self.close_result
        if method == "create":
            self.state = "opening_control"
            return 7
        if method in ("set_opening_control", "set_cashbox_pos"):
            self.state = "opened"
            return None
        raise AssertionError(method)


def _service(rpc, tmp_path):
    return CajaService(rpc, AuditLog(tmp_path / "a.jsonl"), {}), tmp_path / "a.jsonl"


def test_close_session_happy_path(tmp_path):
    rpc = SessionRPC()
    svc, audit = _service(rpc, tmp_path)
    summary = svc.close_session(svc.find_session(), 128000, "ana", "")
    methods = [c[0] for c in rpc.calls]
    assert methods == ["get_closing_control_data", "post_closing_cash_details",
                       "update_closing_control_state_session", "close_session_from_ui"]
    assert rpc.calls[1][1] == [[7], 128000]
    assert summary.difference(128000) == -2000
    text = audit.read_text(encoding="utf-8")
    assert '"cierre_caja"' in text and '"diferencia": -2000' in text


def test_close_session_without_cash_method_skips_cash_details(tmp_path):
    rpc = SessionRPC(cash=False)
    svc, _ = _service(rpc, tmp_path)
    svc.close_session(svc.find_session(), 0, "ana")
    assert "post_closing_cash_details" not in [c[0] for c in rpc.calls]


def test_close_session_reports_odoo_refusal(tmp_path):
    rpc = SessionRPC(close_result={"successful": False, "message": "You cannot close the POS while there are still draft orders"})
    svc, audit = _service(rpc, tmp_path)
    with pytest.raises(RuntimeError, match="borrador"):
        svc.close_session(svc.find_session(), 130000, "ana")
    assert "cierre_caja_error" in audit.read_text(encoding="utf-8")


def test_close_session_rejects_closed(tmp_path):
    rpc = SessionRPC(state="closed")
    svc, _ = _service(rpc, tmp_path)
    with pytest.raises(RuntimeError, match="ya estaba cerrada"):
        svc.close_session({"id": 7, "name": "POS/0007"}, 1000, "ana")


@pytest.mark.parametrize("version,method", [("19.0", "set_opening_control"), ("17.0", "set_cashbox_pos")])
def test_open_session(tmp_path, version, method):
    rpc = SessionRPC(state="closed", version=version)
    svc, audit = _service(rpc, tmp_path)
    assert svc.suggested_opening_cash() == 30000
    session = svc.open_session("", 30000, "ana")
    assert session["state"] == "opened"
    create = next(c for c in rpc.calls if c[0] == "create")
    assert create[1] == [{"config_id": 1, "user_id": 42}]
    assert (method, [[7], 30000, ""]) in rpc.calls
    assert '"apertura_caja"' in audit.read_text(encoding="utf-8")


def test_open_session_refuses_when_one_is_open(tmp_path):
    rpc = SessionRPC(state="opened")
    svc, _ = _service(rpc, tmp_path)
    with pytest.raises(RuntimeError, match="sin cerrar"):
        svc.open_session("", 0, "ana")


def test_needs_opening_cash():
    from caja_core import needs_opening_cash
    s = parse_closing_data(DATA_19)
    assert not needs_opening_cash({"state": "opened"}, s)
    empty = parse_closing_data({"default_cash_details": {"name": "Efectivo", "amount": 5000, "opening": 0,
                                                         "payment_amount": 5000, "moves": []}})
    assert needs_opening_cash({"state": "opened"}, empty)
    assert not needs_opening_cash({"state": "closing_control"}, empty)
    assert not needs_opening_cash({"state": "opened"}, parse_closing_data({}))


class CashMoveRPC(SessionRPC):
    def __init__(self, legacy):
        super().__init__()
        self.legacy = legacy

    def execute(self, model, method, args, kwargs=None):
        if method == "try_cash_in_out":
            self.calls.append((method, args))
            if self.legacy and len(args) == 6:
                raise RuntimeError("try_cash_in_out() takes 5 positional arguments but 6 were given")
            return None
        return super().execute(model, method, args, kwargs)


@pytest.mark.parametrize("legacy", [False, True])
def test_add_opening_cash(tmp_path, legacy):
    rpc = CashMoveRPC(legacy)
    svc, audit = _service(rpc, tmp_path)
    svc.add_opening_cash({"id": 7, "name": "POS/0007"}, 20000, "ana")
    last = rpc.calls[-1][1]
    assert last[:3] == [[7], "in", 20000]
    assert len(last) == (5 if legacy else 6)
    assert '"fondo_inicial"' in audit.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        svc.add_opening_cash({"id": 7}, 0, "ana")


class ExpenseRPC(SessionRPC):
    def __init__(self, account=True, can_create=True):
        super().__init__()
        self.account, self.can_create = account, can_create

    def search_read(self, model, domain, fields, **kw):
        if model == "account.account":
            return [{"id": 600, "name": "Gastos menores"}] if self.account else []
        return super().search_read(model, domain, fields, **kw)

    def read(self, model, ids, fields):
        if fields == ["cash_journal_id"]:
            return [{"cash_journal_id": [9, "Efectivo"]}]
        return super().read(model, ids, fields)

    def execute(self, model, method, args, kwargs=None):
        if method in ("try_cash_in_out", "create") and model in ("pos.session", "account.bank.statement.line"):
            self.calls.append((model + "." + method, args))
            if model == "account.bank.statement.line" and not self.can_create:
                raise RuntimeError("Access Denied")
            return 1
        return super().execute(model, method, args, kwargs)


def test_expense_without_account_is_cash_out(tmp_path):
    rpc = ExpenseRPC()
    svc, audit = _service(rpc, tmp_path)
    assert svc.record_expense(svc.find_session(), 3500, " bolsas ", "ana") == "transitoria"
    name, args = rpc.calls[-1]
    assert name == "pos.session.try_cash_in_out" and args[1:3] == ["out", 3500]
    assert "bolsas" in args[3]
    assert '"gasto_menor"' in audit.read_text(encoding="utf-8")


def test_expense_with_account_posts_against_it(tmp_path):
    rpc = ExpenseRPC()
    svc, _ = _service(rpc, tmp_path)
    assert svc.record_expense(svc.find_session(), 3500, "encomienda", "ana", "610100") == "gasto"
    name, args = rpc.calls[-1]
    assert name == "account.bank.statement.line.create"
    vals = args[0]
    assert vals["amount"] == -3500 and vals["counterpart_account_id"] == 600 and vals["journal_id"] == 9
    assert vals["pos_session_id"] == 7


def test_expense_falls_back_without_permission(tmp_path):
    rpc = ExpenseRPC(can_create=False)
    svc, audit = _service(rpc, tmp_path)
    assert svc.record_expense(svc.find_session(), 1000, "bolsas", "ana", "610100") == "transitoria"
    assert rpc.calls[-1][0] == "pos.session.try_cash_in_out"
    assert "Access Denied" in audit.read_text(encoding="utf-8")


def test_expense_validation(tmp_path):
    svc, _ = _service(ExpenseRPC(), tmp_path)
    with pytest.raises(ValueError):
        svc.record_expense(svc.find_session(), 1000, "  ", "ana")
    with pytest.raises(ValueError):
        svc.record_expense(svc.find_session(), 0, "bolsas", "ana")
