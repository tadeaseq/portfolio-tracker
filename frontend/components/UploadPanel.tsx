"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  createBrokerAccount,
  getBrokerAccounts,
  uploadT212Csv,
  uploadXtbExport,
  type BrokerAccount,
  type ImportBroker,
  type UploadResult,
} from "@/lib/api";

interface Status {
  kind: "ok" | "err";
  text: string;
  details?: string[];
}

const IMPORTERS: Record<ImportBroker, { button: string; accept: string; hint: string }> = {
  T212: {
    button: "Upload T212 exports (.csv)",
    accept: ".csv,text/csv",
    hint: "Select several files at once. Trades that are already imported are skipped, so overlapping exports are safe.",
  },
  XTB: {
    button: "Upload XTB exports (.xlsx, .csv)",
    accept: ".xlsx,.csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv",
    hint: "xStation → History → export the report as Excel (the Cash Operations sheet is read). Overlapping exports are safe.",
  },
};
const XTB_CURRENCIES = ["CZK", "EUR", "USD", "GBP", "PLN"]; // used when a CSV export does not say it

const isImportBroker = (b: string): b is ImportBroker => b === "T212" || b === "XTB";
const label = (a: BrokerAccount) => (a.display_name ? `${a.display_name} (${a.broker})` : a.broker);

function storedCurrency(accountId: string): string {
  try {
    return localStorage.getItem(`xtb-currency:${accountId}`) || "CZK";
  } catch {
    return "CZK";
  }
}

export default function UploadPanel({ onUploaded, refreshKey }: { onUploaded: () => void; refreshKey: number }) {
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [accountId, setAccountId] = useState("");
  const [currency, setCurrency] = useState("CZK"); // of the selected XTB account
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<Status | null>(null);
  const [adding, setAdding] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const account = accounts.find((a) => a.id === accountId);
  const broker = account && isImportBroker(account.broker) ? account.broker : null;

  const loadAccounts = useCallback((select?: string) => {
    return getBrokerAccounts()
      .then((all) => {
        const importable = all.filter((a) => isImportBroker(a.broker));
        setAccounts(importable);
        const pick = select ?? importable[0]?.id ?? "";
        // keep the selection unless it is gone (deleted) or a new account was just added
        setAccountId((current) =>
          select || !current || !importable.some((a) => a.id === current) ? pick : current
        );
      })
      .catch(() => setStatus({ kind: "err", text: "Could not load broker accounts." }))
      .finally(() => setLoaded(true));
  }, []);

  // again after accounts change elsewhere (renamed or deleted in "Accounts & data")
  useEffect(() => {
    loadAccounts();
  }, [loadAccounts, refreshKey]);

  useEffect(() => {
    if (accountId) setCurrency(storedCurrency(accountId));
  }, [accountId]);

  function chooseCurrency(value: string) {
    setCurrency(value);
    try {
      localStorage.setItem(`xtb-currency:${accountId}`, value);
    } catch {
      /* private mode: just not remembered */
    }
  }

  async function handleFiles(e: React.ChangeEvent<HTMLInputElement>) {
    const files = Array.from(e.target.files ?? []);
    e.target.value = ""; // lets you pick the same files again later
    if (files.length === 0 || !accountId || !broker) return;

    setBusy(true);
    setStatus(null);
    try {
      const res =
        broker === "XTB" ? await uploadXtbExport(accountId, files, currency) : await uploadT212Csv(accountId, files);
      setStatus(describe(res));
      // an XLSX report states its currency, which wins: remember it for this account
      if (broker === "XTB" && res.currency && res.currency !== currency) chooseCurrency(res.currency);
      onUploaded();
    } catch (err) {
      setStatus({ kind: "err", text: err instanceof Error ? err.message : "Upload failed." });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-6 pt-5 border-t border-line md:pr-5">
      <div className="text-[0.72rem] text-ink-soft mb-2">Import</div>

      {loaded && accounts.length === 0 && !status && !adding && (
        <p className="text-[0.74rem] text-ink-soft leading-snug">No account to import into yet - add one below.</p>
      )}

      {accounts.length > 1 && (
        <select
          value={accountId}
          onChange={(e) => setAccountId(e.target.value)}
          aria-label="Account to import into"
          className="w-full mb-2 font-mono text-[0.78rem] bg-paper border border-line px-2 py-1.5 text-ink"
        >
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {label(a)}
            </option>
          ))}
        </select>
      )}
      {accounts.length === 1 && account && (
        <div className="font-mono text-[0.74rem] text-ink-soft mb-2">{label(account)}</div>
      )}

      {broker === "XTB" && (
        <label className="flex items-center justify-between gap-2 mb-2 text-[0.74rem] text-ink-soft">
          Account currency
          <select
            value={currency}
            onChange={(e) => chooseCurrency(e.target.value)}
            className="font-mono text-[0.78rem] bg-paper border border-line px-2 py-1 text-ink"
          >
            {XTB_CURRENCIES.map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </label>
      )}

      {broker && (
        <>
          <button
            type="button"
            onClick={() => inputRef.current?.click()}
            disabled={busy}
            className="w-full text-[0.82rem] px-3 py-2 border border-ink bg-paper-raised hover:bg-gold-soft hover:border-gold disabled:opacity-50 disabled:cursor-wait"
          >
            {busy ? "Importing…" : IMPORTERS[broker].button}
          </button>
          <input
            ref={inputRef}
            type="file"
            accept={IMPORTERS[broker].accept}
            multiple
            onChange={handleFiles}
            className="hidden"
          />
          <p className="text-[0.74rem] text-ink-soft mt-2 leading-snug">{IMPORTERS[broker].hint}</p>
        </>
      )}

      {adding ? (
        <AddAccountForm
          onCancel={() => setAdding(false)}
          onCreated={(created) => {
            setAdding(false);
            setStatus({ kind: "ok", text: `Added ${label(created)}.` });
            loadAccounts(created.id);
          }}
        />
      ) : (
        <button
          type="button"
          onClick={() => setAdding(true)}
          className="mt-2 text-[0.74rem] text-ink-soft underline underline-offset-2 hover:text-ink"
        >
          + Add account
        </button>
      )}

      {status && (
        <div className={`mt-2 font-mono ${status.kind === "ok" ? "text-gain" : "text-loss"}`}>
          <p className="text-[0.78rem] m-0">{status.text}</p>
          {status.details && (
            <ul className="text-[0.72rem] text-ink-soft list-none p-0 mt-1.5 mb-0 space-y-0.5">
              {status.details.map((d, i) => (
                <li key={i} className="break-all">
                  {d}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function describe(res: UploadResult): Status {
  const dupes = res.duplicates_skipped;
  const unsupported = res.files.flatMap((f) => f.unsupported ?? []);
  const details = [
    ...(res.files.length > 1
      ? res.files.map((f) => `${f.filename}: +${f.added}${f.duplicates > 0 ? `, ${f.duplicates} dup.` : ""}`)
      : []),
    ...(unsupported.length > 0
      ? [
          `⚠ ${unsupported.length} row${unsupported.length === 1 ? "" : "s"} the app can't account for ` +
            "(split, merger, transfer, unknown currency…) – results for these securities may be wrong:",
          ...unsupported.map((u) => `${u.date ?? "?"} ${u.ticker || "–"}: ${u.action}`),
        ]
      : []),
  ];
  return {
    kind: "ok",
    text:
      `Added ${res.imported_transactions} new trade${res.imported_transactions === 1 ? "" : "s"}` +
      (dupes > 0 ? `, skipped ${dupes} duplicate${dupes === 1 ? "" : "s"}` : "") +
      ` → ${res.positions} open positions` +
      (res.currency ? ` (account in ${res.currency})` : "") +
      ".",
    details: details.length > 0 ? details : undefined,
  };
}

function AddAccountForm({
  onCancel,
  onCreated,
}: {
  onCancel: () => void;
  onCreated: (account: BrokerAccount) => void;
}) {
  const [broker, setBroker] = useState<ImportBroker>("XTB");
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    setError(null);
    try {
      onCreated(await createBrokerAccount(broker, name.trim()));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create the account.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={submit} className="mt-3 p-3 border border-line bg-paper-raised space-y-2">
      <div className="flex gap-2">
        <select
          value={broker}
          onChange={(e) => setBroker(e.target.value as ImportBroker)}
          aria-label="Broker"
          className="font-mono text-[0.78rem] bg-paper border border-line px-1.5 py-1 text-ink"
        >
          <option value="XTB">XTB</option>
          <option value="T212">T212</option>
        </select>
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={broker === "XTB" ? "e.g. XTB CZK" : "e.g. T212 – son"}
          maxLength={80}
          aria-label="Account name"
          className="min-w-0 flex-1 text-[0.78rem] bg-paper border border-line px-2 py-1 text-ink"
        />
      </div>
      {broker === "XTB" && (
        <p className="text-[0.7rem] text-ink-soft leading-snug m-0">
          Each XTB currency account (CZK, EUR, USD) is a separate account here.
        </p>
      )}
      {error && <p className="text-[0.72rem] text-loss m-0">{error}</p>}
      <div className="flex gap-2">
        <button
          type="submit"
          disabled={saving || !name.trim()}
          className="text-[0.78rem] px-3 py-1 border border-ink hover:bg-gold-soft disabled:opacity-50"
        >
          {saving ? "Adding…" : "Add"}
        </button>
        <button type="button" onClick={onCancel} className="text-[0.78rem] px-2 py-1 text-ink-soft hover:text-ink">
          Cancel
        </button>
      </div>
    </form>
  );
}
