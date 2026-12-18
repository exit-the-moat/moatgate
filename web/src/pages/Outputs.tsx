import { useState } from "react";
import { api, fmtBytes, fmtTime, OutputItem } from "../api";
import { usePoll } from "../App";

export default function Outputs() {
  const [kind, setKind] = useState<string>("all");
  const [metaId, setMetaId] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const query = kind === "all" ? "/api/outputs?limit=120" : `/api/outputs?kind=${encodeURIComponent(kind)}&limit=120`;
  const outputs = usePoll<{ data: OutputItem[] }>(query, 5000);

  async function togglePin(item: OutputItem) {
    setErr(null);
    try {
      await api(`/api/outputs/${item.id}`, { method: "PATCH", body: { pinned: !item.pinned } });
      outputs.reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  async function remove(item: OutputItem) {
    if (!window.confirm(`Delete output "${item.id}" and its sidecar metadata from disk?`)) return;
    setErr(null);
    try {
      await api(`/api/outputs/${item.id}`, { method: "DELETE" });
      outputs.reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  const list = outputs.data?.data ?? [];
  return (
    <>
      <header className="page-head">
        <div>
          <h1>Outputs gallery</h1>
          <p className="sub">Generated images, edits, videos, and music saved on disk with embedded PNG/WAV provenance and <code>.meta.json</code> sidecars.</p>
        </div>
        <div className="row">
          {([["all", "All"], ["image", "Images"], ["image_edit", "Edits"], ["video", "Videos"], ["music", "Music"]] as const).map(([k, lbl]) => (
            <button key={k} className={`chip ${kind === k ? "on" : ""}`} onClick={() => setKind(k)}>
              {lbl}
            </button>
          ))}
        </div>
      </header>

      {err && <div className="note error">{err}</div>}
      {outputs.error && <div className="note error">{outputs.error}</div>}

      {list.length === 0 ? (
        <div className="panel">
          <p className="muted">No saved outputs yet. Generate images, video clips, or music tracks from the Playground or <code>/v1/*</code> API.</p>
        </div>
      ) : (
        <div className="row" style={{ alignItems: "stretch" }}>
          {list.map((o) => (
            <div key={o.id} className="panel" style={{ flex: "1 1 320px", maxWidth: 440, justifyContent: "space-between" }}>
              <div className="col" style={{ gap: 8 }}>
                <div className="row" style={{ justifyContent: "space-between" }}>
                  <div className="row">
                    <span className="badge teal">{o.kind}</span>
                    <span className="badge">{o.model}</span>
                    {o.pinned && <span className="badge amber">pinned</span>}
                  </div>
                  <span className="tiny mono muted">{fmtBytes(o.size_bytes)}</span>
                </div>

                {o.mime.startsWith("image/") && o.url && (
                  <img src={o.url} alt={o.prompt || o.model} style={{ width: "100%", borderRadius: 8, maxHeight: 260, objectFit: "contain", background: "#060e18" }} />
                )}
                {o.mime.startsWith("video/") && o.url && (
                  <video controls poster={o.poster_url || undefined} src={o.url} style={{ width: "100%", borderRadius: 8, maxHeight: 260, background: "#060e18" }} />
                )}
                {o.mime.startsWith("audio/") && o.url && (
                  <audio controls src={o.url} style={{ width: "100%" }} />
                )}

                {o.prompt && <p className="small" style={{ margin: 0 }}>{o.prompt.slice(0, 180)}</p>}
                <span className="tiny muted">{fmtTime(o.created)} · by {o.principal ?? "unknown"}</span>

                {metaId === o.id && (
                  <pre className="code" style={{ maxHeight: 180, overflow: "auto" }}>
                    {JSON.stringify(o.metadata, null, 2)}
                  </pre>
                )}
              </div>

              <div className="row" style={{ justifyContent: "space-between", marginTop: 6 }}>
                <div className="row">
                  <button className="btn btn-small" onClick={() => togglePin(o)}>{o.pinned ? "Unpin" : "Pin"}</button>
                  <button className="btn btn-small" onClick={() => setMetaId(metaId === o.id ? null : o.id)}>
                    {metaId === o.id ? "Hide metadata" : "Provenance"}
                  </button>
                  {o.url && <a className="btn btn-small" href={o.url} download>Download</a>}
                </div>
                <button className="btn btn-small btn-danger" onClick={() => remove(o)}>Delete</button>
              </div>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
