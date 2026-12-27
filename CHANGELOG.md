# Changelog

All notable changes to `py-llvm-cov` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-27

### Added
- Zero-dependency pure-Python 3.12+ port of `cargo-llvm-cov` (`llvm-cov export`) and `cargo-tarpaulin` coverage processing:
  - Full LLVM `CoverageMapping` segment-span expansion engine (`LineCoverageStats` state machine supporting `hasCount`, `isRegionEntry`, `isGapRegion`, multi-segment lines, uncovered executable lines, regions, branches, instantiations, and deduplicated functions across JSON export v2.0.0, v2.0.1, and v3.1.0).
  - Native parsers for `llvm-cov export` JSON, `cargo-tarpaulin` JSON, Coveralls JSON, Codecov JSON, LCOV (`lcov.info`), and Cobertura XML (`cobertura.xml`), plus deterministic multi-artifact report merging (`merge_reports`).
  - CI/Docker/Cargo path normalization and external registry/stdlib filtering.
  - Exact `llvm-cov report` / `cargo llvm-cov --summary-only` table formatting (`format_llvm_cov_report`), LCOV export (`to_lcov`), and unified `enaible-analyzers` JSON schema (`to_enaible_json`).
- Full streaming Rust lexer and Cargo workspace test-reachability engine:
  - Handles line/doc comments, nested block comments, raw/byte/C strings (`r#"..."#`, `br#"..."#`, `cr#"..."#`), char literals (`'"'`), and lifetimes (`'a`) with zero file-size truncation.
  - Detects inline `#[cfg(test)]`, `#[cfg(all(test, ...))]`, `#[cfg(any(test, ...))]`, external `#[cfg(test)] mod tests;` submodules, and runnable Rust doc-tests (`///` / `//!`).
  - Parses Cargo workspaces and crate manifests via stdlib `tomllib`, grouped `use` / `pub use` trees, and crate re-export facades.
  - Classifies `benches/` Criterion benchmarks, `trybuild` UI compile-fail/pass snippets, `insta` snapshots, `mdtest`, `.slt` SQLLogicTest suites, CLI integration macros (`rgtest!`), and non-production fixture/corpus trees with strict epistemic separation (`runtime` vs `static_reachability` / `unmeasured`).
- Zero-dependency CLI (`py-llvm-cov` / `python -m py_llvm_cov`) with `report`, `merge`, and `analyze` subcommands.
- Live differential parity harness against `cargo-llvm-cov 0.9.4` + hermetic golden fixtures and 7-repo Rust corpus verification (`anyhow`, `serde_json`, `ripgrep`, `axum`, `clap`, `datafusion`, `ruff`).
