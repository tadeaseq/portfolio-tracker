from datetime import datetime
from types import SimpleNamespace as T

from app.services.securities import infer_isins


def tx(id, ticker, when, account="t212"):
    return T(id=id, ticker=ticker, executed_at=when, broker_account_id=account)


def test_isin_is_inferred_from_the_same_ticker_at_that_time():
    txs = [
        tx("old1", "XXX", datetime(2021, 1, 1)),  # no details: stored by the old version
        tx("a", "XXX", datetime(2022, 1, 1)),
        tx("b", "XXX", datetime(2025, 1, 1)),
        tx("old2", "XXX", datetime(2025, 6, 1)),
        tx("xtb", "XXX", datetime(2025, 6, 1), account="xtb"),
    ]
    details = {"a": T(isin="OLD"), "b": T(isin="NEW")}  # the ISIN changed in between
    isins = infer_isins(txs, details, {"t212"})
    assert isins["old1"] == "OLD"  # before the first known row: the earliest one
    assert isins["old2"] == "NEW"  # the one valid at that time
    assert "xtb" not in isins  # other brokers spell tickers differently
