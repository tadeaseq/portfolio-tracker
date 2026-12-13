"""
"Which rows are the same security" - shared by the tax report, the open-lots
table and the position calculation, so they always agree.

infer_isins
    Rows stored by the old version of the upload have no ISIN. For a T212 row
    without one, the ISIN is taken from T212 rows of the same ticker that do
    have it (the one valid at that time, if the ISIN ever changed).
    XTB exports have no ISIN at all. An XTB symbol is the ticker plus the exchange
    (AAPL.US, VWCE.DE); it gets the ISIN of T212 rows with the same ticker AND the
    same price currency - so the same share held at both brokers is one security
    (FIFO, time test), while e.g. SAP.DE (EUR) is not mistaken for the SAP ADR (USD).

pair_splits
    A stock split comes as two rows of one account at the same moment:
    "Stock split close" (old shares out) and "Stock split open" (new shares in).
    A reverse split can change the ISIN (and even the ticker), so the two rows
    are paired by account + time first, then by security. Rows booked a moment
    apart are paired by security and the nearest time.
"""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import timedelta
from math import isclose

# the two rows of one split are booked together, at most a moment apart;
# a wider gap would mean two different splits
MAX_SPLIT_GAP = timedelta(days=7)


def infer_isins(
    txs: Iterable, details: dict, t212_accounts: set[str], xtb_accounts: set[str] = frozenset()
) -> dict[str, str]:
    """
    Transaction id -> ISIN for every row whose ISIN is known or can be inferred.

    `txs` are Transaction rows (id, ticker, currency, broker_account_id, executed_at),
    `details` maps transaction id -> TradeDetail (with .isin).
    T212 rows are inferred from T212 rows of the same ticker; XTB rows from T212 rows
    of the same ticker without the exchange suffix and the same currency.
    """
    txs = list(txs)
    known = {
        t.id: details[t.id].isin for t in txs if t.id in details and details[t.id].isin
    }

    # per ticker: (time, isin) of T212 rows that carry an ISIN, oldest first
    timeline: dict[str, list[tuple]] = defaultdict(list)
    for t in txs:
        if t.id in known and t.broker_account_id in t212_accounts:
            timeline[t.ticker].append((t.executed_at, known[t.id]))
    for points in timeline.values():
        points.sort()

    # the same per (ticker, currency), for XTB symbols
    by_currency: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    if xtb_accounts:
        for t in txs:
            if t.id in known and t.broker_account_id in t212_accounts:
                by_currency[(t.ticker, (t.currency or "").upper())].append((t.executed_at, known[t.id]))
        for points in by_currency.values():
            points.sort()

    def at_time(points: list[tuple], when) -> str:
        times = [p[0] for p in points]
        i = bisect_right(times, when) - 1
        # the ISIN valid at that time; before the first known row, the earliest one
        return points[i][1] if i >= 0 else points[0][1]

    out = dict(known)
    for t in txs:
        if t.id in out:
            continue
        if t.broker_account_id in t212_accounts:
            points = timeline.get(t.ticker)
        elif t.broker_account_id in xtb_accounts and "." in t.ticker:
            points = by_currency.get((t.ticker.rsplit(".", 1)[0], (t.currency or "").upper()))
        else:
            points = None
        if points:  # otherwise nothing to go by: the ticker stays the key
            out[t.id] = at_time(points, t.executed_at)
    return out


def default_account(t) -> str:
    return getattr(t, "account_id", None) or getattr(t, "broker_account_id", None) or ""


def pair_splits(
    trades: Iterable,
    key: Callable[[object], str],
    account: Callable[[object], str] = default_account,
) -> dict[int, tuple[str, float]]:
    """
    Pair every "split in" row with its "split out" row.

    Returns {id(split_in_row): (security key of the old shares, old quantity)}.
    Rows are grouped by (account, time); inside a group an "in" row is paired
    with an "out" row of the same security key, else of the same ticker, else -
    when exactly one of each is left - with that one (an ISIN/ticker change).
    Rows still unpaired after that (the two rows booked a moment apart) are
    paired with the nearest unpaired row of the same account and the same
    security key, else ticker, at most MAX_SPLIT_GAP apart.
    Rows that can't be paired are left out (the split is then not applied).
    """
    groups: dict[tuple, tuple[list, list]] = defaultdict(lambda: ([], []))
    for t in trades:
        if t.side == "SPLIT_OUT":
            groups[(account(t), t.executed_at)][0].append(t)
        elif t.side == "SPLIT_IN":
            groups[(account(t), t.executed_at)][1].append(t)

    same_security = (lambda o, i: key(o) == key(i), lambda o, i: o.ticker == i.ticker)
    pairs: dict[int, tuple[str, float]] = {}
    spare_outs: dict[str, list] = defaultdict(list)  # account -> unpaired "out" rows
    spare_ins: list[tuple[str, object]] = []  # (account, unpaired "in" row)
    for (acc, _), (outs, ins) in groups.items():
        outs = list(outs)
        for same in same_security:
            for i in ins:
                if id(i) in pairs:
                    continue
                for o in outs:
                    if same(o, i):
                        pairs[id(i)] = (key(o), o.quantity)
                        outs.remove(o)
                        break
        left = [i for i in ins if id(i) not in pairs]
        if len(left) == 1 and len(outs) == 1:
            pairs[id(left[0])] = (key(outs[0]), outs[0].quantity)
            continue
        spare_outs[acc].extend(outs)
        spare_ins.extend((acc, i) for i in left)

    # the two rows of one split booked a moment apart
    for acc, i in sorted(spare_ins, key=lambda p: p[1].executed_at):
        for same in same_security:
            near = [
                (abs(o.executed_at - i.executed_at), n, o)
                for n, o in enumerate(spare_outs[acc])
                if same(o, i) and abs(o.executed_at - i.executed_at) <= MAX_SPLIT_GAP
            ]
            if near:
                _, n, o = min(near)
                pairs[id(i)] = (key(o), o.quantity)
                del spare_outs[acc][n]
                break
    return pairs


def split_events(
    trades: Iterable,
    key: Callable[[object], str],
    account: Callable[[object], str] = default_account,
) -> dict[int, tuple[str, float]]:
    """
    The splits to apply: {id(split_in_row): (security key of the old shares, factor)}.

    Lots are matched across accounts (FIFO over the person's whole holding), so a
    lot's account only says where it was bought - after a cross-account sale the
    shares of an account can sit in a lot "bought" at another one. A split must
    therefore rescale ALL lots of the security, exactly once. Every account that
    holds the security reports the same split with its own rows; those reports are
    merged into one event (other account, same securities and factor, at most
    MAX_SPLIT_GAP apart).
    """
    pairs = pair_splits(trades, key, account)
    ins = sorted((t for t in trades if t.side == "SPLIT_IN" and id(t) in pairs), key=lambda t: t.executed_at)
    events: dict[int, tuple[str, float]] = {}
    # (old key, new key, factor, time, accounts that reported it)
    seen: list[tuple[str, str, float, object, set[str]]] = []
    for t in ins:
        old_key, old_qty = pairs[id(t)]
        if old_qty <= 1e-9:
            continue
        factor = t.quantity / old_qty
        new_key, acc = key(t), account(t)
        # the same split reported by ANOTHER account (one account never reports a split twice,
        # so a second report from the same account is the next split, even with the same factor)
        same = next(
            (
                e for e in reversed(seen)
                if e[0] == old_key and e[1] == new_key and isclose(e[2], factor, rel_tol=1e-3)
                and abs(t.executed_at - e[3]) <= MAX_SPLIT_GAP and acc not in e[4]
            ),
            None,
        )
        if same is not None:
            same[4].add(acc)
            continue
        seen.append((old_key, new_key, factor, t.executed_at, {acc}))
        events[id(t)] = (old_key, factor)
    return events
