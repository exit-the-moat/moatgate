import { useEffect, useRef, useState } from "react";
import { api, fmtDuration, SwitchInfo } from "../api";

const STATE_LABEL: Record<string, string> = { done: "✓ done", now: "● now", waiting: "waiting", failed: "✕ failed" };
const RESULT: Record<string, string> = {
  done: "Switch done. The new plan is serving.",
  rolled_back: "The switch failed and the previous plan was restored.",
  cancelled: "Cancelled. The previous plan was restored.",
  failed: "The switch failed.",
};

export default function Switching({ id }: { id?: string }) {
  const [sw, setSw] = useState<SwitchInfo | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const logRef = useRef<HTMLPreElement>(null);

  useEffect(() => {
    if (!id) return;
    // EventSource sends the session cookie (same origin); the server pushes a snapshot per change.
    const es = new EventSource(`/api/switches/${id}/events`);
    es.addEventListener("switch", (e) => setSw(JSON.parse((e as MessageEvent).data)));
    es.onerror = () => {
      es.close();
      api<SwitchInfo>(`/api/switches/${id}`).then(setSw).catch((x) => setErr(x.message));
    };
    return () => es.close();
  }, [id]);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [sw?.log.length]);

  if (!id) return <div className="note">No switch selected. <a href="#/plan">Back to the card plan</a></div>;
  if (err) return <div className="note error">{err}</div>;
  if (!sw) return <p className="muted">Loading…</p>;

  const running = sw.state === "running";
  const cur = sw.steps.find((s) => s.state === "now");
  const pct = Math.round(sw.progress * 100);
  const eta = Math.max(0, ...sw.items.filter((i) => i.action === "start" && i.state !== "ready").map((i) => i.expected_s ?? 0));

  return (
    <>
      <header className="page-head">
        <div className="col" style={{ gap: 6 }}>
          <span className="label amber">{running ? "Applying plan" : "Plan switch"}</span>
          <h1>{sw.plan.name}</h1>
          <p className="sub">Unchanged workloads keep running. Only the cards that change are stopped, reset if needed, and reloaded.</p>
        </div>
        {running ? (
          <button className="btn btn-danger" onClick={() => api(`/api/switches/${id}/cancel`, { method: "POST" }).catch((e) => setErr(e.message))}>
            Cancel and roll back
          </button>
        ) : (
          <a className="btn" href="#/plan">Back to the card plan</a>
        )}
      </header>

      <section aria-label="Overall progress" className="col" style={{ gap: 8 }}>
        <div className="row small" style={{ justifyContent: "space-between" }}>
          <span>
            {running ? `Step ${sw.current_step ?? "–"} of ${sw.steps.length} · ${cur?.name.toLowerCase() ?? "starting"}` : RESULT[sw.state] ?? sw.state}
          </span>
          <span className="mono muted">
            {fmtDuration(sw.elapsed_s)} elapsed{running && eta ? ` · last load of these took up to ${fmtDuration(eta)}` : ""}
          </span>
        </div>
        <div className="progress" role="progressbar" aria-label="Overall progress" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
          <div style={{ width: `${running ? Math.max(pct, 4) : 100}%`, background: sw.state === "done" || running ? undefined : "var(--red)" }} />
        </div>
        {sw.error && <div className="note error">{sw.error}</div>}
        {sw.warnings.map((w) => <div key={w} className="note">{w}</div>)}
      </section>

      <section aria-label="Steps" className="col" style={{ gap: 8 }}>
        {sw.steps.map((s, i) => (
          <div key={s.id} className={`step ${s.state}`}>
            <span className="st">{STATE_LABEL[s.state] ?? s.state}</span>
            <span><strong>{i + 1} · {s.name}</strong> <span className="small muted">{s.detail || s.hint}</span></span>
          </div>
        ))}
      </section>

      <section aria-label="Per card" className="col">
        <h2>Per card</h2>
        <div className="row" style={{ alignItems: "stretch" }}>
          {sw.items.map((it) => (
            <div key={it.key + it.action} className="tile grow" style={{ minWidth: 220, gap: 8 }}>
              <span className="label">{it.cards.length ? `Card${it.cards.length > 1 ? "s" : ""} ${it.cards.join("+")}` : "Host CPU"}</span>
              <strong>{it.label}</strong>
              <span className="small muted">{it.action} · {it.detail || it.phase}</span>
              {it.action !== "keep" && (
                <>
                  <div className="progress"><div style={{ width: `${(it.progress ?? 0) * 100}%` }} /></div>
                  <span className="tiny mono muted">
                    {it.phase} {Math.round((it.progress ?? 0) * 100)} %
                    {it.expected_s ? ` · expected ~${fmtDuration(it.expected_s)} (${it.expected_source})` : ""}
                  </span>
                </>
              )}
            </div>
          ))}
        </div>
      </section>

      <section aria-label="Log" className="col">
        <h2>Live log</h2>
        <pre className="log" ref={logRef}>{sw.log.join("\n")}</pre>
      </section>
      <div className="note info" role="note">
        If a card doesn't come up with a known device-open error, its linked card group is reset once and the load retried.
        After a second failure the previous plan is restored and the log stays here.
      </div>
    </>
  );
}
