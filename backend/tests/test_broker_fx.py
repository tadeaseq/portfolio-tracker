"""The second conversion method: the CZK amounts of the broker's own conversion."""

import pytest
from conftest import make_account, utc
from t212_csv import csv_bytes, row
from test_upload import upload

from app.models.tax_models import TradeFx
from app.services.t212_trades import parse_t212_trades
from app.services.tax_report import TradeRecord, compute_tax_report

CNB = {"USD": 22.0, "GBP": 30.0, "GBX": 0.30, "CZK": 1.0}


def cnb(c, d):
    return CNB[c]


def R(id, side, q, p, ccy, when, broker_rate, fees=(), ticker="X"):
    return TradeRecord(id, ticker, side, q, p, ccy, when, list(fees), "I", "A", broker_rate)


def both(trades, **kw):
    return {m: compute_tax_report(trades, cnb, utc(2025, 1, 1).date(), utc(2026, 12, 31).date(),
                                  value_limit=0, fx_method=m, **kw) for m in ("cnb", "broker")}


def test_parser_reads_the_broker_conversion(tmp_path):
    f = tmp_path / "x.csv"
    f.write_bytes(csv_bytes([
        row("Market buy", "2026-01-05 10:00:00", "A", "2", "100", id="1", fx="0.04"),
        row("Market buy", "2026-01-05 10:00:00", "B", "2", "100", id="2", fx="1.00000000", settle="USD"),
        row("Market buy", "2026-01-05 10:00:00", "C", "2", "100", id="3"),
    ]))
    a, b, c = parse_t212_trades(str(f))
    assert (a.exchange_rate, a.settlement_currency) == (0.04, "CZK")
    assert (b.exchange_rate, b.settlement_currency) == (1.0, "USD")
    assert c.exchange_rate is None


def test_each_method_uses_its_own_rates():
    trades = [  # broker: 21 / 23 CZK per USD, CNB: 22 every day
        R("b", "BUY", 10, 100, "USD", utc(2025, 1, 6), 21.0, [("Currency conversion fee", 2, "USD")]),
        R("s", "SELL", 10, 150, "USD", utc(2026, 1, 6), 23.0, [("Currency conversion fee", 3, "USD")]),
    ]
    r = both(trades)
    c, b = r["cnb"]["slices"][0], r["broker"]["slices"][0]
    assert (c["cost_czk"], c["proceeds_czk"], c["fees_czk"]) == (22_000, 33_000, 5 * 22)
    assert (b["cost_czk"], b["proceeds_czk"], b["fees_czk"]) == (21_000, 34_500, 2 * 21 + 3 * 23)
    assert r["broker"]["summary"]["fx_fallback_trades"] == 0 and r["broker"]["settings"]["fx_method"] == "broker"


def test_pence_and_a_fee_in_pounds_use_the_broker_rate():
    trades = [  # GBX trade: broker gives CZK per penny; the stamp duty is in GBP (= 100 pence)
        R("b", "BUY", 100, 250, "GBX", utc(2025, 2, 3), 0.29, [("Stamp duty reserve tax", 1.25, "GBP")]),
        R("s", "SELL", 100, 300, "GBX", utc(2026, 2, 3), 0.28),
    ]
    s = both(trades)["broker"]["slices"][0]
    assert (s["cost_czk"], s["proceeds_czk"], s["fees_czk"]) == (7250, 8400, 1.25 * 29)


def test_trades_without_a_broker_rate_fall_back_to_cnb_and_are_reported():
    trades = [  # the buy was settled in USD: no CZK amount from the broker
        R("b", "BUY", 10, 100, "USD", utc(2025, 1, 6), None),
        R("s", "SELL", 10, 150, "USD", utc(2026, 1, 6), 23.0),
    ]
    r = both(trades)["broker"]
    assert (r["slices"][0]["cost_czk"], r["slices"][0]["proceeds_czk"]) == (22_000, 34_500)
    assert r["summary"]["fx_fallback_trades"] == 1
    assert [w["code"] for w in r["warnings"]] == ["fx_fallback"]


def test_unknown_method_is_rejected():
    with pytest.raises(ValueError):
        compute_tax_report([], cnb, utc(2025, 1, 1).date(), utc(2025, 12, 31).date(), fx_method="ecb")


# ---- through the API -----------------------------------------------------------

ROWS = [  # T212: Total = qty * price / Exchange rate, in CZK
    row("Market buy", "2025-01-06 10:00:00", "AAA", "10", "100", id="1", isin="US1", fx="0.04761905",
        conv_fee="31.5"),  # 21 CZK/USD
    row("Market sell", "2026-01-06 10:00:00", "AAA", "10", "150", id="2", isin="US1", fx="0.04347826",
        conv_fee="51.75"),  # 23 CZK/USD
    row("Market buy", "2025-03-03 10:00:00", "BBB", "5", "200", id="3", isin="US2", fx="1.00000000",
        settle="USD"),  # settled from the USD sub-account: no CZK amount
    row("Market sell", "2026-03-02 10:00:00", "BBB", "5", "220", id="4", isin="US2", fx="0.04347826"),
]


def get(client, method):
    r = client.get(f"/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31&fx_method={method}")
    assert r.status_code == 200, r.text
    return r.json()


def test_report_in_both_methods_with_a_comparison(client, db):
    upload(client, make_account(db), csv_bytes(ROWS))
    cnb_r, broker_r = get(client, "cnb"), get(client, "broker")
    # CNB (22 every day): AAA 10*50*22, BBB 5*20*22
    assert cnb_r["summary"]["gross_profit_czk"] == pytest.approx(11_000 + 2200)
    # broker: AAA 10*150*23 - 10*100*21; BBB 5*220*23 - 5*200*22 (its buy falls back to CNB)
    assert broker_r["summary"]["gross_profit_czk"] == pytest.approx(34_500 - 21_000 + 25_300 - 22_000, abs=0.05)
    assert broker_r["summary"]["fees_czk"] == cnb_r["summary"]["fees_czk"] == pytest.approx(31.5 + 51.75)
    assert broker_r["summary"]["fx_fallback_trades"] == 1
    assert cnb_r["comparison"] == broker_r["comparison"]
    assert cnb_r["comparison"]["broker"]["gross_profit_czk"] == broker_r["summary"]["gross_profit_czk"]
    assert cnb_r["comparison"]["cnb"]["taxable_profit_czk"] == cnb_r["summary"]["taxable_profit_czk"]
    assert client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31&fx_method=x").status_code == 422


def test_reuploading_fills_in_the_broker_rate_of_older_rows(client, db):
    acc = make_account(db)
    upload(client, acc, csv_bytes(ROWS))
    db.query(TradeFx).delete()
    db.commit()  # = rows stored before the broker rate was kept
    assert get(client, "broker")["summary"]["fx_fallback_trades"] == 4
    assert upload(client, acc, csv_bytes(ROWS))["imported_transactions"] == 0
    assert get(client, "broker")["summary"]["fx_fallback_trades"] == 1  # only the USD-settled buy
