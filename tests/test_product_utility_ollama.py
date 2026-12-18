"""Local Ollama inventory and installed product command boundary tests."""

import io
import json

import pytest

from localai import optimizer, product_cli, product_utility_ollama


def _pc():
    return optimizer.HardwareProfile(
        "Intel i9",
        32,
        32 * optimizer.GIB,
        18 * optimizer.GIB,
        (optimizer.GPU("Example 12 GiB GPU", 12 * optimizer.GIB, 10 * optimizer.GIB),),
        "Windows 11",
    )


def _tag(name="qwen:9b", size=6 * optimizer.GIB):
    return {
        "name": name,
        "digest": "a" * 64,
        "size": size,
        "details": {
            "family": "qwen3",
            "parameter_size": "9B",
            "quantization_level": "Q4_K_M",
        },
    }


def test_quick_report_uses_three_local_calls_and_exact_installed_bytes():
    called = []

    def fetch(path, body=None):
        called.append(path)
        return {
            "/api/version": {"version": "0.34.4"},
            "/api/tags": {"models": [_tag()]},
            "/api/ps": {"models": [{"name": "qwen:9b", "digest": "a" * 64}]},
        }[path]

    report = product_utility_ollama.collect_local_report(
        "qwen:9b", context=8192, fetch=fetch, hardware_probe=_pc
    )
    assert called == ["/api/version", "/api/tags", "/api/ps"]
    assert report["runtime"]["version"] == "0.34.4"
    assert report["models"][0]["weights_bytes"] == 6 * optimizer.GIB
    assert report["models"][0]["loaded"] is True
    assert report["recommendation"]["model"] == "qwen:9b"


@pytest.mark.parametrize("found", [True, False])
def test_configured_enrichment_makes_at_most_one_metadata_call(found):
    calls = []

    def fetch(path, body=None):
        calls.append((path, body))
        return {
            "/api/version": {"version": "0.34.4"},
            "/api/tags": {"models": [_tag("large:latest"), _tag(), _tag()]},
            "/api/ps": {"models": []},
            "/api/show": {"model_info": {"general.architecture": "qwen2"}},
        }[path]

    product_utility_ollama.collect_local_report(
        "qwen:9b" if found else "missing:latest",
        enrich_configured=True,
        fetch=fetch,
        hardware_probe=_pc,
    )
    metadata_calls = [body for path, body in calls if path == "/api/show"]
    assert metadata_calls == ([{"model": "qwen:9b"}] if found else [])


def test_empty_inventory_shows_existing_setup_tier_choice():
    response = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": []},
        "/api/ps": {"models": []},
    }
    report = product_utility_ollama.collect_local_report(
        None, fetch=lambda path, _: response[path], hardware_probe=_pc
    )
    assert report["recommendation"] is None
    assert report["setup_plan"]["model"] == "qwen3.5:9b"
    assert report["setup_plan"]["context"] == 32768
    assert report["setup_plan"]["source"] == "installer tier policy"


def test_setup_tier_uses_installer_one_decimal_vram_rounding():
    from dataclasses import replace

    pc = _pc()
    near_twelve = replace(
        pc, gpus=(optimizer.GPU("Example GPU", 12_878_610_432, None),)
    )
    response = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": []},
        "/api/ps": {"models": []},
    }
    report = product_utility_ollama.collect_local_report(
        None, fetch=lambda path, _: response[path], hardware_probe=lambda: near_twelve
    )
    assert report["setup_plan"]["tier"] == "A"
    assert report["setup_plan"]["model"] == "qwen3.5:9b"


def test_partial_runtime_failure_preserves_installed_inventory_but_unknown_loaded():
    def fetch(path, body=None):
        if path == "/api/ps":
            raise RuntimeError("Ollama /api/ps unavailable")
        return {"models": [_tag()]} if path == "/api/tags" else {"version": "0.34.4"}

    report = product_utility_ollama.collect_local_report(
        None, fetch=fetch, hardware_probe=_pc
    )
    assert report["models"][0]["installed"] is True
    assert report["models"][0]["loaded"] is None
    assert report["runtime"]["loaded_state"] == "Unknown"


@pytest.mark.parametrize("digest", ["a" * 64, "b" * 64])
def test_duplicate_loaded_model_identity_keeps_loaded_state_unknown(digest):
    response = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": [_tag()]},
        "/api/ps": {"models": [
            {"name": "qwen:9b", "digest": digest},
            {"name": "qwen:9b", "digest": "a" * 64},
        ]},
    }

    report = product_utility_ollama.collect_local_report(
        "qwen:9b", fetch=lambda path, _: response[path], hardware_probe=_pc
    )

    assert report["runtime"]["inventory_state"] == "Fresh"
    assert report["models"][0]["installed"] is True
    assert report["models"][0]["loaded"] is None
    assert report["runtime"]["loaded_state"] == "Unknown"
    assert report["runtime"]["errors"] == ["Ollama loaded-model state unavailable"]


def test_oversize_loaded_snapshot_cannot_claim_a_model_is_unloaded():
    loaded = [
        {"name": f"m{i}:latest", "digest": "b" * 64} for i in range(128)
    ]
    loaded.append({"name": "qwen:9b", "digest": "a" * 64})
    response = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": [_tag()]},
        "/api/ps": {"models": loaded},
    }

    report = product_utility_ollama.collect_local_report(
        "qwen:9b", fetch=lambda path, _: response[path], hardware_probe=_pc
    )

    assert report["runtime"]["inventory_state"] == "Fresh"
    assert report["models"][0]["installed"] is True
    assert report["models"][0]["loaded"] is None
    assert report["runtime"]["loaded_state"] == "Unknown"
    assert report["runtime"]["errors"] == ["Ollama loaded-model state unavailable"]


def test_complete_loaded_snapshot_at_limit_remains_fresh():
    loaded = [
        {"name": f"m{i}:latest", "digest": "b" * 64} for i in range(127)
    ]
    loaded.append({"name": "qwen:9b", "digest": "a" * 64})
    response = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": [_tag()]},
        "/api/ps": {"models": loaded},
    }

    report = product_utility_ollama.collect_local_report(
        "qwen:9b", fetch=lambda path, _: response[path], hardware_probe=_pc
    )

    assert report["models"][0]["loaded"] is True
    assert report["runtime"]["loaded_state"] == "Fresh"
    assert report["runtime"]["errors"] == []


def test_malformed_tags_are_skipped_and_enrichment_is_bounded():
    called = []
    rows = [_tag(f"m{i}:latest") for i in range(20)]
    rows += [_tag("bad\nname"), _tag("oversize:latest", size=10**100)]

    def fetch(path, body=None):
        called.append(path)
        if path == "/api/tags":
            return {"models": rows}
        if path == "/api/ps":
            return {"models": []}
        if path == "/api/show":
            return {
                "model_info": {
                    "general.architecture": "llama",
                    "llama.context_length": 32768,
                    "llama.block_count": 32,
                    "llama.attention.head_count_kv": 8,
                    "llama.attention.key_length": 128,
                }
            }
        return {"version": "0.34.4"}

    report = product_utility_ollama.collect_local_report(
        None, enrich=True, fetch=fetch, hardware_probe=_pc
    )
    assert len(report["models"]) == 21
    assert called.count("/api/show") <= 8
    assert all("\n" not in row["model"] for row in report["models"])
    assert (
        next(row for row in report["models"] if row["model"] == "oversize:latest")[
            "verdict"
        ]
        == "Unknown"
    )


def test_enriched_fit_counts_hybrid_state_separately_from_context_cache():
    tag = "qwen3.5:9b"
    responses = {
        "/api/version": {"version": "0.34.4"},
        "/api/tags": {"models": [_tag(tag)]},
        "/api/ps": {"models": []},
        "/api/show": {
            "model_info": {
                "general.architecture": "qwen35",
                "qwen35.block_count": 33,
                "qwen35.nextn_predict_layers": 1,
                "qwen35.full_attention_interval": 4,
                "qwen35.context_length": 262_144,
                "qwen35.attention.head_count_kv": 4,
                "qwen35.attention.key_length": 256,
                "qwen35.attention.value_length": 256,
                "qwen35.ssm.conv_kernel": 4,
                "qwen35.ssm.group_count": 16,
                "qwen35.ssm.inner_size": 4096,
                "qwen35.ssm.state_size": 128,
            }
        },
    }
    report = product_utility_ollama.collect_local_report(
        tag,
        context=65_536,
        enrich_configured=True,
        fetch=lambda path, _: responses[path],
        hardware_probe=_pc,
    )
    model = report["models"][0]
    assert model["kv_bytes"] == 2 * optimizer.GIB
    assert model["recurrent_state_bytes"] == 52_690_944
    assert model["vram_required_bytes"] == 8 * optimizer.GIB + 52_690_944
    assert model["estimated_gpu_context"] > 65_536
    assert model["loaded"] is False
    assert model["measurement"] is None


def test_http_reader_rejects_oversize_and_non_object_json(monkeypatch):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        product_utility_ollama,
        "urlopen",
        lambda *a, **k: Response(
            b"x" * (product_utility_ollama.MAX_RESPONSE_BYTES + 1)
        ),
    )
    with pytest.raises(RuntimeError, match="too large"):
        product_utility_ollama._json("/api/tags")
    monkeypatch.setattr(
        product_utility_ollama, "urlopen", lambda *a, **k: Response(b"[]")
    )
    with pytest.raises(RuntimeError, match="invalid"):
        product_utility_ollama._json("/api/tags")


def test_product_cli_report_is_versioned_json_and_never_downloads(
    monkeypatch, tmp_path, capsys
):
    report = {"schema_version": 1, "hardware": {}, "models": [], "recommendation": None}
    monkeypatch.setattr(
        product_utility_ollama, "collect_local_report", lambda *a, **k: report
    )
    code = product_cli.main(
        [
            "--program-root",
            str(tmp_path / "program"),
            "--data-root",
            str(tmp_path / "data"),
            "utility-report",
            "--json",
        ]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out) == report


def test_cached_only_optimizer_command_does_not_benchmark(
    monkeypatch, tmp_path, capsys
):
    model = optimizer.ModelProfile(
        "qwen:9b",
        "a" * 64,
        "qwen3",
        9_000_000_000,
        "Q4_K_M",
        6 * optimizer.GIB,
        32768,
        65536,
        {"block_count": 32},
    )
    runtime = optimizer.RuntimeProfile("ollama", "0.34.4", None, {})
    monkeypatch.setattr(product_utility_ollama, "profile_hardware", _pc)
    monkeypatch.setattr(
        product_utility_ollama, "profile_ollama", lambda tag: (model, runtime)
    )
    monkeypatch.setattr(
        product_utility_ollama,
        "benchmark_ollama",
        lambda *a, **k: pytest.fail("benchmark ran during cached-only command"),
    )
    code = product_cli.main(
        [
            "--program-root",
            str(tmp_path / "program"),
            "--data-root",
            str(tmp_path / "data"),
            "utility-optimize",
            "--model",
            "qwen:9b",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert output["schema_version"] == 1
    assert output["recommended_context"] is None
    assert output["measurements"] == []
    assert output["selected_context"] is None


def test_optimizer_rejects_invalid_model_before_runtime_call(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        product_utility_ollama,
        "profile_ollama",
        lambda tag: pytest.fail("runtime called for invalid tag"),
    )
    code = product_cli.main(
        [
            "--program-root",
            str(tmp_path / "program"),
            "--data-root",
            str(tmp_path / "data"),
            "utility-optimize",
            "--model",
            "bad\nname",
        ]
    )
    assert code == 2
    assert "invalid model" in capsys.readouterr().err.lower()


def test_partial_explicit_measurement_makes_no_recommendation_or_cache(
    monkeypatch, tmp_path, capsys
):
    model = optimizer.ModelProfile(
        "qwen:9b", "a" * 64, "qwen3", 9_000_000_000, "Q4_K_M",
        6 * optimizer.GIB, 32768, 65536, {"block_count": 32},
    )
    runtime = optimizer.RuntimeProfile("ollama", "0.34.4", None, {})
    monkeypatch.setattr(product_utility_ollama, "profile_hardware", _pc)
    monkeypatch.setattr(
        product_utility_ollama, "profile_ollama", lambda _: (model, runtime)
    )

    def benchmark(_tag, context, **_kwargs):
        if context > 4096:
            return optimizer.Measurement(
                context, False, (), None, None, None, None,
                "2026-09-28T10:00:00+00:00", "interrupted", effective_context=None,
            )
        runs = tuple(
            optimizer.Run(True, 2.0, 0.5, 60, 120.0, 48, 30.0)
            for _ in range(optimizer.RUNS)
        )
        return optimizer.Measurement(
            context, True, runs, 2.0, 0.5, 120.0, 30.0,
            "2026-09-28T10:00:00+00:00", None, effective_context=context,
        )

    monkeypatch.setattr(product_utility_ollama, "benchmark_ollama", benchmark)
    data = tmp_path / "data"
    code = product_cli.main([
        "--program-root", str(tmp_path / "program"), "--data-root", str(data),
        "utility-optimize", "--model", "qwen:9b", "--measure",
    ])
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["recommended_context"] is None
    assert result["confidence"] == "incomplete measurement"
    assert not (data / "State" / "optimizer-measurements-v1.json").exists()


def test_deferred_measurements_commit_in_one_atomic_replace(monkeypatch, tmp_path):
    cache = product_cli._DeferredMeasurementCache(tmp_path / "measurements.json")
    calls = []
    original_replace = optimizer.os.replace

    def counted_replace(source, destination):
        calls.append((source, destination))
        return original_replace(source, destination)

    monkeypatch.setattr(optimizer.os, "replace", counted_replace)
    for context in (4096, 8192):
        runs = tuple(
            optimizer.Run(True, 2.0, 0.5, 60, 120.0, 48, 30.0)
            for _ in range(optimizer.RUNS)
        )
        cache.put(
            f"key-{context}",
            optimizer.Measurement(
                context, True, runs, 2.0, 0.5, 120.0, 30.0,
                "2026-09-28T10:00:00+00:00", None, effective_context=context,
            ),
        )
    cache.commit()
    assert len(calls) == 1
    assert set(cache._read()) == {"key-4096", "key-8192"}
