"""
The unified rate (jednotny kurz) of GFR, computed from CNB rates.

The 2025 data below are the real CNB rates on the last business day of each
month (CNB yearly file rok.txt for 2025), and the expected results are the
unified rates GFR published for 2025 (Pokyn GFR D-75): USD 21.84, EUR 24.66,
GBP 28.80, CHF 26.33. Computing them from the CNB data must give exactly these.
"""

from datetime import date

import pytest
from conftest import fx_override, make_account, utc
from t212_csv import csv_bytes, row
from test_upload import upload

from app.api.tax import get_fx_service
from app.main import app
from app.services.fx import FxService, FxUnavailable, store_year
from app.services.fx import parse_cnb_year_txt as parse
from app.services.tax_report import TradeRecord, compute_tax_report

CNB_2025_MONTH_ENDS = """Datum|1 USD|1 EUR|1 GBP|1 CHF|100 HUF|100 JPY
31.01.2025|24,214|25,170|30,095|26,626|6,168|15,635
28.02.2025|24,034|25,025|30,299|26,636|6,265|15,951
31.03.2025|23,079|24,965|29,890|26,185|6,208|15,445
30.04.2025|21,905|24,930|29,266|26,559|6,168|15,329
30.05.2025|21,967|24,930|29,623|26,702|6,177|15,305
30.06.2025|21,127|24,750|28,934|26,490|6,191|14,633
31.07.2025|21,468|24,570|28,403|26,432|6,143|14,328
29.08.2025|20,967|24,445|28,212|26,104|6,160|14,238
30.09.2025|20,727|24,340|27,868|26,000|6,236|14,004
31.10.2025|21,062|24,335|27,614|26,208|6,269|13,662
28.11.2025|20,895|24,170|27,612|25,937|6,337|13,382
31.12.2025|20,632|24,245|27,789|26,041|6,296|13,171"""

GFR_2025 = {"USD": 21.84, "EUR": 24.66, "GBP": 28.80, "CHF": 26.33}  # Pokyn GFR D-75


def service(db, files, today=date(2026, 3, 1)):
    return FxService(db, fetch=lambda year: files[year], today=today)


@pytest.mark.parametrize("currency", sorted(GFR_2025))
def test_matches_the_rates_published_by_gfr(db, currency):
    rate, months = service(db, {2025: CNB_2025_MONTH_ENDS}).unified_rate(currency, 2025)
    assert (rate, months) == (GFR_2025[currency], 12)


def test_rounded_per_quoted_quantity(db):
    fx = service(db, {2025: CNB_2025_MONTH_ENDS})
    # 100 HUF: mean 6.2181... -> 6.22 per 100 HUF (rounding per 1 HUF would give 0.06)
    assert fx.unified_rate("HUF", 2025)[0] == pytest.approx(0.0622)
    assert fx.unified_rate("JPY", 2025)[0] == pytest.approx(0.1459)  # 100 JPY: 14.590... -> 14.59
    assert fx.unified_rate("GBX", 2025)[0] == pytest.approx(0.288)  # pence = GBP / 100
    assert fx.unified_rate("CZK", 2025) == (1.0, 12)


def test_a_running_year_is_an_estimate_from_the_finished_months(db):
    partial = "\n".join(CNB_2025_MONTH_ENDS.replace(".2025", ".2026").splitlines()[:12])  # Jan-Nov
    rate, months = service(db, {2026: partial}, today=date(2026, 12, 2)).unified_rate("USD", 2026)
    assert months == 11
    assert rate == round(sum([24.214, 24.034, 23.079, 21.905, 21.967, 21.127, 21.468, 20.967, 20.727,
                              21.062, 20.895]) / 11, 2)


def test_quantities_missing_from_an_older_download_are_fetched_again(db):
    store_year(db, 2025, parse(CNB_2025_MONTH_ENDS))  # stored by the previous version: no quantities
    calls = []

    def fetch(year):
        calls.append(year)
        return CNB_2025_MONTH_ENDS

    fx = FxService(db, fetch=fetch, today=date(2026, 3, 1))
    assert fx.unified_rate("HUF", 2025)[0] == pytest.approx(0.0622)
    assert calls == [2025]


def test_no_data_for_the_year_is_an_error(db):
    with pytest.raises(FxUnavailable):
        service(db, {2025: "Datum|1 USD\n"}).unified_rate("USD", 2025)


def test_engine_converts_each_amount_with_the_unified_rate_of_its_year():
    unified = {2024: 23.0, 2025: 21.84}
    trades = [
        TradeRecord("b", "X", "BUY", 10, 100, "USD", utc(2024, 3, 5), [("Currency conversion fee", 1, "USD")]),
        TradeRecord("s", "X", "SELL", 10, 150, "USD", utc(2025, 9, 9)),
    ]
    r = compute_tax_report(trades, lambda c, d: unified[d.year], date(2025, 1, 1), date(2025, 12, 31),
                           value_limit=0, fx_method="gfr")
    s = r["slices"][0]
    assert (s["cost_czk"], s["proceeds_czk"], s["fees_czk"]) == (23_000, 32_760, 23)
    assert (s["buy_rate"], s["sale_rate"]) == (23.0, 21.84)
    assert r["settings"]["fx_method"] == "gfr"


def test_report_and_comparison_through_the_api(client, db):
    def cnb_year(year):  # 2025: the real month ends, 2026: Jan-Nov only (running year)
        text = CNB_2025_MONTH_ENDS
        return text if year == 2025 else "\n".join(text.replace(".2025", ".2026").splitlines()[:12])

    app.dependency_overrides[get_fx_service] = fx_override(cnb_year, today=date(2026, 12, 2))
    upload(client, make_account(db), csv_bytes([
        row("Market buy", "2025-01-31 10:00:00", "A", "10", "100", id="1"),
        row("Market sell", "2025-12-31 10:00:00", "A", "5", "120", id="2"),
        row("Market sell", "2026-11-30 10:00:00", "A", "5", "130", id="3"),
    ]))
    r = client.get("/portfolio/tax/report?date_from=2025-01-01&date_to=2026-12-31&fx_method=gfr&value_limit=0")
    assert r.status_code == 200, r.text
    j = r.json()
    a, b = j["slices"]
    assert (a["cost_czk"], a["proceeds_czk"]) == (5 * 100 * 21.84, 5 * 120 * 21.84)
    usd_2026 = round(sum([24.214, 24.034, 23.079, 21.905, 21.967, 21.127, 21.468, 20.967, 20.727,
                          21.062, 20.895]) / 11, 2)
    assert b["proceeds_czk"] == pytest.approx(5 * 130 * usd_2026)
    assert [w["code"] for w in j["warnings"]] == ["gfr_estimate"]
    assert "rok 2026" in j["warnings"][0]["message"] and "11 měsíců" in j["warnings"][0]["message"]
    assert set(j["comparison"]) == {"cnb", "gfr", "broker"}
    assert j["comparison"]["gfr"]["estimated_years"] == [2026]
    # the CNB daily rate of 2025-12-31 is the last month-end rate
    cnb_a = client.get("/portfolio/tax/report?date_from=2025-01-01&date_to=2025-12-31&fx_method=cnb").json()
    assert cnb_a["slices"][0]["proceeds_czk"] == pytest.approx(5 * 120 * 20.632)


def test_only_the_month_ends_count(db):
    """A full CNB file has every business day; days inside a month must not change the result."""
    lines = CNB_2025_MONTH_ENDS.splitlines()
    mid_month = [f"15.{m:02d}.2025|99,000|99,000|99,000|99,000|99,000|99,000" for m in range(1, 13)]
    full = "\n".join([lines[0], *sorted(lines[1:] + mid_month, key=lambda x: x[3:5] + x[:2])])
    fx = service(db, {2025: full})
    assert {c: fx.unified_rate(c, 2025)[0] for c in GFR_2025} == GFR_2025
