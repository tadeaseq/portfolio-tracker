from collections import defaultdict
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import DbSession
from app.models.models import BrokerAccount, BrokerType, Transaction
from app.models.tax_models import TradeDetail, TradeFx, TransactionFee
from app.services.fx import FxService, FxUnavailable, parse_cnb_year_txt, store_year
from app.services.securities import infer_isins
from app.services.tax_report import TradeRecord, compute_tax_report

router = APIRouter(prefix="/tax", tags=["tax"])


def get_fx_service(db: DbSession) -> FxService:
    # tests replace this via app.dependency_overrides
    return FxService(db)


def load_trade_records(db: Session) -> tuple[list[TradeRecord], int]:
    """All stored trades (buys, sells, split halves) with their fees.
    Returns the records plus the number of rows saved before fee details
    were stored (those have no fees in the report)."""
    txs = db.query(Transaction).all()
    t212_accounts = {
        a.id for a in db.query(BrokerAccount).filter(BrokerAccount.broker_type == BrokerType.T212)
    }
    fees_by_tx: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
    for f in db.query(TransactionFee).all():
        fees_by_tx[f.transaction_id].append((f.kind, f.amount, f.currency))
    details = {d.transaction_id: d for d in db.query(TradeDetail).all()}
    broker_rates = {f.transaction_id: f.czk_per_unit for f in db.query(TradeFx).all()}
    isins = infer_isins(txs, details, t212_accounts)  # also for rows of the old version

    records = []
    legacy = 0
    for t in txs:
        if t.side not in ("BUY", "SELL", "SPLIT_OUT", "SPLIT_IN"):
            continue
        d = details.get(t.id)
        # only T212 rows can lack details (other brokers don't store any)
        if d is None and t.broker_account_id in t212_accounts and t.side in ("BUY", "SELL"):
            legacy += 1
        records.append(
            TradeRecord(
                id=t.id,
                ticker=t.ticker,
                side=t.side,
                quantity=t.quantity,
                price=t.price,
                currency=t.currency,
                executed_at=t.executed_at,
                fees=fees_by_tx.get(t.id, []),
                isin=isins.get(t.id, ""),
                account_id=t.broker_account_id,
                broker_rate=1.0 if t.currency == "CZK" else broker_rates.get(t.id),
            )
        )
    return records, legacy


def _brief(report: dict) -> dict:
    """The numbers compared between the two conversion methods."""
    s = report["summary"]
    keys = ("proceeds_czk", "gross_profit_czk", "fees_czk", "net_profit_czk", "taxable_profit_czk",
            "fx_fallback_trades")
    return {
        **{k: s[k] for k in keys},
        "years": [
            {"year": y["year"], "taxable_base": y["taxable_base"], "limit_exceeded": y["limit_exceeded"]}
            for y in report["years"]
        ],
    }


@router.get("/report")
def tax_report(
    date_from: Annotated[date, Query(description="First day of the period (sale date)")],
    date_to: Annotated[date, Query(description="Last day of the period (sale date)")],
    db: DbSession,
    fx: Annotated[FxService, Depends(get_fx_service)],
    time_test_years: Annotated[float, Query(ge=0, le=50)] = 3.0,
    value_limit: Annotated[float, Query(ge=0)] = 100_000.0,
    limit_includes_time_test_sales: Annotated[
        bool,
        Query(
            description="Count also sales exempt by the time test towards the yearly limit "
            "(strict reading, default) or only the sales that failed it (lenient)."
        ),
    ] = True,
    fx_method: Annotated[
        Literal["cnb", "broker"],
        Query(
            description="cnb = CNB daily rate (section 38), broker = the CZK amounts of the broker's "
            "own conversion. The response always also compares both."
        ),
    ] = "cnb",
):
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="Konec období je před jeho začátkem.")

    records, legacy = load_trade_records(db)
    try:
        reports = {
            method: compute_tax_report(
                records, fx.rate, date_from, date_to, time_test_years, value_limit,
                limit_includes_time_test_sales, fx_method=method,
            )
            for method in ("cnb", "broker")
        }
    except FxUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    report = reports[fx_method]
    report["comparison"] = {method: _brief(r) for method, r in reports.items()}

    if legacy:
        report["warnings"].append(
            {
                "code": "legacy_rows",
                "message": (
                    f"{legacy} obchodů z T212 bylo nahráno starší verzí bez poplatků. "
                    "Nahraj znovu původní CSV exporty – obchody se doplní a nezdvojí. "
                    "Do té doby v přehledu chybí jejich poplatky (včetně konverze měn)."
                ),
            }
        )
    if not records:
        report["warnings"].append(
            {"code": "no_data", "message": "Zatím nejsou nahrané žádné obchody."}
        )
    return report


@router.post("/fx/upload")
async def upload_fx_year(
    file: Annotated[UploadFile, File(description="CNB yearly rates (year.txt)")],
    db: DbSession,
):
    """Manual fallback when the server can't reach cnb.cz: upload the yearly file."""
    text = (await file.read()).decode("utf-8", errors="replace")
    rows = parse_cnb_year_txt(text)
    if not rows:
        raise HTTPException(status_code=422, detail="Soubor není ve formátu kurzů ČNB.")
    years = sorted({d.year for d, _, _ in rows})
    for y in years:
        store_year(db, y, [r for r in rows if r[0].year == y])
    return {"years": years, "rows": len(rows)}
