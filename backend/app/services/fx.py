"""
Exchange rates for the tax report: CNB daily rate (denni kurz) and the
unified yearly rate (jednotny kurz) of the Finance Administration (GFR).

Czech tax law (section 38) lets you convert every income / expense either with
the CNB rate of the day it happened or with the unified rate of the year - not
a mix within one tax year. The unified rate is the arithmetic mean of the CNB
rates for the last business day of each month of the year, which GFR publishes
rounded to 2 decimals per the quoted quantity (1 USD, 100 HUF...); it is
computed here from the same CNB data (see FxService.unified_rate).

How rates are obtained
  * the CNB publishes one text file per year with every business day and
    currency; it is downloaded once per year and stored in `fx_rates`
  * the current year is refreshed (at most every 12 hours) when a date past
    the newest stored one is asked for
  * a weekend / holiday uses the last rate published before it
  * in the first days of January the CNB still answers with last year's file, so the
    new year has no rate yet and the last one of December is used
  * when the CNB can't be reached, the stored rates are used as long as they are
    fresh enough (MAX_RATE_AGE)
  * CZK = 1, and GBX (pence) = GBP / 100 because the CNB has no GBX
  * if the server can't reach the CNB, the same yearly file can be uploaded by
    hand (POST /portfolio/tax/fx/upload) - it is parsed by the same code
"""

import http.client
import urllib.request
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.tax_models import FxRate, FxUnit, FxYearLoaded

CNB_YEAR_URLS = [
    # English site (documented format)
    (
        "https://www.cnb.cz/en/financial-markets/foreign-exchange-market/"
        "central-bank-exchange-rate-fixing/central-bank-exchange-rate-fixing/year.txt?year={year}"
    ),
    # Czech site (same file, decimal comma / Czech dates)
    (
        "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/"
        "kurzy-devizoveho-trhu/rok.txt?rok={year}"
    ),
]
REFRESH_AFTER = timedelta(hours=12)
# The CNB skips at most a few days (weekend + holidays). An older rate than this
# means the stored data is incomplete, so fail loudly instead of silently using it.
MAX_RATE_AGE = timedelta(days=7)


def _utcnow() -> datetime:
    """Now in UTC, as a naive datetime (the database stores naive UTC)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _early_january(year: int, d: date) -> bool:
    """`d` can be before the first rate of `year` (published on its first business day)."""
    return d <= date(year, 1, 10)


class FxUnavailable(Exception):
    """Rates for a date/currency could not be obtained."""


class FxDownloadFailed(FxUnavailable):
    """The CNB file could not be downloaded at all (no connection, server down)."""


# --- parsing ----------------------------------------------------------------

_DATE_FORMATS = ("%d.%m.%Y", "%d.%b.%Y", "%d %b %Y", "%d-%b-%Y", "%Y-%m-%d")


def _parse_date(raw: str) -> date | None:
    raw = raw.strip()
    for fmt in _DATE_FORMATS:
        try:
            # a calendar day: the time zone only satisfies the parser, it can't shift it
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def parse_cnb_year_txt(text: str) -> list[tuple[date, str, float]]:
    """
    Parse a CNB yearly file into (date, currency, CZK per ONE unit) rows.

        Date|1 AUD|1 BGN|100 HUF|1 USD ...
        02.01.2026|14.962|12.827|6.351|20.115 ...

    The amount in the header is divided out (100 HUF -> per 1 HUF). A new
    header line can appear in the middle when the set of currencies changes.
    Decimal comma and decimal point are both accepted.
    """
    rows: list[tuple[date, str, float]] = []
    columns: list[tuple[str, float]] = []  # per column index >= 1: (code, amount)

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        first = parts[0].lower()

        if first in ("date", "datum"):
            columns = []
            for cell in parts[1:]:
                tokens = cell.split()
                if len(tokens) == 2:
                    try:
                        columns.append((tokens[1].upper(), float(tokens[0].replace(",", "."))))
                        continue
                    except ValueError:
                        pass
                columns.append(("", 0.0))
            continue

        d = _parse_date(parts[0])
        if d is None or not columns:
            continue
        for (code, amount), cell in zip(columns, parts[1:]):
            if not code or amount <= 0 or not cell:
                continue
            try:
                rate = float(cell.replace(",", "."))
            except ValueError:
                continue
            rows.append((d, code, rate / amount))

    return rows


def parse_cnb_units(text: str) -> dict[str, float]:
    """Quoted quantity of each currency from the header line(s): {"USD": 1, "HUF": 100, ...}."""
    units: dict[str, float] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.strip().split("|")]
        if parts[0].lower() not in ("date", "datum"):
            continue
        for cell in parts[1:]:
            tokens = cell.split()
            if len(tokens) == 2:
                try:
                    units[tokens[1].upper()] = float(tokens[0].replace(",", "."))
                except ValueError:
                    continue
    return units


# --- download ---------------------------------------------------------------

def fetch_year_text(year: int) -> str:
    """Download the CNB yearly file (tries the English URL, then the Czech one)."""
    errors = []
    for template in CNB_YEAR_URLS:
        url = template.format(year=year)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "portfolio-tracker/0.1"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            if parse_cnb_year_txt(text):
                return text
            errors.append(f"{url}: unexpected content")
        except (OSError, ValueError, http.client.HTTPException) as e:  # network, HTTP, bad URL
            errors.append(f"{url}: {e}")
    raise FxDownloadFailed(
        f"Nepodařilo se stáhnout kurzy ČNB pro rok {year}. "
        "Zkontroluj připojení k internetu, nebo nahraj roční soubor kurzů ručně "
        "(POST /portfolio/tax/fx/upload). Detail: " + " | ".join(errors)
    )


# --- storage + lookup -------------------------------------------------------

def store_year(
    db: Session, year: int, rows: list[tuple[date, str, float]], units: dict[str, float] | None = None
) -> None:
    """Replace everything stored for `year` with `rows`; remember the quoted `units`."""
    start, end = date(year, 1, 1), date(year, 12, 31)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        # two requests loading the same year must not insert the same rows at once;
        # the lock is released by the commit below
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_300_000 + year})
    db.query(FxRate).filter(FxRate.rate_date >= start, FxRate.rate_date <= end).delete()
    for d, code, rate in rows:
        if start <= d <= end:
            db.add(FxRate(rate_date=d, currency=code, rate_czk=rate))
    in_year = [d for d, _, _ in rows if start <= d <= end]
    marker = db.get(FxYearLoaded, str(year))
    if marker is None:
        marker = FxYearLoaded(year=str(year))
        db.add(marker)
    marker.max_date = max(in_year) if in_year else None
    marker.loaded_at = _utcnow()
    for code, quantity in (units or {}).items():
        unit = db.get(FxUnit, code)
        if unit is None:
            db.add(FxUnit(currency=code, quantity=quantity))
        else:
            unit.quantity = quantity
    db.commit()


class FxService:
    """CZK per one unit of a currency on a given date (CNB daily rate)."""

    def __init__(self, db: Session, fetch=fetch_year_text, today: date | None = None):
        self.db = db
        self.fetch = fetch
        self.today = today or _utcnow().date()
        self._years: set[int] = set()
        self._series: dict[str, tuple[list[date], list[float]]] = {}
        self._unified: dict[tuple[str, int], tuple[float, int]] = {}
        self._failed: dict[int, FxUnavailable] = {}  # years whose download failed: not tried again

    # -- loading
    def _needs_download(self, year: int, wanted: date) -> bool:
        marker = self.db.get(FxYearLoaded, str(year))
        if marker is None:
            return True
        if marker.max_date is not None and wanted <= marker.max_date:
            return False  # already covered
        if marker.loaded_at and marker.loaded_at.date() > date(year, 12, 31):
            return False  # downloaded after the year ended -> the year is complete
        # the year was loaded while it was still running (or before the date existed)
        if marker.loaded_at is None:
            return True
        return _utcnow() - marker.loaded_at > REFRESH_AFTER

    def _ensure_year(self, year: int, wanted: date) -> None:
        """Load the rates of `year`, downloading them first when `wanted` is not covered yet."""
        if year not in self._failed and self._needs_download(year, wanted):
            try:
                self._download(year)
            except FxUnavailable as e:
                self._failed[year] = e
        if year in self._failed:
            # Go on with what is stored (_lookup refuses a rate that is too old). Nothing is
            # stored: an error, except in early January, when last year's rate is the right one.
            marker = self.db.get(FxYearLoaded, str(year))
            nothing_stored = marker is None or marker.max_date is None
            if nothing_stored and not _early_january(year, wanted):
                raise self._failed[year]
        if year not in self._years:
            start, end = date(year, 1, 1), date(year, 12, 31)
            for r in self.db.query(FxRate).filter(FxRate.rate_date >= start, FxRate.rate_date <= end):
                dates, rates = self._series.setdefault(r.currency, ([], []))
                dates.append(r.rate_date)
                rates.append(r.rate_czk)
            for code, (dates, rates) in self._series.items():
                order = sorted(range(len(dates)), key=dates.__getitem__)
                seen: dict[date, float] = {}
                for i in order:
                    seen[dates[i]] = rates[i]
                ds = sorted(seen)
                self._series[code] = (ds, [seen[d] for d in ds])
            self._years.add(year)

    def _download(self, year: int) -> None:
        text = self.fetch(year)
        rows = parse_cnb_year_txt(text)
        if not rows:
            raise FxUnavailable(f"Soubor kurzů ČNB pro rok {year} je prázdný nebo v neznámém formátu.")
        store_year(self.db, year, rows, parse_cnb_units(text))
        self._years.discard(year)

    def _lookup(self, code: str, d: date) -> float | None:
        dates, rates = self._series.get(code, ([], []))
        i = bisect_right(dates, d) - 1
        if i < 0:
            return None
        if d - dates[i] > MAX_RATE_AGE:
            if d.year in self._failed:  # the real reason: the newer rates could not be downloaded
                raise self._failed[d.year]
            raise FxUnavailable(
                f"Nejnovější kurz ČNB pro {code} k datu {d.isoformat()} je z {dates[i].isoformat()} "
                "– roční soubor kurzů je pravděpodobně neúplný. Nahraj aktuální soubor "
                "(POST /portfolio/tax/fx/upload)."
            )
        return rates[i]

    # -- public
    def rates_on(self, codes, d: date) -> tuple[dict[str, float], list[str]]:
        """
        Rates of several currencies on one day (CZK per 1 unit), plus the codes the CNB
        has no rate for. A failed download raises FxUnavailable once, instead of being
        retried for every currency.
        """
        self._ensure_year(d.year, d)
        if _early_january(d.year, d):  # before the first rate of the year: last year's
            self._ensure_year(d.year - 1, d)
        rates: dict[str, float] = {}
        missing: list[str] = []
        for code in codes:
            try:
                rates[code] = self.rate(code, d)
            except FxUnavailable:
                missing.append(code)
        return rates, missing

    def newest_day(self, d: date) -> date:
        """The day the rates used for `d` are from (`d` itself, or the last business day before)."""
        days = [dates[i - 1] for dates, _ in self._series.values() if (i := bisect_right(dates, d))]
        return max(days, default=d)

    def rate(self, currency: str, d: date) -> float:
        code = currency.strip().upper()
        if code == "CZK":
            return 1.0
        if code == "GBX":  # pence: the CNB only has GBP
            return self.rate("GBP", d) / 100.0

        self._ensure_year(d.year, d)
        found = self._lookup(code, d)
        if found is None:
            # before the first business day of the year -> last rate of the previous year
            self._ensure_year(d.year - 1, d)
            found = self._lookup(code, d)
        if found is None:
            raise FxUnavailable(f"Kurz ČNB pro měnu {code} k datu {d.isoformat()} není k dispozici.")
        return found

    def unified_rate(self, currency: str, year: int) -> tuple[float, int]:
        """
        The unified rate (jednotny kurz) of `year`: CZK per 1 unit, and how many
        month-ends it is based on (12 for a finished year; fewer = an estimate for
        a year that is still running, whose rate GFR has not published yet).

        Mean of the CNB rates valid on the last day of each month, rounded to
        2 decimals per the quoted quantity - the way GFR publishes it.
        """
        code = currency.strip().upper()
        if code == "CZK":
            return 1.0, 12
        if code == "GBX":
            rate, months = self.unified_rate("GBP", year)
            return rate / 100.0, months
        if (code, year) in self._unified:
            return self._unified[(code, year)]

        self._ensure_year(year, date(year, 12, 31))
        marker = self.db.get(FxYearLoaded, str(year))
        newest = marker.max_date if marker else None
        month_ends = [
            date(year, m + 1, 1) - timedelta(days=1) if m < 12 else date(year, 12, 31)
            for m in range(1, 13)
        ]
        # a month counts once it is over (its last rate is final then) or the rates cover its end
        done = [d for d in month_ends if d < self.today or (newest is not None and d <= newest)]
        if newest is None:
            done = []
        if not done:
            raise FxUnavailable(f"Jednotný kurz {code} za rok {year} zatím nejde spočítat – chybí kurzy ČNB.")
        values = [self._lookup(code, d) for d in done]
        if any(v is None for v in values):
            raise FxUnavailable(f"Kurz ČNB pro měnu {code} v roce {year} není k dispozici.")
        quantity = self._quantity(code, year)
        mean = sum(values) / len(values)
        result = (round(mean * quantity, 2) / quantity, len(done))
        self._unified[(code, year)] = result
        return result

    def _quantity(self, code: str, year: int) -> float:
        unit = self.db.get(FxUnit, code)
        if unit is None:  # stored before the quantities were kept: download the year again
            try:
                self._download(year)
            except FxUnavailable:
                return 1.0
            unit = self.db.get(FxUnit, code)
        return unit.quantity if unit else 1.0
