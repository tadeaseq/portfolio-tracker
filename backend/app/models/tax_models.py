"""
Extra tables for the tax report. They are all NEW tables (nothing in the
existing `transactions` / `positions` tables changes), so `create_all` at
startup creates them without any migration.

  trade_details     - 1:1 with a Transaction: the broker's own trade ID, used to
                      recognise the same trade across overlapping exports.
  transaction_fees  - every fee of a trade with its own type and currency
                      (currency conversion, stamp duty, French FTT, ...).
  trade_fx          - the broker's own conversion of a trade (T212 "Exchange rate"
                      and the currency the trade was settled in).
  fx_rates          - CNB daily exchange rates (CZK per 1 unit of currency).
  fx_years_loaded   - which years of CNB rates were already downloaded.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, Date, DateTime, Float, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class TradeDetail(Base):
    __tablename__ = "trade_details"

    transaction_id = Column(
        UUID(as_uuid=False), ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    external_id = Column(String, nullable=True, index=True)  # T212 "ID" column (None if the export has none)
    isin = Column(String, nullable=True)


class TransactionFee(Base):
    __tablename__ = "transaction_fees"

    id = Column(UUID(as_uuid=False), primary_key=True, default=_uuid)
    transaction_id = Column(
        UUID(as_uuid=False),
        ForeignKey("transactions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind = Column(String, nullable=False)  # the CSV column name, e.g. "Currency conversion fee"
    amount = Column(Float, nullable=False)
    currency = Column(String, nullable=False)


class TradeFx(Base):
    """How the broker converted the trade: `exchange_rate` units of the price
    currency for 1 unit of `settlement_currency` (T212: Total = qty * price / rate)."""

    __tablename__ = "trade_fx"

    transaction_id = Column(
        UUID(as_uuid=False), ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    exchange_rate = Column(Float, nullable=False)
    settlement_currency = Column(String, nullable=False)

    @property
    def czk_per_unit(self) -> float | None:
        """CZK for 1 unit of the price currency, if the trade was settled in CZK."""
        if self.settlement_currency != "CZK" or not self.exchange_rate or self.exchange_rate <= 0:
            return None
        return 1 / self.exchange_rate


class UnsupportedRow(Base):
    """An export row the app doesn't understand (merger, spin-off, transfer...).
    Kept so the tax report can warn that a security may be computed wrongly."""

    __tablename__ = "unsupported_rows"

    id = Column(UUID(as_uuid=False), primary_key=True, default=_uuid)
    broker_account_id = Column(
        UUID(as_uuid=False), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_id = Column(String, nullable=True)
    action = Column(String, nullable=False)
    ticker = Column(String, nullable=True)
    isin = Column(String, nullable=True)
    executed_at = Column(DateTime, nullable=True)
    quantity = Column(Float, nullable=True)


class FxRate(Base):
    __tablename__ = "fx_rates"

    rate_date = Column(Date, primary_key=True)
    currency = Column(String, primary_key=True)
    rate_czk = Column(Float, nullable=False)  # CZK for ONE unit of `currency`


class FxUnit(Base):
    """How many units the CNB quotes a currency in (1 USD, 100 HUF, 100 JPY...).
    The GFR unified rate is rounded per this quantity."""

    __tablename__ = "fx_units"

    currency = Column(String, primary_key=True)
    quantity = Column(Float, nullable=False)


class FxYearLoaded(Base):
    __tablename__ = "fx_years_loaded"

    year = Column(String, primary_key=True)
    max_date = Column(Date, nullable=True)
    loaded_at = Column(DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None))  # naive UTC
