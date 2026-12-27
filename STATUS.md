# Moatgate status: Updated 18 Dec 2026

**Phase 1b core + Web UI + 13 model plugins (Moatgate Personal Use License v1.0; local only; publishing only after a video).**
Repos in sync locally (`exit-the-moat/moatgate`, `moatgate-index`, and 13 `moatgate-plugin-*` repos; key backup in
`moatgate-keys`). Whisper also runs for real on CPU.

**MiniMax plugins (`minimax-h3`, `minimax-h3-image`, `minimax-music3`):** Included as local runner + quantization-tooling plugins only. Moatgate never hosts or redistributes any weights (original or quantized); users accept the upstream MiniMax licence on their own responsibility and download directly from Hugging Face via the one-click **Accept, download & quantize** workflow.

## Dec 2026 improvements

- **New modalities & async job API**: added `music` modality (`POST/GET/DELETE /v1/audio/music`), `video` async job API
  (`POST/GET/DELETE /v1/videos` for T2V, I2V, and video super-resolution), and `POST /v1/images/edits` (JSON +
  multipart). Backed by SQLite `jobs` table and `JobManager`, plus generic fake runners (`moatgate_runner.fakes`) for
  video (MP4 + poster) and music (stereo WAV).
- **4-card ring & hardware detection**: added `"ring"` link preset in `inventory.py`, real `tt-smi -s` JSON + Linux
  hwmon sensor reading (when `/dev/tenstorrent` + `tt-smi` exist), 3-card column in `what_runs()`, and Prometheus
  `GET /metrics`.
- **Web UI**: enabled the **Video** and **Music** Playground tabs (job submission, progress polling, player, AI-generated
  badge), added image edit mode & size presets, fixed model auto-selection across tabs, added modality filters &
  all-connected-subset card placement & Stop All in **Card plan**, added 3-card matrix column & version rollback UI in
  **Plugins & updates**, added card reset / inventory override / third-party index management in **Settings**, and
  surfaced OSI / attribution / AI-disclosure flags in **Models & downloads**.
- **Plugins (11 total)**:
  - Updated with real card bridge adapters (`moatgate_runner.bridge`): `qwen38-27b` (`1.2.0`), `qwen4-35b-a3b` (`1.1.0`),
    `inkling2-mini` (`1.1.0`), `drama3` (`1.1.0`), `qwen-image-2512` (`1.1.0`), `qwen-image-21` (`1.1.0`),
    `wan22-a14b` (`1.1.0`), `ltx25` (`1.1.0`), `seedvr2-7b` (`1.1.0`), `minimax-music3` (`1.1.0`), plus `whisper` (CPU).
- **Full-Platform Control Plane & Security**:
  - Added DB migration #3 (`telemetry_history`, `outputs`, `conversations`, `users`, `licence_notices`, `builds`),
    `TelemetrySampler` + `host_health()` + `diagnose_cards()`, `StorageManager` (safe weights/cache delete + output pruning),
    and `PluginBuilder` (`runtime`/`compile` build runner) + `run_smoke` (`POST /api/plugins/{pid}/smoke`).
  - Added prefix-aware multi-replica routing (`Gateway.pick` + stats), `suggested_presets(reserve_free=...)`,
    runner job step progress + cancellation endpoints, PNG `tEXt` + WAV `RIFF/LIST/INFO` + `.meta.json` provenance
    embedding, licence file archiving + Linux `posix_fadvise`, multi-user RBAC (`admin|operator|user|viewer`),
    OIDC configuration, and Drama 3 `428` hosted-service operator terms guardrail.
  - Upgraded Web UI with **Outputs** gallery (`Outputs.tsx`), **System** (`System.tsx`: host health, diagnostics,
    storage manager, builds, licences), **Card plan** (suggested presets, optional "Leave 1 card free", per-card keep-free,
    fill copies, live telemetry), **Playground** (persistent conversations + job step details), **Settings** (TOTP 2FA setup
    & recovery codes), and **API & Access** (users/RBAC, 2FA column/reset, collapsible OIDC config, 428 Drama 3 notice modal).
- **TOTP 2FA, Container & Real Hardware Bring-up (4-card Blackhole server)**:
  - Added pure-stdlib RFC 6238 TOTP (`src/moatgate/totp.py`) + 8 single-use recovery codes + anti-replay step tracking,
    DB migration #4, `/api/auth/totp/*` & `401 totp_required` login challenge, plus Web UI login & setup flows.
  - Updated `Dockerfile` `tt` target (pinned to `vllm-tt-metal-src-release-ubuntu-22.04-amd64:0.20.0-de59f8a-03fa3af`
    with isolated `/opt/moatgate/venv`) and `deploy/entrypoint.sh` (`outputs/video`, `licences`, `logs/builds`).
  - Updated `inventory.py` & `telemetry.py` for real `tt-smi 6.6.0` PCIe (`pcie_speed`/`pcie_width`) + hwmon sensors +
    1 GB hugepages (`/sys/kernel/mm/hugepages/hugepages-1048576kB`, `Hugetlb`), and fixed POSIX runner clean shutdown /
    reader draining in `Runner.run` and `Supervisor.stop`.
  - Verified live on 4-card Blackhole hardware (`MOATGATE_FAKE=0`): 4 × p150a detected (`fw 19.15.0.0`), real temps
    & wattage, 16 × 1 GB hugepages, Prometheus `/metrics`, live TOTP + recovery-code login, and live 1-card `ttnn`
    open/matmul `SMOKE_OK` switch -> inference -> provenance -> `stopped_clean` (`0` I/O errors).

Renamed from Drawbridge on 14 Nov (DECISIONS D-30): GitHub repos, local folders and the signing key folder
(`%USERPROFILE%\.moatgate\index-signing\`) all use the new name.

## What works (fake mode, no cards)

- **Core**: FastAPI + Pydantic + SQLite, config from env, redacting logger, a `Principal` on every request, single
  admin (password printed once at first start, session cookie + CSRF header for the UI), hashed scoped API keys with
  per-key rate limits, model allow-lists and `claude-*` alias opt-in.
- **Plugins**: `moatgate.yaml` manifest validator, discovery from `/data/plugins` (installed) and local dev folders,
  the `moatgate_runner` helper library, generic fake runners (chat, tts, stt, image) plus each plugin repo's own
  fake runner.
- **Card plans and switching**: fake 1/2/4-card inventory with a link graph and admin override, plan validation (hard
  errors, soft warnings, "unmeasured" list), presets, the switch state machine (diff, drain, clean/unclean stop,
  linked-group reset only when needed, serialized first cache builds, warm-up as health check, retry once after a
  known open failure, rollback, cancel), progress over SSE, per-instance log tail over SSE, event log.
- **Gateway**: OpenAI chat (stream + non-stream), speech, transcriptions, images (URL or b64), Messages API with the
  streaming event sequence, pings, stop sequences, thinking blocks, tool use (gateway parser), `count_tokens`; model
  listing in both shapes with header dispatch, prefixes and Anthropic pagination; per-instance queues with
  429/503/529 + Retry-After; sampling policy per model; load-on-demand opt-in.
- **Models**: fake download manager with the licence gate (acceptance recorded), write-only HF token, disk usage.
- **Store**: minisign-verified index (pure Python), git fetch at the pinned commit with tree-hash check, fit check per
  topology, "what runs on my box" matrix, review screen data, install with fake self-test before activation,
  rollback to an older installed version, remove rules, extra third-party indexes, voice uploads with consent.
- **Updater**: signed release list, impact (incompatible plugins, cache rebuilds), drain + clean stop + backup, the
  `/data/control` request/result protocol, in-process fake helper; the real helper script has podman, docker and fake
  backends (the fake backend is tested).
- **Web UI**: React + TypeScript + Vite, the six design screens (card plan, switching, models & downloads,
  playground, API/keys/access, plugins & updates) plus logs and settings; checked in a browser at 1440 px and 390 px.
- **Packaging**: multi-stage Dockerfile (`fake` target works on paper; `tt` is a stub), compose (cards) + compose.fake
  (CI), Quadlet unit, `deploy/install.sh --engine podman|docker` (dry-run tested), helper path/service units.
- **Tests**: 52 pytest tests (unit, API, switch flows with injected failures, store/updater, helper script, and the
  official `openai` 3.51 and `anthropic` 2.8 SDKs against a real uvicorn server) pass on Python 3.13 and 3.10.
  CI workflow `.github/workflows/ci.yml` (pytest on 3.10/3.12, UI build, Docker fake image + compose health); it
  will only run once the repo is on GitHub.

## How to run

```sh
cd G:\ideaProjects\moatgate
.venv\Scripts\python -m pytest -q                         # all tests (~70 s)
cd web && npm run build && cd ..                          # UI into src/moatgate/static (git-ignored)
bash scripts/dev-fake.sh                                  # http://127.0.0.1:8090, password dev-admin-pw
```

`dev-fake.sh` uses the three sibling plugin repos as local plugins and the sibling `moatgate-index` repo (signed
with the real index key, verified with the built-in public key) as the index. In the UI: Models & downloads -> accept + download (fake, a few seconds) -> Card plan ->
tap a workload, tap a card -> Apply plan -> watch the switch -> Playground.

Plugin repos: `pytest -q tests/fake` in each, with Moatgate installed (e.g. `G:\ideaProjects\moatgate\.venv`).
Index repo: `.venv\Scripts\python tools/index_tools.py validate|build|verify`, `pytest -q tests`.

## Environment notes

- Windows 11, Python 3.13 (venv) and 3.10 (checked), Node 24 / npm 11. **Not available locally**: Docker, podman,
  minisign CLI. So the Docker image, compose files, Quadlet unit and the helper's podman/docker backends are written
  but **not run**; the CI workflow builds and starts the fake image once the repo is on GitHub.
- Incident: while stopping the dev server I ran an image-wide `taskkill /IM python.exe`, which may have killed other
  local Python processes around 19:06 (reported to the main session). Since then only PID-based kills.

## Resume list (in this order)

**Before anything: re-read this file and docs/phase0.md, re-check the tt-metal release (v0.82.0 final yet?), and run
the test suites (core `pytest -q`, index `pytest -q tests`, each plugin `pytest -q tests/fake`).**

### 1. Phase 0 on the box (needs the cards and the maintainer's go; resets are fine, standard reset + smoke + log)

- Reset scope: is `tt-smi -r 1` alone safe while card 0 serves? Does `tt-smi -r` work from inside the container?
- Clean close per workload on SIGTERM (27B DFlash2, Drama 3, Qwen-Image): close marker, next start without a reset.
- Measure per workload/topology: card DRAM, host RAM, CPU threads, cold/warm load times; Whisper next to the card
  workloads (RTF and tok/s, pinned vs unpinned). These fill the manifests' "unmeasured" fields.
- Firmware 19.15.0 / tt-kmd 2.11.0 against the chosen tt-metal release (documented for 19.8.1 / >= 2.8.0).
- Quadlet `StopTimeout=150` on podman 5.8.2 (untested; fallback `PodmanArgs=--stop-timeout 150`).
- Drama 3 server-wrapper prototype (all buckets warmed, chunking, streaming) and the Qwen-Image persistent loop.

### 2. Phase 1a: port the plugins to one tt-metal release (v0.81.1 unless v0.82.0 is final by then)

- Card image: the `tt` stage `FROM ghcr.io/tenstorrent/tt-metal/tt-metalium-ubuntu-22.04-release-amd64:<tag>`
  (Python 3.10; Moatgate supports it), plus faster-whisper with PyAV < 16, ffmpeg, tt-smi, licence notices under
  `/licenses`.
- vLLM decision: the DFlash2 server imports vLLM (`vllm_tt_plugin` mesh open, `qwen36_vllm.py`); keep vLLM in the
  image or decouple df_server (docs/phase0.md section 2).
- Per plugin, measured and gated steps, blockers reported (no time boxes): 27B DFlash2 (`adapter/server.py` around
  df_server, pass `tools` to the chat template), Drama 3 (server wrapper; 1.x fallback runtime 70222e90), Qwen-Image
  (22 tt_dit patches). Gates as in the plan (section 9, phase 1a), with Sebastian's ear / eye where the plan says so.
- Caches rebuilt through Moatgate's download/convert path; old caches deleted only with the maintainer's yes.

### 3. Then (phase 2 MVP and core work)

- Real inventory (tt-smi JSON, link graph, hwmon temperatures), telemetry sampling and `/metrics`.
- Runner/builder uid separation, plugin builds (`runtime`, `compile`) in the builder, running each plugin's
  `tests/fake` after install.
- Stop-sequence cancellation in runners, job API for long image batches, Messages `strict` validation.
- moatgate.app: set up the names in docs/moatgate-app-links.md when the repos go public (the code already defaults to
  `https://index.moatgate.app`, with GitHub raw as fallback).

## Server facts (checked read-only by the main session, 14 Nov)

Port 8090 is free; `/dev/tenstorrent/0` and `/1` are `crw-rw-rw- root:root` (udev `MODE="0666"`), so device access needs
no `group_add` and no root runners; `/dev/hugepages-1G` exists (`drwxrwxrwx`); podman 5.8.2 is installed; whether its Quadlet
accepts `StopTimeout=150` is **not tested yet** (to verify on the server; fallback `PodmanArgs=--stop-timeout 150`).

## moatgate.app (15 Nov)

Index/updater URLs default to `https://index.moatgate.app` with GitHub raw as fallback (signature checks unchanged,
rollback protection added); UI links default to moatgate.app names. Proposed subdomains/redirects for the maintainer:
`docs/moatgate-app-links.md`. No DNS changed; nothing public.

## Phase 0 desk checks (14 Nov, reading only) -> docs/phase0.md

- tt-metal **v0.82.0 is not final** (no tag; rc2 from 5 Nov), so the rule picks **v0.81.1** (released 23 Oct). Its
  model code has `models/demos/blackhole/qwen36` and `models/tt_dit` (qwenimage).
- **vLLM**: the DFlash2 server imports vLLM (`vllm_tt_plugin` mesh open, `qwen36_vllm.py` subclasses vLLM types);
  Drama 3, Qwen-Image and Whisper don't. Decide in phase 1a: keep vLLM in the card image or decouple df_server.
- **Build**: Ubuntu 22.04, Python 3.10, g++-12, CMake 3.24-4.2, C++20, SFPI, OpenMPI 5.0.7; documented for Blackhole
  with tt-kmd >= 2.8.0 and firmware 19.8.1 (the server runs 2.11.0 / 19.15.0: to verify on cards). A release image
  `ghcr.io/tenstorrent/tt-metal/tt-metalium-ubuntu-22.04-release-amd64:v0.81.1` exists.

## Whisper plugin 1.1.0 (14 Nov, CPU, this PC)

Real faster-whisper runner (large-v3 + base topologies), downloads through the real download manager (licence
acceptance, pinned revision, sha256 check), formats, language detection, streaming. RTF on a desktop i9-13900F (not the
server): base 0.057 (4 threads), large-v3 0.80 (8 threads); see the plugin's results/. Run Moatgate in real mode
without cards (`MOATGATE_FAKE=0`) to use it; the runner needs faster-whisper and PyAV < 16 in Moatgate's Python.

## Index key (14 Nov)

Real minisign key pair generated with Moatgate's own code (key id B36BBD3104EF4DD4). Public key in
`src/moatgate/keys/moatgate-index.pub` (trusted by every release) and in the index repo; the index repo's
`index.json` is signed with it. The secret key is **unencrypted** and outside every repo, with the maintainer
(encrypt it with `moatgate-index/tools/encrypt_secret_key.py` or `minisign -C`). Tests keep using the TEST key.

Open WebUI compatibility is out of scope for now (maintainer's decision); the plain OpenAI API stays.

## Open questions

- Publishing (repos public, ghcr image, moatgate.app redirects): only after a video, each with the maintainer's yes.
- Pinned HF revisions for the 27B and Drama 3 models (manifests say `main` with a TODO; Whisper's are pinned).
- Drama 3 model repo and licence text for `MODEL_LICENCE.md`: taken from the plan; to re-check against the model card.
- Licence screen texts: may change with the results of the separate licence + trademark check.
- vLLM in the card image or not (phase 1a); 4-card cabling (plan section 11, item 8); Docker on a card host.
