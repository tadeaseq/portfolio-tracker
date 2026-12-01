from collections import defaultdict
from datetime import date

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.models import Transaction
from app.models.tax_models import TradeDetail, TransactionFee
from app.services.fx import FxService, FxUnavailable, parse_cnb_year_txt, store_year
from app.services.tax_report import TradeRecord, compute_tax_report

router = APIRouter(prefix="/tax", tags=["tax"])

# Injected by tests; the default downloads the CNB yearly file.
_fx_fetch = None


def get_fx_service(db: Session = Depends(get_db)) -> FxService:
    if _fx_fetch is not None:
        return FxService(db, fetch=_fx_fetch)
    return FxService(db)


def load_trade_records(db: Session) -> tuple[list[TradeRecord], int]:
    """All stored trades (buys, sells, split halves) with their fees.
    Returns the records plus the number of rows saved before fee details
    were stored (those have no fees in the report)."""
    txs = db.query(Transaction).all()
    fees_by_tx: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
    for f in db.query(TransactionFee).all():
        fees_by_tx[f.transaction_id].append((f.kind, f.amount, f.currency))
    detailed = {d.transaction_id for d in db.query(TradeDetail).all()}

    records = []
    legacy = 0
    for t in txs:
        if t.side not in ("BUY", "SELL", "SPLIT_OUT", "SPLIT_IN"):
            continue
        if t.id not in detailed and t.side in ("BUY", "SELL"):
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
            )
        )
    return records, legacy


@router.get("/report")
def tax_report(
    date_from: date = Query(..., description="First day of the period (sale date)"),
    date_to: date = Query(..., description="Last day of the period (sale date)"),
    time_test_years: float = Query(3.0, ge=0, le=50),
    value_limit: float = Query(100_000.0, ge=0),
    db: Session = Depends(get_db),
    fx: FxService = Depends(get_fx_service),
):
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="Konec období je před jeho začátkem.")

    records, legacy = load_trade_records(db)
    try:
        report = compute_tax_report(
            records, fx.rate, date_from, date_to, time_test_years, value_limit
        )
    except FxUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))

    if legacy:
        report["warnings"].append(
            {
                "code": "legacy_rows",
                "message": (
                    f"{legacy} obchodů bylo nahráno starší verzí bez poplatků. "
                    "Smaž je a nahraj CSV znovu, jinak v přehledu chybí jejich poplatky "
                    "(včetně konverze měn)."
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
    file: UploadFile = File(..., description="CNB yearly rates (year.txt)"),
    db: Session = Depends(get_db),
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
