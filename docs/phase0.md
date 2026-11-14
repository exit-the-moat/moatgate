# Phase 0 desk checks (14 Nov 2026, reading only, no server)

Three questions from the roadmap (plan section 9, phase 0) that can be answered without the cards. Everything here
was read from public sources on 14 Nov 2026; the URLs are listed so the checks can be repeated.

## 1. Which tt-metal release? v0.82.0 is not final; the rule picks **v0.81.1**

The rule (Sebastian): v0.82.0 if final, else v0.81.1.

| Tag | State (GitHub releases API) | Published |
|---|---|---|
| v0.82.0 | **does not exist** (`/releases/tags/v0.82.0` -> 404; no `refs/tags/v0.82.0`) | - |
| v0.82.0-rc2 | pre-release | 2026-11-05 |
| v0.82.0-rc1 | pre-release | 2026-11-04 |
| v0.81.1 | **release** (not pre-release, not draft) | 2026-10-23 |
| v0.83.0-dev20261108 | newest nightly in the list | 2026-11-08 |

Source: `https://api.github.com/repos/tenstorrent/tt-metal/releases?per_page=60` and `/releases/tags/<tag>`.
v0.81.1 ships `.deb` packages for Ubuntu 22.04 and 24.04, `tt-metalium.tar.gz`, `INSTALLING.md`, `CHANGELOG.txt`.
PyPI: `ttnn` 0.81.1 is the latest wheel (cp310 and cp312, `manylinux_2_34_x86_64`, `requires_python >= 3.10`); no
0.82.0 wheel (`https://pypi.org/pypi/ttnn/json`).

The model code our ports build on is in v0.81.1: `models/demos/blackhole/qwen36` (DFlash2 overlay, Drama 3 port) and
`models/tt_dit` with `pipelines/qwenimage` (Qwen-Image patches) both exist at the tag (GitHub contents API). Whether
our overlays and patches still apply is the phase 1a work, not checked here.

Re-check v0.82.0 before phase 1a starts: if it turns final first, the rule switches to it.

## 2. Which of our ports import vLLM?

Read in `exit-the-moat/tenstorrent` (local checkout, commit 4b6349f) and the plugin manifests:

| Port / plugin | Imports vLLM? | Where |
|---|---|---|
| Qwen 3.8 27B DFlash2 (`qwen38-27b-p150-dflash2`, plugin `qwen38-27b`) | **yes** | `qwen36/ep2_dflash/df_server.py:96` imports `vllm_tt_plugin.worker.open_mesh_device`; `df_server.py:108` imports `Qwen36ForCausalLM` from `qwen36/tt/qwen36_vllm.py`, which imports `vllm.model_executor.models.interfaces`, `vllm.model_executor.models.qwen3_5` and `vllm.multimodal` (lines 18-24) |
| Qwen 3.8 27B plain vLLM-TT (`qwen38-27b-p150x2`, Episode 1) | **yes** | runs the vLLM OpenAI server; `patches/qwen36_vllm.py` imports vLLM |
| Drama 3 (`fish-drama3-p150`, plugin `drama3`) | no | only mentioned in docs |
| Qwen-Image-2512 (`qwen-image-2512-p150x2`) | no | only mentioned in docs |
| Whisper (plugin `whisper`) | no | faster-whisper on CPU |

Consequence for the image: vLLM can't simply be dropped. Two options for phase 1a, to decide there:
- keep vLLM + `vllm_tt_plugin` in the card image, at versions that match v0.81.1 (they come from the
  tt-inference-server image today, `0.20.0-de59f8a-03fa3af`); or
- give `df_server.py` its own mesh-open helper and a model wrapper that doesn't subclass vLLM types, so only the Ep1
  plain-vLLM path needs vLLM (it is not a planned plugin). This is the smaller image, and Drama 3, Qwen-Image and
  Whisper never needed vLLM.

## 3. What v0.81.1 needs to build and run

From the tag's `INSTALLING.md`, `install_dependencies.sh`, `dockerfile/Dockerfile`, `CMakeLists.txt` (raw files at
`https://raw.githubusercontent.com/tenstorrent/tt-metal/v0.81.1/...`) and the GHCR tag list:

| Item | v0.81.1 |
|---|---|
| OS | Ubuntu 22.04 (the documented target for Blackhole); 24.04 packages also published |
| Python | 3.10 (documented); wheels for 3.10 and 3.12 |
| Compiler | g++-12 on Ubuntu 22.04, g++-14 on 24.04 (`install_dependencies.sh`); C++20 |
| CMake / build | CMake 3.24 to 4.2 (`cmake_minimum_required`), the script installs 4.0.2; Ninja |
| Other build deps | SFPI (Tensix compiler package), OpenMPI v5.0.7 ULFM (`--no-distributed` skips it) |
| Driver / firmware (documented for Blackhole) | TT-KMD v2.8.0 or above, firmware bundle 19.8.1, TT-SMI v5.0.0 or above |
| Release image | `ghcr.io/tenstorrent/tt-metal/tt-metalium-ubuntu-22.04-release-amd64:v0.81.1` exists (tags `v0.81.1`, `latest`, `latest-rc`) |

Notes against our setup:
- The server runs tt-kmd 2.11.0 and firmware 19.15.0, newer than the documented 2.8.0 / 19.8.1. "Or above" covers the
  driver; the firmware row names one bundle. Compatibility of 19.15.0 with v0.81.1 is **to verify on the cards**
  (phase 0 on the box).
- Moatgate's control plane supports Python 3.10 (the test suite passes on 3.10 and 3.13), so the `tt` image stage can
  start `FROM` the v0.81.1 release image (Python 3.10) with Moatgate in its own venv, instead of building tt-metal
  ourselves. Whether the release image contains everything our plugins import (and vLLM, see section 2) is the next
  check.
- Our current tree `de59f8a` and Drama 3's `70222e90` stay as fallback runtimes (plan rev 3); whether they build with
  this toolchain is still open.

## Still open for phase 0 on the box (needs the cards, not done)

Reset scope (`tt-smi -r 1` alone while card 0 serves; `tt-smi -r` from inside the container), clean close per
workload, per-workload card DRAM / host RAM / CPU threads / load times, Whisper next to the card workloads, firmware
19.15.0 with v0.81.1.
