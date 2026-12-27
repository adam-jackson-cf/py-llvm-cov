# Development, Differential Parity, and Releases

## Local Quality Gates (`checks/run.sh`)

Run the tiered verification script matching `py-gitleaks` and `py-osv-scanner`:

```bash
./checks/run.sh --tier edit    # Fast hermetic tests + ruff + mypy --strict
./checks/run.sh --tier commit  # Full tests (incl. live cargo-llvm-cov + corpus) + wheel/sdist checks
./checks/run.sh --tier ci      # Complete CI gate including isolated --no-deps wheel/sdist smoke tests
```

## Live Differential Parity Oracle

When `cargo` and `cargo-llvm-cov` are installed locally (via `rustup` + `rustup component add llvm-tools-preview` + `brew install cargo-llvm-cov` or `cargo install cargo-llvm-cov`), the live parity suite (`tests/test_live_oracle.py`):

1. Compiles and runs `cargo llvm-cov --json`, `--lcov`, `--cobertura`, and `--summary-only` on synthetic Rust crates exercising multi-line expressions, uncovered functions, closures sharing lines with enclosing functions, generic monomorphizations, nested regions, macros, and inline `#[cfg(test)]` modules.
2. Runs live `cargo llvm-cov --json` (using an isolated `CARGO_TARGET_DIR`) against real Rust corpus crates (`anyhow`, `serde_json`).
3. Asserts **0.00 pp** parity across `lines`, `regions`, `functions`, `instantiations`, and `branches`, plus exact line-hit parity against `cargo llvm-cov --lcov`.

Hermetic golden fixtures in `tests/fixtures/` allow `--tier edit` to run in seconds without requiring a Rust toolchain.

## Building and Publishing

```bash
uv build
uv run twine check --strict dist/*
```

Wheel and sdist archives are verified by `checks/run.sh` to include `py.typed`, `LICENSE`, and `THIRD_PARTY_NOTICES.md`, exclude `HANDOFF.md`, and pass isolated `--no-deps` installation and CLI/API smoke tests.
