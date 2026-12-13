from pathlib import Path

from conftest import make_account
from t212_csv import NOISE, csv_bytes, row

from app.models.models import BrokerType, Transaction
from app.models.tax_models import TradeDetail, TransactionFee

REPO_CSV = Path(__file__).parent.parent / "test_data" / "t212_export.csv"  # has no ID column


def upload(client, acc, *contents):
    files = [("file", (f"f{i}.csv", c, "text/csv")) for i, c in enumerate(contents)]
    r = client.post(f"/portfolio/upload/t212?broker_account_id={acc}", files=files)
    assert r.status_code == 200, r.text
    return r.json()


def sample_rows():
    return NOISE + [
        row("Market buy", "2026-01-05 10:00:00", "AAA", "10", "100", id="B1", conv_fee="0.5", stamp="0.1"),
        row("Market buy", "2026-02-05 10:00:00", "AAA", "5", "110", id="B2"),
        row("Market sell", "2026-03-05 10:00:00", "AAA", "4", "120", id="S1", conv_fee="0.2"),
    ]


def counts(db):
    db.expire_all()
    return db.query(Transaction).count(), db.query(TradeDetail).count(), db.query(TransactionFee).count()


def test_first_upload_into_empty_account(client, db):
    acc = make_account(db)
    r = upload(client, acc, csv_bytes(sample_rows()))
    assert r["imported_transactions"] == 3 and r["duplicates_skipped"] == 0
    assert counts(db) == (3, 3, 3)


def test_same_file_twice_in_one_request_and_again_later(client, db):
    acc = make_account(db)
    data = csv_bytes(sample_rows())
    r = upload(client, acc, data, data)
    assert r["imported_transactions"] == 3 and r["duplicates_skipped"] == 3
    assert upload(client, acc, data)["imported_transactions"] == 0
    assert counts(db) == (3, 3, 3)


def test_overlapping_files(client, db):
    acc = make_account(db)
    rows = sample_rows()
    upload(client, acc, csv_bytes(rows[:4]), csv_bytes(rows[3:]))
    assert counts(db)[0] == 3


def test_export_without_id_column_is_not_duplicated(client, db):
    acc = make_account(db)
    data = REPO_CSV.read_bytes()
    first = upload(client, acc, data, data)  # the same file twice in ONE request
    n = first["files"][0]["added"]
    assert n > 0 and first["files"][1]["added"] == 0
    assert counts(db)[0] == n
    assert upload(client, acc, data)["imported_transactions"] == 0


def test_rows_from_the_old_version_are_upgraded_not_duplicated(client, db):
    acc = make_account(db)
    data = csv_bytes(sample_rows())
    upload(client, acc, data)
    db.query(TransactionFee).delete()
    db.query(TradeDetail).delete()
    db.commit()  # = what the previous app version had stored
    r = upload(client, acc, data)
    assert r["imported_transactions"] == 0
    assert counts(db) == (3, 3, 3)


def test_deleting_transactions_cascades(client, db):  # SQLite too: foreign_keys=ON
    acc = make_account(db)
    upload(client, acc, csv_bytes(sample_rows()))
    db.query(Transaction).filter(Transaction.broker_account_id == acc).delete()
    db.commit()
    assert counts(db) == (0, 0, 0)


def test_transactions_endpoint_hides_split_rows(client, db):
    acc = make_account(db)
    rows = sample_rows() + [
        row("Stock split close", "2026-04-01 07:00:00", "AAA", "11", "10", id="X1"),
        row("Stock split open", "2026-04-01 07:00:00", "AAA", "1.1", "100", id="X2"),
    ]
    upload(client, acc, csv_bytes(rows))
    assert {t["side"] for t in client.get("/portfolio/transactions").json()} == {"BUY", "SELL"}
    pos = client.get("/portfolio").json()["positions"]
    assert abs(pos[0]["quantity"] - 1.1) < 1e-9  # 11 shares after the sale, 1:10 reverse split


def test_bad_file_imports_nothing(client, db):
    acc = make_account(db)
    r = client.post(
        f"/portfolio/upload/t212?broker_account_id={acc}",
        files=[("file", ("a.csv", csv_bytes(sample_rows()), "text/csv")), ("file", ("b.csv", b"foo,bar\n1,2\n", "text/csv"))],
    )
    assert r.status_code == 422 and "b.csv" in r.json()["detail"]
    assert counts(db)[0] == 0


def test_xtb_account_is_rejected(client, db):
    acc = make_account(db, BrokerType.XTB)
    r = client.post(f"/portfolio/upload/t212?broker_account_id={acc}", files=[("file", ("a.csv", b"x", "text/csv"))])
    assert r.status_code == 400


def make_old_rows(db):
    """Turn every stored trade into what the previous app version stored."""
    db.query(TransactionFee).delete()
    db.query(TradeDetail).delete()
    db.commit()


def test_export_without_id_also_upgrades_old_rows(client, db):
    from t212_csv import HEADER_NO_ID

    acc = make_account(db)
    data = csv_bytes(sample_rows(), header=HEADER_NO_ID)
    upload(client, acc, data)
    make_old_rows(db)
    r = upload(client, acc, data)
    assert r["imported_transactions"] == 0
    assert counts(db) == (3, 3, 3)  # details and fees are back
    report = client.get("/portfolio/tax/report?date_from=2026-01-01&date_to=2026-12-31").json()
    assert not any(w["code"] == "legacy_rows" for w in report["warnings"])


def test_old_row_matched_by_id_is_not_added_again_by_an_export_without_id(client, db):
    from t212_csv import HEADER_NO_ID

    acc = make_account(db)
    rows = sample_rows()
    upload(client, acc, csv_bytes(rows))
    make_old_rows(db)
    # one request: the export with IDs and the same trades in an export without IDs
    r = upload(client, acc, csv_bytes(rows), csv_bytes(rows, header=HEADER_NO_ID))
    assert r["imported_transactions"] == 0
    assert counts(db) == (3, 3, 3)


def test_concurrent_uploads_of_the_same_file_do_not_duplicate(client, db):
    # The duplicate check reads what is stored, then writes. Two requests at the same
    # moment (double click, two tabs) are serialized, so the second sees the first's rows.
    from concurrent.futures import ThreadPoolExecutor

    acc = make_account(db)
    content = csv_bytes(sample_rows())
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: upload(client, acc, content), range(4)))
    assert sorted(r["imported_transactions"] for r in results) == [0, 0, 0, 3]
    assert counts(db) == (3, 3, 3)
