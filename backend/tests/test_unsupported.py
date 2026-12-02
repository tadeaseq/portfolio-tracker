"""Rows the app can't account for (merger, spin-off, transfer...) must not be ignored silently."""

from conftest import make_account
from t212_csv import csv_bytes, row
from test_upload import upload

from app.models.tax_models import UnsupportedRow
from app.services.t212_trades import parse_t212

ROWS = [
    row("Market buy", "2025-01-06 10:00:00", "ABC", "10", "100", "CZK", id="1", isin="US_ABC"),
    row("Spin-off", "2025-06-02 07:00:00", "ABC", "2", "", "CZK", id="2", isin="US_ABC"),
    row("Market sell", "2026-01-06 10:00:00", "ABC", "10", "150", "CZK", id="3", isin="US_ABC"),
    row("Market buy", "2025-01-06 10:00:00", "OK", "1", "100", "CZK", id="4", isin="US_OK"),
    row("Market sell", "2026-01-06 10:00:00", "OK", "1", "150", "CZK", id="5", isin="US_OK"),
    # cash rows: never a warning
    row("Dividend (Dividend)", "2025-07-01 10:00:00", "OK", "1", "0.5", "CZK", id="6", isin="US_OK"),
    row("ADR Fee", "2025-07-02 10:00:00", "OK", "1", "0.1", "CZK", id="7", isin="US_OK"),
    row("Interest on cash", "2025-07-03 10:00:00", "", "", "", id="8"),
    row("Deposit", "2025-01-02 10:00:00", "", "", "", id="9"),
    row("Currency conversion", "2025-01-02 11:00:00", "", "", "", id="10"),
]


def test_parser_returns_rows_it_does_not_understand(tmp_path):
    f = tmp_path / "x.csv"
    f.write_bytes(csv_bytes([
        *ROWS,
        row("Custody fee", "2025-08-01 10:00:00", "", "", "", id="11"),  # unknown, no security
        row("Market buy", "2025-08-02 10:00:00", "BAD", "", "10", id="12"),  # trade without a quantity
    ]))
    trades, unsupported = parse_t212(str(f))
    assert len(trades) == 4
    assert [(u.action, u.ticker, u.external_id) for u in unsupported] == [
        ("Spin-off", "ABC", "2"), ("Custody fee", "", "11"), ("Market buy", "BAD", "12"),
    ]
    assert unsupported[0].quantity == 2 and unsupported[0].isin == "US_ABC"
    assert unsupported[0].executed_at.isoformat() == "2025-06-02T07:00:00"


def test_upload_lists_them_and_stores_them_once(client, db):
    acc = make_account(db)
    r = upload(client, acc, csv_bytes(ROWS))
    assert r["files"][0]["unsupported"] == [
        {"action": "Spin-off", "ticker": "ABC", "date": "2025-06-02", "quantity": 2.0},
    ]
    upload(client, acc, csv_bytes(ROWS), csv_bytes(ROWS))  # again, and twice in one request
    assert db.query(UnsupportedRow).count() == 1


def test_rows_without_an_id_are_stored_once_too(client, db):
    acc = make_account(db)
    data = csv_bytes([row("Merger", "2025-06-02 07:00:00", "ABC", "1", "", "CZK")])
    upload(client, acc, data)
    upload(client, acc, data)
    assert db.query(UnsupportedRow).count() == 1


def test_report_warns_and_marks_the_affected_sales(client, db):
    upload(client, make_account(db), csv_bytes(ROWS))
    r = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31").json()
    warning = next(w for w in r["warnings"] if w["code"] == "unsupported_rows")
    assert "ABC (Spin-off)" in warning["message"] and warning["securities"] == ["ABC"]
    assert {s["ticker"]: s["unsupported"] for s in r["slices"]} == {"ABC": True, "OK": False}


def test_no_warning_for_a_clean_export(client, db):
    upload(client, make_account(db), csv_bytes([r for r in ROWS if r["Action"] != "Spin-off"]))
    r = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31").json()
    assert not [w for w in r["warnings"] if w["code"] == "unsupported_rows"]
    assert all(s["unsupported"] is False for s in r["slices"])


def test_the_export_carries_the_warning_and_a_note_on_the_sale(client, db):
    upload(client, make_account(db), csv_bytes(ROWS))
    text = client.get("/portfolio/tax/export?year=2026&value_limit=0").content.decode("utf-8-sig")
    assert "ABC (Spin-off)" in text
    abc = next(line for line in text.splitlines() if line.startswith("2026-01-06;ABC;"))
    assert abc.endswith("u titulu jsou neznámé řádky (fúze, spin-off…)")
