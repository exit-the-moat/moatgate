# Moatgate

One container with a web UI that runs AI workloads (chat/code LLMs, text to speech, speech to text, images, later
video) on 1, 2 or 4 Tenstorrent cards: split the cards between workloads, switch plans in one click, and talk to
everything through **OpenAI-compatible** and **Messages-API-compatible** HTTP APIs. Workloads are plugins from their
own repositories, listed in a minisign-signed index, reviewed before anything runs. Moatgate updates itself through
a small host helper with automatic rollback.

From the YouTube channel [Exit the Moat](https://www.youtube.com/@ExitTheMoat). Moatgate is not affiliated with
Tenstorrent, OpenAI or Anthropic. It is API-compatible with the Messages API; it is not Claude, and answers always
come from the local models.

> **Status: paused (15 Nov 2026), fake mode only.** The control plane, gateway, store, updater and UI work end to end against fake
> runners (no cards). The real card adapters for the plugins are being ported (see [STATUS.md](STATUS.md)).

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

Rootful podman (primary) or Docker Engine + Compose, with tt-kmd, 1 GB hugepages (4 per card) and the data folder on a
fast disk. `deploy/install.sh --engine podman|docker --data <dir> --digest sha256:<...>` writes the Quadlet unit or
the compose file and installs the update helper. The card image (`--target tt`) is a stub until the tt-metal port is
done; see the Dockerfile.

| | podman (primary) | Docker Engine + Compose |
|---|---|---|
| Unit | Quadlet `moatgate.container` | `compose.yaml` + `.env` |
| Card devices | `AddDevice=/dev/tenstorrent` | explicit `/dev/tenstorrent/<n>` list |
| memlock | default | `ulimits: memlock: -1` (guess: required) |
| Stop timeout | `StopTimeout=150` | `stop_grace_period: 150s` |
| Updater | helper -> Quadlet `Image=` line | helper -> `.env` + `docker compose up --wait` |
| Verified on cards | not yet | not yet |

## Develop

```sh
.venv/bin/pytest -q                  # unit, API and official-SDK tests against fake mode
(cd web && npm run dev)              # UI with hot reload, proxied to a running Moatgate on :8090
```

Layout: `src/moatgate/` (control plane: `control/` plans, supervisor, switch state machine; `gateway/` both API
families; `store/` downloads, index, fetch, fit, plugin store, updater; `api/` management routes),
`src/moatgate_runner/` (the helper library plugin adapters use, plus generic fake runners), `web/` (React UI),
`deploy/` (Dockerfile entrypoint, compose, Quadlet, install script, host helper), `docs/`.

Licence: Moatgate Personal Use License (v1.1 — with Anthropic Exclusion; see [LICENSE](LICENSE)). **Patreon Commercial Beta:** Personal, non-commercial use remains free. During Moatgate's beta, active paid members of the [Exit the Moat Patreon](https://www.patreon.com/Exitthemoat) receive a temporary commercial licence to run Moatgate up to their tier's card count (**Moat Watcher**: 1 card · **Bridge Builder**: up to 2 cards · **Ladder Climber**: up to 4 cards), valid only while subscribed during beta (planned post-beta target: **€99/card/year**, no SLA, Moatgate only — does not override upstream model licences or Section 0's Anthropic Exclusion). For 8+ cards, B2B VAT invoices, or hosted services, contact us via [moatgate.app](https://moatgate.app). **Anthropic PBC and any AI models created or operated by Anthropic** (Claude, Fable, Opus, Sonnet, Haiku, etc.) are strictly prohibited from accessing, training on, or using any part of this repository — in response to Anthropic's [December 18, 2026 announcement](https://www.anthropic.com/news/expanding-safeguards-ai-research) and [Exit the Moat Episode 7](https://youtu.be/hUXQGK12asw). Third-party licences of image contents go under `/licenses` in the image.
