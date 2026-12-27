import { useMemo, useState } from "react";
import { api, MODALITY_LABEL, StateInfo } from "../api";
import { usePoll } from "../App";

interface Weight {
  key: string;
  repo: string;
  revision: string;
  size_gb: number | string;
  licence: string;
  gated: boolean;
  plugins: string[];
  modality: string;
  plugin_licence: { spdx: string; summary: string; restrictions: string[]; osi?: boolean | null; attribution?: string | null; ai_disclosure?: boolean };
  state: string;
  progress: number;
  error: string | null;
  licence_accepted: { by: string; ts: number; licence: string } | null;
  quantize?: { entry: string[]; label: string; format: string; cache_subdir?: string | null; keep_raw?: boolean; notes?: string | null } | null;
}
interface NameRow {
  name: string;
  plugin: string;
  modality: string;
  display_name: string;
  state: string;
  settings: Record<string, any>;
  weights_ready: boolean;
}
interface ModelsResp {
  weights: Weight[];
  names: NameRow[];
  hf_token_set: boolean;
  disk: { total?: number; used?: number; free?: number; warn?: boolean };
}

const FILTERS: [string, string[] | null][] = [
  ["All", null],
  ["Chat & code", ["chat"]],
  ["Speech", ["tts", "stt"]],
  ["Music", ["music"]],
  ["Image", ["image"]],
  ["Video", ["video"]],
];

function gb(b?: number) {
  return b == null ? "?" : `${(b / 1e9).toFixed(0)} GB`;
}

export default function Models({ state }: { state: StateInfo }) {
  const { data, reload } = usePoll<ModelsResp>("/api/models", 1500);
  const [filter, setFilter] = useState(0);
  const [q, setQ] = useState("");
  const [sel, setSel] = useState<string | null>(null);
  const [accept, setAccept] = useState(false);
  const [token, setToken] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const [custom, setCustom] = useState("");

  const list = useMemo(() => {
    const mods = FILTERS[filter][1];
    return (data?.weights ?? []).filter((w) => (!mods || mods.includes(w.modality)) && (!q || w.repo.toLowerCase().includes(q.toLowerCase())));
  }, [data, filter, q]);
  const w = data?.weights.find((x) => x.key === sel) ?? null;
  const pluginsFor = (w: Weight) => state.plugins.filter((p) => w.plugins.includes(p.id));

  async function download() {
    if (!w) return;
    setMsg(null);
    try {
      if (token) {
        await api("/api/secrets/hf-token", { method: "PUT", body: { token } });
        setToken("");
      }
      await api("/api/downloads", { body: { repo: w.repo, revision: w.revision, accept_licence: accept } });
      setAccept(false);
      reload();
    } catch (e) {
      setMsg((e as Error).message);
    }
  }

  async function setting(n: NameRow, patch: Record<string, any>) {
    try {
      const base = {
        load_on_demand: !!n.settings?.load_on_demand,
        sampling_policy_openai: n.settings?.sampling_policy_openai ?? "reject",
        sampling_policy_anthropic: n.settings?.sampling_policy_anthropic ?? "clamp",
      };
      await api(`/api/models/${encodeURIComponent(n.name)}/settings`, { method: "PUT", body: { ...base, ...patch } });
      reload();
    } catch (e) {
      setMsg((e as Error).message);
    }
  }

  const disk = data?.disk ?? {};
  const usedPct = disk.total ? (100 * (disk.used ?? 0)) / disk.total : 0;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Models &amp; downloads</h1>
          <p className="sub">Weights are not part of the image. Pick a model, read its licence, download it to your models volume. Converted weights and caches are built here and never shared.</p>
        </div>
        <div className="col" style={{ gap: 6, minWidth: 220 }}>
          <span className="small muted">models volume · {gb(disk.used)} of {gb(disk.total)}</span>
          <div className={`progress ${disk.warn ? "amber" : ""}`} aria-hidden="true"><div style={{ width: `${usedPct}%` }} /></div>
          {disk.warn && <span className="tiny amber">over 85 % full</span>}
        </div>
      </header>

      <div className="row">
        {FILTERS.map(([label], i) => (
          <button key={label} className={`chip ${filter === i ? "on" : ""}`} onClick={() => setFilter(i)}>{label}</button>
        ))}
        <label className="field grow" style={{ minWidth: 200, maxWidth: 320 }}>
          <span className="sr-only">Search</span>
          <input type="search" placeholder="model name" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search models" />
        </label>
      </div>

      <div className="split">
        <section aria-label="Model list" className="wide col" style={{ gap: 10 }}>
          {list.map((x) => (
            <button
              key={x.key}
              className="tile"
              style={{ textAlign: "left", border: sel === x.key ? "2px solid var(--teal)" : "2px solid transparent", cursor: "pointer", color: "var(--text)" }}
              onClick={() => {
                setSel(x.key);
                setAccept(false);
              }}
            >
              <div className="row" style={{ justifyContent: "space-between" }}>
                <div className="col" style={{ gap: 2 }}>
                  <strong>{x.repo}</strong>
                  <span className="small muted">
                    {MODALITY_LABEL[x.modality]} · for {x.plugins.join(", ")} · revision {x.revision}
                  </span>
                </div>
                <span className="badge">{x.licence}</span>
                <StateBadge w={x} />
              </div>
              {(x.state === "downloading" || x.state === "quantizing") && <div className="progress"><div style={{ width: `${x.progress * 100}%` }} /></div>}
            </button>
          ))}
          {list.length === 0 && <p className="muted">No weights match. Weights appear here when an installed plugin declares them.</p>}
          <div className="tile">
            <strong>Add a model by Hugging Face id</strong>
            <span className="small muted">Only models that an installed plugin declares can be downloaded: the plugin has to know how to run them.</span>
            <div className="row">
              <input type="text" className="grow" placeholder="org/repo" value={custom} onChange={(e) => setCustom(e.target.value)} aria-label="Hugging Face id" style={{ maxWidth: 360 }} />
              <button
                className="btn"
                onClick={() => {
                  const hit = data?.weights.find((x) => x.repo.toLowerCase() === custom.trim().toLowerCase());
                  if (hit) setSel(hit.key);
                  else setMsg(`${custom || "That id"} is not declared by any installed plugin. Install a plugin that supports it first (Plugins & updates).`);
                }}
              >
                Find
              </button>
            </div>
          </div>
        </section>

        <aside aria-label="Licence" className="side panel">
          {!w ? (
            <p className="muted small">Select a model to see its licence and download it.</p>
          ) : (
            <>
              <span className="label amber">
                {w.state === "downloaded" ? (w.licence_accepted ? "Downloaded" : "On disk · accept licence") : "Before you download"}
              </span>
              <h2 style={{ overflowWrap: "anywhere" }}>{w.repo}</h2>
              <dl className="kv">
                <dt>Source</dt><dd><a href={`https://huggingface.co/${w.repo}`} target="_blank" rel="noreferrer">huggingface.co/{w.repo}</a></dd>
                <dt>Revision</dt><dd>{w.revision}</dd>
                <dt>Size</dt><dd>{typeof w.size_gb === "number" ? `${w.size_gb} GB` : w.size_gb}</dd>
                <dt>Cards</dt><dd>{pluginsFor(w).flatMap((p) => p.topologies.map((t) => (t.cards ? `${t.cards}` : "CPU"))).filter((v, i, a) => a.indexOf(v) === i).join(" or ") || "?"}</dd>
                <dt>First load</dt><dd>{w.quantize ? `${w.quantize.label} (runs locally after HF download — weights are never redistributed)` : "builds a local weight cache once"}</dd>
              </dl>
              <div className="note info">
                <div className="col" style={{ gap: 6 }}>
                  <span>Licence: <strong>{w.licence}</strong>{w.plugin_licence.summary ? ` · ${w.plugin_licence.summary}` : ""}</span>
                  <div className="row" style={{ gap: 6 }}>
                    {w.plugin_licence.osi === false && <span className="badge amber">non-OSI: explicit acceptance required</span>}
                    {w.plugin_licence.ai_disclosure && <span className="badge">AI disclosure required on outputs</span>}
                    {w.plugin_licence.attribution && <span className="badge teal">Attribution: {w.plugin_licence.attribution}</span>}
                  </div>
                  {w.plugin_licence.restrictions.map((r) => <span key={r}>• {r}</span>)}
                  <span className="tiny">Summary, not legal advice: read the model card of this exact revision.</span>
                </div>
              </div>
              {w.licence_accepted && (
                <span className="tiny muted">Accepted by {w.licence_accepted.by} on {new Date(w.licence_accepted.ts * 1000).toLocaleString()}</span>
              )}
              {((w.state !== "downloaded" && w.state !== "downloading" && w.state !== "verifying" && w.state !== "quantizing") || (w.state === "downloaded" && !w.licence_accepted)) && (
                <>
                  <label className="check">
                    <input type="checkbox" checked={accept} onChange={(e) => setAccept(e.target.checked)} />
                    <span>
                      {w.quantize
                        ? "I have read the upstream licence, confirm I am authorized to download and use this model from Hugging Face in my jurisdiction, and accept it for this machine."
                        : "I have read the licence and accept it for this machine."}
                    </span>
                  </label>
                  {w.gated && w.state !== "downloaded" && (
                    <label className="field">
                      Hugging Face token (gated model{data?.hf_token_set ? "; one is stored" : ""})
                      <input type="password" placeholder="stored on the box, never shown again" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
                    </label>
                  )}
                  <button className="btn btn-primary" disabled={!accept} onClick={download}>
                    {w.state === "downloaded"
                      ? "Accept licence to enable"
                      : w.quantize
                        ? "Accept, download & quantize"
                        : "Accept and download"}
                  </button>
                </>
              )}
              {(w.state === "downloading" || w.state === "quantizing") && (
                <button className="btn" onClick={() => api("/api/downloads/cancel", { body: { repo: w.repo, revision: w.revision } }).then(reload)}>
                  {w.state === "quantizing" ? "Cancel quantization" : "Cancel download"}
                </button>
              )}
              {w.state === "downloaded" && (
                <div className="row" style={{ gap: 8 }}>
                  {w.quantize && (
                    <button
                      className="btn"
                      onClick={() => api("/api/downloads/quantize", { body: { repo: w.repo, revision: w.revision } }).then(reload).catch((e) => setMsg(e.message))}
                    >
                      Re-quantize locally
                    </button>
                  )}
                  <button
                    className="btn btn-danger"
                    onClick={() => window.confirm(`Delete ${w.repo} from the models volume?`) &&
                      api("/api/downloads/delete", { body: { repo: w.repo, revision: w.revision } }).then(reload).catch((e) => setMsg(e.message))}
                  >
                    Delete weights
                  </button>
                </div>
              )}
              {w.error && <div className="note error">{w.error}</div>}
            </>
          )}
          {msg && <div className="note error">{msg}</div>}
        </aside>
      </div>

      <section className="col" aria-label="Model names">
        <h2>Model names and serving rules</h2>
        <p className="small muted">Load on demand is off by default: a request for a model that isn't loaded is rejected with the preset that would load it. With it on, a request loads the model only if its cards are idle.</p>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Name</th><th>Plugin</th><th>State</th><th>Weights</th><th>Load on demand</th><th>Sampling outside the model's range</th></tr></thead>
            <tbody>
              {(data?.names ?? []).map((n) => (
                <tr key={n.name}>
                  <td className="mono">{n.name}</td>
                  <td>{n.display_name}</td>
                  <td>{n.state === "ready" ? <span className="teal dot">ready</span> : n.state.replace("_", " ")}</td>
                  <td>{n.weights_ready ? "ready" : <span className="amber">missing</span>}</td>
                  <td>
                    <label className="check">
                      <input type="checkbox" checked={!!n.settings.load_on_demand} onChange={(e) => setting(n, { load_on_demand: e.target.checked })} />
                      <span className="small">{n.settings.load_on_demand ? "on" : "off"}</span>
                    </label>
                  </td>
                  <td>
                    {n.modality === "chat" ? (
                      <div className="row small" style={{ gap: 8 }}>
                        <span>OpenAI</span>
                        <select value={n.settings.sampling_policy_openai ?? "reject"} onChange={(e) => setting(n, { sampling_policy_openai: e.target.value })} style={{ width: "auto", minHeight: 34 }}>
                          <option value="reject">reject (400)</option>
                          <option value="clamp">clamp + warn</option>
                        </select>
                        <span>Messages</span>
                        <select value={n.settings.sampling_policy_anthropic ?? "clamp"} onChange={(e) => setting(n, { sampling_policy_anthropic: e.target.value })} style={{ width: "auto", minHeight: 34 }}>
                          <option value="clamp">clamp + warn</option>
                          <option value="reject">reject (400)</option>
                        </select>
                      </div>
                    ) : (
                      <span className="muted small">n/a</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}

function StateBadge({ w }: { w: Weight }) {
  if (w.state === "downloaded") {
    if (!w.licence_accepted) return <span className="badge amber">on disk · accept licence</span>;
    return <span className="badge teal">{w.quantize ? "✓ downloaded & quantized" : "✓ downloaded"}</span>;
  }
  if (w.state === "downloading") return <span className="badge amber">downloading {Math.round(w.progress * 100)} %</span>;
  if (w.state === "verifying") return <span className="badge amber">checking sha256</span>;
  if (w.state === "quantizing") return <span className="badge amber">quantizing {Math.round(w.progress * 100)} %</span>;
  if (w.state === "failed") return <span className="badge red">failed</span>;
  return <span className="badge amber">licence to accept</span>;
}
