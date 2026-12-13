import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.models.types import GUID


def utcnow() -> datetime:
    """Now in UTC as a naive datetime - what the DateTime columns store.
    (datetime.utcnow() does the same but is deprecated.)"""
    return datetime.now(UTC).replace(tzinfo=None)


def gen_uuid():
    return str(uuid.uuid4())


class BrokerType(str, enum.Enum):
    XTB = "XTB"
    T212 = "T212"
    IBKR = "IBKR"


class User(Base):
    __tablename__ = "users"

    id = Column(GUID(), primary_key=True, default=gen_uuid)
    email = Column(String, unique=True, nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)

    broker_accounts = relationship("BrokerAccount", back_populates="user")


class BrokerAccount(Base):
    """One connected broker account (e.g. this user's XTB account, or T212 account)."""

    __tablename__ = "broker_accounts"

    id = Column(GUID(), primary_key=True, default=gen_uuid)
    user_id = Column(GUID(), ForeignKey("users.id"), nullable=False)
    broker_type = Column(SqlEnum(BrokerType), nullable=False)
    display_name = Column(String, nullable=True)  # e.g. "XTB - main"
    created_at = Column(DateTime, default=utcnow)

    user = relationship("User", back_populates="broker_accounts")
    positions = relationship("Position", back_populates="broker_account")
    transactions = relationship("Transaction", back_populates="broker_account")


class Position(Base):
    """Current holding snapshot for one ticker in one broker account."""

    __tablename__ = "positions"

    id = Column(GUID(), primary_key=True, default=gen_uuid)
    broker_account_id = Column(
        GUID(), ForeignKey("broker_accounts.id"), nullable=False
    )
    ticker = Column(String, nullable=False, index=True)
    quantity = Column(Float, nullable=False)
    avg_buy_price = Column(Float, nullable=False)
    currency = Column(String, nullable=False, default="USD")
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    broker_account = relationship("BrokerAccount", back_populates="positions")


class Transaction(Base):
    """Historical buy/sell record - used for performance & tax calculations later."""

    __tablename__ = "transactions"

    id = Column(GUID(), primary_key=True, default=gen_uuid)
    broker_account_id = Column(
        GUID(), ForeignKey("broker_accounts.id"), nullable=False
    )
    ticker = Column(String, nullable=False, index=True)
    side = Column(String, nullable=False)  # "BUY" or "SELL"
    quantity = Column(Float, nullable=False)
    price = Column(Float, nullable=False)
    currency = Column(String, nullable=False, default="USD")
    fee = Column(Float, default=0.0)
    executed_at = Column(DateTime, nullable=False)

    broker_account = relationship("BrokerAccount", back_populates="transactions")


class ImportRecord(Base):
    """One upload into an account - "last import" in the UI. (A new table: create_all adds
    it to an existing database without a migration.)"""

    __tablename__ = "imports"

    id = Column(GUID(), primary_key=True, default=gen_uuid)
    broker_account_id = Column(
        GUID(), ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    imported_at = Column(DateTime, default=utcnow, nullable=False)
    files = Column(String, nullable=False)  # the uploaded file names
    added = Column(Integer, nullable=False, default=0)
    duplicates = Column(Integer, nullable=False, default=0)
