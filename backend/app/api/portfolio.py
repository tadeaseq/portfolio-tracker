import os
import re
import shutil
import tempfile
import threading
from collections import Counter
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile

from app.api.deps import DbSession
from app.api.tax import get_fx_service
from app.api.tax import router as tax_router
from app.models.models import BrokerAccount, BrokerType, Position, Transaction, gen_uuid
from app.models.schemas import (
    BrokerAccountOut,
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


@router.get("/lots", response_model=list[LotOut])
def get_lots(
    db: DbSession,
    method: Annotated[
        LotMethod, Query(description="Which shares count as sold first")
    ] = LotMethod.FIFO,
):
    """
    Still-open purchase lots, broken out by original buy date, computed by
    matching the buy/sell history of each security (across all broker accounts)
    with FIFO or LIFO. Each lot is labelled with the broker it was bought at.

    This powers the holding-period table: knowing WHEN each remaining
    share was bought (not just the weighted average) is what a time-based
    tax exemption test needs.
    """
    accounts = {a.id: a for a in db.query(BrokerAccount).all()}
    txs = db.query(Transaction).all()
    t212_accounts = {a.id for a in accounts.values() if a.broker_type == BrokerType.T212}
    details = {d.transaction_id: d for d in db.query(TradeDetail)}
    isin_of = infer_isins(txs, details, t212_accounts)

    # same security = same ISIN (falls back to the ticker for rows without one),
    # matched across all accounts - the same way the tax report does it
    def security(tx) -> str:
        return isin_of.get(tx.id) or tx.ticker

    out: list[LotOut] = []
    for lot in compute_open_lots(txs, method, key=security):
        account = accounts.get(lot.account_id)
        out.append(
            LotOut(
                ticker=lot.ticker,
                broker=account.broker_type.value if account else "?",
                quantity=lot.quantity,
                buy_price=lot.price,
                currency=lot.currency,
                bought_at=lot.bought_at,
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
    return CzkRatesOut(date=fx.today, rates=rates, missing=missing)


@router.get("/accounts", response_model=list[BrokerAccountOut])
def get_accounts(db: DbSession):
    """Connected broker accounts (the UI needs an id to upload a CSV to)."""
    accounts = db.query(BrokerAccount).order_by(BrokerAccount.created_at).all()
    return [
        BrokerAccountOut(id=a.id, broker=a.broker_type.value, display_name=a.display_name)
        for a in accounts
    ]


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
    account = (
        db.query(BrokerAccount).filter(BrokerAccount.id == broker_account_id).first()
    )
    if not account:
        raise HTTPException(status_code=404, detail="Broker account not found")
    if account.broker_type != BrokerType.T212:
        raise HTTPException(
            status_code=400, detail="This broker account is not a T212 account"
        )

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
    stored_unsupported = {
        _unsupported_key(u)
        for u in db.query(UnsupportedRowModel).filter(UnsupportedRowModel.broker_account_id == broker_account_id)
    }
    for name, trades, unsupported in parsed:
        for u in unsupported:
            if _unsupported_key(u) not in stored_unsupported:
                stored_unsupported.add(_unsupported_key(u))
                db.add(UnsupportedRowModel(
                    broker_account_id=broker_account_id, external_id=u.external_id or None, action=u.action,
                    ticker=u.ticker or None, isin=u.isin or None, executed_at=u.executed_at, quantity=u.quantity,
                ))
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
                "unsupported": [
                    {
                        "action": u.action,
                        "ticker": u.ticker,
                        "date": u.executed_at.date().isoformat() if u.executed_at else None,
                        "quantity": u.quantity,
                    }
                    for u in unsupported
                ],
            }
        )

    # 3) recompute positions from the account's full history
    db.flush()  # the session has autoflush off, so push the new rows first
    all_txs = (
        db.query(Transaction).filter(Transaction.broker_account_id == broker_account_id).all()
    )
    computed = positions_from_trades(all_txs)

    db.query(Position).filter(Position.broker_account_id == broker_account_id).delete()
    for ticker, pos in computed.items():
        db.add(
            Position(
                broker_account_id=broker_account_id,
                ticker=ticker,
                quantity=pos["quantity"],
                avg_buy_price=pos["avg_price"],
                currency=pos["currency"],
            )
        )

    db.commit()

    return {
        "imported_transactions": total_added,
        "duplicates_skipped": total_dupes,
        "positions": len(computed),
        "files": reports,
    }
