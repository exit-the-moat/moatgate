import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, StateInfo } from "./api";
import CardPlan from "./pages/CardPlan";
import Switching from "./pages/Switching";
import Models from "./pages/Models";
import Playground from "./pages/Playground";
import ApiKeys from "./pages/ApiKeys";
import Plugins from "./pages/Plugins";
import Logs from "./pages/Logs";
import Settings from "./pages/Settings";
import Outputs from "./pages/Outputs";
import System from "./pages/System";

/** Poll a JSON endpoint; `reload()` refreshes now. */
export function usePoll<T>(path: string | null, ms = 3000): { data: T | null; error: string | null; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const tick = useRef(0);
  const load = useCallback(async () => {
    if (!path) return;
    const my = ++tick.current;
    try {
      const d = await api<T>(path);
      if (my === tick.current) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      if (my === tick.current) setError((e as Error).message);
    }
  }, [path]);
  useEffect(() => {
    load();
    if (!ms) return;
    const t = setInterval(load, ms);
    return () => clearInterval(t);
  }, [load, ms]);
  return { data, error, reload: load };
}

export function useHashRoute(): [string, string[]] {
  const [hash, setHash] = useState(window.location.hash || "#/plan");
  useEffect(() => {
    const f = () => setHash(window.location.hash || "#/plan");
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  const parts = hash.replace(/^#\//, "").split("/");
  return [parts[0] || "plan", parts.slice(1)];
}

export function go(path: string) {
  window.location.hash = "#/" + path;
}

const NAV = [
  ["plan", "Card plan"],
  ["playground", "Playground"],
  ["outputs", "Outputs"],
  ["models", "Models & downloads"],
  ["api", "API, keys & access"],
  ["plugins", "Plugins & updates"],
  ["system", "System"],
  ["logs", "Logs"],
  ["settings", "Settings"],
];

const USER_NAV = [
  ["playground", "Playground"],
  ["outputs", "Outputs"],
];

function Login({ onDone }: { onDone: () => void }) {
  const [username, setUsername] = useState("admin");
  const [pw, setPw] = useState("");
  const [totpCode, setTotpCode] = useState("");
  const [needTotp, setNeedTotp] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  return (
    <div className="login">
      <form
        className="panel"
        onSubmit={async (e) => {
          e.preventDefault();
          setErr(null);
          try {
            const payload: Record<string, any> = { username: username.trim() || "admin", password: pw };
            if (needTotp || totpCode.trim()) payload.totp_code = totpCode.trim();
            await api("/api/auth/login", { body: payload });
            onDone();
          } catch (ex) {
            if (ex instanceof ApiError && ex.status === 401 && (ex.body?.type === "totp_required" || ex.body?.totp_required)) {
              setNeedTotp(true);
              setErr("Enter your 6-digit authenticator code or an 8-character recovery code.");
              return;
            }
            setErr((ex as Error).message);
          }
        }}
      >
        <div className="brand">
          <div className="brand-mark" aria-hidden="true">↗</div>
          <div className="col" style={{ gap: 0 }}>
            <span className="brand-name"><b>EXIT</b> THE MOAT</span>
            <span className="brand-sub">Moatgate</span>
          </div>
        </div>
        <label className="field">
          Username
          <input type="text" value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" />
        </label>
        <label className="field">
          Password
          <input type="password" autoFocus={!needTotp} value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="current-password" />
        </label>
        {needTotp && (
          <label className="field">
            Authenticator / recovery code
            <input
              type="text"
              autoFocus
              value={totpCode}
              onChange={(e) => setTotpCode(e.target.value)}
              placeholder="123456 or XXXX-XXXX"
              autoComplete="one-time-code"
            />
          </label>
        )}
        {err && <div className="note error">{err}</div>}
        <button className="btn btn-primary" type="submit">Sign in</button>
        <p className="tiny muted">Default user is admin (password printed once to container log at first start).</p>
      </form>
    </div>
  );
}

export default function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [me, setMe] = useState<{ name: string; role: string; is_admin: boolean } | null>(null);
  const [page, args] = useHashRoute();
  const isAdmin = me?.is_admin ?? false;
  const statePath = authed && me ? (isAdmin ? "/api/state" : "/api/state/me") : null;
  const state = usePoll<StateInfo>(statePath, 2500);
  const lastKnownBoard = useRef<string | null>(null);

  useEffect(() => {
    api<{ name: string; role: string; is_admin?: boolean }>("/api/auth/me")
      .then((u) => {
        const admin = u.is_admin ?? (u.role === "admin");
        setMe({ name: u.name, role: u.role || "user", is_admin: admin });
        setAuthed(true);
      })
      .catch((e: ApiError) => {
        if (e.status === 401) {
          setMe(null);
          setAuthed(false);
        } else {
          setAuthed(null);
        }
      });
  }, [authed]);
  useEffect(() => {
    if (state.error && state.error.includes("missing API key")) setAuthed(false);
  }, [state.error]);
  useEffect(() => {
    if (authed && me && !me.is_admin && page !== "playground" && page !== "outputs") {
      go("playground");
    }
  }, [authed, me, page]);

  if (authed === null) return <div className="login muted">Connecting…</div>;
  if (!authed) return <Login onDone={() => setAuthed(true)} />;

  const inv = state.data?.inventory;
  const detectedBoard = inv?.cards.find((c) => c.board && c.board !== "unknown")?.board ?? null;
  if (detectedBoard) lastKnownBoard.current = detectedBoard;
  const boardLabel = detectedBoard ?? lastKnownBoard.current ?? inv?.cards[0]?.board ?? "card";
  const navItems = isAdmin ? NAV : USER_NAV;
  const effectivePage = isAdmin ? page : (page === "outputs" ? "outputs" : "playground");
  const active = effectivePage === "switch" ? "plan" : effectivePage;
  const doLogout = () => api("/api/auth/logout", { method: "POST" }).finally(() => { setMe(null); setAuthed(false); });
  return (
    <div className="app">
      <nav className="nav" aria-label="Main">
        <div className="brand">
          <div className="brand-mark" aria-hidden="true">↗</div>
          <div className="col" style={{ gap: 0 }}>
            <span className="brand-name"><b>EXIT</b> THE MOAT</span>
            <span className="brand-sub">Moatgate{state.data?.fake ? " · fake mode" : ""}</span>
          </div>
        </div>
        {navItems.map(([id, label]) => (
          <a key={id} href={"#/" + id} className={active === id ? "active" : ""} aria-current={active === id ? "page" : undefined}>
            {label}
          </a>
        ))}
        <div className="host-box">
          <strong>{isAdmin ? "Host" : "Signed in"} {me ? `· ${me.name} (${me.role})` : ""}</strong>
          {isAdmin && inv ? (
            <>
              <span>{inv.host_cpu_threads} CPU threads · {inv.host_ram_gb} GB RAM</span>
              <span>{inv.cards.length} × {boardLabel} {inv.fake ? "(fake)" : "detected"}</span>
            </>
          ) : isAdmin ? (
            <span>…</span>
          ) : (
            <button className="btn btn-small" style={{ marginTop: 6 }} onClick={doLogout}>Sign out</button>
          )}
        </div>
      </nav>
      <main className="main">
        {state.error && !state.data && <div className="note error">Can't reach Moatgate: {state.error}</div>}
        {isAdmin && state.data && effectivePage === "plan" && <CardPlan state={state.data} reload={state.reload} />}
        {isAdmin && effectivePage === "switch" && <Switching id={args[0]} />}
        {isAdmin && state.data && effectivePage === "models" && <Models state={state.data} />}
        {state.data && effectivePage === "playground" && <Playground state={state.data} />}
        {effectivePage === "outputs" && <Outputs />}
        {isAdmin && state.data && effectivePage === "api" && <ApiKeys state={state.data} />}
        {isAdmin && state.data && effectivePage === "plugins" && <Plugins state={state.data} reloadState={state.reload} />}
        {isAdmin && state.data && effectivePage === "system" && <System state={state.data} />}
        {isAdmin && state.data && effectivePage === "logs" && <Logs state={state.data} />}
        {isAdmin && state.data && effectivePage === "settings" && <Settings state={state.data} onLogout={doLogout} />}
      </main>
    </div>
  );
}
