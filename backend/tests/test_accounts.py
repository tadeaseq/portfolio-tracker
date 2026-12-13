"""Managing broker accounts: list with stats, rename, clear the imported data, delete, backup."""

import sqlite3

from conftest import IS_POSTGRES, make_account
from t212_csv import csv_bytes, row
from test_upload import sample_rows, upload

from app.models.models import (
    BrokerAccount,
    BrokerType,
    ImportRecord,
    Position,
    Transaction,
)
from app.models.tax_models import TradeDetail, TradeFx, TransactionFee, UnsupportedRow


def with_unsupported():
    return sample_rows() + [row("Spin-off", "2026-04-01 10:00:00", "AAA", "1", "0", id="X1")]


def accounts(client) -> dict:
    return {a["id"]: a for a in client.get("/portfolio/accounts").json()}


def test_list_shows_trades_and_last_import(client, db):
    acc = make_account(db)
    assert accounts(client)[acc]["trades"] == 0 and accounts(client)[acc]["last_import_at"] is None
    upload(client, acc, csv_bytes(sample_rows()))
    a = accounts(client)[acc]
    assert a["trades"] == 3 and a["last_trade_at"].startswith("2026-03-05") and a["last_import_at"]
    db.expire_all()
    log = db.query(ImportRecord).one()
    assert (log.files, log.added, log.duplicates) == ("f0.csv", 3, 0)


def test_rename(client, db):
    acc = make_account(db)
    r = client.patch(f"/portfolio/accounts/{acc}", json={"display_name": "  T212 – syn "})
    assert r.status_code == 200 and r.json()["display_name"] == "T212 – syn"
    assert client.patch(f"/portfolio/accounts/{acc}", json={"display_name": " "}).status_code == 422
    assert client.patch("/portfolio/accounts/nope", json={"display_name": "x"}).status_code == 404


def counts(db, acc):
    db.expire_all()
    return {
        "transactions": db.query(Transaction).filter(Transaction.broker_account_id == acc).count(),
        "positions": db.query(Position).filter(Position.broker_account_id == acc).count(),
        "unsupported": db.query(UnsupportedRow).filter(UnsupportedRow.broker_account_id == acc).count(),
        "imports": db.query(ImportRecord).filter(ImportRecord.broker_account_id == acc).count(),
    }


def test_clear_removes_everything_imported_and_keeps_the_account(client, db):
    acc, other = make_account(db, name="wrong"), make_account(db, name="other")
    upload(client, acc, csv_bytes(with_unsupported()))
    upload(client, other, csv_bytes(sample_rows()))
    assert counts(db, acc) == {"transactions": 3, "positions": 1, "unsupported": 1, "imports": 1}

    r = client.delete(f"/portfolio/accounts/{acc}/transactions")
    assert r.status_code == 200 and r.json() == {"removed_transactions": 3}
    assert counts(db, acc) == {"transactions": 0, "positions": 0, "unsupported": 0, "imports": 0}
    # the details went with their trades (ON DELETE CASCADE) - only the other account's are left
    assert (db.query(TradeDetail).count(), db.query(TransactionFee).count()) == (3, 3)
    assert db.get(BrokerAccount, acc) is not None
    assert counts(db, other)["transactions"] == 3

    # importing the same file again works as on a new account
    assert upload(client, acc, csv_bytes(sample_rows()))["imported_transactions"] == 3


def test_delete_account(client, db):
    acc, other = make_account(db, name="gone"), make_account(db, name="kept")
    upload(client, acc, csv_bytes(with_unsupported()))
    upload(client, other, csv_bytes(sample_rows()))
    assert client.delete(f"/portfolio/accounts/{acc}").json() == {"removed_transactions": 3}
    db.expire_all()
    assert db.get(BrokerAccount, acc) is None
    assert acc not in accounts(client) and other in accounts(client)
    assert db.query(Transaction).count() == 3 and db.query(TradeFx).count() == 0  # sample rows have no FX
    assert client.delete(f"/portfolio/accounts/{acc}").status_code == 404


def test_xtb_account_can_be_cleared_too(client, db):
    from test_xtb import SAMPLE
    from test_xtb import upload as upload_xtb

    acc = make_account(db, broker=BrokerType.XTB)
    upload_xtb(client, acc, ("x.csv", SAMPLE))
    client.delete(f"/portfolio/accounts/{acc}/transactions")
    assert counts(db, acc)["transactions"] == 0
    db.expire_all()
    assert db.query(TradeFx).count() == 0


def test_backup_download(client, db, tmp_path):
    acc = make_account(db)
    upload(client, acc, csv_bytes(sample_rows()))
    r = client.get("/portfolio/backup")
    if IS_POSTGRES:
        assert r.status_code == 501
        return
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith('attachment; filename="portfolio-')
    f = tmp_path / "backup.db"
    f.write_bytes(r.content)
    copy = sqlite3.connect(f)
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 3
