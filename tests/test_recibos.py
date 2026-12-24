import pytest

from recibos import ReceiptLedger, parse_number

FER, FRE = "Ferretería", "Frenos"


@pytest.fixture
def ledger(tmp_path):
    led = ReceiptLedger(tmp_path / "recibos.jsonl", [FER, FRE])
    led.start({FER: 100, FRE: 50}, "ana", session_id=7)
    return led


def reopen(ledger):
    return ReceiptLedger(ledger.path, ledger.books)


def test_parse_number():
    assert parse_number(" 198.150 ") == 198150
    assert parse_number("") is None
    assert parse_number("abc") is None


def test_first_use_has_no_proposal(tmp_path):
    led = ReceiptLedger(tmp_path / "x.jsonl", [FER])
    assert led.last(FER) is None and led.next(FER) is None
    assert led.warning(FER, 5) == ""
    led.record_sale(FER, 5, "ana", pedido="S1")
    assert led.next(FER) == 6


def test_each_book_has_its_own_sequence(ledger):
    ledger.record_sale(FER, 101, "ana", pedido="S1")
    assert ledger.next(FER) == 102
    assert ledger.next(FRE) == 51


def test_next_day_proposes_last_sale(ledger):
    ledger.record_sale(FER, 101, "ana", pedido="S1")
    again = reopen(ledger)
    assert again.last(FER) == 101
    assert again.last(FRE) == 50
    assert again.started(7) and not again.started(8)


def test_warns_skipped_repeated_old_and_missing(ledger):
    assert ledger.warning(FER, 101) == ""
    assert ledger.warning(FER, 102) == "Se salta el recibo 101."
    assert ledger.warning(FER, 104) == "Se saltan 3 recibos: del 101 al 103."
    assert "anterior" in ledger.warning(FER, 90)
    assert "No ingresaste" in ledger.warning(FER, None)
    ledger.record_sale(FER, 101, "ana", pedido="S1")
    assert "ya está registrado: S1" in ledger.warning(FER, 101)


def test_late_receipt_fills_the_gap_without_moving_the_sequence(ledger):
    ledger.record_sale(FER, 103, "ana", pedido="S1")
    assert ledger.skipped(FER) == [101, 102]
    assert ledger.warning(FER, 101) == ""
    ledger.record_sale(FER, 101, "ana", pedido="S2")
    assert ledger.skipped(FER) == [102]
    assert ledger.next(FER) == 104


def test_new_pad_is_not_a_gap(ledger):
    ledger.record_sale(FER, 5000, "ana", pedido="S1")
    assert ledger.skipped(FER) == []
    assert ledger.next(FER) == 5001


def test_void_uses_the_number_only_once(ledger):
    ledger.void(FER, 101, "ana")
    assert ledger.next(FER) == 102
    assert "nulo" in ledger.warning(FER, 101)
    with pytest.raises(ValueError):
        ledger.void(FER, 101, "ana")


def test_sale_without_receipt_keeps_the_sequence(ledger):
    ledger.record_sale(FER, None, "ana", pedido="S1")
    assert ledger.next(FER) == 101


def test_correction_can_go_back(ledger):
    ledger.record_sale(FER, 120, "ana", pedido="S1")
    ledger.start({FER: 101}, "ana")
    assert reopen(ledger).next(FER) == 102
    assert ledger.skipped(FER) == []


def test_damaged_line_is_ignored(ledger):
    with ledger.path.open("a", encoding="utf-8") as fh:
        fh.write('{"evento": "ven\n')
    assert reopen(ledger).last(FER) == 100
