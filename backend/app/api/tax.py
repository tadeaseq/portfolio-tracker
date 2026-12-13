from collections import defaultdict
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.deps import DbSession
from app.models.models import BrokerAccount, BrokerType, Transaction
from app.models.tax_models import TradeDetail, TradeFx, TransactionFee
from app.models.tax_models import UnsupportedRow as UnsupportedRowModel
from app.services.fx import (
    FxService,
    FxUnavailable,
    parse_cnb_units,
    parse_cnb_year_txt,
    store_year,
)
from app.services.securities import infer_isins
from app.services.tax_export import build_export, export_csv, export_html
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
    xtb_accounts = {
        a.id for a in db.query(BrokerAccount).filter(BrokerAccount.broker_type == BrokerType.XTB)
    }
    fees_by_tx: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
    for f in db.query(TransactionFee).all():
        fees_by_tx[f.transaction_id].append((f.kind, f.amount, f.currency))
    details = {d.transaction_id: d for d in db.query(TradeDetail).all()}
    broker_rates = {f.transaction_id: f.czk_per_unit for f in db.query(TradeFx).all()}
    isins = infer_isins(txs, details, t212_accounts, xtb_accounts)  # also old rows and XTB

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


FxMethod = Literal["cnb", "gfr", "broker"]
METHODS: tuple[FxMethod, ...] = ("cnb", "gfr", "broker")
FX_METHOD_HELP = (
    "cnb = CNB daily rate, gfr = unified yearly rate of GFR (both section 38), broker = the CZK "
    "amounts of the broker's own conversion. The response always also compares all three."
)
STRICT_LIMIT_HELP = (
    "Count also sales exempt by the time test towards the yearly limit "
    "(strict reading, default) or only the sales that failed it (lenient)."
)


def _brief(report: dict) -> dict:
    """The numbers compared between the conversion methods."""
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


def build_report(
    db: Session,
    fx: FxService,
    date_from: date,
    date_to: date,
    time_test_years: float = 3.0,
    value_limit: float = 100_000.0,
    limit_includes_time_test_sales: bool = True,
    fx_method: FxMethod = "cnb",
) -> dict:
    """The tax report with the chosen conversion, compared with the other two."""
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="Konec období je před jeho začátkem.")

    records, legacy = load_trade_records(db)
    estimated: dict[int, int] = {}  # year -> month-ends the unified rate is based on (< 12)

    def unified(currency: str, d: date) -> float:
        rate, months = fx.unified_rate(currency, d.year)
        if months < 12:
            estimated[d.year] = min(months, estimated.get(d.year, 12))
        return rate

    rate_fns = {"cnb": fx.rate, "gfr": unified, "broker": fx.rate}  # broker falls back to CNB daily

    def compute(method: FxMethod) -> dict:
        return compute_tax_report(
            records, rate_fns[method], date_from, date_to, time_test_years, value_limit,
            limit_includes_time_test_sales, fx_method=method,
        )

    try:
        report = compute(fx_method)
    except FxUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    comparison: dict[str, dict | None] = {fx_method: _brief(report)}
    for method in METHODS:
        if method != fx_method:
            try:
                comparison[method] = _brief(compute(method))
            except FxUnavailable:
                comparison[method] = None  # e.g. no CNB data for the unified rate yet
    if comparison.get("gfr") is not None:
        comparison["gfr"]["estimated_years"] = sorted(estimated)
    report["comparison"] = comparison

    if fx_method == "gfr":
        for year, months in sorted(estimated.items()):
            report["warnings"].append(
                {
                    "code": "gfr_estimate",
                    "message": (
                        f"Jednotný kurz za rok {year} GFŘ ještě nevyhlásilo. Použit odhad z kurzů ČNB "
                        f"k posledním dnům {months} měsíců – po skončení roku se čísla mírně změní."
                    ),
                }
            )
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
    _warn_unsupported(db, report)
    if not records:
        report["warnings"].append(
            {"code": "no_data", "message": "Zatím nejsou nahrané žádné obchody."}
        )
    return report


def _warn_unsupported(db: Session, report: dict) -> None:
    """Flag securities with export rows the app can't account for (merger, spin-off...)."""
    rows = [r for r in db.query(UnsupportedRowModel).all() if r.ticker or r.isin]
    tickers = {r.ticker for r in rows if r.ticker}
    isins = {r.isin for r in rows if r.isin}
    for s in report["slices"]:
        s["unsupported"] = s["ticker"] in tickers or bool(s.get("isin")) and s["isin"] in isins
    if not rows:
        return
    by_security: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_security[r.ticker or r.isin].add(r.action or "?")
    listed = "; ".join(
        f"{sec} ({', '.join(sorted(actions))})" for sec, actions in sorted(by_security.items())
    )
    report["warnings"].append(
        {
            "code": "unsupported_rows",
            "message": (
                f"V nahraných CSV jsou řádky, které přehled neumí započítat: {listed}. "
                "Fúze, spin-off, převod akcií nebo změna tickeru mění počet kusů nebo nabývací cenu – "
                "výsledky u těchto titulů můžou být špatně, zkontroluj je ručně."
            ),
            "securities": sorted(by_security),
        }
    )


@router.get("/report")
def tax_report(
    date_from: Annotated[date, Query(description="First day of the period (sale date)")],
    date_to: Annotated[date, Query(description="Last day of the period (sale date)")],
    db: DbSession,
    fx: Annotated[FxService, Depends(get_fx_service)],
    time_test_years: Annotated[float, Query(ge=0, le=50)] = 3.0,
    value_limit: Annotated[float, Query(ge=0)] = 100_000.0,
    limit_includes_time_test_sales: Annotated[bool, Query(description=STRICT_LIMIT_HELP)] = True,
    fx_method: Annotated[FxMethod, Query(description=FX_METHOD_HELP)] = "cnb",
):
    return build_report(
        db, fx, date_from, date_to, time_test_years, value_limit, limit_includes_time_test_sales, fx_method
    )


@router.get("/export")
def tax_export(
    year: Annotated[int, Query(ge=1990, le=2100, description="Tax year")],
    db: DbSession,
    fx: Annotated[FxService, Depends(get_fx_service)],
    fmt: Annotated[
        Literal["csv", "html"],
        Query(alias="format", description="csv (Excel, for an advisor) or html (print / save as PDF)"),
    ] = "csv",
    time_test_years: Annotated[float, Query(ge=0, le=50)] = 3.0,
    value_limit: Annotated[float, Query(ge=0)] = 100_000.0,
    limit_includes_time_test_sales: Annotated[bool, Query(description=STRICT_LIMIT_HELP)] = True,
    fx_method: Annotated[FxMethod, Query(description=FX_METHOD_HELP)] = "cnb",
):
    """Documents for the tax return of one year: annex 2 numbers (code D) and every sale."""
    report = build_report(
        db, fx, date(year, 1, 1), date(year, 12, 31), time_test_years, value_limit,
        limit_includes_time_test_sales, fx_method,
    )
    doc = build_export(report, year)
    if fmt == "csv":
        return Response(
            content=export_csv(doc).encode("utf-8-sig"),  # BOM: Excel then reads the diacritics right
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="danovy-podklad-{year}-{fx_method}.csv"'},
        )
    return HTMLResponse(export_html(doc))


@router.post("/fx/upload")
def upload_fx_year(
    file: Annotated[UploadFile, File(description="CNB yearly rates (year.txt)")],
    db: DbSession,
):
    """Manual fallback when the server can't reach cnb.cz: upload the yearly file."""
    text = file.file.read().decode("utf-8", errors="replace")
    rows = parse_cnb_year_txt(text)
    if not rows:
        raise HTTPException(status_code=422, detail="Soubor není ve formátu kurzů ČNB.")
    years = sorted({d.year for d, _, _ in rows})
    for y in years:
        store_year(db, y, [r for r in rows if r[0].year == y], parse_cnb_units(text))
    return {"years": years, "rows": len(rows)}
