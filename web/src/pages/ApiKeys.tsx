import { useEffect, useState } from "react";
import { api, ApiError, fmtTime, StateInfo } from "../api";
import { usePoll } from "../App";

interface Key {
  id: string;
  name: string;
  owner: string;
  hint: string;
  scopes: { admin?: boolean; models?: string[] | null; modalities?: string[] | null };
  claude_aliases: { enabled: boolean; map: Record<string, string> };
  rate_limit_rpm: number | null;
  last_used: number | null;
  revoked: number | null;
  created: number;
}

const ROUTES: [string, string, string][] = [
  ["POST /v1/chat/completions", "chat", "OpenAI"],
  ["POST /v1/audio/speech", "tts", "OpenAI"],
  ["POST /v1/audio/transcriptions", "stt", "OpenAI"],
  ["POST /v1/audio/music", "music", "Async job"],
  ["POST /v1/images/generations", "image", "OpenAI"],
  ["POST /v1/images/edits", "image", "OpenAI"],
  ["POST /v1/videos", "video", "Async job"],
  ["POST /v1/messages", "chat", "Messages API"],
  ["POST /v1/messages/count_tokens", "chat", "Messages API"],
];

function allowed(k: Key) {
  if (k.scopes.admin) return "everything (admin)";
  const parts = [];
  parts.push(k.scopes.models ? `models ${k.scopes.models.join(", ")}` : "all models");
  if (k.scopes.modalities) parts.push(k.scopes.modalities.join(" + ") + " only");
  return parts.join(" · ");
}

export default function ApiKeys({ state }: { state: StateInfo }) {
  const keys = usePoll<{ data: Key[] }>("/api/keys", 0);
  const users = usePoll<{ data: { username: string; role: string; email: string; disabled: number; totp_enabled?: number; created: number; last_seen: number | null }[] }>("/api/users", 0);
  const oidc = usePoll<{ enabled: boolean; issuer_url: string; client_id: string; redirect_uri: string; default_role: string; scopes: string; client_secret_set: boolean }>("/api/auth/oidc", 0);
  const [show, setShow] = useState(false);
  const [showUserModal, setShowUserModal] = useState(false);
  const [noticeModal, setNoticeModal] = useState<{ plugin: string; message: string } | null>(null);
  const [created, setCreated] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [oidcEnabled, setOidcEnabled] = useState(false);
  const [oidcIssuer, setOidcIssuer] = useState("");
  const [oidcClientId, setOidcClientId] = useState("");
  const [oidcSecret, setOidcSecret] = useState("");
  const [oidcRole, setOidcRole] = useState("user");
  const [oidcMsg, setOidcMsg] = useState<string | null>(null);

  useEffect(() => {
    if (oidc.data) {
      setOidcEnabled(!!oidc.data.enabled);
      setOidcIssuer(oidc.data.issuer_url || "");
      setOidcClientId(oidc.data.client_id || "");
      setOidcRole(oidc.data.default_role || "user");
    }
  }, [oidc.data]);
  const origin = window.location.origin;
  const live = (modality: string) => state.instances.some((i) => i.state === "ready" && i.modality === modality);
  const chatModel = state.instances.find((i) => i.modality === "chat")?.model_names[0] ?? "<model>";

  const py = `from openai import OpenAI
client = OpenAI(base_url="${origin}/v1", api_key="sk-mg-…")
r = client.chat.completions.create(
    model="${chatModel}",
    messages=[{"role": "user", "content": "Hi"}])

import anthropic   # Messages-API-compatible; answers come from the local model
a = anthropic.Anthropic(base_url="${origin}", api_key="sk-mg-…")
a.messages.create(model="${chatModel}", max_tokens=256,
                  messages=[{"role": "user", "content": "Hi"}])`;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>API, keys &amp; access</h1>
          <p className="sub">OpenAI- and Messages-API-compatible endpoints for every running workload. Point an OpenAI or Anthropic SDK, or your own code, at it. Moatgate is not Claude: answers come from the local models.</p>
        </div>
      </header>

      <div className="split">
        <section aria-label="Connect" className="wide panel">
          <h2>Connect</h2>
          <label className="field">
            OpenAI base URL
            <div className="row" style={{ flexWrap: "nowrap" }}>
              <input type="text" readOnly value={`${origin}/v1`} />
              <button className="btn" onClick={() => navigator.clipboard.writeText(`${origin}/v1`)}>Copy</button>
            </div>
          </label>
          <label className="field">
            Anthropic base URL (the SDK adds /v1/messages itself)
            <div className="row" style={{ flexWrap: "nowrap" }}>
              <input type="text" readOnly value={origin} />
              <button className="btn" onClick={() => navigator.clipboard.writeText(origin)}>Copy</button>
            </div>
          </label>
          <pre className="code">{py}</pre>
          <div className="note info">
            Any OpenAI-compatible client: base URL {origin}/v1 and a key; chat, audio and images use the same URL. Clients that strip headers can use {origin}/openai/v1 and {origin}/anthropic.
          </div>
        </section>

        <section aria-label="Endpoints" className="side panel">
          <h2>Endpoints</h2>
          {ROUTES.map(([r, mod, fam]) => (
            <div key={r} className="row" style={{ justifyContent: "space-between" }}>
              <span className="mono small">{r}{fam !== "OpenAI" ? " · " + fam : ""}</span>
              {live(mod) ? <span className="badge teal">live</span> : <span className="badge">no model loaded</span>}
            </div>
          ))}
          <div className="row" style={{ justifyContent: "space-between" }}>
            <span className="mono small">GET /v1/models</span>
            <span className="badge teal">live</span>
          </div>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <span className="mono small">/api/* · plan, models, keys</span>
            <span className="badge amber">admin only</span>
          </div>
          <a className="small" href="/api/docs" target="_blank" rel="noreferrer">OpenAPI reference →</a>
        </section>
      </div>

      <section aria-label="API keys" className="col">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>API keys</h2>
          <button className="btn btn-primary" onClick={() => { setShow(true); setCreated(null); }}>New key</button>
        </div>
        {err && <div className="note error">{err}</div>}
        <div className="table-wrap">
          <table>
            <thead><tr><th>Name</th><th>Key</th><th>Owner</th><th>Allowed</th><th>claude-* aliases</th><th>Limit</th><th>Last used</th><th><span className="sr-only">Actions</span></th></tr></thead>
            <tbody>
              {(keys.data?.data ?? []).map((k) => (
                <tr key={k.id} style={{ opacity: k.revoked ? 0.5 : 1 }}>
                  <td>{k.name}</td>
                  <td className="mono">{k.hint}</td>
                  <td>{k.owner}</td>
                  <td className="small">{allowed(k)}</td>
                  <td className="small">{k.claude_aliases.enabled ? Object.entries(k.claude_aliases.map).map(([a, b]) => `${a} → ${b}`).join(", ") : "off"}</td>
                  <td className="mono">{k.rate_limit_rpm ? `${k.rate_limit_rpm}/min` : "none"}</td>
                  <td className="small">{fmtTime(k.last_used)}</td>
                  <td>
                    {k.revoked ? <span className="muted small">revoked</span> : (
                      <button className="btn btn-small btn-danger" onClick={() => window.confirm(`Revoke "${k.name}"? Clients using it stop working.`) &&
                        api(`/api/keys/${k.id}`, { method: "DELETE" }).then(keys.reload).catch((e) => setErr(e.message))}>Revoke</button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section aria-label="Sign-in & RBAC" className="col">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Local users &amp; RBAC</h2>
          <button className="btn btn-primary" onClick={() => setShowUserModal(true)}>New user</button>
        </div>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Username</th><th>Role</th><th>Email</th><th>2FA</th><th>Status</th><th>Last seen</th><th /></tr></thead>
            <tbody>
              {(users.data?.data ?? []).map((u) => (
                <tr key={u.username}>
                  <td className="mono">{u.username}</td>
                  <td>
                    <select
                      value={u.role}
                      disabled={u.username === "admin"}
                      onChange={(e) => api(`/api/users/${u.username}`, { method: "PATCH", body: { role: e.target.value } }).then(users.reload).catch((ex) => setErr(ex.message))}
                    >
                      {["admin", "operator", "user", "viewer"].map((r) => <option key={r} value={r}>{r}</option>)}
                    </select>
                  </td>
                  <td className="small">{u.email || "–"}</td>
                  <td><span className={`badge ${u.totp_enabled ? "teal" : ""}`}>{u.totp_enabled ? "TOTP on" : "off"}</span></td>
                  <td><span className={`badge ${u.disabled ? "red" : "teal"}`}>{u.disabled ? "disabled" : "active"}</span></td>
                  <td className="small">{fmtTime(u.last_seen)}</td>
                  <td className="row">
                    {!!u.totp_enabled && (
                      <button
                        className="btn btn-small"
                        onClick={() => window.confirm(`Reset 2FA for '${u.username}'?`) && api(`/api/users/${u.username}/totp`, { method: "DELETE" }).then(users.reload)}
                      >
                        Reset 2FA
                      </button>
                    )}
                    {u.username !== "admin" && (
                      <>
                        <button
                          className="btn btn-small"
                          onClick={() => api(`/api/users/${u.username}`, { method: "PATCH", body: { disabled: !u.disabled } }).then(users.reload)}
                        >
                          {u.disabled ? "Enable" : "Disable"}
                        </button>
                        <button
                          className="btn btn-small btn-danger"
                          onClick={() => window.confirm(`Delete user '${u.username}'?`) && api(`/api/users/${u.username}`, { method: "DELETE" }).then(users.reload)}
                        >
                          Delete
                        </button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <details className="panel" aria-label="OIDC / SSO">
        <summary style={{ cursor: "pointer", fontWeight: 600 }}>
          Optional SSO: OpenID Connect / Entra ID (not required; username + password + TOTP works standalone) ·{" "}
          <span className={`badge ${oidcEnabled ? "teal" : ""}`}>{oidcEnabled ? "enabled" : "disabled"}</span>
        </summary>
        <div className="col" style={{ marginTop: 12 }}>
          <div className="row">
            <label className="check">
              <input type="checkbox" checked={oidcEnabled} onChange={(e) => setOidcEnabled(e.target.checked)} />
              <span>Enable OIDC SSO</span>
            </label>
            <label className="field grow">Issuer URL<input type="url" value={oidcIssuer} onChange={(e) => setOidcIssuer(e.target.value)} placeholder="https://login.microsoftonline.com/<tenant>/v2.0" /></label>
            <label className="field">Client ID<input type="text" value={oidcClientId} onChange={(e) => setOidcClientId(e.target.value)} /></label>
            <label className="field">Client secret{oidc.data?.client_secret_set ? " (saved)" : ""}<input type="password" value={oidcSecret} onChange={(e) => setOidcSecret(e.target.value)} placeholder="write-only" /></label>
            <label className="field">Default role
              <select value={oidcRole} onChange={(e) => setOidcRole(e.target.value)}>
                {["viewer", "user", "operator", "admin"].map((r) => <option key={r}>{r}</option>)}
              </select>
            </label>
          </div>
          <div className="row">
            <button
              className="btn btn-primary"
              onClick={async () => {
                setOidcMsg(null);
                try {
                  await api("/api/auth/oidc", {
                    method: "PUT",
                    body: { enabled: oidcEnabled, issuer_url: oidcIssuer, client_id: oidcClientId, client_secret: oidcSecret || undefined, default_role: oidcRole },
                  });
                  setOidcSecret("");
                  setOidcMsg("OIDC configuration saved.");
                  oidc.reload();
                } catch (e) {
                  setErr((e as Error).message);
                }
              }}
            >
              Save OIDC config
            </button>
            {oidcMsg && <span className="small teal">{oidcMsg}</span>}
          </div>
        </div>
      </details>

      {show && (
        <NewKey
          state={state}
          onClose={() => setShow(false)}
          onCreated={(k) => { setCreated(k); keys.reload(); }}
          onRequireNotice={(plugin, message) => setNoticeModal({ plugin, message })}
          created={created}
        />
      )}
      {showUserModal && (
        <NewUserModal
          onClose={() => setShowUserModal(false)}
          onCreated={() => { setShowUserModal(false); users.reload(); }}
          onRequireNotice={(plugin, message) => setNoticeModal({ plugin, message })}
        />
      )}
      {noticeModal && (
        <div className="modal-back" role="dialog" aria-modal="true" aria-label="Hosted service notice">
          <div className="modal">
            <h2>Hosted-service operator notice ({noticeModal.plugin})</h2>
            <div className="note amber">{noticeModal.message}</div>
            <p className="small">Confirm that this instance complies with the model licence terms for shared or non-admin access.</p>
            <div className="row">
              <button
                className="btn btn-primary"
                onClick={async () => {
                  await api(`/api/licences/${noticeModal.plugin}/acknowledge`, {
                    body: { only_me: false, operator_terms_accepted: true },
                  });
                  setNoticeModal(null);
                }}
              >
                Accept operator terms &amp; unlock
              </button>
              <button className="btn" onClick={() => setNoticeModal(null)}>Cancel</button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}

function NewUserModal({ onClose, onCreated, onRequireNotice }: { onClose: () => void; onCreated: () => void; onRequireNotice: (plugin: string, msg: string) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState("user");
  const [email, setEmail] = useState("");
  const [err, setErr] = useState<string | null>(null);

  async function submit() {
    setErr(null);
    try {
      await api("/api/users", { body: { username, password, role, email } });
      onCreated();
    } catch (e) {
      if (e instanceof ApiError && e.status === 428) {
        onRequireNotice(e.body?.plugin ?? e.body?.error?.plugin ?? "drama3", e.message);
        return;
      }
      setErr((e as Error).message);
    }
  }

  return (
    <div className="modal-back" role="dialog" aria-modal="true" aria-label="New user">
      <div className="modal">
        <h2>New local user</h2>
        <label className="field">Username<input type="text" value={username} onChange={(e) => setUsername(e.target.value)} placeholder="alice" /></label>
        <label className="field">Password (min 8 chars)<input type="password" value={password} onChange={(e) => setPassword(e.target.value)} /></label>
        <label className="field">Role
          <select value={role} onChange={(e) => setRole(e.target.value)}>
            {["user", "operator", "viewer", "admin"].map((r) => <option key={r}>{r}</option>)}
          </select>
        </label>
        <label className="field">Email (optional)<input type="email" value={email} onChange={(e) => setEmail(e.target.value)} /></label>
        {err && <div className="note error">{err}</div>}
        <div className="row">
          <button className="btn btn-primary" disabled={!username.trim() || password.length < 8} onClick={submit}>Create user</button>
          <button className="btn" onClick={onClose}>Cancel</button>
        </div>
      </div>
    </div>
  );
}

function NewKey({ state, onClose, onCreated, onRequireNotice, created }: { state: StateInfo; onClose: () => void; onCreated: (k: string) => void; onRequireNotice: (plugin: string, msg: string) => void; created: string | null }) {
  const [name, setName] = useState("");
  const [admin, setAdmin] = useState(false);
  const [models, setModels] = useState("");
  const [mods, setMods] = useState<string[]>([]);
  const [rpm, setRpm] = useState("");
  const [aliases, setAliases] = useState(false);
  const chatNames = state.plugins.filter((p) => p.modality === "chat").flatMap((p) => p.model_names);
  const [aliasTarget, setAliasTarget] = useState(chatNames[0] ?? "");
  const [err, setErr] = useState<string | null>(null);

  async function create() {
    setErr(null);
    try {
      const r = await api<{ key: string }>("/api/keys", {
        body: {
          name,
          scopes: { admin, models: models.trim() ? models.split(",").map((s) => s.trim()) : null, modalities: mods.length ? mods : null },
          claude_aliases: { enabled: aliases, map: aliases && aliasTarget ? { "claude-*": aliasTarget } : {} },
          rate_limit_rpm: rpm ? +rpm : null,
        },
      });
      onCreated(r.key);
    } catch (e) {
      if (e instanceof ApiError && e.status === 428) {
        onRequireNotice(e.body?.plugin ?? e.body?.error?.plugin ?? "drama3", e.message);
        return;
      }
      setErr((e as Error).message);
    }
  }

  return (
    <div className="modal-back" role="dialog" aria-modal="true" aria-label="New API key">
      <div className="modal">
        <h2>New API key</h2>
        {created ? (
          <>
            <div className="note">This key is shown once. Copy it now; only a hash is stored.</div>
            <div className="row" style={{ flexWrap: "nowrap" }}>
              <input type="text" readOnly value={created} className="mono" />
              <button className="btn" onClick={() => navigator.clipboard.writeText(created)}>Copy</button>
            </div>
            <button className="btn btn-primary" onClick={onClose}>Done</button>
          </>
        ) : (
          <>
            <label className="field">Name<input type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. my laptop" /></label>
            <label className="check"><input type="checkbox" checked={admin} onChange={(e) => setAdmin(e.target.checked)} /><span>Admin (management API: plans, downloads, keys)</span></label>
            <label className="field">Models (comma-separated, * wildcards; empty = all)<input type="text" value={models} onChange={(e) => setModels(e.target.value)} placeholder="qwen38, whisper-*" /></label>
            <div className="row">
              {["chat", "tts", "stt", "music", "image", "video"].map((m) => (
                <label key={m} className="check"><input type="checkbox" checked={mods.includes(m)} onChange={(e) => setMods(e.target.checked ? [...mods, m] : mods.filter((x) => x !== m))} /><span>{m}</span></label>
              ))}
              <span className="small muted">(none ticked = all types)</span>
            </div>
            <label className="field">Requests per minute (empty = no limit)<input type="number" min={1} value={rpm} onChange={(e) => setRpm(e.target.value)} /></label>
            <label className="check">
              <input type="checkbox" checked={aliases} onChange={(e) => setAliases(e.target.checked)} />
              <span>Map claude-* model ids to a local model for this key (off by default; replies always name the local model)</span>
            </label>
            {aliases && (
              <label className="field">claude-* → <select value={aliasTarget} onChange={(e) => setAliasTarget(e.target.value)}>{chatNames.map((n) => <option key={n}>{n}</option>)}</select></label>
            )}
            {err && <div className="note error">{err}</div>}
            <div className="row">
              <button className="btn btn-primary" disabled={!name.trim()} onClick={create}>Create key</button>
              <button className="btn" onClick={onClose}>Cancel</button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
