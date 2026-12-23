// Where the backend is.
// - In the browser: NEXT_PUBLIC_API_URL, baked in at build time. In the Docker
//   deployment it is "/api" (same origin, the reverse proxy forwards it).
// - On the Next.js server (pages that load data before rendering): API_INTERNAL_URL,
//   read at runtime - a relative "/api" means nothing there. In Docker it is
//   http://backend:8000.
// Local development needs neither: both default to http://localhost:8000.
const LOCAL_BACKEND = "http://localhost:8000";
export const API_BASE_URL =
  typeof window === "undefined"
    ? process.env.API_INTERNAL_URL || process.env.NEXT_PUBLIC_API_URL || LOCAL_BACKEND
    : process.env.NEXT_PUBLIC_API_URL || LOCAL_BACKEND;

export interface Position {
  ticker: string;
  quantity: number;
  avg_buy_price: number;
  currency: string;
  broker: string;
}

export interface PortfolioSummary {
  total_positions: number;
  positions: Position[];
}

export interface Transaction {
  ticker: string;
  side: "BUY" | "SELL";
  quantity: number;
  price: number;
  currency: string;
  fee: number;
  executed_at: string; // ISO datetime (UTC) - read it with utcDate()
  broker: string;
}

export interface Lot {
  ticker: string;
  broker: string;
  quantity: number;
  buy_price: number;
  currency: string;
  bought_at: string; // ISO datetime (UTC)
  bought_on: string; // YYYY-MM-DD, the Czech calendar day the time test counts from
  held_days: number;
  tax_free_from: string; // YYYY-MM-DD, first day a sale passes the time test
  days_left: number; // until then; 0 = passed
}

export interface BrokerAccount {
  id: string;
  broker: string; // "T212" | "XTB" | "IBKR"
  display_name: string | null;
  trades: number; // stored buys and sells
  last_trade_at: string | null; // ISO datetime (UTC)
  last_import_at: string | null; // ISO datetime (UTC)
}

export interface UploadFileReport {
  filename: string;
  transactions: number; // rows parsed from this file
  added: number; // new trades stored
  duplicates: number; // already stored (or repeated in an earlier file) - skipped
  // rows the app can't account for (merger, spin-off, transfer, unknown action)
  unsupported: { action: string; ticker: string; date: string | null; quantity: number | null }[];
}

export interface UploadResult {
  imported_transactions: number; // total new trades across all files
  duplicates_skipped: number;
  positions: number;
  files: UploadFileReport[];
  currency?: string; // XTB: the account currency used
  unresolved_symbols?: string[]; // XTB: symbols whose price currency is unknown (not imported)
}

export type ImportBroker = "T212" | "XTB"; // brokers the app can import from

export type LotMethod = "fifo" | "lifo";

export interface CzkRates {
  date: string; // ISO date the rates are for (the CNB's rate of that day or the last one before)
  rates: Record<string, number>; // CZK per 1 unit
  missing: string[]; // currencies the CNB has no rate for
}

/** Today's CNB rates for the given currencies (CZK -> 1). */
export async function getCzkRates(currencies: string[]): Promise<CzkRates> {
  const query = encodeURIComponent(currencies.join(","));
  const res = await fetch(`${API_BASE_URL}/portfolio/fx/czk?currencies=${query}`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`Failed to fetch CNB rates: ${res.status}`);
  }
  return res.json();
}

/** Amount in CZK, or null when the rate of its currency is unknown. */
export function toCzk(amount: number, currency: string, fx: CzkRates | null): number | null {
  const rate = fx?.rates[currency.toUpperCase()];
  return rate === undefined ? null : amount * rate;
}

export async function getPortfolio(): Promise<PortfolioSummary> {
  const res = await fetch(`${API_BASE_URL}/portfolio`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`Failed to fetch portfolio: ${res.status}`);
  }
  return res.json();
}

export async function getBrokerAccounts(): Promise<BrokerAccount[]> {
  const res = await fetch(`${API_BASE_URL}/portfolio/accounts`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`Failed to fetch broker accounts: ${res.status}`);
  }
  return res.json();
}

export async function getTransactions(): Promise<Transaction[]> {
  const res = await fetch(`${API_BASE_URL}/portfolio/transactions`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`Failed to fetch transactions: ${res.status}`);
  }
  return res.json();
}

/**
 * A time from the backend. It stores and sends UTC without a zone ("2026-01-05T22:30:00"),
 * which `new Date()` alone would read as local time.
 */
export function utcDate(iso: string): Date {
  return new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
}

/** Number of shares: without the noise of floating point sums (12.299999999999999). */
export function fmtShares(quantity: number): string {
  return String(Number(quantity.toFixed(8)));
}

/** Open lots; `timeTestYears` = the holding period after which a sale is tax-free. */
export async function getLots(method: LotMethod, timeTestYears: number): Promise<Lot[]> {
  const query = new URLSearchParams({ method, time_test_years: String(timeTestYears) });
  const res = await fetch(`${API_BASE_URL}/portfolio/lots?${query}`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`Failed to fetch lots: ${res.status}`);
  }
  return res.json();
}

/** The backend's explanation of a failed request (e.g. "CSV is missing expected columns"). */
async function errorMessage(res: Response, fallback: string): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body?.detail === "string") return body.detail;
    if (Array.isArray(body?.detail) && body.detail[0]?.msg) return body.detail[0].msg;
  } catch {
    /* keep the generic message */
  }
  return `${fallback}: ${res.status}`;
}

async function uploadFiles(url: string, files: File[]): Promise<UploadResult> {
  const formData = new FormData();
  files.forEach((f) => formData.append("file", f)); // same field repeated = several files
  const res = await fetch(url, { method: "POST", body: formData });
  if (!res.ok) {
    throw new Error(await errorMessage(res, "Upload failed"));
  }
  return res.json();
}

export async function uploadT212Csv(brokerAccountId: string, files: File[]): Promise<UploadResult> {
  return uploadFiles(
    `${API_BASE_URL}/portfolio/upload/t212?broker_account_id=${encodeURIComponent(brokerAccountId)}`,
    files
  );
}

/** XTB "Cash operations" exports (CSV or XLSX). `currency` = the XTB account's currency. */
export async function uploadXtbExport(brokerAccountId: string, files: File[], currency: string): Promise<UploadResult> {
  const params = new URLSearchParams({ broker_account_id: brokerAccountId, currency });
  return uploadFiles(`${API_BASE_URL}/portfolio/upload/xtb?${params}`, files);
}

export async function renameBrokerAccount(id: string, displayName: string): Promise<BrokerAccount> {
  const res = await fetch(`${API_BASE_URL}/portfolio/accounts/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ display_name: displayName }),
  });
  if (!res.ok) throw new Error(await errorMessage(res, "Could not rename the account"));
  return res.json();
}

/** Removes everything imported into the account; with `deleteAccount` the account too. */
export async function clearBrokerAccount(id: string, deleteAccount: boolean): Promise<{ removed_transactions: number }> {
  const path = `${API_BASE_URL}/portfolio/accounts/${encodeURIComponent(id)}` + (deleteAccount ? "" : "/transactions");
  const res = await fetch(path, { method: "DELETE" });
  if (!res.ok) throw new Error(await errorMessage(res, "Could not remove the data"));
  return res.json();
}

/** Link target: the whole database as one SQLite file. */
export const backupUrl = `${API_BASE_URL}/portfolio/backup`;

export async function createBrokerAccount(broker: ImportBroker, displayName: string): Promise<BrokerAccount> {
  const res = await fetch(`${API_BASE_URL}/portfolio/accounts`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ broker, display_name: displayName }),
  });
  if (!res.ok) {
    throw new Error(await errorMessage(res, "Could not create the account"));
  }
  return res.json();
}

// ---- tax report -----------------------------------------------------------

export type SliceStatus = "exempt_time_test" | "exempt_value_limit" | "taxable";

export interface TaxSlice {
  sold_on: string; // YYYY-MM-DD
  ticker: string;
  quantity: number;
  bought_on: string;
  held_days: number;
  time_test_met: boolean;
  status: SliceStatus;
  uncertain: boolean; // exempt by the limit, but the history is incomplete
  proceeds_czk: number;
  cost_czk: number;
  fees_czk: number;
  gross_czk: number;
  net_czk: number;
  isin: string;
  currency: string;
  sale_price: number;
  buy_price: number;
  sale_rate: number | null; // CZK per 1 unit, as used
  buy_rate: number | null;
  unsupported: boolean; // the export has rows for this security the app can't account for
}

export interface TaxYear {
  year: number;
  sales_proceeds_total: number;
  proceeds_counted_for_limit: number; // what was added up against the limit
  unmatched_proceeds: number; // sales whose purchase is missing from the history
  limit_exceeded: boolean;
  taxable_income: number;
  taxable_expenses: number;
  taxable_base_raw: number;
  taxable_base: number;
  incomplete_history: boolean;
}

export interface TaxReportData {
  period: { from: string; to: string };
  settings: {
    time_test_years: number;
    value_limit_czk: number;
    limit_includes_time_test_sales: boolean;
    fx_method: FxMethod;
    lot_method: string;
  };
  summary: {
    gross_profit_czk: number;
    fees_czk: number;
    fee_breakdown: { kind: string; label: string; amount_czk: number }[];
    net_profit_czk: number;
    taxable_profit_czk: number;
    taxable_result_raw_czk: number;
    exempt_time_test_net_czk: number;
    exempt_value_limit_net_czk: number;
    proceeds_czk: number;
    sales_count: number;
    slice_count: number;
    fx_fallback_trades: number; // "broker": trades converted with the CNB rate anyway
  };
  years: TaxYear[];
  slices: TaxSlice[];
  warnings: { code: string; message: string }[];
  // the same period computed with both conversion methods
  // null = that method can't be computed (e.g. no CNB data for the unified rate yet)
  comparison: Record<FxMethod, FxComparison | null>;
}

// cnb = CNB daily rate, gfr = unified yearly rate of GFR (both section 38),
// broker = the CZK amounts of the broker's own conversion
export type FxMethod = "cnb" | "gfr" | "broker";

export interface FxComparison {
  proceeds_czk: number;
  gross_profit_czk: number;
  fees_czk: number;
  net_profit_czk: number;
  taxable_profit_czk: number;
  fx_fallback_trades: number;
  years: { year: number; taxable_base: number; limit_exceeded: boolean }[];
  estimated_years?: number[]; // gfr: years whose unified rate is not published yet (estimate)
}

export interface TaxReportParams {
  dateFrom: string;
  dateTo: string;
  timeTestYears: number;
  valueLimit: number;
  limitIncludesTimeTestSales: boolean;
  fxMethod: FxMethod;
}

function taxQuery(p: Omit<TaxReportParams, "dateFrom" | "dateTo">) {
  return {
    time_test_years: String(p.timeTestYears),
    value_limit: String(p.valueLimit),
    limit_includes_time_test_sales: String(p.limitIncludesTimeTestSales),
    fx_method: p.fxMethod,
  };
}

// documents for the tax return of one year: CSV (Excel) or a page to print / save as PDF
export function taxExportUrl(year: number, format: "csv" | "html", p: Omit<TaxReportParams, "dateFrom" | "dateTo">) {
  const q = new URLSearchParams({ year: String(year), format, ...taxQuery(p) });
  return `${API_BASE_URL}/portfolio/tax/export?${q}`;
}

export async function getTaxReport(params: TaxReportParams & { signal?: AbortSignal }): Promise<TaxReportData> {
  const q = new URLSearchParams({
    date_from: params.dateFrom,
    date_to: params.dateTo,
    ...taxQuery(params),
  });
  const res = await fetch(`${API_BASE_URL}/portfolio/tax/report?${q}`, {
    cache: "no-store",
    signal: params.signal,
  });
  if (!res.ok) {
    let message = `Nepodařilo se načíst daňový přehled: ${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") message = body.detail;
    } catch {
      /* keep the generic message */
    }
    throw new Error(message);
  }
  return res.json();
}
