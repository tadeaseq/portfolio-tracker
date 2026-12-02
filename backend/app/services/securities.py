"""
"Which rows are the same security" - shared by the tax report, the open-lots
table and the position calculation, so they always agree.

infer_isins
    Rows stored by the old version of the upload have no ISIN. For a T212 row
    without one, the ISIN is taken from T212 rows of the same ticker that do
    have it (the one valid at that time, if the ISIN ever changed).

pair_splits
    A stock split comes as two rows of one account at the same moment:
    "Stock split close" (old shares out) and "Stock split open" (new shares in).
    A reverse split can change the ISIN (and even the ticker), so the two rows
    are paired by account + time first, then by security.
"""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable


def infer_isins(txs: Iterable, details: dict, t212_accounts: set[str]) -> dict[str, str]:
    """
    Transaction id -> ISIN for every row whose ISIN is known or can be inferred.

    `txs` are Transaction rows (id, ticker, broker_account_id, executed_at),
    `details` maps transaction id -> TradeDetail (with .isin).
    Only T212 rows are inferred: other brokers use other ticker spellings.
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

    out = dict(known)
    for t in txs:
        if t.id in out or t.broker_account_id not in t212_accounts:
            continue
        points = timeline.get(t.ticker)
        if not points:
            continue  # nothing to go by: the ticker stays the key
        times = [p[0] for p in points]
        i = bisect_right(times, t.executed_at) - 1
        # the ISIN valid at that time; before the first known row, the earliest one
        out[t.id] = points[i][1] if i >= 0 else points[0][1]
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
    Rows that can't be paired are left out (the split is then not applied).
    """
    groups: dict[tuple, tuple[list, list]] = defaultdict(lambda: ([], []))
    for t in trades:
        if t.side == "SPLIT_OUT":
            groups[(account(t), t.executed_at)][0].append(t)
        elif t.side == "SPLIT_IN":
            groups[(account(t), t.executed_at)][1].append(t)

    pairs: dict[int, tuple[str, float]] = {}
    for outs, ins in groups.values():
        outs = list(outs)
        for same in (lambda o, i: key(o) == key(i), lambda o, i: o.ticker == i.ticker):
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
    return pairs
