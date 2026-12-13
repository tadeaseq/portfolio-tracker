"use client";

import { useEffect, useMemo, useState } from "react";
import { getTaxReport, taxExportUrl, type FxMethod, type SliceStatus, type TaxReportData } from "@/lib/api";

const STATUS_LABEL: Record<SliceStatus, string> = {
  exempt_time_test: "Osvobozeno (časový test)",
  exempt_value_limit: "Osvobozeno (limit)",
  taxable: "Zdanitelné",
};

const czk = (n: number) =>
  n.toLocaleString("cs-CZ", { minimumFractionDigits: 0, maximumFractionDigits: 0 }) + " Kč";

const signClass = (n: number) => (n > 0 ? "text-gain" : n < 0 ? "text-loss" : "text-ink");

function parseNumber(text: string, max = Infinity): number | null {
  const n = Number(text.replace(",", "."));
  return text.trim() !== "" && Number.isFinite(n) && n >= 0 && n <= max ? n : null;
}

// the backend accepts 0-50 years for the time test
const MAX_TIME_TEST_YEARS = 50;

const iso = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

export default function TaxReport({ refreshKey = 0 }: { refreshKey?: number }) {
  const thisYear = new Date().getFullYear();
  const [dateFrom, setDateFrom] = useState(`${thisYear}-01-01`);
  const [dateTo, setDateTo] = useState(`${thisYear}-12-31`);
  // the inputs hold what is typed; the request only goes out for a valid number
  const [timeTestText, setTimeTestText] = useState("3");
  const [limitText, setLimitText] = useState("100000");
  const [strictLimit, setStrictLimit] = useState(true);
  const [fxMethod, setFxMethod] = useState<FxMethod>("cnb");
  const [report, setReport] = useState<TaxReportData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showSlices, setShowSlices] = useState(false);

  const years = useMemo(() => [thisYear, thisYear - 1, thisYear - 2, thisYear - 3], [thisYear]);
  const timeTestYears = parseNumber(timeTestText, MAX_TIME_TEST_YEARS);
  const valueLimit = parseNumber(limitText);
  const valid = dateFrom !== "" && dateTo !== "" && dateFrom <= dateTo;
  const ready = valid && timeTestYears !== null && valueLimit !== null;

  useEffect(() => {
    if (!ready || timeTestYears === null || valueLimit === null) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    // wait for the typing to stop; a request that is already running is aborted
    const timer = setTimeout(() => {
      setLoading(true);
      getTaxReport({
        dateFrom,
        dateTo,
        timeTestYears,
        valueLimit,
        limitIncludesTimeTestSales: strictLimit,
        fxMethod,
        signal: controller.signal,
      })
        .then((data) => {
          setReport(data);
          setError(null);
          setLoading(false);
        })
        .catch((e: Error) => {
          if (e.name === "AbortError") return; // superseded by a newer request
          setReport(null);
          setError(e.message);
          setLoading(false);
        });
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [dateFrom, dateTo, timeTestYears, valueLimit, strictLimit, fxMethod, ready, refreshKey]);

  function pickYear(y: number) {
    setDateFrom(`${y}-01-01`);
    setDateTo(`${y}-12-31`);
  }
  function pickYtd() {
    setDateFrom(`${thisYear}-01-01`);
    setDateTo(iso(new Date()));
  }

  const s = report?.summary;
  const incomplete = report?.years.some((y) => y.incomplete_history);

  return (
    <div className="bg-paper-raised border border-line px-5 pt-5 pb-5 mt-7">
      <h2 className="font-serif font-semibold text-[1.05rem] mb-0.5">Realizovaný zisk a daně</h2>
      <p className="text-[0.78rem] text-ink-soft m-0 max-w-[70ch]">
        Prodeje v zadaném období, párování nákupů metodou FIFO, přepočet do Kč zvolenou metodou (níže).
        Orientační výpočet – není to daňové poradenství.
      </p>

      <div className="flex flex-wrap items-end gap-5 my-4">
        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Od
          <input
            type="date"
            value={dateFrom}
            onChange={(e) => setDateFrom(e.target.value)}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 text-ink"
          />
        </label>
        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Do
          <input
            type="date"
            value={dateTo}
            onChange={(e) => setDateTo(e.target.value)}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 text-ink"
          />
        </label>
        <div className="flex flex-wrap gap-1.5">
          {years.map((y) => (
            <button
              key={y}
              onClick={() => pickYear(y)}
              className="font-mono text-[0.78rem] border border-line px-2.5 py-1.5 hover:bg-paper"
            >
              {y}
            </button>
          ))}
          <button
            onClick={pickYtd}
            className="font-mono text-[0.78rem] border border-line px-2.5 py-1.5 hover:bg-paper"
          >
            Od začátku roku
          </button>
        </div>
        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Časový test (roky)
          <input
            type="number"
            min={0}
            max={MAX_TIME_TEST_YEARS}
            step={0.5}
            value={timeTestText}
            onChange={(e) => setTimeTestText(e.target.value)}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 w-24 text-ink"
          />
        </label>
        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Roční limit příjmů (Kč)
          <input
            type="number"
            min={0}
            step={10000}
            value={limitText}
            onChange={(e) => setLimitText(e.target.value)}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 w-32 text-ink"
          />
        </label>
      </div>

      <label className="flex items-start gap-2 text-[0.78rem] text-ink-soft mb-4 max-w-[80ch]">
        <input
          type="checkbox"
          checked={strictLimit}
          onChange={(e) => setStrictLimit(e.target.checked)}
          className="mt-0.5"
        />
        <span>
          Do limitu započítat i prodeje osvobozené časovým testem (přísnější výklad, doporučeno). Bez zaškrtnutí se
          sčítají jen prodeje, které časový test nesplnily.
        </span>
      </label>

      <div className="flex flex-wrap items-center gap-2 text-[0.78rem] text-ink-soft mb-4">
        <span>Přepočet do Kč:</span>
        {FX_METHODS.map((m) => (
          <button
            key={m}
            onClick={() => setFxMethod(m)}
            aria-pressed={fxMethod === m}
            className={`font-mono text-[0.78rem] border px-2.5 py-1.5 ${
              fxMethod === m ? "border-ink text-ink bg-paper" : "border-line hover:bg-paper"
            }`}
          >
            {FX_LABEL[m]}
          </button>
        ))}
      </div>

      {!valid && <p className="text-[0.82rem] text-loss">Konec období musí být po jeho začátku.</p>}
      {(timeTestYears === null || valueLimit === null) && (
        <p className="text-[0.82rem] text-loss">
          Časový test musí být 0–{MAX_TIME_TEST_YEARS} let a limit nezáporné číslo.
        </p>
      )}
      {loading && <p className="text-[0.82rem] text-ink-soft">Počítám…</p>}
      {error && <p className="text-[0.82rem] text-loss">{error}</p>}

      {report && s && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-px bg-line border border-line mb-4">
            <Card label="Hrubý zisk" value={czk(s.gross_profit_czk)} tone={s.gross_profit_czk} hint="tržby − nákupní cena" />
            <Card
              label="Poplatky"
              value={czk(s.fees_czk)}
              hint={
                s.fee_breakdown.length
                  ? s.fee_breakdown.map((f) => `${f.label}: ${czk(f.amount_czk)}`).join("\n")
                  : "žádné poplatky"
              }
              breakdown={s.fee_breakdown.map((f) => `${f.label}: ${czk(f.amount_czk)}`)}
            />
            <Card label="Čistý zisk" value={czk(s.net_profit_czk)} tone={s.net_profit_czk} hint="hrubý zisk − poplatky" />
            <Card
              label="Zisk ke zdanění"
              value={czk(s.taxable_profit_czk)}
              tone={s.taxable_profit_czk > 0 ? -1 : 0}
              hint="jen prodeje bez splněného časového testu, pokud je roční souhrn nad limitem"
            />
          </div>

          <FxComparisonTable report={report} active={fxMethod} />

          {timeTestYears !== null && valueLimit !== null && report.years.length > 0 && (
            <ExportLinks
              years={report.years.map((y) => y.year)}
              params={{ timeTestYears, valueLimit, limitIncludesTimeTestSales: strictLimit, fxMethod }}
            />
          )}

          <div className="text-[0.8rem] text-ink-soft mb-4 grid gap-1">
            <div>
              Prodeje v období: <span className="font-mono text-ink">{s.sales_count}</span> ({s.slice_count} dílčích
              párování), tržby <span className="font-mono text-ink">{czk(s.proceeds_czk)}</span>
            </div>
            <div>
              Osvobozeno časovým testem (čistý zisk):{" "}
              <span className="font-mono text-ink">{czk(s.exempt_time_test_net_czk)}</span> · osvobozeno limitem:{" "}
              <span className="font-mono text-ink">{czk(s.exempt_value_limit_net_czk)}</span>
            </div>
          </div>

          {report.warnings.length > 0 && (
            <div className="border border-line bg-paper px-3 py-2.5 mb-4 grid gap-1.5">
              {report.warnings.map((w, i) => (
                <p key={i} className="text-[0.8rem] text-loss m-0">
                  {w.message}
                </p>
              ))}
            </div>
          )}

          {report.years.length > 0 && (
            <div className="overflow-x-auto mb-4">
              <table className="w-full text-[0.84rem] border-collapse">
                <thead>
                  <tr>
                    {["Rok", "Tržby celkem", "Započteno do limitu", "Limit", "Zdanitelný základ"].map((l) => (
                      <th key={l} className="text-left font-medium text-ink-soft text-xs pb-2 px-3 border-b border-ink whitespace-nowrap">
                        {l}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {report.years.map((y) => (
                    <tr key={y.year}>
                      <td className="py-2 px-3 border-b border-line font-semibold">{y.year}</td>
                      <td className="py-2 px-3 border-b border-line font-mono text-right">{czk(y.sales_proceeds_total)}</td>
                      <td className="py-2 px-3 border-b border-line font-mono text-right">{czk(y.proceeds_counted_for_limit)}</td>
                      <td className="py-2 px-3 border-b border-line">
                        {y.limit_exceeded ? (
                          <span className="text-loss">překročen</span>
                        ) : (
                          <span className="text-gain">v limitu</span>
                        )}
                      </td>
                      <td className="py-2 px-3 border-b border-line font-mono text-right">
                        {czk(y.taxable_base)}
                        {y.taxable_base_raw < 0 && (
                          <span className="text-ink-soft"> (ztráta {czk(y.taxable_base_raw)} se nezapočítá)</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {incomplete && (
            <p className="text-[0.78rem] text-ink-soft mb-3">
              Roční souhrn je u neúplné historie jen odhad – chybějící nákupy nejsou započítané.
            </p>
          )}

          <button
            onClick={() => setShowSlices((v) => !v)}
            className="font-mono text-[0.78rem] border border-line px-2.5 py-1.5 hover:bg-paper mb-3"
          >
            {showSlices ? "Skrýt jednotlivé prodeje" : `Zobrazit jednotlivé prodeje (${report.slices.length})`}
          </button>

          {showSlices && (
            <div className="overflow-x-auto">
              <table className="w-full text-[0.82rem] border-collapse">
                <thead>
                  <tr>
                    {["Prodáno", "Ticker", "Kusů", "Koupeno", "Drženo", "Tržba", "Nákup", "Poplatky", "Čistý zisk", "Stav"].map((l) => (
                      <th key={l} className="text-left font-medium text-ink-soft text-xs pb-2 px-3 border-b border-ink whitespace-nowrap">
                        {l}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {report.slices.map((r, i) => (
                    <tr key={i} className="hover:bg-paper">
                      <td className="py-1.5 px-3 border-b border-line font-mono">{r.sold_on}</td>
                      <td className="py-1.5 px-3 border-b border-line font-semibold whitespace-nowrap">
                        {r.ticker}
                        {r.unsupported && (
                          <span className="text-loss" title="V CSV jsou u titulu řádky, které přehled neumí započítat">
                            {" "}
                            ⚠
                          </span>
                        )}
                      </td>
                      <td className="py-1.5 px-3 border-b border-line font-mono text-right">{r.quantity}</td>
                      <td className="py-1.5 px-3 border-b border-line font-mono">{r.bought_on}</td>
                      <td className="py-1.5 px-3 border-b border-line font-mono text-right">{r.held_days} d</td>
                      <td className="py-1.5 px-3 border-b border-line font-mono text-right">{czk(r.proceeds_czk)}</td>
                      <td className="py-1.5 px-3 border-b border-line font-mono text-right">{czk(r.cost_czk)}</td>
                      <td className="py-1.5 px-3 border-b border-line font-mono text-right">{czk(r.fees_czk)}</td>
                      <td className={`py-1.5 px-3 border-b border-line font-mono text-right ${signClass(r.net_czk)}`}>
                        {czk(r.net_czk)}
                      </td>
                      <td className="py-1.5 px-3 border-b border-line whitespace-nowrap">
                        {STATUS_LABEL[r.status]}
                        {r.uncertain && <span className="text-loss" title="Chybí část historie – může se změnit"> ?</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <p className="text-[0.74rem] text-ink-soft mt-4 mb-0 max-w-[80ch]">
            Zjednodušení: časový test = prodej po třetím výročí nákupu (české datum). Nákupy a prodeje se párují metodou
            FIFO napříč brokery podle ISIN; zákon konkrétní metodu nepředepisuje, FIFO je běžná praxe. Limit se počítá za
            celý kalendářní rok, výklad (co se do něj sčítá) je sporný a lze ho přepnout výše. Zdanitelný základ za rok
            nejde pod nulu. Poplatky brokera a konverze se berou jako výdaj. Přepočet do Kč: denní kurz ČNB nebo jednotný kurz GFŘ
            podle § 38 (v jednom roce nelze míchat), nebo pro srovnání skutečné korunové částky podle převodu brokera (T212, XTB) – zda je lze použít místo kurzu ČNB, je
            sporné, ověř si to u poradce.
          </p>
        </>
      )}
    </div>
  );
}

const FX_LABEL: Record<FxMethod, string> = {
  cnb: "Kurz ČNB",
  gfr: "Jednotný kurz GFŘ",
  broker: "Kurz brokera",
};
const FX_METHODS: FxMethod[] = ["cnb", "gfr", "broker"];

function FxComparisonTable({ report, active }: { report: TaxReportData; active: FxMethod }) {
  const cnb = report.comparison.cnb;
  const rows: { label: string; key: "gross_profit_czk" | "fees_czk" | "net_profit_czk" | "taxable_profit_czk" }[] = [
    { label: "Hrubý zisk", key: "gross_profit_czk" },
    { label: "Poplatky", key: "fees_czk" },
    { label: "Čistý zisk", key: "net_profit_czk" },
    { label: "Zisk ke zdanění", key: "taxable_profit_czk" },
  ];
  const head = (m: FxMethod) => `py-2 px-3 border-b border-ink text-right whitespace-nowrap ${
    m === active ? "text-ink font-semibold" : "text-ink-soft font-medium"
  }`;
  const broker = report.comparison.broker;
  const estimated = report.comparison.gfr?.estimated_years ?? [];
  return (
    <div className="overflow-x-auto mb-4">
      <table className="w-full text-[0.84rem] border-collapse">
        <thead>
          <tr>
            <th className="text-left font-medium text-ink-soft text-xs pb-2 px-3 border-b border-ink">Srovnání přepočtu</th>
            {FX_METHODS.map((m) => (
              <th key={m} className={head(m)}>
                {FX_LABEL[m]}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td className="py-2 px-3 border-b border-line">{r.label}</td>
              {FX_METHODS.map((m) => {
                const c = report.comparison[m];
                if (!c) {
                  return (
                    <td key={m} className="py-2 px-3 border-b border-line text-right text-ink-soft">
                      nelze spočítat
                    </td>
                  );
                }
                const diff = m !== "cnb" && cnb ? c[r.key] - cnb[r.key] : null;
                return (
                  <td key={m} className="py-2 px-3 border-b border-line font-mono text-right">
                    {czk(c[r.key])}
                    {diff !== null && Math.abs(diff) >= 1 && (
                      <div className="text-[0.7rem] text-ink-soft">
                        {diff > 0 ? "+" : ""}
                        {czk(diff)} oproti ČNB
                      </div>
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {estimated.length > 0 && (
        <p className="text-[0.74rem] text-ink-soft mt-1.5 mb-0">
          Jednotný kurz za {estimated.join(", ")} GFŘ ještě nevyhlásilo – jde o odhad z dosavadních měsíců.
        </p>
      )}
      {broker && broker.fx_fallback_trades > 0 && (
        <p className="text-[0.74rem] text-ink-soft mt-1.5 mb-0">
          Kurz brokera: {broker.fx_fallback_trades} obchodů nemá v exportu převod do Kč (vypořádány v USD/EUR), u
          nich je použit kurz ČNB.
        </p>
      )}
    </div>
  );
}

function ExportLinks({
  years,
  params,
}: {
  years: number[];
  params: { timeTestYears: number; valueLimit: number; limitIncludesTimeTestSales: boolean; fxMethod: FxMethod };
}) {
  const [year, setYear] = useState(years[years.length - 1]);
  const selected = years.includes(year) ? year : years[years.length - 1];
  const link = "font-mono text-[0.78rem] border border-line px-2.5 py-1.5 hover:bg-paper no-underline text-ink";
  return (
    <div className="flex flex-wrap items-center gap-2 text-[0.78rem] text-ink-soft mb-4">
      <span>Podklad pro přiznání (příloha č. 2, kód D):</span>
      <select
        value={selected}
        onChange={(e) => setYear(Number(e.target.value))}
        className="font-mono text-[0.78rem] bg-paper border border-line px-2 py-1.5 text-ink"
      >
        {years.map((y) => (
          <option key={y} value={y}>
            {y}
          </option>
        ))}
      </select>
      <a className={link} href={taxExportUrl(selected, "csv", params)} download>
        CSV pro Excel / poradce
      </a>
      <a className={link} href={taxExportUrl(selected, "html", params)} target="_blank" rel="noreferrer">
        Tisk / PDF
      </a>
      <span>– s aktuálním nastavením ({FX_LABEL[params.fxMethod]})</span>
    </div>
  );
}

function Card({
  label,
  value,
  tone = 0,
  hint,
  breakdown,
}: {
  label: string;
  value: string;
  tone?: number;
  hint?: string;
  breakdown?: string[];
}) {
  return (
    <div className="bg-paper-raised px-[18px] py-4" title={hint}>
      <div className="text-[0.72rem] text-ink-soft mb-1.5">{label}</div>
      <div className={`font-mono text-[1.25rem] font-medium ${tone ? signClass(tone) : ""}`}>{value}</div>
      {breakdown && breakdown.length > 0 && (
        <ul className="list-none p-0 m-0 mt-1.5 text-[0.7rem] text-ink-soft">
          {breakdown.map((b) => (
            <li key={b}>{b}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
