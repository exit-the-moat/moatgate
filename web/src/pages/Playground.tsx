import { useEffect, useRef, useState } from "react";
import { api, apiRaw, ConversationSummary, fmtTime, JobInfo, sseLines, StateInfo } from "../api";
import { usePoll } from "../App";

type Tab = "chat" | "speak" | "transcribe" | "image" | "video" | "music";

interface Msg {
  role: "user" | "assistant";
  content: string;
  thinking?: string;
  stats?: { ttft: number; tokens: number; seconds: number; prompt?: number };
}

function modelsOf(state: StateInfo, modality: string) {
  const out: { name: string; ready: boolean; label: string; context: number | null }[] = [];
  for (const p of state.plugins.filter((x) => x.modality === modality)) {
    for (const n of p.model_names) {
      const inst = state.instances.find((i) => i.model_names.includes(n) && i.state === "ready");
      out.push({
        name: n,
        ready: !!inst,
        label: `${p.display_name} (${n}) · ${inst ? (inst.cards.length ? `cards ${inst.cards.join("–")}` : "CPU") : "not loaded"}`,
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
  useEffect(() => {
    if (models.length && (!value || !models.some((m) => m.name === value))) {
      setValue(models[0].name);
    }
  }, [models, value, setValue]);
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

  async function send(text: string) {
    if (!text.trim() || !model) return;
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
    let content = "";
    let think = "";
    let prompt: number | undefined;
    try {
      const body: any = {
        model,
        stream: true,
        stream_options: { include_usage: true },
        max_tokens: maxTokens,
        temperature: greedy ? 0 : temp,
        messages: [...(system ? [{ role: "system", content: system }] : []), ...history.map((m) => ({ role: m.role, content: m.content }))],
      };
      if (thinking) body.chat_template_kwargs = { enable_thinking: true };
      const r = await apiRaw("/v1/chat/completions", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body), signal: ctrl.signal });
      for await (const ev of sseLines(r)) {
        if (ev.data === "[DONE]") break;
        const chunk = JSON.parse(ev.data);
        if (chunk.error) throw new Error(chunk.error.message);
        if (chunk.usage) prompt = chunk.usage.prompt_tokens;
        const d = chunk.choices?.[0]?.delta ?? {};
        if (d.content || d.reasoning_content) {
          if (!first) first = performance.now();
          tokens++;
          content += d.content ?? "";
          think += d.reasoning_content ?? "";
          setMsgs([...history, { role: "assistant", content, thinking: think }]);
        }
      }
      const end = performance.now();
      const finalMsgs: Msg[] = [...history, { role: "assistant", content, thinking: think, stats: { ttft: (first - t0) / 1000, tokens, seconds: (end - (first || end)) / 1000, prompt } }];
      setMsgs(finalMsgs);
      saveConv(finalMsgs);
    } catch (e) {
      if ((e as Error).name !== "AbortError") setErr((e as Error).message);
      setMsgs([...history, { role: "assistant", content: content || "(no answer)", thinking: think }]);
    } finally {
      setBusy(false);
    }
  }

  async function saveConv(nextMsgs: Msg[]) {
    if (!nextMsgs.length) return;
    const firstUser = nextMsgs.find((m) => m.role === "user")?.content ?? "Chat";
    const title = firstUser.slice(0, 60) || "Chat";
    try {
      if (convId) {
        await api(`/api/conversations/${convId}`, { method: "PUT", body: { title, model, system_prompt: system, messages: nextMsgs } });
      } else {
        const created = await api<{ id: string }>("/api/conversations", { body: { title, model, system_prompt: system, messages: nextMsgs } });
        setConvId(created.id);
      }
      convs.reload();
    } catch {
      // ignore non-critical persistence errors
    }
  }

  async function loadConv(id: string) {
    try {
      const c = await api<{ id: string; model: string; system_prompt: string; messages: Msg[] }>(`/api/conversations/${id}`);
      setConvId(c.id);
      if (c.model) setModel(c.model);
      if (c.system_prompt) setSystem(c.system_prompt);
      setMsgs(c.messages ?? []);
    } catch (e) {
      setErr((e as Error).message);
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
                    <span>decode {m.stats.seconds > 0 ? (m.stats.tokens / m.stats.seconds).toFixed(1) : "–"} chunks/s</span>
                    <span>{m.stats.tokens} chunks</span>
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
          <button className="btn btn-small" onClick={() => { setMsgs([]); setConvId(null); }}>New chat</button>
        </div>
        <div className="panel">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2>Conversations</h2>
            <button className="btn btn-small" onClick={() => { setMsgs([]); setConvId(null); }}>+ New</button>
          </div>
          <div className="col" style={{ gap: 6, maxHeight: 220, overflowY: "auto" }}>
            {(convs.data?.data ?? []).map((c) => (
              <div key={c.id} className="row" style={{ justifyContent: "space-between", flexWrap: "nowrap" }}>
                <button
                  className={`btn btn-small grow ${convId === c.id ? "btn-primary" : ""}`}
                  style={{ textAlign: "left", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                  onClick={() => loadConv(c.id)}
                  title={`${c.title} (${c.message_count} msgs)`}
                >
                  {c.title}
                </button>
                <button
                  className="btn btn-small btn-danger"
                  onClick={() => api(`/api/conversations/${c.id}`, { method: "DELETE" }).then(() => { if (convId === c.id) { setConvId(null); setMsgs([]); } convs.reload(); })}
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
            <dt>Decode</dt><dd>{s && s.seconds > 0 ? `${(s.tokens / s.seconds).toFixed(1)} chunks/s` : "–"}</dd>
            <dt>Context</dt><dd>{sel?.context ? `${sel.context.toLocaleString()} max` : "–"}</dd>
          </dl>
          <p className="tiny muted">Measured in this browser, including network time. A streamed chunk is usually one token; the runner's own numbers are the reference.</p>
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

function ImageGen({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "image");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const plugin = state.plugins.find((p) => p.model_names.includes(model));
  const supportsEdit = plugin?.api.includes("POST /v1/images/edits") ?? false;
  const [editMode, setEditMode] = useState(false);
  const [refFiles, setRefFiles] = useState<File[]>([]);
  const [prompt, setPrompt] = useState("A moatgate over a glowing teal moat at sunrise, circuit-board castle");
  const [size, setSize] = useState("1024x1024");
  const [seed, setSeed] = useState(0);
  const [n, setN] = useState(1);
  const [imgs, setImgs] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [took, setTook] = useState<string | null>(null);
  return (
    <div className="panel">
      <div className="row" style={{ alignItems: "flex-end" }}>
        <ModelSelect models={models} value={model} onChange={setModel} />
        <label className="field" style={{ width: 170 }}>
          Size
          <input type="text" list="mg-img-sizes" value={size} onChange={(e) => setSize(e.target.value)} />
          <datalist id="mg-img-sizes">
            <option value="1024x1024" />
            <option value="1920x1088" />
            <option value="1376x768" />
          </datalist>
        </label>
        <label className="field" style={{ width: 120 }}>
          Seed
          <input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} />
        </label>
        <label className="field" style={{ width: 90 }}>
          Count
          <input type="number" min={1} max={8} value={n} onChange={(e) => setN(Math.min(8, Math.max(1, +e.target.value)))} />
        </label>
      </div>
      {supportsEdit && (
        <div className="row">
          <label className="check">
            <input type="checkbox" checked={editMode} onChange={(e) => setEditMode(e.target.checked)} />
            <span>Image edit mode (reference image(s))</span>
          </label>
          {editMode && (
            <input type="file" accept="image/*" multiple onChange={(e) => setRefFiles(Array.from(e.target.files ?? []))} aria-label="Reference images" />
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
              let r: { data: { b64_json: string }[] };
              if (editMode && supportsEdit) {
                const fd = new FormData();
                fd.append("model", model);
                fd.append("prompt", prompt);
                fd.append("size", size);
                fd.append("n", String(n));
                fd.append("response_format", "b64_json");
                fd.append("extra", JSON.stringify({ seed }));
                for (const f of refFiles) fd.append("image", f);
                r = await api("/v1/images/edits", { form: fd });
              } else {
                r = await api<{ data: { b64_json: string }[] }>("/v1/images/generations", { body: { model, prompt, size, n, response_format: "b64_json", extra: { seed } } });
              }
              setImgs(r.data.map((d) => `data:image/png;base64,${d.b64_json}`));
              setTook(`${((performance.now() - t0) / 1000).toFixed(1)} s for ${r.data.length} image(s), measured in this browser`);
            } catch (e) {
              setErr((e as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          {busy ? "Generating…" : editMode ? "Edit image" : "Generate"}
        </button>
        {took && <span className="small muted mono">{took}</span>}
        <span className="badge" style={{ marginLeft: "auto" }}>AI-generated</span>
      </div>
      {err && <div className="note error">{err}</div>}
      <div className="images">{imgs.map((src, i) => <img key={i} src={src} alt={`Generated image ${i + 1}: ${prompt}`} />)}</div>
    </div>
  );
}

function VideoGen({ state }: { state: StateInfo }) {
  const models = modelsOf(state, "video");
  const [model, setModel] = useState(models[0]?.name ?? "");
  useAutoModel(models, model, setModel);
  const jobs = usePoll<{ data: JobInfo[] }>("/v1/videos?limit=20", 1500);
  const [task, setTask] = useState<"t2v" | "i2v" | "upscale">("t2v");
  const [prompt, setPrompt] = useState("Camera gliding over a glowing teal moat toward a circuit-board castle at dawn");
  const [size, setSize] = useState("1280x704");
  const [frames, setFrames] = useState(121);
  const [fps, setFps] = useState(24);
  const [seed, setSeed] = useState(42);
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (model.includes("seedvr2")) setTask("upscale");
    else if (model.includes("i2v") || model.includes("distill")) setTask("i2v");
    else if (task === "upscale") setTask("t2v");
  }, [model]);

  async function submit() {
    setErr(null);
    setBusy(true);
    try {
      if (file) {
        const fd = new FormData();
        fd.append("model", model);
        fd.append("task", task);
        fd.append("prompt", prompt);
        fd.append("size", size);
        fd.append("frames", String(frames));
        fd.append("fps", String(fps));
        fd.append("seed", String(seed));
        fd.append(task === "upscale" ? "input_video" : "image", file);
        await api("/v1/videos", { form: fd });
      } else {
        await api("/v1/videos", { body: { model, task, prompt, size, frames, fps, seed } });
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
        <div className="row" style={{ alignItems: "flex-end" }}>
          <ModelSelect models={models} value={model} onChange={setModel} />
          <label className="field" style={{ width: 160 }}>
            Task
            <select value={task} onChange={(e) => setTask(e.target.value as any)}>
              <option value="t2v">Text to video</option>
              <option value="i2v">Image to video</option>
              <option value="upscale">Video upscale</option>
            </select>
          </label>
          <label className="field" style={{ width: 150 }}>
            Resolution
            <select value={size} onChange={(e) => setSize(e.target.value)}>
              <option value="832x480">480p (832x480)</option>
              <option value="1280x704">720p (1280x704)</option>
              <option value="1280x720">720p (1280x720)</option>
              <option value="1920x1088">1080p (1920x1088)</option>
            </select>
          </label>
          <label className="field" style={{ width: 100 }}>
            Frames
            <input type="number" min={17} max={633} value={frames} onChange={(e) => setFrames(Math.max(1, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 90 }}>
            FPS
            <input type="number" min={8} max={60} value={fps} onChange={(e) => setFps(Math.max(1, +e.target.value))} />
          </label>
          <label className="field" style={{ width: 100 }}>
            Seed
            <input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} />
          </label>
        </div>
        {task !== "t2v" && (
          <label className="field">
            {task === "upscale" ? "Input video (MP4/WebM)" : "Start still image (PNG/JPEG)"}
            <input type="file" accept={task === "upscale" ? "video/*" : "image/*"} onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
          </label>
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
