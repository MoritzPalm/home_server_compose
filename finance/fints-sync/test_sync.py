import datetime
from collections import namedtuple
from decimal import Decimal

from sync import to_actual

Amount = namedtuple("Amount", "amount currency")
Tx = namedtuple("Tx", "data")


def tx(amount, purpose="Kartenzahlung", name="REWE", day=3):
    return Tx({"date": datetime.date(2026, 11, day), "amount": Amount(Decimal(amount), "EUR"),
               "applicant_name": name, "purpose": purpose, "applicant_iban": None})


def test_amount_sign_and_cents():
    rows = to_actual([tx("-12.34"), tx("1500.00", name="Arbeitgeber")])
    assert [r["amount"] for r in rows] == [-1234, 150000]
    assert rows[0]["date"] == "2026-11-03"


def test_identical_bookings_get_distinct_stable_ids():
    first = to_actual([tx("-3.50"), tx("-3.50")])
    again = to_actual([tx("-3.50"), tx("-3.50")])
    assert first[0]["imported_id"] != first[1]["imported_id"]
    assert [r["imported_id"] for r in first] == [r["imported_id"] for r in again]


def test_camt_purpose_list_and_missing_name():
    row = to_actual([tx("-1", purpose=["Zeile 1", None, "Zeile 2"], name=None)])[0]
    assert row["notes"] == "Zeile 1 Zeile 2"
    assert row["payee_name"] == "Unknown"


def test_rejected_login_pauses_bank_but_network_error_does_not(tmp_path, monkeypatch):
    import json
    import sync
    from fints.exceptions import FinTSClientError, FinTSConnectionError
    (tmp_path / "banks.json").write_text(json.dumps({"banks": [{"name": "spk"}, {"name": "ing"}]}))
    monkeypatch.setattr(sync, "DATA", tmp_path)
    monkeypatch.setattr(sync, "actual", lambda *a, **k: {})
    monkeypatch.setattr(sync, "notify", lambda msg: None)
    errors = {"spk": FinTSClientError("rejected"), "ing": FinTSConnectionError("timeout")}
    calls = []

    def fake_sync(bank):
        calls.append(bank["name"])
        raise errors[bank["name"]]

    monkeypatch.setattr(sync, "sync_bank", fake_sync)
    sync.run_once()
    sync.run_once()
    assert calls == ["spk", "ing", "ing"]  # spk is not retried, ing is
    assert (tmp_path / "paused-spk").exists()
    assert not (tmp_path / "last_success").exists()


def test_hanseatic_rows():
    from sync import hanseatic_rows
    txs = [
        {"amount": -23.9, "date": "03.11.2026", "transactionDate": "01.11.2026", "recipientName": "REWE",
         "description": "REWE Markt Regensburg", "transactionId": "T1", "booked": True},
        {"amount": -5.0, "date": "04.11.2026", "description": "Reservierung", "transactionId": "T2", "booked": False},
        {"amount": 150.0, "date": "05.11.2026", "description": "Zahlung danke", "transactionTime": "10:00"},
    ]
    rows = hanseatic_rows(txs)
    assert len(rows) == 2  # the reservation is skipped
    assert rows[0]["date"] == "2026-11-01"  # purchase date, not booking date
    assert rows[0]["amount"] == -2390
    assert rows[0]["payee_name"] == "REWE"
    assert rows[0]["imported_id"] == "hanseatic:T1:-23.9"
    assert rows[1]["amount"] == 15000 and rows[1]["payee_name"] == "Zahlung danke"
    assert rows[1]["imported_id"] == hanseatic_rows([txs[2]])[0]["imported_id"]  # fallback id is stable
