"""Builds small synthetic Trading212 exports (same header as the real one)."""

import csv
import io

HEADER = [
    "Action", "Time (UTC)", "ISIN", "Ticker", "Name", "Notes", "ID", "No. of shares",
    "Price / share", "Currency (Price / share)", "Exchange rate", "Result", "Currency (Result)",
    "Total", "Currency (Total)", "Total (Account CCY)", "Withholding tax",
    "Currency (Withholding tax)", "Charge amount", "Currency (Charge amount)", "Deposit fee",
    "Currency (Deposit fee)", "Stamp duty reserve tax", "Currency (Stamp duty reserve tax)",
    "Currency conversion from amount", "Currency (Currency conversion from amount)",
    "Currency conversion to amount", "Currency (Currency conversion to amount)",
    "Currency conversion fee", "Currency (Currency conversion fee)", "Merchant name",
    "Merchant category", "French transaction tax", "Currency (French transaction tax)",
    "Record Date",
]


def row(
    action, time, ticker, qty, price, ccy="USD", id="", isin=None, conv_fee=None, stamp=None, ftt=None,
    fx=None, settle=None,
):
    """`fx` = T212 "Exchange rate" (units of `ccy` per 1 unit of `settle`, the account currency)."""
    r = dict.fromkeys(HEADER, "")
    r.update(
        {
            "Action": action, "Time (UTC)": time, "Ticker": ticker, "ISIN": isin or f"XX{ticker}",
            "ID": id, "No. of shares": qty, "Price / share": price,
            "Currency (Price / share)": ccy,
        }
    )
    if conv_fee is not None:
        r["Currency conversion fee"] = conv_fee
        r["Currency (Currency conversion fee)"] = "CZK"
    if stamp is not None:
        r["Stamp duty reserve tax"] = stamp
        r["Currency (Stamp duty reserve tax)"] = "GBP"
    if fx is not None:
        r["Exchange rate"] = fx
        r["Currency (Total)"] = settle or "CZK"
    if ftt is not None:
        r["French transaction tax"] = ftt
        r["Currency (French transaction tax)"] = "EUR"
    return r


def csv_bytes(rows, header=HEADER) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


# a few unrelated rows every export contains
NOISE = [
    row("Deposit", "2026-01-02 10:00:00", "", "", ""),
    row("Interest on cash", "2026-01-03 10:00:00", "", "", ""),
]


# the same export without the ID column (older T212 exports look like this)
HEADER_NO_ID = [c for c in HEADER if c != "ID"]
