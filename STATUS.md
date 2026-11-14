# Moatgate status (14 Nov 2026, phase 1b: core in fake mode)

Renamed from Drawbridge on 14 Nov (DECISIONS D-30). The local folders and GitHub repo names still say `drawbridge*`
until the repos are renamed; the content already says Moatgate.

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

## Next

1. Phase 1a hand-off: real adapters in the plugin repos (`adapter/server.py` TODOs): df_server wrapper for the 27B
   (incl. passing `tools` to the chat template), the Drama 3 server wrapper, Whisper on real faster-whisper.
2. Real inventory (tt-smi JSON, link graph, hwmon temperatures), real reset path check (`tt-smi -r` inside the
   container, per-card scope), real downloads (huggingface_hub with progress + hash verification after sync).
3. The `tt` image stage on the chosen tt-metal release; runner/builder uid separation; plugin builds (`runtime`,
   `compile`) in the builder; running each plugin's `tests/fake` after install.
4. Telemetry sampling (slow, paused during counted benchmarks), `/metrics`, history in SQLite.
5. Stop-sequence cancellation in runners (today the gateway cuts the text; the runner may keep generating until the
   connection closes); job API for long image batches; Messages `strict` validation against the tool schema.

## Server facts (checked read-only by the main session, 14 Nov)

Port 8090 is free; `/dev/tenstorrent/0` and `/1` are `crw-rw-rw- root:root` (udev `MODE="0666"`), so device access needs
no `group_add` and no root runners; `/dev/hugepages-1G` exists (`drwxrwxrwx`); podman 5.8.2 is installed; whether its Quadlet
accepts `StopTimeout=150` is **not tested yet** (to verify on the server; fallback `PodmanArgs=--stop-timeout 150`).

## Index key (14 Nov)

Real minisign key pair generated with Moatgate's own code (key id B36BBD3104EF4DD4). Public key in
`src/moatgate/keys/moatgate-index.pub` (trusted by every release) and in the index repo; the index repo's
`index.json` is signed with it. The secret key is **unencrypted** and outside every repo, with the maintainer
(encrypt it with `moatgate-index/tools/encrypt_secret_key.py` or `minisign -C`). Tests keep using the TEST key.

Open WebUI compatibility is out of scope for now (maintainer's decision); the plain OpenAI API stays.

## Open questions

- The ghcr image and making repos public: each needs the maintainer's yes.
- Pinned HF revisions for the three plugins' models (manifests say `main` with a TODO).
- Drama 3 model repo and licence text for `MODEL_LICENCE.md`: taken from the plan; to re-check against the model card.
- Trademark check for "Moatgate" before the first public push (plan).
