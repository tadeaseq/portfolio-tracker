"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import type { CzkRates, Position, Transaction } from "@/lib/api";
import { getCzkRates, getTransactions, toCzk } from "@/lib/api";
import AccountsPanel from "./AccountsPanel";
import BrokerNav from "./BrokerNav";
import ChartPanel from "./ChartPanel";
import PortfolioTable from "./PortfolioTable";
import TaxLotsTable from "./TaxLotsTable";
import TaxReport from "./TaxReport";
import UploadPanel from "./UploadPanel";

export default function PortfolioDashboard({ positions }: { positions: Position[] }) {
  const router = useRouter();
  const [activeBroker, setActiveBroker] = useState("ALL");
  const [transactions, setTransactions] = useState<Transaction[]>([]);
  const [refreshKey, setRefreshKey] = useState(0);
  const [fx, setFx] = useState<CzkRates | null>(null);

  // CNB rates for every currency held, so amounts in USD, EUR... add up to one CZK total.
  // Optional: without them (CNB unreachable) everything is shown per currency.
  const allCurrencies = useMemo(() => [...new Set(positions.map((p) => p.currency))].sort().join(","), [positions]);
  useEffect(() => {
    if (!allCurrencies) return;
    let cancelled = false;
    getCzkRates(allCurrencies.split(","))
      .then((r) => !cancelled && setFx(r))
      .catch(() => !cancelled && setFx(null));
    return () => {
      cancelled = true;
    };
  }, [allCurrencies]);

  const loadTransactions = useCallback(() => {
    getTransactions()
      .then(setTransactions)
      .catch(() => setTransactions([])); // buy-event markers just stay off if this fails
  }, []);

  useEffect(() => {
    loadTransactions();
  }, [loadTransactions]);

  function handleUploaded() {
    router.refresh(); // re-runs the server page, so positions are fetched again
    loadTransactions(); // chart markers
    setRefreshKey((k) => k + 1); // holding-period lots
  }

  const brokers = useMemo(() => [...new Set(positions.map((p) => p.broker))], [positions]);
  const counts = useMemo(() => {
    const c: Record<string, number> = { ALL: positions.length };
    brokers.forEach((b) => (c[b] = positions.filter((p) => p.broker === b).length));
    return c;
  }, [positions, brokers]);

  const filtered = activeBroker === "ALL" ? positions : positions.filter((p) => p.broker === activeBroker);
  const filteredTxs =
    activeBroker === "ALL" ? transactions : transactions.filter((t) => t.broker === activeBroker);

  // cost basis per currency - adding USD to EUR directly would mean nothing
  const costByCurrency = new Map<string, number>();
  for (const p of filtered) {
    costByCurrency.set(p.currency, (costByCurrency.get(p.currency) ?? 0) + p.quantity * p.avg_buy_price);
  }
  const currencies = [...costByCurrency.keys()].sort();
  const czkParts = currencies.map((c) => toCzk(costByCurrency.get(c)!, c, fx));
  const totalCzk = czkParts.every((v) => v !== null) ? czkParts.reduce((s, v) => s! + v!, 0)! : null;
  const fmt = (v: number) => v.toLocaleString("en-US", { maximumFractionDigits: 0 });
  const perCurrency = currencies.map((c) => `${fmt(costByCurrency.get(c)!)} ${c}`).join(" · ");

  return (
    <div>
      <div className="grid grid-cols-2 md:grid-cols-4 gap-px bg-line border border-line mb-7">
        <SummaryCell label="Positions" value={filtered.length} />
        {totalCzk !== null && currencies.length > 0 ? (
          <SummaryCell
            label="Total cost basis"
            value={`≈ ${fmt(totalCzk)} CZK`}
            sub={currencies.length > 1 || currencies[0] !== "CZK" ? perCurrency : undefined}
            title={`Converted with the CNB rates of ${fx?.date}`}
          />
        ) : (
          <SummaryCell label="Total cost basis" value={perCurrency || "—"} />
        )}
        <SummaryCell label="Currencies" value={currencies.join(" / ") || "—"} />
        <SummaryCell label="Brokers connected" value={brokers.length} />
      </div>

      <ChartPanel positions={filtered} transactions={filteredTxs} fx={fx} />

      <div className="grid grid-cols-1 md:grid-cols-[200px_1fr] gap-8 items-start">
        <div>
          <BrokerNav brokers={brokers} counts={counts} active={activeBroker} onSelect={setActiveBroker} />
          <UploadPanel onUploaded={handleUploaded} refreshKey={refreshKey} />
        </div>
        <PortfolioTable positions={filtered} fx={fx} />
      </div>

      <TaxLotsTable brokerFilter={activeBroker} refreshKey={refreshKey} />

      <TaxReport refreshKey={refreshKey} />

      <AccountsPanel refreshKey={refreshKey} onChanged={handleUploaded} />
    </div>
  );
}

function SummaryCell({
  label,
  value,
  sub,
  title,
}: {
  label: string;
  value: string | number;
  sub?: string;
  title?: string;
}) {
  return (
    <div className="bg-paper-raised px-[18px] py-4" title={title}>
      <div className="text-[0.72rem] text-ink-soft mb-1.5">{label}</div>
      <div className="font-mono text-[1.25rem] font-medium">{value}</div>
      {sub && <div className="font-mono text-[0.72rem] text-ink-soft mt-1">{sub}</div>}
    </div>
  );
}
