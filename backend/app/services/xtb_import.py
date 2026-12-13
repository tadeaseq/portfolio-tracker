"""
Import of the XTB account history export. XTB switched its API off on 14 March 2025,
so the export from xStation 5 (Account history -> Cash operations -> Export, as CSV or
XLSX) is the only way to get the trades out.

XTB has no separate trade report for stocks/ETFs: every purchase and sale is a cash
operation, and the comment carries what was traded:

    ID;Type;Time;Symbol;Comment;Amount
    530692719;Stocks/ETF purchase;12.04.2024 13:01:45;SPYL.DE;OPEN BUY 34/42.5658 @ 11.7480;-399.43
    524303821;Stocks/ETF sale;02.04.2024 11:42:37;ZAL.DE;CLOSE BUY 1 @ 26.280;26.28

* "OPEN BUY <quantity>[/<order quantity>] @ <price>" is a purchase - a partly filled
  order comes as several rows, each with its own ID; "CLOSE BUY ..." is a sale.
* The price is in the instrument's currency, Amount in the account's currency. The
  ratio of the two is XTB's conversion (including its FX fee), kept as the broker's
  exchange rate like T212's.
* Trades are recognised by the comment, not by the Type, which is translated into
  the language of the platform. Headers are matched in several languages, and a CSV
  without a known header is read in the documented column order.
* Times are the local time of xStation (Prague) and are stored as UTC, like T212's.
* XTB's export has no ISIN and no currency per instrument: the currency comes from
  the exchange suffix of the symbol (AAPL.US -> USD, SPYL.DE -> EUR) and, where that is
  ambiguous (London lists in GBP, pence and USD), from the conversion ratio compared
  with CNB rates - see resolve_currencies().

Rows with a symbol that are neither a trade nor clearly cash (dividend, withholding
tax, fees, CFD results...) - a split, a merger, a transfer of shares - are returned as
unsupported, so the user and the tax report warn about them, like for T212.
"""

import csv
import io
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from statistics import median
from zoneinfo import ZoneInfo

from app.services.t212_trades import UnsupportedRow

XTB_TZ = ZoneInfo("Europe/Prague")

# header names, lower case, in the languages xStation exports in (English first)
HEADERS = {
    "id": {"id", "číslo", "nr", "numer"},
    "type": {"type", "typ", "tipo", "druh", "rodzaj", "art"},
    "time": {"time", "čas", "cas", "czas", "date", "datum", "data", "hora", "zeit", "date/time"},
    "symbol": {"symbol", "instrument", "símbolo", "simbolo", "nástroj"},
    "comment": {"comment", "komentář", "komentar", "komentarz", "comentário", "comentario", "kommentar"},
    "amount": {"amount", "částka", "castka", "kwota", "montante", "importe", "betrag", "suma"},
}
# the documented column order, for a CSV whose header is not recognised
DEFAULT_ORDER = ["id", "type", "time", "symbol", "comment", "amount"]
CURRENCY_LABELS = {"currency", "měna", "mena", "waluta", "moeda", "moneda", "währung", "account currency"}

_TRADE = re.compile(
    r"^\s*(OPEN|CLOSE)\s+(BUY|SELL)\s+([0-9][0-9 .,]*?)(?:\s*/\s*[0-9][0-9 .,]*)?\s*@\s*([0-9]+(?:[.,][0-9]+)*)(?![0-9])",
    re.IGNORECASE,
)
# rows with a symbol that are cash, not a change of the holding (compared in lower case);
# dividends and the tax withheld from them first - "tax" alone would look like a trade fee
_DIVIDEND_HINTS = ("dividend", "dywidend", "dividenda", "dividende", "withholding", "wht", "/ shr", "/shr")
_CASH_HINTS = ("swap", "rollover", "profit", "loss", "interest", "úrok", "odsetki")
# fees charged on a trade: attached to it when one of the same symbol is booked at the same time
_FEE_HINTS = ("fee", "commission", "poplatek", "provize", "prowizja", "tax", "daň", "podatek")
FEE_MATCH_SECONDS = 120

_TIME_FORMATS = (
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f", "%d.%m.%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S",
    "%d.%m.%Y",
)


@dataclass
class XtbTrade:
    external_id: str
    symbol: str
    side: str  # BUY | SELL
    quantity: float
    price: float  # per share, in the instrument's currency
    executed_at: datetime  # naive UTC
    amount: float  # what the trade cost / brought in the account currency (positive)
    fees: list[tuple[str, float]] = field(default_factory=list)  # (kind, amount in account currency)


@dataclass
class XtbExport:
    currency: str | None  # account currency, if the file says it (XLSX header)
    trades: list[XtbTrade]
    unsupported: list[UnsupportedRow]
    skipped: int  # cash rows: deposits, dividends, interest... (don't change holdings)


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip().lower()


def parse_number(value) -> float:
    """1234.5, "1 234,50", "-399.43", "1,234.50", 12 -> float. Raises ValueError."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    s = str(value).strip().replace(" ", "").replace(" ", "").replace("'", "")
    if not s:
        raise ValueError("empty number")
    if "," in s and "." in s:
        # the later separator is the decimal one
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    return float(s)


def parse_time(value) -> datetime:
    """xStation local time (a datetime cell or text) -> naive UTC."""
    if isinstance(value, datetime):
        local = value if value.tzinfo else value.replace(tzinfo=XTB_TZ)
    elif isinstance(value, date):
        local = datetime(value.year, value.month, value.day, tzinfo=XTB_TZ)
    else:
        raw = str(value).strip()
        for fmt in _TIME_FORMATS:
            try:
                local = datetime.strptime(raw, fmt).replace(tzinfo=XTB_TZ)
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"unknown time format: {raw!r}")
    return local.astimezone(UTC).replace(tzinfo=None)


def _clean_id(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    s = str(value if value is not None else "").strip()
    return s[:-2] if re.fullmatch(r"\d+\.0", s) else s


# --- reading the table ---------------------------------------------------------------------

def _find_header(rows: list[list]) -> tuple[int, dict[str, int]] | None:
    """Index of the header row and column positions, or None."""
    for i, row in enumerate(rows[:60]):
        cols: dict[str, int] = {}
        for j, cell in enumerate(row):
            name = _norm(cell)
            for key, names in HEADERS.items():
                if name in names and key not in cols:
                    cols[key] = j
        if {"id", "time", "comment", "amount"} <= cols.keys():
            return i, cols
    return None


def _find_currency(rows: list[list]) -> str | None:
    """The account currency from the block above the table ("Currency | CZK")."""
    for r, row in enumerate(rows):
        for j, cell in enumerate(row):
            if _norm(cell).rstrip(":") in CURRENCY_LABELS:
                candidates = [c for c in row[j + 1:] if _norm(c)]
                if r + 1 < len(rows) and j < len(rows[r + 1]):
                    candidates.append(rows[r + 1][j])  # label above the value
                for c in candidates:
                    code = str(c).strip().upper()
                    if re.fullmatch(r"[A-Z]{3}", code):
                        return code
    return None


def _xlsx_tables(content: bytes) -> list[tuple[str, list[list]]]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:  # zipfile / XML errors: not a readable workbook
        raise ValueError(f"not a readable XLSX file ({e.__class__.__name__})") from e
    try:
        return [(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets]
    finally:
        wb.close()


def _csv_table(content: bytes) -> list[list]:
    for encoding in ("utf-8-sig", "cp1250"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1250 decodes almost anything
        raise ValueError("unknown text encoding")
    sample = text[:4096]
    delimiter = max(";,\t", key=sample.count)
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in row)]


def _pick_table(content: bytes, filename: str) -> tuple[list[list], int, dict[str, int], str | None]:
    is_xlsx = content[:4] == b"PK\x03\x04" or filename.lower().endswith(".xlsx")
    if is_xlsx:
        found = []
        for title, rows in _xlsx_tables(content):
            header = _find_header(rows)
            if header:
                found.append((title, rows, header))
        if not found:
            raise ValueError(
                "no 'Cash operations' table found - export Account history -> Cash operations "
                "(columns ID, Type, Time, Symbol, Comment, Amount)"
            )
        # the cash operations sheet if there are several tables (closed positions...)
        title, rows, (h, cols) = next(
            (f for f in found if re.search(r"cash|oper|hotovost", f[0], re.IGNORECASE)), found[0]
        )
        return rows, h, cols, _find_currency(rows[:h])
    rows = _csv_table(content)
    header = _find_header(rows)
    if header:
        h, cols = header
        return rows, h, cols, _find_currency(rows[:h])
    # no known header (another language?): the documented column order, if the rows fit it
    if rows and len(rows[0]) >= 6:
        first_is_data = _clean_id(rows[0][0]).isdigit()
        return rows, (-1 if first_is_data else 0), {k: i for i, k in enumerate(DEFAULT_ORDER)}, None
    raise ValueError(
        "this does not look like an XTB cash operations export "
        "(expected the columns ID, Type, Time, Symbol, Comment, Amount)"
    )


# --- rows -> trades ------------------------------------------------------------------------

def parse_xtb(content: bytes, filename: str = "") -> XtbExport:
    """Parse an XTB cash operations export (CSV or XLSX). Raises ValueError for a file
    that is not one."""
    rows, h, cols, currency = _pick_table(content, filename)

    def cell(row: list, key: str):
        j = cols.get(key)
        return row[j] if j is not None and j < len(row) else None

    trades: list[XtbTrade] = []
    unsupported: list[UnsupportedRow] = []
    fee_rows: list[tuple[str, str, datetime, float]] = []  # (symbol, kind, time, amount)
    skipped = 0

    for n, row in enumerate(rows[h + 1:], start=h + 2):
        ext_id = _clean_id(cell(row, "id"))
        if not ext_id.isdigit():
            continue  # summary ("Total") and empty rows
        kind = str(cell(row, "type") or "").strip()
        symbol = str(cell(row, "symbol") or "").strip().upper()
        comment = str(cell(row, "comment") or "").strip()
        try:
            executed_at = parse_time(cell(row, "time"))
            amount = parse_number(cell(row, "amount"))
        except (TypeError, ValueError) as e:
            raise ValueError(f"row {n} (ID {ext_id}): {e}") from e

        m = _TRADE.match(comment)
        if m and symbol:
            action, direction = m.group(1).upper(), m.group(2).upper()
            quantity, price = parse_number(m.group(3)), parse_number(m.group(4))
            if direction == "SELL" or quantity <= 0 or price <= 0:
                # a short position (CFD) or a broken row: not a stock trade we can account for
                unsupported.append(UnsupportedRow(action=comment, ticker=symbol, isin="", executed_at=executed_at,
                                                  quantity=quantity, external_id=ext_id))
                continue
            trades.append(XtbTrade(
                external_id=ext_id, symbol=symbol, side="BUY" if action == "OPEN" else "SELL",
                quantity=quantity, price=price, executed_at=executed_at, amount=abs(amount),
            ))
            continue

        text = f"{kind} {comment}".lower()
        if not symbol:
            skipped += 1  # deposit, withdrawal, interest, transfer between accounts
        elif any(hint in text for hint in _DIVIDEND_HINTS):
            skipped += 1  # dividend and the tax withheld from it
        elif any(hint in text for hint in _FEE_HINTS) and amount < 0:
            fee_rows.append((symbol, kind or "Fee", executed_at, abs(amount)))
        elif any(hint in text for hint in _CASH_HINTS):
            skipped += 1  # CFD result, swap, interest
        else:
            unsupported.append(UnsupportedRow(action=kind or comment or "?", ticker=symbol, isin="",
                                              executed_at=executed_at, quantity=None, external_id=ext_id))

    # a fee of a trade (e.g. a commission, a financial transaction tax): onto that trade
    for symbol, kind, at, fee in fee_rows:
        near = [t for t in trades if t.symbol == symbol and abs((t.executed_at - at).total_seconds()) <= FEE_MATCH_SECONDS]
        if near:
            min(near, key=lambda t: abs((t.executed_at - at).total_seconds())).fees.append((kind, fee))
        else:
            skipped += 1

    return XtbExport(currency=currency, trades=trades, unsupported=unsupported, skipped=skipped)


# --- currencies ----------------------------------------------------------------------------

# exchange suffix of an XTB symbol -> the currencies its prices can be in (most likely first)
SUFFIX_CURRENCIES = {
    "US": ["USD"],
    **{s: ["EUR"] for s in ("DE", "FR", "NL", "ES", "IT", "BE", "PT", "FI", "AT", "IE")},
    "UK": ["GBX", "USD", "GBP", "EUR"],  # London: pence for shares, USD/GBP/EUR for many ETFs
    "CZ": ["CZK"],
    "PL": ["PLN"],
    "CH": ["CHF"],
    "DK": ["DKK"],
    "SE": ["SEK"],
    "NO": ["NOK"],
}
FALLBACK_CURRENCIES = ["USD", "EUR", "GBP", "GBX", "CZK", "PLN", "CHF"]
# XTB's conversion fee is 0.5 %; more than this apart means "not this currency"
RATE_TOLERANCE = math.log(1.05)


def resolve_currencies(trades: list[XtbTrade], account_currency: str, fx=None) -> tuple[dict[str, str], list[str]]:
    """
    The price currency of every symbol, and the symbols it could not be determined for.

    Candidates come from the exchange suffix. One candidate is taken as it is. Between
    several, the one whose expected conversion (CNB rates of the trade day, `fx` is an
    FxService) is closest to what XTB actually charged (Amount / quantity / price) wins;
    the account currency itself needs no rates (the ratio is ~1). Without a clear
    winner the symbol is left out rather than imported with a wrong currency.
    """
    by_symbol: dict[str, list[XtbTrade]] = {}
    for t in trades:
        by_symbol.setdefault(t.symbol, []).append(t)
    rates = _Rates(fx)

    resolved: dict[str, str] = {}
    unresolved: list[str] = []
    for symbol, rows in sorted(by_symbol.items()):
        suffix = symbol.rsplit(".", 1)[1] if "." in symbol else ""
        candidates = SUFFIX_CURRENCIES.get(suffix)
        if candidates and len(candidates) == 1:
            resolved[symbol] = candidates[0]
            continue
        candidates = candidates or [account_currency, *[c for c in FALLBACK_CURRENCIES if c != account_currency]]

        best: tuple[float, str] | None = None
        for ccy in candidates:
            errors = []
            for t in rows:
                if t.quantity * t.price <= 0 or t.amount <= 0:
                    continue
                charged = t.amount / (t.quantity * t.price)  # account currency per 1 price unit
                expected = 1.0 if ccy == account_currency else rates.cross(ccy, account_currency, t.executed_at.date())
                if expected:
                    errors.append(abs(math.log(charged / expected)))
            if errors:
                score = median(errors)
                if best is None or score < best[0]:
                    best = (score, ccy)
        if best is not None and best[0] <= RATE_TOLERANCE:
            resolved[symbol] = best[1]
        else:
            unresolved.append(symbol)
    return resolved, unresolved


class _Rates:
    """CNB cross rates for resolve_currencies. After the first failure (CNB unreachable)
    it stops asking: every further call would wait for the same download to time out."""

    def __init__(self, fx):
        self.fx = fx

    def cross(self, ccy: str, account_currency: str, d: date) -> float | None:
        """Units of the account currency for 1 unit of `ccy` on day `d`, or None."""
        if self.fx is None:
            return None
        from app.services.fx import FxDownloadFailed, FxUnavailable

        try:
            return self.fx.rate(ccy, d) / self.fx.rate(account_currency, d)
        except FxDownloadFailed:
            self.fx = None  # the CNB is unreachable - don't try again for every trade
            return None
        except FxUnavailable:  # no rate for this currency / day
            return None
