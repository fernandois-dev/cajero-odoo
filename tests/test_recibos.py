import pytest

from recibos import DONE, REVIEW, SOLVED, ReceiptLedger, parse_number, reliable_top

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


def test_warns_far_repeated_old_and_missing(ledger):
    assert ledger.warning(FER, 101) == ""
    assert ledger.warning(FER, 111) == ""
    assert "lejos" in ledger.warning(FER, 112)
    assert "anterior" in ledger.warning(FER, 90)
    assert "No ingresaste" in ledger.warning(FER, None)
    ledger.record_sale(FER, 101, "ana", pedido="S1")
    assert "ya está registrado: S1" in ledger.warning(FER, 101)


def test_customers_pay_out_of_order(ledger):
    ledger.start({FER: 4}, "ana")
    for number, proposed, pending in [(6, 7, [5]), (5, 7, []), (8, 9, [7]), (7, 9, [])]:
        assert ledger.warning(FER, number) == ""
        ledger.record_sale(FER, number, "ana", pedido=f"S{number}")
        assert ledger.next(FER) == proposed
        assert ledger.pending(FER) == pending


def test_pending_survives_the_next_opening(ledger):
    ledger.record_sale(FER, 103, "ana", pedido="S1")
    again = reopen(ledger)
    again.start({FER: 105}, "ana", session_id=8)
    assert again.pending(FER) == [101, 102]
    again.start({FER: 9000}, "ana", session_id=9)   # otro talonario
    assert again.pending(FER) == []


def test_void_clears_a_pending_receipt(ledger):
    ledger.record_sale(FER, 102, "ana", pedido="S1")
    ledger.void(FER, 101, "ana")
    assert ledger.pending(FER) == [] and ledger.next(FER) == 103


def test_receipt_from_the_other_pad_moves_only_its_own_sequence(ledger):
    ledger.start({FER: 198214, FRE: 197330}, "ana")
    assert FRE in ledger.warning(FER, 197331)
    ledger.record_sale(FER, 197331, "ana", pedido="S1")
    assert ledger.next(FER) == 198215 and ledger.next(FRE) == 197332
    assert "ya está" in ledger.warning(FRE, 197331)
    ledger.record_sale(FRE, 198215, "ana", pedido="S2")
    assert ledger.next(FER) == 198216 and ledger.next(FRE) == 197332


def test_new_pad_is_not_a_gap(ledger):
    ledger.record_sale(FER, 5000, "ana", pedido="S1")
    assert ledger.pending(FER) == []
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
    assert ledger.pending(FER) == []


def test_sheet_queue_survives_a_restart(ledger):
    ledger.record_sale(FER, 101, "ana", pedido="S1")      # sin planilla configurada: no se encola
    assert ledger.queued() == []
    ledger.sheet_id = "hoja-1"
    for number in (102, 103, 104):
        ledger.record_sale(FER, number, "ana", pedido=f"S{number}")
    ledger.void(FER, 105, "ana")
    a, b, _, _ = [e["id"] for e in ledger.queued()]
    ledger.sheet_result(a, DONE)
    ledger.sheet_result(b, REVIEW, "ocupado")
    again = reopen(ledger)
    assert [e["folio"] for e in again.queued()] == [104, 105]
    assert again.queued()[0]["planilla_id"] == "hoja-1"
    [(entry, why)] = again.to_review()
    assert entry["folio"] == 103 and why == "ocupado"
    again.sheet_result(b, SOLVED)
    assert reopen(again).to_review() == []
    assert reopen(again).next(FER) == 106


def test_damaged_line_is_ignored(ledger):
    with ledger.path.open("a", encoding="utf-8") as fh:
        fh.write('{"evento": "ven\n')
    assert reopen(ledger).last(FER) == 100


def test_ten_sales_by_hand_then_automatic(ledger):
    ledger.sheet_id = "hoja-1"
    ledger.record_sale(FER, 101, "ana", to_sheet=False, pedido="S1")   # a mano, pero cobrada en la app
    assert ledger.queued() == [] and ledger.next(FER) == 102
    assert ledger.add_from_sheet(FER, [101, 102, 103, 105, 106, 107, 108, 109, 110])
    assert ledger.next(FER) == 111 and ledger.pending(FER) == [104]
    assert "planilla" in ledger.warning(FER, 105)
    assert not ledger.add_from_sheet(FER, [101, 102, 103])             # nada nuevo
    assert reopen(ledger).next(FER) == 111


def test_own_record_wins_when_the_sheet_is_behind(ledger):
    ledger.record_sale(FER, 108, "ana", to_sheet=False, pedido="S1")
    ledger.add_from_sheet(FER, [101, 102])
    assert ledger.next(FER) == 109 and ledger.pending(FER) == [103, 104, 105, 106, 107]


def test_typo_in_the_sheet_does_not_move_the_sequence(ledger):
    ledger.add_from_sheet(FER, [101, 102, 1030])
    assert ledger.next(FER) == 103
    assert reliable_top([]) is None and reliable_top([7]) == 7


def test_first_use_and_long_absence_learn_from_the_sheet(tmp_path):
    led = ReceiptLedger(tmp_path / "x.jsonl", [FER, FRE])
    led.add_from_sheet(FER, [198214, 198215, 197330])
    led.add_from_sheet(FRE, [197331, 197332])
    assert led.next(FER) == 198216 and led.next(FRE) == 197333
    led.add_from_sheet(FER, [198900, 198901])
    assert led.next(FER) == 198902


def test_receipt_of_the_other_pad_in_the_sheet(ledger):
    ledger.start({FER: 198214, FRE: 197330}, "ana")
    ledger.add_from_sheet(FER, [198215, 197331])
    assert ledger.next(FER) == 198216 and ledger.next(FRE) == 197332


def test_past_sale_accepts_old_or_missing_receipt(ledger):
    assert ledger.warning(FER, None) and ledger.warning(FER, None, past=True) == ""
    assert ledger.warning(FER, 50) and ledger.warning(FER, 50, past=True) == ""
    ledger.record_sale(FER, 50, "ana", to_sheet=False, pedido="S9")
    assert ledger.next(FER) == 101 and ledger.queued() == []      # no mueve el correlativo ni la planilla
    assert "ya está" in ledger.warning(FER, 50, past=True)         # el mismo folio dos veces sí avisa
