"""
Lot matching: turns a chronological buy/sell transaction history into the
still-open "lots" (individual purchase batches) per ticker, using either
FIFO or LIFO to decide which shares a past sell consumed first.

This is needed for holding-period / tax-lot reporting, where the backend's
aggregated `Position` (just quantity + weighted avg price) isn't enough -
you need to know WHEN each remaining share was bought.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from app.services.securities import pair_splits


class LotMethod(str, Enum):
    FIFO = "fifo"
    LIFO = "lifo"


@dataclass
class Lot:
    ticker: str
    quantity: float
    price: float
    currency: str
    bought_at: datetime
    account_id: str = ""  # broker account the shares were bought in


def compute_open_lots(transactions: list, method: LotMethod, key=None) -> list[Lot]:
    """
    `transactions` must be objects/rows with: ticker, side ("BUY"/"SELL", plus
    "SPLIT_OUT"/"SPLIT_IN" for a stock split, which rescales the open lots),
    quantity, price, currency, executed_at and optionally broker_account_id.

    Shares are matched per security across ALL the given accounts (that is
    also how the tax report matches them, so both screens agree); each lot
    remembers the account it was bought in. `key(tx)` says what counts as the
    same security - pass an ISIN-based key; the default is the ticker.

    FIFO consumes the oldest open lot first on a sell; LIFO consumes the
    most recently opened lot first. Each lot keeps its own original
    `bought_at`, even if it's partially consumed by a later sell.
    """
    key = key or (lambda t: t.ticker)
    by_ticker: dict[str, list[Lot]] = {}
    splits = pair_splits(transactions, key=key)
    rank = {"SPLIT_OUT": 0, "SPLIT_IN": 1, "BUY": 2, "SELL": 3}

    for tx in sorted(transactions, key=lambda t: (t.executed_at, rank.get(t.side, 2))):
        k = key(tx)
        account = getattr(tx, "broker_account_id", "") or ""
        lots = by_ticker.setdefault(k, [])
        if tx.side == "SPLIT_OUT":  # handled together with its SPLIT_IN (pair_splits)
            continue
        if tx.side == "SPLIT_IN":
            old_key, old_qty = splits.get(id(tx), (None, 0.0))
            if old_qty > 1e-9:
                factor = tx.quantity / old_qty
                old_lots = by_ticker.setdefault(old_key, [])
                # each account reports its own split rows; same holding, date is kept
                moved = [lot for lot in old_lots if lot.account_id == account]
                for lot in moved:
                    lot.quantity *= factor
                    lot.price /= factor
                if old_key != k:  # a reverse split can change the ISIN
                    by_ticker[old_key] = [x for x in old_lots if x.account_id != account]
                    by_ticker[k] = sorted([*lots, *moved], key=lambda x: x.bought_at)
            continue
        if tx.side == "BUY":
            lots.append(Lot(tx.ticker, tx.quantity, tx.price, tx.currency, tx.executed_at, account))
            continue

        # SELL - consume open lots per the chosen method
        remaining = tx.quantity
        while remaining > 1e-9 and lots:
            idx = 0 if method == LotMethod.FIFO else -1
            lot = lots[idx]
            if lot.quantity <= remaining + 1e-9:
                remaining -= lot.quantity
                lots.pop(idx)
            else:
                lot.quantity -= remaining
                remaining = 0.0

    open_lots: list[Lot] = []
    for lots in by_ticker.values():
        open_lots.extend(lot for lot in lots if lot.quantity > 1e-9)
    return open_lots
