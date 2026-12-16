"""Model Scout mode ported from ai-model-scout.ps1."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from localai.ops import CommandResult, run_command
from localai.paths import REPO_ROOT, compose_value, repo_path
from localai.scout_categories import CATEGORIES, Category, category_by_id
from localai.scout_evidence import (
    GGUF_PREFIX_BYTES,
    GIB,
    MAX_CONTEXT,
    MAX_PARALLEL,
    QuantArtefact,
    architecture_kv_gb,
    estimated_weight_gb,
    littlebit_format_version,
    parse_architecture,
    select_artefact,
)

AUTHORS = ("unsloth", "bartowski", "lmstudio-community", "Qwen", "ggml-org")
FAMILIES = (
    "qwen",
    "llama",
    "gemma",
    "mixtral",
    "mistral",
    "deepseek",
    "phi",
    "yi",
    "command",
    "glm",
    "granite",
    "olmo",
    "minimax",
    "nemotron",
    "falcon",
    "hermes",
    "smol",
    "stablelm",
    "exaone",
    "internlm",
)

PULL_TIMEOUT_SEC = 7200
CREATE_TIMEOUT_SEC = 1200
BENCHMARK_TIMEOUT_SEC = 420
BENCHMARK_CONTEXT = 8192
BENCHMARK_OUTPUT_TOKENS = 128
MAX_BENCHMARK_RESPONSE_BYTES = 256 * 1024
FALLBACK_BASELINE = "qwen3.6-35b-a3b-grounded"
# Context a grounded wrapper bakes when no category ctx is given. Prepared tags
# at other sizes carry a "-NNk" suffix so warm/UI stay coherent (constraint #2).
DEFAULT_GROUNDED_CTX = 8192

QUANT_PREFERENCE = (
    "Q4_K_M",
    "UD-Q4_K_XL",
    "Q4_K_S",
    "IQ4_XS",
    "IQ4_NL",
    "Q4_0",
    "Q3_K_M",
)

# Anti-hallucination grounding shared with ai-model-scout.ps1's grounded family.
GROUND_SYSTEM = """You are a precise, grounded assistant.

Answer promptly and visibly. For simple requests, arithmetic, definitions, \
short explanations, and routine choices, give the final answer directly \
without opening a reasoning loop.

For hard tasks, do one compact internal check, then answer. Do not repeat the \
same concern, restart your plan, or write recursive "wait" / "alternatively" \
loops. After one correction pass, either answer or ask one clarifying question.

If a <think>...</think> section appears, keep it brief, close it, and continue \
after </think> with a visible final answer. Never end immediately after \
thinking.

Grounding rules: do not invent facts, numbers, names, dates, quotes, \
headlines, or events. For current or real-world specifics, use only \
web-search results provided in the conversation. If no relevant search \
results are present, say you do not have current data and ask the user to \
enable web search. If you cannot verify something, say so plainly.

Keep answers concise unless the user asks for depth."""

# Chat template for qwen-family grounded wrappers (verbatim from the PS1 scout).
QWEN_TEMPLATE = '''TEMPLATE """
{{- if or .System .Tools }}<|im_start|>system
{{ if .System }}
{{ .System }}
{{- end }}
{{- if .Tools }}

# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{{- range .Tools }}
{"type": "function", "function": {{ .Function }}}
{{- end }}
</tools>

For each function call, return a json object with function name and arguments \
within <tool_call></tool_call> XML tags:
<tool_call>
{"name": <function-name>, "arguments": <args-json-object>}
</tool_call>
{{- end -}}
<|im_end|>
{{ end }}
{{- range $i, $_ := .Messages }}
{{- $last := eq (len (slice $.Messages $i)) 1 -}}
{{- if eq .Role "user" }}<|im_start|>user
{{ .Content }}<|im_end|>
{{ else if eq .Role "assistant" }}<|im_start|>assistant
{{ if .Content }}{{ .Content }}
{{- else if .ToolCalls }}<tool_call>
{{ range .ToolCalls }}{"name": "{{ .Function.Name }}", "arguments": \
{{ .Function.Arguments }}}
{{ end }}</tool_call>
{{- end }}{{ if not $last }}<|im_end|>
{{ end }}
{{- else if eq .Role "tool" }}<|im_start|>user
<tool_response>
{{ .Content }}
</tool_response><|im_end|>
{{ end }}
{{- if and (ne .Role "assistant") $last }}<|im_start|>assistant
<think>

</think>

{{ end }}
{{- end }}"""'''

# Family-appropriate conservative sampling for grounded wrappers.
SAMPLING = {
    "qwen": (
        "PARAMETER temperature 0.7\nPARAMETER top_p 0.8\nPARAMETER top_k 20\n"
        "PARAMETER min_p 0\nPARAMETER repeat_penalty 1.05"
    ),
    "gemma": "PARAMETER temperature 0.7\nPARAMETER top_p 0.95\nPARAMETER top_k 64",
    "llama": "PARAMETER temperature 0.6\nPARAMETER top_p 0.9",
    "mistral": "PARAMETER temperature 0.6\nPARAMETER top_p 0.9",
}
DEFAULT_SAMPLING = "PARAMETER temperature 0.6\nPARAMETER top_p 0.9"

# VRAM fit constants (constraint #1: weights + KV(ctx x parallel) < VRAM).
WEIGHTS_GB_PER_B = 0.6  # ~q4 bytes-per-param heuristic, matched to fit_candidate.
VRAM_OVERHEAD_GB = 1.5  # CUDA context + activations headroom.
RAM_HEADROOM_GB = 5  # OS + Docker/WSL working set kept off the model budget.
# GB of KV cache per 1k tokens (f16), bucketed by TOTAL params - KV grows with
# layer count, which tracks total size (MoE included: bucket by total, not
# active). Conservative modern-GQA estimates; the daily-driver anchor test pins
# the 9B/12GB case so drift is caught.
KV_GB_PER_1K_BUCKETS: tuple[tuple[float, float], ...] = (
    (4, 0.11),
    (14, 0.16),
    (32, 0.20),
)
KV_GB_PER_1K_DEFAULT = 0.26
# OLLAMA_KV_CACHE_TYPE -> multiplier vs f16. This box runs q8_0 + flash
# attention (see SETUP-NOTES), halving real KV; default to f16 (conservative)
# when the env var is unset.
KV_DTYPE_FACTORS: dict[str, float] = {
    "f32": 2.0,
    "f16": 1.0,
    "bf16": 1.0,
    "q8_0": 0.5,
    "q4_0": 0.25,
    "q4_1": 0.25,
}


@dataclass(frozen=True)
class Budget:
    ram_gb: float
    vram_gb: float
    disk_free_gb: float


@dataclass(frozen=True)
class Candidate:
    id: str
    author: str
    name: str
    total: float | None
    active: float | None
    is_moe: bool
    kind: str
    reasoning: bool
    family: str
    parse_warning: str | None
    downloads: int = 0
    age_days: int | None = None
    modified: str = ""
    verdict: str = ""
    size_gb: float | None = None
    fit_why: str = ""
    score: float = 0
    fit_stage: str = "provisional"
    weight_source: str = "parameter-estimate"
    kv_source: str = "parameter-estimate"
    quant: str | None = None
    weight_gb: float | None = None
    kv_gb: float | None = None
    metadata_status: str = "not-checked"


def collect_model_scout_report(
    *,
    mode: str = "Scout",
    top_n: int = 8,
    quiet: bool = False,
    now: datetime | None = None,
    probe_timeout_sec: int = 30,
    no_pull: bool = False,
    echo: Callable[[str], None] | None = None,
    category: str | None = None,
    vram_gb: float | None = None,
) -> tuple[int, list[str]]:
    """Run Scout or Prepare. Promote remains deliberately gated (manual only).

    ``echo`` streams each line as it is produced - Prepare runs for many
    minutes in a console window, so waiting for the final list is not an
    option there. ``quiet`` is accepted for legacy parity; the Python port
    never sends toast notifications.
    """
    del quiet
    normalized_mode = normalize_mode(mode)
    if normalized_mode not in {"Scout", "Prepare", "Promote"}:
        return 2, [f"[!] Unknown model scout mode: {mode}"]
    if normalized_mode == "Promote":
        return 2, [
            f"localai model-scout --mode {normalized_mode} is not ported to Python yet."
        ]

    stamp = now or datetime.now()
    notes: list[str] = []
    lines: list[str] = []

    def say(line: str) -> None:
        lines.append(line)
        if echo is not None:
            echo(line)

    say("")
    say(
        f"==== model scout ====  mode: {normalized_mode}   "
        f"{stamp.strftime('%Y-%m-%d %H:%M')}"
    )
    budget = get_budget(timeout_sec=probe_timeout_sec, vram_override=vram_gb)
    say(
        "budget: "
        f"{format_num(budget.vram_gb)}GB VRAM | "
        f"{format_num(budget.ram_gb)}GB RAM | "
        f"{format_num(budget.disk_free_gb)}GB free disk"
    )
    state = load_state()

    say("[*] Discovering recent GGUF releases from: " + ", ".join(AUTHORS))
    candidates = discover_candidates(budget=budget, notes=notes, now=stamp)
    for message in notes:
        say(f"    {message}")

    from localai.scout_finalists import collect_final_scout_groups

    slots = read_num_parallel()
    if slots > MAX_PARALLEL:
        say("[!] Invalid parallel slot count. Skipping final recommendations.")
        return 2, lines
    say("[*] Checking a bounded shortlist; fits are estimates, not runtime evidence.")
    groups = collect_final_scout_groups(budget, candidates, parallel=slots)
    for category_def in CATEGORIES:
        result = groups[category_def.id]
        say("")
        say(f"[{category_def.label}]")
        if result.top is None:
            say(f"  (none) {result.why}")
        else:
            _say_pick(say, "TOP ", result.top)
            for runner in result.runners_up:
                _say_pick(say, "    ", runner)
            say(f"  why: {result.why}")
        if result.dropped:
            shown = result.dropped[:top_n]
            joined = " | ".join(f"{name} ({reason})" for name, reason in shown)
            extra = len(result.dropped) - len(shown)
            suffix = f" (+{extra} more)" if extra > 0 else ""
            say(f"  Excluded {len(result.dropped)} model(s). {joined}{suffix}")
    write_scout_groups(groups, now=stamp, budget=budget, parallel=slots)

    exit_code = 0
    prepare_log: list[str] = []
    pick: Candidate | None = None
    if normalized_mode == "Prepare":
        target = category or "chat"
        chosen = groups.get(target)
        pick = chosen.top if chosen else None
        say("")
        if chosen is None:
            say(f"[!] Unknown category '{target}'. Choose one of: {_category_ids()}.")
            exit_code = 2
        elif pick is None:
            say(f"[i] No recommended model for category '{target}' this run.")
        else:
            target_category = category_by_id(target)
            target_ctx = (
                target_category.target_ctx
                if target_category
                else DEFAULT_GROUNDED_CTX
            )
            say(
                f"[+] Preparing '{target}' top pick: {pick.name} "
                f"(num_ctx={target_ctx})"
            )
            exit_code = prepare_pick(
                pick,
                budget=budget,
                state=state,
                say=say,
                log=prepare_log,
                no_pull=no_pull,
                stream=echo is not None,
                now=stamp,
                probe_timeout_sec=probe_timeout_sec,
                num_ctx=target_ctx,
            )

    write_model_scout_log(
        mode=normalized_mode,
        now=stamp,
        groups=groups,
        pick=pick,
        notes=notes,
        prepare_lines=prepare_log,
    )
    save_state(state)
    say("")
    say("[done] log: logs\\model-scout-log.md")
    return exit_code, lines


def _category_ids() -> str:
    return ", ".join(category.id for category in CATEGORIES)


def _say_pick(say: Callable[[str], None], prefix: str, pick: Candidate) -> None:
    tag = " [thinking]" if pick.reasoning else ""
    curated = " (curated)" if pick.author == "curated" else ""
    size = "?" if pick.size_gb is None else format_num(pick.size_gb)
    say(
        f"  {prefix} {pick.name:<40} {pick.verdict:<6} "
        f"~{size}GB  score {format_num(pick.score)}{curated}{tag}"
    )


def prepare_pick(
    pick: Candidate,
    *,
    budget: Budget,
    state: dict[str, list[str]],
    say: Callable[[str], None],
    log: list[str],
    no_pull: bool,
    stream: bool,
    now: datetime,
    probe_timeout_sec: int,
    num_ctx: int = DEFAULT_GROUNDED_CTX,
) -> int:
    """Prepare the pick and sample it when the local runtime has no loaded models."""
    try:
        _validate_hf_repo(pick.id)
    except ValueError:
        say("[!] Invalid download repository identity. Skipping pull.")
        return 2
    slots = read_num_parallel()
    if (
        type(num_ctx) is not int
        or not 1 <= num_ctx <= MAX_CONTEXT
        or slots > MAX_PARALLEL
    ):
        say("[!] Invalid requested context or parallel slots. Skipping pull.")
        return 2
    if pick.size_gb and budget.disk_free_gb < pick.size_gb + 12:
        say(
            f"[!] Low disk (need ~{format_num(pick.size_gb + 12)}GB, have "
            f"{format_num(budget.disk_free_gb)}GB). Skipping pull."
        )
        log.append(f"- SKIPPED pull (low disk): {pick.id}")
        return 0

    repo = pick.id
    artefact = select_quant_artefact(repo)
    quant = artefact.quant if artefact else "Q4_K_M"
    say(f"[+] Quant chosen for {format_num(budget.vram_gb)}GB VRAM: {quant}")
    weights: float | None
    if artefact and artefact.size_bytes is not None:
        weights = artefact.size_bytes / GIB
        say(
            f"    selected artefact: {format_num(weights)}GB (repository byte metadata)"
        )
    else:
        weights = estimated_weight_gb(pick.total, quant)
        if weights is None:
            say("[!] Weight size unavailable. Skipping pull.")
            log.append(f"- SKIPPED pull (unknown weight size): {pick.id}")
            return 0
        say(
            f"    estimated weights: ~{format_num(weights)}GB "
            "(parameter estimate with quant floor)"
        )
    arch = parse_architecture(fetch_hf_config(repo))
    # An environment variable in this process does not establish the cache
    # dtype used by the running Ollama server. Keep the f16 reservation here.
    kv = (
        architecture_kv_gb(arch, ctx=num_ctx, parallel=slots)
        if arch is not None
        else estimate_kv_gb(
            pick.total or 70, ctx=num_ctx, parallel=slots, kv_factor=1.0
        )
    )
    provenance = "config architecture" if arch else "parameter estimate"
    ctx_label = f"{num_ctx // 1024}k"
    say(
        f"    estimated KV@{ctx_label}: {format_num(kv)}GB "
        f"({provenance}, f16, {slots} parallel); not a runtime measurement"
    )
    if arch and arch.native_context and num_ctx > arch.native_context:
        say(
            f"    note: requested context is above native {arch.native_context}; "
            "allocation is unverified."
        )
    resident = weights + kv
    if resident > budget.ram_gb - RAM_HEADROOM_GB:
        say(
            f"[!] ~{format_num(resident)}GB resident (weights + KV) exceeds "
            "usable memory. Skipping pull."
        )
        log.append(f"- SKIPPED pull (resident memory): {pick.id}")
        return 0
    need_gb = max(weights, pick.size_gb or 0) + 12
    if budget.disk_free_gb < need_gb:
        say(
            f"[!] Low disk (need ~{format_num(need_gb)}GB, "
            f"have {format_num(budget.disk_free_gb)}GB). Skipping pull."
        )
        log.append(f"- SKIPPED pull (low disk): {pick.id}")
        return 0
    if no_pull:
        say("    (--no-pull: skipping the actual download)")
        return 0

    version = fetch_littlebit_version(repo, artefact.header_path) if artefact else None
    if version is not None:
        reason = f"LittleBit GGUF v{version} requires a LittleBit-capable loader"
        say(f"[!] {reason}. Skipping Ollama pull.")
        log.append(f"- PREPARE FAILED: {pick.id} - {reason}")
        return 1
    say("    Ollama compatibility is unverified until the model runs.")
    say(f"[+] Pulling hf.co/{repo}:{quant}  (this is the big step)...")
    pulled = pull_with_retry(repo, quant, stream=stream, say=say)
    if pulled.code != 0:
        reason = _failure_reason(pulled)
        say(f"[!] prepare failed: {reason}")
        log.append(f"- PREPARE FAILED: {pick.id} - {reason}")
        return 1

    gname = grounded_model_name(pick, num_ctx)
    say(f"    building {gname} (FROM hf.co/{repo}:{quant}, num_ctx={num_ctx})")
    modelfile_path = repo_path(f"scout-{grounded_slug(pick)}.Modelfile")
    modelfile_path.write_text(
        grounded_modelfile(repo, quant, pick, now=now, num_ctx=num_ctx),
        encoding="ascii",
    )
    created = run_ollama(
        ["create", gname, "-f", str(modelfile_path)],
        timeout_sec=CREATE_TIMEOUT_SEC,
        stream=stream,
    )
    if created.code != 0:
        reason = _failure_reason(created)
        say(f"[!] grounded wrapper failed: {reason}")
        log.append(f"- PREPARE FAILED: {pick.id} - {reason}")
        return 1

    prepared_line = f"- PREPARED: {gname}  FROM hf.co/{repo}:{quant}"
    deferred = _benchmark_deferral(timeout_sec=probe_timeout_sec)
    if deferred:
        if pick.id not in state["prepared"]:
            state["prepared"].append(pick.id)
        log.extend([prepared_line, f"  - benchmark deferred: {deferred}"])
        say(f"[OK] Prepared {gname}. Benchmark deferred: {deferred}.")
        return 0

    say(f"[+] Sampling {gname} at a requested {BENCHMARK_CONTEXT}-token context.")
    new_bench = measure_speed(gname, probe_timeout_sec=probe_timeout_sec)
    # Free the new model from RAM BEFORE loading the baseline. Two big models
    # loaded at once exhausted RAM and took down Docker/WSL2 on this 32GB box
    # (2026-06-13, 21GB Q4 build).
    stop_model(gname, timeout_sec=probe_timeout_sec)
    if new_bench.error or new_bench.tps <= 0:
        reason = new_bench.error or "no reportable decode rate"
        say(f"[!] benchmark failed for {gname}: {reason}")
        log.append(f"- PREPARE FAILED: {gname} benchmark failed: {reason}")
        return 1
    say(
        f"    {gname} generated {new_bench.tokens} tokens at "
        f"{format_num(new_bench.tps)} decode tok/s."
    )
    say(f"    {new_bench.context_report()}")

    baseline = baseline_model()
    base_bench: BenchResult | None = None
    baseline_available = model_present(baseline, timeout_sec=probe_timeout_sec)
    baseline_deferred = ""
    if baseline_available:
        baseline_deferred = _benchmark_deferral(timeout_sec=probe_timeout_sec)
    if baseline_deferred:
        say(f"[i] Baseline benchmark deferred: {baseline_deferred}.")
    elif baseline_available:
        say(f"[+] Sampling the default ({baseline}) at the same context request.")
        base_bench = measure_speed(baseline, probe_timeout_sec=probe_timeout_sec)
        stop_model(baseline, timeout_sec=probe_timeout_sec)
        if base_bench.error or base_bench.tps <= 0:
            say(f"[i] Baseline decode sample unavailable for {baseline}.")
        else:
            say(
                f"    {baseline} generated {base_bench.tokens} tokens at "
                f"{format_num(base_bench.tps)} decode tok/s."
            )
            say(f"    {base_bench.context_report()}")

    verdict = "prepared"
    if base_bench and not base_bench.error and base_bench.tps > 0:
        verdict = (
            f"{gname} sampled {format_num(new_bench.tps)} decode tok/s and "
            f"{baseline} sampled {format_num(base_bench.tps)} decode tok/s"
        )
    if pick.id not in state["prepared"]:
        state["prepared"].append(pick.id)
    log.append(prepared_line)
    log.append(
        f"  - sampled {new_bench.tokens} generated tokens at "
        f"{format_num(new_bench.tps)} decode tok/s with a requested "
        f"{BENCHMARK_CONTEXT}-token context"
    )
    log.append(f"  - {gname}. {new_bench.context_report()}")
    if baseline_deferred:
        log.append(f"  - baseline benchmark deferred: {baseline_deferred}")
    if base_bench and not base_bench.error and base_bench.tps > 0:
        log.append(f"  - {baseline}. {base_bench.context_report()}")
    if new_bench.proc:
        log.append(f"  - processor after the sample was {new_bench.proc}")
    log.append(f"  - verdict: {verdict}")
    log.append(
        f"  - try it: pick '{gname}' in the Open WebUI model dropdown "
        f"({baseline} stays default)"
    )
    say("")
    say(
        f"[OK] Prepared {gname}. Select it in Open WebUI to try it."
    )
    say(
        "     Make it default when happy:  "
        f"pwsh -File ai-model-scout.ps1 -Mode Promote -Only {repo}"
    )
    return 0


def _failure_reason(result: CommandResult) -> str:
    return result.text.strip() or f"exit {result.code}"


PULL_ATTEMPTS = 4


def pull_with_retry(
    repo: str,
    quant: str,
    *,
    stream: bool,
    say: Callable[[str], None],
    attempts: int = PULL_ATTEMPTS,
) -> CommandResult:
    """Pull a model, retrying transient failures.

    ``ollama pull`` is idempotent and resumes from already-downloaded blobs, so
    a failed attempt is safe to retry - the bytes stay on disk. The common
    failure on a multi-GB HF model is 'context deadline exceeded' while
    finalising the manifest after the blob is fully cached; a retry then only
    has to redo the cheap manifest step. Without this, one HF hiccup aborts an
    hour-long Prepare (the 'context window ends before it can continue' report).
    """
    args = ["pull", f"hf.co/{repo}:{quant}"]
    result = run_ollama(args, timeout_sec=PULL_TIMEOUT_SEC, stream=stream)
    attempt = 1
    while result.code != 0 and attempt < attempts:
        say(
            f"    pull attempt {attempt} failed ({_failure_reason(result)}); "
            "retrying - the blob is already cached..."
        )
        attempt += 1
        result = run_ollama(args, timeout_sec=PULL_TIMEOUT_SEC, stream=stream)
    return result


def ollama_exe() -> str:
    """The user-install Ollama CLI, falling back to PATH lookup."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = Path(local) / "Programs" / "Ollama" / "ollama.exe"
        if candidate.exists():
            return str(candidate)
    return "ollama"


def run_ollama(
    args: list[str],
    *,
    timeout_sec: float,
    stream: bool = False,
) -> CommandResult:
    """Run the Ollama CLI. ``stream=True`` inherits the console so pull/create
    progress bars stay visible; output is not captured in that case."""
    argv = [ollama_exe(), *args]
    if not stream:
        return run_command(argv, cwd=REPO_ROOT, timeout_sec=timeout_sec)
    try:
        completed = subprocess.run(
            argv, cwd=REPO_ROOT, timeout=timeout_sec, check=False
        )
    except subprocess.TimeoutExpired:
        return CommandResult(
            tuple(argv), 124, "", f"Timed out after {timeout_sec:g}s\n"
        )
    except OSError as exc:
        return CommandResult(tuple(argv), 1, "", f"Launch failed: {exc}\n")
    return CommandResult(tuple(argv), completed.returncode, "", "")


def grounded_slug(candidate: Candidate) -> str:
    slug = re.sub(r"[^a-z0-9.]+", "-", candidate.name.lower()).strip("-")
    return slug[:40].strip("-") if len(slug) > 40 else slug


def grounded_model_name(
    candidate: Candidate, num_ctx: int = DEFAULT_GROUNDED_CTX
) -> str:
    """Grounded tag for a pick; non-default ctx is encoded as a ``-NNk`` suffix.

    Warm and Open WebUI derive num_ctx from that suffix (warm.resolve_num_ctx),
    so a model prepared at 32k must carry ``-32k`` or the first chat reloads it
    for a context-size mismatch (constraint #2).
    """
    base = f"{grounded_slug(candidate)}-grounded"
    if num_ctx and num_ctx != DEFAULT_GROUNDED_CTX:
        return f"{base}-{num_ctx // 1024}k"
    return base


def grounded_modelfile(
    repo: str,
    quant: str,
    candidate: Candidate,
    *,
    now: datetime,
    num_ctx: int = DEFAULT_GROUNDED_CTX,
) -> str:
    """Modelfile for a grounded wrapper around a freshly pulled HF GGUF."""
    template = QWEN_TEMPLATE if candidate.family == "qwen" else ""
    sampling = SAMPLING.get(candidate.family, DEFAULT_SAMPLING)
    return (
        f"FROM hf.co/{repo}:{quant}\n\n"
        f"# Auto-generated by localai model-scout on {now:%Y-%m-%d}. "
        "Grounded wrapper.\n"
        f"{template}\n"
        f"PARAMETER num_ctx {num_ctx}\n"
        f"{sampling}\n\n"
        f'SYSTEM """{GROUND_SYSTEM}"""\n'
    )


def best_quant(repo: str) -> str | None:
    """Pick a ~Q4 quant tag from the repo's GGUF files (None on API failure)."""
    artefact = select_quant_artefact(repo)
    return artefact.quant if artefact else None


def select_quant_artefact(repo: str) -> QuantArtefact | None:
    try:
        return select_artefact(fetch_hf_tree(repo), QUANT_PREFERENCE)
    except (OSError, ValueError):
        return None


def fetch_hf_config(repo: str) -> object | None:
    try:
        _validate_hf_repo(repo)
        return _read_hf_json(f"https://huggingface.co/{repo}/resolve/main/config.json")
    except (OSError, ValueError):
        return None


def fetch_littlebit_version(repo: str, path: str | None) -> int | None:
    if path is None or any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    try:
        _validate_hf_repo(repo)
        request = Request(
            f"https://huggingface.co/{repo}/resolve/main/{quote(path, safe='/')}",
            headers={
                "User-Agent": "localai-model-scout",
                "Range": f"bytes=0-{GGUF_PREFIX_BYTES - 1}",
                "Accept-Encoding": "identity",
            },
        )
        with urlopen(request, timeout=5) as response:
            if response.status != 206:
                return None
            match = re.fullmatch(
                r"bytes 0-(\d{1,6})/(\d{1,16})",
                response.headers.get("Content-Range", ""),
            )
            if match is None:
                return None
            end, total = map(int, match.groups())
            if end >= min(total, GGUF_PREFIX_BYTES):
                return None
            prefix = response.read(end + 1)
            if len(prefix) != end + 1:
                return None
        return littlebit_format_version(prefix)
    except (OSError, ValueError, HTTPException):
        return None


def _validate_hf_repo(repo: str) -> None:
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", repo
    ):
        raise ValueError("invalid Hugging Face repository identity")


def _read_hf_json(url: str, *, complete_tree: bool = False) -> object:
    request = Request(url, headers={"User-Agent": "localai-model-scout"})
    with urlopen(request, timeout=15) as response:
        # Following pagination would make selected-model preparation unbounded.
        # A partial tree cannot establish all shards or alternate same-quant files.
        if complete_tree and getattr(response, "headers", {}).get("Link"):
            raise ValueError("incomplete Hugging Face tree")
        raw = response.read(4 * 1024**2 + 1)
    if len(raw) > 4 * 1024**2:
        raise ValueError("Hugging Face metadata response too large")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("ambiguous Hugging Face metadata")
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique_object)
    except RecursionError as error:
        raise ValueError("Hugging Face metadata nesting too deep") from error


def fetch_hf_tree(repo: str) -> list[object]:
    _validate_hf_repo(repo)
    payload = _read_hf_json(
        f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true&limit=1000",
        complete_tree=True,
    )
    if not isinstance(payload, list):
        raise ValueError("invalid Hugging Face tree")
    return payload


def baseline_model() -> str:
    """The current Open WebUI daily driver, read from docker-compose.yml."""
    try:
        text = repo_path("docker-compose.yml").read_text(encoding="utf-8")
    except OSError:
        return FALLBACK_BASELINE
    match = re.search(r"DEFAULT_MODELS=(\S+)", text)
    if match is None:
        return FALLBACK_BASELINE
    return compose_value(match.group(1)) or FALLBACK_BASELINE


@dataclass(frozen=True)
class BenchResult:
    tps: float
    tokens: int
    proc: str
    error: str | None = None
    loaded_context: int | None = None
    prompt_tokens: int | None = None

    def context_report(self) -> str:
        context = (
            f"{self.loaded_context} tokens" if self.loaded_context is not None
            else "unavailable"
        )
        prompt = (
            f"The reply reported {self.prompt_tokens} prompt tokens."
            if self.prompt_tokens is not None else "Prompt token count unavailable."
        )
        return f"Ollama's loaded context after the sample was {context}. {prompt}"


def _same_model_name(reported: object, requested: str) -> bool:
    return (
        isinstance(reported, str)
        and reported.removesuffix(":latest") == requested.removesuffix(":latest")
    )


def _loaded_models(*, timeout_sec: float) -> list[object] | None:
    request = Request("http://localhost:11434/api/ps")
    try:
        with urlopen(request, timeout=min(timeout_sec, 5)) as response:
            raw = response.read(MAX_BENCHMARK_RESPONSE_BYTES + 1)
        if len(raw) > MAX_BENCHMARK_RESPONSE_BYTES:
            return None
        payload = json.loads(raw)
    except (OSError, ValueError, HTTPException, RecursionError):
        return None
    rows = payload.get("models") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else None


def _benchmark_deferral(*, timeout_sec: float) -> str:
    # Generation uses the local HTTP API. Do not combine its samples with
    # CLI list/stop commands when OLLAMA_HOST may point at another server.
    host = os.environ.get("OLLAMA_HOST", "")
    if host not in {"", "localhost:11434", "http://localhost:11434"}:
        return "OLLAMA_HOST differs from the local benchmark address"
    rows = _loaded_models(timeout_sec=timeout_sec)
    if rows is None:
        return "could not verify whether Ollama has loaded models"
    if rows:
        return "Ollama already has a model loaded"
    return ""


def _observe_loaded_context(model: str, *, timeout_sec: float) -> int | None:
    rows = _loaded_models(timeout_sec=timeout_sec) or []
    matched = [
        row for row in rows
        if isinstance(row, dict) and _same_model_name(row.get("name"), model)
    ]
    if len(matched) != 1:
        return None
    row = matched[0]
    reported_model = row.get("model")
    if reported_model is not None and not _same_model_name(reported_model, model):
        return None
    context = row.get("context_length")
    return context if type(context) is int and 0 < context <= MAX_CONTEXT else None


def measure_speed(
    model: str,
    *,
    benchmark_timeout_sec: float = BENCHMARK_TIMEOUT_SEC,
    probe_timeout_sec: float = 30,
) -> BenchResult:
    """Sample decode throughput, then observe the loaded model."""
    body = json.dumps(
        {
            "model": model,
            "prompt": (
                "Explain how a four-stroke engine works, in two short paragraphs."
            ),
            "stream": False,
            "options": {
                "num_ctx": BENCHMARK_CONTEXT,
                "num_predict": BENCHMARK_OUTPUT_TOKENS,
            },
        }
    ).encode("utf-8")
    request = Request(
        "http://localhost:11434/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=benchmark_timeout_sec) as response:
            raw = response.read(MAX_BENCHMARK_RESPONSE_BYTES + 1)
        if len(raw) > MAX_BENCHMARK_RESPONSE_BYTES:
            return BenchResult(0, 0, "", "Ollama benchmark response exceeded the limit")
        payload = json.loads(raw)
    except (OSError, ValueError, HTTPException, RecursionError) as exc:
        return BenchResult(0, 0, "", f"Ollama benchmark failed ({type(exc).__name__})")
    if (
        not isinstance(payload, dict) or payload.get("done") is not True
        or payload.get("error") is not None
    ):
        return BenchResult(0, 0, "", "Ollama did not return a completed sample")
    if not _same_model_name(payload.get("model"), model):
        return BenchResult(0, 0, "", "Ollama did not identify the benchmarked model")
    eval_count = payload.get("eval_count")
    eval_duration = payload.get("eval_duration")
    if (
        type(eval_count) is not int or not 0 < eval_count <= BENCHMARK_OUTPUT_TOKENS
        or type(eval_duration) is not int or not 0 < eval_duration < 2**63
    ):
        return BenchResult(0, 0, "", "Ollama returned invalid generation counters")
    tps = round(eval_count / (eval_duration / 1e9), 1)
    prompt_count = payload.get("prompt_eval_count")
    prompt_tokens = (
        prompt_count if type(prompt_count) is int and 0 <= prompt_count <= MAX_CONTEXT
        else None
    )
    loaded_context = _observe_loaded_context(model, timeout_sec=probe_timeout_sec)
    proc = ""
    listed = run_ollama(["ps"], timeout_sec=probe_timeout_sec)
    rows = listed.stdout.splitlines() if listed.code == 0 else ()
    for line in rows:
        columns = line.split(maxsplit=1)
        if len(columns) == 2 and _same_model_name(columns[0], model):
            match = re.search(
                r"(\d+%\s*/\s*\d+%\s*CPU/GPU|100%\s*GPU|100%\s*CPU)",
                columns[1],
            )
            if match:
                proc = match.group(0)
    return BenchResult(
        tps, eval_count, proc,
        loaded_context=loaded_context, prompt_tokens=prompt_tokens,
    )


def stop_model(model: str, *, timeout_sec: float = 30) -> None:
    """Unload a model from RAM/VRAM; best-effort."""
    if model:
        run_ollama(["stop", model], timeout_sec=timeout_sec)


def model_present(model: str, *, timeout_sec: float = 30) -> bool:
    if not model:
        return False
    listed = run_ollama(["list"], timeout_sec=timeout_sec)
    return listed.code == 0 and any(
        _same_model_name(line.split()[0], model)
        for line in listed.stdout.splitlines()[1:] if line.strip()
    )


def normalize_mode(mode: str) -> str:
    return mode[:1].upper() + mode[1:].lower() if mode else mode


def get_budget(*, timeout_sec: int, vram_override: float | None = None) -> Budget:
    ram = get_ram_gb(timeout_sec=timeout_sec)
    if vram_override is not None:
        # The installer passes the vetted tier budget; trust it, don't probe.
        vram = vram_override
    else:
        probed = get_vram_gb(timeout_sec=timeout_sec)
        vram = 0.0 if probed is None else probed
    disk = round(
        shutil.disk_usage(str(REPO_ROOT.anchor or REPO_ROOT)).free / 1024**3,
        1,
    )
    return Budget(ram_gb=ram, vram_gb=vram, disk_free_gb=disk)


def get_ram_gb(*, timeout_sec: int) -> float:
    del timeout_sec
    total_bytes = get_total_physical_memory_bytes()
    if total_bytes is None:
        return 0
    return round(total_bytes / 1024**3, 1)


def get_total_physical_memory_bytes() -> int | None:
    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except (AttributeError, OSError):
        return None
    if not ok:
        return None
    return int(status.ullTotalPhys)


def get_vram_gb(*, timeout_sec: int) -> float | None:
    """Total VRAM in GB from nvidia-smi, or ``None`` when it can't be read.

    Returns ``None`` (not a phantom 12) when nvidia-smi is absent or its output
    is unparseable, so a non-NVIDIA / CPU box is treated as having no GPU budget
    rather than falsely recommending models it cannot run (audit finding 4).
    """
    result = run_command(
        [
            "nvidia-smi",
            "--query-gpu=memory.total",
            "--format=csv,noheader,nounits",
        ],
        cwd=REPO_ROOT,
        timeout_sec=timeout_sec,
    )
    if result.code != 0 or not result.text.strip():
        return None
    first = result.text.splitlines()[0].strip()
    try:
        return round(float(first) / 1024, 1)
    except ValueError:
        return None


def discover_candidates(
    *,
    budget: Budget,
    notes: list[str],
    now: datetime,
) -> list[Candidate]:
    rows: list[Candidate] = []
    for author in AUTHORS:
        try:
            models = fetch_hf_models(author)
        except OSError as exc:
            notes.append(f"HF query failed for {author} : {exc}")
            continue
        for row in models:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            parsed = parse_model(str(row["id"]))
            age = age_days(str(row.get("lastModified") or ""), now)
            downloads = int(row.get("downloads") or 0)
            with_score = score_candidate(
                apply_fit(
                    parsed,
                    budget,
                    downloads=downloads,
                    age=age,
                    modified=str(row.get("lastModified") or ""),
                )
            )
            rows.append(with_score)

    by_key: dict[str, Candidate] = {}
    for candidate in rows:
        key = candidate.id
        if key not in by_key or candidate.score > by_key[key].score:
            by_key[key] = candidate
    return sorted(by_key.values(), key=lambda item: (-item.score, item.id))


def fetch_hf_models(author: str) -> list[object]:
    query = urlencode(
        {
            "author": author,
            "filter": "gguf",
            "sort": "lastModified",
            "direction": "-1",
            "limit": "25",
        }
    )
    request = Request(
        f"https://huggingface.co/api/models?{query}",
        headers={"User-Agent": "localai-model-scout"},
    )
    with urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, list) else []


def parse_model(model_id: str) -> Candidate:
    author, _, repo = model_id.partition("/")
    name = re.sub(r"(?i)-?GGUF$", "", repo)
    clean = re.sub(r"^[A-Za-z0-9.]+_", "", name)
    lower = name.lower()

    total: float | None = None
    active: float | None = None
    is_moe = False
    active_match = re.search(r"(?i)A(\d+(?:\.\d+)?)B", name)
    if active_match:
        active = float(active_match.group(1))
        is_moe = True
    moe_match = re.search(r"(?i)(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)B", name)
    if moe_match:
        is_moe = True
        total = float(moe_match.group(1)) * float(moe_match.group(2))
    if total is None:
        for match in re.finditer(r"(?i)(?<![A-Za-z])A?(\d+(?:\.\d+)?)B", name):
            value = float(match.group(1))
            if not re.match(r"(?i)^A", match.group(0)):
                total = value if total is None else max(total, value)
    if re.search(r"moe|-a\d", lower):
        is_moe = True

    kind = model_kind(lower)
    reasoning = bool(re.search(r"thinking|reasoning|-r1|deepseek-r|-cot", lower))
    parse_warning = (
        None if total is not None else f"WARN: unrecognized model name pattern: {name}"
    )
    family = next((family for family in FAMILIES if family in lower), "other")
    return Candidate(
        id=model_id,
        author=author,
        name=clean,
        total=total,
        active=active,
        is_moe=is_moe,
        kind=kind,
        reasoning=reasoning,
        family=family,
        parse_warning=parse_warning,
    )


def model_kind(lower_name: str) -> str:
    checks = (
        ("coder", r"coder|code"),
        ("vision", r"vl|vision|image-text|multimodal|omni"),
        ("embed", r"embed|gte|bge|e5"),
        ("rerank", r"rerank"),
        ("guard", r"guard|safety|moderation"),
        ("diffusion", r"diffusion|image-gen|text-to-image"),
        ("audio", r"audio|voice|tts|asr|speech"),
        ("math", r"math|prover"),
        ("edge", r"mobile|edge|nano|tiny|-e\db"),
    )
    return next(
        (kind for kind, pattern in checks if re.search(pattern, lower_name)),
        "general",
    )


def apply_fit(
    candidate: Candidate,
    budget: Budget,
    *,
    downloads: int,
    age: int | None,
    modified: str,
) -> Candidate:
    verdict, size, why = fit_candidate(candidate, budget)
    return Candidate(
        **{
            **candidate.__dict__,
            "downloads": downloads,
            "age_days": age,
            "modified": modified,
            "verdict": verdict,
            "size_gb": size,
            "fit_why": why,
        }
    )


def kv_gb_per_1k(total_b: float) -> float:
    """GB of f16 KV cache per 1k context tokens for a model of ``total_b`` B."""
    for ceiling, value in KV_GB_PER_1K_BUCKETS:
        if total_b <= ceiling:
            return value
    return KV_GB_PER_1K_DEFAULT


def estimate_kv_gb(
    total_b: float,
    *,
    ctx: int,
    parallel: int,
    kv_factor: float,
) -> float:
    """KV-cache reservation in GB for ``ctx`` tokens across ``parallel`` slots."""
    return round(kv_gb_per_1k(total_b) * (ctx / 1024) * parallel * kv_factor, 2)


def read_num_parallel() -> int:
    """Ollama parallel-request slots (OLLAMA_NUM_PARALLEL); default 1 on this box."""
    try:
        value = int(os.environ.get("OLLAMA_NUM_PARALLEL", ""))
    except ValueError:
        return 1
    return value if value >= 1 else 1


def read_kv_factor() -> float:
    """KV-cache size multiplier vs f16 from OLLAMA_KV_CACHE_TYPE (default f16)."""
    raw = os.environ.get("OLLAMA_KV_CACHE_TYPE", "").strip().lower()
    return KV_DTYPE_FACTORS.get(raw, 1.0)


@dataclass(frozen=True)
class FitEstimate:
    """Category-aware VRAM verdict: weights + KV(ctx) against the budget."""

    verdict: str
    weights_gb: float
    kv_gb: float
    why: str


def category_fit(
    candidate: Candidate,
    budget: Budget,
    *,
    ctx: int,
    parallel: int,
    kv_factor: float,
) -> FitEstimate:
    """Fit a candidate at a category's target context, counting KV cache.

    Unlike :func:`fit_candidate` (weights-only, flat 8k), this folds the
    KV-cache reservation for ``ctx`` x ``parallel`` slots into the demand so a
    model that fits at 8k but spills at 32k is reported honestly.
    """
    ctx_label = f"{ctx // 1024}k"
    if candidate.total is None:
        return FitEstimate(
            "Unknown", 0.0, 0.0, candidate.parse_warning or "WARN: size not in name"
        )
    weights = round(candidate.total * WEIGHTS_GB_PER_B, 1)
    kv = estimate_kv_gb(
        candidate.total, ctx=ctx, parallel=parallel, kv_factor=kv_factor
    )
    vram_usable = budget.vram_gb - VRAM_OVERHEAD_GB
    ram_ceil = budget.ram_gb - RAM_HEADROOM_GB
    demand = round(weights + kv, 2)

    # All expert weights are resident, including inactive MoE experts. Active
    # parameter count belongs in performance ranking, never this fit verdict.
    if weights > ram_ceil:
        return FitEstimate(
            "TooBig", weights, kv, f"~{format_num(weights)}GB weights > RAM budget"
        )

    if demand <= vram_usable:
        return FitEstimate(
            "Good",
            weights,
            kv,
            f"~{format_num(weights)}GB + {format_num(kv)}GB KV@{ctx_label} "
            f"fits {format_num(budget.vram_gb)}GB VRAM",
        )
    if demand <= ram_ceil:
        return FitEstimate(
            "Tight",
            weights,
            kv,
            f"~{format_num(demand)}GB (weights+KV@{ctx_label}) spills to CPU; "
            "performance is unmeasured",
        )
    return FitEstimate(
        "Poor",
        weights,
        kv,
        f"~{format_num(demand)}GB (weights+KV@{ctx_label}) = heavy CPU offload",
    )


def candidate_eligible_for(candidate: Candidate, category: Category) -> bool:
    """True if this candidate's kind is one the category accepts."""
    return candidate.kind in category.kinds


_FIT_SCORE = {"Good": 100.0, "OK": 60.0, "Tight": 25.0, "Poor": 5.0}


def _effective_params(candidate: Candidate) -> float:
    """Params that drive speed: active for MoE, total for dense."""
    if candidate.is_moe and candidate.active:
        return candidate.active
    return candidate.total or 999


def _speed_score(params: float) -> float:
    if params <= 3:
        return 100.0
    if params <= 8:
        return 80.0
    if params <= 14:
        return 55.0
    if params <= 32:
        return 35.0
    return 15.0


def _freshness_score(age_days: int | None) -> float:
    if age_days is None:
        return 0.0
    if age_days <= 21:
        return 100.0
    if age_days <= 45:
        return 60.0
    if age_days <= 90:
        return 30.0
    return 0.0


def _kind_match_score(candidate: Candidate, category: Category) -> float:
    if category.kinds and candidate.kind == category.kinds[0]:
        return 100.0  # exact primary kind for this task
    if candidate.kind in category.kinds:
        return 60.0  # an accepted fallback (e.g. a general model for coding)
    return 0.0


def score_for_category(
    candidate: Candidate,
    category: Category,
    fit: FitEstimate,
) -> float:
    """Weighted axis score of a candidate for one task category.

    The caller decides eligibility (:func:`candidate_eligible_for`) and VRAM
    feasibility (``fit.verdict``); this ranks the survivors. Each axis is on a
    0-100 scale and multiplied by the category's weight for it, so a negative
    weight (web-nav penalising ``reasoning``) subtracts.
    """
    axis_scores = {
        "fit": _FIT_SCORE.get(fit.verdict, 0.0),
        "popularity": min(math.log10(max(candidate.downloads, 1)) * 20, 100.0),
        "freshness": _freshness_score(candidate.age_days),
        "speed": _speed_score(_effective_params(candidate)),
        "kind_match": _kind_match_score(candidate, category),
        "family": 100.0 if candidate.family != "other" else 0.0,
        "reasoning": 100.0 if candidate.reasoning else 0.0,
    }
    total = sum(
        weight * axis_scores[axis] for axis, weight in category.weights
    )
    return round(total, 1)


# Verdicts we treat as VRAM-infeasible for a best-pick: too big for RAM, size
# unknown, or usable only via heavy CPU offload. "Tight" (minor spill) stays.
_INFEASIBLE_VERDICTS = frozenset({"TooBig", "Unknown", "Poor"})


@dataclass(frozen=True)
class CategoryResult:
    """The scout's recommendation for one task category."""

    category: str
    top: Candidate | None
    runners_up: tuple[Candidate, ...]
    why: str
    dropped: tuple[tuple[str, str], ...]  # (model name, VRAM-drop reason)


def _curated_candidate(tag: str) -> Candidate:
    """A minimal candidate for a hand-picked known-good tag (no HF metadata)."""
    return replace(
        parse_model(f"curated/{tag}"), author="curated", downloads=0, age_days=None
    )


def _compose_category_why(top: Candidate, category: Category) -> str:
    axes = sorted(category.weights, key=lambda item: abs(item[1]), reverse=True)[:2]
    emphasis = ", ".join(axis for axis, _weight in axes)
    return f"Best on {emphasis} for {category.label.lower()}: {top.fit_why}"


def collect_scout_groups(
    budget: Budget,
    candidates: list[Candidate],
    *,
    parallel: int | None = None,
    kv_factor: float | None = None,
) -> dict[str, CategoryResult]:
    """Group candidates into a best pick + runners-up per task category.

    Curated seeds are merged into each category's pool so a sparse HuggingFace
    feed still yields a pick; a real, popular discovery outscores a seed.
    VRAM-infeasible candidates are excluded and recorded in ``dropped`` with the
    reason (stating the context length they were judged at).
    """
    slots = read_num_parallel() if parallel is None else parallel
    factor = read_kv_factor() if kv_factor is None else kv_factor
    results: dict[str, CategoryResult] = {}
    for category in CATEGORIES:
        pool = [*candidates, *(_curated_candidate(tag) for tag in category.curated)]
        scored: list[Candidate] = []
        dropped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for candidate in pool:
            if not candidate_eligible_for(candidate, category):
                continue
            key = re.sub(r"[^a-z0-9]", "", candidate.name.lower())
            if key in seen:
                continue
            curated = candidate.author == "curated"
            fit = category_fit(
                candidate,
                budget,
                ctx=category.target_ctx,
                parallel=slots,
                kv_factor=factor,
            )
            if fit.verdict in _INFEASIBLE_VERDICTS:
                if not curated:
                    dropped.append((candidate.name, fit.why))
                    continue
                # A pre-vetted seed with no size metadata: trust it at this ctx.
                fit = replace(
                    fit,
                    verdict="OK",
                    why=f"curated seed (assumed to fit {category.target_ctx // 1024}k)",
                )
            seen.add(key)
            scored.append(
                replace(
                    candidate,
                    score=score_for_category(candidate, category, fit),
                    verdict=fit.verdict,
                    size_gb=round(fit.weights_gb + fit.kv_gb, 1),
                    fit_why=fit.why,
                )
            )
        scored.sort(key=lambda item: item.score, reverse=True)
        top = scored[0] if scored else None
        runners = tuple(scored[1:3])
        why = (
            _compose_category_why(top, category)
            if top
            else (category.note or "No VRAM-feasible candidate found this run.")
        )
        results[category.id] = CategoryResult(
            category.id, top, runners, why, tuple(dropped)
        )
    return results


def _candidate_to_dict(candidate: Candidate | None) -> dict[str, object] | None:
    if candidate is None:
        return None
    return {
        "id": candidate.id,
        "name": candidate.name,
        "verdict": candidate.verdict,
        "sizeGb": candidate.size_gb,
        "score": candidate.score,
        "reasoning": candidate.reasoning,
        "curated": candidate.author == "curated",
        "downloads": candidate.downloads,
        "family": candidate.family,
        "why": candidate.fit_why,
        "fitStage": candidate.fit_stage,
        "weightSource": candidate.weight_source,
        "kvSource": candidate.kv_source,
        "quant": candidate.quant,
        "runtimeStatus": "unverified",
        "weightGb": candidate.weight_gb,
        "kvGb": candidate.kv_gb,
        "metadataStatus": candidate.metadata_status,
    }


def groups_to_dict(groups: dict[str, CategoryResult]) -> dict[str, object]:
    """JSON-able form of the grouped report (for the cache + dashboard)."""
    return {
        cid: {
            "category": result.category,
            "top": _candidate_to_dict(result.top),
            "runnersUp": [_candidate_to_dict(c) for c in result.runners_up],
            "why": result.why,
            "dropped": [
                {"name": name, "reason": reason} for name, reason in result.dropped
            ],
        }
        for cid, result in groups.items()
    }


def write_scout_groups(
    groups: dict[str, CategoryResult], *, now: datetime,
    budget: Budget | None = None, parallel: int = 1,
) -> None:
    """Persist the grouped report the dashboard reads (logs/model-scout-groups.json)."""
    from localai.scout_cache import write_snapshot

    if budget is None:
        raise ValueError("final snapshot requires hardware fit inputs")
    write_snapshot(
        repo_path("logs", "model-scout-groups.json"),
        groups_to_dict(groups), now=now, ram_gb=budget.ram_gb,
        vram_gb=budget.vram_gb, parallel=parallel,
    )


def read_scout_groups() -> dict[str, object] | None:
    """The cached grouped report, or None when the scout has not run yet."""
    from localai.scout_cache import read_snapshot

    return read_snapshot(repo_path("logs", "model-scout-groups.json"))


def fit_candidate(
    candidate: Candidate,
    budget: Budget,
) -> tuple[str, float | None, str]:
    if candidate.total is None:
        return "Unknown", None, candidate.parse_warning or "WARN: size not in name"
    size = round(candidate.total * 0.6, 1)
    ram_ceil = budget.ram_gb - 5
    vram_usable = budget.vram_gb - 1.5
    if size > ram_ceil:
        return "TooBig", size, f"~{format_num(size)}GB > RAM budget"
    if size <= vram_usable:
        return (
            "Good",
            size,
            f"~{format_num(size)}GB fits fully in {budget.vram_gb}GB VRAM",
        )
    return "Tight", size, f"~{format_num(size)}GB spills to CPU; performance unmeasured"


def score_candidate(candidate: Candidate) -> Candidate:
    if candidate.kind != "general":
        score: float = -1
    else:
        score = {"Good": 100, "OK": 60, "Tight": 25}.get(candidate.verdict, 0)
        if candidate.family != "other":
            score += 30
        if candidate.downloads:
            score += min(math.log10(max(candidate.downloads, 1)) * 10, 40)
        if candidate.age_days is not None:
            if candidate.age_days <= 21:
                score += 20
            elif candidate.age_days <= 45:
                score += 10
        if (
            candidate.is_moe
            and (candidate.total or 0) >= 24
            and (candidate.active or 999) <= 6
        ) or (
            not candidate.is_moe
            and (candidate.total or 0) >= 12
            and (candidate.total or 0) <= 16
        ):
            score += 20
        if candidate.reasoning and candidate.family != "other":
            score += 8
    return Candidate(**{**candidate.__dict__, "score": round(score, 1)})


def age_days(value: str, now: datetime) -> int | None:
    if not value:
        return None
    try:
        modified = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    compare_now = now
    if modified.tzinfo is not None and compare_now.tzinfo is None:
        compare_now = compare_now.replace(tzinfo=UTC)
    return int((compare_now - modified).total_seconds() // 86400)


def load_state() -> dict[str, list[str]]:
    path = repo_path("logs", "model-scout-state.json")
    if not path.exists():
        return {"prepared": [], "seen": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"prepared": [], "seen": []}
    if not isinstance(payload, dict):
        return {"prepared": [], "seen": []}
    return {
        "prepared": list(payload.get("prepared") or []),
        "seen": list(payload.get("seen") or []),
    }


def save_state(state: dict[str, list[str]]) -> None:
    path = repo_path("logs", "model-scout-state.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def write_model_scout_log(
    *,
    mode: str,
    now: datetime,
    groups: dict[str, CategoryResult],
    pick: Candidate | None,
    notes: list[str],
    prepare_lines: list[str] | None = None,
) -> None:
    path = repo_path("logs", "model-scout-log.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"## {now.strftime('%Y-%m-%d %H:%M')}  (mode: {mode})"]
    for category in CATEGORIES:
        result = groups[category.id]
        top = result.top
        if top is None:
            lines.append(f"- **{category.label}**: (none) - {result.why}")
        else:
            tag = " [thinking]" if top.reasoning else ""
            size = "?" if top.size_gb is None else format_num(top.size_gb)
            runners = ", ".join(runner.name for runner in result.runners_up)
            lines.append(
                f"- **{category.label}**: {top.name} | fit:{top.verdict} ~{size}GB | "
                f"score:{format_num(top.score)}{tag}"
                + (f" | runners-up: {runners}" if runners else "")
            )
        if result.dropped:
            lines.append(
                f"  - Excluded {len(result.dropped)} model(s). "
                + " | ".join(f"{name} ({reason})" for name, reason in result.dropped)
            )
    if pick is not None and mode == "Scout":
        lines.append(f"- TOP PICK (not pulled, Scout mode): {pick.id}")
    lines.extend(prepare_lines or [])
    for message in notes:
        lines.append(f"- note: {message}")
    lines.append("")

    header = (
        "# localai model-scout log\n\n"
        "Newest first. The scout finds/benchmarks new models; it never changes "
        "your default unless you run -Mode Promote.\n\n"
    )
    existing = path.read_text(encoding="utf-8") if path.exists() else header
    marker = "unless you run -Mode Promote.\n\n"
    if marker in existing:
        prefix, rest = existing.split(marker, 1)
        content = prefix + marker + "\n".join(lines) + "\n" + rest
    else:
        content = existing + "\n".join(lines) + "\n"
    path.write_text(content, encoding="utf-8")


def format_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"
