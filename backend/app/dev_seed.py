"""
Local test data, for any database (SQLite or Postgres).

    uv run python -m app.dev_seed          # test user + T212 account (start.sh runs this)
    uv run python -m app.dev_seed --xtb    # + an XTB account with sample positions

Safe to run again: existing rows are kept, the sample XTB positions are replaced. The T212
account is only created in an empty database (or with --xtb), so one that was deleted in the
UI does not come back with the next ./start.sh.
"""

import sys

from app.core.database import Base, SessionLocal, engine
from app.models.models import BrokerAccount, BrokerType, Position, User

TEST_USER_ID = "11111111-1111-1111-1111-111111111111"
T212_ACCOUNT_ID = "22222222-2222-2222-2222-222222222222"
XTB_ACCOUNT_ID = "33333333-3333-3333-3333-333333333333"

XTB_SAMPLE_POSITIONS = [("GOOGL", 5, 168.30, "USD"), ("AMZN", 10, 205.75, "USD"), ("CDR", 30, 42.10, "EUR")]


def seed(with_xtb: bool = False) -> None:
    import app.api.portfolio  # noqa: F401 - registers every model, so create_all makes all tables

    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        first_start = db.query(User).first() is None
        if (first_start or with_xtb) and db.get(User, TEST_USER_ID) is None:
            db.add(User(id=TEST_USER_ID, email="test@example.com"))
            db.flush()
        if (first_start or with_xtb) and db.get(BrokerAccount, T212_ACCOUNT_ID) is None:
            db.add(BrokerAccount(id=T212_ACCOUNT_ID, user_id=TEST_USER_ID, broker_type=BrokerType.T212,
                                 display_name="T212 main"))
        if with_xtb:
            if db.get(BrokerAccount, XTB_ACCOUNT_ID) is None:
                db.add(BrokerAccount(id=XTB_ACCOUNT_ID, user_id=TEST_USER_ID, broker_type=BrokerType.XTB,
                                     display_name="XTB main"))
                db.flush()
            db.query(Position).filter(Position.broker_account_id == XTB_ACCOUNT_ID).delete()
            for ticker, quantity, price, currency in XTB_SAMPLE_POSITIONS:
                db.add(Position(broker_account_id=XTB_ACCOUNT_ID, ticker=ticker, quantity=quantity,
                                avg_buy_price=price, currency=currency))
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    seed(with_xtb="--xtb" in sys.argv[1:])
    print(f"Test T212 broker_account_id: {T212_ACCOUNT_ID}")
