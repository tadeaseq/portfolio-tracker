"use client";

import { useEffect, useMemo, useState } from "react";
import { fmtShares, getLots, type Lot, type LotMethod } from "@/lib/api";

const DAYS_PER_YEAR = 365.25;
const MAX_YEARS = 50; // what the backend accepts

// "2026-12-24" -> "24 Dec 2026" (a calendar day: no time zone may move it)
const day = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone: "UTC",
  });

export default function TaxLotsTable({
  brokerFilter,
  refreshKey = 0,
}: {
  brokerFilter: string;
  refreshKey?: number; // bump to re-fetch lots (e.g. after an upload)
}) {
  const [method, setMethod] = useState<LotMethod>("fifo");
  const [thresholdYears, setThresholdYears] = useState(3);
  const [lots, setLots] = useState<Lot[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    getLots(method, thresholdYears)
      .then((data) => {
        if (!cancelled) {
          setLots(data);
          setError(null);
        }
      })
      .catch(() => {
        if (!cancelled) setError("Could not load lots from the backend.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [method, thresholdYears, refreshKey]);

  // held days and the tax-free date come from the backend, which uses the same time test for
  // the tax report - so this table can't call shares tax-free earlier than the report does
  const rows = useMemo(() => {
    const filtered = brokerFilter === "ALL" ? lots : lots.filter((l) => l.broker === brokerFilter);
    return [...filtered].sort((a, b) => b.held_days - a.held_days);
  }, [lots, brokerFilter]);

  const eligibleCount = rows.filter((lot) => lot.days_left === 0).length;

  return (
    <div className="bg-paper-raised border border-line px-5 pt-5 pb-5 mt-7">
      <div className="flex justify-between items-start gap-4 flex-wrap mb-1">
        <div>
          <h2 className="font-serif font-semibold text-[1.05rem] mb-0.5">Holding period</h2>
          <p className="text-[0.78rem] text-ink-soft m-0 max-w-[46ch]">
            Simplified time-test by purchase date — not tax advice. Check the actual rules
            (and any per-year gain threshold) for your situation before relying on this.
          </p>
        </div>
        <div className="font-mono text-[0.78rem] text-ink-soft text-right">
          {eligibleCount} / {rows.length} lots past the threshold
        </div>
      </div>

      <div className="flex flex-wrap items-end gap-5 my-4">
        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Sell method
          <select
            value={method}
            onChange={(e) => setMethod(e.target.value as LotMethod)}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 text-ink"
          >
            <option value="fifo">FIFO — oldest shares sold first</option>
            <option value="lifo">LIFO — newest shares sold first</option>
          </select>
        </label>

        <label className="flex flex-col gap-1 text-[0.74rem] text-ink-soft">
          Threshold (years)
          <input
            type="number"
            min={0}
            max={MAX_YEARS}
            step={0.5}
            value={thresholdYears}
            onChange={(e) => setThresholdYears(Math.min(MAX_YEARS, Math.max(0, Number(e.target.value) || 0)))}
            className="font-mono text-[0.82rem] bg-paper border border-line px-2 py-1.5 w-24 text-ink"
          />
        </label>
      </div>

      {loading && <p className="text-[0.82rem] text-ink-soft">Loading lots…</p>}
      {error && <p className="text-[0.82rem] text-loss">{error}</p>}

      {!loading && !error && rows.length === 0 && (
        <p className="text-[0.82rem] text-ink-soft">No open lots for this broker filter.</p>
      )}

      {!loading && !error && rows.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-[0.86rem] border-collapse">
            <thead>
              <tr>
                {["Ticker", "Broker", "Qty", "Buy price", "Bought", "Held", "Status"].map((label) => (
                  <th
                    key={label}
                    className="text-left font-medium text-ink-soft text-xs pb-2 px-3 border-b border-ink whitespace-nowrap"
                  >
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((lot, i) => {
                const years = (lot.held_days / DAYS_PER_YEAR).toFixed(1);
                return (
                  <tr key={i} className="hover:bg-paper">
                    <td className="py-2 px-3 border-b border-line font-semibold">{lot.ticker}</td>
                    <td className="py-2 px-3 border-b border-line">
                      <span className="inline-block px-1.5 py-0.5 border border-line font-mono text-[0.68rem] text-ink-soft">
                        {lot.broker}
                      </span>
                    </td>
                    <td className="py-2 px-3 border-b border-line font-mono text-right">{fmtShares(lot.quantity)}</td>
                    <td className="py-2 px-3 border-b border-line font-mono text-right">
                      {lot.buy_price.toFixed(2)} {lot.currency}
                    </td>
                    <td className="py-2 px-3 border-b border-line font-mono text-right">
                      {day(lot.bought_on)}
                    </td>
                    <td className="py-2 px-3 border-b border-line font-mono text-right">
                      {lot.held_days}d <span className="text-ink-soft">({years}y)</span>
                    </td>
                    <td className="py-2 px-3 border-b border-line whitespace-nowrap" title={`Tax-free from ${day(lot.tax_free_from)}`}>
                      {lot.days_left === 0 ? (
                        <span className="inline-block px-2 py-0.5 text-[0.72rem] font-mono bg-gain-bg text-gain">
                          tax-free
                        </span>
                      ) : (
                        <span className="inline-block px-2 py-0.5 text-[0.72rem] font-mono bg-loss-bg text-loss">
                          {lot.days_left}d left
                        </span>
                      )}
                      {lot.days_left > 0 && (
                        <span className="ml-2 font-mono text-[0.72rem] text-ink-soft">{day(lot.tax_free_from)}</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
