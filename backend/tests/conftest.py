"""
Test setup. Tests run against the database in TEST_DATABASE_URL, e.g.

    docker run -d --rm -p 5433:5432 -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=pt_test postgres:16
    TEST_DATABASE_URL=postgresql://postgres:pw@localhost:5433/pt_test uv run pytest

The tables are DROPPED AND RECREATED before every test, so never point it at
your real database. Without TEST_DATABASE_URL a throw-away SQLite file is used,
but some checks (empty IN lists, FK cascade, advisory locks) only mean
something on Postgres and are skipped there.
"""

import os
import tempfile
from datetime import UTC, datetime

_default = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or _default

import pytest
from fastapi.testclient import TestClient

from app.api.tax import get_fx_service
from app.core.database import Base, SessionLocal, engine
from app.main import app
from app.models.models import BrokerAccount, BrokerType, User
from app.services.fx import FxService

IS_POSTGRES = engine.dialect.name == "postgresql"


def utc(*args: int) -> datetime:
    """A naive UTC datetime, the way the app stores times (utc(2026, 3, 1, 10))."""
    return datetime(*args, tzinfo=UTC).replace(tzinfo=None)
postgres_only = pytest.mark.skipif(not IS_POSTGRES, reason="needs Postgres (set TEST_DATABASE_URL)")

FAKE_RATES = {"CHF": 27.0, "EUR": 25.0, "GBP": 29.0, "USD": 22.0}


def fake_cnb_year(year: int) -> str:
    """A CNB yearly file with a constant rate on every day of the year."""
    from datetime import date, timedelta

    codes = list(FAKE_RATES)
    lines = ["Date|" + "|".join(f"1 {c}" for c in codes)]
    d = date(year, 1, 1)
    while d.year == year:
        lines.append(d.strftime("%d.%m.%Y") + "|" + "|".join(str(FAKE_RATES[c]) for c in codes))
        d += timedelta(days=1)
    return "\n".join(lines)


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


def fx_override(fetch, today=None):
    """dependency_overrides entry: an FxService with its own, properly closed session."""

    def provide():
        session = SessionLocal()
        try:
            yield FxService(session, fetch=fetch, today=today)
        finally:
            session.close()

    return provide


@pytest.fixture
def client():
    app.dependency_overrides[get_fx_service] = fx_override(fake_cnb_year)
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_account(db, broker=BrokerType.T212, name="acc") -> str:
    user = db.query(User).first()
    if user is None:
        user = User(email="test@example.com")
        db.add(user)
        db.flush()
    acc = BrokerAccount(user_id=user.id, broker_type=broker, display_name=name)
    db.add(acc)
    db.commit()
    return acc.id
