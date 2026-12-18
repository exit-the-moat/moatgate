import { useEffect, useRef, useState } from "react";
import { api, fmtTime, StateInfo } from "../api";
import { usePoll } from "../App";

export default function Logs({ state }: { state: StateInfo }) {
  const [key, setKey] = useState(state.instances[0]?.key ?? "");
  const [lines, setLines] = useState<string[]>([]);
  const [evFilter, setEvFilter] = useState("");
  const pre = useRef<HTMLPreElement>(null);
  const activeRef = useRef(false);
  activeRef.current = state.instances.some((i) => i.key === key);
  const events = usePoll<{ data: { id: number; ts: number; kind: string; principal: string | null; detail: any }[] }>("/api/events?limit=200", 5000);

  useEffect(() => {
    if ((!key || !state.instances.some((i) => i.key === key)) && state.instances.length > 0) {
      setKey(state.instances[0].key);
    }
  }, [state.instances, key]);

  useEffect(() => {
    setLines([]);
    if (!key) return;
    let closed = false;
    let es: EventSource | null = null;
    let reconnectTimer: number | null = null;
    let attempt = 0;

    const connect = (isReconnect: boolean) => {
      if (closed) return;
      let pendingReset = isReconnect;
      es = new EventSource(`/api/instances/${encodeURIComponent(key)}/logs?follow=true`);
      es.addEventListener("log", (e) => {
        if (closed) return;
        attempt = 0;
        const line = JSON.parse((e as MessageEvent).data).line;
        if (pendingReset) {
          pendingReset = false;
          setLines([line]);
        } else {
          setLines((l) => [...l.slice(-1500), line]);
        }
      });
      es.onerror = () => {
        es?.close();
        es = null;
        if (closed) return;
        api<{ lines: string[] }>(`/api/instances/${encodeURIComponent(key)}/logs?lines=200`)
          .then((snap) => {
            if (closed) return;
            setLines(snap.lines.slice(-1500));
            if (activeRef.current) {
              const delay = Math.min(5000, Math.round(1500 * Math.pow(1.5, attempt++)));
              reconnectTimer = window.setTimeout(() => connect(true), delay);
            }
          })
          .catch(() => {
            if (closed || !activeRef.current) return;
            const delay = Math.min(5000, Math.round(1500 * Math.pow(1.5, attempt++)));
            reconnectTimer = window.setTimeout(() => connect(true), delay);
          });
      };
    };

    connect(false);
    return () => {
      closed = true;
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      es?.close();
    };
  }, [key]);
  useEffect(() => {
    if (pre.current) pre.current.scrollTop = pre.current.scrollHeight;
  }, [lines.length]);

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Logs</h1>
          <p className="sub">Live output of each running workload, and the event log (switches, resets, downloads, key changes).</p>
        </div>
      </header>
      <section className="panel">
        <label className="field" style={{ maxWidth: 520 }}>
          Instance
          <select value={key} onChange={(e) => setKey(e.target.value)}>
            {state.instances.map((i) => <option key={i.key} value={i.key}>{i.display_name} · {i.key}</option>)}
            {state.instances.length === 0 && <option value="">nothing running</option>}
          </select>
        </label>
        <pre className="log" ref={pre} style={{ maxHeight: 420 }}>{lines.join("\n") || "…"}</pre>
      </section>
      <section className="col">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Events</h2>
          <input type="search" placeholder="Filter events…" value={evFilter} onChange={(e) => setEvFilter(e.target.value)} style={{ maxWidth: 260 }} aria-label="Filter events" />
        </div>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Time</th><th>Event</th><th>By</th><th>Detail</th></tr></thead>
            <tbody>
              {(events.data?.data ?? [])
                .filter((e) => !evFilter || e.kind.toLowerCase().includes(evFilter.toLowerCase()) || JSON.stringify(e.detail).toLowerCase().includes(evFilter.toLowerCase()))
                .map((e) => (
                <tr key={e.id}>
                  <td className="small">{fmtTime(e.ts)}</td>
                  <td className="mono">{e.kind}</td>
                  <td className="small">{e.principal ?? ""}</td>
                  <td className="mono small" style={{ wordBreak: "break-all" }}>{JSON.stringify(e.detail).slice(0, 300)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
