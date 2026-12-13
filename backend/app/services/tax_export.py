"""
Documents for the tax return of one year, built from a tax report.

Sale of securities is "other income" under section 10 of the Income Tax Act,
reported in annex no. 2 of the personal income tax return (section 2):

  table row      kind of income "Prodej cenných papírů", code D
                 column 2 income, column 3 expenses, column 4 difference
  row 207        income under section 10            (sum of column 2)
  row 208        expenses under section 10          (sum of column 3, but for a
                                                     kind of income only up to
                                                     its income)
  row 209        partial tax base (207 - 208)       (sum of the positive
                                                     differences; goes to row 40)

A loss on securities can't be offset against other kinds of section 10 income
(section 10 (4)). If the user has other section 10 income (codes A-C, E, F),
those rows must be added to 207-209 by hand - this export only knows code D.

Two formats: CSV (semicolon, decimal comma, UTF-8 with BOM - opens correctly
in a Czech Excel) for an advisor, and a stand-alone HTML page to print or save
as PDF from the browser.
"""

import csv
import io
from datetime import UTC, datetime
from html import escape

NBSP = "\u00a0"

FX_LABELS = {
    "cnb": "denní kurz ČNB ke dni obchodu (§ 38 odst. 1 ZDP)",
    "gfr": "jednotný kurz GFŘ roku obchodu (§ 38 odst. 1 ZDP)",
    "broker": "skutečné korunové částky podle převodu brokera (T212, XTB)",
}
STATUS_LABELS = {
    "taxable": "zdanitelné",
    "exempt_time_test": "osvobozeno – časový test",
    "exempt_value_limit": "osvobozeno – roční limit",
}
NOTES = [
    (
        "Řádek 209 je součet kladných rozdílů všech druhů příjmů podle § 10. Máš-li i jiné ostatní příjmy "
        "(kódy A–C, E, F), doplň je do tabulky a do řádků 207–209."
    ),
    (
        "Ztrátu z prodeje cenných papírů nelze započíst proti jiným druhům příjmů podle § 10 (§ 10 odst. 4); "
        "v řádku 208 se výdaje uvádějí jen do výše příjmů."
    ),
    (
        "Sloupec 5 (kód „z“ pro příjmy ze zdrojů v zahraničí) – zda se týká prodejů přes zahraničního "
        "brokera, ověř u poradce."
    ),
    "V přiznání se uvádějí celé koruny; zaokrouhlené hodnoty jsou matematicky zaokrouhlené přesné částky.",
    "Nákupní cena z dřívějších let je přepočtena kurzem dne (roku) nákupu, viz rozsudek NSS 2 Afs 4/2019.",
    "Orientační výpočet z nahraných exportů – nenahrazuje daňového poradce.",
]


def build_export(report: dict, year: int, generated_at: datetime | None = None) -> dict:
    """Everything the CSV and the HTML show, computed once."""
    y = next((y for y in report["years"] if y["year"] == year), None)
    income = y["taxable_income"] if y else 0.0
    expenses = y["taxable_expenses"] if y else 0.0
    settings = report["settings"]
    slices = [s for s in report["slices"] if s["sold_on"].startswith(f"{year}-")]
    exempt = [s for s in slices if s["status"] != "taxable"]
    limit = settings["value_limit_czk"]
    return {
        "year": year,
        "generated_at": (generated_at or datetime.now(UTC)).astimezone(UTC),
        "settings": [
            ("Zdaňovací období", str(year)),
            ("Přepočet měn", FX_LABELS.get(settings["fx_method"], settings["fx_method"])),
            ("Párování nákupů a prodejů", "FIFO napříč brokery podle ISIN"),
            ("Časový test", _years(settings["time_test_years"])),
            (
                "Roční limit",
                f"{_kc(limit, 0)} – "
                + ("sčítají se všechny prodeje" if settings["limit_includes_time_test_sales"]
                   else "sčítají se jen prodeje bez splněného časového testu"),
            ),
            ("Limit v roce překročen", ("ano" if y["limit_exceeded"] else "ne") if y else "–"),
        ],
        "annex": {
            "kind": "Prodej cenných papírů",
            "code": "D",
            "income": income,
            "expenses": expenses,
            "difference": income - expenses,
            "r207": income,
            "r208": min(expenses, income),
            "r209": max(0.0, income - expenses),
        },
        "exempt_proceeds": sum(s["proceeds_czk"] for s in exempt),
        "taxable": [s for s in slices if s["status"] == "taxable"],
        "exempt": exempt,
        "warnings": [w["message"] for w in report["warnings"]],
        "notes": NOTES,
    }


# --- formatting --------------------------------------------------------------

def _num(x: float | None, decimals: int = 2) -> str:
    """Czech number for a CSV cell: decimal comma, no thousands separator."""
    if x is None:
        return ""
    return f"{x:.{decimals}f}".replace(".", ",")


def _kc(x: float, decimals: int = 2) -> str:
    """Czech amount: 1 234 567,89 Kč (non-breaking spaces)."""
    text = f"{abs(x):,.{decimals}f}".replace(",", NBSP).replace(".", ",")
    return ("\u2212" if x < -0.004 else "") + text + NBSP + "Kč"


def _years(n: float) -> str:
    if n == 1:
        return "1 rok"
    if n == int(n) and 2 <= n <= 4:
        return f"{int(n)} roky"
    return f"{n:g} let".replace(".", ",")


def _round_kc(x: float) -> int:
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)  # half away from zero, not banker's rounding


SALE_COLUMNS = [
    "Datum prodeje", "Ticker", "ISIN", "Počet kusů", "Datum nákupu", "Drženo dní", "Měna",
    "Prodejní cena za kus", "Kurz prodeje (Kč)", "Příjem (Kč)",
    "Nákupní cena za kus", "Kurz nákupu (Kč)", "Nabývací cena (Kč)",
    "Poplatky (Kč)", "Výdaje celkem (Kč)", "Zisk (Kč)", "Stav", "Poznámka",
]


def _note(s: dict) -> str:
    notes = []
    if s.get("uncertain"):
        notes.append("neúplná historie – osvobození limitem nejisté")
    if s.get("unsupported"):
        notes.append("u titulu jsou neznámé řádky (fúze, spin-off…)")
    return "; ".join(notes)


def _sale_cells(s: dict) -> list[str]:
    return [
        s["sold_on"], s["ticker"], s.get("isin") or "", _num(s["quantity"], 6).rstrip("0").rstrip(","),
        s["bought_on"], str(s["held_days"]), s.get("currency") or "",
        _num(s.get("sale_price"), 4), _num(s.get("sale_rate"), 4), _num(s["proceeds_czk"]),
        _num(s.get("buy_price"), 4), _num(s.get("buy_rate"), 4), _num(s["cost_czk"]),
        _num(s["fees_czk"]), _num(s["cost_czk"] + s["fees_czk"]), _num(s["net_czk"]),
        STATUS_LABELS.get(s["status"], s["status"]), _note(s),
    ]


# --- CSV ---------------------------------------------------------------------

def export_csv(doc: dict) -> str:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    a = doc["annex"]
    w.writerow([f"Podklad pro daňové přiznání {doc['year']} – prodej cenných papírů (§ 10 ZDP)"])
    w.writerow(["Vytvořeno", doc["generated_at"].strftime("%Y-%m-%d %H:%M UTC")])
    for label, value in doc["settings"]:
        w.writerow([label, value])
    w.writerow([])

    w.writerow(["Příloha č. 2, oddíl 2 – ostatní příjmy podle § 10"])
    w.writerow(["Druh příjmu", "Kód", "Příjmy (sl. 2)", "Výdaje (sl. 3)", "Rozdíl (sl. 4)"])
    w.writerow([a["kind"], a["code"], _num(a["income"]), _num(a["expenses"]), _num(a["difference"])])
    w.writerow(["Řádek", "Popis", "Částka (Kč)", "Zaokrouhleno (Kč)"])
    for row, label in (("207", "Příjmy podle § 10"), ("208", "Výdaje podle § 10"),
                       ("209", "Dílčí základ daně podle § 10 (207 − 208)")):
        value = a[f"r{row}"]
        w.writerow([row, label, _num(value), str(_round_kc(value))])
    w.writerow(["", "Osvobozené tržby (pro informaci)", _num(doc["exempt_proceeds"]), ""])
    w.writerow([])

    for title, rows in (("Zdanitelné prodeje", doc["taxable"]), ("Osvobozené prodeje", doc["exempt"])):
        w.writerow([title])
        w.writerow(SALE_COLUMNS)
        for s in rows:
            w.writerow(_sale_cells(s))
        if not rows:
            w.writerow(["(žádné)"])
        w.writerow([])

    if doc["warnings"]:
        w.writerow(["Upozornění"])
        for message in doc["warnings"]:
            w.writerow([message])
        w.writerow([])
    w.writerow(["Poznámky"])
    for note in doc["notes"]:
        w.writerow([note])
    return out.getvalue()


# --- HTML (print / save as PDF) -------------------------------------------------

_CSS = """
body{font:13px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1a1a1a;margin:32px auto;max-width:1100px;padding:0 16px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:28px 0 8px}
table{border-collapse:collapse;width:100%;margin:6px 0}
th,td{border:1px solid #bbb;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#f2f2f2;font-weight:600}td.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
table.kv td:first-child{width:220px;color:#555}
.big td.n{font-size:15px;font-weight:600}
.warn{border:1px solid #c33;background:#fff4f4;padding:8px 12px;margin:12px 0}
.muted{color:#666}.sales{font-size:11px}
.sales td:nth-child(1),.sales td:nth-child(5){white-space:nowrap}
button{font:inherit;padding:6px 14px;margin:12px 0;cursor:pointer}
@media print{button{display:none}body{margin:0;max-width:none}h2{break-after:avoid}tr{break-inside:avoid}}
"""


def export_html(doc: dict) -> str:
    e = escape
    a = doc["annex"]
    parts = [
        "<!doctype html><html lang='cs'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Podklad pro přiznání {doc['year']}</title><style>{_CSS}</style></head><body>",
        "<button onclick='window.print()'>Vytisknout / uložit jako PDF</button>",
        f"<h1>Podklad pro daňové přiznání {doc['year']}</h1>",
        (
            "<div class='muted'>Prodej cenných papírů – ostatní příjmy podle § 10 ZDP. "
            f"Vytvořeno {e(doc['generated_at'].strftime('%d. %m. %Y %H:%M'))} UTC.</div>"
        ),
        "<table class='kv'>",
        *(f"<tr><td>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in doc["settings"]),
        "</table>",
    ]
    if doc["warnings"]:
        parts.append("<div class='warn'><b>Upozornění</b><ul>")
        parts += [f"<li>{e(m)}</li>" for m in doc["warnings"]]
        parts.append("</ul></div>")

    parts += [
        "<h2>Příloha č. 2, oddíl 2 – ostatní příjmy podle § 10</h2>",
        (
            "<table><tr><th>Druh příjmu</th><th>Kód</th><th>Příjmy (sl. 2)</th><th>Výdaje (sl. 3)</th>"
            "<th>Rozdíl (sl. 4)</th></tr>"
        ),
        (
            f"<tr><td>{e(a['kind'])}</td><td>{e(a['code'])}</td><td class='n'>{_kc(a['income'])}</td>"
            f"<td class='n'>{_kc(a['expenses'])}</td><td class='n'>{_kc(a['difference'])}</td></tr></table>"
        ),
        "<table class='big'><tr><th>Řádek</th><th>Popis</th><th>Částka</th><th>Zaokrouhleno</th></tr>",
    ]
    for row, label in (("207", "Příjmy podle § 10"), ("208", "Výdaje podle § 10"),
                       ("209", "Dílčí základ daně podle § 10 (207 − 208)")):
        value = a[f"r{row}"]
        parts.append(
            f"<tr><td>{row}</td><td>{e(label)}</td><td class='n'>{_kc(value)}</td>"
            f"<td class='n'>{_kc(_round_kc(value), 0)}</td></tr>"
        )
    parts.append(
        f"</table><div class='muted'>Osvobozené tržby (pro informaci): {_kc(doc['exempt_proceeds'])}</div>"
    )

    for title, rows in (("Zdanitelné prodeje", doc["taxable"]), ("Osvobozené prodeje", doc["exempt"])):
        parts.append(f"<h2>{e(title)} ({len(rows)})</h2>")
        if not rows:
            parts.append("<div class='muted'>žádné</div>")
            continue
        parts.append("<table class='sales'><tr>" + "".join(f"<th>{e(c)}</th>" for c in SALE_COLUMNS) + "</tr>")
        numeric = set(range(3, 16)) - {4, 6}
        for s in rows:
            cells = _sale_cells(s)
            parts.append(
                "<tr>"
                + "".join(f"<td class='n'>{e(c)}</td>" if i in numeric else f"<td>{e(c)}</td>"
                          for i, c in enumerate(cells))
                + "</tr>"
            )
        parts.append("</table>")

    parts.append("<h2>Poznámky</h2><ul>")
    parts += [f"<li>{e(n)}</li>" for n in doc["notes"]]
    parts.append("</ul></body></html>")
    return "\n".join(parts)
