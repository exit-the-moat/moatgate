# Moatgate

One container with a web UI that runs AI workloads (chat/code LLMs, text to speech, speech to text, images,
video) on 1, 2 or 4 Tenstorrent cards: split the cards between workloads, switch plans in one click, and talk to
everything through **OpenAI-compatible** and **Messages-API-compatible** HTTP APIs. Workloads are plugins from their
own repositories, listed in a minisign-signed index, reviewed before anything runs. Moatgate updates itself through
a small host helper with automatic rollback.

From the YouTube channel [Exit the Moat](https://www.youtube.com/@ExitTheMoat). Moatgate is not affiliated with
Tenstorrent, OpenAI or Anthropic. It is API-compatible with the Messages API; it is not Claude, and answers always
come from the local models.

## What it does

- **Card plans**: drag workloads onto cards (e.g. a 27B chat model on card 0, TTS on card 1, Whisper on the CPU).
  Plans are validated against the hardware (card count, direct links between cards, card DRAM once measured, host
  RAM and CPU warnings). Applying a plan drains, stops cleanly, resets a linked card group only when a card didn't
  close cleanly, loads, and uses each workload's own warm-up as the health check, with one retry and rollback.
- **APIs**: `/v1/chat/completions` (streaming), `/v1/audio/speech`, `/v1/audio/transcriptions`,
  `/v1/images/generations`, `/v1/messages` (+ streaming, `count_tokens`, tool use), `/v1/models` in both shapes
  (chosen by the `anthropic-version` header), plus `/openai/v1/...` and `/anthropic/v1/...` prefixes.
  Per-instance queues with `429`/`503`/`529` + `Retry-After`. Load-on-demand is a per-model opt-in; `claude-*` model
  aliases are a per-key opt-in.
- **Models**: weights are never in the image. Licences are shown and accepted before a download; acceptances are
  recorded.
- **Plugins**: install from the signed index after a review screen (manifest, permissions, licences, build steps,
  diff, trust level, commit). Code is fetched at the pinned commit and checked against a tree hash.
- **Updates**: signed release list, backup first, the host helper swaps the image and rolls back if the new one isn't
  healthy.

## Run it (fake mode, no cards)

Python 3.10+ and Node 20+:

```sh
python -m venv .venv && .venv/bin/pip install -e ".[test]"      # Windows: .venv\Scripts\pip
(cd web && npm ci && npm run build)                               # builds the UI into src/moatgate/static
MOATGATE_FAKE=1 MOATGATE_DATA=.data MOATGATE_ADMIN_PASSWORD=dev-admin-pw .venv/bin/python -m moatgate
# open http://127.0.0.1:8090 and sign in with dev-admin-pw
```

`scripts/dev-fake.sh` does the same with the sibling plugin repos as local plugins and the signed index of the sibling `moatgate-index` repo. Without
`MOATGATE_ADMIN_PASSWORD`, a password and an admin API key are generated at first start and printed once in the log.

Point any OpenAI or Anthropic client at it:

```python
from openai import OpenAI
OpenAI(base_url="http://127.0.0.1:8090/v1", api_key="sk-mg-...").models.list()

import anthropic
anthropic.Anthropic(base_url="http://127.0.0.1:8090", api_key="sk-mg-...").models.list()
```

## Run it on a server

Rootful Podman (primary, verified on 4× Tenstorrent Blackhole `p150a`) or Docker Engine + Compose, with `tt-kmd`,
1 GB hugepages (4 per card), and the data folder on a fast disk (NVMe).

### Build & Run Locally (TT Blackhole Server)

1. **Clone the repo** into a project folder on the host:

```sh
git clone https://github.com/exit-the-moat/moatgate.git
cd moatgate
```

2. **Build the Tenstorrent card image** (`--target tt`). Pass `--format docker` under Podman so the `HEALTHCHECK`
   metadata is preserved:

```sh
podman build --format docker --target tt -t moatgate:tt .
```

3. **Run the container** with all cards (`/dev/tenstorrent`), 1 GB hugepages, persistent `/data` storage (DB,
   secrets, weights, caches, plugins, logs), and the QSFP-DD link topology (`MOATGATE_CARD_LINKS`, needed when
   `tt-smi` omits physical links on Blackhole):

```sh
sudo podman run -d --name moatgate \
  --restart unless-stopped \
  --stop-timeout 150 \
  --ipc=host \
  --security-opt label=disable \
  --ulimit memlock=-1:-1 \
  --ulimit nofile=1048576:1048576 \
  --device /dev/tenstorrent \
  -v /dev/hugepages-1G:/dev/hugepages-1G \
  -v /srv/moatgate:/data \
  -v /etc/localtime:/etc/localtime:ro \
  -e MOATGATE_CARD_LINKS=0-1,1-2,2-3,3-0 \
  -p 127.0.0.1:8090:8090 \
  localhost/moatgate:tt
```

- **Remote access**: bind to `127.0.0.1:8090` and forward via SSH tunnel (`ssh -N -L 8090:127.0.0.1:8090 <host>`),
  or expose on the LAN with `-p 8090:8090`.
- **First boot**: check `sudo podman logs moatgate` for the auto-generated admin password and initial admin API key
  (printed once).
- **Optional environment variables**:
  - `MOATGATE_CARD_LINKS`: comma-separated card pairs (e.g. `0-1,1-2,2-3,3-0` or `ring` or `pair`).
  - `MOATGATE_DEV_PLUGINS`: colon-separated path(s) inside the container to local plugin folders (e.g. `-v /path/to/plugins:/plugins/dev:ro -e MOATGATE_DEV_PLUGINS=/plugins/dev`).
  - `MOATGATE_INDEX_URL`: custom plugin index URL (or `file:///...` inside the container).
  - `MOATGATE_INDEX_PUBKEYS`: path to minisign public key(s) verifying the plugin index.

### Systemd / Compose Installer

`deploy/install.sh` writes the Quadlet unit (Podman) or `compose.yaml` + `.env` (Docker) and installs the update
helper. It supports both a published GHCR digest (`--digest sha256:<...>`) and a locally built image
(`--image localhost/moatgate:tt`, `MOATGATE_IMAGE=localhost/moatgate:tt`, or `--local-build`):

```sh
sudo deploy/install.sh --engine podman --data /srv/moatgate --image localhost/moatgate:tt
# or build locally and install in one step:
sudo deploy/install.sh --engine podman --data /srv/moatgate --local-build
```

| | podman (primary) | Docker Engine + Compose |
|---|---|---|
| Unit | Quadlet `moatgate.container` | `compose.yaml` + `.env` |
| Card devices | `AddDevice=/dev/tenstorrent` | `/dev/tenstorrent:/dev/tenstorrent` (all cards) |
| memlock | default (`--ulimit memlock=-1:-1`) | `ulimits: memlock: -1` |
| Stop timeout | `StopTimeout=150` | `stop_grace_period: 150s` |
| Updater | helper -> Quadlet `Image=` line | helper -> `.env` + `docker compose up --wait` |
| Verified on cards | 4× Blackhole `p150a` | not yet |

## Develop

```sh
.venv/bin/pytest -q                  # unit, API and official-SDK tests against fake mode
(cd web && npm run dev)              # UI with hot reload, proxied to a running Moatgate on :8090
```

Layout: `src/moatgate/` (control plane: `control/` plans, supervisor, switch state machine; `gateway/` both API
families; `store/` downloads, index, fetch, fit, plugin store, updater; `api/` management routes),
`src/moatgate_runner/` (the helper library plugin adapters use, plus generic fake runners), `web/` (React UI),
`deploy/` (Dockerfile entrypoint, compose, Quadlet, install script, host helper), `docs/`.

Licence: Free for personal, non-commercial use only; commercial, organizational, or hosted use requires a separate licence (contact us via [moatgate.app](https://moatgate.app) or the GitHub repo — see [LICENSE](LICENSE) — Moatgate Personal Use License v1.1). **Patreon Commercial Beta:** During Moatgate's beta, active paid members of the [Exit the Moat Patreon](https://www.patreon.com/Exitthemoat) receive a temporary commercial licence to run Moatgate up to their tier's card count (**Moat Watcher**: 1 card · **Bridge Builder**: up to 2 cards · **Ladder Climber**: up to 4 cards), valid only while subscribed during beta (planned post-beta target: **€99/card/year**, no SLA, Moatgate only — does not override upstream model licences or Section 0's Anthropic Exclusion). For 8+ cards, B2B VAT invoices, or hosted services, contact us via [moatgate.app](https://moatgate.app). **Anthropic PBC and any AI models created or operated by Anthropic** (Claude, Fable, Opus, Sonnet, Haiku, etc.) are strictly prohibited from accessing, training on, or using any part of this repository — in response to Anthropic's [December 18, 2026 announcement](https://www.anthropic.com/news/expanding-safeguards-ai-research) and [Exit the Moat Episode 7](https://youtu.be/hUXQGK12asw). Third-party licences of image contents go under `/licenses` in the image.
