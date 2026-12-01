"""Load model profiles and apply the tuner's local overrides."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from local_agent.paths import overrides_path, profiles_path

# Keys a user (or the tuner) may set in overrides.json. Anything else is a
# typo and should fail loudly instead of being ignored.
OVERRIDABLE = {
    "context",
    "n_predict",
    "n_cpu_moe",
    "n_cpu_ffn",
    "n_gpu_layers",
    "flash_attn",
    "batch_size",
    "ubatch_size",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "repeat_penalty",
    "reasoning",
    "reasoning_budget",
    "reasoning_effort",
    "agent_max_tokens",
    "agent_max_tokens_ceiling",
    "port",
    "host",
    "fit",
    "parallel",
    "cache_type_k",
    "cache_type_v",
    "preserve_thinking",
    "reasoning_replay_turns",
    # Agent-loop knobs. The tuner does not write these; a hand edit may.
    "plan_turns",
    "implement_turns",
    "exploration_cap",
    "exploration_bonus_turns",
    "api_misuse_patterns",
    "cheat_sheet_markers",
    "extra_probe_patterns",
    "extra_scratch_markers",
    "review_verify_only_pass",
    "extract_verify_commands",
    "repo_map",
    "repo_map_tokens",
    "steps",
    "max_steps",
    "step_turns",
    "step_replans",
    "step_attempts",
    "step_fix_rounds",
    "api_lookup",
    "api_lookup_budget",
    "memory_min_available_mb",
    "memory_min_commit_mb",
    "memory_wait_seconds",
    "memory_poll_seconds",
    "shared_compilation",
    "shutdown_dotnet_build_server",
    "watchdog_minutes",
}


@dataclass
class Profile:
    """One llama-server configuration plus the sampling the agent sends."""

    name: str
    role: str
    description: str
    optional: bool
    repo: str
    filename: str
    download_url: str
    size_bytes: int
    quant: str
    architecture: str
    moe: bool
    block_count: int
    context: int
    n_predict: int
    n_gpu_layers: str
    tune_candidates: list[int]
    reasoning: str
    temperature: float
    top_p: float
    top_k: int
    min_p: float
    repeat_penalty: float
    agent_max_tokens: int
    agent_max_tokens_ceiling: int
    host: str
    port: int
    parallel: int
    fit: str
    flash_attn: str
    cache_type_k: str
    cache_type_v: str
    batch_size: int
    ubatch_size: int
    jinja: bool
    timeout_seconds: int
    request_timeout_seconds: int
    n_cpu_moe: int | None = None
    n_cpu_ffn: int | None = None
    reasoning_budget: int | None = None
    reasoning_effort: str | None = None
    preserve_thinking: bool = False
    reasoning_replay_turns: int = 0
    total_params_b: float | None = None
    active_params_b: float | None = None
    notes: str = ""
    expected: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    # Harness budgets. Missing catalog keys keep these defaults so old
    # profiles and overrides files still load.
    plan_turns: int = 8
    implement_turns: int = 30
    exploration_cap: int = 10
    exploration_bonus_turns: int = 0
    api_misuse_patterns: list[str] = field(default_factory=list)
    cheat_sheet_markers: list[str] = field(default_factory=list)
    extra_probe_patterns: list[str] = field(default_factory=list)
    extra_scratch_markers: list[str] = field(default_factory=list)
    # A fix vote whose open items only ask to re-run checks the harness
    # already passed is accepted. A task or AGENTS.md key of the same name
    # overrides this. The default stays on so an existing profile does not
    # have to set it.
    review_verify_only_pass: bool = True
    # Backtick commands in Acceptance criteria are not run unless this is
    # set. A guessed command is riskier than an explicit verify_commands list.
    extract_verify_commands: bool = False
    # Symbol index injected into plan and implement. Tokens are estimated at
    # 4 characters each. 4000 sits in the 3–6k band; the resolver caps at 6000.
    repo_map: bool = True
    repo_map_tokens: int = 4000
    # After the plan, split the work into small checked steps. On by default:
    # one 30-turn implement phase was hitting the turn budget and rewriting
    # large files in a single shot. A reply that is not a step list falls
    # back to that single phase. Task and AGENTS.md keys of the same names
    # override these.
    steps: bool = True
    max_steps: int = 6
    step_turns: int = 12
    step_replans: int = 1
    # Per-step implement attempts, and fix rounds inside one attempt.
    # Clamped to 1–5 when the run starts. Task front matter wins.
    step_attempts: int = 3
    step_fix_rounds: int = 3
    # NuGet API lookup. On by default: a .NET task with no package index
    # gets an empty result, and a task that has packages gets real signatures
    # instead of a hand-written cheat sheet. Task and AGENTS.md override these.
    api_lookup: bool = True
    api_lookup_budget: int = 1600
    # Pause a task before it starts a child when physical memory or commit
    # headroom is below these floors. 0 disables that one check.
    memory_min_available_mb: int = 512
    memory_min_commit_mb: int = 1536
    memory_wait_seconds: int = 60
    memory_poll_seconds: float = 5.0
    # VBCSCompiler and the MSBuild node server stay out of unattended runs.
    # Set shared_compilation true to leave the compiler server alone.
    shared_compilation: bool = False
    shutdown_dotnet_build_server: bool = True
    # Queue watchdog. Independent of the per-task time budget. 0 disables it.
    watchdog_minutes: float = 30.0

    @property
    def offload_flag(self) -> str:
        """Which offload knob this profile tunes."""

        return "n_cpu_moe" if self.moe else "n_cpu_ffn"

    @property
    def offload_value(self) -> int:
        value = self.n_cpu_moe if self.moe else self.n_cpu_ffn
        if value is None:
            raise ValueError(f"profile {self.name} has no {self.offload_flag}")
        return value


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def load_catalog(path: Path | None = None) -> dict[str, Any]:
    catalog_path = path or profiles_path()
    if not catalog_path.is_file():
        raise FileNotFoundError(f"profile catalog not found: {catalog_path}")
    return _load_json(catalog_path)


def load_overrides(path: Path | None = None) -> dict[str, dict[str, Any]]:
    override_file = path or overrides_path()
    if not override_file.is_file():
        return {}
    data = _load_json(override_file)
    cleaned: dict[str, dict[str, Any]] = {}
    for name, values in data.items():
        if name.startswith("_"):
            continue
        if not isinstance(values, dict):
            raise ValueError(f"override for {name} must be an object")
        unknown = sorted(set(values) - OVERRIDABLE)
        if unknown:
            raise ValueError(
                f"unknown override keys for {name}: {', '.join(unknown)}. "
                f"Allowed: {', '.join(sorted(OVERRIDABLE))}"
            )
        cleaned[name] = values
    return cleaned


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_float(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{key} must be a number, got {value!r}")
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be a number, got {value!r}") from exc


def _as_int(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number, got {value!r}")
    return int(value)


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ValueError(f"expected a list of strings, got {value!r}")


def profile_from_dict(name: str, data: dict[str, Any], defaults: dict[str, Any]) -> Profile:
    merged = {**defaults, **data}
    moe = bool(merged["moe"])
    return Profile(
        name=name,
        role=str(merged.get("role", name)),
        description=str(merged.get("description", "")),
        optional=bool(merged.get("optional", False)),
        repo=str(merged["repo"]),
        filename=str(merged["filename"]),
        download_url=str(merged["download_url"]),
        size_bytes=_as_int(merged["size_bytes"], "size_bytes"),
        quant=str(merged.get("quant", "")),
        architecture=str(merged.get("architecture", "")),
        moe=moe,
        block_count=_as_int(merged.get("block_count", 0), "block_count"),
        context=_as_int(merged["context"], "context"),
        n_predict=_as_int(merged.get("n_predict", -1), "n_predict"),
        n_gpu_layers=str(merged.get("n_gpu_layers", "all")),
        n_cpu_moe=(
            _as_int(merged["n_cpu_moe"], "n_cpu_moe") if merged.get("n_cpu_moe") is not None else None
        ),
        n_cpu_ffn=(
            _as_int(merged["n_cpu_ffn"], "n_cpu_ffn") if merged.get("n_cpu_ffn") is not None else None
        ),
        tune_candidates=[_as_int(item, "tune_candidates") for item in merged.get("tune_candidates", [])],
        reasoning=str(merged.get("reasoning", "auto")),
        reasoning_budget=(
            _as_int(merged["reasoning_budget"], "reasoning_budget")
            if merged.get("reasoning_budget") is not None
            else None
        ),
        reasoning_effort=(
            str(merged["reasoning_effort"]) if merged.get("reasoning_effort") else None
        ),
        preserve_thinking=_as_bool(merged.get("preserve_thinking", False)),
        reasoning_replay_turns=_as_int(merged.get("reasoning_replay_turns", 0), "reasoning_replay_turns"),
        temperature=float(merged.get("temperature", 0.6)),
        top_p=float(merged.get("top_p", 0.95)),
        top_k=_as_int(merged.get("top_k", 20), "top_k"),
        min_p=float(merged.get("min_p", 0.0)),
        repeat_penalty=float(merged.get("repeat_penalty", 1.0)),
        agent_max_tokens=_as_int(merged.get("agent_max_tokens", 8192), "agent_max_tokens"),
        agent_max_tokens_ceiling=_as_int(
            merged.get("agent_max_tokens_ceiling", merged.get("agent_max_tokens", 8192)),
            "agent_max_tokens_ceiling",
        ),
        host=str(merged.get("host", "127.0.0.1")),
        port=_as_int(merged.get("port", 8080), "port"),
        parallel=_as_int(merged.get("parallel", 1), "parallel"),
        fit=str(merged.get("fit", "off")),
        flash_attn=str(merged.get("flash_attn", "on")),
        cache_type_k=str(merged.get("cache_type_k", "q8_0")),
        cache_type_v=str(merged.get("cache_type_v", "q8_0")),
        batch_size=_as_int(merged.get("batch_size", 512), "batch_size"),
        ubatch_size=_as_int(merged.get("ubatch_size", 512), "ubatch_size"),
        jinja=bool(merged.get("jinja", True)),
        timeout_seconds=_as_int(merged.get("timeout_seconds", 3600), "timeout_seconds"),
        request_timeout_seconds=_as_int(
            merged.get("request_timeout_seconds", 3600), "request_timeout_seconds"
        ),
        total_params_b=(
            float(merged["total_params_b"]) if merged.get("total_params_b") is not None else None
        ),
        active_params_b=(
            float(merged["active_params_b"]) if merged.get("active_params_b") is not None else None
        ),
        notes=str(merged.get("notes", "")),
        expected=dict(merged.get("expected") or {}),
        raw=merged,
        plan_turns=_as_int(merged.get("plan_turns", 8), "plan_turns"),
        implement_turns=_as_int(merged.get("implement_turns", 30), "implement_turns"),
        exploration_cap=_as_int(merged.get("exploration_cap", 10), "exploration_cap"),
        exploration_bonus_turns=_as_int(
            merged.get("exploration_bonus_turns", 0), "exploration_bonus_turns"
        ),
        api_misuse_patterns=_as_str_list(merged.get("api_misuse_patterns")),
        cheat_sheet_markers=_as_str_list(merged.get("cheat_sheet_markers")),
        extra_probe_patterns=_as_str_list(merged.get("extra_probe_patterns")),
        extra_scratch_markers=_as_str_list(merged.get("extra_scratch_markers")),
        review_verify_only_pass=_as_bool(merged.get("review_verify_only_pass", True)),
        extract_verify_commands=_as_bool(merged.get("extract_verify_commands", False)),
        repo_map=_as_bool(merged.get("repo_map", True)),
        repo_map_tokens=_as_int(merged.get("repo_map_tokens", 4000), "repo_map_tokens"),
        steps=_as_bool(merged.get("steps", True)),
        max_steps=_as_int(merged.get("max_steps", 6), "max_steps"),
        step_turns=_as_int(merged.get("step_turns", 12), "step_turns"),
        step_replans=_as_int(merged.get("step_replans", 1), "step_replans"),
        step_attempts=_as_int(merged.get("step_attempts", 3), "step_attempts"),
        step_fix_rounds=_as_int(merged.get("step_fix_rounds", 3), "step_fix_rounds"),
        api_lookup=_as_bool(merged.get("api_lookup", True)),
        api_lookup_budget=_as_int(merged.get("api_lookup_budget", 1600), "api_lookup_budget"),
        memory_min_available_mb=_as_int(
            merged.get("memory_min_available_mb", 512), "memory_min_available_mb"
        ),
        memory_min_commit_mb=_as_int(merged.get("memory_min_commit_mb", 1536), "memory_min_commit_mb"),
        memory_wait_seconds=_as_int(merged.get("memory_wait_seconds", 60), "memory_wait_seconds"),
        memory_poll_seconds=_as_float(merged.get("memory_poll_seconds", 5), "memory_poll_seconds"),
        shared_compilation=_as_bool(merged.get("shared_compilation", False)),
        shutdown_dotnet_build_server=_as_bool(merged.get("shutdown_dotnet_build_server", True)),
        watchdog_minutes=_as_float(merged.get("watchdog_minutes", 30), "watchdog_minutes"),
    )


def get_profile(
    name: str,
    *,
    catalog_path: Path | None = None,
    override_path: Path | None = None,
) -> Profile:
    catalog = load_catalog(catalog_path)
    profiles = catalog.get("profiles") or {}
    if name not in profiles:
        known = ", ".join(sorted(profiles))
        raise KeyError(f"unknown profile {name!r}. Known profiles: {known}")
    defaults = dict(catalog.get("server_defaults") or {})
    data = dict(profiles[name])
    overrides = load_overrides(override_path).get(name, {})
    data.update(overrides)
    return profile_from_dict(name, data, defaults)


def list_profiles(catalog_path: Path | None = None) -> list[str]:
    catalog = load_catalog(catalog_path)
    return list((catalog.get("profiles") or {}).keys())


def write_override(profile_name: str, values: dict[str, Any], path: Path | None = None) -> Path:
    """Merge keys into runtime/overrides.json without touching other profiles."""

    unknown = sorted(set(values) - OVERRIDABLE)
    if unknown:
        raise ValueError(f"unknown override keys: {', '.join(unknown)}")
    target = path or overrides_path()
    current: dict[str, Any] = {}
    if target.is_file():
        current = _load_json(target)
    profile_values = dict(current.get(profile_name) or {})
    profile_values.update(values)
    current[profile_name] = profile_values
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    return target
