"""Bounded remote metadata for Scout's selected pre-download fit check."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TypeGuard

GIB = 1024**3
MAX_BYTES = 2**53 - 1
MAX_TREE_ROWS = 4096
MAX_CONTEXT = 16_777_216
MAX_PARALLEL = 256
_QUANT = re.compile(r"(?:^|[._-])((?:UD-)?I?Q\d[A-Z0-9_]*)(?=[.-]|$)", re.I)
_SHARD = re.compile(r"(.+)-(\d{5})-of-(\d{5})\.gguf\Z", re.I)
_STANDARD_ATTENTION = frozenset(
    {"llama", "mistral", "mixtral", "qwen2", "qwen3", "qwen3_moe"}
)
_GATED_DELTA_CONFIGS = {"qwen3_5": "qwen3_5_text", "qwen3_5_moe": "qwen3_5_moe_text"}
# Base block sizes from ggml/src/ggml-common.h; mixed-precision tensors can
# make a real artefact larger. These floors never shrink the existing Q4
# heuristic and remain estimates, never substitutes for file byte metadata.
_QUANT_BYTES_PER_WEIGHT = {
    "Q8_0": 34 / 32,
    "Q8_1": 36 / 32,
    "Q6_K": 210 / 256,
    "Q5_K": 176 / 256,
    "Q5_0": 22 / 32,
    "Q5_1": 24 / 32,
}


def _count(value: object, maximum: int) -> TypeGuard[int]:
    return type(value) is int and 0 < value <= maximum


_COMPANION_PREFIXES = ("mmproj", "mtp-", "dflash", "draft", "eagle", "imatrix")
_COMPANION_FOLDERS = frozenset(
    {"mtp", "mtp-patch", "dflash", "draft", "drafts", "eagle", "engram", "ngram"}
)
# Even one-bit files hold about 0.15 bytes per weight. Less than this cannot be
# the whole model, whatever its name says.
MIN_BYTES_PER_WEIGHT = 0.1


@dataclass(frozen=True)
class QuantArtefact:
    quant: str
    size_bytes: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.quant, str) or not re.fullmatch(
            r"(?:UD-)?I?Q\d[A-Z0-9_]*", self.quant
        ):
            raise ValueError("invalid quant identity")
        if self.size_bytes is not None and not _count(self.size_bytes, MAX_BYTES):
            raise ValueError("invalid artefact byte count")


@dataclass(frozen=True)
class ArchitectureInfo:
    # Number of context-growing attention layers, including all layers on dense models.
    n_layer: int
    n_head_kv: int
    head_dim: int
    native_context: int | None = None
    recurrent_state_bytes: int = 0

    def __post_init__(self) -> None:
        if not all(
            _count(value, limit)
            for value, limit in (
                (self.n_layer, 1024),
                (self.n_head_kv, 4096),
                (self.head_dim, 8192),
            )
        ):
            raise ValueError("invalid attention dimensions")
        if self.native_context is not None and not _count(
            self.native_context, MAX_CONTEXT
        ):
            raise ValueError("invalid native context")
        if (
            type(self.recurrent_state_bytes) is not int
            or not 0 <= self.recurrent_state_bytes <= GIB
        ):
            raise ValueError("invalid recurrent state size")


def _is_companion(path: str) -> bool:
    """True for files that accompany a model: vision, draft and lookup parts.

    Their names carry quant tags too. Unsloth's Qwen4-35B-A3B repository has a
    240 MB draft model tagged Q4_K_M, which was priced as the 35 GB model.
    """
    *folders, name = path.lower().split("/")
    return name.startswith(_COMPANION_PREFIXES) or any(
        folder in _COMPANION_FOLDERS for folder in folders
    )


def select_artefact(
    tree: list[object], preferences: tuple[str, ...]
) -> QuantArtefact | None:
    """Report bytes only for one unambiguous, complete GGUF file/shard group.

    Sizes are repository metadata, not locally measured weights or runtime
    compatibility. Never price an incomplete shard set as the entire model.
    """
    if len(tree) > MAX_TREE_ROWS:
        return None
    groups: dict[str, list[tuple[str, object]]] = {}
    malformed = False
    for row in tree:
        if not isinstance(row, dict):
            malformed = True
            continue
        path = row.get("path")
        if not isinstance(path, str):
            malformed = True
            continue
        if not path.lower().endswith(".gguf"):
            continue
        if (
            len(path) > 512
            or "\\" in path
            or any(ord(c) < 32 for c in path)
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            malformed = True
            continue
        if _is_companion(path):
            continue
        name = path.rsplit("/", 1)[-1]
        match = _QUANT.search(name)
        if match:
            quant = match.group(1).upper()
            size = row.get("size") if row.get("type", "file") == "file" else None
            groups.setdefault(quant, []).append((path, size))
    quant = next((q for q in preferences if q in groups), next(iter(groups), None))
    if quant is None:
        return None
    files = groups[quant]
    paths = [path.casefold() for path, _size in files]
    complete = not malformed and len(paths) == len(set(paths))
    complete = complete and all(_count(size, MAX_BYTES) for _path, size in files)
    shards = [_SHARD.fullmatch(path) for path, _size in files]
    if any(shards):
        parts = [match for match in shards if match is not None]
        totals = {int(match.group(3)) for match in parts}
        complete = complete and len(parts) == len(files) and len(totals) == 1
        complete = complete and len({match.group(1) for match in parts}) == 1
        total = next(iter(totals), 0)
        complete = complete and total == len(files)
        complete = complete and {int(match.group(2)) for match in parts} == set(
            range(1, total + 1)
        )
    else:
        complete = complete and len(files) == 1
    size_bytes = sum(size for _path, size in files if type(size) is int)
    return QuantArtefact(
        quant, size_bytes if complete and _count(size_bytes, MAX_BYTES) else None
    )


def estimated_weight_gb(total_b: float | None, quant: str) -> float | None:
    if (
        isinstance(total_b, bool)
        or not isinstance(total_b, (int, float))
        or not math.isfinite(total_b)
        or not 0 < total_b <= 1_000_000
    ):
        return None
    base = re.sub(r"_(?:S|M|L|XL|XXL)$", "", quant.removeprefix("UD-"))
    block_bytes = _QUANT_BYTES_PER_WEIGHT.get(base, 0)
    return max(round(total_b * 0.6, 1), total_b * 1e9 * block_bytes / GIB)


def gated_delta_state_bytes(
    layers: int, *, kernel: int, groups: int, inner: int, state: int
) -> int | None:
    """Size one sequence of F32 convolution history and recurrent matrices."""
    history = (kernel - 1) * (inner + 2 * groups * state)
    size = 4 * layers * (history + state * inner)
    return size if 0 <= size <= GIB else None


def _gated_delta_layout(
    config: dict[str, object], layers: int
) -> tuple[int, int] | None:
    if "layer_types" in config:
        layer_types = config["layer_types"]
        if (
            not isinstance(layer_types, list)
            or len(layer_types) != layers
            or any(
                item not in ("full_attention", "linear_attention")
                for item in layer_types
            )
        ):
            return None
        full = layer_types.count("full_attention")
    else:
        interval = config.get("full_attention_interval")
        if not _count(interval, layers):
            return None
        full = layers // interval
    kernel, groups = (
        config.get("linear_conv_kernel_dim"),
        config.get("linear_num_key_heads"),
    )
    key_dim = config.get("linear_key_head_dim")
    value_dim, value_heads = (
        config.get("linear_value_head_dim"),
        config.get("linear_num_value_heads"),
    )
    if not (
        full
        and _count(kernel, 4096)
        and _count(groups, 4096)
        and _count(key_dim, 8192)
        and _count(value_dim, 8192)
        and key_dim == value_dim
        and _count(value_heads, 4096)
        and value_heads % groups == 0
        and value_dim * value_heads <= 1_048_576
    ):
        return None
    state = gated_delta_state_bytes(
        layers - full,
        kernel=kernel,
        groups=groups,
        inner=value_dim * value_heads,
        state=key_dim,
    )
    return (full, state) if state is not None else None


def parse_architecture(config: object) -> ArchitectureInfo | None:
    """Read supported topology from public model configuration before download."""
    if not isinstance(config, dict):
        return None
    model_type = config.get("model_type")
    if not isinstance(model_type, str):
        return None
    hybrid = model_type in _GATED_DELTA_CONFIGS or model_type == "qwen3_next"
    if model_type in _GATED_DELTA_CONFIGS:
        text_config = config.get("text_config")
        if (
            not isinstance(text_config, dict)
            or text_config.get("model_type") != _GATED_DELTA_CONFIGS[model_type]
        ):
            return None
        config = text_config
    if not hybrid and model_type not in _STANDARD_ATTENTION:
        return None
    if any(key in config for key in ("text_config", "kv_lora_rank", "ssm_cfg")) or (
        not hybrid and "layer_types" in config
    ):
        return None
    layers, heads = config.get("num_hidden_layers"), config.get("num_attention_heads")
    kv_heads = config.get("num_key_value_heads", None if hybrid else heads)
    if not (_count(layers, 1024) and _count(heads, 4096) and _count(kv_heads, 4096)):
        return None
    if kv_heads > heads or heads % kv_heads:
        return None
    dimension = config.get("head_dim")
    if not hybrid and "head_dim" not in config:
        hidden = config.get("hidden_size")
        if not _count(hidden, 1_048_576) or hidden % heads:
            return None
        dimension = hidden // heads
    native = config.get("max_position_embeddings")
    if not _count(dimension, 8192) or (
        native is not None and not _count(native, MAX_CONTEXT)
    ):
        return None
    state_bytes = 0
    if hybrid:
        layout = _gated_delta_layout(config, layers)
        if layout is None:
            return None
        layers, state_bytes = layout
    return ArchitectureInfo(layers, kv_heads, dimension, native, state_bytes)


def architecture_kv_gb(arch: ArchitectureInfo, *, ctx: int, parallel: int) -> float:
    """Conservative f16 K+V estimate in GiB, not a runtime allocation reading.

    Each layer reserves ctx x KV heads x head dimension for both K and V.
    f16 has two bytes per element; parallel slots multiply that reservation.
    Keep full precision at budget comparisons, including one-byte boundaries.
    """
    if not _count(ctx, MAX_CONTEXT) or not _count(parallel, MAX_PARALLEL):
        raise ValueError("invalid requested context or parallel slots")
    return arch.n_layer * 2 * ctx * arch.n_head_kv * arch.head_dim * 2 * parallel / GIB
