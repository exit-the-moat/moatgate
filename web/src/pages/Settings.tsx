import { useState } from "react";
import { api, Inventory, StateInfo } from "../api";
import { usePoll } from "../App";

export default function Settings({ state, onLogout }: { state: StateInfo; onLogout: () => void }) {
  const [curPw, setCurPw] = useState("");
  const [pw, setPw] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const voices = usePoll<{ data: { id: string; name: string; bytes: number }[] }>("/api/voices", 0);
  const totp = usePoll<{ enabled: boolean; has_pending: boolean; recovery_remaining: number }>("/api/auth/totp", 0);
  const [totpSetup, setTotpSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [totpCode, setTotpCode] = useState("");
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null);
  const [disPw, setDisPw] = useState("");
  const [disCode, setDisCode] = useState("");
  const health = usePoll<{ version: string; links?: Record<string, string> }>("/api/health", 0);
  const [vName, setVName] = useState("");
  const [vText, setVText] = useState("");
  const [vFile, setVFile] = useState<File | null>(null);
  const [consent, setConsent] = useState(false);
  const [linksEdit, setLinksEdit] = useState(() => state.inventory.links.map((l) => `${l.a}-${l.b}`).join(", "));
  const [disabledEdit, setDisabledEdit] = useState<number[]>(() => state.inventory.cards.filter((c) => !c.enabled).map((c) => c.index));
  const [idxName, setIdxName] = useState("");
  const [idxUrl, setIdxUrl] = useState("");
  const [idxKey, setIdxKey] = useState("");
  const inv = state.inventory;
  const attributions = [...new Set(state.plugins.map((p) => p.licence.attribution).filter(Boolean) as string[])];

  async function saveOverride() {
    setErr(null);
    setMsg(null);
    try {
      const links = linksEdit
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
        .map((s) => s.split("-").map((x) => parseInt(x.trim(), 10)))
        .filter((pair) => pair.length === 2 && !pair.some(Number.isNaN));
      await api("/api/inventory/override", { method: "PUT", body: { links, disabled: disabledEdit } });
      setMsg("Hardware override saved.");
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Settings</h1>
          <p className="sub">Admin password, hardware overrides, card resets, extra indexes, and voice references.</p>
        </div>
        <button className="btn" onClick={() => api("/api/auth/logout", { method: "POST" }).finally(onLogout)}>Sign out</button>
      </header>
      {msg && <div className="note info">{msg}</div>}
      {err && <div className="note error">{err}</div>}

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
          <div className="row" style={{ justifyContent: "space-between" }}>
            <p className="small muted">Reset unit: all cards in a linked group ({inv.linked_groups.map((g) => g.join("+")).join(", ") || "none"}). Per-card reset is not verified yet.</p>
            <div className="row">
              {inv.linked_groups.map((g) => (
                <button
                  key={g.join("+")}
                  className="btn btn-small"
                  onClick={() => window.confirm(`Reset linked card group ${g.join("+")}? Refused if any card is in use.`) &&
                    api("/api/cards/reset", { body: { cards: g } }).then((r) => setMsg(r.ok ? `Reset cards ${r.cards.join("+")}: ${r.output}` : `Reset failed: ${r.output}`)).catch((e) => setErr(e.message))}
                >
                  Reset {g.join("+")}
                </button>
              ))}
            </div>
          </div>
          <details>
            <summary className="small">Inventory override (links / disabled cards)</summary>
            <div className="col" style={{ marginTop: 10 }}>
              <label className="field">
                Link pairs (comma-separated, e.g. 0-1, 1-2, 2-3, 3-0)
                <input type="text" value={linksEdit} onChange={(e) => setLinksEdit(e.target.value)} />
              </label>
              <div className="row">
                <span className="small muted">Disabled cards:</span>
                {inv.cards.map((c) => (
                  <label key={c.index} className="check">
                    <input
                      type="checkbox"
                      checked={disabledEdit.includes(c.index)}
                      onChange={(e) => setDisabledEdit(e.target.checked ? [...disabledEdit, c.index] : disabledEdit.filter((x) => x !== c.index))}
                    />
                    <span>Card {c.index}</span>
                  </label>
                ))}
              </div>
              <div className="row">
                <button className="btn btn-small" onClick={saveOverride}>Apply override</button>
                <button
                  className="btn btn-small"
                  onClick={() => {
                    setErr(null);
                    setMsg(null);
                    api<Inventory>("/api/inventory/override", { method: "DELETE" })
                      .then((fresh) => {
                        setLinksEdit(fresh.links.map((l) => `${l.a}-${l.b}`).join(", "));
                        setDisabledEdit(fresh.cards.filter((c) => !c.enabled).map((c) => c.index));
                        setMsg("Override cleared.");
                      })
                      .catch((e) => setErr(e.message));
                  }}
                >
                  Clear override
                </button>
              </div>
            </div>
          </details>
        </section>

        <section className="side col" aria-label="Security">
          <div className="panel">
            <h2>Change password</h2>
            <label className="field">Current password<input type="password" value={curPw} onChange={(e) => setCurPw(e.target.value)} autoComplete="current-password" /></label>
            <label className="field">New password (8+ characters)<input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="new-password" /></label>
            <button
              className="btn"
              disabled={!curPw || pw.length < 8}
              onClick={() => api("/api/auth/password", { body: { current_password: curPw, password: pw } })
                .then(() => { setCurPw(""); setPw(""); setErr(null); setMsg("Password changed. Sign in again with your new password."); onLogout(); })
                .catch((e) => setErr(e.message))}
            >
              Change password
            </button>
          </div>

          <div className="panel" aria-label="Two-Factor Authentication">
            <div className="row" style={{ justifyContent: "space-between" }}>
              <h2>Two-Factor (TOTP)</h2>
              <span className={`badge ${totp.data?.enabled ? "teal" : ""}`}>
                {totp.data?.enabled ? "enabled" : "off"}
              </span>
            </div>
            {!totp.data?.enabled && !totpSetup && (
              <button
                className="btn btn-primary"
                onClick={() => api<{ secret: string; otpauth_uri: string }>("/api/auth/totp/setup", { body: {} })
                  .then((r) => { setTotpSetup(r); setRecoveryCodes(null); setErr(null); })
                  .catch((e) => setErr(e.message))}
              >
                Set up TOTP authenticator
              </button>
            )}
            {totpSetup && !totp.data?.enabled && (
              <div className="col" style={{ gap: 8 }}>
                <div className="note info">Add this secret key or `otpauth://` URI to your authenticator app, then enter a 6-digit code below.</div>
                <label className="field">
                  Base32 secret
                  <div className="row" style={{ flexWrap: "nowrap" }}>
                    <input type="text" readOnly value={totpSetup.secret} className="mono" />
                    <button className="btn btn-small" onClick={() => navigator.clipboard.writeText(totpSetup.secret)}>Copy</button>
                  </div>
                </label>
                <label className="field">
                  Provisioning URI
                  <div className="row" style={{ flexWrap: "nowrap" }}>
                    <input type="text" readOnly value={totpSetup.otpauth_uri} className="mono small" />
                    <button className="btn btn-small" onClick={() => navigator.clipboard.writeText(totpSetup.otpauth_uri)}>Copy</button>
                  </div>
                </label>
                <label className="field">
                  6-digit code
                  <input type="text" value={totpCode} onChange={(e) => setTotpCode(e.target.value)} placeholder="123456" />
                </label>
                <div className="row">
                  <button
                    className="btn btn-primary"
                    disabled={totpCode.trim().length < 6}
                    onClick={() => api<{ enabled: boolean; recovery_codes: string[] }>("/api/auth/totp/enable", { body: { code: totpCode } })
                      .then((r) => { setRecoveryCodes(r.recovery_codes); setTotpSetup(null); setTotpCode(""); totp.reload(); setMsg("TOTP 2FA enabled."); })
                      .catch((e) => setErr(e.message))}
                  >
                    Verify &amp; enable
                  </button>
                  <button className="btn btn-small" onClick={() => setTotpSetup(null)}>Cancel</button>
                </div>
              </div>
            )}
            {recoveryCodes && (
              <div className="col" style={{ gap: 6 }}>
                <div className="note amber">Recovery codes (shown once — save them offline):</div>
                <pre className="code">{recoveryCodes.join("\n")}</pre>
              </div>
            )}
            {totp.data?.enabled && (
              <div className="col" style={{ gap: 8 }}>
                <span className="small muted">{totp.data.recovery_remaining} single-use recovery code(s) remaining.</span>
                <label className="field">Current password<input type="password" value={disPw} onChange={(e) => setDisPw(e.target.value)} /></label>
                <label className="field">TOTP or recovery code<input type="text" value={disCode} onChange={(e) => setDisCode(e.target.value)} /></label>
                <button
                  className="btn btn-danger btn-small"
                  disabled={!disPw || disCode.trim().length < 6}
                  onClick={() => api("/api/auth/totp/disable", { body: { password: disPw, code: disCode } })
                    .then(() => { setDisPw(""); setDisCode(""); setRecoveryCodes(null); totp.reload(); setMsg("TOTP 2FA disabled."); })
                    .catch((e) => setErr(e.message))}
                >
                  Disable TOTP
                </button>
              </div>
            )}
          </div>
        </section>
      </div>

      <section className="panel" aria-label="About">
        <h2>About</h2>
        <p className="small muted">Moatgate {health.data?.version ?? ""}. Updates and plugins are only accepted when their signatures and hashes check out; these links are pointers.</p>
        {attributions.length > 0 && (
          <div className="note info">Model notices: {attributions.join(" · ")}</div>
        )}
        <div className="row small">
          {Object.entries(health.data?.links ?? {}).map(([k, v]) => (
            <a key={k} href={v} target="_blank" rel="noreferrer">{k}: {v.replace(/^https:\/\//, "")}</a>
          ))}
        </div>
      </section>

      <section className="panel" aria-label="Third-party plugin indexes">
        <h2>Third-party plugin indexes</h2>
        <p className="small muted">Add a community or private minisign-signed index. Takes effect after a restart.</p>
        <div className="row" style={{ alignItems: "flex-end" }}>
          <label className="field" style={{ minWidth: 140 }}>Name<input type="text" value={idxName} onChange={(e) => setIdxName(e.target.value)} placeholder="my-index" /></label>
          <label className="field grow">Index URL<input type="text" value={idxUrl} onChange={(e) => setIdxUrl(e.target.value)} placeholder="https://example.com/moatgate-index" /></label>
          <label className="field grow">Minisign public key<input type="text" value={idxKey} onChange={(e) => setIdxKey(e.target.value)} placeholder="RW..." /></label>
          <button className="btn" disabled={!idxName || !idxUrl || !idxKey} onClick={() => api("/api/store/indexes", { body: { name: idxName, url: idxUrl, pubkey: idxKey } }).then((r) => { setMsg(r.note || "Index added."); setIdxName(""); setIdxUrl(""); setIdxKey(""); }).catch((e) => setErr(e.message))}>Add index</button>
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
          api("/api/voices", { form: fd })
            .then(() => { voices.reload(); setVName(""); setVText(""); setConsent(false); setErr(null); setMsg("Voice uploaded."); })
            .catch((e) => { setMsg(null); setErr(e.message); });
        }}>Upload voice</button>
      </section>
    </>
  );
}
