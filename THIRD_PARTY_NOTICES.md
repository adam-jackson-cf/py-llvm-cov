# Third-Party Notices

`py-llvm-cov` is a clean-room pure-Python implementation of coverage data parsing,
segment-span expansion, merging, reporting, and Rust workspace test-reachability
analysis. It contains no vendored source code from upstream projects and has zero
third-party runtime dependencies.

The formats, semantics, and differential parity test oracle are aligned with the
following upstream open-source projects:

## `cargo-llvm-cov`

- Upstream: https://github.com/taiki-e/cargo-llvm-cov
- License: Apache-2.0 OR MIT
- Usage: Reference behavior and live differential parity oracle for Rust LLVM
  source-based coverage exports (`llvm-cov export` JSON, LCOV, Cobertura, and
  `llvm-cov report` summary tables).

## LLVM `llvm-cov` (`CoverageMapping`)

- Upstream: https://github.com/llvm/llvm-project
- License: Apache-2.0 WITH LLVM-exception
- Usage: Specification reference for the `llvm-cov export` JSON schema (v2.0.0,
  v2.0.1, v3.1.0), `LineCoverageStats` segment state machine, region/branch/function
  summary accounting, and `llvm-cov report` table formatting.

## `cargo-tarpaulin`

- Upstream: https://github.com/xd009642/tarpaulin
- License: MIT OR Apache-2.0
- Usage: Specification reference for `cargo-tarpaulin --out Json` and Coveralls
  coverage export schemas.
