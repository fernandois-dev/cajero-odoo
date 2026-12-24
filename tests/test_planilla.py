from datetime import date
from urllib.parse import unquote, urlparse

import gspread
import pytest
import requests
from gspread.utils import a1_to_rowcol

from planilla import (
    EntryError,
    SheetClient,
    SheetError,
    entry_row,
    key_email,
    parse_sheet_id,
    plan_write,
    sheet_url,
    side_column,
)

ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"


@pytest.mark.parametrize("text", [
    ID,
    f"  {ID}\n",
    f"https://docs.google.com/spreadsheets/d/{ID}/edit?gid=0#gid=0",
    f"https://docs.google.com/spreadsheets/u/1/d/{ID}/edit",
    sheet_url(ID),
])
def test_accepts_link_or_code(text):
    assert parse_sheet_id(text) == ID


@pytest.mark.parametrize("text", ["", "hola", "https://docs.google.com/document/d/" + ID,
                                  "https://docs.google.com/spreadsheets/d/e/2PACX-corto/pubhtml"])
def test_rejects_other_things(text):
    assert parse_sheet_id(text) is None


# ── Qué escribir ─────────────────────────────────────────────────────────────

def sale(folio=101, total=10000, doc="boleta", **pays):
    pays = pays or {"efectivo": total}
    return {"evento": "venta", "talonario": "Ventas Ferreteria", "folio": folio, "total": total,
            "documento": doc, "ts": "2026-12-24T10:00:00",
            "pagos": [{"medio": k, "clave": k, "monto": v} for k, v in pays.items()]}


def test_fills_the_prewritten_folio():
    rows = [["100", 5000, "", "", 5000, "B"], ["101"], ["102"]]
    assert plan_write(rows, sale()) == (6, [[None, 10000, None, None, 10000, "B"]])


def test_mixed_payment_and_invoice():
    start, rows = plan_write([], sale(total=30400, doc="factura", tarjeta=22300, efectivo=8100))
    assert (start, rows) == (5, [["101", 30400, None, 22300, 8100, "F"]])


def test_rounding_keeps_the_row_balanced():
    row = entry_row(sale(total=1000.9, tarjeta=500.45, efectivo=500.45))
    assert row[1] == 1001 == row[3] + row[4]


def test_same_sale_is_not_written_twice():
    assert plan_write([["101", 10000, "", "", 10000, "B"]], sale()) is None
    assert plan_write([[101.0, 10000, "", "", 10000, "b "]], sale()) is None


def test_never_overwrites_another_sale():
    with pytest.raises(EntryError, match="fila 5"):
        plan_write([["101", 9000, "", "", 9000, "B"]], sale())
    with pytest.raises(EntryError):
        plan_write([["101", "", "", "", "", "B"]], sale())


def test_appends_and_leaves_skipped_folios_written():
    rows = [["100", 5000, "", "", 5000, "B"]]
    start, new = plan_write(rows, sale(folio=103))
    assert start == 6 and [r[0] for r in new] == ["101", "102", "103"]
    assert new[0][1:] == [None] * 5 and new[2][1] == 10000


def test_sale_without_folio_goes_after_the_last_row():
    start, new = plan_write([["100"], [], ["102"]], sale(folio=None))
    assert start == 8 and new[0][0] is None


def test_void_leaves_zero_and_no_document():
    entry = {"evento": "nulo", "talonario": "Venta Frenos", "folio": 101}
    assert plan_write([["101"]], entry) == (5, [[None, 0, None, None, None, None]])
    assert plan_write([["101", 0]], entry) is None


def test_unknown_method_or_book_needs_a_person():
    with pytest.raises(EntryError):
        entry_row(sale(cheque=10000))
    with pytest.raises(EntryError):
        side_column("Sin origen")
    assert side_column("Ventas Ferretería") == 0 and side_column("Venta Frenos") == 7


# ── Cliente, con la API de Google simulada a nivel HTTP ──────────────────────

class FakeGoogle:
    """Responde lo mínimo de la API de Sheets v4 que usa SheetClient."""

    def __init__(self, tabs):
        self.tabs = {name: [list(r) for r in rows] for name, rows in tabs.items()}
        self.ids = {name: i + 1 for i, name in enumerate(tabs)}
        self.fail_update = None

    def request(self, method, endpoint, params=None, data=None, json=None, files=None, headers=None):
        path = unquote(urlparse(endpoint).path)
        if path.endswith(":batchUpdate"):
            self.batch(json["requests"])
            return Reply({})
        if "/values/" in path:
            name, area = path.split("/values/")[1].replace("'", "").split("!")
            first, last = (a1_to_rowcol(c) for c in area.split(":"))
            grid = self.tabs[name]
            if method == "get":
                rows = [r[first[1] - 1:last[1]] for r in grid[first[0] - 1:last[0]]]
                return Reply({"range": area, "majorDimension": "ROWS", "values": rows})
            if self.fail_update:
                raise self.fail_update
            assert params["valueInputOption"] == "RAW"
            for i, row in enumerate(json["values"]):
                while len(grid) < first[0] + i:
                    grid.append([])
                target = grid[first[0] - 1 + i]
                target.extend([""] * (13 - len(target)))
                for j, value in enumerate(row):
                    if value is not None:
                        target[first[1] - 1 + j] = value
            return Reply({})
        return Reply({"properties": {"title": "Copia"}, "sheets": [
            {"properties": {"sheetId": self.ids[n], "title": n, "index": i, "gridProperties": {}}}
            for i, n in enumerate(self.tabs)]})

    def batch(self, requests):
        for r in requests:
            if "duplicateSheet" in r:
                d = r["duplicateSheet"]
                source = next(n for n, i in self.ids.items() if i == d["sourceSheetId"])
                self.tabs[d["newSheetName"]] = [list(x) for x in self.tabs[source]]
                self.ids[d["newSheetName"]] = d["newSheetId"]
            elif "updateCells" in r:
                self.day = r["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]["numberValue"]


class Reply:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


HEAD = ["Folio", "Monto total", "Transferencia", "Klap", "Efectivo", "Documento (B/F)"]
BLANK = [[], [], [], HEAD + [""] + HEAD]


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle({"Leeme": [], "Plantilla": BLANK, "23-12-26": BLANK})
    client = gspread.Client(auth=None, session=object())
    monkeypatch.setattr(client.http_client, "request", fake.request)
    monkeypatch.setattr(gspread, "service_account", lambda **_: client)
    return fake


def test_creates_the_day_tab_and_writes_both_sides(google):
    sheet = SheetClient("clave.json", ID)
    assert sheet.write(sale()) == "24-12-26: fila 5"
    assert google.day == 46380      # 24-12-2026 en días de planilla
    assert sheet.write({**sale(folio=50, tarjeta=10000), "talonario": "Venta Frenos"}) == "24-12-26: fila 5"
    assert sheet.write(sale()) == "24-12-26: ya estaba"
    assert google.tabs["24-12-26"][4] == ["101", 10000, "", "", 10000, "B", "", "50", 10000, "", 10000, "", "B"]
    assert len(google.tabs["23-12-26"]) == 4 and len(google.tabs["Plantilla"]) == 4


def test_check_reports_the_name_and_changed_headers(google):
    assert SheetClient("clave.json", ID).check() == "Copia"
    google.tabs["Plantilla"][3] = ["Otra cosa"] * 13
    with pytest.raises(SheetError, match="encabezados"):
        SheetClient("clave.json", ID).check()


def test_connection_cut_is_retried_only_with_folio(google):
    google.fail_update = requests.exceptions.ConnectionError("cortada")
    with pytest.raises(SheetError, match="Sin conexión"):
        SheetClient("clave.json", ID).write(sale())
    with pytest.raises(EntryError, match="sin folio"):
        SheetClient("clave.json", ID).write(sale(folio=None))


def test_key_email(tmp_path):
    key = tmp_path / "k.json"
    key.write_text('{"type": "service_account", "private_key": "x", "client_email": "caja@p.iam"}')
    assert key_email(key) == "caja@p.iam"
    key.write_text('{"installed": {}}')
    assert key_email(key) == "" and key_email(tmp_path / "no.json") == ""


def test_reads_used_folios_of_today_and_the_previous_day(google):
    day = [list(r) for r in BLANK]
    google.tabs["23-12-26"] = day + [["100", 5000, "", "", 5000, "B", "", "50", 0], ["101"], ["", 300]]
    google.tabs["22-12-26"] = day + [["99", 100]]
    google.tabs["21-12-26"] = day + [["98", 100]]
    google.ids.update({"22-12-26": 22, "21-12-26": 21})
    sheet = SheetClient("clave.json", ID)
    assert sheet.used_folios(date(2026, 12, 24)) == {0: [100, 99], 7: [50]}
    assert "24-12-26" not in google.tabs
    assert sheet.used_folios(date(2026, 12, 22)) == {0: [99, 98], 7: []}
