from datetime import date

from conftest import make_account, utc
from t212_csv import csv_bytes, row
from test_upload import upload

from app.services.tax_report import (
    TradeRecord,
    compute_tax_report,
    local_date,
    time_test_met,
)

RATES = {"USD": 22.0, "CZK": 1.0, "GBX": 0.3}


def rf(c, d):
    return RATES[c]


def R(id, t, side, q, p, ccy, dt, fees=(), isin="", account=""):
    return TradeRecord(id, t, side, q, p, ccy, dt, list(fees), isin, account)


def report(trades, year=2026, **kw):
    return compute_tax_report(trades, rf, date(year, 1, 1), date(year, 12, 31), **kw)


def test_fifo_two_lots_with_fees():
    tr = [
        R("b1", "AAA", "BUY", 10, 100, "USD", utc(2022, 1, 10), [("Currency conversion fee", 20, "CZK")]),
        R("b2", "AAA", "BUY", 10, 120, "USD", utc(2025, 6, 1), [("Currency conversion fee", 30, "CZK")]),
        R("s1", "AAA", "SELL", 15, 150, "USD", utc(2026, 3, 1), [("Currency conversion fee", 15, "CZK")]),
    ]
    a, b = report(tr)["slices"]
    assert (a["proceeds_czk"], a["cost_czk"], a["fees_czk"], a["net_czk"]) == (33000, 22000, 30, 10970)
    assert a["status"] == "exempt_time_test"
    assert (b["quantity"], b["proceeds_czk"], b["cost_czk"], b["fees_czk"]) == (5, 16500, 13200, 20)
    assert b["status"] == "exempt_value_limit"

    r = report(tr, value_limit=10_000)  # now the limit is exceeded
    assert r["slices"][1]["status"] == "taxable"
    s = r["summary"]
    assert (s["gross_profit_czk"], s["fees_czk"], s["net_profit_czk"], s["taxable_profit_czk"]) == (14300, 50, 14250, 3280)


def test_taxable_result_never_below_zero_and_period_is_a_window():
    tr = [
        R("b1", "AAA", "BUY", 10, 100, "USD", utc(2025, 1, 10)),
        R("s1", "AAA", "SELL", 10, 50, "USD", utc(2025, 6, 1)),
    ]
    s = report(tr, year=2025, value_limit=5000)["summary"]
    assert s["taxable_profit_czk"] == 0 and s["taxable_result_raw_czk"] == -11000
    r = compute_tax_report(tr, rf, date(2025, 7, 1), date(2025, 12, 31))
    assert r["summary"]["sales_count"] == 0


def test_unmatched_sale_counts_towards_the_limit():
    tr = [
        R("b", "AAA", "BUY", 10, 100, "CZK", utc(2026, 1, 5)),
        R("s", "AAA", "SELL", 200, 1000, "CZK", utc(2026, 3, 5)),  # 190 shares have no purchase
    ]
    r = report(tr)
    y = r["years"][0]
    assert y["limit_exceeded"] and y["incomplete_history"]
    assert y["unmatched_proceeds"] == 190_000
    assert r["slices"][0]["status"] == "taxable"
    assert any(w["code"] == "unmatched_sales" for w in r["warnings"])


def test_exempt_by_limit_is_flagged_uncertain_when_history_is_incomplete():
    tr = [
        R("b", "AAA", "BUY", 10, 100, "CZK", utc(2026, 1, 5)),
        R("s", "AAA", "SELL", 20, 100, "CZK", utc(2026, 3, 5)),  # 10 unmatched, total 2 000 CZK
    ]
    sl = report(tr)["slices"][0]
    assert sl["status"] == "exempt_value_limit" and sl["uncertain"] is True


def test_limit_reading_strict_and_lenient():
    tr = [  # 90 000 sold after 3+ years, 50 000 sold earlier
        R("b1", "OLD", "BUY", 10, 5000, "CZK", utc(2020, 1, 1)),
        R("s1", "OLD", "SELL", 10, 9000, "CZK", utc(2026, 3, 1)),
        R("b2", "NEW", "BUY", 10, 4000, "CZK", utc(2026, 1, 1)),
        R("s2", "NEW", "SELL", 10, 5000, "CZK", utc(2026, 3, 1)),
    ]
    strict = report(tr)  # default
    lenient = report(tr, limit_includes_time_test_sales=False)
    new = lambda r: next(s for s in r["slices"] if s["ticker"] == "NEW")
    assert new(strict)["status"] == "taxable" and strict["summary"]["taxable_profit_czk"] == 10_000
    assert new(lenient)["status"] == "exempt_value_limit" and lenient["summary"]["taxable_profit_czk"] == 0
    for r in (strict, lenient):
        assert any(w["code"] == "limit_interpretation" for w in r["warnings"])


def test_no_interpretation_warning_when_both_readings_agree():
    tr = [
        R("b", "AAA", "BUY", 1, 100, "CZK", utc(2026, 1, 5)),
        R("s", "AAA", "SELL", 1, 150, "CZK", utc(2026, 3, 5)),
    ]
    assert not any(w["code"] == "limit_interpretation" for w in report(tr)["warnings"])


def test_dates_are_czech_dates():
    assert local_date(utc(2025, 12, 31, 23, 30)) == date(2026, 1, 1)
    tr = [
        R("b", "AAA", "BUY", 1, 100, "CZK", utc(2025, 6, 1)),
        R("s", "AAA", "SELL", 1, 150, "CZK", utc(2025, 12, 31, 23, 30)),  # 1 Jan in Prague
    ]
    assert report(tr, year=2025)["summary"]["sales_count"] == 0
    r = report(tr, year=2026)
    assert r["summary"]["sales_count"] == 1 and r["slices"][0]["sold_on"] == "2026-01-01"


def test_time_test_edges():
    assert not time_test_met(date(2023, 3, 1), date(2026, 3, 1), 3)
    assert time_test_met(date(2023, 3, 1), date(2026, 3, 2), 3)
    assert not time_test_met(date(2024, 2, 29), date(2027, 3, 1), 3)
    assert time_test_met(date(2024, 2, 29), date(2027, 3, 2), 3)


def test_reverse_split_keeps_the_value():
    tr = [
        R("b", "XXX", "BUY", 30, 10, "USD", utc(2025, 1, 1)),
        R("o", "XXX", "SPLIT_OUT", 30, 6, "USD", utc(2025, 6, 1)),
        R("i", "XXX", "SPLIT_IN", 10, 18, "USD", utc(2025, 6, 1)),
        R("s", "XXX", "SELL", 5, 30, "USD", utc(2025, 9, 1)),
    ]
    sl = report(tr, year=2025, value_limit=0)["slices"][0]
    assert sl["cost_czk"] == sl["proceeds_czk"] == 5 * 30 * 22 and sl["gross_czk"] == 0


def test_shares_are_matched_across_accounts_by_isin():
    tr = [  # bought at "B" in 2020 (different ticker spelling), sold at "A" in 2026
        R("b", "AAPL.US", "BUY", 10, 100, "USD", utc(2020, 1, 1), isin="US0378331005", account="B"),
        R("s", "AAPL", "SELL", 10, 150, "USD", utc(2026, 3, 1), isin="US0378331005", account="A"),
    ]
    sl = report(tr)["slices"][0]
    assert sl["bought_on"] == "2020-01-01" and sl["status"] == "exempt_time_test"


def test_each_account_reports_its_own_split():
    kw = {"isin": "XX1"}
    tr = [
        R("b1", "X", "BUY", 10, 100, "USD", utc(2025, 1, 1), account="A", **kw),
        R("b2", "X", "BUY", 20, 100, "USD", utc(2025, 1, 2), account="B", **kw),
        R("o1", "X", "SPLIT_OUT", 10, 1, "USD", utc(2025, 6, 1), account="A", **kw),
        R("o2", "X", "SPLIT_OUT", 20, 1, "USD", utc(2025, 6, 1), account="B", **kw),
        R("i1", "X", "SPLIT_IN", 20, 1, "USD", utc(2025, 6, 1), account="A", **kw),  # 1:2
        R("i2", "X", "SPLIT_IN", 40, 1, "USD", utc(2025, 6, 1), account="B", **kw),
        R("s", "X", "SELL", 60, 50, "USD", utc(2025, 9, 1), account="A", **kw),
    ]
    r = report(tr, year=2025, value_limit=0)
    assert sum(s["quantity"] for s in r["slices"]) == 60 and r["warnings"] == []
    assert abs(r["summary"]["gross_profit_czk"]) < 1e-6  # 60 shares at 50 = 30 shares at 100


# ---- through the API ---------------------------------------------------------

def sample(client, db, extra=()):
    acc = make_account(db)
    rows = [
        row("Market buy", "2022-01-10 10:00:00", "AAA", "10", "100", id="B1", conv_fee="20"),
        row("Market buy", "2025-06-01 10:00:00", "AAA", "10", "120", id="B2", conv_fee="30"),
        row("Market sell", "2026-03-01 10:00:00", "AAA", "15", "150", id="S1", conv_fee="15"),
        *extra,
    ]
    upload(client, acc, csv_bytes(rows))
    return acc


def test_report_endpoint(client, db):
    sample(client, db)
    r = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31&value_limit=10000")
    assert r.status_code == 200, r.text
    s = r.json()["summary"]
    assert (s["gross_profit_czk"], s["fees_czk"], s["taxable_profit_czk"]) == (14300, 50, 3280)
    assert [f["kind"] for f in s["fee_breakdown"]] == ["Currency conversion fee"]
    assert client.get("/portfolio/tax/report?date_from=2026-02-01&date_to=2026-01-01").status_code == 422


def test_report_for_a_database_without_trades(client):
    r = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31")
    assert r.status_code == 200
    assert [w["code"] for w in r.json()["warnings"]] == ["no_data"]


def test_unreachable_cnb_gives_503_and_manual_upload_fixes_it(client, db):
    from conftest import fake_cnb_year, fx_override

    from app.api.tax import get_fx_service
    from app.main import app
    from app.services.fx import FxUnavailable

    def down(year):
        raise FxUnavailable("offline")

    sample(client, db)
    app.dependency_overrides[get_fx_service] = fx_override(down)
    url = "/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31"
    assert client.get(url).status_code == 503
    for y in (2022, 2025, 2026):
        up = client.post("/portfolio/tax/fx/upload", files={"file": ("y.txt", fake_cnb_year(y).encode())})
        assert up.json()["years"] == [y]
    assert client.get(url).status_code == 200


def test_old_rows_warning_only_concerns_t212(client, db):
    from app.models.models import BrokerType, Transaction

    xtb = make_account(db, BrokerType.XTB, "xtb")
    db.add(Transaction(broker_account_id=xtb, ticker="Z", side="BUY", quantity=1, price=1, currency="USD",
                       fee=0, executed_at=utc(2026, 1, 1)))
    db.commit()
    r = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31").json()
    assert not any(w["code"] == "legacy_rows" for w in r["warnings"])


def test_lots_and_report_agree_on_the_purchase_date(client, db):
    acc_a = make_account(db, name="a")
    acc_b = make_account(db, name="b")
    upload(client, acc_b, csv_bytes([row("Market buy", "2020-01-01 10:00:00", "AAPL.US", "10", "100", id="B1", isin="US1")]))
    upload(client, acc_a, csv_bytes([
        row("Market buy", "2025-01-01 10:00:00", "AAPL", "10", "120", id="B2", isin="US1"),
        row("Market sell", "2026-03-01 10:00:00", "AAPL", "10", "150", id="S1", isin="US1"),
    ]))
    sl = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31").json()["slices"]
    assert [s["bought_on"] for s in sl] == ["2020-01-01"]  # FIFO across both accounts
    lots = client.get("/portfolio/lots?method=fifo").json()
    assert len(lots) == 1 and lots[0]["bought_at"].startswith("2025-01-01")  # the other lot is what is left


# ---- old rows without ISIN, splits that change the ISIN -----------------------

def test_old_rows_without_isin_pair_with_new_rows(client, db):
    from app.models.tax_models import TradeDetail, TransactionFee

    acc = make_account(db)
    upload(client, acc, csv_bytes([row("Market buy", "2021-03-01 10:00:00", "AAPL", "10", "100", id="B1", isin="US1")]))
    db.query(TransactionFee).delete()
    db.query(TradeDetail).delete()
    db.commit()  # the buy is now a row of the old version: no ISIN
    upload(client, acc, csv_bytes([row("Market sell", "2024-05-01 10:00:00", "AAPL", "4", "150", id="S1", isin="US1")]))

    r = client.get("/portfolio/tax/report?date_from=2024-01-01&date_to=2024-12-31").json()
    assert [s["bought_on"] for s in r["slices"]] == ["2021-03-01"]
    assert not any(w["code"] == "unmatched_sales" for w in r["warnings"])
    lots = client.get("/portfolio/lots?method=fifo").json()
    position = client.get("/portfolio").json()["positions"][0]
    assert sum(lot["quantity"] for lot in lots) == position["quantity"] == 6


def test_reverse_split_that_changes_isin_and_ticker():
    old, new = {"isin": "US_OLD", "account": "A"}, {"isin": "US_NEW", "account": "A"}
    tr = [
        R("b", "XXX", "BUY", 30, 10, "USD", utc(2025, 1, 1), **old),
        R("o", "XXX", "SPLIT_OUT", 30, 6, "USD", utc(2025, 6, 1), **old),
        R("i", "XXXN", "SPLIT_IN", 1, 180, "USD", utc(2025, 6, 1), **new),  # 1:30
        R("s", "XXXN", "SELL", 1, 300, "USD", utc(2025, 9, 1), **new),
    ]
    r = report(tr, year=2025, value_limit=0)
    assert r["warnings"] == [] and len(r["slices"]) == 1
    sl = r["slices"][0]
    assert sl["quantity"] == 1 and sl["cost_czk"] == 30 * 10 * 22 and sl["bought_on"] == "2025-01-01"


def test_two_splits_at_the_same_moment_are_not_mixed_up():
    kw = {"account": "A"}
    tr = [
        R("b1", "AAA", "BUY", 10, 10, "USD", utc(2025, 1, 1), isin="I1", **kw),
        R("b2", "BBB", "BUY", 10, 10, "USD", utc(2025, 1, 1), isin="I2", **kw),
        R("o1", "AAA", "SPLIT_OUT", 10, 1, "USD", utc(2025, 6, 1), isin="I1", **kw),
        R("o2", "BBB", "SPLIT_OUT", 10, 1, "USD", utc(2025, 6, 1), isin="I2", **kw),
        R("i2", "BBB", "SPLIT_IN", 30, 1, "USD", utc(2025, 6, 1), isin="I2", **kw),  # 1:3
        R("i1", "AAA", "SPLIT_IN", 20, 1, "USD", utc(2025, 6, 1), isin="I1", **kw),  # 1:2
        R("s1", "AAA", "SELL", 20, 5, "USD", utc(2025, 9, 1), isin="I1", **kw),
        R("s2", "BBB", "SELL", 30, 10 / 3, "USD", utc(2025, 9, 1), isin="I2", **kw),
    ]
    r = report(tr, year=2025, value_limit=0)
    assert r["warnings"] == []
    assert {s["ticker"]: s["quantity"] for s in r["slices"]} == {"AAA": 20, "BBB": 30}
    assert abs(r["summary"]["gross_profit_czk"]) < 0.01  # both sold at the split-adjusted cost


def test_lots_and_positions_follow_a_split_that_changes_the_ticker():
    from types import SimpleNamespace as T

    from app.services.lots import LotMethod, compute_open_lots
    from app.services.t212_trades import positions_from_trades

    rows = [
        T(id="b", ticker="XXX", side="BUY", quantity=30, price=10, currency="USD",
          executed_at=utc(2025, 1, 1), broker_account_id="A"),
        T(id="o", ticker="XXX", side="SPLIT_OUT", quantity=30, price=6, currency="USD",
          executed_at=utc(2025, 6, 1), broker_account_id="A"),
        T(id="i", ticker="XXXN", side="SPLIT_IN", quantity=1, price=180, currency="USD",
          executed_at=utc(2025, 6, 1), broker_account_id="A"),
    ]
    lots = compute_open_lots(rows, LotMethod.FIFO)
    assert [(lot.quantity, lot.price, lot.bought_at) for lot in lots] == [(1, 300, utc(2025, 1, 1))]
    pos = positions_from_trades(rows)
    assert list(pos) == ["XXXN"] and pos["XXXN"]["quantity"] == 1 and pos["XXXN"]["avg_price"] == 300


def test_split_rows_booked_a_moment_apart_are_still_paired():
    from types import SimpleNamespace as T

    from app.services.lots import LotMethod, compute_open_lots
    from app.services.t212_trades import positions_from_trades

    # the "close" and "open" rows of one 2:1 split, one second apart
    kw = {"isin": "I1", "account": "A"}
    tr = [
        R("b", "AAA", "BUY", 10, 10, "USD", utc(2025, 1, 1), **kw),
        R("o", "AAA", "SPLIT_OUT", 10, 10, "USD", utc(2025, 6, 1, 10, 0, 0), **kw),
        R("i", "AAA", "SPLIT_IN", 20, 5, "USD", utc(2025, 6, 1, 10, 0, 1), **kw),
        R("s", "AAA", "SELL", 20, 5, "USD", utc(2025, 9, 1), **kw),
    ]
    r = report(tr, year=2025, value_limit=0)
    assert r["warnings"] == []
    assert [(s["quantity"], s["bought_on"]) for s in r["slices"]] == [(20, "2025-01-01")]
    assert abs(r["summary"]["gross_profit_czk"]) < 0.01

    rows = [
        T(id=t.id, ticker=t.ticker, side=t.side, quantity=t.quantity, price=t.price,
          currency=t.currency, executed_at=t.executed_at, broker_account_id="A")
        for t in tr[:3]
    ]
    assert [(lot.quantity, lot.price) for lot in compute_open_lots(rows, LotMethod.FIFO)] == [(20, 5)]
    assert positions_from_trades(rows)["AAA"]["quantity"] == 20


# ---- found by the property tests (test_properties.py) --------------------------

def test_split_reaches_shares_whose_lot_was_bought_at_another_account():
    """B's sale takes A's older lot (FIFO across accounts), so A's shares now sit in the
    lot "bought at B". A's split must still rescale it."""
    from types import SimpleNamespace as T

    from app.services.lots import LotMethod, compute_open_lots

    kw = {"isin": "X1"}
    tr = [
        R("a1", "X", "BUY", 1, 100, "CZK", utc(2025, 1, 2), account="A", **kw),
        R("b1", "X", "BUY", 1, 100, "CZK", utc(2025, 1, 3), account="B", **kw),
        R("b2", "X", "SELL", 1, 100, "CZK", utc(2025, 1, 4), account="B", **kw),
        R("so", "X", "SPLIT_OUT", 1, 1, "CZK", utc(2025, 1, 5), account="A", **kw),
        R("si", "X", "SPLIT_IN", 0.5, 1, "CZK", utc(2025, 1, 5), account="A", **kw),  # 2:1 reverse
        R("a2", "X", "SELL", 0.5, 200, "CZK", utc(2025, 1, 6), account="A", **kw),
    ]
    r = report(tr, year=2025)
    assert r["warnings"] == []
    assert [s["quantity"] for s in r["slices"]] == [1, 0.5]
    assert r["slices"][1]["cost_czk"] == 100  # 1 share at 100 became 0.5 at 200
    rows = [T(ticker=t.ticker, side=t.side, quantity=t.quantity, price=t.price, currency=t.currency,
              executed_at=t.executed_at, broker_account_id=t.account_id) for t in tr]
    assert compute_open_lots(rows, LotMethod.FIFO) == []


def test_two_splits_with_the_same_ratio_a_few_days_apart_both_apply():
    tr = [
        R("b", "X", "BUY", 1, 400, "CZK", utc(2025, 1, 2), isin="X1", account="A"),
        R("o1", "X", "SPLIT_OUT", 1, 1, "CZK", utc(2025, 1, 3), isin="X1", account="A"),
        R("i1", "X", "SPLIT_IN", 2, 1, "CZK", utc(2025, 1, 3), isin="X1", account="A"),
        R("o2", "X", "SPLIT_OUT", 2, 1, "CZK", utc(2025, 1, 5), isin="X1", account="A"),
        R("i2", "X", "SPLIT_IN", 4, 1, "CZK", utc(2025, 1, 5), isin="X1", account="A"),
        R("s", "X", "SELL", 4, 100, "CZK", utc(2025, 1, 6), isin="X1", account="A"),
    ]
    r = report(tr, year=2025)
    assert r["warnings"] == [] and r["slices"][0]["quantity"] == 4 and r["slices"][0]["gross_czk"] == 0
