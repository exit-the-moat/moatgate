import { useState } from "react";
import { api, fmtDuration, fmtTime, MODALITY_LABEL, StateInfo } from "../api";
import { usePoll } from "../App";

interface StoreEntry {
  id: string;
  name: string;
  summary: string;
  modality: string;
  repo: string;
  maintainer: string;
  trust: string;
  third_party_index: boolean;
  code_licence: string;
  models: { repo: string; licence: string; size_gb?: number | string }[];
  latest: { version: string; commit: string | null; topologies: any[] } | null;
  fit: { status: string; topologies: { topology: string; cards: number; status: string; reasons: string[]; unmeasured: string[] }[] };
  installed: string | null;
  local_override: boolean;
  update_available: boolean;
}
interface StoreResp {
  index: Record<string, { url: string; checked: number | null; verified_at: number | null; error: string | null; plugins: number }>;
  data: StoreEntry[];
  trust_note: string;
}
interface UpdatesResp {
  current: string;
  available: { version: string; date: string; changelog_url?: string; image_digest: string; impact: { incompatible_plugins: string[]; base_image_change: boolean; cache_rebuilds: { plugin: string; topology: string; expected_s: number | null; source: string }[] } }[];
  helper: { engine: string; heartbeat: number } | null;
  last_result: { status: string; version: string; detail: string } | null;
  state: { phase: string; version?: string; result?: { status: string; detail: string }; error?: string };
  manual_commands: Record<string, string[]>;
  backups: { time: string; version: string; reason: string }[];
}

const FIT: Record<string, [string, string]> = {
  fits_now: ["teal", "✓ fits now"],
  fits_other_plan: ["amber", "fits with a different plan"],
  untested: ["amber", "untested on this board"],
  no: ["red", "doesn't fit"],
};

export default function Plugins({ state, reloadState }: { state: StateInfo; reloadState: () => void }) {
  const [q, setQ] = useState("");
  const [modFilter, setModFilter] = useState("");
  const [fitsOnly, setFitsOnly] = useState(true);
  const store = usePoll<StoreResp>(`/api/store?fits_only=${fitsOnly}&q=${encodeURIComponent(q)}${modFilter ? `&modality=${encodeURIComponent(modFilter)}` : ""}`, 0);
  const all = usePoll<StoreResp>("/api/store", 0);
  const matrix = usePoll<{ data: { id: string; name: string; columns: Record<string, { status: string; reasons?: string[] }> }[] }>("/api/store/matrix", 0);
  const updates = usePoll<UpdatesResp>("/api/updates", 2000);
  const [review, setReview] = useState<string | null>(null);
  const [versionsByPid, setVersionsByPid] = useState<Record<string, string[]>>({});
  const [err, setErr] = useState<string | null>(null);
  const idx = store.data?.index.official;
  const u = updates.data;
  const newest = u?.available[0];
  const updating = u && !["idle", "done", "failed"].includes(u.state.phase);

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Plugins &amp; updates</h1>
          <p className="sub">Every model type is a plugin in its own repository. The signed index lists them; nothing from a plugin runs before you have reviewed and approved it.</p>
        </div>
      </header>

      {u && (newest || updating || u.state.result) && (
        <section aria-label="Moatgate update" className="panel" style={{ border: "1px solid var(--amber-line)" }}>
          {newest && !updating && (
            <div className="row" style={{ justifyContent: "space-between" }}>
              <div className="col" style={{ gap: 4 }}>
                <span className="label amber">Moatgate update available</span>
                <strong style={{ fontSize: 18 }}>Moatgate {newest.version} ({newest.date})</strong>
                <span className="small muted">You run {u.current}. Models, plugins and settings stay on /data; a backup is taken first and the old version is kept for rollback.</span>
                {newest.impact.incompatible_plugins.length > 0 && <span className="small amber">Becomes incompatible: {newest.impact.incompatible_plugins.join(", ")}</span>}
                {newest.impact.base_image_change && (
                  <span className="small amber">New tt-metal base: tensor caches will be rebuilt ({newest.impact.cache_rebuilds.map((c) => `${c.plugin}/${c.topology} ~${fmtDuration(c.expected_s)}`).join(", ")})</span>
                )}
                {newest.changelog_url && <a className="small" href={newest.changelog_url} target="_blank" rel="noreferrer">Changelog</a>}
              </div>
              {u.helper ? (
                <div className="row">
                  <button className="btn" onClick={() => api("/api/updates/apply", { body: { version: newest.version, when: "idle" } }).then(updates.reload).catch((e) => setErr(e.message))}>When idle</button>
                  <button className="btn btn-primary" onClick={() => window.confirm(`Update to ${newest.version} now? Running workloads are drained and stopped first.`) &&
                    api("/api/updates/apply", { body: { version: newest.version, when: "now" } }).then(updates.reload).catch((e) => setErr(e.message))}>Update now</button>
                </div>
              ) : (
                <div className="col small" style={{ gap: 4 }}>
                  <span className="amber">No host helper answered. Run on the host:</span>
                  <pre className="code">{(u.manual_commands.podman ?? []).join("\n")}</pre>
                </div>
              )}
            </div>
          )}
          {updating && <div className="note info">Update to {u.state.version}: {u.state.phase.replace(/_/g, " ")}…</div>}
          {u.state.result && !updating && (
            <div className={`note ${u.state.result.status === "updated" ? "info" : "error"}`}>Last update: {u.state.result.status}. {u.state.result.detail}</div>
          )}
          {u.state.error && <div className="note error">{u.state.error}</div>}
        </section>
      )}

      {err && <div className="note error">{err}</div>}

      <div className="split">
        <section aria-label="Installed plugins" className="wide col" style={{ gap: 10 }}>
          <h2>Installed</h2>
          {state.plugins.map((p) => {
            const e = all.data?.data.find((x) => x.id === p.id);
            return (
              <div key={p.id} className="tile">
                <div className="row" style={{ justifyContent: "space-between" }}>
                  <div className="col" style={{ gap: 2 }}>
                    <strong>{p.display_name} <span className="mono small muted">{p.id} {p.version}</span></strong>
                    <span className="small muted">
                      {p.source === "local" ? `local folder ${p.path} · unsigned` : `${e?.repo ?? "installed"}${p.commit ? ` · ${p.commit.slice(0, 10)}` : ""}`}
                    </span>
                  </div>
                  <div className="row" style={{ gap: 8 }}>
                    <span className={`badge ${p.trust === "official" ? "teal" : p.trust === "local" ? "" : "amber"}`}>{p.trust}</span>
                    {e?.update_available ? (
                      <button className="btn btn-small" onClick={() => setReview(p.id)}>Review update to {e.latest?.version}</button>
                    ) : p.source === "local" ? (
                      <span className="small muted">{e ? "local copy overrides the index" : "not in the index"}</span>
                    ) : (
                      <span className="small muted">up to date</span>
                    )}
                    {p.source === "installed" && (
                      <>
                        <button
                          className="btn btn-small"
                          onClick={() => api<{ installed: string[] }>(`/api/plugins/${p.id}/versions`).then((v) => setVersionsByPid((m) => ({ ...m, [p.id]: v.installed }))).catch((x) => setErr(x.message))}
                        >
                          Versions
                        </button>
                        <button className="btn btn-small btn-danger" onClick={() => {
                          if (!window.confirm(`Remove ${p.id}? Only the code is removed; caches and weights stay unless you tick them next.`)) return;
                          const caches = window.confirm("Also delete its tensor caches?");
                          const weights = window.confirm("Also delete weights no other plugin uses?");
                          api(`/api/plugins/${p.id}?caches=${caches}&weights=${weights}`, { method: "DELETE" }).then(reloadState).catch((x) => setErr(x.message));
                        }}>Remove</button>
                      </>
                    )}
                  </div>
                </div>
                {versionsByPid[p.id] && versionsByPid[p.id].length > 1 && (
                  <div className="row small" style={{ marginTop: 8 }}>
                    <span className="muted">Installed versions:</span>
                    {versionsByPid[p.id].map((v) => (
                      <button
                        key={v}
                        className={`chip ${v === p.version ? "on" : ""}`}
                        style={{ minHeight: 28, padding: "0 10px", fontSize: 12 }}
                        disabled={v === p.version}
                        onClick={() => api(`/api/plugins/${p.id}/rollback`, { body: { version: v } }).then(() => { reloadState(); setVersionsByPid({}); }).catch((x) => setErr(x.message))}
                      >
                        {v === p.version ? `${v} (active)` : `Roll back to ${v}`}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </section>

        <section aria-label="Find new plugins" className="side panel">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2>Find new plugins</h2>
            <span className="tiny muted">index {idx?.verified_at ? `verified ${fmtTime(idx.verified_at)}` : "not verified"}</span>
          </div>
          {idx?.error && <div className="note error">Index refused: {idx.error}</div>}
          <div className="row">
            <button className="btn btn-small" onClick={() => api("/api/store/refresh", { method: "POST" }).then(() => { store.reload(); all.reload(); matrix.reload(); })}>Check the index</button>
          </div>
          <div className="row">
            <label className="field grow">
              Search the index
              <input type="search" placeholder="model, type or maintainer" value={q} onChange={(e) => setQ(e.target.value)} />
            </label>
            <label className="field" style={{ width: 140 }}>
              Modality
              <select value={modFilter} onChange={(e) => setModFilter(e.target.value)}>
                <option value="">All</option>
                {["chat", "image", "video", "music", "tts", "stt"].map((m) => (
                  <option key={m} value={m}>{MODALITY_LABEL[m] ?? m}</option>
                ))}
              </select>
            </label>
          </div>
          <label className="check"><input type="checkbox" checked={fitsOnly} onChange={(e) => setFitsOnly(e.target.checked)} /><span>Only what fits this box</span></label>
          {(store.data?.data ?? []).map((e) => {
            const [cls, label] = FIT[e.fit.status] ?? ["", e.fit.status];
            const reasons = e.fit.topologies.flatMap((t) => t.reasons);
            const unmeasured = [...new Set(e.fit.topologies.flatMap((t) => t.unmeasured))];
            return (
              <div key={e.id} className="tile">
                <div className="row" style={{ justifyContent: "space-between" }}>
                  <strong>{e.name}</strong>
                  <span className="badge">{MODALITY_LABEL[e.modality] ?? e.modality}</span>
                </div>
                <span className="small muted">{e.summary}</span>
                <span className="tiny muted">
                  {e.latest ? `v${e.latest.version} · ` : ""}{e.maintainer} · <span className={e.trust === "official" ? "teal" : "amber"}>{e.trust}</span>
                  {e.third_party_index ? " · third-party index" : ""} · code {e.code_licence}
                </span>
                <span className={`small ${cls}`}>{label}</span>
                {reasons.length > 0 && <span className="tiny muted">{[...new Set(reasons)].join("; ")}</span>}
                {unmeasured.length > 0 && <span className="tiny muted">unmeasured: {unmeasured.join(", ")}</span>}
                {e.local_override && <span className="tiny muted">a local dev folder with this id is in use and overrides an installed copy</span>}
                {e.installed ? <span className="tiny teal">installed {e.installed}</span> : (
                  <button className="btn btn-small" onClick={() => setReview(e.id)} disabled={e.fit.status === "no"}>Review and install</button>
                )}
              </div>
            );
          })}
          {store.data && store.data.data.length === 0 && <p className="small muted">Nothing matches.</p>}
          <div className="note info" role="note">{store.data?.trust_note ?? "Plugins contain code that runs on your machine."}</div>
        </section>
      </div>

      <section aria-label="What runs on my box" className="col">
        <h2>What runs on my box?</h2>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Plugin</th><th>CPU</th><th>1 card</th><th>2 cards</th><th>3 cards</th><th>4 cards</th></tr></thead>
            <tbody>
              {(matrix.data?.data ?? []).map((r) => (
                <tr key={r.id}>
                  <td>{r.name}</td>
                  {["0", "1", "2", "3", "4"].map((c) => {
                    const cell = r.columns[c];
                    const [cls, label] = FIT[cell?.status] ?? ["muted", cell?.status === "n/a" ? "–" : cell?.status ?? "–"];
                    return <td key={c} className={`small ${cls}`} title={cell?.reasons?.join("; ")}>{label}</td>;
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {review && <Review id={review} onClose={() => { setReview(null); store.reload(); all.reload(); reloadState(); }} />}
    </>
  );
}

function Review({ id, onClose }: { id: string; onClose: () => void }) {
  const r = usePoll<any>(`/api/store/${id}/review`, 0);
  const [ok, setOk] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<any>(null);
  const [err, setErr] = useState<string | null>(null);
  const d = r.data;
  return (
    <div className="modal-back" role="dialog" aria-modal="true" aria-label={`Review ${id}`}>
      <div className="modal">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Review {id}{d ? ` ${d.version}` : ""}</h2>
          <button className="btn btn-small" onClick={onClose}>Close</button>
        </div>
        {r.error && <div className="note error">{r.error}</div>}
        {!d && !r.error && <p className="muted">Fetching the pinned commit (nothing is run)…</p>}
        {d && (
          <>
            <div className="note info">{d.trust_note}</div>
            <dl className="kv">
              <dt>Trust</dt><dd>{d.trust}{d.third_party_index ? " · third-party index" : ""}</dd>
              <dt>Repository</dt><dd>{d.repo}</dd>
              <dt>Commit</dt><dd>{d.commit ?? "not pinned (fake mode copy)"}</dd>
              <dt>Tree sha256</dt><dd>{d.tree_sha256} {d.verified ? "· matches the index" : "· NOT verified"}</dd>
              <dt>Installed</dt><dd>{d.installed_version ?? "no"}</dd>
              <dt>Licence</dt><dd>{d.licence.spdx}{d.licence.summary ? ` · ${d.licence.summary}` : ""}</dd>
              <dt>Permissions</dt><dd>network at runtime: {String(d.permissions.network_at_runtime)} · writes: {d.permissions.writes.join(", ") || "nothing"} · host RAM: {String(d.permissions.host_ram_gb)}</dd>
              <dt>Build</dt><dd>{d.build.kind}{d.build.steps.length ? `: ${d.build.steps.join("; ")}` : ""}</dd>
            </dl>
            {d.licence.restrictions.length > 0 && <div className="note">{d.licence.restrictions.join(" · ")}</div>}
            {d.notes.map((n: string) => <div key={n} className="note">{n}</div>)}
            {d.models.length > 0 && (
              <div className="col small" style={{ gap: 4 }}>
                <strong>Weights it can download (separate licence acceptance later)</strong>
                {d.models.map((m: any) => <span key={m.repo} className="mono">{m.repo}@{m.revision} · {m.licence}</span>)}
              </div>
            )}
            {d.build_sh && (<><strong className="small">build/build.sh</strong><pre className="code">{d.build_sh}</pre></>)}
            {d.diff && (<><strong className="small">Changes against the installed version</strong><pre className="code">{["added", "changed", "removed"].map((k) => `${k}: ${d.diff[k].join(", ") || "none"}`).join("\n")}</pre></>)}
            {d.changelog && (<><strong className="small">CHANGELOG</strong><pre className="code" style={{ maxHeight: 200 }}>{d.changelog}</pre></>)}
            <details>
              <summary className="small">Full manifest</summary>
              <pre className="code">{JSON.stringify(d.manifest, null, 2)}</pre>
            </details>
            {result ? (
              <div className={`note ${result.active ? "info" : "error"}`}>
                {result.active ? `Installed and active: ${result.selftest.detail}.` : `Installed but NOT active: the self-test failed (${result.selftest.detail}).`}
              </div>
            ) : (
              <>
                <label className="check"><input type="checkbox" checked={ok} onChange={(e) => setOk(e.target.checked)} /><span>I reviewed this plugin and trust its authors to run code on this machine.</span></label>
                {err && <div className="note error">{err}</div>}
                <button className="btn btn-primary" disabled={!ok || busy} onClick={async () => {
                  setBusy(true);
                  setErr(null);
                  try {
                    setResult(await api(`/api/store/${id}/install`, { body: { version: d.version, approve: true } }));
                  } catch (e) {
                    setErr((e as Error).message);
                  } finally {
                    setBusy(false);
                  }
                }}>{busy ? "Installing and running the self-test…" : "Approve and install"}</button>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}
