import { useRef, useState } from "react";
import { api, apiRaw, sseLines, StateInfo } from "../api";
import { usePoll } from "../App";

type Tab = "chat" | "speak" | "transcribe" | "image";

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
          {([["chat", "Chat & code"], ["speak", "Speak"], ["transcribe", "Transcribe"], ["image", "Image"]] as [Tab, string][]).map(([id, label]) => (
            <button key={id} role="tab" className="tab" aria-selected={tab === id} onClick={() => setTab(id)}>{label}</button>
          ))}
          <button role="tab" className="tab" aria-selected={false} disabled>Video · later</button>
        </div>
      </header>
      {tab === "chat" && <Chat state={state} />}
      {tab === "speak" && <Speak state={state} />}
      {tab === "transcribe" && <Transcribe state={state} />}
      {tab === "image" && <ImageGen state={state} />}
    </>
  );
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
      setMsgs([...history, { role: "assistant", content, thinking: think, stats: { ttft: (first - t0) / 1000, tokens, seconds: (end - (first || end)) / 1000, prompt } }]);
    } catch (e) {
      if ((e as Error).name !== "AbortError") setErr((e as Error).message);
      setMsgs([...history, { role: "assistant", content: content || "(no answer)", thinking: think }]);
    } finally {
      setBusy(false);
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
          <button className="btn btn-small" onClick={() => setMsgs([])}>Clear conversation</button>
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
  const [text, setText] = useState("Big tech digs moats so you can't leave. Let's see whether we can climb out.");
  const [voice, setVoice] = useState("none");
  const [audio, setAudio] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <div className="panel">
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
  const [prompt, setPrompt] = useState("A drawbridge over a glowing teal moat at sunrise, circuit-board castle");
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
        <label className="field" style={{ width: 160 }}>
          Size
          <input type="text" value={size} onChange={(e) => setSize(e.target.value)} />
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
      <label className="field">
        Prompt
        <textarea rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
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
              const r = await api<{ data: { b64_json: string }[] }>("/v1/images/generations", { body: { model, prompt, size, n, response_format: "b64_json", extra: { seed } } });
              setImgs(r.data.map((d) => `data:image/png;base64,${d.b64_json}`));
              setTook(`${((performance.now() - t0) / 1000).toFixed(1)} s for ${r.data.length} image(s), measured in this browser`);
            } catch (e) {
              setErr((e as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          {busy ? "Generating…" : "Generate"}
        </button>
        {took && <span className="small muted mono">{took}</span>}
      </div>
      {err && <div className="note error">{err}</div>}
      <div className="images">{imgs.map((src, i) => <img key={i} src={src} alt={`Generated image ${i + 1}: ${prompt}`} />)}</div>
    </div>
  );
}
