"""XTB import: the cash operations export (CSV / XLSX) -> trades, currencies, upload."""

import io
from datetime import date, datetime

import pytest
from conftest import fake_cnb_year, fx_override, make_account, utc
from t212_csv import csv_bytes, row
from test_upload import upload as upload_t212

from app.api.tax import get_fx_service
from app.main import app
from app.models.models import BrokerType, Position, Transaction
from app.models.tax_models import TradeFx, TransactionFee, UnsupportedRow
from app.services.fx import FxDownloadFailed
from app.services.xtb_import import (
    XTB_TZ,
    XtbTrade,
    parse_number,
    parse_time,
    parse_xtb,
    resolve_currencies,
)

HEADER = "ID;Type;Time;Symbol;Comment;Amount"


def local(*args: int) -> datetime:
    """A naive Prague wall-clock time - what an XLSX cell of xStation's report holds."""
    return datetime(*args, tzinfo=XTB_TZ).replace(tzinfo=None)


def csv_export(*lines: str, header: str = HEADER, encoding: str = "utf-8") -> bytes:
    return "\n".join([header, *lines]).encode(encoding)


# A realistic export of a CZK account: cash rows around the trades
SAMPLE = csv_export(
    "1001;Deposit;02.04.2024 09:00:00;;JP_MORGAN deposit, id=1;50000",
    "1002;Stocks/ETF purchase;02.04.2024 14:48:16;SPYL.DE;OPEN BUY 85 @ 11.7305;-25262.28",
    "1003;Stocks/ETF purchase;12.04.2024 13:01:45;SPYL.DE;OPEN BUY 34/42.5658 @ 11.7480;-10120.11",
    "1004;Stocks/ETF purchase;12.04.2024 13:01:45;SPYL.DE;OPEN BUY 8.5658/42.5658 @ 11.7480;-2549.68",
    "1005;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
    "1006;Stocks/ETF sale;10.06.2024 16:00:00;AAPL.US;CLOSE BUY 1 @ 200.00;4400.00",
    "1007;Dividend;12.07.2024 11:00:27;SPYL.DE;SPYL.DE USD 0.6600/ SHR;30.5",
    "1008;Withholding tax;26.09.2024 11:00:23;AAPL.US;AAPL.US USD WHT 15%;-1.10",
    "1009;Free funds interests;05.04.2024 13:42:58;;Free-funds Interest 2024-03;12.5",
    "1010;Profit/Loss (FX/CFD);22.07.2024 01:35:43;GBPUSD;Profit of position #685669464;13.2",
    "1011;Swap;11.01.2024 16:16:01;GOLD;Swap of position #515856023;-2.1",
    "1012;Withdrawal;18.09.2024 10:03:27;;Withdrawal from 50423728;-1000",
)


def test_trades_are_read_from_the_comments():
    x = parse_xtb(SAMPLE, "export.csv")
    assert x.currency is None  # a CSV does not say
    assert [(t.external_id, t.symbol, t.side, t.quantity, t.price) for t in x.trades] == [
        ("1002", "SPYL.DE", "BUY", 85, 11.7305),
        ("1003", "SPYL.DE", "BUY", 34, 11.748),  # a partly filled order: each fill is a row
        ("1004", "SPYL.DE", "BUY", 8.5658, 11.748),
        ("1005", "AAPL.US", "BUY", 2, 185.0),
        ("1006", "AAPL.US", "SELL", 1, 200.0),  # CLOSE BUY = selling a long position
    ]
    assert x.trades[0].amount == 25262.28  # positive, in the account currency
    assert x.unsupported == []
    assert x.skipped == 7  # deposit, dividend, WHT, interest, CFD result, swap, withdrawal


def test_times_are_prague_local_time_stored_as_utc():
    assert parse_time("12.04.2024 13:01:45") == utc(2024, 4, 12, 11, 1, 45)  # CEST, UTC+2
    assert parse_time("15.01.2024 15:30:00") == utc(2024, 1, 15, 14, 30)  # CET, UTC+1
    assert parse_time(local(2024, 1, 15, 15, 30)) == utc(2024, 1, 15, 14, 30)  # an XLSX cell
    assert parse_time("2024-01-15 15:30:00") == utc(2024, 1, 15, 14, 30)


@pytest.mark.parametrize("raw, value", [
    ("-399.43", -399.43), ("1 234,50", 1234.5), ("1,234.50", 1234.5), ("1.234,50", 1234.5),
    ("-0.", -0.0), (12, 12.0), (" 1 000", 1000.0),
])
def test_numbers_in_any_notation(raw, value):
    assert parse_number(raw) == value


def test_czech_export_with_decimal_commas_in_windows_encoding():
    content = csv_export(
        "2001;Nákup akcií/ETF;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185,00;-8 214,00",
        "2002;Prodej akcií/ETF;10.06.2024 16:00:00;AAPL.US;CLOSE BUY 1 @ 200,00;4 400,00",
        "2003;Dividenda;12.07.2024 11:00:27;AAPL.US;AAPL.US USD 0.2400/ SHR;10,50",
        header="ID;Typ;Čas;Symbol;Komentář;Částka",
        encoding="cp1250",
    )
    x = parse_xtb(content, "historie.csv")
    assert [(t.side, t.quantity, t.price, t.amount) for t in x.trades] == [
        ("BUY", 2, 185.0, 8214.0), ("SELL", 1, 200.0, 4400.0),
    ]
    assert x.skipped == 1


def test_unknown_header_language_falls_back_to_the_documented_column_order():
    content = csv_export(
        "3001;Kauf;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
        header="Nummer;Vorgang;Zeitpunkt;Wertpapier;Notiz;Wert",
    )
    assert [t.external_id for t in parse_xtb(content).trades] == ["3001"]
    # and without any header line at all
    assert len(parse_xtb(b"3001;Kauf;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00").trades) == 1


def test_split_transfer_and_short_positions_are_reported_not_guessed():
    content = csv_export(
        "4001;Stock split;10.06.2024 07:00:00;NVDA.US;NVDA.US 1:10 split;0",
        "4002;Transfer;11.06.2024 07:00:00;VWCE.DE;Transfer of 10 shares from account 123;0",
        "4003;Stocks/ETF purchase;12.06.2024 15:00:00;TSLA.US;OPEN SELL 1 @ 180.00;180",
    )
    x = parse_xtb(content)
    assert x.trades == []
    assert [(u.ticker, u.external_id) for u in x.unsupported] == [
        ("NVDA.US", "4001"), ("VWCE.DE", "4002"), ("TSLA.US", "4003"),
    ]


def test_a_fee_booked_with_a_trade_is_attached_to_it():
    content = csv_export(
        "5001;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
        "5002;Commission;15.01.2024 15:30:00;AAPL.US;Commission 0.2%;-16.43",
        "5003;SEC fee;20.01.2024 15:30:00;MSFT.US;SEC fee;-0.5",  # no trade at that time
    )
    x = parse_xtb(content)
    assert x.trades[0].fees == [("Commission", 16.43)]
    assert x.unsupported == [] and x.skipped == 1


def test_comment_variants():
    content = csv_export(
        "6101;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00 (fractional);-8214.00",
        "6102;Stocks/ETF purchase;15.01.2024 15:31:00;AAPL.US;open buy 0.5/1 @ 185;-2053.50",
        "6103;Dividend tax;20.03.2024 11:00:00;AAPL.US;Podatek od dywidendy;-1.10",  # not a trade fee
        "6104;Stocks/ETF sale;2024-06-10 16:00:00.250;AAPL.US;CLOSE BUY 1 @ 200;4400",
    )
    x = parse_xtb(content)
    assert [(t.side, t.quantity, t.price) for t in x.trades] == [("BUY", 2, 185.0), ("BUY", 0.5, 185.0), ("SELL", 1, 200.0)]
    assert all(t.fees == [] for t in x.trades) and x.skipped == 1


def test_bad_rows_and_files_are_errors():
    with pytest.raises(ValueError, match="row 2"):
        parse_xtb(csv_export("6001;Stocks/ETF purchase;yesterday;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00"))
    with pytest.raises(ValueError, match="XTB"):
        parse_xtb(b"Action,Time,Ticker\nMarket buy,2024-01-01,AAPL\n", "t212.csv")
    with pytest.raises(ValueError, match="XLSX"):
        parse_xtb(b"PK\x03\x04 not really a zip", "broken.xlsx")


# --- XLSX ----------------------------------------------------------------------------------

def xlsx_export(currency: str | None = "CZK", rows=None, sheet="CASH OPERATION HISTORY") -> bytes:
    """Shaped like xStation's report: an account block, the table, a total row, other sheets."""
    from openpyxl import Workbook

    wb = Workbook()
    closed = wb.active
    closed.title = "CLOSED POSITION HISTORY"
    closed.append(["Position", "Symbol", "Type", "Volume", "Open time", "Open price"])
    closed.append([111, "AAPL.US", "BUY", 1, "15.01.2024 15:30:00", 185])
    ws = wb.create_sheet(sheet)
    ws.append(["Name and surname", "Jan Novák"])
    ws.append(["Account", "51234567"])
    if currency:
        ws.append(["Currency", currency])
    ws.append([])
    ws.append(["ID", "Type", "Time", "Comment", "Symbol", "Amount"])  # another column order
    for r in rows or [
        (7001, "Stocks/ETF purchase", local(2024, 1, 15, 15, 30), "OPEN BUY 2 @ 185.00", "AAPL.US", -8214.0),
        (7002, "Stocks/ETF sale", "10.06.2024 16:00:00", "CLOSE BUY 1 @ 200.00", "AAPL.US", 4400.0),
        (7003, "Deposit", local(2024, 1, 2, 9, 0), "deposit", None, 50000),
    ]:
        ws.append(list(r))
    ws.append(["Total", None, None, None, None, 46186.0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_report_with_account_block_and_other_sheets():
    x = parse_xtb(xlsx_export(), "account_51234567_en_xlsx_2024-01-01_2024-12-31.xlsx")
    assert x.currency == "CZK"
    assert [(t.external_id, t.side, t.executed_at) for t in x.trades] == [
        ("7001", "BUY", utc(2024, 1, 15, 14, 30)), ("7002", "SELL", utc(2024, 6, 10, 14, 0)),
    ]
    assert x.skipped == 1  # the deposit; the "Total" row is not an operation


def test_xlsx_without_a_currency_line():
    assert parse_xtb(xlsx_export(currency=None), "x.xlsx").currency is None


# --- currencies ----------------------------------------------------------------------------

class FakeFx:
    """CNB rates: CZK per unit, the same every day."""

    def __init__(self, rates, fail=False):
        self.rates, self.fail, self.calls = rates, fail, 0

    def rate(self, ccy, d):
        self.calls += 1
        if self.fail:
            raise FxDownloadFailed("offline")
        return self.rates[ccy]


CNB = {"CZK": 1.0, "USD": 22.0, "EUR": 25.0, "GBP": 29.0, "GBX": 0.29}


TRADE_DAY = utc(2024, 3, 1, 10)


def T(symbol, qty, price, amount, when=TRADE_DAY):
    return XtbTrade("1", symbol, "BUY", qty, price, when, amount)


def test_currency_from_the_exchange_suffix():
    resolved, unresolved = resolve_currencies([T("AAPL.US", 1, 100, 2211), T("SPYL.DE", 10, 12, 3015)], "CZK")
    assert resolved == {"AAPL.US": "USD", "SPYL.DE": "EUR"} and unresolved == []


def test_london_listing_is_resolved_with_the_conversion_ratio():
    trades = [
        T("CSPX.UK", 0.5, 550.0, 0.5 * 550 * 22 * 1.005),  # a USD ETF, 0.5 % FX fee
        T("VOD.UK", 100, 70.0, 100 * 70 * 0.29 * 1.005),  # a share priced in pence
        T("ISF.UK", 10, 8.0, 10 * 8 * 29),  # in pounds
    ]
    resolved, unresolved = resolve_currencies(trades, "CZK", FakeFx(CNB))
    assert resolved == {"CSPX.UK": "USD", "ISF.UK": "GBP", "VOD.UK": "GBX"} and unresolved == []


def test_account_currency_needs_no_rates_and_ambiguity_without_rates_is_not_guessed():
    trades = [T("CSPX.UK", 1, 550.0, 552.0), T("VOD.UK", 100, 70.0, 2030.0)]
    resolved, unresolved = resolve_currencies(trades, "USD", fx=None)
    assert resolved == {"CSPX.UK": "USD"}  # Amount ~ quantity x price: the account currency
    assert unresolved == ["VOD.UK"]  # pence or pounds? not without CNB rates


def test_unreachable_cnb_is_asked_once():
    fx = FakeFx(CNB, fail=True)
    trades = [T(f"S{i}.UK", 1, 10, 290) for i in range(5)]
    resolve_currencies(trades, "CZK", fx)
    assert fx.calls == 1


# --- upload --------------------------------------------------------------------------------

def upload(client, acc, *files, currency="CZK", status=200):
    parts = [("file", (name, content, "application/octet-stream")) for name, content in files]
    url = f"/portfolio/upload/xtb?broker_account_id={acc}" + (f"&currency={currency}" if currency else "")
    r = client.post(url, files=parts)
    assert r.status_code == status, r.text
    return r.json()


def xtb_account(client) -> str:
    r = client.post("/portfolio/accounts", json={"broker": "XTB", "display_name": "XTB CZK"})
    assert r.status_code == 201, r.text
    assert r.json()["broker"] == "XTB"
    return r.json()["id"]


def test_upload_stores_trades_positions_and_the_broker_conversion(client, db):
    acc = xtb_account(client)
    r = upload(client, acc, ("export.csv", SAMPLE))
    assert (r["imported_transactions"], r["duplicates_skipped"], r["currency"]) == (5, 0, "CZK")
    assert r["positions"] == 2

    db.expire_all()
    pos = {p.ticker: p for p in db.query(Position).filter(Position.broker_account_id == acc)}
    assert pos["SPYL.DE"].quantity == pytest.approx(127.5658) and pos["SPYL.DE"].currency == "EUR"
    assert pos["AAPL.US"].quantity == 1 and pos["AAPL.US"].currency == "USD"

    sale = db.query(Transaction).filter(Transaction.side == "SELL").one()
    fx = db.get(TradeFx, sale.id)
    assert fx.settlement_currency == "CZK" and fx.czk_per_unit == pytest.approx(22.0)  # 4400 CZK / 200 USD


def test_overlapping_exports_add_nothing_twice(client, db):
    acc = xtb_account(client)
    upload(client, acc, ("a.csv", SAMPLE))
    r = upload(client, acc, ("a.csv", SAMPLE), ("b.csv", SAMPLE))
    assert (r["imported_transactions"], r["duplicates_skipped"]) == (0, 10)
    assert db.query(Transaction).count() == 5


def test_the_account_currency_must_be_known_and_consistent(client, db):
    acc = xtb_account(client)
    assert "Which currency" in upload(client, acc, ("a.csv", SAMPLE), currency=None, status=422)["detail"]
    # the XLSX says it: that wins over the (remembered, maybe stale) choice in the form
    assert upload(client, acc, ("r.xlsx", xlsx_export("CZK")), currency="EUR")["currency"] == "CZK"
    # a later file of another currency account is refused
    assert "already has trades" in upload(client, acc, ("u.csv", SAMPLE), currency="USD", status=422)["detail"]
    assert "already has trades" in upload(client, acc, ("e.xlsx", xlsx_export("EUR")), status=422)["detail"]
    mixed = upload(client, acc, ("1.xlsx", xlsx_export("CZK")), ("2.xlsx", xlsx_export("EUR")), currency=None, status=422)
    assert "different currencies" in mixed["detail"]


def test_a_symbol_of_unknown_currency_is_not_imported_but_reported(client, db):
    def offline(year):
        raise FxDownloadFailed("offline")

    app.dependency_overrides[get_fx_service] = fx_override(offline)
    acc = xtb_account(client)
    content = csv_export(
        "8001;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
        "8002;Stocks/ETF purchase;15.01.2024 15:30:00;VOD.UK;OPEN BUY 100 @ 70.00;-2030.00",
    )
    r = upload(client, acc, ("x.csv", content))
    assert r["imported_transactions"] == 1 and r["unresolved_symbols"] == ["VOD.UK"]
    assert r["files"][0]["unsupported"][0]["ticker"] == "VOD.UK"
    db.expire_all()
    assert [u.ticker for u in db.query(UnsupportedRow)] == ["VOD.UK"]  # the tax report warns about it
    upload(client, acc, ("x.csv", content))
    db.expire_all()
    assert db.query(UnsupportedRow).count() == 1  # reported once, not once per upload

    # later, with CNB rates: the trade gets in and the warning goes away
    app.dependency_overrides[get_fx_service] = fx_override(fake_cnb_year)
    gbx_rate = 29.0 / 100  # fake CNB: GBP 29 CZK
    priced = content.replace(b"-2030.00", f"-{100 * 70 * gbx_rate:.2f}".encode())
    r = upload(client, acc, ("x.csv", priced))
    assert r["imported_transactions"] == 1 and r["unresolved_symbols"] == []
    db.expire_all()
    assert db.query(UnsupportedRow).count() == 0
    assert db.query(Transaction).filter(Transaction.ticker == "VOD.UK").one().currency == "GBX"


def test_fees_are_kept_per_trade(client, db):
    acc = xtb_account(client)
    content = csv_export(
        "5001;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
        "5002;Commission;15.01.2024 15:30:00;AAPL.US;Commission 0.2%;-16.43",
    )
    upload(client, acc, ("x.csv", content))
    fee = db.query(TransactionFee).one()
    assert (fee.kind, fee.amount, fee.currency) == ("Commission", 16.43, "CZK")


def test_t212_account_is_refused_and_bad_files_import_nothing(client, db):
    t212 = make_account(db, BrokerType.T212)
    assert upload(client, t212, ("x.csv", SAMPLE), status=400)["detail"].endswith("XTB account")
    acc = xtb_account(client)
    upload(client, acc, ("ok.csv", SAMPLE), ("bad.csv", b"nothing useful here"), status=422)
    assert db.query(Transaction).count() == 0


def test_new_account_needs_a_known_broker_and_a_name(client):
    assert client.post("/portfolio/accounts", json={"broker": "IBKR", "display_name": "x"}).status_code == 422
    assert client.post("/portfolio/accounts", json={"broker": "XTB", "display_name": ""}).status_code == 422
    assert client.post("/portfolio/accounts", json={"broker": "XTB", "display_name": "   "}).status_code == 422
    assert client.post("/portfolio/accounts", json={"broker": "T212", "display_name": "T212 – syn"}).status_code == 201
    names = [a["display_name"] for a in client.get("/portfolio/accounts").json()]
    assert "T212 – syn" in names


# --- XTB and T212 together ------------------------------------------------------------------

def test_the_same_share_at_xtb_and_t212_is_one_security(client, db):
    """AAPL.US at XTB gets the ISIN of AAPL at T212 (same currency): lots are matched
    across both brokers (FIFO over the whole holding), like two T212 accounts."""
    t212 = make_account(db, BrokerType.T212)
    upload_t212(client, t212, csv_bytes([
        row("Market buy", "2024-03-01 10:00:00", "AAPL", "3", "170", id="T1", isin="US0378331005"),
        row("Market buy", "2024-03-01 10:00:00", "SAP", "1", "190", id="T2", isin="US8030542042"),  # the ADR
    ]))
    acc = xtb_account(client)
    upload(client, acc, ("x.csv", csv_export(
        "9001;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",
        "9002;Stocks/ETF sale;10.06.2024 16:00:00;AAPL.US;CLOSE BUY 3 @ 200.00;13200.00",
        "9003;Stocks/ETF purchase;15.01.2024 15:30:00;SAP.DE;OPEN BUY 1 @ 170.00;-4250.00",
    )))
    lots = client.get("/portfolio/lots?method=fifo").json()
    aapl = [(l["broker"], l["quantity"]) for l in lots if l["ticker"].startswith("AAPL")]
    # FIFO over both brokers: the sale of 3 took the 2 XTB shares (Jan) and 1 of T212's (Mar)
    assert aapl == [("T212", 2)]
    # SAP.DE (EUR, Frankfurt) is not the SAP ADR (USD) T212 holds
    assert sorted((l["ticker"], l["quantity"]) for l in lots if l["ticker"].startswith("SAP")) == [
        ("SAP", 1), ("SAP.DE", 1),
    ]


def test_tax_report_with_the_broker_rate_uses_what_xtb_charged(client, db):
    app.dependency_overrides[get_fx_service] = fx_override(fake_cnb_year, today=date(2026, 12, 13))
    acc = xtb_account(client)
    upload(client, acc, ("x.csv", csv_export(
        "9101;Stocks/ETF purchase;15.01.2024 15:30:00;AAPL.US;OPEN BUY 2 @ 185.00;-8214.00",  # 22.2 CZK/USD
        "9102;Stocks/ETF sale;10.06.2025 16:00:00;AAPL.US;CLOSE BUY 2 @ 200.00;8800.00",  # 22.0 CZK/USD
    )))
    r = client.get("/portfolio/tax/report?date_from=2025-01-01&date_to=2025-12-31&fx_method=broker&value_limit=0")
    assert r.status_code == 200, r.text
    s = r.json()["slices"][0]
    assert s["cost_czk"] == pytest.approx(8214.0) and s["proceeds_czk"] == pytest.approx(8800.0)
