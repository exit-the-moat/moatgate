import { useEffect, useMemo, useState } from "react";
import { api, Assignment, Inventory, MODALITY_LABEL, Plan, PluginInfo, StateInfo, SuggestedPreset, Validation } from "../api";
import { go, usePoll } from "../App";

function keyOf(a: Assignment) {
  return `${a.plugin}:${a.topology}:${a.cards.length ? a.cards.join("+") : "cpu"}`;
}

function connected(inv: Inventory, cards: number[]): boolean {
  if (cards.length <= 1) return true;
  const set = new Set(cards);
  const seen = new Set([cards[0]]);
  const todo = [cards[0]];
  while (todo.length) {
    const x = todo.pop()!;
    for (const l of inv.links) {
      for (const [u, v] of [[l.a, l.b], [l.b, l.a]]) {
        if (u === x && set.has(v) && !seen.has(v)) {
          seen.add(v);
          todo.push(v);
        }
      }
    }
  }
  return seen.size === set.size;
}

/** Card sets of size n that contain `anchor`, contiguous first, then all connected subsets of enabled cards. */
function candidateSets(inv: Inventory, n: number, anchor: number, linked: boolean): number[][] {
  const all = inv.cards.filter((c) => c.enabled).map((c) => c.index);
  if (!all.includes(anchor) || all.length < n) return [];
  const seen = new Set<string>();
  const out: number[][] = [];
  const add = (s: number[]) => {
    const sorted = [...s].sort((a, b) => a - b);
    const k = sorted.join(",");
    if (!seen.has(k) && (!linked || connected(inv, sorted))) {
      seen.add(k);
      out.push(sorted);
    }
  };
  for (let start = anchor - n + 1; start <= anchor; start++) {
    const s = Array.from({ length: n }, (_, i) => start + i);
    if (s.every((x) => all.includes(x))) add(s);
  }
  const rest = all.filter((c) => c !== anchor);
  function comb(idx: number, cur: number[]) {
    if (cur.length === n) {
      add(cur);
      return;
    }
    for (let i = idx; i < rest.length; i++) comb(i + 1, [...cur, rest[i]]);
  }
  comb(0, [anchor]);
  return out;
}

function sameAssignments(a: Assignment[], b: Assignment[]) {
  const ka = a.map(keyOf).sort().join("|");
  const kb = b.map(keyOf).sort().join("|");
  return ka === kb;
}

export default function CardPlan({ state, reload }: { state: StateInfo; reload: () => void }) {
  const inv = state.inventory;
  const plugins = state.plugins;
  const [leaveOneFree, setLeaveOneFree] = useState<boolean>(false);
  const presets = usePoll<{ data: Plan[] }>("/api/plans", 0);
  const suggested = usePoll<{ data: SuggestedPreset[] }>(`/api/plans/suggested?reserve_free=${leaveOneFree ? 1 : 0}`, 8000);
  const tel = usePoll<{ cards: { index: number; temp_c: number | null; power_w: number | null; busy: boolean }[]; prefix_routing?: { hits: number; misses: number; hit_rate: number } }>("/api/telemetry", 4000);
  const models = usePoll<{ names: { plugin: string; weights_ready: boolean }[] }>("/api/models", 5000);
  const [draft, setDraft] = useState<Plan>(() => state.current_plan ?? state.last_plan ?? { name: "unsaved plan", assignments: [] });
  const [dirty, setDirty] = useState(false);
  const [showAllSuggested, setShowAllSuggested] = useState(false);
  const [presetId, setPresetId] = useState<string | null>(draft.id ?? null);
  const [selected, setSelected] = useState<string | null>(null);
  const [modFilter, setModFilter] = useState<string>("all");
  const [dragOver, setDragOver] = useState<string | null>(null);
  const [validation, setValidation] = useState<Validation | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Immediately refresh /api/state when navigating back to CardPlan (e.g. from #/switch/<id>).
  useEffect(() => {
    reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Re-hydrate draft from active/saved plan when state updates and the user has not made local edits.
  const activePlanKey = JSON.stringify(state.current_plan ?? state.last_plan ?? null);
  useEffect(() => {
    if (dirty) return;
    const src = state.current_plan ?? state.last_plan;
    if (src) {
      setDraft(JSON.parse(JSON.stringify(src)));
      setPresetId(src.id ?? null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activePlanKey, dirty]);

  const pluginById = useMemo(() => Object.fromEntries(plugins.map((p) => [p.id, p])), [plugins]);
  const weightsReady = (pid: string) => {
    const rows = models.data?.names.filter((n) => n.plugin === pid) ?? [];
    return rows.length === 0 ? true : rows.some((n) => n.weights_ready);
  };
  const filteredPlugins = useMemo(() => {
    if (modFilter === "all") return plugins;
    if (modFilter === "audio") return plugins.filter((p) => ["tts", "stt", "music"].includes(p.modality));
    return plugins.filter((p) => p.modality === modFilter);
  }, [plugins, modFilter]);

  useEffect(() => {
    const t = setTimeout(() => {
      api<Validation>("/api/plans/validate", { body: draft }).then(setValidation).catch((e) => setMsg(e.message));
    }, 250);
    return () => clearTimeout(t);
  }, [draft]);

  const owner = (card: number) => draft.assignments.find((a) => a.cards.includes(card));

  function place(pid: string, card: number | null) {
    setMsg(null);
    const p = pluginById[pid];
    if (!p) return;
    let a: Assignment | null = null;
    if (card === null) {
      const t = p.topologies.find((x) => x.cards === 0);
      if (!t) return setMsg(`${p.display_name} needs a card; drop it on a card.`);
      a = { plugin: pid, topology: t.name, cards: [] };
    } else {
      for (const t of [...p.topologies].filter((x) => x.cards > 0).sort((x, y) => x.cards - y.cards)) {
        const sets = candidateSets(inv, t.cards, card, t.links === "required");
        if (sets.length) {
          a = { plugin: pid, topology: t.name, cards: sets[0] };
          break;
        }
      }
      if (!a) return setMsg(`${p.display_name} has no topology that fits on card ${card}.`);
    }
    const taken = new Set(a.cards);
    const rest = draft.assignments.filter((x) => !x.cards.some((c) => taken.has(c)) && !(a!.cards.length === 0 && x.plugin === pid && x.cards.length === 0));
    setDraft({ ...draft, assignments: [...rest, a] });
    setDirty(true);
    setPresetId(null);
    setSelected(null);
  }

  function changeTopology(a: Assignment, name: string) {
    const p = pluginById[a.plugin];
    const t = p.topologies.find((x) => x.name === name)!;
    let cards: number[] = [];
    if (t.cards > 0) {
      const anchor = a.cards[0] ?? 0;
      const sets = candidateSets(inv, t.cards, anchor, t.links === "required").concat(
        candidateSets(inv, t.cards, anchor + t.cards - 1, t.links === "required"),
      );
      if (!sets.length) return setMsg(`No ${t.cards} ${t.links === "required" ? "linked " : ""}cards around card ${anchor}.`);
      cards = sets[0];
    }
    const taken = new Set(cards);
    const rest = draft.assignments.filter((x) => x !== a && !x.cards.some((c) => taken.has(c)));
    setDraft({ ...draft, assignments: [...rest, { ...a, topology: name, cards }] });
    setDirty(true);
    setPresetId(null);
  }

  function remove(a: Assignment) {
    setDraft({ ...draft, assignments: draft.assignments.filter((x) => x !== a) });
    setDirty(true);
    setPresetId(null);
  }

  async function apply() {
    setBusy(true);
    setMsg(null);
    try {
      const sw = await api<{ id: string }>("/api/apply", { body: draft });
      setDirty(false);
      reload();
      go("switch/" + sw.id);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function savePreset() {
    const name = window.prompt("Preset name", draft.name !== "unsaved plan" ? draft.name : "");
    if (!name) return;
    const saved = await api<Plan>("/api/plans", { body: { ...draft, id: null, name } });
    setDraft(saved);
    setPresetId(saved.id ?? null);
    presets.reload();
  }

  async function deletePreset() {
    if (!presetId || !window.confirm("Delete this preset? Running workloads are not affected.")) return;
    await api(`/api/plans/${presetId}`, { method: "DELETE" });
    setPresetId(null);
    presets.reload();
  }

  async function toggleCardDisabled(cardIdx: number) {
    setMsg(null);
    const curDisabled = new Set(inv.cards.filter((c) => !c.enabled).map((c) => c.index));
    if (curDisabled.has(cardIdx)) curDisabled.delete(cardIdx);
    else curDisabled.add(cardIdx);
    try {
      await api("/api/inventory/override", {
        method: "PUT",
        body: {
          links: inv.links.map((l) => [l.a, l.b]),
          disabled: [...curDisabled].sort((a, b) => a - b),
        },
      });
      reload();
      suggested.reload();
    } catch (e) {
      setMsg((e as Error).message);
    }
  }

  function fillCopies() {
    setMsg(null);
    const targetPlugin =
      (selected ? pluginById[selected] : undefined) ??
      plugins.find((p) => p.topologies.some((t) => t.cards === 1));
    if (!targetPlugin) return setMsg("No 1-card plugin installed to fill copies.");
    const t1 = targetPlugin.topologies.find((t) => t.cards === 1);
    if (!t1) return setMsg(`${targetPlugin.display_name} has no 1-card topology; pick a 1-card workload first.`);
    const enabled = inv.cards.filter((c) => c.enabled).map((c) => c.index);
    const usable = leaveOneFree && enabled.length >= 2 ? enabled.slice(0, -1) : enabled;
    if (!usable.length) return setMsg("No enabled card slots available.");
    setDraft({
      name: `${targetPlugin.display_name} (${usable.length}x${leaveOneFree && enabled.length >= 2 ? ", 1 free" : ""})`,
      assignments: usable.map((c) => ({ plugin: targetPlugin.id, topology: t1.name, cards: [c] })),
    });
    setDirty(true);
    setPresetId(null);
  }

  const instanceFor = (a: Assignment) => state.instances.find((i) => i.key === keyOf(a));
  const unchanged = state.current_plan ? sameAssignments(state.current_plan.assignments, draft.assignments) : draft.assignments.length === 0;
  const running = state.switch?.state === "running" ? state.switch : null;
  const n = inv.cards.length;
  const cols = `repeat(${Math.max(1, n)}, minmax(0, 1fr))`;
  const cpuAssignments = draft.assignments.filter((a) => a.cards.length === 0);

  const dropProps = (target: string, card: number | null) => ({
    onDragOver: (e: React.DragEvent) => {
      e.preventDefault();
      setDragOver(target);
    },
    onDragLeave: () => setDragOver(null),
    onDrop: (e: React.DragEvent) => {
      e.preventDefault();
      setDragOver(null);
      const pid = e.dataTransfer.getData("text/plain");
      if (pid) place(pid, card);
    },
  });

  const slots: JSX.Element[] = [];
  for (const c of inv.cards) {
    const a = owner(c.index);
    if (!a) {
      slots.push(
        <button
          key={`empty${c.index}`}
          className={`slot empty ${dragOver === `c${c.index}` ? "target" : ""}`}
          onClick={() => selected && place(selected, c.index)}
          aria-label={`Card ${c.index}: empty${selected ? `, place ${pluginById[selected]?.display_name}` : ""}`}
          {...dropProps(`c${c.index}`, c.index)}
        >
          <span className="label">Card {c.index}{!c.enabled ? " (kept free)" : ""}</span>
          <span>{selected ? `Place ${pluginById[selected]?.display_name} here` : "Empty · drop a workload here"}</span>
        </button>,
      );
      continue;
    }
    const sorted = [...a.cards].sort((x, y) => x - y);
    const contiguous = sorted.every((x, i) => i === 0 || x === sorted[i - 1] + 1);
    if (contiguous && c.index !== sorted[0]) continue;
    const p = pluginById[a.plugin];
    const inst = instanceFor(a);
    slots.push(
      <WorkBlock
        key={`w${c.index}`}
        a={a}
        p={p}
        inst={inst}
        span={contiguous ? sorted.length : 1}
        partOf={contiguous ? null : sorted}
        onTopology={(t) => changeTopology(a, t)}
        onRemove={() => remove(a)}
        drop={dropProps(`c${c.index}`, c.index)}
        target={dragOver === `c${c.index}`}
      />,
    );
  }

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Card plan</h1>
          <p className="sub">Drag a workload onto one or more cards (or tap it, then tap a card). Apply switches everything in one go; unchanged workloads keep running.</p>
        </div>
        <div className="row">
          {state.instances.length > 0 && (
            <button
              className="btn btn-danger"
              disabled={busy || !!running}
              onClick={async () => {
                if (!window.confirm("Stop all running workloads and clear the active plan?")) return;
                setBusy(true);
                setMsg(null);
                try {
                  const emptyPlan: Plan = { name: "empty", assignments: [] };
                  const sw = await api<{ id: string }>("/api/apply", { body: emptyPlan });
                  reload();
                  go("switch/" + sw.id);
                } catch (e) {
                  setMsg((e as Error).message);
                } finally {
                  setBusy(false);
                }
              }}
            >
              Stop all
            </button>
          )}
          <button className="btn" onClick={savePreset} disabled={!draft.assignments.length}>Save as preset</button>
          {presetId && <button className="btn btn-danger" onClick={deletePreset}>Delete preset</button>}
          <button className="btn btn-primary" onClick={apply} disabled={busy || !!running || !validation?.ok}>
            {unchanged ? "Re-apply plan" : "Apply plan"}
          </button>
        </div>
      </header>

      {running && (
        <div className="note info">
          A switch is running ({running.plan.name}). <a href={`#/switch/${running.id}`}>Follow it</a>
        </div>
      )}
      {state.plugin_errors.length > 0 && (
        <div className="note error">
          {state.plugin_errors.length} plugin folder(s) could not be read: {state.plugin_errors.map((e) => e.error).join("; ")}
        </div>
      )}

      <section aria-label="Presets" className="row">
        <span className="small muted">Presets</span>
        {(presets.data?.data ?? []).map((p) => (
          <button
            key={p.id}
            className={`chip ${presetId === p.id ? "on" : ""}`}
            onClick={() => {
              setDraft(JSON.parse(JSON.stringify(p)));
              setDirty(true);
              setPresetId(p.id ?? null);
            }}
          >
            {p.name}
          </button>
        ))}
        <button
          className="chip dashed"
          onClick={() => {
            setDraft({ name: "unsaved plan", assignments: [] });
            setDirty(true);
            setPresetId(null);
          }}
        >
          + New
        </button>
        <label className="chip" style={{ gap: 6, cursor: "pointer" }} title="Keep the last enabled card unassigned for dev, testing, or load-on-demand">
          <input
            type="checkbox"
            checked={leaveOneFree}
            onChange={(e) => setLeaveOneFree(e.target.checked)}
          />
          <span>Leave 1 card free</span>
        </label>
        <button className="chip" onClick={fillCopies} title="Fill available cards with copies of the selected 1-card workload">
          Fill copies
        </button>
      </section>

      {(suggested.data?.data ?? []).length > 0 && (() => {
        const allSug = suggested.data!.data;
        const readySug = allSug.filter((sp) => sp.weights_ok);
        const prioritized = [...readySug, ...allSug.filter((sp) => !sp.weights_ok)];
        const compactLimit = 6;
        const visibleSug = showAllSuggested ? prioritized : (readySug.length > 0 ? readySug : prioritized).slice(0, compactLimit);
        const hiddenCount = prioritized.length - visibleSug.length;
        return (
          <section aria-label="Suggested presets" className="row">
            <span className="small muted">Suggested</span>
            {visibleSug.map((sp) => (
              <button
                key={sp.id}
                className="chip"
                title={sp.description}
                onClick={() => {
                  setDraft({ name: sp.name, assignments: sp.assignments });
                  setDirty(true);
                  setPresetId(null);
                }}
              >
                {sp.name}
                {!sp.weights_ok && <span className="tiny amber" style={{ marginLeft: 6 }}>needs weights</span>}
              </button>
            ))}
            {(hiddenCount > 0 || showAllSuggested) && prioritized.length > compactLimit && (
              <button className="chip dashed" onClick={() => setShowAllSuggested((v) => !v)}>
                {showAllSuggested ? "Show fewer" : `Show all ${prioritized.length} presets`}
              </button>
            )}
          </section>
        );
      })()}

      {tel.data?.prefix_routing && (tel.data.prefix_routing.hits + tel.data.prefix_routing.misses > 0) && (
        <div className="note info">
          Prefix routing cache affinity: {tel.data.prefix_routing.hits} hits / {tel.data.prefix_routing.misses} misses ({Math.round(tel.data.prefix_routing.hit_rate * 100)}% sticky)
        </div>
      )}

      <div className="split">
        <section aria-label="Cards" className="wide col" style={{ gap: 14 }}>
          {n === 0 ? (
            <div className="note">No cards detected. {inv.warnings.join(" ")}</div>
          ) : (
            <>
              <div className="cards-head" style={{ gridTemplateColumns: cols }}>
                {inv.cards.map((c) => {
                  const tCard = tel.data?.cards.find((x) => x.index === c.index);
                  return (
                    <div key={c.index} className="card-head" style={{ opacity: c.enabled ? 1 : 0.65 }}>
                      <div className="row" style={{ justifyContent: "space-between", width: "100%" }}>
                        <strong>Card {c.index}{!c.enabled ? " (kept free)" : ""}</strong>
                        <button
                          className="btn btn-small"
                          onClick={() => toggleCardDisabled(c.index)}
                          title={c.enabled ? "Hard-exclude this card so Moatgate never opens or loads onto it" : "Allow Moatgate to schedule onto this card"}
                        >
                          {c.enabled ? "Keep free" : "Re-enable"}
                        </button>
                      </div>
                      <span>
                        {c.board} · {c.pcie} · {(tCard?.temp_c ?? c.temp_c) != null ? `${tCard?.temp_c ?? c.temp_c} °C` : "temp n/a"}
                        {tCard?.power_w != null ? ` · ${tCard.power_w} W` : ""}
                      </span>
                      <span>{linkText(inv, c.index)}</span>
                    </div>
                  );
                })}
              </div>
              <div className="cards-grid" style={{ gridTemplateColumns: cols }}>
                {slots}
              </div>
            </>
          )}
          <div
            className={`cpu-zone ${dragOver === "cpu" ? "target" : ""}`}
            {...dropProps("cpu", null)}
            onClick={() => selected && place(selected, null)}
          >
            <span className="label">Host CPU</span>
            {cpuAssignments.length === 0 && <span className="muted small">Drop a CPU workload (e.g. speech to text) here.</span>}
            {cpuAssignments.map((a) => {
              const p = pluginById[a.plugin];
              const inst = instanceFor(a);
              return (
                <div key={keyOf(a)} className="row" style={{ justifyContent: "space-between" }}>
                  <div className="col" style={{ gap: 2 }}>
                    <strong>{p?.display_name ?? a.plugin}</strong>
                    <span className="small muted">{p ? MODALITY_LABEL[p.modality] : ""} · {stateText(inst)}</span>
                  </div>
                  <button className="btn btn-small" onClick={() => remove(a)} aria-label={`Remove ${p?.display_name}`}>Remove</button>
                </div>
              );
            })}
          </div>
          {msg && <div className="note error">{msg}</div>}
          {validation && validation.errors.length > 0 && (
            <div className="note error">
              <div className="col" style={{ gap: 4 }}>
                {validation.errors.map((e) => <span key={e}>{e}</span>)}
              </div>
            </div>
          )}
          {validation?.warnings.map((w) => (
            <div key={w} className="note" role="status">{w}</div>
          ))}
          {validation && validation.unmeasured.length > 0 && (
            <div className="note info">Resources not measured yet (no guesses are used): {validation.unmeasured.join(", ")}</div>
          )}
        </section>

        <aside aria-label="Workloads" className="side panel">
          <h2>Workloads</h2>
          <p className="small muted">Installed plugins. Drag onto cards, or tap one and then a card.</p>
          <div className="row" style={{ gap: 6 }}>
            {([["all", "All"], ["chat", "Chat"], ["image", "Image"], ["video", "Video"], ["audio", "Audio"]] as const).map(([k, lbl]) => (
              <button key={k} className={`chip ${modFilter === k ? "on" : ""}`} style={{ minHeight: 32, padding: "0 12px", fontSize: 12 }} onClick={() => setModFilter(k)}>
                {lbl}
              </button>
            ))}
          </div>
          {filteredPlugins.map((p) => {
            const ready = weightsReady(p.id);
            const cardBadges = [...new Set(p.topologies.map((t) => (t.cards === 0 ? "CPU" : `${t.cards}c`)))];
            return (
              <button
                key={p.id}
                className={`workload ${selected === p.id ? "selected" : ""}`}
                draggable
                onDragStart={(e) => e.dataTransfer.setData("text/plain", p.id)}
                onClick={() => setSelected(selected === p.id ? null : p.id)}
                aria-pressed={selected === p.id}
              >
                <div className="row" style={{ justifyContent: "space-between", width: "100%" }}>
                  <span style={{ fontWeight: 600 }}>{p.display_name}</span>
                  <span className="tiny mono muted">{cardBadges.join(" · ")}</span>
                </div>
                <span className="tiny muted">
                  {MODALITY_LABEL[p.modality] ?? p.modality} · {topoText(p)}
                </span>
                {!ready && <span className="tiny amber">weights not downloaded</span>}
              </button>
            );
          })}
          {filteredPlugins.length === 0 && <p className="small muted">No matching plugins installed.</p>}
          <a href="#/plugins" className="small">Get more plugins →</a>
          <a href="#/models" className="small">Download weights →</a>
        </aside>
      </div>

      <section aria-label="Endpoints" className="col">
        <h2>Live endpoints</h2>
        <div className="table-wrap">
          <table>
            <thead>
              <tr><th>Workload</th><th>Cards</th><th>Model names</th><th>Endpoint</th><th>State</th><th>Queue</th></tr>
            </thead>
            <tbody>
              {state.instances.map((i) => (
                <tr key={i.key}>
                  <td>{i.display_name}</td>
                  <td className="mono">{i.cards.length ? i.cards.join(", ") : "CPU"}</td>
                  <td className="mono">{i.model_names.join(", ")}</td>
                  <td className="mono">{i.api.map((r) => r.split(" ")[1]).join(", ")}</td>
                  <td>{i.state === "ready" ? <span className="teal dot">ready</span> : i.state}</td>
                  <td className="mono">{i.inflight} running · {i.waiting} waiting</td>
                </tr>
              ))}
              {state.instances.length === 0 && (
                <tr><td colSpan={6} className="muted">Nothing is loaded. Build a plan above and apply it.</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}

function linkText(inv: Inventory, card: number) {
  const peers = inv.links.filter((l) => l.a === card || l.b === card).map((l) => (l.a === card ? l.b : l.a));
  return peers.length ? `linked to ${peers.join(", ")}` : "no links";
}

function topoText(p: PluginInfo) {
  const counts = [...new Set(p.topologies.map((t) => t.cards))].sort();
  return counts.map((c) => (c === 0 ? "CPU" : `${c} card${c > 1 ? "s" : ""}`)).join(" or ");
}

function stateText(inst?: { state: string; phase: string; progress: number }) {
  if (!inst) return "loads on Apply";
  if (inst.state === "ready") return "● running";
  return `${inst.phase} ${Math.round(inst.progress * 100)} %`;
}

function WorkBlock(props: {
  a: Assignment;
  p?: PluginInfo;
  inst?: { state: string; phase: string; progress: number };
  span: number;
  partOf: number[] | null;
  onTopology: (t: string) => void;
  onRemove: () => void;
  drop: object;
  target: boolean;
}) {
  const { a, p, inst } = props;
  const topo = p?.topologies.find((t) => t.name === a.topology);
  return (
    <div
      className={`slot work ${inst ? "" : "pending"}`}
      style={{ gridColumn: `span ${props.span}`, outline: props.target ? "2px solid var(--amber)" : undefined }}
      {...props.drop}
    >
      <div className="row" style={{ justifyContent: "space-between" }}>
        <span className="label teal">{p ? MODALITY_LABEL[p.modality] : a.plugin}</span>
        <button className="btn btn-small" onClick={props.onRemove} aria-label={`Remove ${p?.display_name}`}>×</button>
      </div>
      <span className="title">{p?.display_name ?? a.plugin}</span>
      {p?.summary && <span className="small muted">{p.summary}</span>}
      {props.partOf && <span className="tiny amber">cards {props.partOf.join(" + ")}</span>}
      {p && p.topologies.length > 1 && (
        <label className="field">
          Topology
          <select value={a.topology} onChange={(e) => props.onTopology(e.target.value)}>
            {p.topologies.map((t) => (
              <option key={t.name} value={t.name}>
                {t.name} · {t.cards ? `${t.cards} card${t.cards > 1 ? "s" : ""}` : "CPU"}
                {t.links === "required" ? " (linked)" : ""}
              </option>
            ))}
          </select>
        </label>
      )}
      <div className="row" style={{ gap: 6 }}>
        {topo?.context && <span className="badge">{topo.context.toLocaleString()} context</span>}
        {topo && <span className="badge">{topo.max_concurrency} at a time</span>}
        {p?.licence.restrictions.length ? <span className="badge amber">licence limits</span> : null}
      </div>
      <div className="facts">
        {(p?.facts ?? []).slice(0, 2).map((f) => (
          <span key={f.fact} title={`source: ${f.source}`}>
            {f.fact} <span className="muted">({f.source})</span>
          </span>
        ))}
      </div>
      <span className={`tiny ${inst?.state === "ready" ? "teal" : "amber"}`}>{stateText(inst)}</span>
      {inst && inst.state !== "ready" && (
        <div className="progress amber"><div style={{ width: `${inst.progress * 100}%` }} /></div>
      )}
    </div>
  );
}
