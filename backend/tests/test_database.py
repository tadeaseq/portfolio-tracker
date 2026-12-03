"""The database setup: SQLite by default (one file), anything else via DATABASE_URL."""

from sqlalchemy import text

from app.core.config import DEFAULT_DB_FILE, Settings
from app.core.database import make_engine


def test_default_is_a_sqlite_file_in_backend_data(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = Settings(_env_file=None).database_url
    assert url == f"sqlite:///{DEFAULT_DB_FILE}"
    assert DEFAULT_DB_FILE.parent.name == "data" and DEFAULT_DB_FILE.parent.parent.name == "backend"


def test_sqlite_file_gets_its_folder_and_the_right_settings(tmp_path):
    db_file = tmp_path / "nested" / "folder" / "portfolio.db"
    engine = make_engine(f"sqlite:///{db_file}")
    with engine.connect() as c:
        assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1  # FKs + ON DELETE CASCADE work
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "delete"  # one file, no -wal
        assert c.execute(text("PRAGMA busy_timeout")).scalar() == 5000
    assert db_file.exists()
    engine.dispose()


def test_sqlite_rejects_a_row_pointing_nowhere(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'fk.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
        c.execute(text("CREATE TABLE child (id INTEGER PRIMARY KEY, "
                       "parent_id INTEGER REFERENCES parent(id) ON DELETE CASCADE)"))
        c.execute(text("INSERT INTO parent VALUES (1)"))
        c.execute(text("INSERT INTO child VALUES (1, 1)"))
        c.execute(text("DELETE FROM parent WHERE id = 1"))
        assert c.execute(text("SELECT count(*) FROM child")).scalar() == 0
    engine.dispose()


def test_other_databases_are_left_alone():
    engine = make_engine("postgresql://u:p@localhost:1/x")  # nothing connects until used
    assert engine.dialect.name == "postgresql"


def test_dev_seed_is_safe_to_run_again(db):
    from app.dev_seed import T212_ACCOUNT_ID, XTB_ACCOUNT_ID, seed
    from app.models.models import BrokerAccount, Position, User

    seed()
    seed(with_xtb=True)
    seed(with_xtb=True)
    db.expire_all()
    assert db.query(User).count() == 1
    assert {a.id for a in db.query(BrokerAccount)} == {T212_ACCOUNT_ID, XTB_ACCOUNT_ID}
    assert db.query(Position).count() == 3


def test_ids_made_only_of_digits_survive_on_sqlite(db):
    """The fixed test ids of dev_seed (and ~1 in a million random ones) are all digits."""
    from app.models.models import BrokerAccount, BrokerType, User

    user_id, account_id = "11111111-1111-1111-1111-111111111111", "12345e67-8901-2345-6789-012345678901"
    db.add(User(id=user_id, email="x@example.com"))
    db.add(BrokerAccount(id=account_id, user_id=user_id, broker_type=BrokerType.T212))
    db.commit()
    db.expire_all()
    account = db.get(BrokerAccount, account_id)
    assert (account.id, account.user_id) == (account_id, user_id)
