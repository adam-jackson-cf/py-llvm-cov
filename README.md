<div align="center">

<h1>py-llvm-cov</h1>

**Zero-dependency pure-Python 3.12+ port of `cargo-llvm-cov` (`llvm-cov export`) and `cargo-tarpaulin` coverage processing with a streaming Rust lexer and Cargo workspace reachability engine.**

![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Zero Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
![CLI: py-llvm-cov](https://img.shields.io/badge/cli-py--llvm--cov-informational)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

</div>

## Quick Install

Prerequisites:

- Python `>=3.12`

Install from PyPI:

```bash
pip install py-llvm-cov
```

## Quick Start

Render an `llvm-cov report`-compatible table from a `cargo llvm-cov --json` export (or Tarpaulin, LCOV, Cobertura, Codecov, or Coveralls artifact):

```bash
py-llvm-cov report coverage.json
```

Merge multiple runtime coverage artifacts (for example, `cargo-llvm-cov` JSON + LCOV + `cargo-tarpaulin` JSON):

```bash
py-llvm-cov merge unit.json integration.lcov --format lcov -o merged.lcov
```

Analyze a Rust repository with full Cargo workspace resolution, streaming Rust lexing, and optional runtime artifacts:

```bash
py-llvm-cov analyze /path/to/rust-repo --json
```

Or use the Python API directly:

```python
from pathlib import Path
import py_llvm_cov

report = py_llvm_cov.parse_llvm_cov_json(Path("coverage.json"))
print(py_llvm_cov.format_llvm_cov_report(report))

repo_report = py_llvm_cov.analyze_repository(Path("/path/to/rust-repo"))
payload = py_llvm_cov.to_enaible_json(repo_report)
```

## What py-llvm-cov Does

`py-llvm-cov` removes the need for a local Rust/LLVM toolchain or brittle regex heuristics when evaluating Rust test coverage in CI, libraries, or analyzers such as `enaible-analyzers`.

- **Exact LLVM `CoverageMapping` engine (`src/py_llvm_cov/llvm_segments.py`):** Expands `llvm-cov export` JSON (v2.0.0, v2.0.1, v3.1.0) segments across interior lines of every covered and uncovered region, handles `hasCount`, `isRegionEntry`, `isGapRegion`, multi-segment lines, branches, and LLVM's best-covered instantiation-group function summary rules to match `cargo llvm-cov --summary-only` / `llvm-cov report` to **0.00 pp**.
- **Multi-format parsers & merger (`src/py_llvm_cov/parsers.py`, `merger.py`):** Parses and deterministically merges `llvm-cov export` JSON, `cargo-tarpaulin` JSON, Coveralls JSON, Codecov JSON, LCOV (`lcov.info`), and Cobertura XML (`cobertura.xml`), with CI/Docker path remapping (`/github/workspace/...`, `/__w/...`) and `~/.cargo/registry` + stdlib filtering.
- **Streaming Rust lexer (`src/py_llvm_cov/rust_lexer.py`):** Handles line/doc comments, arbitrarily nested `/* /* */ */` comments, raw/byte/C strings (`r#"..."#`, `br#"..."#`, `cr#"..."#`), char literals (`'"'`), lifetimes (`'a`), and raw identifiers with **zero file-size truncation**. Detects inline `#[cfg(test)]`, compound `#[cfg(all(test, ...))]` / `#[cfg(any(test, ...))]`, external `#[cfg(test)] mod tests;` submodules, runnable Rust doc-tests (`///` / `//!`), and nested grouped `use` / `pub use` trees.
- **Cargo workspace & paradigm classifier (`src/py_llvm_cov/workspace.py`, `analyzer.py`):** Parses Cargo workspaces via stdlib `tomllib`, resolves integration tests across crate `lib.rs` re-export facades, separates benchmarks (`benches/`), `trybuild` UI snippets, `.slt` SQLLogicTests, `insta` snapshots, `mdtest`, `rgtest!`, and fixture/corpus trees, and enforces strict epistemic separation between runtime coverage `%` (`mode="runtime"`) and categorical static reachability (`mode="static_reachability"`, `status="unmeasured"`).

## Core Concepts

- **`CoverageReport`:** Immutable top-level report containing normalized `FileCoverage` records, aggregated `CoverageSummary`, `mode` (`"runtime"`, `"static_reachability"`, or `"hybrid"`), `CargoWorkspace`, and `ParadigmInventory`.
- **`expand_llvm_segments()`:** Pure-Python implementation of LLVM's `LineCoverageStats` state machine for segment-span expansion.
- **`analyze_rust_source()`:** Full-file lexical analyzer returning inline test line spans, external test submodule declarations, doc-tests, expanded `use` statements, and detected test-macro harnesses.
- **`to_enaible_json()`:** Unified JSON schema shared with `py-go-cover` and `py-c8-cov` that never fabricates numeric percentages from static test links.

## Go Deeper

- [docs/references/cli-and-api.md](docs/references/cli-and-api.md): Complete CLI subcommands, Python API reference, supported coverage formats, and `to_enaible_json()` schema.
- [docs/references/development-and-releases.md](docs/references/development-and-releases.md): Local quality gates (`checks/run.sh --tier edit|commit|ci`), live `cargo-llvm-cov` differential parity harness, 7-repo corpus verification, and PyPI release workflow.
- [CHANGELOG.md](CHANGELOG.md), [LICENSE](LICENSE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
