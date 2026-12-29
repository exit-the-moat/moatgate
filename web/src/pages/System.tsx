import { useState } from "react";
import { api, fmtBytes, fmtDuration, fmtTime, HostHealth, StateInfo } from "../api";
import { usePoll } from "../App";

export default function System({ state }: { state: StateInfo }) {
  const health = usePoll<HostHealth>("/api/host/health", 3000);
  const tel = usePoll<{ cards: any[]; instances: any[]; prefix_routing?: any; telemetry_paused?: boolean }>("/api/telemetry", 3000);
  const telHist = usePoll<{ data: any[] }>("/api/telemetry/history?minutes=30&limit=60", 5000);
  const storage = usePoll<any>("/api/storage", 5000);
  const builds = usePoll<{ data: any[] }>("/api/builds?limit=25", 5000);
  const licences = usePoll<{ notices: any[]; archived: { repo: string; files: string[] }[] }>("/api/licences", 0);

  const [diag, setDiag] = useState<any | null>(null);
  const [diagBusy, setDiagBusy] = useState(false);
  const [smokeRes, setSmokeRes] = useState<any | null>(null);
  const [smokeBusy, setSmokeBusy] = useState(false);
  const [pruneDays, setPruneDays] = useState(30);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  async function runDiagnose() {
    setDiagBusy(true);
    setErr(null);
    try {
      setDiag(await api("/api/cards/diagnose", { body: { reset_probe: false } }));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setDiagBusy(false);
    }
  }

  async function runSmoke(pid: string) {
    setSmokeBusy(true);
    setErr(null);
    try {
      setSmokeRes(await api(`/api/plugins/${pid}/smoke`, { body: {} }));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSmokeBusy(false);
    }
  }

  async function toggleTelemetryPause() {
    setErr(null);
    try {
      if (tel.data?.telemetry_paused) {
        await api("/api/telemetry/resume", { body: {} });
      } else {
        await api("/api/telemetry/pause?seconds=120", { body: {} });
      }
      tel.reload();
      health.reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  const h = health.data;
  const st = storage.data;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>System, diagnostics &amp; storage</h1>
          <p className="sub">Host health, Tenstorrent card telemetry &amp; diagnostics, storage reclamation, plugin build logs, and licence notices.</p>
        </div>
        <div className="row">
          <button className="btn" onClick={toggleTelemetryPause}>
            {tel.data?.telemetry_paused ? "Resume telemetry" : "Pause telemetry (2 min)"}
          </button>
          <button className="btn btn-primary" disabled={diagBusy} onClick={runDiagnose}>
            {diagBusy ? "Running diagnostics…" : "Run card diagnostics"}
          </button>
        </div>
      </header>

      {msg && <div className="note info">{msg}</div>}
      {err && <div className="note error">{err}</div>}

      <div className="split">
        <section className="wide panel" aria-label="Host health">
          <h2>Host health</h2>
          {h ? (
            <div className="col" style={{ gap: 10 }}>
              <div className="row">
                <div className="tile grow">
                  <strong>Host &amp; CPU</strong>
                  <span className="small">{h.hostname || "localhost"} · {h.cpu_threads} threads</span>
                  <span className="tiny muted">Load: {h.load_avg ? h.load_avg.join(" / ") : "n/a"} · Uptime: {fmtDuration(h.uptime_s)}</span>
                </div>
                <div className="tile grow">
                  <strong>Memory</strong>
                  <span className="small">{h.ram_used_gb ?? "?"} / {h.ram_total_gb} GB RAM</span>
                  <span className="tiny muted">
                    Swap: {h.swap_used_gb} / {h.swap_total_gb} GB · Hugepages:{" "}
                    {h.hugepages_1g_total != null && h.hugepages_1g_total > 0
                      ? `${h.hugepages_1g_total} × 1G (${h.hugepages_1g_free ?? "?"} free)`
                      : h.hugetlb_gb != null && h.hugetlb_gb > 0
                        ? `${h.hugetlb_gb} GB`
                        : `${h.hugepages_free ?? "n/a"}/${h.hugepages_total ?? "n/a"}`}
                  </span>
                </div>
                <div className="tile grow">
                  <strong>Disk ({h.disk.path})</strong>
                  <span className="small">{h.disk.used_gb} / {h.disk.total_gb} GB ({h.disk.pct_used}%)</span>
                  <span className="tiny muted">
                    {h.disk.free_gb} GB free
                    {h.models_disk && h.models_disk.total_gb !== h.disk.total_gb
                      ? ` · Models vol: ${h.models_disk.used_gb}/${h.models_disk.total_gb} GB`
                      : ""}
                  </span>
                </div>
              </div>
              <div className="row small muted">
                <span className={`badge ${h.tenstorrent.dev_present ? "teal" : "amber"}`}>
                  /dev/tenstorrent: {h.tenstorrent.dev_present ? h.tenstorrent.device_nodes.join(", ") || "present" : "not present"}
                </span>
                <span className="badge">Cards: {h.tenstorrent.cards_count}</span>
                <span className="badge">tt-smi: {h.tenstorrent.ttsmi_present ? "available" : "not installed"}</span>
                <span className="badge">Ready instances: {h.control_plane.ready_instances}/{h.control_plane.total_instances}</span>
                <span className="badge">Active jobs: {h.control_plane.active_jobs}</span>
              </div>
            </div>
          ) : (
            <span className="muted">Loading host metrics…</span>
          )}
        </section>

        <section className="side panel" aria-label="Prefix routing & cards">
          <h2>Live cards &amp; prefix cache</h2>
          <div className="col" style={{ gap: 6 }}>
            {(tel.data?.cards ?? []).map((c) => (
              <div key={c.index} className="row" style={{ justifyContent: "space-between" }}>
                <span className="mono small">Card {c.index}</span>
                <span className="small">
                  {c.temp_c != null ? `${c.temp_c} °C` : "temp n/a"} · {c.power_w != null ? `${c.power_w} W` : "pwr n/a"}
                </span>
                <span className={`badge ${c.busy ? "teal" : ""}`}>{c.busy ? "busy" : "idle"}</span>
              </div>
            ))}
            {tel.data?.prefix_routing && (
              <div className="note info" style={{ marginTop: 6 }}>
                Prefix routing: {tel.data.prefix_routing.hits} hits / {tel.data.prefix_routing.misses} misses
                {" "}({Math.round((tel.data.prefix_routing.hit_rate || 0) * 100)}% sticky)
              </div>
            )}
          </div>
        </section>
      </div>

      {diag && (
        <section className="panel" aria-label="Diagnostics report">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2>Card diagnostics</h2>
            <span className={`badge ${diag.ok ? "teal" : "amber"}`}>{diag.ok ? "all checks passed" : "warnings found"}</span>
          </div>
          <div className="col" style={{ gap: 4 }}>
            {diag.checks.map((ch: any) => (
              <div key={ch.name} className="row" style={{ justifyContent: "space-between" }}>
                <span className="mono small">{ch.name}</span>
                <span className="small">{ch.detail}</span>
                <span className={`badge ${ch.ok ? "teal" : "amber"}`}>{ch.ok ? "ok" : "warn"}</span>
              </div>
            ))}
          </div>
        </section>
      )}

      <section className="panel" aria-label="Storage management">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Storage &amp; cleanup</h2>
          <div className="row">
            <label className="row small">
              Prune unpinned outputs older than
              <input type="number" min={0} value={pruneDays} onChange={(e) => setPruneDays(+e.target.value)} style={{ width: 72 }} />
              days
            </label>
            <button
              className="btn btn-small"
              onClick={async () => {
                const res = await api("/api/storage/outputs/prune", { body: { older_than_days: pruneDays } });
                setMsg(`Pruned ${res.deleted} output(s), freed ${fmtBytes(res.freed_bytes)}.`);
                storage.reload();
              }}
            >
              Prune outputs
            </button>
          </div>
        </div>

        {st && (
          <div className="col" style={{ gap: 12 }}>
            <div className="row">
              {st.categories.map((cat: any) => (
                <div key={cat.name} className="tile" style={{ minWidth: 135 }}>
                  <strong>{cat.name}</strong>
                  <span className="mono small">{fmtBytes(cat.bytes)}</span>
                  <span className="tiny muted">{cat.files} files</span>
                </div>
              ))}
            </div>

            {st.weights.length > 0 && (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Model weights</th><th>Size</th><th>Files</th><th>Status</th><th /></tr></thead>
                  <tbody>
                    {st.weights.map((w: any) => (
                      <tr key={w.id}>
                        <td className="mono small">{w.id}</td>
                        <td className="mono small">{fmtBytes(w.bytes)}</td>
                        <td className="mono small">{w.files}</td>
                        <td>{w.in_use ? <span className="badge teal">in use</span> : w.partial ? <span className="badge amber">partial</span> : <span className="badge">idle</span>}</td>
                        <td>
                          {!w.in_use && (
                            <button
                              className="btn btn-small btn-danger"
                              onClick={async () => {
                                if (!window.confirm(`Delete downloaded weights '${w.id}'?`)) return;
                                try {
                                  await api(`/api/storage/weights/${w.id}`, { method: "DELETE" });
                                  storage.reload();
                                } catch (e) {
                                  setErr((e as Error).message);
                                }
                              }}
                            >
                              Delete
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {st.caches.length > 0 && (
              <div className="row">
                {st.caches.map((ca: any) => (
                  <div key={ca.name} className="chip" style={{ gap: 8 }}>
                    <span className="mono small">{ca.name} ({fmtBytes(ca.bytes)})</span>
                    <button
                      className="btn btn-small btn-danger"
                      onClick={() => api(`/api/storage/caches/${ca.name}`, { method: "DELETE" }).then(storage.reload)}
                    >
                      Clear
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      <div className="split">
        <section className="wide panel" aria-label="Smoke tests and builds">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2>Plugin smoke tests &amp; builds</h2>
            <div className="row">
              {state.plugins.slice(0, 6).map((p) => (
                <button key={p.id} className="btn btn-small" disabled={smokeBusy} onClick={() => runSmoke(p.id)}>
                  Smoke: {p.id}
                </button>
              ))}
            </div>
          </div>
          {smokeRes && (
            <div className={`note ${smokeRes.ok ? "info" : "error"}`}>
              <strong>{smokeRes.id}@{smokeRes.version}</strong>: {smokeRes.detail}
            </div>
          )}
          <div className="table-wrap">
            <table>
              <thead><tr><th>Plugin</th><th>Version</th><th>Kind</th><th>Status</th><th>Started</th></tr></thead>
              <tbody>
                {(builds.data?.data ?? []).map((b: any) => (
                  <tr key={b.id}>
                    <td className="mono small">{b.plugin_id}</td>
                    <td className="mono small">{b.version}</td>
                    <td>{b.kind}</td>
                    <td><span className={`badge ${b.status === "succeeded" ? "teal" : b.status === "failed" ? "red" : "amber"}`}>{b.status}</span></td>
                    <td className="small">{fmtTime(b.started)}</td>
                  </tr>
                ))}
                {(builds.data?.data ?? []).length === 0 && (
                  <tr><td colSpan={5} className="muted small">No runtime/compile builds recorded yet.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        <section className="side panel" aria-label="Telemetry history & licences">
          <h2>Licences &amp; recent samples</h2>
          {(licences.data?.notices ?? []).map((n: any) => (
            <div key={n.plugin_id} className="row" style={{ justifyContent: "space-between", alignItems: "center", gap: 8, padding: "4px 0" }}>
              <div>
                <strong className="small">{n.plugin_id}</strong>
                <div className="tiny muted">{n.licence_name} · {n.hosted_service}</div>
              </div>
              <div className="row" style={{ gap: 6, alignItems: "center" }}>
                <span className={`badge ${n.operator_terms_accepted ? "teal" : n.hosted_service === "notice" ? "amber" : ""}`}>
                  {n.operator_terms_accepted ? "terms accepted" : n.only_me ? "admin only" : "review"}
                </span>
                {n.hosted_service === "notice" && !n.operator_terms_accepted && (
                  <button
                    className="btn tiny"
                    title="Accept hosted-service operator terms to allow non-admin API keys"
                    onClick={async () => {
                      await api(`/api/licences/${encodeURIComponent(n.plugin_id)}/acknowledge`, {
                        body: { only_me: false, operator_terms_accepted: true },
                      });
                      licences.reload();
                    }}
                  >
                    Accept terms
                  </button>
                )}
              </div>
            </div>
          ))}
          {(telHist.data?.data ?? []).length > 0 && (
            <div className="tiny muted mono" style={{ marginTop: 8 }}>
              Latest {telHist.data?.data.length} telemetry sample(s) recorded in SQLite.
            </div>
          )}
        </section>
      </div>
    </>
  );
}
