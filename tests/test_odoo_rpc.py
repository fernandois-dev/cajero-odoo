"""El cliente JSON-RPC debe aceptar respuestas sin 'result' (métodos que devuelven None)."""
import pytest

from odoo_rpc import OdooRPC


class FakeResp:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def _rpc(data):
    rpc = OdooRPC("https://x", "db", "u", "p")
    rpc._http.post = lambda *a, **k: FakeResp(data)
    return rpc


def test_missing_result_means_none():
    assert _rpc({"jsonrpc": "2.0", "id": 1}).execute("pos.session", "try_cash_in_out", [[1]]) is None


def test_result_and_error():
    assert _rpc({"jsonrpc": "2.0", "id": 1, "result": 5}).execute("m", "f", []) == 5
    with pytest.raises(RuntimeError, match="boom"):
        _rpc({"error": {"data": {"message": "boom"}}}).execute("m", "f", [])
