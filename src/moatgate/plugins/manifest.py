"""The plugin manifest ``moatgate.yaml`` (plan sections 3 and 3b), as Pydantic models.

One file holds the runtime part (section 3: entry, markers, phases, topologies, sampling) and the distribution part
(section 3b: requires, build, permissions, models, cache sizes). Resource numbers may be a number or the string
``"unmeasured"``; the validator then shows "resources not measured" instead of guessing (plan section 3).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .. import SUPPORTED_PLUGIN_APIS

MODALITIES = ("chat", "tts", "stt", "image", "video", "music", "embed", "rerank", "classify", "other")
# Modality -> the public routes it may declare
ROUTES = {
    "chat": {"POST /v1/chat/completions", "POST /v1/completions", "POST /v1/messages"},
    "tts": {"POST /v1/audio/speech"},
    "stt": {"POST /v1/audio/transcriptions"},
    "image": {"POST /v1/images/generations", "POST /v1/images/edits"},
    "video": {"POST /v1/videos"},
    "music": {"POST /v1/audio/music"},
    "embed": {"POST /v1/embeddings"},
}
Measured = Union[float, Literal["unmeasured"]]
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Phase(_M):
    match: str
    phase: str

    @field_validator("match")
    @classmethod
    def _regex(cls, v: str) -> str:
        re.compile(v)
        return v


class Runtime(_M):
    tt_metal: str = "none"                      # tree in the image, a runtime id, or "none" (CPU)
    entry: list[str]                            # command run as the runner (cwd = plugin folder)
    fake_entry: list[str] | None = None         # runner for MOATGATE_FAKE=1; default: the core's generic fake
    close_marker: str = "MOATGATE_CLOSED"     # regex; printed after a clean device close
    ready_marker: str | None = None             # regex; optional, /ready is the authority
    open_failure: list[str] = Field(default_factory=lambda: [
        r"Timed out while waiting for active ethernet core",
        r"wait_for_fabric_router_sync",
        r"(?i)fabric\s+router\s+sync",
        r"(?i)failed to open device",
    ])
    phases: list[Phase] = Field(default_factory=list)

    @field_validator("close_marker", "ready_marker")
    @classmethod
    def _validate_marker_regex(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v

    @field_validator("open_failure")
    @classmethod
    def _validate_open_failure_regexes(cls, v: list[str]) -> list[str]:
        for pat in v:
            re.compile(pat)
        return v


class LoadMin(_M):
    cold: float | None = None
    warm: float | None = None


class Topology(_M):
    name: str
    cards: int = Field(ge=0)                    # 0 = CPU only
    links: Literal["required", "none"] = "none"
    mesh: list[int] | None = None
    env: dict[str, str] = Field(default_factory=dict)
    card_dram_gb: Measured = "unmeasured"
    host_ram_gb: Measured = "unmeasured"
    cpu_threads: Measured = "unmeasured"
    max_concurrency: int = Field(default=1, ge=1)
    queue_depth: int = Field(default=16, ge=0)
    context: int | None = None
    max_output_tokens: int | None = None
    load_min: LoadMin = Field(default_factory=LoadMin)
    load_min_source: str | None = None          # where load_min comes from (README, result file)
    reset_after_stop: Literal["never", "unclean", "always"] = "unclean"
    measured_on: list[str] = Field(default_factory=list)   # e.g. ["x16"]: warn on other slots
    # Optional: this topology serves only these model names / needs only these weights (repos). Default: all.
    model_names: list[str] | None = None
    models: list[str] | None = None

    @model_validator(mode="after")
    def _links(self):
        if self.links == "required" and self.cards < 2:
            raise ValueError(f"topology {self.name}: links: required needs at least 2 cards")
        return self


class QuantizeSpec(_M):
    entry: list[str]                            # local conversion/quantize command (cwd = plugin dir)
    label: str = "Local quantization"
    format: str = "bf4"
    cache_subdir: str | None = None             # subdir under /data/cache/<plugin_id>/
    keep_raw: bool = True                       # keep raw HF files after quantizing (False = prune optional)
    notes: str | None = None


class ModelWeights(_M):
    repo: str
    revision: str = "main"
    local_name: str | None = None
    size_gb: Measured = "unmeasured"
    licence: str = "see model card"
    allow_patterns: list[str] | None = None
    gated: bool = False
    quantize: QuantizeSpec | None = None


class Licence(_M):
    spdx: str
    summary: str = ""
    restrictions: list[str] = Field(default_factory=list)
    url: str | None = None
    osi: bool | None = None
    attribution: str | None = None
    ai_disclosure: bool = False

    @property
    def hosted_service(self) -> str:
        # Match actual hosted-service operator restrictions (e.g. "No hosted TTS service for others"),
        # avoiding false positives on disclaimers like "zero weights are hosted or redistributed".
        if any(re.search(r"\b(?:no\s+hosted|hosted[\s-]+(?:service|tts|stt|llm|ai|api|inference|for\s+others))", r, re.I)
               for r in self.restrictions):
            return "notice"
        if self.osi or self.spdx.startswith(("Apache-", "MIT", "BSD-", "MPL-")):
            return "open"
        return "review"


class Requires(_M):
    plugin_api: int = 1
    moatgate: str = ">=0.1"
    runtime: str = "none"
    firmware: str | None = None
    tt_kmd: str | None = None
    arch: str | None = None
    boards: list[str] = Field(default_factory=list)


class Build(_M):
    kind: Literal["none", "jit-kernels", "runtime", "compile"] = "none"
    steps: list[str] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)


class Permissions(_M):
    network_at_runtime: bool = False
    host_ram_gb: Measured = "unmeasured"
    writes: list[str] = Field(default_factory=lambda: ["cache"])


class Sampling(_M):
    temperature: list[float] | None = None      # [min, max]; [0, 0] = greedy only
    top_p: list[float] | None = None


class ModelName(_M):
    name: str
    display_name: str | None = None


class Manifest(_M):
    schema_: int = Field(default=1, alias="schema")
    id: str
    version: str
    display_name: str
    summary: str = ""
    modality: Literal["chat", "tts", "stt", "image", "video", "music", "embed", "rerank", "classify", "other"]
    api: list[str]
    model_names: list[str] = Field(min_length=1)
    tool_parser: Literal["qwen3", "hermes", "none"] = "none"
    vision: bool = False
    runtime: Runtime
    topologies: list[Topology] = Field(min_length=1)
    models: list[ModelWeights] = Field(default_factory=list)
    licence: Licence
    sampling: Sampling = Field(default_factory=Sampling)
    fake: bool = False
    requires: Requires = Field(default_factory=Requires)
    build: Build = Field(default_factory=Build)
    permissions: Permissions = Field(default_factory=Permissions)
    cache_gb: dict[str, Measured] = Field(default_factory=dict)
    # Free-form facts shown in the UI, each with a source (no number without a source).
    facts: list[dict[str, str]] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("id must be lowercase letters, digits and '-', 3-64 chars")
        return v

    @field_validator("version")
    @classmethod
    def _ver(cls, v: str) -> str:
        if not SEMVER_RE.match(v):
            raise ValueError("version must be semver (MAJOR.MINOR.PATCH)")
        return v

    @model_validator(mode="after")
    def _check(self):
        if self.schema_ != 1:
            raise ValueError(f"unsupported manifest schema {self.schema_} (this Moatgate reads schema 1)")
        if self.requires.plugin_api not in SUPPORTED_PLUGIN_APIS:
            raise ValueError(f"plugin_api {self.requires.plugin_api} not supported (supported: "
                             f"{list(SUPPORTED_PLUGIN_APIS)})")
        allowed = ROUTES.get(self.modality)
        for r in self.api:
            if allowed is not None and r not in allowed:
                raise ValueError(f"route '{r}' does not belong to modality '{self.modality}'")
            if self.modality == "other" and not r.split(" ", 1)[-1].startswith(f"/v1/x/{self.id}/"):
                raise ValueError("modality 'other' routes must live under /v1/x/<plugin id>/")
        names = [t.name for t in self.topologies]
        if len(names) != len(set(names)):
            raise ValueError("topology names must be unique")
        repos = {w.repo for w in self.models}
        for t in self.topologies:
            extra = set(t.model_names or []) - set(self.model_names)
            if extra:
                raise ValueError(f"topology {t.name}: model names {sorted(extra)} are not in model_names")
            missing = set(t.models or []) - repos
            if missing:
                raise ValueError(f"topology {t.name}: weights {sorted(missing)} are not in models")
        return self

    def topology(self, name: str) -> Topology | None:
        return next((t for t in self.topologies if t.name == name), None)

    def names_of(self, t: Topology) -> list[str]:
        return list(t.model_names) if t.model_names else list(self.model_names)

    def weights_of(self, t: Topology | None) -> list[ModelWeights]:
        if t is None or t.models is None:
            return list(self.models)
        return [w for w in self.models if w.repo in t.models]

    def topologies_serving(self, name: str) -> list[Topology]:
        return [t for t in self.topologies if name in self.names_of(t)]

    @property
    def greedy_only(self) -> bool:
        t = self.sampling.temperature
        return bool(t) and t[1] == 0


class ManifestError(Exception):
    pass


def load_manifest(path: Path) -> Manifest:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ManifestError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise ManifestError(f"{path}: not a mapping")
    try:
        return Manifest.model_validate(data)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())
        raise ManifestError(f"{path}: {msgs}") from e
