# CLI and Python API Reference

## CLI (`py-llvm-cov` / `python -m py_llvm_cov`)

### `py-llvm-cov report`

Parse one or more coverage artifacts (`llvm-cov export` JSON, `cargo-tarpaulin` JSON, Coveralls JSON, Codecov JSON, LCOV, or Cobertura XML) and render a coverage report:

```bash
py-llvm-cov report coverage.json
py-llvm-cov report coverage.json --summary-only
py-llvm-cov report coverage.json --repo-root /path/to/repo --json
py-llvm-cov report unit.json integration.lcov --lcov -o merged.lcov
```

Flags:
- `--repo-root PATH`: Remap absolute or CI/Docker paths (e.g. `/github/workspace/...`, `/__w/...`) to repo-relative POSIX paths.
- `--include-external`: Retain `~/.cargo/registry/...`, `/rustc/...`, and stdlib paths (filtered out by default).
- `--summary-only`: Render only the `TOTAL` row in table output.
- `--json`: Emit unified `enaible-analyzers` JSON.
- `--lcov`: Emit standard LCOV (`lcov.info`) output.
- `-o, --output PATH`: Write output to a file instead of stdout.

### `py-llvm-cov merge`

Deterministically merge two or more coverage artifacts across any supported format:

```bash
py-llvm-cov merge run1.json run2.lcov tarpaulin.json --format json -o combined.json
py-llvm-cov merge run1.json run2.json --format lcov -o combined.lcov
```

### `py-llvm-cov analyze`

Analyze a Rust repository with full Cargo workspace discovery, streaming Rust lexing, denominator hygiene, and optional runtime coverage artifacts:

```bash
py-llvm-cov analyze /path/to/rust-repo
py-llvm-cov analyze /path/to/rust-repo --json
py-llvm-cov analyze /path/to/rust-repo --artifact llvm-cov.json --json
py-llvm-cov analyze /path/to/rust-repo --run-tests --timeout-seconds 180 --json
py-llvm-cov analyze /path/to/rust-repo --no-auto-discover --json
```

## Python API (`py_llvm_cov`)

### Parsers & Mergers

- `parse_llvm_cov_json(path_or_data, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_tarpaulin_json(path_or_data, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_coveralls_json(path_or_data, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_codecov_json(path_or_data, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_lcov(path_or_text, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_cobertura(path_or_text, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `parse_coverage_artifact(path, *, repo_root=None, known_repo_files=None, exclude_external=True) -> CoverageReport`
- `merge_reports(reports: Sequence[CoverageReport]) -> CoverageReport`
- `expand_llvm_segments(segments, *, branches=()) -> ExpandedFileStats`

### Rust Lexer & Repository Analysis

- `tokenize_rust(source: str) -> list[RustToken]`
- `strip_rust_comments_and_strings(source: str) -> str`
- `analyze_rust_source(source: str, *, path="<memory>") -> RustFileAnalysis`
- `parse_cargo_crates_from_manifests(cargo_manifests) -> tuple[dict[str, str], dict[str, str]]`
- `compute_rust_reachability(prod_files, test_files, *, prod_texts=None, cargo_manifests=None, rust_crates=None, include_inline_tests=False, include_facade_reexports=True) -> tuple[RustTestLink, ...]`
- `load_cargo_workspace(repo_root: Path) -> CargoWorkspace`
- `analyze_rust_workspace(repo_root: Path) -> RepoStaticAnalysis`
- `collect_coverage(repo_root: Path | str, *, timeout_seconds=300.0, prefer_tool="auto", extra_args=(), reuse_existing=False, known_repo_files=None) -> CoverageCollectionResult`
- `analyze_repository(repo_root: Path | str, *, artifacts=None, auto_discover=True, run_tests=False, timeout_seconds=300.0, prefer_tool="auto", runner_args=()) -> CoverageReport`

### Formatters & Serialization

- `format_llvm_cov_report(report: CoverageReport, *, summary_only=False) -> str`
- `to_lcov(report: CoverageReport) -> str`
- `to_enaible_json(report: CoverageReport) -> dict[str, Any]`

## Strict Epistemic Separation in `to_enaible_json()`

- **`mode == "runtime"`**: All executable files were measured from real LLVM/Tarpaulin/LCOV/Cobertura/Codecov artifacts. `summary.overall_coverage_pct` and per-file `coverage_pct` are runtime floats.
- **`mode == "hybrid"`**: Runtime artifacts cover a subset of files. Measured files carry `status="measured"` and exact `coverage_pct`; unmeasured production files carry `status="unmeasured"`, `coverage_pct=None`, and categorical `reachability`.
- **`mode == "static_reachability"`**: No runtime coverage artifact is present. `summary.overall_coverage_pct` is `None` and every production file carries `status="unmeasured"`, `coverage_pct=None`, and categorical `reachability` (`inline_cfg_test`, `doctest`, `direct_import`, `crate_facade`, `fixture_or_slt_harness`, or `unreached`).
