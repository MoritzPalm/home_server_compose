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
