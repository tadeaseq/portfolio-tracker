"""
One realistic history, end to end: CSV upload -> database -> API.

Two T212 accounts, five securities in USD / EUR / GBX (pence), exchange rates
that differ every trade day, fees in CZK / EUR / GBP, a reverse split whose two
rows are booked seconds apart, lots sold off over several years, a loss, a
sale exempt by the time test, and one year above the 100 000 CZK limit.

Every expected number below is worked out by hand (formula in the comment),
independently of the code under test.
"""

from datetime import date

import pytest
from conftest import fx_override, make_account
from t212_csv import csv_bytes, row
from test_upload import upload

from app.api.tax import get_fx_service
from app.main import app

# CNB rates (CZK for 1 unit) on the trade days - deliberately all different
RATES = {
    "USD": {
        date(2022, 3, 1): 23.0, date(2023, 6, 1): 22.0, date(2024, 2, 1): 23.2,
        date(2024, 4, 2): 23.5, date(2025, 5, 5): 21.0, date(2026, 1, 5): 22.0,
        date(2026, 3, 2): 21.5, date(2026, 6, 1): 21.0,
    },
    "EUR": {date(2024, 1, 10): 25.0, date(2024, 9, 2): 25.2},
    "GBP": {date(2023, 2, 1): 27.0, date(2025, 8, 1): 29.0, date(2026, 3, 2): 28.0},
}


def scenario_cnb_year(year: int) -> str:
    codes = list(RATES)
    days = sorted({d for series in RATES.values() for d in series if d.year == year})
    lines = ["Date|" + "|".join(f"1 {c}" for c in codes)]
    for d in days:
        cells = [str(RATES[c].get(d, "")) for c in codes]
        lines.append(d.strftime("%d.%m.%Y") + "|" + "|".join(cells))
    return "\n".join(lines)


ACCOUNT_A = [
    # AAA (USD): first lot, later sold in two different years
    row("Market buy", "2022-03-01 10:00:00", "AAA", "10", "100", id="A1", isin="US_AAA", conv_fee="30"),
    row("Market sell", "2024-04-02 10:00:00", "AAA", "5", "150", id="A2", isin="US_AAA", conv_fee="10"),
    # BBB (EUR): French transaction tax in EUR, sold at a loss
    row("Market buy", "2024-01-10 10:00:00", "BBB", "20", "50", "EUR", id="A3", isin="FR_BBB", ftt="1.5"),
    row("Market sell", "2024-09-02 10:00:00", "BBB", "20", "40", "EUR", id="A4", isin="FR_BBB", conv_fee="12"),
    # CCC (GBX = pence): stamp duty in GBP, second sale passes the time test at a loss
    row("Market buy", "2023-02-01 10:00:00", "CCC", "100", "250", "GBX", id="A5", isin="GB_CCC", stamp="1.25"),
    row("Market sell", "2025-08-01 10:00:00", "CCC", "40", "300", "GBX", id="A6", isin="GB_CCC"),
    row("Market sell", "2026-03-02 10:00:00", "CCC", "60", "200", "GBX", id="A7", isin="GB_CCC"),
    # DDD (USD): reverse split 5:1, the two rows booked 3 seconds apart
    row("Market buy", "2024-02-01 10:00:00", "DDD", "50", "2", id="A8", isin="US_DDD"),
    row("Stock split close", "2024-07-01 10:00:00", "DDD", "50", "2", id="A9", isin="US_DDD"),
    row("Stock split open", "2024-07-01 10:00:03", "DDD", "10", "10", id="A10", isin="US_DDD"),
    row("Market sell", "2026-03-02 10:00:00", "DDD", "10", "15", id="A11", isin="US_DDD"),
    # EEE (USD): the big one that pushes 2026 over the limit; USD/CZK falls in between
    row("Market buy", "2026-01-05 10:00:00", "EEE", "100", "500", id="A12", isin="US_EEE", conv_fee="100"),
    row("Market sell", "2026-06-01 10:00:00", "EEE", "100", "560", id="A13", isin="US_EEE", conv_fee="105"),
]
ACCOUNT_B = [
    # AAA bought at the other broker; its sale takes A's older lot first (FIFO across accounts)
    row("Market buy", "2023-06-01 10:00:00", "AAA", "10", "120", id="B1", isin="US_AAA", conv_fee="20"),
    row("Market sell", "2025-05-05 10:00:00", "AAA", "10", "130", id="B2", isin="US_AAA", conv_fee="15"),
]

# (sold_on, ticker, qty, bought_on, status, proceeds, cost, fees, net)
EXPECTED_SLICES = [
    # 5*150*23.5 | 5*100*23.0 | buy fee 30*5/10 + sale fee 10
    ("2024-04-02", "AAA", 5, "2022-03-01", "exempt_value_limit", 17625, 11500, 25, 6100),
    # 20*40*25.2 | 20*50*25.0 | FTT 1.5 EUR*25.0 + 12
    ("2024-09-02", "BBB", 20, "2024-01-10", "exempt_value_limit", 20160, 25000, 49.5, -4889.5),
    # 5*130*21.0 | 5*100*23.0 | 30*5/10 + 15*5/10; held > 3 years
    ("2025-05-05", "AAA", 5, "2022-03-01", "exempt_time_test", 13650, 11500, 22.5, 2127.5),
    # 5*130*21.0 | 5*120*22.0 | 20*5/10 + 15*5/10
    ("2025-05-05", "AAA", 5, "2023-06-01", "exempt_value_limit", 13650, 13200, 17.5, 432.5),
    # 40*300*0.29 | 40*250*0.27 | stamp 1.25 GBP*40/100*27.0
    ("2025-08-01", "CCC", 40, "2023-02-01", "exempt_value_limit", 3480, 2700, 13.5, 766.5),
    # 60*200*0.28 | 60*250*0.27 | 1.25*60/100*27.0; held > 3 years (anniversary 2026-02-01)
    ("2026-03-02", "CCC", 60, "2023-02-01", "exempt_time_test", 3360, 4050, 20.25, -710.25),
    # 10*15*21.5 | after the 5:1 split 10 shares at 10 USD = 50*2*23.2
    ("2026-03-02", "DDD", 10, "2024-02-01", "taxable", 3225, 2320, 0, 905),
    # 100*560*21.0 | 100*500*22.0 | 100 + 105
    ("2026-06-01", "EEE", 100, "2026-01-05", "taxable", 1_176_000, 1_100_000, 205, 75_795),
]


def load_scenario(client, db):
    """Upload the scenario (also used by the export tests)."""
    app.dependency_overrides[get_fx_service] = fx_override(scenario_cnb_year)
    acc_a = make_account(db, name="a")
    acc_b = make_account(db, name="b")
    # account A comes in two overlapping exports, like real T212 exports do
    r = upload(client, acc_a, csv_bytes(ACCOUNT_A[:9]), csv_bytes(ACCOUNT_A[6:]))
    assert r["imported_transactions"] == len(ACCOUNT_A) and r["duplicates_skipped"] == 3
    upload(client, acc_b, csv_bytes(ACCOUNT_B))
    return client


@pytest.fixture
def scenario(client, db):
    return load_scenario(client, db)


def get_report(client, date_from, date_to, **params):
    query = "&".join(f"{k}={v}" for k, v in {"date_from": date_from, "date_to": date_to, **params}.items())
    r = client.get(f"/portfolio/tax/report?{query}")
    assert r.status_code == 200, r.text
    return r.json()


def test_every_sale_is_paired_and_priced(scenario):
    r = get_report(scenario, "2022-01-01", "2026-12-31")
    got = [
        (s["sold_on"], s["ticker"], s["quantity"], s["bought_on"], s["status"],
         s["proceeds_czk"], s["cost_czk"], s["fees_czk"], s["net_czk"])
        for s in r["slices"]
    ]
    assert got == EXPECTED_SLICES
    assert r["warnings"] == []


def test_summary_and_fee_breakdown(scenario):
    s = get_report(scenario, "2022-01-01", "2026-12-31")["summary"]
    assert s["proceeds_czk"] == pytest.approx(1_251_150)
    assert s["gross_profit_czk"] == pytest.approx(80_880)  # sum of proceeds - cost
    assert s["fees_czk"] == pytest.approx(353.25)
    assert s["net_profit_czk"] == pytest.approx(80_526.75)
    assert s["taxable_profit_czk"] == pytest.approx(76_700)  # DDD 905 + EEE 75 795
    assert s["exempt_time_test_net_czk"] == pytest.approx(2127.5 - 710.25)
    assert s["exempt_value_limit_net_czk"] == pytest.approx(6100 - 4889.5 + 432.5 + 766.5)
    assert (s["sales_count"], s["slice_count"]) == (7, 8)
    fees = {f["kind"]: f["amount_czk"] for f in s["fee_breakdown"]}
    assert fees == pytest.approx({
        "Currency conversion fee": 25 + 40 + 12 + 205,  # AAA 2024, AAA 2025, BBB, EEE
        "French transaction tax": 37.5,
        "Stamp duty reserve tax": 13.5 + 20.25,
    })


def test_years_and_the_limit(scenario):
    years = {y["year"]: y for y in get_report(scenario, "2022-01-01", "2026-12-31")["years"]}
    assert years[2024]["sales_proceeds_total"] == pytest.approx(17625 + 20160)
    assert years[2025]["sales_proceeds_total"] == pytest.approx(13650 + 13650 + 3480)
    assert years[2026]["sales_proceeds_total"] == pytest.approx(3360 + 3225 + 1_176_000)
    assert [years[y]["limit_exceeded"] for y in (2024, 2025, 2026)] == [False, False, True]
    assert years[2026]["taxable_income"] == pytest.approx(3225 + 1_176_000)
    assert years[2026]["taxable_expenses"] == pytest.approx(2320 + 1_100_000 + 205)
    assert years[2026]["taxable_base"] == pytest.approx(76_700)
    assert all(not y["incomplete_history"] for y in years.values())


def test_lower_limit_makes_more_years_taxable_and_warns_where_the_reading_matters(scenario):
    r = get_report(scenario, "2022-01-01", "2026-12-31", value_limit=30000)
    years = {y["year"]: y for y in r["years"]}
    assert years[2024]["taxable_base"] == pytest.approx(6100 - 4889.5)  # the loss offsets within the year
    assert years[2025]["taxable_base"] == pytest.approx(432.5 + 766.5)  # the time-test slice stays exempt
    assert r["summary"]["taxable_profit_czk"] == pytest.approx(1210.5 + 1199 + 76_700)
    # 2025: all sales 30 780 > 30 000, but without the time-test sale only 17 130
    assert [w["message"][:8] for w in r["warnings"] if w["code"] == "limit_interpretation"] == ["Rok 2025"]
    lenient = get_report(scenario, "2022-01-01", "2026-12-31", value_limit=30000,
                         limit_includes_time_test_sales="false")
    assert lenient["summary"]["taxable_profit_czk"] == pytest.approx(1210.5 + 76_700)


def test_periods_add_up(scenario):
    whole = get_report(scenario, "2026-01-01", "2026-12-31")["summary"]
    parts = [get_report(scenario, "2026-01-01", "2026-03-31")["summary"],
             get_report(scenario, "2026-04-01", "2026-12-31")["summary"]]
    for k in ("proceeds_czk", "gross_profit_czk", "fees_czk", "net_profit_czk", "taxable_profit_czk"):
        assert sum(p[k] for p in parts) == pytest.approx(whole[k]), k
    # a window that only touches 2025
    assert get_report(scenario, "2025-01-01", "2025-12-31")["summary"]["net_profit_czk"] == pytest.approx(
        2127.5 + 432.5 + 766.5)


def test_open_lots_and_positions_match(scenario):
    lots = scenario.get("/portfolio/lots?method=fifo").json()
    # AAA: 20 bought, 15 sold; FIFO across accounts leaves B's 2023 lot
    assert [(lot["ticker"], lot["quantity"], lot["buy_price"], lot["bought_at"][:10]) for lot in lots] == [
        ("AAA", 5, 120, "2023-06-01")]
    positions = scenario.get("/portfolio").json()["positions"]
    assert sum(p["quantity"] for p in positions if p["ticker"] == "AAA") == 5
    assert [p for p in positions if p["ticker"] != "AAA"] == []
