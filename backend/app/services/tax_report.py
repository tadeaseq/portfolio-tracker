"""
Realised-profit report for Czech tax purposes (sale of securities).

What it computes for a chosen period
  gross profit    = proceeds - purchase price of the shares that were sold
  fees            = every fee of the buys and sells involved, by type
  net profit      = gross profit - fees
  taxable profit  = net profit of the sales that are NOT exempt

Rules used (simplified; not tax advice - always check your own situation)
  * Matching: the Income Tax Act (para. 10) does not prescribe one method for
    pairing sales with purchases of the same security. FIFO is the common and
    widely accepted practice and is what this report uses; the only
    alternative some sources mention is the average price, which is not
    implemented. Shares of one security (same ISIN, ticker as a fallback) are
    matched across ALL broker accounts, because it is one person's holding.
  * Time test: a lot held for MORE than `time_test_years` (3) is exempt.
    "More than 3 years" is read as: the sale date is after the 3rd anniversary
    of the purchase date.
  * Value limit (100 000 CZK a year). Sources disagree on what is added up:
      - strict reading (default, `limit_includes_time_test_sales=True`):
        proceeds of ALL sales of the year, also those exempt by the time test;
      - lenient reading: only sales that did NOT pass the time test.
    If the sum is at or below the limit, the sales that failed the time test
    are exempt; above it, they are taxable. A warning is added whenever the
    two readings would give different results. Proceeds of sales whose
    purchase is missing from the uploaded history are always counted (their
    time-test status is unknown). The year is always evaluated as a whole,
    even if the chosen period is only part of it.
  * Expenses: purchase price plus broker/exchange fees (each fee is allocated
    to the sold shares in proportion).
  * Within a tax year, losses of taxable sales offset gains of taxable sales;
    the taxable result of a year is never below zero.
  * Dates: the broker's UTC timestamps are converted to Czech local dates
    (Europe/Prague) - they decide the tax year, the CNB rate day and the
    time test.
  * Currency, `fx_method`:
      - "cnb" (default): CNB daily rate on the day of each transaction (a
        purchase is converted with the rate of its own day, a sale with the
        rate of the sale) - section 38 of the Income Tax Act. Pass any
        `rate_fn(currency, date) -> CZK per 1 unit`.
      - "gfr": the unified yearly rate (jednotny kurz) - the engine treats it
        like "cnb"; pass a `rate_fn` that returns the unified rate of the
        date's year (an amount is converted with the rate of its own year).
      - "broker": the broker's own conversion of each trade (the CZK amount
        that was really paid / received). Whether that may be used instead of
        the CNB rate is disputed - this mode is for comparison. A trade
        without a broker CZK rate (settled in USD/EUR, or stored before the
        rate was kept) falls back to the CNB rate and is counted in
        `fx_fallback_trades`.
  * A stock split rescales all open lots of the security once, even when
    several accounts report it (the purchase date and total cost stay).
"""

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.services.securities import split_events

PRAGUE = ZoneInfo("Europe/Prague")
QTY_EPS = 1e-6  # shares; T212 quantities carry ~10 decimals

FEE_LABELS = {
    "Currency conversion fee": "Konverze měny",
    "Stamp duty reserve tax": "Kolkovné (Stamp duty)",
    "French transaction tax": "Francouzská daň z transakcí",
    "Finra fee": "Poplatek FINRA",
    "Transaction fee": "Poplatek za obchod",
    "Fees": "Poplatky",
}

_RANK = {"SPLIT_OUT": 0, "SPLIT_IN": 1, "BUY": 2, "SELL": 3}


@dataclass
class TradeRecord:
    id: str
    ticker: str
    side: str  # BUY | SELL | SPLIT_OUT | SPLIT_IN
    quantity: float
    price: float
    currency: str
    executed_at: datetime
    fees: list[tuple[str, float, str]] = field(default_factory=list)  # (kind, amount, currency)
    isin: str = ""
    account_id: str = ""
    broker_rate: float | None = None  # CZK per 1 unit of `currency` as converted by the broker

    @property
    def key(self) -> str:
        """What counts as 'the same security': the ISIN, else the ticker."""
        return self.isin or self.ticker


@dataclass
class _Lot:
    ticker: str
    buy_id: str
    bought_at: datetime
    qty: float
    orig_qty: float
    unit_price: float
    currency: str
    fees: list[tuple[str, float, str]]
    account_id: str = ""
    broker_rate: float | None = None


@dataclass
class _RawSlice:
    sale: TradeRecord
    lot: _Lot
    qty: float
    frac_sell: float  # qty / sale quantity
    frac_buy: float  # qty / lot quantity at purchase (after split scaling)
    unit_price: float  # lot price at the moment of the sale (after split scaling)


def local_date(dt: datetime) -> date:
    """Czech calendar day of a naive-UTC timestamp."""
    return dt.replace(tzinfo=UTC).astimezone(PRAGUE).date()


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb -> the day after, so the test is never granted early
        return date(d.year + years, 3, 1)


def first_exempt_day(bought: date, years: float) -> date:
    """The first day a sale passes the time test: the day AFTER the anniversary. Also used by
    the holding-period table, so it never calls shares tax-free earlier than the tax report."""
    if abs(years - round(years)) < 1e-9:
        return add_years(bought, round(years)) + timedelta(days=1)
    return bought + timedelta(days=int(years * 365.25) + 1)


def time_test_met(bought: date, sold: date, years: float) -> bool:
    return sold >= first_exempt_day(bought, years)


def fee_label(kind: str) -> str:
    return FEE_LABELS.get(kind, kind)


def _broker_rate(currency: str, trade_currency: str, rate: float | None) -> float | None:
    """CZK per 1 unit of `currency` from the broker's rate of a trade priced in `trade_currency`."""
    if rate is None:
        return None
    if currency == trade_currency:
        return rate
    if trade_currency == "GBX" and currency == "GBP":
        return rate * 100
    if trade_currency == "GBP" and currency == "GBX":
        return rate / 100
    return None  # a fee in yet another currency: no broker rate for it


def _rate_of(czk: float, amount: float) -> float | None:
    return round(czk / amount, 6) if amount else None


def _kc(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ") + " Kč"


def _r(x: float) -> float:
    return round(x + 0.0, 2)


def match_fifo(trades: list[TradeRecord]) -> tuple[list[_RawSlice], list[dict]]:
    """
    Walk the whole history in time order and pair every sale with the oldest
    open lots. Returns the pairs plus the sales that could not be fully paired
    (not enough purchases in the uploaded history).
    """
    lots: dict[str, deque[_Lot]] = defaultdict(deque)
    splits = split_events(trades, key=lambda t: t.key, account=lambda t: t.account_id)
    slices: list[_RawSlice] = []
    unmatched: list[dict] = []

    for t in sorted(trades, key=lambda t: (t.executed_at, _RANK.get(t.side, 2))):
        key = t.key
        if t.side == "BUY":
            lots[key].append(
                _Lot(
                    t.ticker, t.id, t.executed_at, t.quantity, t.quantity, t.price,
                    t.currency, list(t.fees), t.account_id, t.broker_rate,
                )
            )
        elif t.side == "SPLIT_IN" and id(t) in splits:  # one event per split (split_events)
            old_key, factor = splits[id(t)]
            moved = list(lots[old_key])  # all lots of the security, whichever account
            for lot in moved:
                lot.qty *= factor
                lot.orig_qty *= factor
                lot.unit_price /= factor
            if old_key != key:  # a reverse split can change the ISIN
                lots[old_key] = deque()
                lots[key] = deque(sorted([*lots[key], *moved], key=lambda x: x.bought_at))
        elif t.side == "SELL":
            remaining = t.quantity
            queue = lots[key]
            while remaining > QTY_EPS and queue:
                lot = queue[0]
                q = min(remaining, lot.qty)
                slices.append(
                    _RawSlice(
                        sale=t,
                        lot=lot,
                        qty=q,
                        frac_sell=q / t.quantity,
                        frac_buy=q / lot.orig_qty,
                        unit_price=lot.unit_price,
                    )
                )
                lot.qty -= q
                remaining -= q
                if lot.qty <= QTY_EPS:
                    queue.popleft()
            if remaining > QTY_EPS:
                unmatched.append(
                    {
                        "ticker": t.ticker,
                        "sold_at": t.executed_at,
                        "quantity": remaining,
                        "sale_id": t.id,
                        "proceeds_ccy": remaining * t.price,
                        "currency": t.currency,
                        "broker_rate": t.broker_rate,
                    }
                )
    return slices, unmatched


def compute_tax_report(
    trades: list[TradeRecord],
    rate_fn: Callable[[str, date], float],
    date_from: date,
    date_to: date,
    time_test_years: float = 3.0,
    value_limit: float = 100_000.0,
    limit_includes_time_test_sales: bool = True,
    fx_method: str = "cnb",
) -> dict:
    if fx_method not in ("cnb", "gfr", "broker"):
        raise ValueError(f"unknown fx_method {fx_method!r}")
    raw, unmatched = match_fifo(trades)

    years_in_period = set(range(date_from.year, date_to.year + 1))
    raw = [s for s in raw if local_date(s.sale.executed_at).year in years_in_period]
    unmatched = [u for u in unmatched if local_date(u["sold_at"]).year in years_in_period]

    fallback: set[str] = set()  # trades converted with the CNB rate in "broker" mode

    def czk(amount: float, currency: str, on: date, trade=None) -> float:
        """`trade` is (id, price currency, broker rate) of the trade the amount belongs to."""
        if fx_method == "broker" and currency != "CZK" and trade is not None:
            rate = _broker_rate(currency, trade[1], trade[2])
            if rate is not None:
                return amount * rate
            fallback.add(trade[0])
        return amount * rate_fn(currency, on)

    slices = []
    for s in raw:
        sold_on = local_date(s.sale.executed_at)
        bought_on = local_date(s.lot.bought_at)

        sale = (s.sale.id, s.sale.currency, s.sale.broker_rate)
        buy = (s.lot.buy_id, s.lot.currency, s.lot.broker_rate)
        proceeds = czk(s.qty * s.sale.price, s.sale.currency, sold_on, sale)
        cost = czk(s.qty * s.unit_price, s.lot.currency, bought_on, buy)

        fee_czk: dict[str, float] = defaultdict(float)
        for kind, amount, ccy in s.lot.fees:  # purchase fees, share of the sold part
            fee_czk[kind] += czk(amount * s.frac_buy, ccy, bought_on, buy)
        for kind, amount, ccy in s.sale.fees:  # sale fees, share of this slice
            fee_czk[kind] += czk(amount * s.frac_sell, ccy, sold_on, sale)
        fees_total = sum(fee_czk.values())

        passed = time_test_met(bought_on, sold_on, time_test_years)
        slices.append(
            {
                "sale_id": s.sale.id,
                "ticker": s.sale.ticker,
                "isin": s.sale.isin,
                "currency": s.sale.currency,
                "sale_price": s.sale.price,
                "buy_price": s.unit_price,
                "buy_currency": s.lot.currency,
                "sold_on": sold_on,
                "bought_on": bought_on,
                "quantity": s.qty,
                "held_days": (sold_on - bought_on).days,
                "time_test_met": passed,
                "proceeds": proceeds,
                "cost": cost,
                "fees": fees_total,
                "fee_breakdown": dict(fee_czk),
                "gross": proceeds - cost,
                "net": proceeds - cost - fees_total,
                "year": sold_on.year,
            }
        )

    # --- yearly value-limit test (whole years, not just the chosen period) ---
    unmatched_proceeds: dict[int, float] = defaultdict(float)
    for u in unmatched:  # sold, but the purchase is not in the history: count it, status unknown
        d = local_date(u["sold_at"])
        unmatched_proceeds[d.year] += czk(
            u["proceeds_ccy"], u["currency"], d, (u["sale_id"], u["currency"], u["broker_rate"])
        )

    years = {}
    warnings = []
    for y in sorted(years_in_period):
        ys = [s for s in slices if s["year"] == y]
        extra = unmatched_proceeds.get(y, 0.0)
        total_all = sum(s["proceeds"] for s in ys) + extra
        total_no_test = sum(s["proceeds"] for s in ys if not s["time_test_met"]) + extra
        counted = total_all if limit_includes_time_test_sales else total_no_test
        exceeded = counted > value_limit
        incomplete = extra > 0
        if (total_all > value_limit) != (total_no_test > value_limit):
            warnings.append(
                {
                    "code": "limit_interpretation",
                    "message": (
                        f"Rok {y}: výklad limitu {_kc(value_limit)} se u tebe liší. Započtení všech prodejů "
                        f"(i osvobozených časovým testem) dává {_kc(total_all)}, jen prodejů bez splněného "
                        f"časového testu {_kc(total_no_test)}. Výsledek se mění podle toho, který výklad platí – "
                        "ověř si ho u poradce."
                    ),
                }
            )
        for s in ys:
            s["uncertain"] = False
            if s["time_test_met"]:
                s["status"] = "exempt_time_test"
            elif not exceeded:
                s["status"] = "exempt_value_limit"
                s["uncertain"] = incomplete  # more sales may be missing from the history
            else:
                s["status"] = "taxable"
        taxable = [s for s in ys if s["status"] == "taxable"]
        income = sum(s["proceeds"] for s in taxable)
        expenses = sum(s["cost"] + s["fees"] for s in taxable)
        years[y] = {
            "year": y,
            "sales_proceeds_total": total_all,
            "proceeds_counted_for_limit": counted,
            "unmatched_proceeds": extra,
            "limit_exceeded": exceeded,
            "taxable_income": income,
            "taxable_expenses": expenses,
            "taxable_base_raw": income - expenses,
            "taxable_base": max(0.0, income - expenses),
            "incomplete_history": incomplete,
        }

    # --- the chosen period ---
    def in_period(s) -> bool:
        return date_from <= s["sold_on"] <= date_to

    period = [s for s in slices if in_period(s)]
    fee_totals: dict[str, float] = defaultdict(float)
    for s in period:
        for kind, v in s["fee_breakdown"].items():
            fee_totals[kind] += v

    gross = sum(s["gross"] for s in period)
    fees = sum(s["fees"] for s in period)

    taxable_raw = 0.0
    taxable_floored = 0.0
    for y in years_in_period:
        part = sum(s["net"] for s in period if s["year"] == y and s["status"] == "taxable")
        taxable_raw += part
        taxable_floored += max(0.0, part)

    def net_of(status: str) -> float:
        return sum(s["net"] for s in period if s["status"] == status)

    missing = [u for u in unmatched if date_from <= local_date(u["sold_at"]) <= date_to]
    if missing:
        tickers = sorted({u["ticker"] for u in missing})
        shown = ", ".join(tickers[:15]) + (f" a dalších {len(tickers) - 15}" if len(tickers) > 15 else "")
        warnings.append(
            {
                "code": "unmatched_sales",
                "message": (
                    f"{len(missing)} prodejů ({len(tickers)} titulů: {shown}) nemá v nahrané historii "
                    "odpovídající nákupy – chybí starší exporty od brokera. Tyto kusy v přehledu nejsou, "
                    "takže hrubý a zdanitelný zisk jsou neúplné. Jejich tržby se do limitu započítávají."
                ),
            }
        )

    if fallback:
        warnings.append(
            {
                "code": "fx_fallback",
                "message": (
                    f"U {len(fallback)} obchodů chybí v CSV převod brokera do korun (vypořádány přímo "
                    "v USD/EUR, nebo nahrány před uložením kurzu – nahraj exporty znovu). "
                    "Ty jsou přepočtené kurzem ČNB."
                ),
            }
        )

    slices_out = [
        {
            "sold_on": s["sold_on"].isoformat(),
            "ticker": s["ticker"],
            "quantity": round(s["quantity"], 6),
            "bought_on": s["bought_on"].isoformat(),
            "held_days": s["held_days"],
            "time_test_met": s["time_test_met"],
            "status": s["status"],
            "uncertain": s["uncertain"],
            "proceeds_czk": _r(s["proceeds"]),
            "cost_czk": _r(s["cost"]),
            "fees_czk": _r(s["fees"]),
            "gross_czk": _r(s["gross"]),
            "net_czk": _r(s["net"]),
            "isin": s["isin"],
            "currency": s["currency"],
            "sale_price": s["sale_price"],
            "buy_price": round(s["buy_price"], 6),
            "buy_currency": s["buy_currency"],
            # the rates the amounts were converted with (CZK per 1 unit)
            "sale_rate": _rate_of(s["proceeds"], s["quantity"] * s["sale_price"]),
            "buy_rate": _rate_of(s["cost"], s["quantity"] * s["buy_price"]),
        }
        for s in sorted(period, key=lambda s: (s["sold_on"], s["ticker"], s["bought_on"]))
    ]

    return {
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "settings": {
            "time_test_years": time_test_years,
            "value_limit_czk": value_limit,
            "fx_method": fx_method,
            "lot_method": "fifo",
            "limit_includes_time_test_sales": limit_includes_time_test_sales,
        },
        "summary": {
            "gross_profit_czk": _r(gross),
            "fees_czk": _r(fees),
            "fee_breakdown": [
                {"kind": k, "label": fee_label(k), "amount_czk": _r(v)}
                for k, v in sorted(fee_totals.items(), key=lambda kv: -kv[1])
            ],
            "net_profit_czk": _r(gross - fees),
            "taxable_profit_czk": _r(taxable_floored),
            "taxable_result_raw_czk": _r(taxable_raw),
            "exempt_time_test_net_czk": _r(net_of("exempt_time_test")),
            "exempt_value_limit_net_czk": _r(net_of("exempt_value_limit")),
            "proceeds_czk": _r(sum(s["proceeds"] for s in period)),
            "sales_count": len({s["sale_id"] for s in period}),
            "slice_count": len(period),
            "fx_fallback_trades": len(fallback),
        },
        "years": [
            {k: (_r(v) if isinstance(v, float) else v) for k, v in y.items()} for y in years.values()
        ],
        "slices": slices_out,
        "warnings": warnings,
    }
