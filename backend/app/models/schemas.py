from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints


class PositionOut(BaseModel):
    ticker: str
    quantity: float
    avg_buy_price: float
    currency: str
    broker: str  # broker_type as string, resolved in the API layer

    model_config = ConfigDict(from_attributes=True)


class PortfolioSummary(BaseModel):
    """Aggregated view across all connected broker accounts for a user."""

    total_positions: int
    positions: list[PositionOut]
    # later: total_value, allocation_by_ticker, total_fees, etc.


class TransactionOut(BaseModel):
    ticker: str
    side: str
    quantity: float
    price: float
    currency: str
    fee: float
    executed_at: datetime
    broker: str

    model_config = ConfigDict(from_attributes=True)


class LotOut(BaseModel):
    """A still-open purchase lot - part of a Position broken down by when
    it was actually bought, for holding-period / tax reporting."""

    ticker: str
    broker: str
    quantity: float
    buy_price: float
    currency: str
    bought_at: datetime  # UTC
    bought_on: date  # the Czech calendar day, which the time test counts from
    held_days: int
    tax_free_from: date  # first day a sale passes the time test
    days_left: int  # until tax_free_from; 0 = passed


class CzkRatesOut(BaseModel):
    """CNB rates for converting amounts to CZK (see GET /portfolio/fx/czk)."""

    date: date  # the day the rates are from: today, or the last business day before it
    rates: dict[str, float]  # CZK per 1 unit
    missing: list[str]  # codes the CNB has no rate for


class BrokerAccountIn(BaseModel):
    """A new broker account (POST /portfolio/accounts)."""

    broker: Literal["T212", "XTB"]  # brokers with an importer
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class BrokerAccountOut(BaseModel):
    """A connected broker account - used by the UI to pick where to upload to."""

    id: str
    broker: str  # broker_type as string
    display_name: str | None = None
    trades: int = 0  # stored buy/sell rows
    last_trade_at: datetime | None = None
    last_import_at: datetime | None = None


class BrokerAccountUpdate(BaseModel):
    """PATCH /portfolio/accounts/{id}"""

    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
