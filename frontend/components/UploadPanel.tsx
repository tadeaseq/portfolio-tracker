"use client";

import { useEffect, useRef, useState } from "react";
import { getBrokerAccounts, uploadT212Csv, type BrokerAccount } from "@/lib/api";

interface Status {
  kind: "ok" | "err";
  text: string;
  details?: string[];
}

export default function UploadPanel({ onUploaded }: { onUploaded: () => void }) {
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [accountId, setAccountId] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<Status | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    getBrokerAccounts()
      .then((all) => {
        const t212 = all.filter((a) => a.broker === "T212"); // only T212 has an importer so far
        setAccounts(t212);
        if (t212.length > 0) setAccountId(t212[0].id);
      })
      .catch(() => setStatus({ kind: "err", text: "Could not load broker accounts." }))
      .finally(() => setLoaded(true));
  }, []);

  async function handleFiles(e: React.ChangeEvent<HTMLInputElement>) {
    const files = Array.from(e.target.files ?? []);
    e.target.value = ""; // lets you pick the same files again later
    if (files.length === 0 || !accountId) return;

    setBusy(true);
    setStatus(null);
    try {
      const res = await uploadT212Csv(accountId, files);
      const dupes = res.duplicates_skipped;
      const unsupported = res.files.flatMap((f) => f.unsupported ?? []);
      const details = [
        ...(res.files.length > 1
          ? res.files.map((f) => `${f.filename}: +${f.added}${f.duplicates > 0 ? `, ${f.duplicates} dup.` : ""}`)
          : []),
        ...(unsupported.length > 0
          ? [
              `⚠ ${unsupported.length} row${unsupported.length === 1 ? "" : "s"} the app can't account for ` +
                "(merger, spin-off, transfer…) – results for these securities may be wrong:",
              ...unsupported.map((u) => `${u.date ?? "?"} ${u.ticker || "–"}: ${u.action}`),
            ]
          : []),
      ];
      setStatus({
        kind: "ok",
        text:
          `Added ${res.imported_transactions} new trade${res.imported_transactions === 1 ? "" : "s"}` +
          (dupes > 0 ? `, skipped ${dupes} duplicate${dupes === 1 ? "" : "s"}` : "") +
          ` → ${res.positions} open positions.`,
        details: details.length > 0 ? details : undefined,
      });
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

      {loaded && accounts.length === 0 && !status && (
        <p className="text-[0.74rem] text-ink-soft leading-snug">
          No Trading 212 account found. Create one first (<code className="font-mono">./start.sh</code> seeds a
          test account).
        </p>
      )}

      {accounts.length > 1 && (
        <select
          value={accountId}
          onChange={(e) => setAccountId(e.target.value)}
          className="w-full mb-2 font-mono text-[0.78rem] bg-paper border border-line px-2 py-1.5 text-ink"
        >
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {a.display_name || a.broker}
            </option>
          ))}
        </select>
      )}

      {accounts.length > 0 && (
        <>
          <button
            type="button"
            onClick={() => inputRef.current?.click()}
            disabled={busy || !accountId}
            className="w-full text-[0.82rem] px-3 py-2 border border-ink bg-paper-raised hover:bg-gold-soft hover:border-gold disabled:opacity-50 disabled:cursor-wait"
          >
            {busy ? "Importing…" : "Upload T212 exports (.csv)"}
          </button>
          <input
            ref={inputRef}
            type="file"
            accept=".csv,text/csv"
            multiple
            onChange={handleFiles}
            className="hidden"
          />
          <p className="text-[0.74rem] text-ink-soft mt-2 leading-snug">
            Select several files at once. Trades that are already imported are skipped, so overlapping
            exports are safe.
          </p>
        </>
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
