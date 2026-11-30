"""Local Ollama profiling and bounded streaming measurement adapter."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from localai.model_scout import get_total_physical_memory_bytes
from localai.ops import run_command
from localai.optimizer import (
    GIB,
    GPU,
    NUM_PREDICT,
    PROMPT,
    RUNS,
    WARMUPS,
    HardwareProfile,
    Measurement,
    ModelProfile,
    Run,
    RuntimeProfile,
    summarize,
)
from localai.paths import REPO_ROOT
from localai.scout_evidence import gated_delta_state_bytes
from localai.system_info import _memory_status

BASE = "http://127.0.0.1:11434"
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_STREAM_EVENT_BYTES = 64 * 1024
MAX_STREAM_BYTES = 4 * 1024 * 1024
MAX_STREAM_EVENTS = 4096
STANDARD_ATTENTION_ARCHITECTURES = frozenset({"llama", "qwen2", "qwen3", "phi3"})
GATED_DELTA_ARCHITECTURES = frozenset({"qwen35", "qwen35moe", "qwen3next"})
ARCHITECTURE_LIMITS = {
    "block_count": 1024,
    "attention.head_count_kv": 4096,
    "attention.key_length": 8192,
    "attention.value_length": 8192,
    "embedding_length": 1_048_576,
    "attention.head_count": 4096,
    "ssm.conv_kernel": 4096,
    "ssm.group_count": 4096,
    "ssm.inner_size": 1_048_576,
    "ssm.state_size": 8192,
    "ssm.time_step_rank": 4096,
}


def _number(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        if isinstance(value, float) and (
            not math.isfinite(value) or not value.is_integer()
        ):
            return None
        result = int(value)
        return result if 0 < result <= 2**53 - 1 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _json(
    path: str, *, body: dict[str, object] | None = None, timeout: float = 5
) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_JSON_BYTES + 1)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Ollama {path}: {error}") from error
    if len(raw) > MAX_JSON_BYTES:
        raise RuntimeError(f"Ollama {path}: response too large")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise RuntimeError(f"Ollama {path}: {error}") from error
    if not isinstance(value, dict):
        raise RuntimeError(f"Ollama {path}: invalid response")
    return value


def _windows_cpu_name() -> str | None:
    if platform.system() != "Windows":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
    except (OSError, ImportError):
        return None
    if not isinstance(value, str) or len(value) > 128 or any(
        ord(char) < 32 for char in value
    ):
        return None
    return " ".join(value.split()) or None


def profile_hardware() -> HardwareProfile:
    memory = _memory_status() or {}
    total = get_total_physical_memory_bytes()
    available_gb = memory.get("ramTotalGb", 0) - memory.get("ramUsedGb", 0)
    available = int(available_gb * GIB) if available_gb > 0 else None
    result = run_command(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        ],
        cwd=REPO_ROOT,
        timeout_sec=5,
    )
    gpus: list[GPU] = []
    if result.code == 0:
        for line in result.text.splitlines():
            parts = [part.strip() for part in line.rsplit(",", 2)]
            if len(parts) == 3 and parts[0]:
                total_mib = _number(parts[1])
                free_mib = _number(parts[2])
                gpus.append(
                    GPU(
                        parts[0],
                        total_mib * 1024**2 if total_mib else None,
                        free_mib * 1024**2 if free_mib else None,
                    )
                )
    cpu = (
        _windows_cpu_name()
        or os.environ.get("PROCESSOR_IDENTIFIER")
        or platform.processor()
        or None
    )
    return HardwareProfile(
        cpu=cpu,
        logical_cores=os.cpu_count(),
        ram_total_bytes=total,
        ram_available_bytes=available,
        gpus=tuple(gpus),
        platform=f"{platform.system()} {platform.release()} {platform.machine()}",
    )


def _parameter_count(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"\s*([\d.]+)\s*([MB])\s*", raw, re.I)
    if not match:
        return None
    scale = 1e9 if match.group(2).upper() == "B" else 1e6
    return _number(float(match.group(1)) * scale)


def _hybrid_attention(
    info: Mapping[str, object], arch: str, blocks: int, fields: dict[str, int]
) -> tuple[int, int] | None:
    # Ollama's normal generation path uses the text trunk without speculative layers.
    raw_nextn = info.get(f"{arch}.nextn_predict_layers", 0)
    nextn = 0 if type(raw_nextn) is int and raw_nextn == 0 else _number(raw_nextn)
    if nextn is None or nextn >= blocks:
        return None
    layers = blocks - nextn

    mask_key = f"{arch}.attention.recurrent_layers"
    if mask_key in info:
        mask = info[mask_key]
        if (
            not isinstance(mask, list)
            or len(mask) != blocks
            or any(type(entry) is not bool for entry in mask)
            or any(mask[layers:])
        ):
            return None
        attention_layers = mask[:layers].count(False)
    else:
        interval = _number(info.get(f"{arch}.full_attention_interval"))
        if interval is None or interval > layers:
            return None
        attention_layers = layers // interval
    if not attention_layers:
        return None
    recurrent_layers = layers - attention_layers
    if not recurrent_layers:
        return attention_layers, 0

    kernel = fields.get("ssm.conv_kernel")
    groups = fields.get("ssm.group_count")
    inner = fields.get("ssm.inner_size")
    state = fields.get("ssm.state_size")
    if kernel is None or groups is None or inner is None or state is None:
        return None
    rank_key = "ssm.time_step_rank"
    rank = fields.get(rank_key)
    if inner % (state * groups) or (
        f"{arch}.{rank_key}" in info and (rank is None or inner != rank * state)
    ):
        return None
    state_bytes = gated_delta_state_bytes(
        recurrent_layers, kernel=kernel, groups=groups, inner=inner, state=state
    )
    return (attention_layers, state_bytes) if state_bytes is not None else None


def _architecture(
    info: Mapping[str, object],
) -> tuple[int | None, int | None, dict[str, int]]:
    arch = str(info.get("general.architecture") or "")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", arch):
        return None, None, {}
    ctx = _number(info.get(f"{arch}.context_length"))
    if ctx is not None and ctx > 16_777_216:
        ctx = None
    fields = {
        key: value
        for key, limit in ARCHITECTURE_LIMITS.items()
        if (value := _number(info.get(f"{arch}.{key}"))) is not None and value <= limit
    }
    layers = fields.get("block_count")
    heads = fields.get("attention.head_count_kv")
    full_heads = fields.get("attention.head_count")
    key_dim = fields.get("attention.key_length")
    value_dim = fields.get("attention.value_length")
    if (
        arch in STANDARD_ATTENTION_ARCHITECTURES
        and not key_dim
        and fields.get("embedding_length")
        and full_heads
    ):
        embedding = fields["embedding_length"]
        if embedding % full_heads == 0:
            key_dim = embedding // full_heads
    if not value_dim:
        value_dim = key_dim
    if layers is None or key_dim is None or value_dim is None:
        return ctx, None, fields
    if arch in GATED_DELTA_ARCHITECTURES:
        kv_head_key = "attention.head_count_kv"
        raw_heads = info.get(f"{arch}.{kv_head_key}")
        # Published Ollama GGUFs can have zero heads on recurrent layers.
        # The runtime compatibility loader collapses these arrays to the maximum.
        if isinstance(raw_heads, list) and len(raw_heads) == layers and all(
            type(count) is int and 0 <= count <= ARCHITECTURE_LIMITS[kv_head_key]
            for count in raw_heads
        ):
            heads = max(raw_heads) or None
        if heads is None or (full_heads is not None and full_heads % heads):
            return ctx, None, fields
        if any(
            f"{arch}.{key}" in info and key not in fields
            for key in ("attention.head_count", "attention.value_length")
        ):
            return ctx, None, fields
        layout = _hybrid_attention(info, arch, layers, fields)
        if layout is None:
            return ctx, None, fields
        layers, state_bytes = layout
        fields[kv_head_key] = heads
        fields["full_attention_layers"] = layers
        fields["recurrent_state_bytes"] = state_bytes
    elif heads is None or arch not in STANDARD_ATTENTION_ARCHITECTURES:
        return ctx, None, fields
    return ctx, 2 * layers * heads * (key_dim + value_dim), fields


def profile_ollama(model_tag: str) -> tuple[ModelProfile, RuntimeProfile]:
    version = _json("/api/version")
    listing = _json("/api/tags")
    models = listing.get("models")
    if not isinstance(models, list):
        raise RuntimeError("Ollama /api/tags: no model inventory")
    row = next(
        (
            item
            for item in models
            if isinstance(item, dict) and item.get("name") == model_tag
        ),
        None,
    )
    if row is None:
        raise ValueError(f"installed Ollama model not found: {model_tag}")
    shown = _json("/api/show", body={"model": model_tag})
    info = shown.get("model_info")
    info = info if isinstance(info, dict) else {}
    details = shown.get("details")
    details = details if isinstance(details, dict) else {}
    ctx, kv, fields = _architecture(info)
    raw_digest = row.get("digest")
    digest = (
        raw_digest.lower()
        if isinstance(raw_digest, str)
        and re.fullmatch(r"[a-fA-F0-9]{64}", raw_digest)
        else None
    )
    version_name = version.get("version")
    model = ModelProfile(
        identifier=model_tag,
        digest=digest,
        family=details.get("family")
        if isinstance(details.get("family"), str)
        else None,
        parameter_count=_parameter_count(details.get("parameter_size")),
        quantization=(
            details.get("quantization_level")
            if isinstance(details.get("quantization_level"), str)
            else None
        ),
        artifact_bytes=_number(row.get("size")),
        max_context=ctx or _number(details.get("context_length")),
        kv_bytes_per_token=kv,
        architecture=fields,
    )
    runtime = RuntimeProfile(
        name="ollama",
        version=version_name
        if isinstance(version_name, str) and version_name
        else None,
        backend=None,  # /api/ps residency is not a reliable backend label.
        options={
            "temperature": 0,
            "seed": 1,
            "num_predict": NUM_PREDICT,
            "stream": True,
            # Client-visible settings tighten cache identity without claiming
            # these are the server process's effective settings.
            "client_env_kv_cache_type": os.environ.get(
                "OLLAMA_KV_CACHE_TYPE", "unknown"
            ),
            "client_env_num_parallel": os.environ.get("OLLAMA_NUM_PARALLEL", "unknown"),
            "client_env_flash_attention": os.environ.get(
                "OLLAMA_FLASH_ATTENTION", "unknown"
            ),
        },
    )
    return model, runtime


def _one_run(model: str, context: int, *, timeout_sec: float) -> Run:
    body = {
        "model": model,
        "prompt": PROMPT,
        "stream": True,
        "options": {
            "num_ctx": context,
            "num_predict": NUM_PREDICT,
            "temperature": 0,
            "seed": 1,
        },
    }
    request = Request(
        BASE + "/api/generate",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    start = time.perf_counter()
    first: float | None = None
    visible: float | None = None
    final: dict[str, Any] | None = None
    try:
        with urlopen(request, timeout=timeout_sec) as response:
            total_bytes = 0
            for event_index in range(MAX_STREAM_EVENTS + 1):
                line = response.readline(MAX_STREAM_EVENT_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_STREAM_EVENT_BYTES:
                    raise ValueError("benchmark event too large")
                total_bytes += len(line)
                if total_bytes > MAX_STREAM_BYTES or event_index >= MAX_STREAM_EVENTS:
                    raise ValueError("benchmark stream too large")
                elapsed = time.perf_counter() - start
                if elapsed > timeout_sec:
                    raise TimeoutError(f"benchmark exceeded {timeout_sec:g}s")
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("invalid stream event")
                if event.get("error"):
                    raise RuntimeError(str(event["error"]))
                content = event.get("response")
                if first is None and (content or event.get("thinking")):
                    first = elapsed
                if visible is None and isinstance(content, str) and content.strip():
                    visible = elapsed
                if event.get("done") is True:
                    final = event
                    break
    except (
        HTTPError,
        URLError,
        OSError,
        TimeoutError,
        ValueError,
        RuntimeError,
    ) as error:
        return Run(
            False,
            time.perf_counter() - start,
            first,
            None,
            None,
            None,
            None,
            str(error),
        )
    elapsed = time.perf_counter() - start
    if final is None:
        return Run(False, elapsed, first, None, None, None, None, "missing final event")
    prompt_tokens = _number(final.get("prompt_eval_count"))
    raw_cached = final.get("prompt_eval_cached_count")
    cached = (
        raw_cached
        if type(raw_cached) is int
        and prompt_tokens is not None
        and 0 <= raw_cached <= prompt_tokens
        else None
    )
    decode_tokens = _number(final.get("eval_count"))
    prompt_ns = _number(final.get("prompt_eval_duration"))
    decode_ns = _number(final.get("eval_duration"))
    if first is None or not decode_tokens or not decode_ns:
        return Run(
            False,
            elapsed,
            first,
            prompt_tokens,
            None,
            decode_tokens,
            None,
            "missing token timing",
        )
    evaluated = (
        prompt_tokens - cached
        if prompt_tokens is not None and cached is not None
        else None
    )
    prompt_rate = evaluated * 1e9 / prompt_ns if evaluated and prompt_ns else None
    decode_rate = decode_tokens * 1e9 / decode_ns
    return Run(
        True,
        elapsed,
        first,
        prompt_tokens,
        prompt_rate,
        decode_tokens,
        decode_rate,
        prompt_cached_tokens=cached,
        first_visible_seconds=visible,
    )


def benchmark_ollama(
    model: str,
    context: int,
    *,
    timeout_sec: float = 90,
    expected_digest: str | None = None,
) -> Measurement:
    for _ in range(WARMUPS):
        warmup = _one_run(model, context, timeout_sec=timeout_sec)
        if not warmup.success:
            return summarize(context, (warmup,))
    runs: list[Run] = []
    for _ in range(RUNS):
        result = _one_run(model, context, timeout_sec=timeout_sec)
        runs.append(result)
        if not result.success:
            break
    measured = summarize(context, tuple(runs))
    if not measured.successful:
        return measured
    try:
        loaded = _json("/api/ps")
        rows = loaded.get("models")
        row = (
            next(
                (
                    item
                    for item in rows
                    if isinstance(item, dict) and item.get("name") == model
                ),
                None,
            )
            if isinstance(rows, list)
            else None
        )
        if row is None:
            return replace(
                measured, successful=False, error="model absent from /api/ps"
            )
        if expected_digest is not None:
            loaded_digest = row.get("digest")
            if loaded_digest != expected_digest:
                return replace(
                    measured, successful=False, error="loaded model digest changed"
                )
            inventory = _json("/api/tags")
            tags = inventory.get("models")
            current = (
                next(
                    (
                        item
                        for item in tags
                        if isinstance(item, dict) and item.get("name") == model
                    ),
                    None,
                )
                if isinstance(tags, list)
                else None
            )
            if current is None or current.get("digest") != expected_digest:
                return replace(
                    measured, successful=False, error="model tag digest changed"
                )
        effective = _number(row.get("context_length"))
        if effective != context:
            return replace(
                measured,
                successful=False,
                effective_context=effective,
                error="effective context did not match requested context",
            )
        raw_vram = row.get("size_vram")
        resident_vram = (
            0 if type(raw_vram) is int and raw_vram == 0 else _number(raw_vram)
        )
        return replace(
            measured,
            effective_context=effective,
            resident_vram_bytes=resident_vram,
            resident_total_bytes=_number(row.get("size")),
        )
    except RuntimeError as error:
        return replace(measured, successful=False, error=str(error))
