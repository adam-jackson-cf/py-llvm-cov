"""7-repo real Rust corpus structural parity and performance verification."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from py_llvm_cov import analyze_repository, to_enaible_json

PUBLIC_ROOT = Path("/Users/adamjackson/Projects/work/enaible-analyzers/.repo-test-suite/public-corpus/rust")
LARGE_ROOT = Path("/Users/adamjackson/Projects/work/enaible-analyzers/.repo-test-suite/large-corpus/rust")

CORPUS_PATHS: dict[str, Path] = {
    "anyhow": PUBLIC_ROOT / "anyhow",
    "serde_json": PUBLIC_ROOT / "json",
    "ripgrep": PUBLIC_ROOT / "ripgrep",
    "axum": PUBLIC_ROOT / "axum",
    "clap": PUBLIC_ROOT / "clap",
    "datafusion": LARGE_ROOT / "datafusion",
    "ruff": LARGE_ROOT / "ruff",
}


def _require_repo(name: str) -> Path:
    path = CORPUS_PATHS[name]
    if not path.is_dir():
        pytest.skip(f"Local corpus repo not present: {path}")
    return path


@pytest.mark.corpus
def test_corpus_anyhow_parity() -> None:
    repo = _require_repo("anyhow")
    rep = analyze_repository(repo, auto_discover=False)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None
    prod = [f for f in rep.files if f.role == "production"]
    reached = [f for f in prod if f.reachability and f.reachability.primary != "unreached"]
    assert len(reached) == len(prod)
    assert rep.paradigms is not None
    assert rep.paradigms.runnable_doctests >= 20
    assert rep.paradigms.trybuild_ui_files >= 5


@pytest.mark.corpus
def test_corpus_serde_json_grouped_use_and_facade_resolution() -> None:
    """HANDOFF: `serde_json` grouped `use` imports must resolve to crate modules (was 0!)."""
    repo = _require_repo("serde_json")
    rep = analyze_repository(repo, auto_discover=False)
    prod = [f for f in rep.files if f.role == "production"]
    direct = [f for f in prod if f.reachability and "direct_import" in f.reachability.signals]
    reached = [f for f in prod if f.reachability and f.reachability.primary != "unreached"]
    assert len(direct) >= 10, f"Expected >=10 directly imported modules in serde_json, got {len(direct)}"
    assert len(reached) == len(prod)
    assert rep.paradigms is not None
    assert rep.paradigms.runnable_doctests >= 100


@pytest.mark.corpus
def test_corpus_ripgrep_inline_cfg_test_and_standard_rs() -> None:
    """HANDOFF: 4,016-line `standard.rs` (74 tests) + `rgtest!` CLI harness MUST be detected."""
    repo = _require_repo("ripgrep")
    rep = analyze_repository(repo, auto_discover=False)
    by_fn = rep.by_filename()
    std = by_fn["crates/printer/src/standard.rs"]
    assert std.role == "production"
    assert std.rust_analysis is not None
    assert std.rust_analysis.total_lines >= 4000
    assert std.rust_analysis.has_inline_tests
    assert std.rust_analysis.test_attr_count >= 70
    assert std.reachability is not None
    assert std.reachability.primary == "inline_cfg_test"
    assert rep.paradigms is not None
    assert rep.paradigms.inline_cfg_test_files >= 40
    assert rep.paradigms.rgtest_files >= 5


@pytest.mark.corpus
def test_corpus_axum_trybuild_inline_and_doctests() -> None:
    """HANDOFF: `axum` 121+ `trybuild` snippets classified cleanly, inline tests & doctests found."""
    repo = _require_repo("axum")
    rep = analyze_repository(repo, auto_discover=False)
    assert rep.paradigms is not None
    assert rep.paradigms.trybuild_ui_files >= 120
    assert rep.paradigms.inline_cfg_test_files >= 60
    assert rep.paradigms.runnable_doctests >= 150
    prod = [f for f in rep.files if f.role == "production"]
    reached = [f for f in prod if f.reachability and f.reachability.primary != "unreached"]
    assert len(reached) / len(prod) >= 0.95


@pytest.mark.corpus
def test_corpus_clap_trybuild_workspace_and_doctests() -> None:
    """HANDOFF: `clap` 36 `trybuild` snippets + workspace imports + 300+ runnable doc-tests."""
    repo = _require_repo("clap")
    rep = analyze_repository(repo, auto_discover=False)
    assert rep.paradigms is not None
    assert rep.paradigms.trybuild_ui_files >= 36
    assert rep.paradigms.runnable_doctests >= 300
    prod = [f for f in rep.files if f.role == "production"]
    reached = [f for f in prod if f.reachability and f.reachability.primary != "unreached"]
    assert len(reached) / len(prod) >= 0.95


@pytest.mark.corpus
def test_corpus_datafusion_inline_compound_cfg_benches_and_slt() -> None:
    """HANDOFF: `datafusion` inline `#[cfg(test)]`, `#[cfg(all(test,...))]`, 215+ benches, 328 `.slt`."""
    repo = _require_repo("datafusion")
    t0 = time.perf_counter()
    rep = analyze_repository(repo, auto_discover=False)
    elapsed = time.perf_counter() - t0
    assert elapsed < 30.0, f"datafusion analysis too slow: {elapsed:.2f}s"

    assert rep.paradigms is not None
    assert rep.paradigms.inline_cfg_test_files >= 600
    assert rep.paradigms.cfg_compound_test_files >= 25
    assert rep.paradigms.benchmark_files >= 210
    assert rep.paradigms.slt_files == 328

    # Benchmarks must NEVER be counted as unit tests or production files.
    bench_files = [f for f in rep.files if f.role == "benchmark"]
    assert len(bench_files) >= 210
    assert all(f.coverage_pct is None for f in rep.files)

    # Strict epistemic separation in JSON output
    payload = to_enaible_json(rep)
    assert payload["mode"] == "static_reachability"
    assert payload["summary"]["overall_coverage_pct"] is None


@pytest.mark.corpus
def test_corpus_ruff_fixtures_excluded_insta_mdtest_and_inline_tests() -> None:
    """HANDOFF: `ruff` `resources/{corpus,valid}/` & `truth/` excluded from prod; `insta` + `mdtest` recognized."""
    repo = _require_repo("ruff")
    t0 = time.perf_counter()
    rep = analyze_repository(repo, auto_discover=False)
    elapsed = time.perf_counter() - t0
    assert elapsed < 20.0, f"ruff analysis too slow: {elapsed:.2f}s"

    prod = [f for f in rep.files if f.role == "production"]
    # Zero fixture/corpus/truth files leaked into production!
    for f in prod:
        lower = f"/{f.filename.lower()}"
        assert "/resources/corpus/" not in lower, f"Leaked corpus file into prod: {f.filename}"
        assert "/resources/valid/" not in lower, f"Leaked valid fixture into prod: {f.filename}"
        assert "/truth/" not in lower, f"Leaked truth fixture into prod: {f.filename}"

    assert rep.paradigms is not None
    assert rep.paradigms.inline_cfg_test_files >= 300
    assert rep.paradigms.insta_snapshot_files >= 2000
    assert rep.paradigms.mdtest_files >= 1300
    assert rep.paradigms.test_case_files >= 50
    reached = [f for f in prod if f.reachability and f.reachability.primary != "unreached"]
    assert len(reached) / len(prod) >= 0.95
