import threading
from datetime import date, datetime, timedelta

import pytest

from app.core.database import SessionLocal
from app.models.tax_models import FxYearLoaded
from app.services.fx import FxService, FxUnavailable, parse_cnb_year_txt, store_year
from conftest import fake_cnb_year, postgres_only


def test_parse_english_and_czech_formats():
    en = "Date|1 AUD|100 HUF|1 USD\n02 Jan 2026|14.5|6.3|20.1\n"
    cs = "Datum|1 AUD|100 HUF|1 USD\n02.01.2026|14,5|6,3|20,1\n"
    for text in (en, cs):
        rates = {c: r for _, c, r in parse_cnb_year_txt(text)}
        assert abs(rates["HUF"] - 0.063) < 1e-9 and rates["USD"] == 20.1


def test_weekend_uses_last_rate_and_gbx_is_pence(db):
    txt = "Date|1 GBP|1 USD\n02.01.2026|29|22\n05.01.2026|30|23\n"
    fx = FxService(db, fetch=lambda y: txt, today=date(2026, 6, 1))
    assert fx.rate("USD", date(2026, 1, 4)) == 22  # Sunday -> Friday's rate
    assert abs(fx.rate("GBX", date(2026, 1, 5)) - 0.30) < 1e-9
    assert fx.rate("CZK", date(2026, 1, 5)) == 1


def test_year_loaded_during_the_year_is_refreshed_after_new_year(db):
    partial = "Date|1 USD\n02.01.2026|20\n30.09.2026|21\n"
    full = "Date|1 USD\n02.01.2026|20\n30.09.2026|21\n15.12.2026|25\n"
    fx = FxService(db, fetch=lambda y: partial, today=date(2026, 10, 1))
    assert fx.rate("USD", date(2026, 9, 30)) == 21
    # March 2027: the stored year ends on 30 Sep, the file is complete now
    marker = db.get(FxYearLoaded, "2026")
    marker.loaded_at = datetime(2026, 10, 1)
    db.commit()
    fx2 = FxService(db, fetch=lambda y: full, today=date(2027, 3, 1))
    assert fx2.rate("USD", date(2026, 12, 15)) == 25


def test_a_year_downloaded_after_it_ended_is_not_downloaded_again(db):
    calls = []

    def fetch(y):
        calls.append(y)
        return "Date|1 USD\n02.01.2026|20\n30.12.2026|21\n"

    FxService(db, fetch=fetch, today=date(2027, 3, 1)).rate("USD", date(2026, 12, 30))
    marker = db.get(FxYearLoaded, "2026")
    marker.loaded_at = datetime(2027, 1, 5)  # downloaded well after the year ended
    db.commit()
    FxService(db, fetch=fetch, today=date(2027, 3, 2)).rate("USD", date(2026, 12, 31))
    assert calls == [2026]


def test_a_stale_rate_is_an_error_not_a_silent_fallback(db):
    txt = "Date|1 USD\n02.01.2026|20\n30.09.2026|21\n"
    fx = FxService(db, fetch=lambda y: txt, today=date(2026, 6, 1))
    with pytest.raises(FxUnavailable):
        fx.rate("USD", date(2026, 12, 15))


@postgres_only
def test_two_requests_loading_the_same_year_do_not_collide():
    rows = parse_cnb_year_txt(fake_cnb_year(2025))
    errors = []

    def work():
        s = SessionLocal()
        try:
            store_year(s, 2025, rows)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
