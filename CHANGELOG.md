# Changelog

All notable changes to `py-llvm-cov` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-28

### Added
- Added opt-in runtime coverage collection runner: `collect_coverage(repo_root, *, timeout_seconds=300.0, prefer_tool="auto", extra_args=(), reuse_existing=False, known_repo_files=None) -> CoverageCollectionResult` and opt-in `run_tests: bool = False` (plus `timeout_seconds`, `prefer_tool`, `runner_args`) on `analyze_repository()` and CLI `py-llvm-cov analyze --run-tests`.
- Default remains `run_tests=False` (never executes Cargo tests unless explicitly opted in).
- Auto-detects `cargo llvm-cov --json --output-path <tmp>` with fallback to `cargo tarpaulin --out Json --output-dir <tmp>`, isolating `CARGO_TARGET_DIR` and report files inside a temporary directory so the target repository remains unmodified.
- Fails closed with structured warnings on missing toolchain, timeout, non-zero exit status, or unreadable output while preserving strict epistemic separation (`coverage_pct=None`, never fabricating static percentages).

## [0.2.0] - 2026-12-28

### Added
- Added in-memory, zero-disk-I/O caller-supplied static reachability API: `compute_rust_reachability(prod_files, test_files, *, prod_texts=None, cargo_manifests=None, rust_crates=None, include_inline_tests=False, include_facade_reexports=True) -> tuple[RustTestLink, ...]`, plus `parse_cargo_crates_from_manifests()` and `strip_rust_comments_and_strings()`.
- Enforces strict Cargo workspace crate boundaries so intra-crate `crate::` / `super::` / `self::` imports never cross-link into sibling or root crates.
- Resolves `use super::*`, `super::...`, `mod`, `#[path = "..."]`, `crate::`, `pub use` re-export facades, qualified path calls, and external integration tests under `tests/*.rs`, while ignoring non-production test helper modules (`tests/common.rs`, `tests/common/mod.rs`, `tests/helpers/*.rs`) and stripping comments (including nested `/* /* */ */`) and string literals before matching.

## [0.1.2] - 2026-12-28

### Security & Bug Fixes
- Bounded LLVM line-span expansion in `expand_llvm_segments()` and `compute_function_group_summaries()` (`MAX_LINE_NUMBER = 2_000_000`, `MAX_SPAN_LINES = 500_000`), raising `ValueError` on crafted multi-million-line segment or region spans instead of exhausting memory.
- Fixed path prefix stripping in `normalize_coverage_path()` to strip only repeated `./` prefixes instead of `str.lstrip("./")`, preserving dotfiles/dotdirs (`.hidden/lib.rs`) and preventing `../../outside.rs` traversal prefixes from collapsing into repo-relative paths.
- Hardened JSON parsing across `parse_llvm_cov_json()`, `parse_tarpaulin_json()`, `parse_coveralls_json()`, and `parse_codecov_json()`: skip non-mapping entries in `data[].functions`, reject non-standard JSON `Infinity`/`NaN` constants and non-finite floats (preventing `AttributeError`/`OverflowError`), reject `bool` coercion, negative counts, `line <= 0`, and string/bytes passed as segment sequences, and skip entries with `null`/non-string filenames instead of coercing `None` to `"None"`.
- Fixed Windows path-component list joining in `parse_tarpaulin_json()` (e.g. `["C:\\", "Users", "repo", "src", "lib.rs"]` -> `C:/Users/repo/src/lib.rs`) and double-slash normalization in `to_posix_path()`.
- Hardened `discover_coverage_artifacts()` to skip symlinked files and symlinked parent directories.

## [0.1.1] - 2026-12-28

### Security
- Hardened `parse_cobertura()` via new `py_llvm_cov.xml_safety.parse_xml_safe()` helper: strictly rejects all `<!ENTITY` declarations, internal DTD subsets (including empty `[]`), `PUBLIC` DTDs, arbitrary external `SYSTEM` DTDs, multiple or malformed `<!DOCTYPE` declarations (case-insensitively), and enforces expat DTD/entity handler blocks.
- Preserves live parity with `cargo llvm-cov report --cobertura` by stripping at most one canonical benign Cobertura DTD header (`coverage-03.dtd` / `coverage-04.dtd` on `cobertura.sourceforge.net`) prior to parsing when `allow_cobertura_dtd=True`, and supports strict `allow_cobertura_dtd=False` mode.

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
