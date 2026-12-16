from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.request import Request

import pytest

from localai import model_scout, scout_categories
from localai.ops import CommandResult


@pytest.fixture(autouse=True)
def no_live_scout_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # Grouping now performs bounded remote enrichment. Individual reader tests
    # supply real tree fixtures below; no behavior test should reach live HF.
    monkeypatch.setattr(model_scout, "fetch_hf_tree", lambda repo: [])
    monkeypatch.setattr(model_scout, "fetch_hf_config", lambda repo: None)
    monkeypatch.setattr(model_scout, "fetch_littlebit_version", lambda *args: None)


def test_model_scout_parse_and_fit_moe_candidate() -> None:
    candidate = model_scout.parse_model("unsloth/Qwen3.6-35B-A3B-GGUF")
    budget = model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100)

    fitted = model_scout.apply_fit(
        candidate,
        budget,
        downloads=1200,
        age=7,
        modified="2026-06-14T00:00:00Z",
    )
    scored = model_scout.score_candidate(fitted)

    assert scored.name == "Qwen3.6-35B-A3B"
    assert scored.total == 35
    assert scored.active == 3
    assert scored.is_moe
    assert scored.family == "qwen"
    assert scored.verdict == "Tight"
    assert scored.size_gb == 21
    assert "CPU" in scored.fit_why


def test_model_scout_special_purpose_models_are_deprioritized() -> None:
    candidate = model_scout.parse_model("bartowski/Foo-Coder-14B-GGUF")
    fitted = model_scout.apply_fit(
        candidate,
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        downloads=10000,
        age=1,
        modified="2026-06-20T00:00:00Z",
    )

    assert model_scout.score_candidate(fitted).score == -1


def test_model_scout_hf_failures_still_exit_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_fetch_hf_models(author: str) -> list[object]:
        raise OSError(
            "No connection could be made because the target machine actively "
            "refused it. (127.0.0.1:9)"
        )

    log_calls: list[dict[str, object]] = []
    saved_states: list[dict[str, list[str]]] = []

    monkeypatch.setattr(
        model_scout,
        "get_budget",
        lambda timeout_sec, vram_override=None: model_scout.Budget(32, 12, 62.5),
    )
    monkeypatch.setattr(model_scout, "fetch_hf_models", fake_fetch_hf_models)
    monkeypatch.setattr(model_scout, "load_state", lambda: {"prepared": [], "seen": []})
    monkeypatch.setattr(
        model_scout,
        "save_state",
        lambda state: saved_states.append(state),
    )
    monkeypatch.setattr(
        model_scout,
        "write_model_scout_log",
        lambda **kwargs: log_calls.append(kwargs),
    )
    monkeypatch.setattr(model_scout, "write_scout_groups", lambda groups, **kw: None)

    code, lines = model_scout.collect_model_scout_report(
        mode="Scout",
        top_n=3,
        quiet=True,
        now=datetime(2026, 6, 21, 21, 16),
        probe_timeout_sec=5,
    )

    assert code == 0
    assert lines[:4] == [
        "",
        "==== model scout ====  mode: Scout   2026-06-21 21:16",
        "budget: 12GB VRAM | 32GB RAM | 62.5GB free disk",
        "[*] Discovering recent GGUF releases from: unsloth, bartowski, "
        "lmstudio-community, Qwen, ggml-org",
    ]
    assert lines.count(
        "    HF query failed for unsloth : No connection could be made because "
        "the target machine actively refused it. (127.0.0.1:9)"
    ) == 1
    # Grouped output: one section per category, even when HF returned nothing.
    for category in scout_categories.CATEGORIES:
        assert f"[{category.label}]" in lines
    assert lines[-1] == "[done] log: logs\\model-scout-log.md"
    assert saved_states == [{"prepared": [], "seen": []}]
    notes = log_calls[0]["notes"]
    assert isinstance(notes, list)
    assert len(notes) == len(model_scout.AUTHORS)


def test_scout_prints_a_section_per_category_with_curated_top(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        model_scout,
        "get_budget",
        lambda timeout_sec, vram_override=None: model_scout.Budget(32, 12, 100),
    )
    monkeypatch.setattr(model_scout, "discover_candidates", lambda **kwargs: [])
    monkeypatch.setattr(model_scout, "load_state", lambda: {"prepared": [], "seen": []})
    monkeypatch.setattr(model_scout, "save_state", lambda state: None)
    monkeypatch.setattr(model_scout, "write_model_scout_log", lambda **kwargs: None)
    written: dict[str, object] = {}
    monkeypatch.setattr(
        model_scout,
        "write_scout_groups",
        lambda groups, **kw: written.update(groups=groups),
    )

    code, lines = model_scout.collect_model_scout_report(
        mode="Scout", now=datetime(2026, 7, 8, 12, 0), probe_timeout_sec=5
    )

    assert code == 0
    # Chat shows its curated seed as the top pick.
    assert any("TOP" in line and "9b-32k" in line for line in lines)
    # Voice has no candidates and surfaces the honest note.
    voice_at = lines.index("[Voice]")
    assert any("(none)" in line for line in lines[voice_at : voice_at + 2])
    assert written["groups"]  # cache handed to the writer


def test_scout_lists_models_excluded_by_the_memory_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    huge = _built("Qwen/Qwen3.5-43B-GGUF", downloads=5000, age_days=5)
    monkeypatch.setattr(
        model_scout,
        "get_budget",
        lambda timeout_sec, vram_override=None: model_scout.Budget(32, 12, 100),
    )
    monkeypatch.setattr(model_scout, "discover_candidates", lambda **kwargs: [huge])
    monkeypatch.setattr(model_scout, "load_state", lambda: {"prepared": [], "seen": []})
    monkeypatch.setattr(model_scout, "save_state", lambda state: None)
    monkeypatch.setattr(model_scout, "write_model_scout_log", lambda **kwargs: None)
    monkeypatch.setattr(model_scout, "write_scout_groups", lambda groups, **kw: None)

    _code, lines = model_scout.collect_model_scout_report(
        mode="Scout", now=datetime(2026, 7, 8, 12, 0), probe_timeout_sec=5
    )

    assert any("excluded" in line.lower() and "43B" in line for line in lines)


def test_scout_command_alias_is_registered() -> None:
    from localai import cli

    names = {
        info.name or info.callback.__name__.replace("_", "-")
        for info in cli.app.registered_commands
        if info.callback
    }
    assert "scout" in names  # brief calls it `localai scout`
    assert "model-scout" in names  # original name kept for parity


# ------------------------------------ VRAM budget honesty (audit finding 4)


def test_get_vram_gb_is_none_when_nvidia_smi_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A friend's AMD/CPU box has no nvidia-smi. The old code returned a false 12
    # here and recommended 9B models that cannot run.
    result = model_scout.CommandResult(("nvidia-smi",), 1, "", "not found\n")
    monkeypatch.setattr(model_scout, "run_command", lambda *a, **k: result)

    assert model_scout.get_vram_gb(timeout_sec=5) is None


def test_get_vram_gb_is_none_on_unparseable_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = model_scout.CommandResult(("nvidia-smi",), 0, "N/A\n", "")
    monkeypatch.setattr(model_scout, "run_command", lambda *a, **k: result)

    assert model_scout.get_vram_gb(timeout_sec=5) is None


def test_get_vram_gb_parses_and_rounds_to_one_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 16376 MiB -> 16.0 (the rounding contract that keeps a nominal-16 GB card in
    # tier S rather than dropping to A; audit finding 15).
    result = model_scout.CommandResult(("nvidia-smi",), 0, "16376\n", "")
    monkeypatch.setattr(model_scout, "run_command", lambda *a, **k: result)

    assert model_scout.get_vram_gb(timeout_sec=5) == 16.0


def test_get_budget_treats_missing_vram_as_zero_not_twelve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_scout, "get_vram_gb", lambda *, timeout_sec: None)
    monkeypatch.setattr(model_scout, "get_ram_gb", lambda *, timeout_sec: 32.0)

    budget = model_scout.get_budget(timeout_sec=5)

    assert budget.vram_gb == 0.0  # -> CPU tier, honest, not a phantom 12 GB card


def test_get_budget_uses_vram_override_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The installer passes the vetted tier budget; get_budget must trust it and
    # not probe (works even where nvidia-smi would report a different number).
    def _boom(*, timeout_sec: int) -> float:
        raise AssertionError("get_vram_gb must not be called when overridden")

    monkeypatch.setattr(model_scout, "get_vram_gb", _boom)
    monkeypatch.setattr(model_scout, "get_ram_gb", lambda *, timeout_sec: 32.0)

    budget = model_scout.get_budget(timeout_sec=5, vram_override=6.0)

    assert budget.vram_gb == 6.0


def test_scout_command_exposes_vram_gb_flag() -> None:
    import inspect

    from localai import cli

    scout = next(
        info.callback
        for info in cli.app.registered_commands
        if info.callback and info.name == "scout"
    )
    assert "vram_gb" in inspect.signature(scout).parameters


# --------------------------------------------- prepare at a category's context


def test_grounded_modelfile_bakes_given_ctx() -> None:
    candidate = model_scout.parse_model("Qwen/Qwen3.5-9B-GGUF")
    content = model_scout.grounded_modelfile(
        "Qwen/Qwen3.5-9B-GGUF",
        "Q4_K_M",
        candidate,
        now=datetime(2026, 7, 8),
        num_ctx=32768,
    )
    assert "PARAMETER num_ctx 32768" in content
    assert "PARAMETER num_ctx 8192" not in content


def test_grounded_modelfile_defaults_to_8k() -> None:
    candidate = model_scout.parse_model("Qwen/Qwen3.5-9B-GGUF")
    content = model_scout.grounded_modelfile(
        "Qwen/Qwen3.5-9B-GGUF", "Q4_K_M", candidate, now=datetime(2026, 7, 8)
    )
    assert "PARAMETER num_ctx 8192" in content


def test_grounded_model_name_encodes_nondefault_ctx() -> None:
    candidate = model_scout.parse_model("Qwen/Qwen3.5-9B-GGUF")
    # Constraint #2: warm/UI key num_ctx off the "-NNk" suffix, so a model
    # prepared at 32k must carry it in the name or the first chat reloads.
    assert model_scout.grounded_model_name(candidate, num_ctx=32768).endswith("-32k")
    assert model_scout.grounded_model_name(candidate, num_ctx=16384).endswith("-16k")
    # 8k is the default and stays unsuffixed (keeps existing tags stable).
    assert not model_scout.grounded_model_name(candidate, num_ctx=8192).endswith("k")


def _stub_selected_metadata(monkeypatch: pytest.MonkeyPatch, quant: str | None) -> None:
    tree = [{"path": f"model-{quant}.gguf"}] if quant else []
    monkeypatch.setattr(model_scout, "fetch_hf_tree", lambda repo: tree)
    monkeypatch.setattr(model_scout, "fetch_hf_config", lambda repo: None)


def test_prepare_pick_threads_num_ctx_to_modelfile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pick = _eligible_candidate()
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    _stub_selected_metadata(monkeypatch, "Q4_K_M")
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.setattr(
        model_scout, "urlopen", lambda *args, **kwargs: BytesIO(b'{"models": []}')
    )
    monkeypatch.setattr(model_scout, "baseline_model", lambda: "qwen-base")
    monkeypatch.setattr(model_scout, "model_present", lambda model, **kwargs: False)
    monkeypatch.setattr(model_scout, "stop_model", lambda model, **kwargs: None)
    created: list[str] = []

    def fake_run_ollama(args: list[str], **kwargs: object) -> CommandResult:
        if args and args[0] == "create":
            created.append(args[1])
        return CommandResult(("ollama", *args), 0, "", "")

    monkeypatch.setattr(model_scout, "run_ollama", fake_run_ollama)
    monkeypatch.setattr(
        model_scout,
        "measure_speed",
        lambda model, **kwargs: model_scout.BenchResult(40.0, 300, "100% GPU"),
    )

    code = model_scout.prepare_pick(
        pick,
        budget=model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        state={"prepared": [], "seen": []},
        say=lambda _line: None,
        log=[],
        no_pull=False,
        stream=False,
        now=datetime(2026, 7, 8, 12, 0),
        probe_timeout_sec=5,
        num_ctx=32768,
    )

    assert code == 0
    assert created == ["qwen3.7-30b-a3b-grounded-32k"]
    modelfile = tmp_path / "scout-qwen3.7-30b-a3b.Modelfile"
    assert "PARAMETER num_ctx 32768" in modelfile.read_text(encoding="ascii")


def test_prepare_mode_threads_category_ctx(monkeypatch: pytest.MonkeyPatch) -> None:
    coder = _built("bartowski/Qwen2.5-Coder-14B-GGUF", downloads=9000, age_days=3)
    monkeypatch.setattr(
        model_scout,
        "get_budget",
        lambda timeout_sec, vram_override=None: model_scout.Budget(32, 12, 100),
    )
    monkeypatch.setattr(model_scout, "discover_candidates", lambda **kwargs: [coder])
    monkeypatch.setattr(model_scout, "load_state", lambda: {"prepared": [], "seen": []})
    monkeypatch.setattr(model_scout, "save_state", lambda state: None)
    monkeypatch.setattr(model_scout, "write_model_scout_log", lambda **kwargs: None)
    monkeypatch.setattr(model_scout, "write_scout_groups", lambda groups, **kw: None)
    captured: dict[str, object] = {}

    def fake_prepare(pick: model_scout.Candidate, **kwargs: object) -> int:
        captured["num_ctx"] = kwargs.get("num_ctx")
        captured["pick"] = pick.name
        return 0

    monkeypatch.setattr(model_scout, "prepare_pick", fake_prepare)

    code, _lines = model_scout.collect_model_scout_report(
        mode="Prepare",
        category="coding",
        now=datetime(2026, 7, 8, 12, 0),
        probe_timeout_sec=5,
    )

    assert code == 0
    assert captured["num_ctx"] == 32768  # coding category's target_ctx
    assert "Coder" in str(captured["pick"])


def test_model_scout_promote_stays_gated() -> None:
    assert model_scout.collect_model_scout_report(mode="Promote") == (
        2,
        ["localai model-scout --mode Promote is not ported to Python yet."],
    )


def _eligible_candidate() -> model_scout.Candidate:
    return model_scout.Candidate(
        id="unsloth/Qwen3.7-30B-A3B-GGUF",
        author="unsloth",
        name="Qwen3.7-30B-A3B",
        total=30,
        active=3,
        is_moe=True,
        kind="general",
        reasoning=False,
        family="qwen",
        parse_warning=None,
        downloads=5000,
        age_days=5,
        modified="2026-07-01T00:00:00Z",
        verdict="Good",
        size_gb=18.0,
        fit_why="MoE ~3B active = fast even with CPU offload",
        score=200,
    )


def test_collect_prepare_no_pull_streams_lines_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        model_scout,
        "get_budget",
        lambda timeout_sec, vram_override=None: model_scout.Budget(32, 12, 100),
    )
    monkeypatch.setattr(
        model_scout,
        "discover_candidates",
        lambda **kwargs: [_eligible_candidate()],
    )
    monkeypatch.setattr(model_scout, "load_state", lambda: {"prepared": [], "seen": []})
    monkeypatch.setattr(model_scout, "save_state", lambda state: None)
    monkeypatch.setattr(
        model_scout,
        "write_model_scout_log",
        lambda **kwargs: log_calls.append(kwargs),
    )
    monkeypatch.setattr(model_scout, "write_scout_groups", lambda groups, **kw: None)
    _stub_selected_metadata(monkeypatch, "UD-Q4_K_XL")

    echoed: list[str] = []
    code, lines = model_scout.collect_model_scout_report(
        mode="Prepare",
        no_pull=True,
        echo=echoed.append,
        now=datetime(2026, 7, 5, 12, 0),
        probe_timeout_sec=5,
    )

    assert code == 0
    assert echoed == lines
    assert "[+] Quant chosen for 12GB VRAM: UD-Q4_K_XL" in lines
    assert "    (--no-pull: skipping the actual download)" in lines
    assert log_calls[0]["mode"] == "Prepare"
    assert log_calls[0]["prepare_lines"] == []


def test_prepare_pick_skips_pull_when_disk_is_low() -> None:
    said: list[str] = []
    logged: list[str] = []

    code = model_scout.prepare_pick(
        _eligible_candidate(),  # ~18GB pick needs 30GB free
        budget=model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=20),
        state={"prepared": [], "seen": []},
        say=said.append,
        log=logged,
        no_pull=False,
        stream=False,
        now=datetime(2026, 7, 5, 12, 0),
        probe_timeout_sec=5,
    )

    assert code == 0
    assert said[0].startswith("[!] Low disk (need ~30GB, have 20GB)")
    assert logged == ["- SKIPPED pull (low disk): unsloth/Qwen3.7-30B-A3B-GGUF"]


@pytest.mark.parametrize(
    "override",
    [
        {"done": False},
        {"model": "different-model:latest"},
        {"eval_count": True},
        {"eval_count": 129},
        {"eval_duration": "800000000"},
        {"eval_duration": 0},
    ],
)
def test_scout_benchmark_rejects_unqualified_metrics(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, object],
) -> None:
    payload = {
        "model": "bench:latest", "done": True,
        "eval_count": 48, "eval_duration": 800_000_000,
        **override,
    }
    monkeypatch.setattr(
        model_scout, "urlopen",
        lambda *a, **kw: BytesIO(json.dumps(payload).encode()),
    )
    monkeypatch.setattr(
        model_scout, "run_ollama",
        lambda *a, **kw: pytest.fail("invalid sample reached processor inspection"),
    )

    result = model_scout.measure_speed("bench")

    assert result.error
    assert result.tps == 0
    assert result.tokens == 0


def test_scout_benchmark_only_uses_the_requested_model_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "model": "bench:latest", "done": True,
        "eval_count": 48, "eval_duration": 800_000_000,
        "prompt_eval_count": 27,
    }
    requested = []

    def open_sample(request, **kwargs):
        if request.full_url.endswith("/api/ps"):
            return BytesIO(json.dumps({"models": [
                {"name": "bench-other:latest", "context_length": 8192},
                {"name": "bench:latest", "model": "bench", "context_length": 4096},
            ]}).encode())
        requested.append(json.loads(request.data))
        return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(model_scout, "urlopen", open_sample)
    listing = "bench:latest abc 4GB 100% GPU\nbench-other:latest def 4GB 100% CPU"
    monkeypatch.setattr(
        model_scout, "run_ollama",
        lambda args, **kw: CommandResult(tuple(args), 0, listing, ""),
    )

    result = model_scout.measure_speed("bench")

    assert result == model_scout.BenchResult(
        60, 48, "100% GPU", loaded_context=4096, prompt_tokens=27,
    )
    assert requested[0]["options"] == {"num_ctx": 8192, "num_predict": 128}


@pytest.mark.parametrize(
    "rows",
    [
        [{"name": "bench-other:latest", "context_length": 4096}],
        [{"name": "bench:latest", "model": "other", "context_length": 4096}],
        [{"name": "bench:latest", "context_length": True}],
        [{"name": "bench:latest", "context_length": "4096"}],
        [{"name": "bench", "context_length": 4096},
         {"name": "bench:latest", "context_length": 8192}],
        None,
    ],
)
def test_scout_does_not_infer_unsupplied_loaded_context(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]] | None,
) -> None:
    reply = {
        "model": "bench", "done": True,
        "eval_count": 48, "eval_duration": 800_000_000,
        "prompt_eval_count": True,
    }

    def open_sample(request, **kwargs):
        if request.full_url.endswith("/api/ps"):
            if rows is None:
                raise TimeoutError
            return BytesIO(json.dumps({"models": rows}).encode())
        return BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(model_scout, "urlopen", open_sample)
    monkeypatch.setattr(
        model_scout, "run_ollama",
        lambda args, **kw: CommandResult(tuple(args), 0, "", ""),
    )

    result = model_scout.measure_speed("bench")

    assert result.error is None
    assert result.tps == 60
    assert result.loaded_context is None
    assert result.prompt_tokens is None


def test_scout_benchmark_bounds_the_response_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OversizedResponse(BytesIO):
        def read(self, size=-1):
            assert size == model_scout.MAX_BENCHMARK_RESPONSE_BYTES + 1
            return b" " * size

    monkeypatch.setattr(model_scout, "urlopen", lambda *a, **kw: OversizedResponse())

    result = model_scout.measure_speed("bench")

    assert result.error and "exceeded the limit" in result.error


def test_scout_only_benchmarks_an_exact_installed_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = "NAME ID SIZE MODIFIED\nbench-other:latest def 4GB yesterday"
    monkeypatch.setattr(
        model_scout, "run_ollama",
        lambda args, **kw: CommandResult(tuple(args), 0, listing, ""),
    )

    assert not model_scout.model_present("bench")
    assert model_scout.model_present("bench-other")


@pytest.mark.parametrize(
    ("inventories", "host", "expected_samples", "deferred_reason"),
    [
        ([[], []], None, 2, ""),
        ([[], []], "http://localhost:11434", 2, ""),
        ([[{"name": "qwen-base:latest"}]], None, 0, "already has a model loaded"),
        ([None], None, 0, "could not verify"),
        ([{}], None, 0, "could not verify"),
        ([[], [{"name": "qwen3.7-30b-a3b-grounded:latest"}]], None, 1,
         "already has a model loaded"),
        ([], "http://remote.invalid:11434", 0, "OLLAMA_HOST"),
        ([], "http://", 0, "OLLAMA_HOST"),
    ],
)
def test_prepare_pick_pulls_grounds_benchmarks_and_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    inventories: list[object],
    host: str | None,
    expected_samples: int,
    deferred_reason: str,
) -> None:
    pick = _eligible_candidate()
    state: dict[str, list[str]] = {"prepared": [], "seen": []}
    said: list[str] = []
    logged: list[str] = []
    calls: list[tuple[str, tuple[str, ...]]] = []

    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    _stub_selected_metadata(monkeypatch, "Q4_K_M")
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    if host is not None:
        monkeypatch.setenv("OLLAMA_HOST", host)
    inventory = iter(inventories)

    def read_inventory(request: Request, *, timeout: float) -> BytesIO:
        assert request.full_url == "http://localhost:11434/api/ps"
        assert timeout == 5
        calls.append(("inventory", ()))
        rows = next(inventory)
        if rows is None:
            raise TimeoutError
        return BytesIO(json.dumps({"models": rows}).encode())

    monkeypatch.setattr(model_scout, "urlopen", read_inventory)
    monkeypatch.setattr(model_scout, "baseline_model", lambda: "qwen-base")
    monkeypatch.setattr(
        model_scout, "model_present", lambda model, **kwargs: model == "qwen-base"
    )
    monkeypatch.setattr(
        model_scout,
        "stop_model",
        lambda model, **kwargs: calls.append(("stop", (model,))),
    )

    def fake_run_ollama(args: list[str], **kwargs: object) -> CommandResult:
        calls.append(("ollama", tuple(args)))
        return CommandResult(("ollama", *args), 0, "", "")

    monkeypatch.setattr(model_scout, "run_ollama", fake_run_ollama)
    benches = {
        "qwen3.7-30b-a3b-grounded": model_scout.BenchResult(
            45.2, 128, "100% GPU", loaded_context=4096, prompt_tokens=27,
        ),
        "qwen-base": model_scout.BenchResult(
            39.0, 128, "100% GPU", loaded_context=8192, prompt_tokens=29,
        ),
    }
    def measure_speed(model: str, **kwargs: object) -> model_scout.BenchResult:
        calls.append(("sample", (model,)))
        return benches[model]

    monkeypatch.setattr(model_scout, "measure_speed", measure_speed)

    code = model_scout.prepare_pick(
        pick,
        budget=model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        state=state,
        say=said.append,
        log=logged,
        no_pull=False,
        stream=False,
        now=datetime(2026, 7, 5, 12, 0),
        probe_timeout_sec=5,
    )

    assert code == 0
    assert state["prepared"] == [pick.id]
    assert ("ollama", ("pull", "hf.co/unsloth/Qwen3.7-30B-A3B-GGUF:Q4_K_M")) in calls
    create = next(
        args for kind, args in calls if kind == "ollama" and args[0] == "create"
    )
    assert create[1] == "qwen3.7-30b-a3b-grounded"
    modelfile = tmp_path / "scout-qwen3.7-30b-a3b.Modelfile"
    assert modelfile.exists()
    content = modelfile.read_text(encoding="ascii")
    assert content.startswith("FROM hf.co/unsloth/Qwen3.7-30B-A3B-GGUF:Q4_K_M")
    assert "PARAMETER num_ctx 8192" in content
    assert "PARAMETER top_k 20" in content  # qwen sampling
    assert "TEMPLATE" in content  # qwen chat template
    assert 'SYSTEM """You are a precise, grounded assistant.' in content
    sample_order = ["qwen3.7-30b-a3b-grounded", "qwen-base"][:expected_samples]
    expected_bench_calls = []
    for index in range(len(inventories)):
        expected_bench_calls.append(("inventory", ()))
        if index < expected_samples:
            expected_bench_calls.extend([
                ("sample", (sample_order[index],)), ("stop", (sample_order[index],)),
            ])
    assert [call for call in calls if call[0] != "ollama"] == expected_bench_calls
    assert logged[0] == (
        "- PREPARED: qwen3.7-30b-a3b-grounded  "
        "FROM hf.co/unsloth/Qwen3.7-30B-A3B-GGUF:Q4_K_M"
    )
    assert any(
        line.startswith("[OK] Prepared qwen3.7-30b-a3b-grounded") for line in said
    )
    if deferred_reason:
        assert any("deferred" in line and deferred_reason in line for line in logged)
    if expected_samples == 0:
        assert not any("decode tok/s" in line for line in logged)
        return
    assert any("requested 8192-token context" in line for line in logged)
    assert any("loaded context after the sample was 4096 tokens" in line
               and "27 prompt tokens" in line for line in logged)
    if expected_samples == 2:
        assert any("loaded context after the sample was 8192 tokens" in line
                   and "29 prompt tokens" in line for line in logged)
        assert any("qwen-base sampled 39 decode tok/s" in line for line in logged)


def test_prepare_pick_reports_pull_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    said: list[str] = []
    logged: list[str] = []
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    _stub_selected_metadata(monkeypatch, None)
    monkeypatch.setattr(
        model_scout,
        "run_ollama",
        lambda args, **kwargs: CommandResult(
            ("ollama", *args), 1, "", "pull model manifest: file does not exist"
        ),
    )

    code = model_scout.prepare_pick(
        _eligible_candidate(),
        budget=model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        state={"prepared": [], "seen": []},
        say=said.append,
        log=logged,
        no_pull=False,
        stream=False,
        now=datetime(2026, 7, 5, 12, 0),
        probe_timeout_sec=5,
    )

    assert code == 1
    assert "[+] Quant chosen for 12GB VRAM: Q4_K_M" in said  # fallback quant
    assert logged == [
        "- PREPARE FAILED: unsloth/Qwen3.7-30B-A3B-GGUF - "
        "pull model manifest: file does not exist"
    ]


def test_pull_with_retry_recovers_from_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = iter(
        [
            CommandResult(("ollama", "pull"), 1, "", "context deadline exceeded"),
            CommandResult(("ollama", "pull"), 1, "", "context deadline exceeded"),
            CommandResult(("ollama", "pull"), 0, "", ""),
        ]
    )
    calls: list[list[str]] = []

    def fake_run_ollama(args: list[str], **kwargs: object) -> CommandResult:
        calls.append(args)
        return next(results)

    monkeypatch.setattr(model_scout, "run_ollama", fake_run_ollama)
    said: list[str] = []

    result = model_scout.pull_with_retry(
        "unsloth/Foo-GGUF", "Q4_K_M", stream=True, say=said.append
    )

    assert result.code == 0
    assert len(calls) == 3  # failed twice, third succeeded
    assert sum("retrying" in line for line in said) == 2


def test_pull_with_retry_gives_up_after_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def always_fail(args: list[str], **kwargs: object) -> CommandResult:
        return CommandResult(tuple(args), 1, "", "context deadline exceeded")

    monkeypatch.setattr(model_scout, "run_ollama", always_fail)
    calls = 0

    def counting(args: list[str], **kwargs: object) -> CommandResult:
        nonlocal calls
        calls += 1
        return CommandResult(tuple(args), 1, "", "context deadline exceeded")

    monkeypatch.setattr(model_scout, "run_ollama", counting)

    result = model_scout.pull_with_retry(
        "unsloth/Foo-GGUF", "Q4_K_M", stream=True, say=lambda _line: None, attempts=4
    )

    assert result.code == 1
    assert calls == 4  # one initial + three retries, then gives up


def test_best_quant_prefers_q4_k_m(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = [
        {"path": "model-IQ4_XS.gguf"},
        {"path": "model-Q4_K_M.gguf"},
        {"path": "README.md"},
    ]
    monkeypatch.setattr(model_scout, "fetch_hf_tree", lambda repo: tree)
    assert model_scout.best_quant("x/y") == "Q4_K_M"


def test_best_quant_falls_back_to_first_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = [{"path": "model-Q8_0.gguf"}, {"path": "model-Q5_K_M.gguf"}]
    monkeypatch.setattr(model_scout, "fetch_hf_tree", lambda repo: tree)
    assert model_scout.best_quant("x/y") == "Q8_0"


def test_best_quant_is_none_when_the_api_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(repo: str) -> list[object]:
        raise OSError("HF down")

    monkeypatch.setattr(model_scout, "fetch_hf_tree", boom)
    assert model_scout.best_quant("x/y") is None


def test_baseline_model_reads_compose_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "      - DEFAULT_MODELS=my-daily-driver:latest\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    assert model_scout.baseline_model() == "my-daily-driver:latest"


def test_baseline_model_falls_back_without_compose(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    assert model_scout.baseline_model() == model_scout.FALLBACK_BASELINE


def test_model_scout_ram_probe_uses_native_total_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        model_scout,
        "get_total_physical_memory_bytes",
        lambda: 32 * 1024**3,
    )

    assert model_scout.get_ram_gb(timeout_sec=1) == 32


def test_model_scout_ram_probe_falls_back_to_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_scout, "get_total_physical_memory_bytes", lambda: None)

    assert model_scout.get_ram_gb(timeout_sec=1) == 0


# ---------------------------------------------------------------- KV/VRAM math


def test_kv_gb_per_1k_buckets_by_total_params() -> None:
    # GQA KV grows with layer count, which tracks total params. Bucket edges are
    # inclusive on the upper bound.
    assert model_scout.kv_gb_per_1k(4) == 0.11
    assert model_scout.kv_gb_per_1k(4.5) == 0.16
    assert model_scout.kv_gb_per_1k(14) == 0.16
    assert model_scout.kv_gb_per_1k(15) == 0.20
    assert model_scout.kv_gb_per_1k(32) == 0.20
    assert model_scout.kv_gb_per_1k(70) == 0.26


def test_estimate_kv_gb_scales_with_ctx_parallel_and_dtype() -> None:
    # 9B at 32k, one slot, f16: 0.16 GB/1k * 32 * 1 * 1.0 = 5.12 GB.
    assert model_scout.estimate_kv_gb(9, ctx=32768, parallel=1, kv_factor=1.0) == 5.12
    # A second parallel slot doubles the reservation.
    assert model_scout.estimate_kv_gb(9, ctx=32768, parallel=2, kv_factor=1.0) == 10.24
    # q8_0 cache halves it.
    assert model_scout.estimate_kv_gb(9, ctx=32768, parallel=1, kv_factor=0.5) == 2.56
    # Context scales linearly: half the ctx, half the KV.
    assert model_scout.estimate_kv_gb(9, ctx=16384, parallel=1, kv_factor=1.0) == 2.56


def test_read_num_parallel_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_NUM_PARALLEL", raising=False)
    assert model_scout.read_num_parallel() == 1  # ollama default on this box
    monkeypatch.setenv("OLLAMA_NUM_PARALLEL", "4")
    assert model_scout.read_num_parallel() == 4
    monkeypatch.setenv("OLLAMA_NUM_PARALLEL", "garbage")
    assert model_scout.read_num_parallel() == 1


def test_read_kv_factor_maps_cache_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
    assert model_scout.read_kv_factor() == 1.0  # conservative f16 default
    monkeypatch.setenv("OLLAMA_KV_CACHE_TYPE", "q8_0")
    assert model_scout.read_kv_factor() == 0.5
    monkeypatch.setenv("OLLAMA_KV_CACHE_TYPE", "q4_0")
    assert model_scout.read_kv_factor() == 0.25
    monkeypatch.setenv("OLLAMA_KV_CACHE_TYPE", "f16")
    assert model_scout.read_kv_factor() == 1.0


def _dense_9b() -> model_scout.Candidate:
    return model_scout.parse_model("Qwen/Qwen3.5-9B-GGUF")


def test_category_fit_daily_driver_good_at_q8_32k() -> None:
    # The reference box: qwen3.5:9b q4 @32k on 12GB VRAM with q8_0 KV cache is
    # the known-good daily driver. weights 5.4 + KV 2.56 + 1.5 overhead = 9.46.
    fit = model_scout.category_fit(
        _dense_9b(),
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        ctx=32768,
        parallel=1,
        kv_factor=0.5,
    )
    assert fit.verdict == "Good"
    assert fit.weights_gb == 5.4
    assert fit.kv_gb == 2.56
    assert "32k" in fit.why


def test_category_fit_num_parallel_two_demotes_from_good() -> None:
    # NUM_PARALLEL=2 doubles KV (2.56 -> 5.12); demand 10.52 > 10.5 usable VRAM.
    fit = model_scout.category_fit(
        _dense_9b(),
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        ctx=32768,
        parallel=2,
        kv_factor=0.5,
    )
    assert fit.verdict != "Good"


def test_category_fit_f16_default_is_conservative_but_not_rejected() -> None:
    # With the conservative f16 default the daily driver sits at the boundary:
    # at-worst Tight (spills a little), never TooBig/Poor.
    fit = model_scout.category_fit(
        _dense_9b(),
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        ctx=32768,
        parallel=1,
        kv_factor=1.0,
    )
    assert fit.verdict in {"Good", "OK", "Tight"}


def test_category_fit_moe_rejected_when_weights_exceed_ram() -> None:
    # An 80B-A3B MoE has ~48GB of weights that must live in RAM+VRAM; on a 32GB
    # box it cannot load, MoE speed notwithstanding. (Regression: the MoE branch
    # must not bypass the RAM ceiling.)
    huge = model_scout.parse_model("unsloth/Qwen3-Next-80B-A3B-GGUF")
    assert huge.is_moe and huge.total == 80
    fit = model_scout.category_fit(
        huge,
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=200),
        ctx=8192,
        parallel=1,
        kv_factor=0.5,
    )
    assert fit.verdict == "TooBig"


def test_category_fit_moe_reports_vram_spill_when_weights_fit_ram() -> None:
    # Active experts affect compute, but all ~21GB of weights must be resident.
    moe = model_scout.parse_model("unsloth/Qwen3.6-35B-A3B-GGUF")
    fit = model_scout.category_fit(
        moe,
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=200),
        ctx=8192,
        parallel=1,
        kv_factor=0.5,
    )
    assert fit.verdict == "Tight"
    assert "CPU" in fit.why


def test_flat_fit_moe_never_calls_cpu_offload_a_good_fit() -> None:
    moe = model_scout.parse_model("unsloth/Qwen3.6-35B-A3B-GGUF")
    verdict, _, why = model_scout.fit_candidate(
        moe, model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=200)
    )
    assert verdict == "Tight"
    assert "CPU" in why


def test_category_fit_reports_ctx_in_why_and_kv() -> None:
    fit = model_scout.category_fit(
        _dense_9b(),
        model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100),
        ctx=8192,
        parallel=1,
        kv_factor=1.0,
    )
    # 8k KV for 9B f16 = 0.16*8 = 1.28 GB; must be surfaced honestly.
    assert fit.kv_gb == 1.28
    assert "8k" in fit.why


# ------------------------------------------------------- per-category scoring


def _built(model_id: str, **overrides: object) -> model_scout.Candidate:
    """A parsed candidate with downloads/age/family filled in for scoring."""
    base = model_scout.parse_model(model_id)
    defaults: dict[str, object] = {"downloads": 5000, "age_days": 10}
    return replace(base, **{**defaults, **overrides})


def _cat(category_id: str) -> scout_categories.Category:
    category = scout_categories.category_by_id(category_id)
    assert category is not None
    return category


_GOOD = model_scout.FitEstimate("Good", 8.4, 2.0, "fits")


def test_coder_model_gated_out_of_chat_but_eligible_for_coding() -> None:
    coder = _built("bartowski/Qwen2.5-Coder-14B-GGUF")
    assert coder.kind == "coder"
    assert not model_scout.candidate_eligible_for(coder, _cat("chat"))
    assert model_scout.candidate_eligible_for(coder, _cat("coding"))


def test_general_model_eligible_for_chat() -> None:
    general = _built("Qwen/Qwen3.5-9B-GGUF")
    assert general.kind == "general"
    assert model_scout.candidate_eligible_for(general, _cat("chat"))


def test_coder_kind_match_beats_general_in_coding() -> None:
    coding = _cat("coding")
    coder = _built("bartowski/Qwen2.5-Coder-14B-GGUF")
    general = _built("Qwen/Qwen3.5-14B-GGUF")
    assert general.kind == "general"
    coder_score = model_scout.score_for_category(coder, coding, _GOOD)
    general_score = model_scout.score_for_category(general, coding, _GOOD)
    assert coder_score > general_score


def test_web_nav_prefers_small_fast_over_big_thinker() -> None:
    web = _cat("web-nav")
    fast = _built("Qwen/Qwen3.5-4B-GGUF")
    thinker = _built("Qwen/Qwen3.5-14B-Thinking-GGUF")
    assert not fast.reasoning
    assert thinker.reasoning
    fast_score = model_scout.score_for_category(
        fast, web, model_scout.FitEstimate("Good", 2.4, 1.0, "fits")
    )
    thinker_score = model_scout.score_for_category(
        thinker, web, model_scout.FitEstimate("Good", 8.4, 2.0, "fits")
    )
    assert fast_score > thinker_score


def test_reasoning_helps_chat() -> None:
    chat = _cat("chat")
    thinker = _built("Qwen/Qwen3.5-9B-Thinking-GGUF")
    plain = _built("Qwen/Qwen3.5-9B-GGUF")
    assert thinker.reasoning and not plain.reasoning
    assert model_scout.score_for_category(
        thinker, chat, _GOOD
    ) > model_scout.score_for_category(plain, chat, _GOOD)


def test_score_reflects_fit_verdict() -> None:
    chat = _cat("chat")
    candidate = _built("Qwen/Qwen3.5-9B-GGUF")
    good = model_scout.score_for_category(candidate, chat, _GOOD)
    tight = model_scout.score_for_category(
        candidate, chat, model_scout.FitEstimate("Tight", 5.4, 8.0, "spills")
    )
    assert good > tight


# ---------------------------------------------------- grouped scout assembly


def _budget() -> model_scout.Budget:
    return model_scout.Budget(ram_gb=32, vram_gb=12, disk_free_gb=100)


def test_grouped_report_has_all_categories() -> None:
    groups = model_scout.collect_scout_groups(_budget(), [], parallel=1, kv_factor=0.5)
    assert set(groups) == {c.id for c in scout_categories.CATEGORIES}


def test_curated_seed_fills_empty_category() -> None:
    # No HF candidates at all: chat still recommends its curated seed.
    groups = model_scout.collect_scout_groups(_budget(), [], parallel=1, kv_factor=0.5)
    top = groups["chat"].top
    assert top is not None
    assert top.author == "curated"
    assert "9b" in top.name.lower()


def test_voice_category_empty_with_note() -> None:
    groups = model_scout.collect_scout_groups(_budget(), [], parallel=1, kv_factor=0.5)
    voice = groups["voice"]
    assert voice.top is None
    assert voice.runners_up == ()
    assert "Kokoro" in voice.why or "TTS" in voice.why


def test_real_candidate_beats_curated_seed_in_chat() -> None:
    hot = _built("Qwen/Qwen3.5-9B-GGUF", downloads=200000, age_days=3)
    groups = model_scout.collect_scout_groups(
        _budget(), [hot], parallel=1, kv_factor=0.5
    )
    top = groups["chat"].top
    assert top is not None
    assert top.author != "curated"


def test_vram_infeasible_candidate_lands_in_dropped_with_ctx_reason() -> None:
    # 43B dense: weights (~25.8GB) fit RAM, but KV@16k tips demand over budget,
    # so it is dropped as VRAM-infeasible with the context in the reason.
    huge = _built("Qwen/Qwen3.5-43B-GGUF", downloads=5000, age_days=5)
    groups = model_scout.collect_scout_groups(
        _budget(), [huge], parallel=1, kv_factor=0.5
    )
    dropped = dict(groups["chat"].dropped)
    name = next((n for n in dropped if "43B" in n), None)
    assert name is not None
    assert "16k" in dropped[name]


def test_coder_appears_in_coding_not_chat() -> None:
    coder = _built("bartowski/Qwen2.5-Coder-14B-GGUF", downloads=8000, age_days=5)
    groups = model_scout.collect_scout_groups(
        _budget(), [coder], parallel=1, kv_factor=0.5
    )
    coding = groups["coding"]
    picks = [c.name for c in (coding.top, *coding.runners_up) if c is not None]
    assert any("Coder" in name for name in picks)
    # Coder kind is not eligible for chat, so chat only has its curated seed.
    chat_top = groups["chat"].top
    assert chat_top is None or chat_top.author == "curated"


def test_groups_to_dict_is_json_serialisable() -> None:
    groups = model_scout.collect_scout_groups(
        _budget(), [_built("Qwen/Qwen3.5-9B-GGUF")], parallel=1, kv_factor=0.5
    )
    payload = model_scout.groups_to_dict(groups)
    json.dumps(payload)  # must not raise
    assert set(payload) == {c.id for c in scout_categories.CATEGORIES}
    assert payload["voice"]["top"] is None
    assert payload["chat"]["top"]["name"]


def test_write_scout_groups_writes_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    from localai.scout_finalists import collect_final_scout_groups

    groups = collect_final_scout_groups(_budget(), [])
    model_scout.write_scout_groups(
        groups, now=datetime(2026, 7, 8, 12, 0), budget=_budget()
    )
    cache = tmp_path / "logs" / "model-scout-groups.json"
    assert cache.exists()
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["generated"].startswith("2026-07-08")
    assert set(data["groups"]) == {c.id for c in scout_categories.CATEGORIES}


def test_read_scout_groups_roundtrips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        model_scout, "repo_path", lambda *parts: tmp_path.joinpath(*parts)
    )
    assert model_scout.read_scout_groups() is None  # no cache yet
    from localai.scout_finalists import collect_final_scout_groups

    groups = collect_final_scout_groups(_budget(), [])
    model_scout.write_scout_groups(
        groups, now=datetime(2026, 7, 8, 12, 0), budget=_budget()
    )
    data = model_scout.read_scout_groups()
    assert data is not None
    assert data["generated"].startswith("2026-07-08")
    assert set(data["groups"]) == {c.id for c in scout_categories.CATEGORIES}
