"""GET /portfolio/fx/czk: today's CNB rates for the CZK totals in the overview."""

from datetime import date

from conftest import FAKE_RATES, fake_cnb_year, fx_override

from app.api.tax import get_fx_service
from app.main import app


def test_rates_for_the_requested_currencies(client):
    r = client.get("/portfolio/fx/czk?currencies=usd, EUR,CZK,GBX,EUR")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rates"] == {
        "CZK": 1.0,
        "EUR": FAKE_RATES["EUR"],
        "GBX": FAKE_RATES["GBP"] / 100,  # pence
        "USD": FAKE_RATES["USD"],
    }
    assert body["missing"] == []


def test_a_currency_without_a_cnb_rate_is_listed_as_missing(client):
    body = client.get("/portfolio/fx/czk?currencies=USD,XYZ").json()
    assert body["rates"] == {"USD": FAKE_RATES["USD"]}
    assert body["missing"] == ["XYZ"]


def test_no_currencies_is_an_empty_answer(client):
    assert client.get("/portfolio/fx/czk").json()["rates"] == {}


def test_bad_codes_are_rejected(client):
    assert client.get("/portfolio/fx/czk?currencies=US,EUR").status_code == 422
    too_many = ",".join(f"A{c}{d}" for c in "ABCDEFGH" for d in "ABCDEFGH")  # 64 codes
    assert client.get(f"/portfolio/fx/czk?currencies={too_many}").status_code == 422


def test_unreachable_cnb_is_one_attempt_and_a_503(client):
    calls = []

    def offline(year):
        calls.append(year)
        from app.services.fx import FxUnavailable

        raise FxUnavailable("offline")

    # a fixed day: in early January two years are needed, so there are two attempts
    app.dependency_overrides[get_fx_service] = fx_override(offline, today=date(2026, 12, 23))
    r = client.get("/portfolio/fx/czk?currencies=USD,EUR,GBP,CHF")
    assert r.status_code == 503
    assert len(calls) == 1  # not once per currency


def test_early_january_uses_last_years_rate(client):
    calls = []

    def fetch(year):
        # asked for a year without any rate yet, the CNB answers with the newest file it has
        # (checked on 23 Dec 2026: year.txt?year=2027 returned 2026)
        calls.append(year)
        return fake_cnb_year(min(year, 2026))

    app.dependency_overrides[get_fx_service] = fx_override(fetch, today=date(2027, 1, 2))
    body = client.get("/portfolio/fx/czk?currencies=USD,EUR,GBP").json()
    assert body["rates"] == {c: FAKE_RATES[c] for c in ("EUR", "GBP", "USD")}
    assert body["date"] == "2026-12-31"  # the day the rates are really from
    assert calls == [2027, 2026]  # the file without 2027 is not downloaded again for every currency
    client.get("/portfolio/fx/czk?currencies=USD,EUR,GBP")
    assert calls.count(2027) == 1  # nor for every page load
