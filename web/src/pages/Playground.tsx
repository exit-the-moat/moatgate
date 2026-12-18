import { useEffect, useRef, useState } from "react";
import { api, apiRaw, ConversationSummary, fmtBytes, fmtTime, JobInfo, OutputItem, sseLines, StateInfo } from "../api";
import { usePoll } from "../App";

type Tab = "chat" | "speak" | "transcribe" | "image" | "video" | "music";

interface Msg {
  role: "user" | "assistant";
  content: string;
  thinking?: string;
  stats?: { ttft: number; tokens: number; completionTokens?: number; seconds: number; prompt?: number };
}

function modelsOf(state: StateInfo, modality: string) {
  const out: { name: string; ready: boolean; label: string; context: number | null }[] = [];
  for (const p of state.plugins.filter((x) => x.modality === modality)) {
    for (const n of p.model_names) {
      const inst = state.instances.find((i) => i.model_names.includes(n) && i.state === "ready");
      out.push({
        name: n,
        ready: !!inst,
        label: `${p.display_name} (${n}) · ${inst ? (inst.cards.length ? `cards ${inst.cards.join(", ")}` : "CPU") : "not loaded"}`,
        context: inst?.context ?? null,
      });
    }
  }
  return out.sort((a, b) => Number(b.ready) - Number(a.ready));
}

export default function Playground({ state }: { state: StateInfo }) {
  const [tab, setTab] = useState<Tab>("chat");
  return (
    <>
      <header className="page-head">
        <h1>Playground</h1>
        <div className="tabs" role="tablist" aria-label="Mode">
          {([
            ["chat", "Chat & code"],
            ["speak", "Speak"],
            ["transcribe", "Transcribe"],
            ["image", "Image"],
            ["video", "Video"],
            ["music", "Music"],
          ] as [Tab, string][]).map(([id, label]) => (
            <button key={id} role="tab" className="tab" aria-selected={tab === id} onClick={() => setTab(id)}>{label}</button>
          ))}
        </div>
      </header>
      {tab === "chat" && <Chat state={state} />}
      {tab === "speak" && <Speak state={state} />}
      {tab === "transcribe" && <Transcribe state={state} />}
      {tab === "image" && <ImageGen state={state} />}
      {tab === "video" && <VideoGen state={state} />}
      {tab === "music" && <MusicGen state={state} />}
    </>
  );
}

function useAutoModel(models: ReturnType<typeof modelsOf>, value: string, setValue: (v: string) => void) {
  const readyKey = models.filter((m) => m.ready).map((m) => m.name).join(",");
  const prevReadyKey = useRef<string | null>(null);
  useEffect(() => {
    if (!models.length) return;
    const cur = models.find((m) => m.name === value);
    const firstReady = models.find((m) => m.ready);
    const readyChanged = prevReadyKey.current !== readyKey;
    prevReadyKey.current = readyKey;
    if (!cur) {
      setValue(firstReady ? firstReady.name : models[0].name);
    } else if (!cur.ready && firstReady && readyChanged) {
      setValue(firstReady.name);
    }
  }, [models, value, readyKey, setValue]);
}

function ModelSelect({ models, value, onChange }: { models: ReturnType<typeof modelsOf>; value: string; onChange: (v: string) => void }) {
  return (
    <label className="field grow" style={{ minWidth: 240, maxWidth: 520 }}>
      Model
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {models.map((m) => <option key={m.name} value={m.name}>{m.label}</option>)}
        {models.length === 0 && <option value="">no plugin of this type installed</option>}
      </select>
    </label>
  );
}

function Chat({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "chat");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const convs = usePoll<{ data: ConversationSummary[] }>("/api/conversations?limit=50", 0);
  const [convId, setConvId] = useState<string | null>(null);
  const activeConvRef = useRef<string | null>(null);
  const chatGenRef = useRef(0);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [system, setSystem] = useState("You are a helpful coding assistant.");
  const [temp, setTemp] = useState(0);
  const [maxTokens, setMaxTokens] = useState(1024);
  const [thinking, setThinking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [rec, setRec] = useState<MediaRecorder | null>(null);
  const abort = useRef<AbortController | null>(null);
  const plugin = state.plugins.find((p) => p.model_names.includes(model));
  const greedy = plugin?.sampling.temperature?.[1] === 0;
  const sel = models.find((m) => m.name === model);
  const tts = modelsOf(state, "tts").find((m) => m.ready);
  const stt = modelsOf(state, "stt").find((m) => m.ready);
  const last = [...msgs].reverse().find((m) => m.role === "assistant");

  function setActiveConv(id: string | null) {
    activeConvRef.current = id;
    setConvId(id);
  }

  function startNewChat() {
    if (busy) return;
    chatGenRef.current += 1;
    setActiveConv(null);
    setMsgs([]);
    setErr(null);
  }

  async function send(text: string) {
    if (busy || !text.trim() || !model) return;
    const targetConvId = activeConvRef.current;
    const sendGen = chatGenRef.current;
    const sendModel = model;
    const sendSystem = system;
    const isCurrent = () => activeConvRef.current === targetConvId && chatGenRef.current === sendGen;
    setErr(null);
    const history: Msg[] = [...msgs, { role: "user", content: text }];
    setMsgs([...history, { role: "assistant", content: "" }]);
    setInput("");
    setBusy(true);
    const ctrl = new AbortController();
    abort.current = ctrl;
    const t0 = performance.now();
    let first = 0;
    let tokens = 0;
    let completionTokens: number | undefined;
    let content = "";
    let think = "";
    let prompt: number | undefined;
    try {
      const body: any = {
        model: sendModel,
        stream: true,
        stream_options: { include_usage: true },
        max_tokens: maxTokens,
        temperature: greedy ? 0 : temp,
        messages: [...(sendSystem ? [{ role: "system", content: sendSystem }] : []), ...history.map((m) => ({ role: m.role, content: m.content }))],
      };
      if (thinking) body.chat_template_kwargs = { enable_thinking: true };
      const r = await apiRaw("/v1/chat/completions", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body), signal: ctrl.signal });
      for await (const ev of sseLines(r)) {
        if (ev.data === "[DONE]") break;
        const chunk = JSON.parse(ev.data);
        if (chunk.error) throw new Error(chunk.error.message);
        if (chunk.usage) {
          if (typeof chunk.usage.prompt_tokens === "number") prompt = chunk.usage.prompt_tokens;
          if (typeof chunk.usage.completion_tokens === "number") completionTokens = chunk.usage.completion_tokens;
        }
        const d = chunk.choices?.[0]?.delta ?? {};
        if (d.content || d.reasoning_content) {
          if (!first) first = performance.now();
          tokens++;
          content += d.content ?? "";
          think += d.reasoning_content ?? "";
          if (isCurrent()) {
            setMsgs([...history, { role: "assistant", content, thinking: think }]);
          }
        }
      }
      const end = performance.now();
      const finalMsgs: Msg[] = [...history, { role: "assistant", content, thinking: think, stats: { ttft: (first - t0) / 1000, tokens, completionTokens, seconds: (end - (first || end)) / 1000, prompt } }];
      if (isCurrent()) {
        setMsgs(finalMsgs);
        saveConv(finalMsgs, targetConvId, sendGen, sendModel, sendSystem);
      }
    } catch (e) {
      if (isCurrent()) {
        if ((e as Error).name !== "AbortError") setErr((e as Error).message);
        setMsgs([...history, { role: "assistant", content: content || "(no answer)", thinking: think }]);
      }
    } finally {
      if (chatGenRef.current === sendGen) setBusy(false);
    }
  }

  async function saveConv(nextMsgs: Msg[], targetConvId: string | null, sendGen: number, sendModel: string, sendSystem: string) {
    if (!nextMsgs.length) return;
    if (activeConvRef.current !== targetConvId || chatGenRef.current !== sendGen) return;
    const firstUser = nextMsgs.find((m) => m.role === "user")?.content ?? "Chat";
    const title = firstUser.slice(0, 60) || "Chat";
    try {
      if (targetConvId) {
        await api(`/api/conversations/${targetConvId}`, { method: "PUT", body: { title, model: sendModel, system_prompt: sendSystem, messages: nextMsgs } });
      } else {
        const created = await api<{ id: string }>("/api/conversations", { body: { title, model: sendModel, system_prompt: sendSystem, messages: nextMsgs } });
        if (activeConvRef.current === null && chatGenRef.current === sendGen) {
          setActiveConv(created.id);
        }
      }
      convs.reload();
    } catch {
      // ignore non-critical persistence errors
    }
  }

  async function loadConv(id: string) {
    if (busy) return;
    const loadGen = ++chatGenRef.current;
    try {
      const c = await api<{ id: string; model: string; system_prompt: string; messages: Msg[] }>(`/api/conversations/${id}`);
      if (chatGenRef.current !== loadGen) return;
      setActiveConv(c.id);
      if (c.model) setModel(c.model);
      if (c.system_prompt) setSystem(c.system_prompt);
      setMsgs(c.messages ?? []);
    } catch (e) {
      if (chatGenRef.current === loadGen) setErr((e as Error).message);
    }
  }

  async function readAloud(text: string) {
    if (!tts) return;
    try {
      const r = await apiRaw("/v1/audio/speech", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ model: tts.name, input: text.slice(0, 2000), voice: "none", response_format: "wav" }) });
      new Audio(URL.createObjectURL(await r.blob())).play();
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  async function toggleMic() {
    if (rec) {
      rec.stop();
      setRec(null);
      return;
    }
    if (!stt) return setErr("No speech-to-text model is loaded.");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const mr = new MediaRecorder(stream);
      const parts: Blob[] = [];
      mr.ondataavailable = (e) => parts.push(e.data);
      mr.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        const fd = new FormData();
        fd.append("file", new Blob(parts, { type: mr.mimeType }), "speech.webm");
        fd.append("model", stt.name);
        try {
          const res = await api<{ text: string }>("/v1/audio/transcriptions", { form: fd });
          setInput((v) => (v ? v + " " : "") + res.text);
        } catch (e) {
          setErr((e as Error).message);
        }
      };
      mr.start();
      setRec(mr);
    } catch (e) {
      setErr(`Microphone: ${(e as Error).message}`);
    }
  }

  const s = last?.stats;
  return (
    <div className="split">
      <section aria-label="Conversation" className="wide panel">
        <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-end" }}>
          <ModelSelect models={models} value={model} onChange={setModel} />
          <span className={`small ${sel?.ready ? "teal" : "amber"}`}>{sel?.ready ? "● ready" : "not loaded: apply a plan with it, or turn on load on demand"}</span>
        </div>
        <div className="chat" aria-live="polite">
          {msgs.length === 0 && <p className="muted small">Ask something, paste code, or use the mic (speech to text) if a Whisper model is loaded.</p>}
          {msgs.map((m, i) =>
            m.role === "user" ? (
              <div key={i} className="msg-user">{m.content}</div>
            ) : (
              <div key={i} className="msg-bot">
                {m.thinking && <div className="think">{m.thinking}</div>}
                <div className="text">{m.content || (busy && i === msgs.length - 1 ? "…" : "")}</div>
                {m.stats && (
                  <div className="stats">
                    <span>first token {m.stats.ttft.toFixed(2)} s</span>
                    <span>
                      decode{" "}
                      {m.stats.seconds > 0
                        ? m.stats.completionTokens != null
                          ? `${(m.stats.completionTokens / m.stats.seconds).toFixed(1)} tok/s`
                          : `${(m.stats.tokens / m.stats.seconds).toFixed(1)} chunks/s`
                        : "–"}
                    </span>
                    <span>
                      {m.stats.completionTokens != null
                        ? `${m.stats.completionTokens} tokens`
                        : `${m.stats.tokens} SSE chunks`}
                    </span>
                    {tts && <button className="btn btn-small" onClick={() => readAloud(m.content)} aria-label="Read answer aloud">▶ read aloud · {tts.name}</button>}
                  </div>
                )}
              </div>
            ),
          )}
        </div>
        {err && <div className="note error">{err}</div>}
        <form
          className="row"
          style={{ alignItems: "flex-end" }}
          onSubmit={(e) => {
            e.preventDefault();
            send(input);
          }}
        >
          <label className="field grow" style={{ minWidth: 220 }}>
            Message
            <textarea
              rows={2}
              value={input}
              placeholder="Ask, paste code, or use the mic to talk"
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  send(input);
                }
              }}
            />
          </label>
          <button type="button" className="btn" onClick={toggleMic} disabled={!stt} aria-label={rec ? "Stop recording" : "Record (speech to text)"}>
            {rec ? "■ Stop" : "Mic"}
          </button>
          {busy ? (
            <button type="button" className="btn" onClick={() => abort.current?.abort()}>Stop</button>
          ) : (
            <button type="submit" className="btn btn-primary" disabled={!model}>Send</button>
          )}
        </form>
      </section>

      <aside aria-label="Settings" className="side col">
        <div className="panel">
          <h2>Generation</h2>
          <label className="field">
            Temperature {greedy ? "(this model is greedy only)" : temp.toFixed(1)}
            <input type="range" min={0} max={2} step={0.1} value={greedy ? 0 : temp} disabled={greedy} onChange={(e) => setTemp(+e.target.value)} />
          </label>
          <label className="field">
            Max tokens
            <input type="number" min={1} value={maxTokens} onChange={(e) => setMaxTokens(Math.max(1, +e.target.value))} />
          </label>
          <label className="check">
            <input type="checkbox" checked={thinking} onChange={(e) => setThinking(e.target.checked)} />
            <span>Thinking mode</span>
          </label>
          <label className="field">
            System prompt
            <textarea rows={3} value={system} onChange={(e) => setSystem(e.target.value)} />
          </label>
          <button className="btn btn-small" disabled={busy} onClick={startNewChat}>New chat</button>
        </div>
        <div className="panel">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2>Conversations</h2>
            <button className="btn btn-small" disabled={busy} onClick={startNewChat}>+ New</button>
          </div>
          <div className="col" style={{ gap: 6, maxHeight: 220, overflowY: "auto" }}>
            {(convs.data?.data ?? []).map((c) => (
              <div key={c.id} className="row" style={{ justifyContent: "space-between", flexWrap: "nowrap" }}>
                <button
                  className={`btn btn-small grow ${convId === c.id ? "btn-primary" : ""}`}
                  style={{ display: "block", textAlign: "left", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                  disabled={busy}
                  onClick={() => loadConv(c.id)}
                  title={`${c.title} (${c.message_count} msgs)`}
                >
                  {c.title}
                </button>
                <button
                  className="btn btn-small btn-danger"
                  disabled={busy}
                  onClick={() => api(`/api/conversations/${c.id}`, { method: "DELETE" }).then(() => { if (activeConvRef.current === c.id) { chatGenRef.current += 1; setActiveConv(null); setMsgs([]); } convs.reload(); })}
                >
                  ×
                </button>
              </div>
            ))}
            {(convs.data?.data ?? []).length === 0 && <span className="tiny muted">Chats are saved automatically.</span>}
          </div>
        </div>
        <div className="panel">
          <h2>Last answer</h2>
          <dl className="kv">
            <dt>Prompt</dt><dd>{s?.prompt != null ? `${s.prompt} tokens` : "–"}</dd>
            <dt>First token</dt><dd>{s ? `${s.ttft.toFixed(2)} s` : "–"}</dd>
            <dt>Decode</dt>
            <dd>
              {s && s.seconds > 0
                ? s.completionTokens != null
                  ? `${(s.completionTokens / s.seconds).toFixed(1)} tok/s`
                  : `${(s.tokens / s.seconds).toFixed(1)} chunks/s`
                : "–"}
            </dd>
            <dt>Context</dt><dd>{sel?.context ? `${sel.context.toLocaleString()} max` : "–"}</dd>
          </dl>
          <p className="tiny muted">Measured in this browser, including network time. Shows tok/s when the runner reports token usage, or SSE chunks/s otherwise (speculative decode batches multiple tokens per chunk).</p>
        </div>
      </aside>
    </div>
  );
}

function Speak({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "tts");
  const voices = usePoll<{ data: { id: string; name: string }[] }>("/api/voices", 0);
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const plugin = state.plugins.find((p) => p.model_names.includes(model));
  const [text, setText] = useState("Big tech digs moats so you can't leave. Let's see whether we can climb out.");
  const [voice, setVoice] = useState("none");
  const [audio, setAudio] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <div className="panel">
      {plugin?.licence.attribution && (
        <div className="row" style={{ justifyContent: "space-between" }}>
          <span className="badge teal">{plugin.licence.attribution}</span>
          {plugin.licence.ai_disclosure && <span className="badge">AI-generated audio</span>}
        </div>
      )}
      <div className="row" style={{ alignItems: "flex-end" }}>
        <ModelSelect models={models} value={model} onChange={setModel} />
        <label className="field" style={{ minWidth: 200 }}>
          Voice
          <select value={voice} onChange={(e) => setVoice(e.target.value)}>
            <option value="none">none (the model's own voice)</option>
            {(voices.data?.data ?? []).map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
          </select>
        </label>
      </div>
      <label className="field">
        Text
        <textarea rows={4} value={text} onChange={(e) => setText(e.target.value)} />
      </label>
      <div className="row">
        <button
          className="btn btn-primary"
          disabled={busy || !model}
          onClick={async () => {
            setErr(null);
            setBusy(true);
            const t0 = performance.now();
            try {
              const r = await apiRaw("/v1/audio/speech", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ model, input: text, voice, response_format: "wav" }) });
              const b = await r.blob();
              setAudio(URL.createObjectURL(b));
              setInfo(`${(b.size / 1024).toFixed(0)} KB in ${((performance.now() - t0) / 1000).toFixed(2)} s (measured in this browser)`);
            } catch (e) {
              setErr((e as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          {busy ? "Speaking…" : "Speak"}
        </button>
        {info && <span className="small muted mono">{info}</span>}
      </div>
      {audio && <audio controls src={audio} autoPlay style={{ width: "100%" }} />}
      {err && <div className="note error">{err}</div>}
      <p className="tiny muted">Voice references are uploaded under Settings, with the speaker's consent. Check the model's licence before letting others use this voice.</p>
    </div>
  );
}

function Transcribe({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "stt");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const [fmt, setFmt] = useState("text");
  const [file, setFile] = useState<File | null>(null);
  const [out, setOut] = useState("");
  const [err, setErr] = useState<string | null>(null);
  return (
    <div className="panel">
      <div className="row" style={{ alignItems: "flex-end" }}>
        <ModelSelect models={models} value={model} onChange={setModel} />
        <label className="field" style={{ minWidth: 160 }}>
          Format
          <select value={fmt} onChange={(e) => setFmt(e.target.value)}>
            {["text", "json", "srt", "vtt", "verbose_json"].map((f) => <option key={f}>{f}</option>)}
          </select>
        </label>
      </div>
      <label className="field">
        Audio file
        <input type="file" accept="audio/*,video/*" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
      </label>
      <button
        className="btn btn-primary"
        disabled={!file || !model}
        onClick={async () => {
          setErr(null);
          const fd = new FormData();
          fd.append("file", file!);
          fd.append("model", model);
          fd.append("response_format", fmt);
          try {
            const r = await apiRaw("/v1/audio/transcriptions", { method: "POST", body: fd });
            const t = await r.text();
            setOut(fmt.includes("json") ? JSON.stringify(JSON.parse(t), null, 2) : t);
          } catch (e) {
            setErr((e as Error).message);
          }
        }}
      >
        Transcribe
      </button>
      {err && <div className="note error">{err}</div>}
      {out && <pre className="code">{out}</pre>}
    </div>
  );
}

const IMG_SIZES: [string, string][] = [
  ["1024x1024", "1:1 · 1024×1024"],
  ["1344x768", "16:9 HD · 1344×768"],
  ["1920x1088", "16:9 FHD · 1920×1088"],
  ["1344x896", "3:2 · 1344×896"],
  ["768x1344", "9:16 · 768×1344"],
];

function FileThumbs({ files, onRemove }: { files: File[]; onRemove: (idx: number) => void }) {
  const [urls, setUrls] = useState<string[]>([]);
  useEffect(() => {
    const next = files.map((f) => URL.createObjectURL(f));
    setUrls(next);
    return () => next.forEach((u) => URL.revokeObjectURL(u));
  }, [files]);
  if (!files.length) return null;
  return (
    <div className="thumb-row">
      {urls.map((u, idx) => (
        <div key={idx} className="thumb-card" title={files[idx]?.name}>
          <img src={u} alt={files[idx]?.name ?? `Ref ${idx + 1}`} />
          <button type="button" aria-label={`Remove ${files[idx]?.name}`} onClick={() => onRemove(idx)}>×</button>
        </div>
      ))}
    </div>
  );
}

async function fetchOutputAsFile(o: OutputItem): Promise<File> {
  const r = await fetch(o.url, { credentials: "same-origin" });
  const blob = await r.blob();
  const ext = o.mime.includes("png") ? "png" : "jpg";
  return new File([blob], `${o.id}.${ext}`, { type: o.mime || "image/png" });
}

function ImageGen({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "image");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const plugin = state.plugins.find((p) => p.model_names.includes(model));
  const supportsEdit = plugin?.api.includes("POST /v1/images/edits") ?? false;
  const sel = models.find((m) => m.name === model);
  const outputs = usePoll<{ data: OutputItem[] }>("/api/outputs?limit=30", 8000);
  const gallery = (outputs.data?.data ?? []).filter((o) => o.mime.startsWith("image/") && (o.kind === "image" || o.kind === "image_edit"));

  const [editMode, setEditMode] = useState(false);
  const [refFiles, setRefFiles] = useState<File[]>([]);
  const [drag, setDrag] = useState(false);
  const [prompt, setPrompt] = useState("A moatgate over a glowing teal moat at sunrise, circuit-board castle");
  const [size, setSize] = useState("1024x1024");
  const [steps, setSteps] = useState(40);
  const [fidelity, setFidelity] = useState<"LoFi" | "HiFi2">("LoFi");
  const [refRes, setRefRes] = useState(768);
  const [seed, setSeed] = useState(0);
  const [n, setN] = useState(1);
  const [imgs, setImgs] = useState<{ src: string; url?: string; seed: number; prompt: string; model: string }[]>([]);
  const [busy, setBusy] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [err, setErr] = useState<string | null>(null);
  const [took, setTook] = useState<string | null>(null);
  const [lightbox, setLightbox] = useState<{ src: string; url?: string; prompt: string; model: string; seed?: number; meta?: any } | null>(null);

  useEffect(() => {
    if (!model) return;
    if (model.includes("turbo")) setSteps(8);
    else if (model.includes("21")) setSteps(40);
    else setSteps(28);
    if (model.includes("edit") && supportsEdit) setEditMode(true);
  }, [model, supportsEdit]);

  useEffect(() => {
    if (!busy) { setElapsed(0); return; }
    const t0 = performance.now();
    const id = window.setInterval(() => setElapsed((performance.now() - t0) / 1000), 200);
    return () => window.clearInterval(id);
  }, [busy]);

  function appendFiles(list: FileList | File[]) {
    const valid = Array.from(list).filter((f) => f.type.startsWith("image/"));
    if (valid.length) setRefFiles((prev) => [...prev, ...valid].slice(0, 16));
  }

  async function useGalleryAsRef(o: OutputItem) {
    try {
      const f = await fetchOutputAsFile(o);
      setRefFiles((prev) => [...prev, f].slice(0, 16));
      if (supportsEdit) setEditMode(true);
      setLightbox(null);
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  return (
    <div className="col" style={{ gap: 16 }}>
      <div className="panel">
        <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-end" }}>
          <ModelSelect models={models} value={model} onChange={setModel} />
          <span className={`small ${sel?.ready ? "teal" : "amber"}`}>{sel?.ready ? "● ready" : "not loaded: apply a plan with it"}</span>
        </div>

        <div className="row" style={{ gap: 6 }}>
          {IMG_SIZES.map(([val, lbl]) => (
            <button key={val} type="button" className={`chip ${size === val ? "on" : ""}`} onClick={() => setSize(val)}>{lbl}</button>
          ))}
        </div>

        <div className="row" style={{ alignItems: "flex-end" }}>
          <label className="field" style={{ width: 150 }}>
            Size (W×H)
            <input type="text" list="mg-img-sizes" value={size} onChange={(e) => setSize(e.target.value)} />
            <datalist id="mg-img-sizes">
              {IMG_SIZES.map(([v]) => <option key={v} value={v} />)}
            </datalist>
          </label>
          <label className="field" style={{ width: 170 }}>
            Steps ({steps})
            <input type="range" min={4} max={50} value={steps} onChange={(e) => setSteps(+e.target.value)} />
          </label>
          <label className="field" style={{ width: 130 }}>
            Quality
            <select value={fidelity} onChange={(e) => setFidelity(e.target.value as "LoFi" | "HiFi2")}>
              <option value="LoFi">Fast · LoFi</option>
              <option value="HiFi2">High · HiFi2</option>
            </select>
          </label>
          <label className="field" style={{ width: 110 }}>
            Seed
            <input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} />
          </label>
          <button type="button" className="btn btn-small" onClick={() => setSeed(Math.floor(Math.random() * 100000))} title="Random seed">Random</button>
          <label className="field" style={{ width: 80 }}>
            Count
            <input type="number" min={1} max={4} value={n} onChange={(e) => setN(Math.min(4, Math.max(1, +e.target.value)))} />
          </label>
        </div>

        {supportsEdit && (
          <div className="col" style={{ gap: 8 }}>
            <div className="row" style={{ justifyContent: "space-between" }}>
              <label className="check">
                <input type="checkbox" checked={editMode} onChange={(e) => setEditMode(e.target.checked)} />
                <span>Reference edit mode (multi-image conditioning)</span>
              </label>
              {editMode && (
                <label className="field" style={{ width: 150 }}>
                  Ref size
                  <select value={refRes} onChange={(e) => setRefRes(+e.target.value)}>
                    <option value={768}>768 px (faster)</option>
                    <option value={1024}>1024 px (sharpest)</option>
                  </select>
                </label>
              )}
            </div>
            {editMode && (
              <label
                className={`dropzone ${drag ? "drag" : ""}`}
                onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
                onDragLeave={() => setDrag(false)}
                onDrop={(e) => { e.preventDefault(); setDrag(false); appendFiles(e.dataTransfer.files); }}
              >
                <div className="row" style={{ justifyContent: "space-between" }}>
                  <span className="small">Drop up to 16 reference images here, click to choose files, or pick from the gallery below</span>
                  {refFiles.length > 0 && (
                    <button type="button" className="btn btn-small" onClick={(e) => { e.preventDefault(); setRefFiles([]); }}>Clear ({refFiles.length})</button>
                  )}
                </div>
                <input type="file" accept="image/*" multiple style={{ display: "none" }} onChange={(e) => { if (e.target.files) appendFiles(e.target.files); e.target.value = ""; }} />
                <FileThumbs files={refFiles} onRemove={(idx) => setRefFiles((prev) => prev.filter((_, i) => i !== idx))} />
              </label>
            )}
          </div>
        )}

        <label className="field">
          Prompt
          <textarea rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
        </label>

        <div className="row">
          <button
            className="btn btn-primary"
            disabled={busy || !model || (editMode && refFiles.length === 0)}
            onClick={async () => {
              setErr(null);
              setBusy(true);
              const t0 = performance.now();
              try {
                let r: { data: { b64_json?: string; url?: string }[] };
                if (editMode && supportsEdit) {
                  const fd = new FormData();
                  fd.append("model", model);
                  fd.append("prompt", prompt);
                  fd.append("size", size);
                  fd.append("n", String(n));
                  fd.append("steps", String(steps));
                  fd.append("seed", String(seed));
                  fd.append("response_format", "b64_json");
                  fd.append("extra", JSON.stringify({ seed, steps, fidelity, ref_resolution: refRes }));
                  for (const f of refFiles) fd.append("image", f);
                  r = await api("/v1/images/edits", { form: fd });
                } else {
                  r = await api("/v1/images/generations", {
                    body: { model, prompt, size, n, response_format: "b64_json", extra: { seed, steps, fidelity } },
                  });
                }
                setImgs(r.data.map((d) => ({
                  src: d.b64_json ? `data:image/png;base64,${d.b64_json}` : (d.url ?? ""),
                  url: d.url,
                  seed,
                  prompt,
                  model,
                })));
                setTook(`${((performance.now() - t0) / 1000).toFixed(1)} s for ${r.data.length} image(s) (${steps} steps, ${fidelity})`);
                outputs.reload();
              } catch (e) {
                setErr((e as Error).message);
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? `Generating (${elapsed.toFixed(1)} s)…` : editMode ? "Edit image" : "Generate"}
          </button>
          {took && <span className="small muted mono">{took}</span>}
          <span className="badge" style={{ marginLeft: "auto" }}>AI-generated</span>
        </div>

        {busy && (
          <div className="progress amber"><div style={{ width: `${Math.min(95, 10 + (elapsed * 3) % 85)}%` }} /></div>
        )}
        {err && <div className="note error">{err}</div>}
        {imgs.length > 0 && (
          <div className="images">
            {imgs.map((it, i) => (
              <div key={i} className="col" style={{ gap: 6 }}>
                <img
                  src={it.src}
                  alt={`Generated image ${i + 1}: ${it.prompt}`}
                  style={{ cursor: "pointer" }}
                  onClick={() => setLightbox({ src: it.src, url: it.url, prompt: it.prompt, model: it.model, seed: it.seed })}
                />
                <div className="row">
                  <button type="button" className="btn btn-small" onClick={() => setLightbox({ src: it.src, url: it.url, prompt: it.prompt, model: it.model, seed: it.seed })}>Zoom</button>
                  {it.url && <a className="btn btn-small" href={it.url} download>Download</a>}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      <section className="panel" aria-label="Image studio gallery">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Recent images</h2>
          <span className="tiny muted">Click any saved image to inspect or load as an Edit reference.</span>
        </div>
        {gallery.length === 0 ? (
          <p className="small muted">No saved images yet.</p>
        ) : (
          <div className="gallery-grid">
            {gallery.slice(0, 12).map((o) => (
              <div key={o.id} className="gallery-card">
                <img
                  src={o.url}
                  alt={o.prompt || o.model}
                  onClick={() => setLightbox({ src: o.url, url: o.url, prompt: o.prompt, model: o.model, seed: o.metadata?.seed, meta: o.metadata })}
                />
                <div className="col" style={{ gap: 4 }}>
                  <div className="row" style={{ justifyContent: "space-between" }}>
                    <span className="badge teal">{o.model}</span>
                    <span className="tiny mono muted">{fmtBytes(o.size_bytes)}</span>
                  </div>
                  <span className="tiny muted" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{o.prompt}</span>
                </div>
                <div className="row">
                  {supportsEdit && (
                    <button type="button" className="btn btn-small" onClick={() => useGalleryAsRef(o)}>Use as Ref</button>
                  )}
                  <a className="btn btn-small" href={o.url} download>PNG</a>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {lightbox && (
        <div className="modal-back" role="dialog" aria-modal="true" aria-label="Image preview" onClick={() => setLightbox(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="row" style={{ justifyContent: "space-between" }}>
              <strong>{lightbox.model}{lightbox.seed != null ? ` · seed ${lightbox.seed}` : ""}</strong>
              <button className="btn btn-small" onClick={() => setLightbox(null)}>Close</button>
            </div>
            <img src={lightbox.src} alt={lightbox.prompt} style={{ width: "100%", maxHeight: "65vh", objectFit: "contain", borderRadius: 10, background: "#060e18" }} />
            <p className="small" style={{ margin: 0 }}>{lightbox.prompt}</p>
            <div className="row">
              {lightbox.url && <a className="btn btn-primary btn-small" href={lightbox.url} download>Download PNG</a>}
              {lightbox.seed != null && (
                <button type="button" className="btn btn-small" onClick={() => setSeed(Number(lightbox.seed))}>Reuse seed ({lightbox.seed})</button>
              )}
              {supportsEdit && lightbox.url && (
                <button type="button" className="btn btn-small" onClick={() => useGalleryAsRef({ id: "ref", url: lightbox.url!, mime: "image/png" } as OutputItem)}>
                  Use as Edit Reference
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function VideoGen({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "video");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const sel = models.find((m) => m.name === model);
  const jobs = usePoll<{ data: JobInfo[] }>("/v1/videos?limit=20", 1500);
  const outputs = usePoll<{ data: OutputItem[] }>("/api/outputs?limit=30", 10000);
  const galleryImgs = (outputs.data?.data ?? []).filter((o) => o.mime.startsWith("image/"));

  const [task, setTask] = useState<"t2v" | "i2v" | "ref2va" | "upscale">("t2v");
  const [prompt, setPrompt] = useState("Camera gliding over a glowing teal moat toward a circuit-board castle at dawn");
  const [size, setSize] = useState("1280x704");
  const [frames, setFrames] = useState(121);
  const [fps, setFps] = useState(24);
  const [steps, setSteps] = useState(8);
  const [seed, setSeed] = useState(42);
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (model.includes("seedvr2")) {
      setTask("upscale");
    } else if (model.includes("h3-ref")) {
      setTask("ref2va");
      setSize("768x448");
      setFrames(124);
      setFps(24);
      setSteps(5);
    } else if (model.includes("minimax-h3")) {
      setTask("t2v");
      setSize("768x448");
      setFrames(124);
      setFps(24);
      setSteps(model.includes("turbo") ? 5 : 50);
    } else if (model.includes("ltx25")) {
      setTask("t2v");
      setSize("1280x704");
      setFrames(121);
      setFps(24);
      setSteps(8);
    } else if (model.includes("i2v") || model.includes("distill")) {
      setTask("i2v");
    }
  }, [model]);

  async function pickGalleryImg(id: string) {
    const item = galleryImgs.find((x) => x.id === id);
    if (!item) return;
    try {
      const f = await fetchOutputAsFile(item);
      setFiles((prev) => (task === "ref2va" ? [...prev, f].slice(0, 8) : [f]));
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  async function submit() {
    setErr(null);
    setBusy(true);
    try {
      if (files.length > 0) {
        const fd = new FormData();
        fd.append("model", model);
        fd.append("task", task);
        fd.append("prompt", prompt);
        fd.append("size", size);
        fd.append("frames", String(frames));
        fd.append("fps", String(fps));
        fd.append("steps", String(steps));
        fd.append("seed", String(seed));
        if (task === "upscale") fd.append("input_video", files[0]);
        else if (task === "ref2va") {
          for (const f of files) fd.append("refs", f);
        } else {
          fd.append("image", files[0]);
        }
        await api("/v1/videos", { form: fd });
      } else {
        await api("/v1/videos", { body: { model, task, prompt, size, frames, fps, steps, seed } });
      }
      jobs.reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const list = jobs.data?.data ?? [];
  return (
    <div className="col" style={{ gap: 16 }}>
      <div className="panel">
        <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-end" }}>
          <ModelSelect models={models} value={model} onChange={setModel} />
          <span className={`small ${sel?.ready ? "teal" : "amber"}`}>{sel?.ready ? "● ready" : "not loaded: apply a plan with it"}</span>
        </div>
        <div className="row" style={{ alignItems: "flex-end" }}>
          <label className="field" style={{ width: 190 }}>
            Task
            <select value={task} onChange={(e) => setTask(e.target.value as any)}>
              <option value="t2v">Text to video</option>
              <option value="i2v">Image to video (1st frame)</option>
              <option value="ref2va">Multi-ref video + audio (H3)</option>
              <option value="upscale">Video upscale</option>
            </select>
          </label>
          <label className="field" style={{ width: 170 }}>
            Resolution
            <select value={size} onChange={(e) => setSize(e.target.value)}>
              <option value="768x448">448p fast (768×448)</option>
              <option value="832x480">480p (832×480)</option>
              <option value="1280x704">720p LTX (1280×704)</option>
              <option value="1280x720">720p (1280×720)</option>
              <option value="1344x768">768p H3 (1344×768)</option>
              <option value="1920x1088">1080p FHD (1920×1088)</option>
            </select>
          </label>
          <label className="field" style={{ width: 95 }}>
            Frames
            <input type="number" min={17} max={633} value={frames} onChange={(e) => setFrames(Math.max(1, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 80 }}>
            FPS
            <input type="number" min={8} max={60} value={fps} onChange={(e) => setFps(Math.max(1, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 85 }}>
            Steps
            <input type="number" min={1} max={100} value={steps} onChange={(e) => setSteps(Math.max(1, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 95 }}>
            Seed
            <input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} />
          </label>
          <button type="button" className="btn btn-small" onClick={() => setSeed(Math.floor(Math.random() * 100000))}>Random</button>
        </div>
        {task !== "t2v" && (
          <div className="col" style={{ gap: 8 }}>
            <div className="row" style={{ alignItems: "flex-end" }}>
              <label className="field grow">
                {task === "upscale" ? "Input video (MP4/WebM)" : task === "ref2va" ? "Reference still images (up to 8)" : "Start still image (PNG/JPEG)"}
                <input
                  type="file"
                  accept={task === "upscale" ? "video/*" : "image/*"}
                  multiple={task === "ref2va"}
                  onChange={(e) => setFiles(Array.from(e.target.files ?? []))}
                />
              </label>
              {task !== "upscale" && galleryImgs.length > 0 && (
                <label className="field" style={{ minWidth: 220 }}>
                  Or pick from Image Studio
                  <select value="" onChange={(e) => pickGalleryImg(e.target.value)}>
                    <option value="">Choose saved image…</option>
                    {galleryImgs.slice(0, 15).map((g) => (
                      <option key={g.id} value={g.id}>{g.model}: {(g.prompt || g.id).slice(0, 40)}</option>
                    ))}
                  </select>
                </label>
              )}
            </div>
            {task !== "upscale" && (
              <FileThumbs files={files} onRemove={(idx) => setFiles((prev) => prev.filter((_, i) => i !== idx))} />
            )}
          </div>
        )}
        {task !== "upscale" && (
          <label className="field">
            Prompt
            <textarea rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
          </label>
        )}
        <div className="row">
          <button className="btn btn-primary" disabled={busy || !model} onClick={submit}>
            {busy ? "Submitting…" : task === "upscale" ? "Submit upscale job" : "Generate video"}
          </button>
          <span className="tiny muted">Video jobs run asynchronously on the loaded card instance. Every generated clip carries an AI-generated disclosure.</span>
        </div>
        {err && <div className="note error">{err}</div>}
      </div>

      {list.length > 0 && (
        <section className="col" aria-label="Video jobs">
          <h2>Recent video jobs</h2>
          {list.map((j) => (
            <div key={j.id} className="panel">
              <div className="row" style={{ justifyContent: "space-between" }}>
                <div className="row">
                  <strong className="mono">{j.id}</strong>
                  <span className="badge">{j.model}</span>
                  <span className={`badge ${j.status === "completed" ? "teal" : j.status === "failed" ? "red" : "amber"}`}>{j.status}</span>
                  <span className="badge">AI-generated</span>
                </div>
                <div className="row">
                  <span className="tiny muted">{fmtTime(j.created)}</span>
                  <button className="btn btn-small btn-danger" onClick={() => api(`/v1/videos/${j.id}`, { method: "DELETE" }).then(jobs.reload)}>
                    {j.status === "running" || j.status === "queued" ? "Cancel" : "Delete"}
                  </button>
                </div>
              </div>
              {(j.status === "queued" || j.status === "running") && (
                <div className="col" style={{ gap: 4 }}>
                  <div className="progress amber"><div style={{ width: `${Math.max(10, j.progress * 100)}%` }} /></div>
                  {j.detail && <span className="tiny muted">{j.detail} ({Math.round(j.progress * 100)}%)</span>}
                </div>
              )}
              {j.error && <div className="note error">{j.error}</div>}
              {j.result && (
                <div className="col" style={{ gap: 8 }}>
                  <video controls poster={j.result.poster_url} src={j.result.url} style={{ maxWidth: 640, width: "100%", borderRadius: 10, border: "1px solid var(--line)" }} />
                  <div className="row small muted mono">
                    <span>{j.result.width}×{j.result.height} · {j.result.frames} frames @ {j.result.fps} fps ({j.result.duration_s} s)</span>
                    <a href={j.result.url} download>Download MP4</a>
                    {j.result.poster_url && <a href={j.result.poster_url} target="_blank" rel="noreferrer">Preview frame</a>}
                  </div>
                </div>
              )}
            </div>
          ))}
        </section>
      )}
    </div>
  );
}

function MusicGen({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "music");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const plugin = state.plugins.find((p) => p.model_names.includes(model));
  const jobs = usePoll<{ data: JobInfo[] }>("/v1/audio/music?limit=20", 1500);
  const [caption, setCaption] = useState("driving synth-rock, bright lead guitar, steady drums, 120 bpm, English vocals");
  const [lyrics, setLyrics] = useState("[Verse]\nDigging out beyond the moat tonight\nCircuit traces glowing teal and bright\n[Chorus]\nLeave the lock-in far behind");
  const [duration, setDuration] = useState(30);
  const [seed, setSeed] = useState(11);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function submit() {
    setErr(null);
    setBusy(true);
    try {
      await api("/v1/audio/music", { body: { model, caption, lyrics, duration_s: duration, seed } });
      jobs.reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const list = jobs.data?.data ?? [];
  return (
    <div className="col" style={{ gap: 16 }}>
      <div className="panel">
        {plugin?.licence.attribution && (
          <div className="row" style={{ justifyContent: "space-between" }}>
            <span className="badge teal">{plugin.licence.attribution}</span>
            <span className="badge">AI-generated music</span>
          </div>
        )}
        <div className="row" style={{ alignItems: "flex-end" }}>
          <ModelSelect models={models} value={model} onChange={setModel} />
          <label className="field" style={{ width: 130 }}>
            Duration (s)
            <input type="number" min={5} max={300} value={duration} onChange={(e) => setDuration(Math.max(5, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 110 }}>
            Seed
            <input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} />
          </label>
        </div>
        <label className="field">
          Style / caption
          <input type="text" value={caption} onChange={(e) => setCaption(e.target.value)} />
        </label>
        <label className="field">
          Lyrics
          <textarea rows={5} value={lyrics} onChange={(e) => setLyrics(e.target.value)} />
        </label>
        <div className="row">
          <button className="btn btn-primary" disabled={busy || !model} onClick={submit}>
            {busy ? "Submitting…" : "Generate song"}
          </button>
          <span className="tiny muted">Songs run asynchronously as a job and output 32 kHz stereo WAV.</span>
        </div>
        {err && <div className="note error">{err}</div>}
      </div>

      {list.length > 0 && (
        <section className="col" aria-label="Music jobs">
          <h2>Recent music jobs</h2>
          {list.map((j) => (
            <div key={j.id} className="panel">
              <div className="row" style={{ justifyContent: "space-between" }}>
                <div className="row">
                  <strong className="mono">{j.id}</strong>
                  <span className="badge">{j.model}</span>
                  <span className={`badge ${j.status === "completed" ? "teal" : j.status === "failed" ? "red" : "amber"}`}>{j.status}</span>
                  <span className="badge">AI-generated</span>
                </div>
                <div className="row">
                  <span className="tiny muted">{fmtTime(j.created)}</span>
                  <button className="btn btn-small btn-danger" onClick={() => api(`/v1/audio/music/${j.id}`, { method: "DELETE" }).then(jobs.reload)}>
                    {j.status === "running" || j.status === "queued" ? "Cancel" : "Delete"}
                  </button>
                </div>
              </div>
              {(j.status === "queued" || j.status === "running") && (
                <div className="col" style={{ gap: 4 }}>
                  <div className="progress amber"><div style={{ width: `${Math.max(10, j.progress * 100)}%` }} /></div>
                  {j.detail && <span className="tiny muted">{j.detail} ({Math.round(j.progress * 100)}%)</span>}
                </div>
              )}
              {j.error && <div className="note error">{j.error}</div>}
              {j.result && (
                <div className="col" style={{ gap: 8 }}>
                  <audio controls src={j.result.url} style={{ width: "100%" }} />
                  <div className="row small muted mono">
                    <span>{j.result.duration_s} s · {j.result.sample_rate ?? 32000} Hz</span>
                    <a href={j.result.url} download>Download WAV</a>
                  </div>
                </div>
              )}
            </div>
          ))}
        </section>
      )}
    </div>
  );
}
