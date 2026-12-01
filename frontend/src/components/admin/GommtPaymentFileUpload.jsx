// v8z.9 (owner, 1 Dec): upload the Go-MMT extranet payments file (.csv / .xlsx) - for when the
// "MMT Payment(Wire) Confirmation" mail does not come. Used on OTA Payments (admin) and on the
// "Go-MMT Payment File" page (the accountant, while Settings -> Accountant access allows it).
// Server: POST /ota/payments/upload-file, GET /ota/payments/file-uploads (services/ota_payment_file.py).
import React, { useCallback, useEffect, useRef, useState } from "react";
import { FaFileUpload } from "react-icons/fa";
import { Chip, PrimaryButton, Spinner, money } from "./BackofficeUI";
import { uploadGommtPaymentFile, getPaymentFileStatus } from "../../api/ota";

const FROM = { mail: "Payment mail", file: "Extranet file", manual: "Added by hand" };

const Th = ({ children, right }) => (
  <th className={`px-3 py-2 font-semibold text-slate-300 text-xs uppercase ${right ? "text-right" : "text-left"}`}>{children}</th>
);
const Td = ({ children, right, className = "" }) => (
  <td className={`px-3 py-2 align-top ${right ? "text-right whitespace-nowrap" : ""} ${className}`}>{children}</td>
);

function ResultChip({ r }) {
  if (r.status === "already_recorded") return <Chip tone="neutral">Already in the PMS</Chip>;
  if (r.status === "skipped") return <Chip tone="warn">Skipped</Chip>;
  if (r.bookings_linked) return <Chip tone="ok">Saved · {r.bookings_linked} booking(s) linked</Chip>;
  return <Chip tone="warn">Saved · bookings to choose</Chip>;
}

export default function GommtPaymentFileUpload({ onUploaded, showList = true }) {
  const fileRef = useRef(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [res, setRes] = useState(null);
  const [list, setList] = useState({ loading: showList, error: "", data: null });

  const loadList = useCallback(async () => {
    setList((s) => ({ ...s, loading: true, error: "" }));
    try { setList({ loading: false, error: "", data: await getPaymentFileStatus() }); }
    catch (e) { setList({ loading: false, error: e.message || "Could not load", data: null }); }
  }, []);
  useEffect(() => { if (showList) loadList(); }, [showList, loadList]);

  const upload = async (f) => {
    if (!f) return;
    setBusy(true); setErr(""); setRes(null);
    try {
      const r = await uploadGommtPaymentFile(f);
      setRes(r);
      onUploaded?.(r);
      if (showList) loadList();
    } catch (e) { setErr(e.message || "Upload failed"); }
    setBusy(false);
  };

  return (
    <div>
      <ol className="list-decimal ml-5 text-sm text-slate-300 space-y-1 mb-4">
        <li>On the <b>Go-MMT extranet</b> open <b>Payments</b> and download the settled payments file
          (it is named like <span className="font-mono text-xs">hotel_payment_settled_details_….csv</span>).</li>
        <li>Upload it here. Transfers already in the PMS are skipped, so the same or an overlapping file can be uploaded again.</li>
        <li>The file says how many bookings each transfer paid, not which ones. When the stays that checked in since the
          previous transfer match the count and the amount exactly, they are linked at once; otherwise the admin
          chooses them on <b>OTA Payments → Payments</b>. If Go-MMT's payment mail comes later, its booking list replaces the choice.</li>
      </ol>
      <input ref={fileRef} type="file" className="hidden" accept=".csv,.xlsx,text/csv"
        onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; upload(f); }} />
      <PrimaryButton onClick={() => fileRef.current?.click()} disabled={busy}>
        <FaFileUpload size={12} /> {busy ? "Reading…" : "Upload Go-MMT payments file (.csv / .xlsx)"}
      </PrimaryButton>
      {err && <div className="mt-3 text-sm text-red-300">{err}</div>}

      {res && (
        <div className="mt-4">
          <div className="text-sm text-slate-200 mb-2">
            <b>{res.rows}</b> transfer(s) in the file: <b>{res.stored}</b> new, <b>{res.already_recorded}</b> already in the PMS.
            {res.stored > 0 && <> Bookings linked automatically for <b>{res.linked_automatically}</b>
              {res.need_bookings > 0 && <>; <b className="text-amber-300">{res.need_bookings}</b> wait for the admin to choose their bookings</>}.</>}
          </div>
          {res.errors?.length > 0 && (
            <div className="text-xs text-amber-300 mb-2">
              {res.errors.map((e) => <div key={e.line}>Line {e.line} ({e.utr}): {e.error}</div>)}
            </div>
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-slate-900/40"><tr><Th>Paid on</Th><Th>Reference</Th><Th right>Amount</Th><Th right>Bookings</Th><Th>Result</Th></tr></thead>
              <tbody className="divide-y divide-slate-700/60">
                {res.results.map((r) => (
                  <tr key={r.utr}>
                    <Td>{r.payment_date}</Td>
                    <Td className="font-mono text-xs">{r.utr}</Td>
                    <Td right>{money(r.amount)}</Td>
                    <Td right>{r.bookings_settled ?? "?"}</Td>
                    <Td><ResultChip r={r} />{r.reason && <div className="text-xs text-slate-400 mt-1">{r.reason}</div>}</Td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {showList && (
        <div className="mt-6">
          <h3 className="text-sm font-semibold text-slate-300 mb-2">
            Latest Go-MMT transfers in the PMS{list.data?.last_payment_date ? ` (newest ${list.data.last_payment_date})` : ""}
          </h3>
          {list.loading ? <Spinner className="p-6" /> : list.error ? (
            <div className="text-sm text-red-300">{list.error}</div>
          ) : !list.data?.rows?.length ? (
            <div className="text-sm text-slate-400">No Go-MMT transfer is recorded yet.</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="bg-slate-900/40"><tr><Th>Paid on</Th><Th>Reference</Th><Th right>Amount</Th><Th right>Bookings</Th><Th>Came from</Th></tr></thead>
                <tbody className="divide-y divide-slate-700/60">
                  {list.data.rows.map((r) => (
                    <tr key={r.id}>
                      <Td>{r.payment_date}</Td>
                      <Td className="font-mono text-xs">{r.utr}</Td>
                      <Td right>{money(r.amount)}</Td>
                      <Td right>
                        {r.bookings_linked}{r.bookings_settled != null ? ` of ${r.bookings_settled}` : ""}
                        {r.needs_bookings && <div><Chip tone="warn">to choose</Chip></div>}
                      </Td>
                      <Td>{FROM[r.source] || r.source}{r.state === "received" && <span className="ml-2"><Chip tone="ok">In bank</Chip></span>}</Td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
