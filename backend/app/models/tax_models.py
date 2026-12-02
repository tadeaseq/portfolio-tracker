"""
Extra tables for the tax report. They are all NEW tables (nothing in the
existing `transactions` / `positions` tables changes), so `create_all` at
startup creates them without any migration.

  trade_details     - 1:1 with a Transaction: the broker's own trade ID, used to
                      recognise the same trade across overlapping exports.
  transaction_fees  - every fee of a trade with its own type and currency
                      (currency conversion, stamp duty, French FTT, ...).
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


class FxRate(Base):
    __tablename__ = "fx_rates"

    rate_date = Column(Date, primary_key=True)
    currency = Column(String, primary_key=True)
    rate_czk = Column(Float, nullable=False)  # CZK for ONE unit of `currency`


class FxYearLoaded(Base):
    __tablename__ = "fx_years_loaded"

    year = Column(String, primary_key=True)
    max_date = Column(Date, nullable=True)
    loaded_at = Column(DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None))  # naive UTC
