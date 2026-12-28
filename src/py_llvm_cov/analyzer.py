"""High-level repository analyzer combining runtime coverage artifacts and Rust workspace analysis."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from py_llvm_cov.llvm_segments import aggregate_summaries
from py_llvm_cov.merger import merge_reports
from py_llvm_cov.models import (
    CoverageMode,
    CoverageReport,
    CoverageSummary,
    FileCoverage,
)
from py_llvm_cov.parsers import parse_coverage_artifact
from py_llvm_cov.runner import RunnerToolChoice, collect_coverage
from py_llvm_cov.workspace import analyze_rust_workspace

# Standard relative locations for auto-discovered Rust/LLVM/Tarpaulin coverage artifacts.
_AUTO_DISCOVERY_CANDIDATES: tuple[str, ...] = (
    "llvm-cov.json",
    "coverage.json",
    "tarpaulin-report.json",
    "coveralls.json",
    "codecov.json",
    "lcov.info",
    "cobertura.xml",
    "coverage/lcov.info",
    "coverage/cobertura.xml",
    "coverage/llvm-cov.json",
    "target/llvm-cov/lcov.info",
    "target/llvm-cov/coverage.json",
    "target/llvm-cov/cobertura.xml",
    "target/tarpaulin/tarpaulin-report.json",
)


def _is_contained_non_symlink(candidate: Path, resolved_root: Path) -> bool:
    """Return True if *candidate* is a regular non-symlink file inside *resolved_root*."""
    if candidate.is_symlink():
        return False
    # Check intermediate directories under repo_root for symlinks as well.
    cur = candidate.parent
    while cur != resolved_root and cur != cur.parent:
        if cur.is_symlink():
            return False
        cur = cur.parent
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_file() and resolved.is_relative_to(resolved_root)


def discover_coverage_artifacts(repo_root: Path) -> list[Path]:
    """Discover standard coverage artifact files inside *repo_root* (skipping symlinks)."""
    root = repo_root.resolve()
    found: list[Path] = []
    seen: set[Path] = set()
    for rel in _AUTO_DISCOVERY_CANDIDATES:
        cand = root / rel
        if not _is_contained_non_symlink(cand, root):
            continue
        resolved = cand.resolve()
        if resolved not in seen:
            seen.add(resolved)
            found.append(cand)
    return found


def analyze_repository(
    repo_root: Path | str,
    *,
    artifacts: Sequence[Path | str] | None = None,
    auto_discover: bool = True,
    run_tests: bool = False,
    timeout_seconds: float = 300.0,
    prefer_tool: RunnerToolChoice = "auto",
    runner_args: Sequence[str] = (),
) -> CoverageReport:
    """Analyze a Rust repository with strict epistemic separation.

    - When runtime coverage artifacts are provided (or auto-discovered), parses and
      merges them using exact LLVM/Tarpaulin/LCOV/Cobertura semantics. Files present
      in the runtime artifacts receive ``status="measured"`` and exact runtime
      ``coverage_pct``; production files absent from partial runtime artifacts stay
      ``status="unmeasured"`` with ``coverage_pct=None`` (never fabricated ``0%``).
    - When ``run_tests=True`` (opt-in; defaults to ``False``) and no explicit ``artifacts``
      or fresh ``llvm-cov`` / ``tarpaulin`` JSON artifact already exists, invokes
      :func:`collect_coverage` inside an isolated temporary directory bounded by
      ``timeout_seconds``. If collection fails or the toolchain is absent, fails closed
      with structured warnings and ``coverage_pct=None``.
    - When no runtime coverage artifacts exist, returns ``mode="static_reachability"``
      with ``overall_coverage_pct=None`` and categorical reachability signals per
      production file (``inline_cfg_test``, ``doctest``, ``direct_import``,
      ``crate_facade``, ``fixture_or_slt_harness``, ``unreached``).
    """
    root = Path(repo_root).resolve()
    static = analyze_rust_workspace(root)

    artifact_paths: list[Path] = []
    if artifacts is not None:
        artifact_paths = [Path(p) for p in artifacts]
    elif auto_discover:
        artifact_paths = discover_coverage_artifacts(root)

    runtime_report: CoverageReport | None = None
    warnings: list[str] = []
    parsed_reports: list[CoverageReport] = []

    if artifact_paths:
        for art in artifact_paths:
            try:
                parsed_reports.append(
                    parse_coverage_artifact(
                        art,
                        repo_root=root,
                        known_repo_files=static.all_repo_files,
                    )
                )
            except (OSError, ValueError) as exc:
                warnings.append(f"Failed to parse coverage artifact {art}: {exc}")

    has_fresh_json_report = any(
        r.source_format in ("llvm-cov-json", "tarpaulin-json") for r in parsed_reports
    )
    if run_tests and artifacts is None and not has_fresh_json_report:
        collected = collect_coverage(
            root,
            timeout_seconds=timeout_seconds,
            prefer_tool=prefer_tool,
            extra_args=runner_args,
            reuse_existing=False,
            known_repo_files=static.all_repo_files,
        )
        warnings.extend(collected.warnings)
        if collected.report is not None:
            parsed_reports.append(collected.report)

    if parsed_reports:
        runtime_report = merge_reports(parsed_reports)
        warnings.extend(runtime_report.warnings)

    runtime_by_file = runtime_report.by_filename() if runtime_report is not None else {}

    all_filenames = sorted(set(static.file_roles.keys()) | set(runtime_by_file.keys()))
    combined_files: list[FileCoverage] = []

    for fname in all_filenames:
        role, reason = static.file_roles.get(fname, ("production", "runtime_artifact_only"))
        crate_name = static.file_crates.get(fname)
        rust_analysis = static.rust_analyses.get(fname)
        reach = static.reachability.get(fname)
        rt = runtime_by_file.get(fname)

        if rt is not None:
            combined_files.append(
                FileCoverage(
                    filename=fname,
                    status="measured",
                    role=role,
                    crate_name=crate_name,
                    line_hits=rt.line_hits,
                    summary=rt.summary,
                    functions=rt.functions,
                    branches=rt.branches,
                    segments=rt.segments,
                    reachability=reach,
                    rust_analysis=rust_analysis,
                    classification_reason=reason,
                )
            )
        else:
            status = (
                "non_executable"
                if role in ("fixture_or_corpus", "slt_harness", "trybuild_ui", "non_rust")
                else "unmeasured"
            )
            combined_files.append(
                FileCoverage(
                    filename=fname,
                    status=status,  # type: ignore[arg-type]
                    role=role,
                    crate_name=crate_name,
                    summary=CoverageSummary(),
                    reachability=reach,
                    rust_analysis=rust_analysis,
                    classification_reason=reason,
                )
            )

    measured_files = [f for f in combined_files if f.status == "measured"]
    unmeasured_prod = [
        f for f in combined_files if f.role == "production" and f.status == "unmeasured"
    ]

    mode: CoverageMode
    if measured_files and unmeasured_prod:
        mode = "hybrid"
    elif measured_files:
        mode = "runtime"
    else:
        mode = "static_reachability"

    total_summary = (
        aggregate_summaries(f.summary for f in measured_files)
        if measured_files
        else CoverageSummary()
    )
    source_format = runtime_report.source_format if runtime_report is not None else "static-rust-workspace"

    return CoverageReport(
        files=tuple(combined_files),
        summary=total_summary,
        mode=mode,
        source_format=source_format,
        repo_root=str(root),
        workspace=static.workspace,
        paradigms=static.paradigms,
        warnings=tuple(warnings),
    )
