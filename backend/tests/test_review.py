"""Regression tests for the bugs found in the review of all open pull requests together."""

import io
import sqlite3
import threading
from datetime import date

import pytest
from conftest import (
    FAKE_RATES,
    IS_POSTGRES,
    fake_cnb_year,
    fx_override,
    make_account,
    utc,
)
from t212_csv import csv_bytes, row
from test_upload import sample_rows
from test_upload import upload as upload_t212
from test_xtb import CNB, FakeFx, T, csv_export, xtb_account
from test_xtb import upload as upload_xtb

from app.api import portfolio
from app.api.tax import get_fx_service
from app.core.database import SessionLocal
from app.main import app
from app.models.models import BrokerAccount, BrokerType, Position, Transaction
from app.models.tax_models import FxYearLoaded
from app.services.fx import FxDownloadFailed, FxService, FxUnavailable
from app.services.t212_trades import ParsedTrade, positions_from_trades
from app.services.tax_report import first_exempt_day, time_test_met
from app.services.xtb_import import parse_xtb, resolve_currencies

# --- accounts --------------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["nope", "123", "zzzzzzzz-0000-0000-0000-000000000000"])
def test_an_id_that_is_not_a_uuid_is_404_everywhere(client, bad_id):
    """On Postgres the comparison with a UUID column used to fail with a 500."""
    file = [("file", ("a.csv", b"x", "text/csv"))]
    assert client.patch(f"/portfolio/accounts/{bad_id}", json={"display_name": "x"}).status_code == 404
    assert client.delete(f"/portfolio/accounts/{bad_id}").status_code == 404
    assert client.delete(f"/portfolio/accounts/{bad_id}/transactions").status_code == 404
    for broker in ("t212", "xtb"):
        url = f"/portfolio/upload/{broker}?broker_account_id={bad_id}&currency=CZK"
        assert client.post(url, files=file).status_code == 404


@pytest.mark.parametrize("path", ["", "/transactions"])
def test_clearing_an_account_is_committed_before_the_next_import_may_start(client, db, monkeypatch, path):
    """The lock used to be released before the commit: an import starting in between still saw
    the old trades, skipped its own as duplicates, and then the old ones disappeared."""
    acc = make_account(db)
    upload_t212(client, acc, csv_bytes(sample_rows()))
    held_at_commit = []
    session_class = SessionLocal.class_
    original = session_class.commit

    def commit(self):
        held_at_commit.append(portfolio._import_lock.locked())
        return original(self)

    monkeypatch.setattr(session_class, "commit", commit)
    assert client.delete(f"/portfolio/accounts/{acc}{path}").status_code == 200
    assert held_at_commit == [True]


@pytest.mark.skipif(IS_POSTGRES, reason="SQLite only")
def test_backup_works_from_a_folder_with_special_characters(client, db, tmp_path, monkeypatch):
    from app.core.database import make_engine

    source = tmp_path / "100% můj#disk?" / "portfolio.db"
    engine = make_engine(f"sqlite:///{source}".replace("%", "%25").replace("?", "%3F"))
    monkeypatch.setattr(portfolio, "engine", engine)
    source.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(engine.url.database)
    c.execute("CREATE TABLE t (x)")
    c.execute("INSERT INTO t VALUES (42)")
    c.commit()
    c.close()
    r = client.get("/portfolio/backup")
    assert r.status_code == 200
    copy = tmp_path / "copy.db"
    copy.write_bytes(r.content)
    assert sqlite3.connect(copy).execute("SELECT x FROM t").fetchone() == (42,)
    engine.dispose()


def test_an_account_deleted_in_the_ui_is_not_seeded_again(db):
    """start.sh runs the seed on every start."""
    from app.dev_seed import T212_ACCOUNT_ID, seed

    seed()
    db.query(BrokerAccount).filter(BrokerAccount.id == T212_ACCOUNT_ID).delete()
    db.commit()
    seed()
    db.expire_all()
    assert db.query(BrokerAccount).count() == 0


# --- positions -------------------------------------------------------------------------------


def _t(side, qty, price, when):
    return ParsedTrade("", "AAA", "", side, qty, price, "USD", when)


def test_a_sale_without_its_purchase_does_not_spoil_the_later_position():
    """The oldest export is missing: 5 shares are sold that the app has never seen bought.
    The position went to -5, so the next purchase of 10 @ 50 showed up as 5 shares @ 0."""
    pos = positions_from_trades([
        _t("BUY", 1, 100, utc(2025, 1, 1)),
        _t("SELL", 6, 100, utc(2025, 2, 1)),
        _t("BUY", 10, 50, utc(2025, 3, 1)),
    ])
    assert pos["AAA"]["quantity"] == pytest.approx(10)
    assert pos["AAA"]["avg_price"] == pytest.approx(50)


def test_positions_and_open_lots_agree_with_an_incomplete_history(client, db):
    acc = make_account(db)
    upload_t212(client, acc, csv_bytes([
        row("Market sell", "2026-01-05 10:00:00", "AAA", "5", "100", id="S1"),
        row("Market buy", "2026-02-05 10:00:00", "AAA", "10", "50", id="B1"),
    ]))
    position = client.get("/portfolio").json()["positions"][0]
    lots = client.get("/portfolio/lots").json()
    assert sum(lot["quantity"] for lot in lots) == position["quantity"] == 10
    assert position["avg_buy_price"] == 50


# --- the holding-period table and the tax report use one time test -----------------------------


@pytest.mark.parametrize("bought", [date(2023, 12, 23), date(2024, 3, 1), date(2024, 2, 29), date(2021, 6, 1)])
@pytest.mark.parametrize("years", [0, 1, 2.5, 3])
def test_first_exempt_day_is_the_first_day_the_time_test_is_met(bought, years):
    from datetime import timedelta

    day = first_exempt_day(bought, years)
    assert time_test_met(bought, day, years)
    assert not time_test_met(bought, day - timedelta(days=1), years)


def test_lots_say_when_they_become_tax_free(client, db):
    """3 years from 23 Dec 2023 contain 29 Feb 2024 = 1096 days: the UI's own arithmetic called
    the shares tax-free on the anniversary itself, the tax report only from the day after."""
    acc = make_account(db)
    upload_t212(client, acc, csv_bytes([
        # 23:30 UTC on the 22nd is already the 23rd in Prague
        row("Market buy", "2023-12-22 23:30:00", "AAA", "1", "100", id="B1"),
    ]))
    lot = client.get("/portfolio/lots").json()[0]
    assert lot["bought_on"] == "2023-12-23"
    assert lot["tax_free_from"] == "2026-12-24"
    assert client.get("/portfolio/lots?time_test_years=1").json()[0]["tax_free_from"] == "2024-12-24"
    assert client.get("/portfolio/lots?time_test_years=-1").status_code == 422


def test_days_left_reach_zero_on_the_first_tax_free_day(client, db, monkeypatch):
    acc = make_account(db)
    upload_t212(client, acc, csv_bytes([row("Market buy", "2023-12-23 10:00:00", "AAA", "1", "100", id="B1")]))
    for today, held, left in ((date(2026, 12, 23), 1096, 1), (date(2026, 12, 24), 1097, 0), (date(2027, 5, 1), 1225, 0)):
        monkeypatch.setattr(portfolio, "today_in_prague", lambda day=today: day)
        lot = client.get("/portfolio/lots").json()[0]
        assert (lot["held_days"], lot["days_left"]) == (held, left)


# --- CNB rates ---------------------------------------------------------------------------------


def _offline(year):
    raise FxDownloadFailed("offline")


def _loaded_yesterday(db, last_rate: date):
    """2026 is stored up to `last_rate`, and old enough to be refreshed."""
    text = "\n".join(
        line for line in fake_cnb_year(2026).splitlines()
        if line.startswith("Date") or tuple(reversed(line[:10].split("."))) <= tuple(last_rate.isoformat().split("-"))
    )
    FxService(db, fetch=lambda y: text, today=last_rate).rate("USD", last_rate)
    db.get(FxYearLoaded, "2026").loaded_at = utc(2026, 1, 1)
    db.commit()


def test_an_unreachable_cnb_does_not_hide_the_rates_that_are_stored(db):
    _loaded_yesterday(db, date(2026, 12, 22))
    fx = FxService(db, fetch=_offline, today=date(2026, 12, 23))
    assert fx.rate("USD", date(2026, 12, 23)) == FAKE_RATES["USD"]
    # ... but only while they are fresh enough to be right
    with pytest.raises(FxUnavailable):
        FxService(db, fetch=_offline, today=date(2026, 12, 31)).rate("USD", date(2026, 12, 31))


def test_an_unreachable_cnb_is_tried_once_per_request(db):
    _loaded_yesterday(db, date(2026, 12, 22))
    calls = []

    def fetch(year):
        calls.append(year)
        raise FxDownloadFailed("offline")

    fx = FxService(db, fetch=fetch, today=date(2026, 12, 23))
    for code in ("USD", "EUR", "GBP"):
        fx.rate(code, date(2026, 12, 23))
    assert calls == [2026]


def test_a_failed_download_in_early_january_uses_the_last_rate_of_december(client):
    """The CNB fails for the new year in the days before its first rate: December's is right."""
    calls = []

    def fetch(year):
        calls.append(year)
        if year == 2027:
            raise FxDownloadFailed("unexpected content")
        return fake_cnb_year(year)

    app.dependency_overrides[get_fx_service] = fx_override(fetch, today=date(2027, 1, 2))
    r = client.get("/portfolio/fx/czk?currencies=USD,EUR")
    assert r.status_code == 200, r.text
    assert r.json()["rates"] == {"EUR": FAKE_RATES["EUR"], "USD": FAKE_RATES["USD"]}
    assert r.json()["date"] == "2026-12-31"  # the day the rates are really from
    assert calls == [2027, 2026]


# --- XTB: the export xStation makes in 2026 -------------------------------------------------------

NEW_HEADER = ["Type", "Instrument", "Ticker", "Category", "Time", "Amount", "ID", "Comment", "Product", "Position ID"]


def new_xtb_export(rows, currency=None) -> bytes:
    """Three sheets; the time range (and the times) in UTC; the account currency only in the summary
    of the Open Positions sheet (if there is one) and in the file name."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Closed Positions"
    ws.append(["Account number", "99990001"])
    ws = wb.create_sheet("Cash Operations")
    ws.append(["Account number", "99990001"])
    ws.append(["Cash Operations"])
    ws.append(["Date from (UTC)", utc(2026, 1, 1)])
    ws.append(["Date to (UTC)", utc(2026, 11, 20, 12)])
    ws.append(NEW_HEADER)
    for r in rows:
        ws.append(r)
    ws.append(["Total", None, None, None, None, 1234.5])
    ws = wb.create_sheet("Open Positions")
    ws.append(["Account number", "99990001"])
    if currency:
        ws.append(["Product", "Metric", "Amount", "Currency"])
        ws.append(["My Trades", "Open position value", 100, currency])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


NEW_ROWS = [
    ["Free funds interest", None, None, None, utc(2026, 3, 1, 0, 5), 1.89, "90000012", "Free-funds Interest 2026-02", "My Trades", None],
    ["Dividend", "Apple Inc", "AAPL.US", "STOCK", utc(2026, 2, 20, 12), 3.66, "90000009", "AAPL.US USD 0.2400/ SHR", "My Trades", "7"],
    ["Stock sell", "Apple Inc", "AAPL.US", "STOCK", utc(2026, 2, 10, 15), 4400.0, "90000006", "CLOSE BUY 1 @ 200.00", "My Trades", "7"],
    ["Stock purchase", "Vodafone Group", "VOD.UK", "STOCK", utc(2026, 1, 15, 23, 30), -2030.0, "90000005", "OPEN BUY VOD.UK 100 @ 70.00", "My Trades", "8"],
    ["Stock purchase", "Apple Inc", "AAPL.US", "STOCK", utc(2026, 1, 15, 15, 30), -8140.0, "90000004", "OPEN BUY 2/5 @ 185.00", "My Trades", "7"],
    ["Subaccount transfer", None, None, None, utc(2026, 1, 3, 8), -100.0, "90000002", "transfer", "My Trades", None],
    ["Deposit", None, None, None, utc(2026, 1, 2, 8), 50000.0, "90000001", "PAYU deposit", "My Trades", None],
]


def test_new_xtb_export_uses_the_ticker_not_the_company_name():
    x = parse_xtb(new_xtb_export(NEW_ROWS), "CZK_99990001_2026-01-01_2026-11-20.xlsx")
    assert [(t.symbol, t.side, t.quantity, t.price) for t in x.trades] == [
        ("AAPL.US", "SELL", 1, 200.0), ("VOD.UK", "BUY", 100, 70.0), ("AAPL.US", "BUY", 2, 185.0),
    ]
    assert x.unsupported == [] and x.skipped == 4


def test_new_xtb_export_has_its_times_in_utc():
    x = parse_xtb(new_xtb_export(NEW_ROWS), "CZK_99990001_2026-01-01_2026-11-20.xlsx")
    vod = next(t for t in x.trades if t.symbol == "VOD.UK")
    assert vod.executed_at == utc(2026, 1, 15, 23, 30)  # already 16 January in Prague: another tax day


def test_new_xtb_export_says_its_currency_in_the_file_name_or_the_summary():
    assert parse_xtb(new_xtb_export(NEW_ROWS), "CZK_99990001_2026-01-01_2026-11-20.xlsx").currency == "CZK"
    assert parse_xtb(new_xtb_export(NEW_ROWS, "EUR"), "report.xlsx").currency == "EUR"
    assert parse_xtb(new_xtb_export(NEW_ROWS), "report.xlsx").currency is None
    assert parse_xtb(new_xtb_export(NEW_ROWS), "XTB_2026.xlsx").currency is None  # not a currency


def test_new_xtb_export_joins_the_t212_holding_of_the_same_share(client, db):
    t212 = make_account(db, BrokerType.T212)
    upload_t212(client, t212, csv_bytes([
        row("Market buy", "2026-03-01 10:00:00", "AAPL", "3", "170", id="T1", isin="US0378331005"),
    ]))
    acc = xtb_account(client)
    r = upload_xtb(client, acc, ("CZK_99990001_2026-01-01_2026-11-20.xlsx", new_xtb_export(NEW_ROWS)), currency=None)
    assert (r["imported_transactions"], r["currency"], r["unresolved_symbols"]) == (3, "CZK", [])
    db.expire_all()
    held = {p.ticker: (p.quantity, p.currency) for p in db.query(Position).filter(Position.broker_account_id == acc)}
    assert held == {"AAPL.US": (1, "USD"), "VOD.UK": (100, "GBX")}


# --- XTB: currencies ----------------------------------------------------------------------------


def test_a_dollar_etf_in_a_euro_account_is_not_taken_for_euros_when_the_cnb_is_down():
    """EUR/USD around 1.04: without rates only "it is in the account currency" was considered, and
    4 % off was within the tolerance - the purchase was stored in euros."""
    trades = [T("VWRA.UK", 10, 140.0, 10 * 140 / 1.04 * 1.005)]
    assert resolve_currencies(trades, "EUR", fx=None) == ({}, ["VWRA.UK"])
    rates = FakeFx({**CNB, "USD": 24.04, "EUR": 25.0})
    assert resolve_currencies(trades, "EUR", rates) == ({"VWRA.UK": "USD"}, [])


def test_a_symbol_already_in_the_account_keeps_its_currency_without_rates(client, db):
    acc = xtb_account(client)
    first = csv_export("1;Stocks/ETF purchase;15.01.2024 15:30:00;VOD.UK;OPEN BUY 100 @ 70.00;-2030.00")
    upload_xtb(client, acc, ("a.csv", first))
    app.dependency_overrides[get_fx_service] = fx_override(_offline)
    second = csv_export("2;Stocks/ETF purchase;16.01.2024 15:30:00;VOD.UK;OPEN BUY 10 @ 70.00;-203.00")
    r = upload_xtb(client, acc, ("b.csv", second))
    assert r["imported_transactions"] == 1 and r["unresolved_symbols"] == []
    db.expire_all()
    assert {t.currency for t in db.query(Transaction)} == {"GBX"}


def test_the_wrong_account_currency_is_refused(client, db):
    """A CSV does not say its currency and the form starts with CZK. For a euro account that meant
    "1 USD = 0.88 CZK" as the broker's rate, and the right file was refused afterwards."""
    acc = xtb_account(client)
    euro = csv_export(
        "1;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-327.23",
        "2;Stocks/ETF purchase;15.01.2024 15:31:00;SPYL.DE;OPEN BUY 10 @ 11.00;-110.00",
    )
    detail = upload_xtb(client, acc, ("x.csv", euro), currency="CZK", status=422)["detail"]
    assert "CZK" in detail and "EUR" in detail
    assert db.query(Transaction).count() == 0
    assert upload_xtb(client, acc, ("x.csv", euro), currency="EUR")["imported_transactions"] == 2


def test_uploads_still_work_from_several_threads(client, db):
    acc = make_account(db)
    upload_t212(client, acc, csv_bytes(sample_rows()))
    errors = []

    def work(i):
        try:
            if i % 2:
                assert client.delete(f"/portfolio/accounts/{acc}/transactions").status_code == 200
            else:
                upload_t212(client, acc, csv_bytes(sample_rows()))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    db.expire_all()
    assert db.query(Transaction).count() in (0, 3)  # all of an import or nothing, never a part
