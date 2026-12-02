"""
Property tests: hypothesis generates hundreds of random trade histories
(several securities and accounts, partial sales, splits applied to every
holder, fees in several currencies, rates changing every day) and checks
rules that must hold for ANY history - not just for examples written by hand.
"""

import os
from collections import defaultdict
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from conftest import utc
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.services.lots import LotMethod, compute_open_lots
from app.services.tax_report import TradeRecord, compute_tax_report, local_date

SECURITIES = {"S1": "USD", "S2": "EUR", "S3": "GBX"}
ACCOUNTS = ["A", "B"]
START = utc(2018, 1, 1, 9)


def rate(currency: str, d: date) -> float:
    """A different rate every day, so mixing up the buy and sale day shows."""
    n = d.toordinal()
    if currency == "CZK":
        return 1.0
    if currency == "USD":
        return 20 + (n % 37) / 10
    if currency == "EUR":
        return 24 + (n % 23) / 10
    if currency in ("GBP", "GBX"):
        gbp = 27 + (n % 19) / 10
        return gbp / 100 if currency == "GBX" else gbp
    raise KeyError(currency)


@st.composite
def fees(draw):
    out = []
    if draw(st.booleans()):
        out.append(("Currency conversion fee", draw(st.integers(1, 50)) / 2, "CZK"))
    if draw(st.booleans()):
        out.append(("Stamp duty reserve tax", draw(st.integers(1, 20)) / 4, "GBP"))
    return out


@st.composite
def histories(draw, splits=True, sell_everything=False):
    """A valid history: nobody sells more than they hold."""
    trades: list[TradeRecord] = []
    held: dict[tuple[str, str], float] = defaultdict(float)
    t = START
    for n in range(draw(st.integers(1, 30))):
        t += timedelta(days=draw(st.integers(1, 300)), minutes=draw(st.integers(0, 600)))
        sec = draw(st.sampled_from(sorted(SECURITIES)))
        acc = draw(st.sampled_from(ACCOUNTS))
        ccy = SECURITIES[sec]
        kinds = ["BUY"] + (["SELL", "SELL"] if held[(acc, sec)] > 0 else [])
        kinds += ["SPLIT"] if splits and any(held[(a, sec)] > 0 for a in ACCOUNTS) else []
        kind = draw(st.sampled_from(kinds))
        if kind == "BUY":
            qty = float(draw(st.integers(1, 200)))
            trades.append(TradeRecord(f"t{n}", sec, "BUY", qty, float(draw(st.integers(1, 900))),
                                      ccy, t, draw(fees()), sec, acc))
            held[(acc, sec)] += qty
        elif kind == "SELL":
            qty = held[(acc, sec)] * draw(st.sampled_from([0.1, 0.25, 0.5, 1.0]))
            trades.append(TradeRecord(f"t{n}", sec, "SELL", qty, float(draw(st.integers(1, 900))),
                                      ccy, t, draw(fees()), sec, acc))
            held[(acc, sec)] -= qty
        else:  # a split reaches every account that holds the security
            factor = draw(st.sampled_from([2.0, 3.0, 10.0, 0.5, 0.2]))
            for a in ACCOUNTS:
                if held[(a, sec)] > 0:
                    trades.append(TradeRecord(f"t{n}{a}o", sec, "SPLIT_OUT", held[(a, sec)], 1.0, ccy, t,
                                              [], sec, a))
                    trades.append(TradeRecord(f"t{n}{a}i", sec, "SPLIT_IN", held[(a, sec)] * factor, 1.0,
                                              ccy, t + timedelta(seconds=draw(st.integers(0, 5))), [], sec, a))
                    held[(a, sec)] *= factor
    if sell_everything:
        t += timedelta(days=1)
        for (acc, sec), qty in sorted(held.items()):
            if qty > 1e-9:
                trades.append(TradeRecord(f"end{acc}{sec}", sec, "SELL", qty, 100.0, SECURITIES[sec], t,
                                          [("Currency conversion fee", 1.0, "CZK")], sec, acc))
    return trades


def whole_report(trades, **kw):
    last = max(local_date(t.executed_at) for t in trades)
    return compute_tax_report(trades, rate, date(START.year, 1, 1), date(last.year, 12, 31), **kw)


def open_lots(trades):
    rows = [SimpleNamespace(ticker=t.ticker, side=t.side, quantity=t.quantity, price=t.price,
                            currency=t.currency, executed_at=t.executed_at, broker_account_id=t.account_id)
            for t in trades]
    return compute_open_lots(rows, LotMethod.FIFO, key=lambda r: r.ticker)


def czk(amount, currency, when):
    return amount * rate(currency, local_date(when))


# more examples locally: HYPOTHESIS_EXAMPLES=5000 uv run pytest tests/test_properties.py
PROPERTY = settings(
    max_examples=int(os.environ.get("HYPOTHESIS_EXAMPLES", "200")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@PROPERTY
@given(histories())
def test_every_sold_share_is_found_and_nothing_is_lost(trades):
    """Purchase cost is conserved: what was sold + what is still open = what was bought."""
    r = whole_report(trades)
    # a valid history never has a sale without purchases
    assert not [w for w in r["warnings"] if w["code"] == "unmatched_sales"]
    bought = sum(czk(t.quantity * t.price, t.currency, t.executed_at) for t in trades if t.side == "BUY")
    sold = sum(s["cost_czk"] for s in r["slices"])
    still_open = sum(czk(lot.quantity * lot.price, lot.currency, lot.bought_at) for lot in open_lots(trades))
    assert sold + still_open == pytest.approx(bought, rel=1e-9, abs=0.01 * len(r["slices"]) + 0.05)


@PROPERTY
@given(histories(sell_everything=True))
def test_when_everything_is_sold_every_fee_is_counted_once(trades):
    r = whole_report(trades)
    all_fees = sum(czk(amount, ccy, t.executed_at) for t in trades for _, amount, ccy in t.fees)
    assert r["summary"]["fees_czk"] == pytest.approx(all_fees, abs=0.01 * len(r["slices"]) + 0.05)
    assert open_lots(trades) == []


@PROPERTY
@given(histories(), st.data())
def test_periods_add_up(trades, data):
    whole = whole_report(trades)["summary"]
    last = max(local_date(t.executed_at) for t in trades)
    cut = data.draw(st.dates(min_value=date(START.year, 1, 1), max_value=date(last.year, 12, 30)))
    a = compute_tax_report(trades, rate, date(START.year, 1, 1), cut)["summary"]
    b = compute_tax_report(trades, rate, cut + timedelta(days=1), date(last.year, 12, 31))["summary"]
    for k in ("proceeds_czk", "gross_profit_czk", "fees_czk", "net_profit_czk"):
        assert a[k] + b[k] == pytest.approx(whole[k], abs=0.02), k


@PROPERTY
@given(histories())
def test_summary_is_consistent_with_its_parts(trades):
    r = whole_report(trades)
    s, slices = r["summary"], r["slices"]
    tol = 0.01 * len(slices) + 0.01
    assert s["gross_profit_czk"] == pytest.approx(sum(x["gross_czk"] for x in slices), abs=tol)
    assert s["net_profit_czk"] == pytest.approx(s["gross_profit_czk"] - s["fees_czk"], abs=0.02)
    assert s["taxable_profit_czk"] == pytest.approx(sum(y["taxable_base"] for y in r["years"]), abs=tol)
    assert s["taxable_profit_czk"] >= 0
    for x in slices:
        assert x["bought_on"] <= x["sold_on"]
        assert x["held_days"] == (date.fromisoformat(x["sold_on"]) - date.fromisoformat(x["bought_on"])).days
        assert (x["status"] == "exempt_time_test") == x["time_test_met"]
    for y in r["years"]:
        in_year = [x for x in slices if x["sold_on"].startswith(str(y["year"]))]
        if not y["limit_exceeded"]:
            assert all(x["status"] != "taxable" for x in in_year)
        assert y["sales_proceeds_total"] == pytest.approx(sum(x["proceeds_czk"] for x in in_year), abs=tol)


@PROPERTY
@given(histories())
def test_fifo_never_sells_a_newer_lot_while_an_older_one_is_open(trades):
    r = whole_report(trades)
    oldest_open = {}
    for lot in open_lots(trades):
        d = local_date(lot.bought_at).isoformat()
        oldest_open[lot.ticker] = min(d, oldest_open.get(lot.ticker, d))
    for x in r["slices"]:
        if x["ticker"] in oldest_open and x["sold_on"] >= oldest_open[x["ticker"]]:
            # this sale happened while that lot already existed: FIFO had to take it first
            assert x["bought_on"] <= oldest_open[x["ticker"]]


@PROPERTY
@given(histories(splits=False), st.data())
def test_a_split_does_not_change_any_money(trades, data):
    """Splitting the shares (and scaling all later trades) must leave every CZK amount unchanged."""
    before = whole_report(trades)["summary"]
    sec = data.draw(st.sampled_from(sorted({t.ticker for t in trades})))
    when = data.draw(st.sampled_from([t.executed_at for t in trades])) + timedelta(seconds=30)
    factor = data.draw(st.sampled_from([2.0, 4.0, 0.5, 0.1]))

    held: dict[str, float] = defaultdict(float)
    for t in trades:
        if t.ticker == sec and t.executed_at < when:
            held[t.account_id] += t.quantity if t.side == "BUY" else -t.quantity
    split = []
    for acc, qty in held.items():
        if qty > 1e-9:
            split.append(TradeRecord(f"so{acc}", sec, "SPLIT_OUT", qty, 1.0, SECURITIES[sec], when, [], sec, acc))
            split.append(TradeRecord(f"si{acc}", sec, "SPLIT_IN", qty * factor, 1.0, SECURITIES[sec], when, [],
                                     sec, acc))
    scaled = [
        TradeRecord(t.id, t.ticker, t.side, t.quantity * factor, t.price / factor, t.currency, t.executed_at,
                    t.fees, t.isin, t.account_id)
        if t.ticker == sec and t.executed_at > when else t
        for t in trades
    ]
    after = whole_report(scaled + split)["summary"]
    for k in ("proceeds_czk", "gross_profit_czk", "fees_czk", "net_profit_czk", "taxable_profit_czk"):
        assert after[k] == pytest.approx(before[k], rel=1e-9, abs=0.1), k


def test_each_side_is_converted_with_the_rate_of_its_own_day():
    """Buy on a day with USD 20, sell on a day with USD 25: no averaging, no swapping."""
    rates = {date(2025, 1, 6): 20.0, date(2025, 2, 3): 25.0}
    trades = [
        TradeRecord("b", "X", "BUY", 10, 100, "USD", utc(2025, 1, 6, 12), [("Currency conversion fee", 2, "USD")]),
        TradeRecord("s", "X", "SELL", 10, 100, "USD", utc(2025, 2, 3, 12), [("Currency conversion fee", 2, "USD")]),
    ]
    r = compute_tax_report(trades, lambda c, d: rates[d], date(2025, 1, 1), date(2025, 12, 31), value_limit=0)
    s = r["slices"][0]
    assert (s["cost_czk"], s["proceeds_czk"]) == (20_000, 25_000)  # same USD price, profit only from FX
    assert s["fees_czk"] == 2 * 20 + 2 * 25  # each fee at the rate of its own day
    assert r["summary"]["taxable_profit_czk"] == 5000 - 90


@PROPERTY
@given(histories())
def test_broker_method_with_cnb_rates_gives_the_cnb_result(trades):
    """If the broker had converted every trade at the CNB rate, both methods must agree exactly."""
    with_rates = [
        TradeRecord(t.id, t.ticker, t.side, t.quantity, t.price, t.currency, t.executed_at, t.fees, t.isin,
                    t.account_id, rate(t.currency, local_date(t.executed_at)))
        for t in trades
    ]
    a, b = whole_report(with_rates)["summary"], whole_report(with_rates, fx_method="broker")["summary"]
    for k in ("proceeds_czk", "gross_profit_czk", "fees_czk", "net_profit_czk", "taxable_profit_czk"):
        assert b[k] == pytest.approx(a[k], abs=0.02), k  # rounding to hellers may flip by 0.01
