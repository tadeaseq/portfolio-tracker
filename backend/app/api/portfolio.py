import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func
from starlette.background import BackgroundTask

from app.api.deps import DbSession
from app.api.tax import get_fx_service
from app.api.tax import router as tax_router
from app.core.database import engine
from app.models.models import (
    BrokerAccount,
    BrokerType,
    ImportRecord,
    Position,
    Transaction,
    User,
    gen_uuid,
    utcnow,
)
from app.models.schemas import (
    BrokerAccountIn,
    BrokerAccountOut,
    BrokerAccountUpdate,
    CzkRatesOut,
    LotOut,
    PortfolioSummary,
    PositionOut,
    TransactionOut,
)
from app.models.tax_models import TradeDetail, TradeFx, TransactionFee
from app.models.tax_models import UnsupportedRow as UnsupportedRowModel
from app.services.fx import FxService, FxUnavailable
from app.services.lots import LotMethod, compute_open_lots
from app.services.securities import infer_isins
from app.services.t212_trades import (
    ParsedTrade,
    UnsupportedRow,
    parse_t212,
    positions_from_trades,
)
from app.services.tax_report import PRAGUE, first_exempt_day, local_date
from app.services.xtb_import import (
    check_account_currency,
    parse_xtb,
    resolve_currencies,
)

router = APIRouter(prefix="/portfolio", tags=["portfolio"])
router.include_router(tax_router)

# One import at a time: the duplicate detection reads what is stored and then writes,
# so two uploads of overlapping files at the same moment could both add the same trade.
_import_lock = threading.Lock()


@router.get("", response_model=PortfolioSummary)
def get_portfolio(db: DbSession):
    """
    Returns the aggregated portfolio across all broker accounts.
    NOTE: for the MVP this ignores auth/user scoping - add a
    current_user dependency once login is wired up.
    """
    positions = db.query(Position).all()
    out = []
    for p in positions:
        out.append(
            PositionOut(
                ticker=p.ticker,
                quantity=p.quantity,
                avg_buy_price=p.avg_buy_price,
                currency=p.currency,
                broker=p.broker_account.broker_type.value,
            )
        )
    return PortfolioSummary(total_positions=len(out), positions=out)


@router.get("/transactions", response_model=list[TransactionOut])
def get_transactions(db: DbSession):
    """
    Raw buy/sell history across all broker accounts, newest first.
    Used by the frontend to plot buy markers on the value chart.
    """
    txs = (
        db.query(Transaction)
        .filter(Transaction.side.in_(("BUY", "SELL")))  # split rows are bookkeeping only
        .order_by(Transaction.executed_at.desc())
        .all()
    )
    return [
        TransactionOut(
            ticker=t.ticker,
            side=t.side,
            quantity=t.quantity,
            price=t.price,
            currency=t.currency,
            fee=t.fee,
            executed_at=t.executed_at,
            broker=t.broker_account.broker_type.value,
        )
        for t in txs
    ]


def today_in_prague() -> date:
    return datetime.now(UTC).astimezone(PRAGUE).date()


@router.get("/lots", response_model=list[LotOut])
def get_lots(
    db: DbSession,
    method: Annotated[
        LotMethod, Query(description="Which shares count as sold first")
    ] = LotMethod.FIFO,
    time_test_years: Annotated[
        float, Query(ge=0, le=50, description="Holding period after which a sale is tax-free")
    ] = 3.0,
):
    """
    Still-open purchase lots, broken out by original buy date, computed by
    matching the buy/sell history of each security (across all broker accounts)
    with FIFO or LIFO. Each lot is labelled with the broker it was bought at.

    This powers the holding-period table: knowing WHEN each remaining
    share was bought (not just the weighted average) is what a time-based
    tax exemption test needs. `tax_free_from` is computed by the same function
    as the tax report's time test, on Czech calendar days.
    """
    today = today_in_prague()
    accounts = {a.id: a for a in db.query(BrokerAccount).all()}
    txs = db.query(Transaction).all()
    t212_accounts = {a.id for a in accounts.values() if a.broker_type == BrokerType.T212}
    xtb_accounts = {a.id for a in accounts.values() if a.broker_type == BrokerType.XTB}
    details = {d.transaction_id: d for d in db.query(TradeDetail)}
    isin_of = infer_isins(txs, details, t212_accounts, xtb_accounts)

    # same security = same ISIN (falls back to the ticker for rows without one),
    # matched across all accounts - the same way the tax report does it
    def security(tx) -> str:
        return isin_of.get(tx.id) or tx.ticker

    out: list[LotOut] = []
    for lot in compute_open_lots(txs, method, key=security):
        account = accounts.get(lot.account_id)
        bought_on = local_date(lot.bought_at)
        tax_free_from = first_exempt_day(bought_on, time_test_years)
        out.append(
            LotOut(
                ticker=lot.ticker,
                broker=account.broker_type.value if account else "?",
                quantity=lot.quantity,
                buy_price=lot.price,
                currency=lot.currency,
                bought_at=lot.bought_at,
                bought_on=bought_on,
                held_days=(today - bought_on).days,
                tax_free_from=tax_free_from,
                days_left=max(0, (tax_free_from - today).days),
            )
        )
    return out


@router.get("/fx/czk", response_model=CzkRatesOut)
def czk_rates(
    fx: Annotated[FxService, Depends(get_fx_service)],
    currencies: Annotated[str, Query(description="Comma-separated currency codes, e.g. USD,EUR")] = "",
):
    """
    CZK per 1 unit of each currency: the CNB rate of today, or of the last business day
    before it (the CNB publishes around 14:30). The overview uses it to show the cost
    basis of positions in different currencies as one CZK total. Codes the CNB does not
    publish are listed under `missing`; 503 when the rates cannot be downloaded at all.
    """
    codes = sorted({c.strip().upper() for c in currencies.split(",") if c.strip()})
    if len(codes) > 50 or any(not re.fullmatch(r"[A-Z]{3}", c) for c in codes):
        raise HTTPException(status_code=422, detail="currencies: up to 50 three-letter codes, e.g. USD,EUR")
    try:
        rates, missing = fx.rates_on(codes, fx.today)
    except FxUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    return CzkRatesOut(date=fx.newest_day(fx.today), rates=rates, missing=missing)


def _account_out(db, a: BrokerAccount) -> BrokerAccountOut:
    trades, last_trade = (
        db.query(func.count(Transaction.id), func.max(Transaction.executed_at))
        .filter(Transaction.broker_account_id == a.id, Transaction.side.in_(("BUY", "SELL")))
        .one()
    )
    last_import = db.query(func.max(ImportRecord.imported_at)).filter(ImportRecord.broker_account_id == a.id).scalar()
    return BrokerAccountOut(
        id=a.id, broker=a.broker_type.value, display_name=a.display_name,
        trades=trades, last_trade_at=last_trade, last_import_at=last_import,
    )


@router.get("/accounts", response_model=list[BrokerAccountOut])
def get_accounts(db: DbSession):
    """Connected broker accounts, with how many trades they hold and when they were last
    imported into (the UI needs an id to upload to)."""
    accounts = db.query(BrokerAccount).order_by(BrokerAccount.created_at).all()
    return [_account_out(db, a) for a in accounts]


def _account_or_404(db, account_id: str) -> BrokerAccount:
    try:
        # Postgres refuses to compare a UUID column with anything else (an error, not "no row")
        account = db.get(BrokerAccount, str(uuid.UUID(account_id)))
    except ValueError:
        account = None
    if account is None:
        raise HTTPException(status_code=404, detail="Broker account not found")
    return account


@router.patch("/accounts/{account_id}", response_model=BrokerAccountOut)
def rename_account(account_id: str, body: BrokerAccountUpdate, db: DbSession):
    account = _account_or_404(db, account_id)
    account.display_name = body.display_name
    db.commit()
    return _account_out(db, account)


def _clear_account(db, account_id: str) -> int:
    """Remove everything imported into an account. Returns how many trades went.
    Call it with _import_lock held until the commit: an import starting before it would still
    see the old trades and skip its own as duplicates of them."""
    # fee details, FX and trade IDs go with their transaction (ON DELETE CASCADE)
    n = db.query(Transaction).filter(Transaction.broker_account_id == account_id).delete(synchronize_session=False)
    for model in (Position, UnsupportedRowModel, ImportRecord):
        db.query(model).filter(model.broker_account_id == account_id).delete(synchronize_session=False)
    return n


@router.delete("/accounts/{account_id}/transactions")
def clear_account(account_id: str, db: DbSession):
    """
    Forget everything imported into an account (trades, positions, warnings), keeping the
    account - e.g. after importing a file into the wrong one. Import the right files again
    afterwards. (deploy/backup.sh keeps nightly copies of the database, and GET
    /portfolio/backup downloads one, if you want to be able to go back.)
    """
    with _import_lock:
        account = _account_or_404(db, account_id)
        removed = _clear_account(db, account.id)
        db.commit()
    return {"removed_transactions": removed}


@router.delete("/accounts/{account_id}")
def delete_account(account_id: str, db: DbSession):
    """Delete an account with everything imported into it."""
    with _import_lock:
        account = _account_or_404(db, account_id)
        removed = _clear_account(db, account.id)
        db.delete(account)
        db.commit()
    return {"removed_transactions": removed}


@router.get("/backup")
def download_backup():
    """
    The whole database as one SQLite file - a consistent copy, taken while the app runs.
    Keep it somewhere safe; deploy/restore.sh puts it back (or point DATABASE_URL at it).
    """
    url = engine.url
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise HTTPException(status_code=501, detail="Only for the SQLite database - back up Postgres with pg_dump.")
    fd, path = tempfile.mkstemp(prefix="portfolio-backup-", suffix=".db")
    os.close(fd)
    try:
        # as_uri() escapes characters that mean something in a URI (%, #, ?)
        source = Path(url.database).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source, uri=True, timeout=30)) as src, closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
    except Exception:
        os.unlink(path)
        raise
    name = f"portfolio-{utcnow():%Y%m%d-%H%M%S}.db"
    return FileResponse(path, filename=name, media_type="application/vnd.sqlite3",
                        background=BackgroundTask(os.unlink, path))


@router.post("/accounts", response_model=BrokerAccountOut, status_code=201)
def create_account(body: BrokerAccountIn, db: DbSession):
    """
    Add a broker account to import into - e.g. an XTB account, or a second T212 account
    (one for your child). Each XTB currency account (CZK / EUR / USD) is its own account.
    The app has one user so far: the account belongs to it.
    """
    user = db.query(User).order_by(User.created_at).first()
    if user is None:
        user = User(email="owner@localhost")
        db.add(user)
        db.flush()
    acc = BrokerAccount(user_id=user.id, broker_type=BrokerType(body.broker), display_name=body.display_name)
    db.add(acc)
    db.commit()
    return _account_out(db, acc)


def _get_account(db, broker_account_id: str, broker: BrokerType) -> BrokerAccount:
    account = _account_or_404(db, broker_account_id)
    if account.broker_type != broker:
        raise HTTPException(status_code=400, detail=f"This broker account is not a {broker.value} account")
    return account


def _store_unsupported(db, broker_account_id: str, rows: list[UnsupportedRow]) -> None:
    """Keep rows the app can't account for (once each), for the warnings in the tax report."""
    stored = {
        _unsupported_key(u)
        for u in db.query(UnsupportedRowModel).filter(UnsupportedRowModel.broker_account_id == broker_account_id)
    }
    for u in rows:
        if _unsupported_key(u) not in stored:
            stored.add(_unsupported_key(u))
            db.add(UnsupportedRowModel(
                broker_account_id=broker_account_id, external_id=u.external_id or None, action=u.action,
                ticker=u.ticker or None, isin=u.isin or None, executed_at=u.executed_at, quantity=u.quantity,
            ))


def _unsupported_report(rows: list[UnsupportedRow]) -> list[dict]:
    return [
        {
            "action": u.action,
            "ticker": u.ticker,
            "date": u.executed_at.date().isoformat() if u.executed_at else None,
            "quantity": u.quantity,
        }
        for u in rows
    ]


def _log_import(db, broker_account_id: str, reports: list[dict]) -> None:
    db.add(ImportRecord(
        broker_account_id=broker_account_id,
        files=", ".join(r["filename"] for r in reports)[:1000],
        added=sum(r["added"] for r in reports),
        duplicates=sum(r["duplicates"] for r in reports),
    ))


def _recompute_positions(db, broker_account_id: str) -> int:
    """Positions of an account from its full trade history. Returns how many are open."""
    db.flush()  # the session has autoflush off, so push the new rows first
    all_txs = db.query(Transaction).filter(Transaction.broker_account_id == broker_account_id).all()
    computed = positions_from_trades(all_txs)
    db.query(Position).filter(Position.broker_account_id == broker_account_id).delete()
    for ticker, pos in computed.items():
        db.add(Position(broker_account_id=broker_account_id, ticker=ticker, quantity=pos["quantity"],
                        avg_buy_price=pos["avg_price"], currency=pos["currency"]))
    return len(computed)


def _tx_key(tx) -> tuple:
    """
    Identity of a trade, used to spot duplicates across files and against
    what is already stored. Works on both parsed rows and stored Transaction
    rows (they share attribute names). Time is compared to the second and
    timezone info is dropped, which is also what the DB column keeps.
    """
    return (
        tx.ticker,
        tx.side,
        tx.executed_at.replace(microsecond=0, tzinfo=None),
        round(float(tx.quantity), 8),
        round(float(tx.price), 8),
    )


def _unsupported_key(u) -> tuple:
    """Same row = same broker ID, or (without one) same action, security, time and quantity."""
    if u.external_id:
        return ("id", u.external_id)
    return ("content", u.action, u.ticker or "", u.isin or "", u.executed_at, u.quantity)


def _dedupe_key(tx, external_id: str) -> tuple:
    """A trade's identity: the broker's own ID when there is one, otherwise its content."""
    return ("id", external_id) if external_id else ("content", _tx_key(tx))


@router.post("/upload/t212")
def upload_t212_csv(
    broker_account_id: str,
    file: Annotated[list[UploadFile], File(description="One or more Trading212 CSV exports")],
    db: DbSession,
):
    """
    Upload one or more Trading212 export CSVs (T212 caps the export size, so
    a long history usually comes in several files).

    - Every file is parsed first; if any file is bad, nothing is imported.
    - A trade is recognised by T212's own trade ID, so overlapping exports are
      safe and uploading the same file twice changes nothing. (Rows without an
      ID fall back to comparing ticker/side/time/quantity/price.)
    - Trades stored by an older version of the app (no ID, no fee details) are
      matched by content and upgraded in place instead of being duplicated.
    - Each trade keeps all its fees by type and currency (currency conversion,
      stamp duty, French FTT...), which the tax report needs.
    - Positions are then recomputed from the account's full merged history.
    - Rows that affect a security but can't be accounted for (merger, spin-off,
      transfer, unknown actions) are stored and listed per file under
      "unsupported", so the user and the tax report can warn about them.

    A plain `def`: parsing and the database work block, so FastAPI runs it in a worker
    thread instead of stalling every other request.
    """
    with _import_lock:
        return _import_t212(broker_account_id, file, db)


def _import_t212(broker_account_id: str, file: list[UploadFile], db) -> dict:
    broker_account_id = _get_account(db, broker_account_id, BrokerType.T212).id

    # 1) parse everything up front
    parsed: list[tuple[str, list[ParsedTrade], list[UnsupportedRow]]] = []
    for upload in file:
        name = upload.filename or "upload.csv"
        with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as tmp:
            shutil.copyfileobj(upload.file, tmp)
            tmp_path = tmp.name
        try:
            parsed.append((name, *parse_t212(tmp_path)))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"{name}: {e}")
        finally:
            os.unlink(tmp_path)

    # 2) what is already stored for this account
    existing = (
        db.query(Transaction).filter(Transaction.broker_account_id == broker_account_id).all()
    )
    details = {
        d.transaction_id: d
        for d in db.query(TradeDetail)
        .join(Transaction, Transaction.id == TradeDetail.transaction_id)
        .filter(Transaction.broker_account_id == broker_account_id)
    }
    known_ids = {d.external_id for d in details.values() if d.external_id}
    tx_of_id = {d.external_id: tx_id for tx_id, d in details.items() if d.external_id}
    has_fx = {
        f.transaction_id
        for f in db.query(TradeFx)
        .join(Transaction, Transaction.id == TradeFx.transaction_id)
        .filter(Transaction.broker_account_id == broker_account_id)
    }
    legacy = Counter()  # content key -> stored rows without details, still available to adopt
    legacy_rows: dict[tuple, list[Transaction]] = {}
    have_content = Counter()  # for rows that arrive without any ID
    for t in existing:
        k = _tx_key(t)
        if t.id in details:
            have_content[k] += 1
        else:
            legacy[k] += 1
            legacy_rows.setdefault(k, []).append(t)

    def add_details(tx_id: str, tr: ParsedTrade) -> None:
        # always written (also without an ID): it marks the row as "has fee details"
        db.add(
            TradeDetail(
                transaction_id=tx_id,
                external_id=tr.external_id or None,
                isin=tr.isin or None,
            )
        )
        for kind, amount, ccy in tr.fees:
            db.add(TransactionFee(transaction_id=tx_id, kind=kind, amount=amount, currency=ccy))
        add_fx(tx_id, tr)

    def add_fx(tx_id: str, tr: ParsedTrade) -> None:
        if tx_id in has_fx or tr.exchange_rate is None or not tr.settlement_currency:
            return
        db.add(TradeFx(transaction_id=tx_id, exchange_rate=tr.exchange_rate,
                       settlement_currency=tr.settlement_currency))
        has_fx.add(tx_id)

    reports = []
    total_added = 0
    total_dupes = 0
    for name, trades, unsupported in parsed:
        _store_unsupported(db, broker_account_id, unsupported)
        added = 0
        # content-keyed trades (no ID): how many copies are still missing
        wanted = Counter(_tx_key(t) for t in trades if not t.external_id)
        allowance = {k: max(0, n - have_content[k] - legacy[k]) for k, n in wanted.items()}

        for tr in trades:
            k = _tx_key(tr)
            if tr.external_id:
                if tr.external_id in known_ids:
                    if tr.external_id in tx_of_id:  # stored before the broker rate was kept
                        add_fx(tx_of_id[tr.external_id], tr)
                    continue
                if legacy[k] > 0:  # same trade stored by the old version: upgrade it
                    row = legacy_rows[k].pop()
                    legacy[k] -= 1
                    have_content[k] += 1
                    known_ids.add(tr.external_id)
                    add_details(row.id, tr)
                    continue
                known_ids.add(tr.external_id)
            else:
                if legacy[k] > 0:  # also without an ID: upgrade the old row
                    row = legacy_rows[k].pop()
                    legacy[k] -= 1
                    have_content[k] += 1
                    add_details(row.id, tr)
                    continue
                if allowance[k] <= 0:
                    continue
                allowance[k] -= 1

            row = Transaction(
                id=gen_uuid(),
                broker_account_id=broker_account_id,
                ticker=tr.ticker,
                side=tr.side,
                quantity=tr.quantity,
                price=tr.price,
                currency=tr.currency,
                fee=tr.fee_in_price_ccy,
                executed_at=tr.executed_at,
            )
            db.add(row)
            add_details(row.id, tr)
            have_content[k] += 1  # a later file of this upload may repeat it
            added += 1

        dupes = len(trades) - added
        total_added += added
        total_dupes += dupes
        reports.append(
            {
                "filename": name,
                "transactions": len(trades),
                "added": added,
                "duplicates": dupes,
                "unsupported": _unsupported_report(unsupported),
            }
        )

    # 3) recompute positions from the account's full history
    open_positions = _recompute_positions(db, broker_account_id)
    _log_import(db, broker_account_id, reports)
    db.commit()

    return {
        "imported_transactions": total_added,
        "duplicates_skipped": total_dupes,
        "positions": open_positions,
        "files": reports,
    }


@router.post("/upload/xtb")
def upload_xtb(
    broker_account_id: str,
    file: Annotated[list[UploadFile], File(description="XTB 'Cash operations' exports (CSV or XLSX)")],
    db: DbSession,
    fx: Annotated[FxService, Depends(get_fx_service)],
    currency: Annotated[
        str | None,
        Query(description="Currency of the XTB account (CZK, EUR, USD...), used when the file does not say it"),
    ] = None,
):
    """
    Upload one or more XTB exports: xStation 5 -> Account history -> Cash operations ->
    Export (CSV or XLSX). XTB has no API any more (switched off on 14 March 2025).

    - Stock/ETF purchases and sales are read from the comments ("OPEN BUY 2 @ 168.84"),
      in any platform language. Overlapping exports are safe: a trade is recognised by
      XTB's ID.
    - Amount is in the account's currency; with the price it gives XTB's own conversion,
      stored like T212's exchange rate (the tax report's "broker rate").
    - The price currency comes from the symbol (AAPL.US -> USD, SPYL.DE -> EUR) or, when
      that is ambiguous (London), from comparing XTB's conversion with CNB rates. A
      symbol whose currency can't be determined is not imported and is reported.
    - One XTB account has one currency: files of a EUR and a USD account go to two
      accounts in the app.
    """
    with _import_lock:
        return _import_xtb(broker_account_id, file, db, fx, currency)


UNKNOWN_CURRENCY = "Unknown price currency - trades not imported"


def _import_xtb(broker_account_id: str, file: list[UploadFile], db, fx: FxService, currency: str | None) -> dict:
    broker_account_id = _get_account(db, broker_account_id, BrokerType.XTB).id
    chosen = currency.strip().upper() if currency else None
    if chosen is not None and not re.fullmatch(r"[A-Z]{3}", chosen):
        raise HTTPException(status_code=422, detail="currency: a three-letter code like CZK, EUR or USD")

    # 1) parse everything up front - a bad file imports nothing
    parsed = []
    for upload in file:
        name = upload.filename or "xtb-export"
        try:
            parsed.append((name, parse_xtb(upload.file.read(), name)))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"{name}: {e}")

    # 2) the account currency: from the files (a sheet or the file name), the form, and earlier imports
    stated = {x.currency for _, x in parsed if x.currency}
    if len(stated) > 1:
        raise HTTPException(status_code=422, detail=(
            f"These files come from XTB accounts in different currencies ({', '.join(sorted(stated))}). "
            "Each currency is its own XTB account - upload them to separate accounts."))
    # an XLSX report states its account currency - that wins over the choice in the form
    account_ccy = next(iter(stated), None) or chosen
    if account_ccy is None:
        raise HTTPException(status_code=422, detail=(
            "Which currency is this XTB account in (CZK, EUR, USD)? The export does not say - "
            "choose it next to the upload button."))
    earlier = {
        f.settlement_currency
        for f in db.query(TradeFx)
        .join(Transaction, Transaction.id == TradeFx.transaction_id)
        .filter(Transaction.broker_account_id == broker_account_id)
    }
    if earlier and earlier != {account_ccy}:
        raise HTTPException(status_code=422, detail=(
            f"This account already has trades from an XTB account in {', '.join(sorted(earlier))}, "
            f"not {account_ccy}. Is it the right account?"))

    # 3) price currencies (a symbol that is already in the account keeps its currency)
    all_trades = [t for _, x in parsed for t in x.trades]
    known_ccy = {
        ticker: ccy
        for ticker, ccy in db.query(Transaction.ticker, Transaction.currency)
        .filter(Transaction.broker_account_id == broker_account_id)
        .distinct()
    }
    price_ccy, unresolved = resolve_currencies(all_trades, account_ccy, fx, known_ccy)
    if not stated:  # only chosen in the form: do the amounts agree?
        fits, better = check_account_currency(all_trades, price_ccy, account_ccy, fx)
        if not fits:
            raise HTTPException(status_code=422, detail=(
                f"The amounts in this export do not fit an XTB account in {account_ccy}"
                + (f" - they look like {better}" if better else "")
                + ". Choose the account's currency next to the upload button."))

    # 4) store what is new
    known = {
        (d.external_id, t.side)
        for d, t in db.query(TradeDetail, Transaction)
        .join(Transaction, Transaction.id == TradeDetail.transaction_id)
        .filter(Transaction.broker_account_id == broker_account_id)
        if d.external_id
    }
    reports = []
    total_added = total_dupes = 0
    for name, x in parsed:
        unsupported = list(x.unsupported)
        added = dupes = 0
        missing_ccy: dict[str, int] = {}
        for t in x.trades:
            if t.symbol not in price_ccy:
                missing_ccy[t.symbol] = missing_ccy.get(t.symbol, 0) + 1
                continue
            key = (t.external_id, t.side)
            if key in known:
                dupes += 1
                continue
            known.add(key)
            ccy = price_ccy[t.symbol]
            row = Transaction(
                id=gen_uuid(), broker_account_id=broker_account_id, ticker=t.symbol, side=t.side,
                quantity=t.quantity, price=t.price, currency=ccy, executed_at=t.executed_at,
                fee=sum(a for _, a in t.fees) if ccy == account_ccy else 0.0,
            )
            db.add(row)
            db.add(TradeDetail(transaction_id=row.id, external_id=t.external_id, isin=None))
            if t.amount > 0:
                # XTB's conversion: price-currency units per 1 unit of the account currency
                db.add(TradeFx(transaction_id=row.id, exchange_rate=t.quantity * t.price / t.amount,
                               settlement_currency=account_ccy))
            for kind, amount in t.fees:
                db.add(TransactionFee(transaction_id=row.id, kind=kind, amount=amount, currency=account_ccy))
            added += 1
        for symbol, n in sorted(missing_ccy.items()):
            first = min(t.executed_at for t in x.trades if t.symbol == symbol)
            unsupported.append(UnsupportedRow(
                action=UNKNOWN_CURRENCY, ticker=symbol, isin="", executed_at=first, quantity=float(n), external_id="",
            ))
        _store_unsupported(db, broker_account_id, unsupported)
        total_added += added
        total_dupes += dupes
        reports.append({
            "filename": name,
            "transactions": len(x.trades),
            "added": added,
            "duplicates": dupes,
            "unsupported": _unsupported_report(unsupported),
        })

    # symbols reported earlier as "unknown currency" whose trades are in now: no more warning
    db.query(UnsupportedRowModel).filter(
        UnsupportedRowModel.broker_account_id == broker_account_id,
        UnsupportedRowModel.action == UNKNOWN_CURRENCY,
        UnsupportedRowModel.ticker.in_(list(price_ccy)),
    ).delete(synchronize_session=False)

    open_positions = _recompute_positions(db, broker_account_id)
    _log_import(db, broker_account_id, reports)
    db.commit()
    return {
        "imported_transactions": total_added,
        "duplicates_skipped": total_dupes,
        "positions": open_positions,
        "currency": account_ccy,
        "unresolved_symbols": unresolved,
        "files": reports,
    }
