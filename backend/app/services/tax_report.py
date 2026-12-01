"""
Realised-profit report for Czech tax purposes (sale of securities).

What it computes for a chosen period
  gross profit    = proceeds - purchase price of the shares that were sold
  fees            = every fee of the buys and sells involved, by type
  net profit      = gross profit - fees
  taxable profit  = net profit of the sales that are NOT exempt

Rules used (simplified; not tax advice - always check your own situation)
  * Which shares a sale consumed is decided by FIFO. The tax law uses FIFO for
    securities of the same kind, so there is deliberately no LIFO here.
  * Time test: a lot held for MORE than `time_test_years` (3) is exempt.
    "More than 3 years" is read as: the sale date is after the 3rd anniversary
    of the purchase date.
  * Value limit: per calendar year, if the proceeds of all sales that did NOT
    pass the time test add up to `value_limit` (100 000 CZK) or less, those
    sales are exempt as well. If the sum is above the limit, none of them is.
    The year is always evaluated as a whole, even if the chosen period is only
    part of it.
  * Expenses: purchase price plus broker/exchange fees (each fee is allocated
    to the sold shares in proportion).
  * Within a tax year, losses of taxable sales offset gains of taxable sales;
    the taxable result of a year is never below zero.
  * Currency: CNB daily rate on the day of each transaction (a purchase is
    converted with the rate of its own day, a sale with the rate of the sale).
    Pass any `rate_fn(currency, date) -> CZK per 1 unit`.
  * Stock splits rescale the open lots (the purchase date and total cost stay).
"""

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable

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


@dataclass
class _RawSlice:
    sale: TradeRecord
    lot: _Lot
    qty: float
    frac_sell: float  # qty / sale quantity
    frac_buy: float  # qty / lot quantity at purchase (after split scaling)
    unit_price: float  # lot price at the moment of the sale (after split scaling)


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb -> the day after, so the test is never granted early
        return date(d.year + years, 3, 1)


def time_test_met(bought: date, sold: date, years: float) -> bool:
    if abs(years - round(years)) < 1e-9:
        return sold > add_years(bought, int(round(years)))
    return (sold - bought).days > years * 365.25


def fee_label(kind: str) -> str:
    return FEE_LABELS.get(kind, kind)


def _r(x: float) -> float:
    return round(x + 0.0, 2)


def match_fifo(trades: list[TradeRecord]) -> tuple[list[_RawSlice], list[dict]]:
    """
    Walk the whole history in time order and pair every sale with the oldest
    open lots. Returns the pairs plus the sales that could not be fully paired
    (not enough purchases in the uploaded history).
    """
    lots: dict[str, deque[_Lot]] = defaultdict(deque)
    pending_split: dict[str, float] = {}
    slices: list[_RawSlice] = []
    unmatched: list[dict] = []

    for t in sorted(trades, key=lambda t: (t.executed_at, _RANK.get(t.side, 2))):
        if t.side == "BUY":
            lots[t.ticker].append(
                _Lot(t.ticker, t.id, t.executed_at, t.quantity, t.quantity, t.price, t.currency, list(t.fees))
            )
        elif t.side == "SPLIT_OUT":
            pending_split[t.ticker] = t.quantity
        elif t.side == "SPLIT_IN":
            old = pending_split.pop(t.ticker, 0.0)
            if old > QTY_EPS:
                factor = t.quantity / old
                for lot in lots[t.ticker]:
                    lot.qty *= factor
                    lot.orig_qty *= factor
                    lot.unit_price /= factor
        elif t.side == "SELL":
            remaining = t.quantity
            queue = lots[t.ticker]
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
) -> dict:
    raw, unmatched = match_fifo(trades)

    years_in_period = set(range(date_from.year, date_to.year + 1))
    raw = [s for s in raw if s.sale.executed_at.year in years_in_period]

    def czk(amount: float, currency: str, on: date) -> float:
        return amount * rate_fn(currency, on)

    slices = []
    for s in raw:
        sold_on = s.sale.executed_at.date()
        bought_on = s.lot.bought_at.date()

        proceeds = czk(s.qty * s.sale.price, s.sale.currency, sold_on)
        cost = czk(s.qty * s.unit_price, s.lot.currency, bought_on)

        fee_czk: dict[str, float] = defaultdict(float)
        for kind, amount, ccy in s.lot.fees:  # purchase fees, share of the sold part
            fee_czk[kind] += czk(amount * s.frac_buy, ccy, bought_on)
        for kind, amount, ccy in s.sale.fees:  # sale fees, share of this slice
            fee_czk[kind] += czk(amount * s.frac_sell, ccy, sold_on)
        fees_total = sum(fee_czk.values())

        passed = time_test_met(bought_on, sold_on, time_test_years)
        slices.append(
            {
                "sale_id": s.sale.id,
                "ticker": s.sale.ticker,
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
    unmatched_years = {u["sold_at"].year for u in unmatched}
    years = {}
    for y in sorted(years_in_period):
        ys = [s for s in slices if s["year"] == y]
        counted = sum(s["proceeds"] for s in ys if not s["time_test_met"])
        exceeded = counted > value_limit
        for s in ys:
            if s["time_test_met"]:
                s["status"] = "exempt_time_test"
            elif not exceeded:
                s["status"] = "exempt_value_limit"
            else:
                s["status"] = "taxable"
        taxable = [s for s in ys if s["status"] == "taxable"]
        income = sum(s["proceeds"] for s in taxable)
        expenses = sum(s["cost"] + s["fees"] for s in taxable)
        years[y] = {
            "year": y,
            "sales_proceeds_total": sum(s["proceeds"] for s in ys),
            "proceeds_counted_for_limit": counted,
            "limit_exceeded": exceeded,
            "taxable_income": income,
            "taxable_expenses": expenses,
            "taxable_base_raw": income - expenses,
            "taxable_base": max(0.0, income - expenses),
            "incomplete_history": y in unmatched_years,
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

    warnings = []
    missing = [u for u in unmatched if date_from <= u["sold_at"].date() <= date_to]
    if missing:
        tickers = sorted({u["ticker"] for u in missing})
        shown = ", ".join(tickers[:15]) + (f" a dalších {len(tickers) - 15}" if len(tickers) > 15 else "")
        warnings.append(
            {
                "code": "unmatched_sales",
                "message": (
                    f"{len(missing)} prodejů ({len(tickers)} titulů: {shown}) nemá v nahrané historii "
                    "odpovídající nákupy – chybí starší exporty z T212. Tyto kusy v přehledu nejsou, "
                    "takže hrubý zisk, zdanitelný zisk i test 100 000 Kč jsou neúplné."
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
            "proceeds_czk": _r(s["proceeds"]),
            "cost_czk": _r(s["cost"]),
            "fees_czk": _r(s["fees"]),
            "gross_czk": _r(s["gross"]),
            "net_czk": _r(s["net"]),
        }
        for s in sorted(period, key=lambda s: (s["sold_on"], s["ticker"], s["bought_on"]))
    ]

    return {
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "settings": {
            "time_test_years": time_test_years,
            "value_limit_czk": value_limit,
            "fx_method": "cnb_daily",
            "lot_method": "fifo",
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
        },
        "years": [
            {k: (_r(v) if isinstance(v, float) else v) for k, v in y.items()} for y in years.values()
        ],
        "slices": slices_out,
        "warnings": warnings,
    }
