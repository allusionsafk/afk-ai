"""Adversarial checks for measurement identity and recommendation boundaries."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from localai import optimizer, optimizer_ollama


@pytest.fixture
def profiles():
    hardware = optimizer.HardwareProfile(
        "CPU",
        16,
        32 * optimizer.GIB,
        20 * optimizer.GIB,
        (optimizer.GPU("GPU", 12 * optimizer.GIB, 10 * optimizer.GIB),),
        "Windows x64",
    )
    model = optimizer.ModelProfile(
        "example:latest",
        "sha256:one",
        "llama",
        7_000_000_000,
        "Q4_K_M",
        4 * optimizer.GIB,
        16384,
        16_384,
        {"block_count": 32},
    )
    runtime = optimizer.RuntimeProfile("ollama", "0.34.0", None, {"temperature": 0})
    return hardware, model, runtime


def measured(ctx, *, speed=40.0, ttft=0.2, slow=False):
    times = (0.5, 0.5, 20.0) if slow else (0.5, 0.6, 0.55)
    runs = tuple(
        optimizer.Run(True, total, ttft, 20, 200.0, 20, speed) for total in times
    )
    return replace(optimizer.summarize(ctx, runs), effective_context=ctx)


def test_identity_changes_invalidate_cache(tmp_path, profiles):
    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "measurements.json")
    key = optimizer.measurement_key(hardware, model, runtime, 4096)
    cache.put(key, measured(4096))
    assert cache.get(key).source == "cache"
    changes = (
        (replace(hardware, cpu="other CPU"), model, runtime),
        (hardware, replace(model, digest="sha256:two"), runtime),
        (hardware, replace(model, identifier="renamed:latest"), runtime),
        (hardware, replace(model, quantization="Q8_0"), runtime),
        (hardware, replace(model, artifact_bytes=5 * optimizer.GIB), runtime),
        (hardware, replace(model, max_context=32768), runtime),
        (hardware, replace(model, kv_bytes_per_token=32_768), runtime),
        (hardware, replace(model, architecture={"block_count": 40}), runtime),
        (hardware, model, replace(runtime, version="0.35.0")),
        (hardware, model, replace(runtime, backend="cuda")),
        (hardware, model, replace(runtime, options={"temperature": 1})),
    )
    for changed in changes:
        other = optimizer.measurement_key(*changed, 4096)
        assert other != key
        assert cache.get(other) is None
    assert (
        optimizer.measurement_key(hardware, replace(model, digest=None), runtime, 4096)
        is None
    )


def test_ollama_numeric_metadata_rejects_fractional_and_huge_values():
    assert optimizer_ollama._number(1.5) is None
    assert optimizer_ollama._number(True) is None
    assert optimizer_ollama._number(10**100) is None
    assert optimizer_ollama._number(8192) == 8192


def test_architecture_refuses_unbounded_or_unsupported_kv_dimensions():
    ordinary = {
        "general.architecture": "llama",
        "llama.block_count": 32,
        "llama.attention.head_count_kv": 8,
        "llama.attention.key_length": 128,
        "llama.attention.value_length": 128,
    }
    assert optimizer_ollama._architecture(ordinary)[1] == 131_072
    huge = {**ordinary, "llama.block_count": 10**9}
    assert optimizer_ollama._architecture(huge)[1] is None
    hybrid = {
        key.replace("llama", "unknown_hybrid"): value for key, value in ordinary.items()
    }
    assert optimizer_ollama._architecture(hybrid)[1] is None


@pytest.mark.parametrize(
    ("arch", "overrides", "per_token", "state_bytes"),
    [
        ("qwen35", {}, 32_768, 52_690_944),
        (
            "qwen35",
            {
                "block_count": 32,
                "nextn_predict_layers": 0,
                "attention.head_count_kv": [0, 0, 0, 4] * 8,
            },
            32_768,
            52_690_944,
        ),
        (
            "qwen3next",
            {"block_count": 48, "nextn_predict_layers": 0},
            49_152,
            79_036_416,
        ),
        (
            "qwen35moe",
            {
                "block_count": 6,
                "attention.recurrent_layers": [True, False, True, False, True, False],
            },
            8_192,
            6_586_368,
        ),
        ("qwen35", {"full_attention_interval": 0}, None, None),
        ("qwen35", {"attention.head_count_kv": [0, 4]}, None, None),
        ("qwen35", {"attention.head_count_kv": [True] * 33}, None, None),
        ("qwen35", {"attention.head_count_kv": 5}, None, None),
        ("qwen35", {"nextn_predict_layers": 33}, None, None),
        ("qwen35", {"attention.recurrent_layers": [False]}, None, None),
        ("qwen35", {"ssm.state_size": 10**9}, None, None),
        ("qwen35", {"ssm.inner_size": 2048}, None, None),
        ("unknown_hybrid", {}, None, None),
    ],
)
def test_hybrid_slope_and_single_sequence_state(
    arch, overrides, per_token, state_bytes
):
    model_info = {
        "block_count": 33,
        "context_length": 262_144,
        "nextn_predict_layers": 1,
        "full_attention_interval": 4,
        "attention.head_count": 16,
        "attention.head_count_kv": 4,
        "attention.key_length": 256,
        "attention.value_length": 256,
        "ssm.conv_kernel": 4,
        "ssm.group_count": 16,
        "ssm.inner_size": 4096,
        "ssm.state_size": 128,
        "ssm.time_step_rank": 32,
        **overrides,
    }
    maximum, estimate, fields = optimizer_ollama._architecture(
        {
            "general.architecture": arch,
            **{f"{arch}.{key}": value for key, value in model_info.items()},
        }
    )
    assert maximum == 262_144
    assert estimate == per_token
    assert fields.get("recurrent_state_bytes") == state_bytes


def test_cache_corrupt_stale_and_bounded(tmp_path, profiles):
    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "measurements.json")
    key = optimizer.measurement_key(hardware, model, runtime, 4096)
    cache.path.write_text("{broken", encoding="utf-8")
    assert cache.get(key) is None
    cache.put(key, measured(4096))
    assert cache.get(key) is not None
    later = datetime.now(UTC) + timedelta(days=optimizer.CACHE_AGE_DAYS + 1)
    assert cache.get(key, now=later) is None
    for index in range(optimizer.MAX_CACHE_ENTRIES + 5):
        cache.put(f"key{index}", measured(4096))
    assert len(cache._read()) == optimizer.MAX_CACHE_ENTRIES


def test_cache_revalidates_run_data_and_effective_context(tmp_path, profiles):
    import json

    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "measurements.json")
    key = optimizer.measurement_key(hardware, model, runtime, 4096)
    cache.put(key, measured(4096))
    data = json.loads(cache.path.read_text(encoding="utf-8"))
    data["entries"][key]["median_decode_tokens_per_second"] = 999999
    cache.path.write_text(json.dumps(data), encoding="utf-8")
    assert cache.get(key).median_decode_tokens_per_second == 40.0
    data["entries"][key]["effective_context"] = 2048
    cache.path.write_text(json.dumps(data), encoding="utf-8")
    assert cache.get(key) is None
    data["entries"][key]["effective_context"] = 4096
    data["entries"][key]["runs"][0]["decode_tokens_per_second"] = -1
    cache.path.write_text(json.dumps(data), encoding="utf-8")
    assert cache.get(key) is None


def test_unknown_probe_and_architecture_are_conservative(profiles):
    hardware, model, _ = profiles
    incomplete = replace(hardware, ram_total_bytes=None, gpus=())
    assert not optimizer.estimate_context(incomplete, model, 4096).safe
    no_available_ram = replace(hardware, ram_available_bytes=None)
    assert not optimizer.estimate_context(no_available_ram, model, 4096).safe
    unknown = replace(
        model,
        parameter_count=None,
        kv_bytes_per_token=None,
        max_context=None,
        quantization=None,
    )
    assert optimizer.context_ladder(unknown) == ()
    assert not optimizer.estimate_context(hardware, unknown, 8192).safe
    assert optimizer.context_ladder(replace(model, max_context=2048)) == (1024, 2048)


def test_benchmark_failure_blocks_higher_context_and_recommendation(tmp_path, profiles):
    hardware, model, runtime = profiles
    attempted = []

    def fail(tag, ctx):
        attempted.append(ctx)
        return optimizer.summarize(
            ctx, (optimizer.Run(False, 1.0, None, None, None, None, None, "OOM"),)
        )

    result = optimizer.optimize(
        hardware, model, runtime, fail, optimizer.MeasurementCache(tmp_path / "c")
    )
    assert attempted == [4096]
    assert result.recommended_context is None
    assert result.confidence == "insufficient evidence"


def test_fresh_benchmark_wrong_context_cannot_authorize_cache(tmp_path, profiles):
    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "c")
    attempted = []

    def wrong(tag, ctx):
        attempted.append(ctx)
        return measured(8192)

    result = optimizer.optimize(hardware, model, runtime, wrong, cache)
    assert attempted == [4096]
    assert result.recommended_context is None
    assert (
        result.measurements[0].error
        == "benchmark evidence or effective context mismatch"
    )
    key = optimizer.measurement_key(hardware, model, runtime, 4096)
    assert cache.get(key) is None


def test_modes_measurements_anomaly_and_override(tmp_path, profiles):
    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "c")

    def bench(tag, ctx):
        return measured(ctx, speed=15.0 if ctx == 16384 else 40.0, slow=True)

    balanced = optimizer.optimize(hardware, model, runtime, bench, cache)
    assert balanced.recommended_context == 8192
    assert balanced.measurements[0].median_total_seconds == 0.5
    long = optimizer.optimize(
        hardware, model, runtime, bench, cache, mode="long-context"
    )
    assert long.recommended_context == 16384
    assert all(m.source == "cache" for m in long.measurements)
    override = optimizer.optimize(
        hardware, model, runtime, bench, cache, override_context=4096
    )
    assert override.recommended_context == 8192
    assert override.selected_context == 4096
    with pytest.raises(ValueError, match="override"):
        optimizer.optimize(
            hardware, model, runtime, bench, cache, override_context=32768
        )


def test_memory_disagreement_and_model_max_are_enforced(tmp_path, profiles):
    hardware, model, runtime = profiles
    gpu_estimate = optimizer.estimate_context(hardware, model, 4096)
    assert gpu_estimate.gpu_fit_estimate is True
    assert gpu_estimate.gpu_budget_bytes == 12 * optimizer.GIB - int(
        optimizer.VRAM_OVERHEAD_GB * optimizer.GIB
    )
    assert not optimizer.estimate_context(hardware, model, 32768).safe
    assert optimizer.estimate_context(hardware, model, 32768).reason == "model maximum"
    tight = replace(hardware, ram_available_bytes=6 * optimizer.GIB)
    calls = []
    result = optimizer.optimize(
        tight,
        model,
        runtime,
        lambda tag, ctx: calls.append(ctx) or measured(ctx),
        optimizer.MeasurementCache(tmp_path / "c"),
    )
    assert not calls
    assert result.recommended_context is None


def test_adapter_parses_truthful_metadata_and_missing_fields(monkeypatch):
    def fake_json(path, **kwargs):
        if path == "/api/version":
            return {"version": "0.34.0"}
        if path == "/api/tags":
            return {"models": [{"name": "m", "digest": "sha256:abc", "size": 123456}]}
        return {
            "details": {"family": "llama", "parameter_size": "7.5B"},
            "model_info": {
                "general.architecture": "llama",
                "llama.context_length": 8192,
                "llama.block_count": 32,
                "llama.attention.head_count_kv": 8,
                "llama.attention.key_length": 128,
            },
        }

    monkeypatch.setattr(optimizer_ollama, "_json", fake_json)
    model, runtime = optimizer_ollama.profile_ollama("m")
    assert model.max_context == 8192
    assert model.kv_bytes_per_token == 2 * 32 * 8 * 256
    assert model.quantization is None
    assert runtime.backend is None
    with pytest.raises(ValueError, match="not found"):
        optimizer_ollama.profile_ollama("missing")


def test_adapter_refuses_unavailable_runtime_and_request_failure(monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("Ollama unavailable")

    monkeypatch.setattr(optimizer_ollama, "_json", unavailable)
    with pytest.raises(RuntimeError, match="unavailable"):
        optimizer_ollama.profile_ollama("m")
    monkeypatch.setattr(
        optimizer_ollama,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timeout")),
    )
    result = optimizer_ollama.benchmark_ollama("m", 4096, timeout_sec=1)
    assert not result.successful
    assert result.error and "timeout" in result.error


def test_no_positive_cache_entry_after_failed_run(tmp_path, profiles):
    hardware, model, runtime = profiles
    cache = optimizer.MeasurementCache(tmp_path / "c")
    failure = optimizer.summarize(
        4096, (optimizer.Run(False, 1, None, None, None, None, None, "refused"),)
    )
    cache.put(optimizer.measurement_key(hardware, model, runtime, 4096), failure)
    assert cache.get(optimizer.measurement_key(hardware, model, runtime, 4096)) is None


def test_effective_context_mismatch_is_failure(monkeypatch):
    run = optimizer.Run(True, 0.5, 0.1, 20, 100.0, 20, 40.0)
    monkeypatch.setattr(optimizer_ollama, "_one_run", lambda *a, **k: run)
    monkeypatch.setattr(
        optimizer_ollama,
        "_json",
        lambda *a, **k: {
            "models": [{"name": "m", "context_length": 2048, "size_vram": 100}]
        },
    )
    result = optimizer_ollama.benchmark_ollama("m", 4096)
    assert not result.successful
    assert result.effective_context == 2048
    assert "did not match" in result.error


@pytest.mark.parametrize("size_vram", [0, 100])
def test_runtime_residency_is_observation_not_backend(monkeypatch, size_vram):
    run = optimizer.Run(True, 0.5, 0.1, 20, 100.0, 20, 40.0)
    monkeypatch.setattr(optimizer_ollama, "_one_run", lambda *a, **k: run)
    monkeypatch.setattr(
        optimizer_ollama,
        "_json",
        lambda *a, **k: {
            "models": [
                {
                    "name": "m",
                    "context_length": 4096,
                    "size_vram": size_vram,
                    "size": 200,
                }
            ]
        },
    )
    result = optimizer_ollama.benchmark_ollama("m", 4096)
    assert result.successful
    assert result.effective_context == 4096
    assert result.resident_vram_bytes == size_vram
    assert result.resident_total_bytes == 200


def test_optimizer_http_rejects_oversized_runtime_json(monkeypatch):
    import io

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        optimizer_ollama,
        "urlopen",
        lambda *a, **k: Response(b"x" * (4 * 1024 * 1024 + 1)),
    )
    with pytest.raises(RuntimeError, match="too large"):
        optimizer_ollama._json("/api/tags")


def test_benchmark_rejects_model_digest_change_before_caching(monkeypatch):
    run = optimizer.Run(True, 0.5, 0.1, 20, 100.0, 20, 40.0)
    monkeypatch.setattr(optimizer_ollama, "_one_run", lambda *a, **k: run)

    def fake_json(path, **kwargs):
        if path == "/api/ps":
            return {
                "models": [{"name": "m", "digest": "b" * 64, "context_length": 4096}]
            }
        return {"models": [{"name": "m", "digest": "b" * 64}]}

    monkeypatch.setattr(optimizer_ollama, "_json", fake_json)
    result = optimizer_ollama.benchmark_ollama(
        "m", 4096, expected_digest="a" * 64
    )
    assert not result.successful
    assert result.error and "digest" in result.error


@pytest.mark.parametrize(
    ("cached", "expected_rate"),
    [(0, 40.0), (30, 10.0), (40, None), (41, None), (True, None), (None, None)],
)
def test_prompt_rate_uses_only_newly_evaluated_tokens(
    monkeypatch, cached, expected_rate
):
    import io
    import json

    final = {
        "response": "done",
        "done": True,
        "prompt_eval_count": 40,
        "prompt_eval_duration": 10**9,
        "eval_count": 10,
        "eval_duration": 10**9,
    }
    if cached is not None:
        final["prompt_eval_cached_count"] = cached
    monkeypatch.setattr(
        optimizer_ollama,
        "urlopen",
        lambda *a, **k: io.BytesIO(json.dumps(final).encode()),
    )
    result = optimizer_ollama._one_run("m", 4096, timeout_sec=1)
    assert result.success
    assert result.prompt_tokens == 40
    assert result.prompt_tokens_per_second == expected_rate
    assert result.prompt_cached_tokens == (
        cached if type(cached) is int and 0 <= cached <= 40 else None
    )


def test_benchmark_distinguishes_thinking_from_first_visible_output(monkeypatch):
    import io

    stream = b'\n'.join((
        b'{"thinking":"reason"}',
        b'{"response":" "}',
        b'{"response":"answer"}',
        b'{"done":true,"prompt_eval_count":7,"eval_count":4,"eval_duration":1000000}',
    ))
    monkeypatch.setattr(optimizer_ollama, "urlopen", lambda *a, **k: io.BytesIO(stream))
    clock = iter([0.0, 0.125, 0.25, 0.375, 0.5, 0.625])
    monkeypatch.setattr(optimizer_ollama.time, "perf_counter", lambda: next(clock))
    run = optimizer_ollama._one_run("m", 4096, timeout_sec=1)
    assert run.success and run.first_token_seconds == 0.125
    assert run.first_visible_seconds == 0.375
    assert optimizer.summarize(4096, (run,) * 3).median_first_visible_seconds == 0.375


def test_benchmark_stream_refuses_oversized_event(monkeypatch):
    import io

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        optimizer_ollama,
        "urlopen",
        lambda *a, **k: Response(b"x" * (64 * 1024 + 1) + b"\n"),
    )
    result = optimizer_ollama._one_run("m", 4096, timeout_sec=1)
    assert not result.success
    assert result.error and "too large" in result.error


def test_windows_hardware_uses_friendly_cpu_name(monkeypatch):
    import os

    if os.name != "nt":
        pytest.skip("Windows registry probe")
    import winreg

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(winreg, "OpenKey", lambda *a: Key())
    monkeypatch.setattr(
        winreg, "QueryValueEx", lambda *a: ("Intel(R) Core(TM) i9-14900HX", 1)
    )
    assert optimizer_ollama._windows_cpu_name() == "Intel(R) Core(TM) i9-14900HX"
