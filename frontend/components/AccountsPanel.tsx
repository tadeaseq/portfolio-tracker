"use client";

import { useCallback, useEffect, useState } from "react";
import {
  backupUrl,
  clearBrokerAccount,
  getBrokerAccounts,
  renameBrokerAccount,
  type BrokerAccount,
} from "@/lib/api";

type Action = { id: string; kind: "rename" | "clear" | "delete" };

const dateFmt = (iso: string | null) =>
  iso ? new Date(iso.endsWith("Z") ? iso : `${iso}Z`).toLocaleDateString("cs-CZ", { day: "numeric", month: "numeric", year: "numeric" }) : "—";

function ago(iso: string | null): string {
  if (!iso) return "never";
  const days = Math.floor((Date.now() - new Date(iso.endsWith("Z") ? iso : `${iso}Z`).getTime()) / 86400000);
  return days <= 0 ? "today" : days === 1 ? "yesterday" : `${days} days ago`;
}

/**
 * Accounts and their data: how much is imported and when, rename, start over (clear the
 * imported trades) or delete an account - and a download of the whole database.
 */
export default function AccountsPanel({ refreshKey, onChanged }: { refreshKey: number; onChanged: () => void }) {
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [action, setAction] = useState<Action | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const load = useCallback(() => {
    getBrokerAccounts()
      .then(setAccounts)
      .catch(() => setMessage({ kind: "err", text: "Could not load the accounts." }));
  }, []);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  function start(id: string, kind: Action["kind"], current = "") {
    setAction({ id, kind });
    setText(kind === "rename" ? current : "");
    setMessage(null);
  }

  async function run(account: BrokerAccount) {
    if (!action) return;
    setBusy(true);
    try {
      if (action.kind === "rename") {
        await renameBrokerAccount(account.id, text.trim());
        setMessage({ kind: "ok", text: "Renamed." });
      } else {
        const r = await clearBrokerAccount(account.id, action.kind === "delete");
        setMessage({
          kind: "ok",
          text:
            action.kind === "delete"
              ? `Deleted ${account.display_name || account.broker} (${r.removed_transactions} trades).`
              : `Removed ${r.removed_transactions} trades - import the right files again.`,
        });
      }
      setAction(null);
      load();
      onChanged();
    } catch (err) {
      setMessage({ kind: "err", text: err instanceof Error ? err.message : "Failed." });
    } finally {
      setBusy(false);
    }
  }

  const name = (a: BrokerAccount) => a.display_name || a.broker;

  return (
    <section className="bg-paper-raised border border-line px-5 py-5 mt-7">
      <div className="flex justify-between items-start gap-4 flex-wrap mb-3">
        <div>
          <h2 className="font-serif font-semibold text-[1.05rem] mb-0.5">Accounts &amp; data</h2>
          <p className="text-[0.78rem] text-ink-soft m-0 max-w-[70ch]">
            What is imported where. Imported into the wrong account? Clear it and import the right files again.
          </p>
        </div>
        <a
          href={backupUrl}
          className="text-[0.8rem] px-3 py-1.5 border border-ink hover:bg-gold-soft hover:border-gold no-underline text-ink"
          title="The whole database as one file - keep it somewhere safe"
        >
          Download a backup (.db)
        </a>
      </div>

      {accounts.length === 0 ? (
        <p className="text-[0.8rem] text-ink-soft m-0">No accounts yet - add one in the Import panel.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[0.84rem] border-collapse">
            <thead>
              <tr className="text-left text-ink-soft text-xs">
                <th className="font-medium pb-2 px-2 border-b border-ink">Account</th>
                <th className="font-medium pb-2 px-2 border-b border-ink">Broker</th>
                <th className="font-medium pb-2 px-2 border-b border-ink text-right">Trades</th>
                <th className="font-medium pb-2 px-2 border-b border-ink">Last trade</th>
                <th className="font-medium pb-2 px-2 border-b border-ink">Last import</th>
                <th className="font-medium pb-2 px-2 border-b border-ink" />
              </tr>
            </thead>
            <tbody>
              {accounts.map((a) => {
                const open = action?.id === a.id ? action : null;
                const confirmed = open?.kind === "rename" ? text.trim().length > 0 : text.trim() === name(a);
                return (
                  <tr key={a.id} className="align-top">
                    <td className="py-2 px-2 border-b border-line">
                      <div className="font-medium">{name(a)}</div>
                      {open && (
                        <form
                          className="mt-2 flex flex-wrap items-center gap-2"
                          onSubmit={(e) => {
                            e.preventDefault();
                            if (confirmed && !busy) run(a);
                          }}
                        >
                          {open.kind !== "rename" && (
                            <span className="text-[0.74rem] text-loss basis-full">
                              {open.kind === "delete"
                                ? "Deletes the account and all its trades."
                                : "Removes all trades imported into this account."}{" "}
                              Type <strong>{name(a)}</strong> to confirm.
                            </span>
                          )}
                          <input
                            autoFocus
                            value={text}
                            onChange={(e) => setText(e.target.value)}
                            maxLength={80}
                            aria-label={open.kind === "rename" ? "New name" : "Account name to confirm"}
                            className="min-w-0 flex-1 text-[0.78rem] bg-paper border border-line px-2 py-1 text-ink"
                          />
                          <button
                            type="submit"
                            disabled={!confirmed || busy}
                            className={`text-[0.78rem] px-3 py-1 border disabled:opacity-40 ${
                              open.kind === "rename" ? "border-ink hover:bg-gold-soft" : "border-loss text-loss hover:bg-loss-bg"
                            }`}
                          >
                            {open.kind === "rename" ? "Save" : open.kind === "delete" ? "Delete" : "Clear"}
                          </button>
                          <button
                            type="button"
                            onClick={() => setAction(null)}
                            className="text-[0.78rem] px-2 py-1 text-ink-soft hover:text-ink"
                          >
                            Cancel
                          </button>
                        </form>
                      )}
                    </td>
                    <td className="py-2 px-2 border-b border-line font-mono text-[0.74rem] text-ink-soft">{a.broker}</td>
                    <td className="py-2 px-2 border-b border-line font-mono text-right">{a.trades}</td>
                    <td className="py-2 px-2 border-b border-line font-mono text-[0.78rem]">{dateFmt(a.last_trade_at)}</td>
                    <td className="py-2 px-2 border-b border-line font-mono text-[0.78rem]" title={dateFmt(a.last_import_at)}>
                      {ago(a.last_import_at)}
                    </td>
                    <td className="py-2 px-2 border-b border-line text-right whitespace-nowrap">
                      {!open && (
                        <span className="text-[0.74rem] space-x-3">
                          <button type="button" onClick={() => start(a.id, "rename", name(a))} className="text-ink-soft hover:text-ink underline underline-offset-2">
                            Rename
                          </button>
                          <button
                            type="button"
                            onClick={() => start(a.id, "clear")}
                            disabled={a.trades === 0}
                            className="text-ink-soft hover:text-loss underline underline-offset-2 disabled:opacity-40 disabled:no-underline"
                          >
                            Clear trades
                          </button>
                          <button type="button" onClick={() => start(a.id, "delete")} className="text-ink-soft hover:text-loss underline underline-offset-2">
                            Delete
                          </button>
                        </span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {message && <p className={`text-[0.78rem] font-mono mt-3 mb-0 ${message.kind === "ok" ? "text-gain" : "text-loss"}`}>{message.text}</p>}
    </section>
  );
}
