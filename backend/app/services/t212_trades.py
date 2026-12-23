"""
Parser for the Trading 212 history export ("Time (UTC)" format, but the old
"Time" header works too).

An export mixes trades with everything else on the account (interest, card
payments, dividends, deposits...). Only these rows are kept:

  Market/Limit/Stop buy        -> side "BUY"
  Market/Limit/Stop sell       -> side "SELL"
  Stock split close / open     -> side "SPLIT_OUT" / "SPLIT_IN" (the old shares
                                  disappear, the new ones appear; the pair is
                                  used to rescale open lots)

Cash rows (deposits, interest, card payments, dividends, currency conversions,
ADR fees...) are skipped on purpose: they don't change how many shares you
hold. Every OTHER row is returned as an `UnsupportedRow` - a merger, spin-off,
ticker change, share transfer or any action T212 adds later would change the
holding without the app knowing how, so the user must be warned about it.

For every kept row the broker's own trade `ID` and every fee column are read.
A fee column is any column that has a matching "Currency (<column>)" next to
it and looks like a fee/tax on the trade, e.g. "Currency conversion fee",
"Stamp duty reserve tax", "French transaction tax", "Finra fee". Each fee
keeps its own currency (they are not necessarily the price currency).
"""

import csv
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

TRADE_SIDES = ("BUY", "SELL")
SPLIT_SIDES = ("SPLIT_OUT", "SPLIT_IN")

# rows that never change a share holding (compared in lower case)
CASH_ACTIONS = {
    "deposit", "withdrawal", "interest on cash", "lending interest", "card debit", "card credit",
    "spending cashback", "cashback", "currency conversion", "adr fee", "new card cost",
}


def is_cash_action(action: str) -> bool:
    a = action.strip().lower()
    return a in CASH_ACTIONS or a.startswith("dividend")


_FEE_NAME = re.compile(r"fee|duty|transaction tax|commission|levy|\bftt\b", re.IGNORECASE)
_NOT_A_TRADE_FEE = re.compile(r"deposit|withholding|conversion from|conversion to|merchant", re.IGNORECASE)


@dataclass
class ParsedTrade:
    external_id: str  # broker's trade ID ("" if the export has none)
    ticker: str
    isin: str
    side: str  # BUY | SELL | SPLIT_OUT | SPLIT_IN
    quantity: float
    price: float  # per share, in `currency` (GBX = pence)
    currency: str
    executed_at: datetime  # naive, UTC
    fees: list[tuple[str, float, str]] = field(default_factory=list)  # (kind, amount, currency)
    # the broker's conversion: `exchange_rate` units of `currency` per 1 unit of
    # `settlement_currency` (T212 "Exchange rate" / "Currency (Total)"); None if absent
    exchange_rate: float | None = None
    settlement_currency: str = ""

    @property
    def fee_in_price_ccy(self) -> float:
        """Fees that are in the same currency as the price. Other currencies
        are never added to it (the per-fee rows keep everything exactly)."""
        return sum(a for _, a, c in self.fees if c == self.currency)


@dataclass
class UnsupportedRow:
    """A row the app can't account for, e.g. a merger or a spin-off."""

    action: str
    ticker: str
    isin: str
    executed_at: datetime | None
    quantity: float | None
    external_id: str


def _side_of(action: str) -> str | None:
    a = action.strip().lower()
    if a.startswith("stock split close"):
        return "SPLIT_OUT"
    if a.startswith("stock split open"):
        return "SPLIT_IN"
    if "buy" in a:
        return "BUY"
    if "sell" in a:
        return "SELL"
    return None


def _parse_time(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _num(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    return float(raw.replace(",", "."))


def _rate(raw: str | None) -> float | None:
    try:
        value = _num(raw)
    except ValueError:
        return None
    return value if value and value > 0 else None


def fee_columns(header: list[str]) -> list[str]:
    cols = []
    for col in header:
        if col.startswith("Currency (") or f"Currency ({col})" not in header:
            continue
        if _FEE_NAME.search(col) and not _NOT_A_TRADE_FEE.search(col):
            cols.append(col)
    return cols


def parse_t212_trades(file_path: str) -> list[ParsedTrade]:
    return parse_t212(file_path)[0]


def parse_t212(file_path: str) -> tuple[list[ParsedTrade], list[UnsupportedRow]]:
    """The trades of an export, plus the rows that affect a security but aren't understood."""
    with open(file_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        time_col = "Time (UTC)" if "Time (UTC)" in header else "Time"

        required = {"Action", time_col, "Ticker", "No. of shares", "Price / share"}
        missing = required - set(header)
        if missing:
            raise ValueError(
                f"T212 CSV is missing expected columns: {sorted(missing)}. "
                "Trading212 may have changed their export format."
            )

        fee_cols = fee_columns(header)
        trades: list[ParsedTrade] = []
        unsupported: list[UnsupportedRow] = []

        def skip(row) -> None:
            try:
                when = _parse_time(row[time_col])
            except (ValueError, KeyError):
                when = None
            try:
                qty = _num(row.get("No. of shares"))
            except ValueError:
                qty = None
            unsupported.append(
                UnsupportedRow(
                    action=(row.get("Action") or "").strip(),
                    ticker=(row.get("Ticker") or "").strip(),
                    isin=(row.get("ISIN") or "").strip(),
                    executed_at=when,
                    quantity=qty,
                    external_id=(row.get("ID") or "").strip(),
                )
            )

        for row in reader:
            action = row.get("Action") or ""
            side = _side_of(action)
            if side is None:
                if not is_cash_action(action):
                    skip(row)
                continue

            ticker = (row.get("Ticker") or "").strip()
            qty = _num(row.get("No. of shares"))
            price = _num(row.get("Price / share"))
            if not ticker or qty is None or price is None:
                skip(row)  # a trade row we can't read
                continue

            fees = []
            for col in fee_cols:
                amount = _num(row.get(col))
                if amount is None or amount == 0:
                    continue
                ccy = (row.get(f"Currency ({col})") or "").strip() or "CZK"
                fees.append((col, amount, ccy))

            try:
                executed_at = _parse_time(row[time_col])
            except (ValueError, KeyError) as e:
                raise ValueError(f"Unreadable time {row.get(time_col)!r} on a {row.get('Action')} row: {e}")

            trades.append(
                ParsedTrade(
                    external_id=(row.get("ID") or "").strip(),
                    ticker=ticker,
                    isin=(row.get("ISIN") or "").strip(),
                    side=side,
                    quantity=qty,
                    price=price,
                    currency=(row.get("Currency (Price / share)") or "").strip() or "USD",
                    executed_at=executed_at,
                    fees=fees,
                    exchange_rate=_rate(row.get("Exchange rate")),
                    settlement_currency=(row.get("Currency (Total)") or "").strip(),
                )
            )

    return trades, unsupported


# --- positions ---------------------------------------------------------------

_RANK = {"SPLIT_OUT": 0, "SPLIT_IN": 1, "BUY": 2, "SELL": 3}


def positions_from_trades(trades: list) -> dict:
    """
    Current open positions (weighted-average cost) from a trade history.
    Works on parsed trades and on stored Transaction rows alike
    (ticker, side, quantity, price, currency, executed_at).
    A split pair rescales the open position: quantity grows/shrinks by the
    split factor and the average price moves the opposite way.
    """
    from app.services.securities import pair_splits

    positions: dict[str, dict] = {}
    splits = pair_splits(trades, key=lambda t: t.ticker)

    for tx in sorted(trades, key=lambda t: (t.executed_at, _RANK.get(t.side, 2))):
        if tx.side == "SPLIT_OUT":  # handled together with its SPLIT_IN (pair_splits)
            continue
        pos = positions.setdefault(
            tx.ticker, {"quantity": 0.0, "avg_price": 0.0, "currency": tx.currency}
        )
        if tx.side == "BUY":
            total_cost = pos["quantity"] * pos["avg_price"] + tx.quantity * tx.price
            pos["quantity"] += tx.quantity
            pos["avg_price"] = total_cost / pos["quantity"] if pos["quantity"] else 0.0
        elif tx.side == "SELL":
            # never below zero: when the purchase is missing from the uploaded history, the rest
            # of the sale can't be paired (compute_open_lots and the tax report do the same)
            pos["quantity"] = max(0.0, pos["quantity"] - tx.quantity)
        elif tx.side == "SPLIT_IN":
            old_ticker, old_qty = splits.get(id(tx), (None, 0.0))
            old_pos = positions.get(old_ticker)
            if old_qty > 1e-9 and old_pos and old_pos["quantity"] > 1e-9:
                factor = tx.quantity / old_qty
                qty, avg = old_pos["quantity"] * factor, old_pos["avg_price"] / factor
                if old_ticker != tx.ticker:  # the ticker changed with the split
                    del positions[old_ticker]
                    cost = pos["quantity"] * pos["avg_price"] + qty * avg
                    qty += pos["quantity"]
                    avg = cost / qty
                pos["quantity"], pos["avg_price"] = qty, avg

    return {k: v for k, v in positions.items() if v["quantity"] > 1e-6}
