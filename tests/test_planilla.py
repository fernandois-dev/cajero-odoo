import pytest

from planilla import parse_sheet_id, sheet_url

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
