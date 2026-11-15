import { useState } from "react";
import { api, StateInfo } from "../api";
import { usePoll } from "../App";

export default function Settings({ state, onLogout }: { state: StateInfo; onLogout: () => void }) {
  const [pw, setPw] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const voices = usePoll<{ data: { id: string; name: string; bytes: number }[] }>("/api/voices", 0);
  const health = usePoll<{ version: string; links?: Record<string, string> }>("/api/health", 0);
  const [vName, setVName] = useState("");
  const [vText, setVText] = useState("");
  const [vFile, setVFile] = useState<File | null>(null);
  const [consent, setConsent] = useState(false);
  const inv = state.inventory;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Settings</h1>
          <p className="sub">Admin password, voice references, and what Moatgate detected on this host.</p>
        </div>
        <button className="btn" onClick={() => api("/api/auth/logout", { method: "POST" }).finally(onLogout)}>Sign out</button>
      </header>
      {msg && <div className="note info">{msg}</div>}

      <div className="split">
        <section className="wide panel" aria-label="Hardware">
          <h2>Hardware</h2>
          <p className="small muted">{inv.source}</p>
          {inv.warnings.map((w) => <div key={w} className="note">{w}</div>)}
          <div className="table-wrap">
            <table>
              <thead><tr><th>Card</th><th>Board</th><th>PCIe</th><th>Usable DRAM</th><th>Firmware</th><th>Links</th></tr></thead>
              <tbody>
                {inv.cards.map((c) => (
                  <tr key={c.index}>
                    <td>{c.index}{c.enabled ? "" : " (disabled)"}</td>
                    <td>{c.board}</td>
                    <td className="mono">{c.pcie}</td>
                    <td className="mono">{c.dram_usable_gb != null ? `${c.dram_usable_gb} GB` : "unmeasured"}</td>
                    <td className="mono">{c.firmware ?? "?"}</td>
                    <td className="mono">{inv.links.filter((l) => l.a === c.index || l.b === c.index).map((l) => (l.a === c.index ? l.b : l.a)).join(", ") || "none"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="small muted">Reset unit: all cards in a linked group ({inv.linked_groups.map((g) => g.join("+")).join(", ") || "none"}). A per-card reset is not verified yet.</p>
        </section>

        <section className="side panel" aria-label="Password">
          <h2>Admin password</h2>
          <label className="field">New password (8+ characters)<input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="new-password" /></label>
          <button className="btn" disabled={pw.length < 8} onClick={() => api("/api/auth/password", { body: { password: pw } }).then(() => { setPw(""); setMsg("Password changed."); }).catch((e) => setMsg(e.message))}>Change password</button>
        </section>
      </div>

      <section className="panel" aria-label="About">
        <h2>About</h2>
        <p className="small muted">Moatgate {health.data?.version ?? ""}. Updates and plugins are only accepted when their signatures and hashes check out; these links are pointers.</p>
        <div className="row small">
          {Object.entries(health.data?.links ?? {}).map(([k, v]) => (
            <a key={k} href={v} target="_blank" rel="noreferrer">{k}: {v.replace(/^https:\/\//, "")}</a>
          ))}
        </div>
      </section>

      <section className="panel" aria-label="Voices">
        <h2>Voice references (text to speech)</h2>
        <p className="small muted">A short WAV of a voice plus its transcript. Voice references are personal data: they stay on this box and are never shipped. Only upload a voice with the speaker's consent.</p>
        {(voices.data?.data ?? []).map((v) => (
          <div key={v.id} className="row" style={{ justifyContent: "space-between" }}>
            <span>{v.name} <span className="mono small muted">{v.id}</span></span>
            <button className="btn btn-small btn-danger" onClick={() => api(`/api/voices/${v.id}`, { method: "DELETE" }).then(voices.reload)}>Delete</button>
          </div>
        ))}
        <div className="row" style={{ alignItems: "flex-end" }}>
          <label className="field" style={{ minWidth: 180 }}>Name<input type="text" value={vName} onChange={(e) => setVName(e.target.value)} /></label>
          <label className="field grow">Transcript<input type="text" value={vText} onChange={(e) => setVText(e.target.value)} /></label>
          <label className="field">WAV file<input type="file" accept="audio/wav" onChange={(e) => setVFile(e.target.files?.[0] ?? null)} /></label>
        </div>
        <label className="check"><input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} /><span>The speaker has agreed that this voice may be cloned on this machine.</span></label>
        <button className="btn" disabled={!vName || !vText || !vFile || !consent} onClick={() => {
          const fd = new FormData();
          fd.append("file", vFile!);
          fd.append("name", vName);
          fd.append("transcript", vText);
          fd.append("consent", "true");
          api("/api/voices", { form: fd }).then(() => { voices.reload(); setVName(""); setVText(""); setConsent(false); }).catch((e) => setMsg(e.message));
        }}>Upload voice</button>
      </section>
    </>
  );
}
