// Thin client for Moatgate's management API (/api/*) and the OpenAI routes the playground uses.
// The UI authenticates with the session cookie; state-changing calls send the CSRF header the backend requires.

export class ApiError extends Error {
  status: number;
  body: any;
  constructor(status: number, message: string, body: any) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

const CSRF = { "x-moatgate-csrf": "1" };

function errorMessage(body: any, fallback: string): string {
  if (!body) return fallback;
  if (typeof body.detail === "string") return body.detail;
  if (body.error?.message) return body.error.message;
  return fallback;
}

export async function api<T = any>(path: string, opts: { method?: string; body?: any; form?: FormData } = {}): Promise<T> {
  const method = opts.method ?? (opts.body !== undefined || opts.form ? "POST" : "GET");
  const headers: Record<string, string> = method === "GET" ? {} : { ...CSRF };
  let body: BodyInit | undefined;
  if (opts.form) body = opts.form;
  else if (opts.body !== undefined) {
    headers["content-type"] = "application/json";
    body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, { method, headers, body, credentials: "same-origin" });
  const ct = r.headers.get("content-type") ?? "";
  const data = ct.includes("json") ? await r.json().catch(() => null) : await r.text();
  if (!r.ok) throw new ApiError(r.status, errorMessage(data, `${r.status} ${r.statusText}`), data);
  return data as T;
}

export async function apiRaw(path: string, init: RequestInit): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("x-moatgate-csrf", "1");
  const r = await fetch(path, { ...init, headers, credentials: "same-origin" });
  if (!r.ok) {
    const data = await r.json().catch(() => null);
    throw new ApiError(r.status, errorMessage(data, `${r.status} ${r.statusText}`), data);
  }
  return r;
}

/** Parse an SSE byte stream from fetch() (EventSource can't POST). Yields the `data:` payloads. */
export async function* sseLines(r: Response): AsyncGenerator<{ event?: string; data: string }> {
  const reader = r.body!.getReader();
  const dec = new TextDecoder();
  let buf = "";
  let event: string | undefined;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i).replace(/\r$/, "");
      buf = buf.slice(i + 1);
      if (line.startsWith("event: ")) event = line.slice(7);
      else if (line.startsWith("data: ")) {
        yield { event, data: line.slice(6) };
        event = undefined;
      }
    }
  }
}

// ---------------------------------------------------------------- types (subset of what the backend returns)
export interface Card {
  index: number;
  board: string;
  pcie: string;
  dram_usable_gb: number | null;
  firmware: string | null;
  temp_c: number | null;
  enabled: boolean;
  device_node?: string | null;
}
export interface Inventory {
  cards: Card[];
  links: { a: number; b: number; channels: number | null }[];
  host_cpu_threads: number;
  host_ram_gb: number;
  fake: boolean;
  source: string;
  warnings: string[];
  linked_groups: number[][];
}
export interface Topology {
  name: string;
  cards: number;
  links: "required" | "none";
  max_concurrency: number;
  context: number | null;
  card_dram_gb: number | "unmeasured";
  host_ram_gb: number | "unmeasured";
  cpu_threads: number | "unmeasured";
  load_min: { cold: number | null; warm: number | null };
  load_min_source: string | null;
  model_names?: string[] | null;
  models?: string[] | null;
}
export interface PluginInfo {
  id: string;
  version: string;
  display_name: string;
  summary: string;
  modality: string;
  api: string[];
  model_names: string[];
  source: string;
  trust: string;
  commit: string | null;
  path: string;
  fake: boolean;
  licence: { spdx: string; summary: string; restrictions: string[]; osi?: boolean | null; attribution?: string | null; ai_disclosure?: boolean };
  facts: { fact: string; source: string }[];
  topologies: Topology[];
  models: { repo: string; revision: string; size_gb: number | string; licence: string; gated: boolean }[];
  sampling: { temperature: number[] | null };
}
export interface Assignment {
  plugin: string;
  topology: string;
  cards: number[];
}
export interface Plan {
  id?: string | null;
  name: string;
  description?: string;
  assignments: Assignment[];
}
export interface InstanceInfo {
  key: string;
  plugin: string;
  display_name: string;
  modality: string;
  topology: string;
  cards: number[];
  state: string;
  phase: string;
  progress: number;
  detail: string;
  model_names: string[];
  api: string[];
  inflight: number;
  waiting: number;
  max_concurrency: number;
  context: number | null;
}
export interface SwitchInfo {
  id: string;
  plan: Plan;
  state: string;
  steps: { id: string; name: string; hint: string; state: string; detail: string }[];
  items: {
    key: string;
    action: string;
    cards: number[];
    label: string;
    state: string;
    phase: string;
    progress: number;
    detail: string;
    expected_s?: number | null;
    expected_source?: string;
  }[];
  log: string[];
  error: string | null;
  warnings: string[];
  progress: number;
  current_step: number | null;
  elapsed_s: number;
}
export interface StateInfo {
  fake: boolean;
  inventory: Inventory;
  instances: InstanceInfo[];
  current_plan: Plan | null;
  last_plan: Plan | null;
  switch: SwitchInfo | null;
  plugins: PluginInfo[];
  plugin_errors: { path: string; error: string }[];
}
export interface JobInfo {
  id: string;
  kind: "video" | "music";
  model: string;
  plugin: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  progress: number;
  detail: string;
  request: Record<string, any>;
  result: {
    url: string;
    poster_url?: string;
    mime_type: string;
    ai_generated?: boolean;
    duration_s?: number;
    width?: number;
    height?: number;
    frames?: number;
    fps?: number;
    sample_rate?: number;
    seed?: number;
    task?: string;
    fake?: boolean;
  } | null;
  error: string | null;
  created: number;
  updated: number;
  finished: number | null;
}
export interface OutputItem {
  id: string;
  kind: string;
  model: string;
  prompt: string;
  url: string;
  poster_url?: string;
  mime: string;
  size_bytes: number;
  metadata: Record<string, any>;
  pinned: boolean;
  principal: string | null;
  created: number;
}
export interface ConversationSummary {
  id: string;
  title: string;
  model: string;
  system_prompt: string;
  message_count: number;
  created: number;
  updated: number;
}
export interface SuggestedPreset {
  id: string;
  name: string;
  description: string;
  assignments: Assignment[];
  warnings: string[];
  weights_ok: boolean;
}
export interface HostHealth {
  platform: string;
  hostname: string;
  fake: boolean;
  cpu_threads: number;
  load_avg: number[] | null;
  uptime_s: number | null;
  ram_total_gb: number;
  ram_used_gb: number | null;
  ram_avail_gb: number | null;
  swap_total_gb: number;
  swap_used_gb: number;
  hugepages_total: number | null;
  hugepages_free: number | null;
  hugepages_1g_total: number | null;
  hugepages_1g_free: number | null;
  hugetlb_gb: number | null;
  disk: { path: string; total_gb: number; used_gb: number; free_gb: number; pct_used: number };
  models_disk?: { path: string; total_gb: number; used_gb: number; free_gb: number; pct_used: number };
  tenstorrent: { dev_present: boolean; device_nodes: string[]; cards_count: number; ttsmi_present: boolean };
  control_plane: { ready_instances: number; total_instances: number; active_jobs: number; telemetry_paused: boolean };
}
export interface Validation {
  ok: boolean;
  errors: string[];
  warnings: string[];
  unmeasured: string[];
}

export const MODALITY_LABEL: Record<string, string> = {
  chat: "CHAT · CODE",
  tts: "SPEECH · TTS",
  stt: "SPEECH · STT",
  image: "IMAGE",
  video: "VIDEO",
  music: "MUSIC",
  embed: "EMBEDDINGS",
  rerank: "RERANK",
  classify: "CLASSIFY",
  other: "OTHER",
};

export function fmtTime(ts: number | null | undefined): string {
  if (!ts) return "never";
  const d = new Date(ts * 1000);
  return d.toLocaleString();
}

export function fmtDuration(s: number | null | undefined): string {
  if (s == null) return "unknown";
  if (s < 90) return `${Math.round(s)} s`;
  return `${(s / 60).toFixed(s < 600 ? 1 : 0)} min`;
}

export function fmtBytes(b: number | null | undefined): string {
  if (b == null) return "0 B";
  if (b < 1024) return `${b} B`;
  if (b < 1024 ** 2) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 ** 3) return `${(b / 1024 ** 2).toFixed(1)} MB`;
  return `${(b / 1024 ** 3).toFixed(2)} GB`;
}
