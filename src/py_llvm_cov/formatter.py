"""Output formatters: ``llvm-cov report`` table, LCOV, and unified ``enaible-analyzers`` JSON."""

from __future__ import annotations

from typing import Any

from py_llvm_cov.models import CoverageReport, CoverageSummary, MetricSummary


def _fmt_pct(metric: MetricSummary) -> str:
    if metric.count <= 0:
        return "-"
    return f"{(metric.covered / metric.count) * 100.0:.2f}%"


def _fmt_row(filename: str, summary: CoverageSummary, name_width: int) -> str:
    return (
        f"{filename:<{name_width}}  "
        f"{summary.regions.count:>9}  "
        f"{summary.regions.notcovered:>14}  "
        f"{_fmt_pct(summary.regions):>8}  "
        f"{summary.functions.count:>9}  "
        f"{summary.functions.notcovered:>16}  "
        f"{_fmt_pct(summary.functions):>8}  "
        f"{summary.lines.count:>10}  "
        f"{summary.lines.notcovered:>12}  "
        f"{_fmt_pct(summary.lines):>8}  "
        f"{summary.branches.count:>10}  "
        f"{summary.branches.notcovered:>15}  "
        f"{_fmt_pct(summary.branches):>8}"
    )


def format_llvm_cov_report(report: CoverageReport, *, summary_only: bool = False) -> str:
    """Format a ``CoverageReport`` matching ``llvm-cov report`` / ``cargo llvm-cov --summary-only``."""
    measured = [f for f in report.files if f.status == "measured"]
    name_width = max(
        [len("Filename"), len("TOTAL"), *(len(f.filename) for f in measured)]
    )

    header = (
        f"{'Filename':<{name_width}}  "
        f"{'Regions':>9}  "
        f"{'Missed Regions':>14}  "
        f"{'Cover':>8}  "
        f"{'Functions':>9}  "
        f"{'Missed Functions':>16}  "
        f"{'Executed':>8}  "
        f"{'Lines':>10}  "
        f"{'Missed Lines':>12}  "
        f"{'Cover':>8}  "
        f"{'Branches':>10}  "
        f"{'Missed Branches':>15}  "
        f"{'Cover':>8}"
    )
    sep = "-" * len(header)

    rows = [header, sep]
    if not summary_only:
        for file_cov in measured:
            rows.append(_fmt_row(file_cov.filename, file_cov.summary, name_width))
        rows.append(sep)
    rows.append(_fmt_row("TOTAL", report.summary, name_width))
    return "\n".join(rows) + "\n"


def to_lcov(report: CoverageReport) -> str:
    """Serialize a ``CoverageReport`` to standard LCOV ``lcov.info`` text."""
    lines: list[str] = []
    for f in report.files:
        if f.status != "measured":
            continue
        lines.append(f"SF:{f.filename}")
        for fn in f.functions:
            lines.append(f"FN:{fn.start_line},{fn.name}")
        for fn in f.functions:
            lines.append(f"FNDA:{fn.count},{fn.name}")
        lines.append(f"FNF:{f.summary.functions.count}")
        lines.append(f"FNH:{f.summary.functions.covered}")
        for ln in sorted(f.line_hits.keys()):
            lines.append(f"DA:{ln},{f.line_hits[ln]}")
        lines.append(f"LF:{f.summary.lines.count}")
        lines.append(f"LH:{f.summary.lines.covered}")
        if f.branches:
            for idx, br in enumerate(f.branches):
                lines.append(f"BRDA:{br.line_start},{idx},0,{br.true_count}")
                lines.append(f"BRDA:{br.line_start},{idx},1,{br.false_count}")
        lines.append(f"BRF:{f.summary.branches.count}")
        lines.append(f"BRH:{f.summary.branches.covered}")
        lines.append("end_of_record")
    return "\n".join(lines) + ("\n" if lines else "")


def to_enaible_json(report: CoverageReport) -> dict[str, Any]:
    """Serialize a ``CoverageReport`` to the unified ``enaible-analyzers`` coverage schema.

    Maintains strict epistemic separation:
    - ``coverage_pct`` is a float ONLY when ``status == "measured"`` (from a real runtime
      LLVM/Tarpaulin/LCOV/Cobertura/Codecov artifact), and ``None`` otherwise.
    - Static reachability is reported categorically under ``reachability`` without
      fabricating numeric percentages.
    """
    from py_llvm_cov import __version__

    files_out: list[dict[str, Any]] = []
    for f in report.files:
        reach_dict: dict[str, Any] | None = None
        if f.reachability is not None:
            reach_dict = {
                "primary": f.reachability.primary,
                "signals": list(f.reachability.signals),
                "linked_tests": list(f.reachability.linked_tests),
                "doctest_count": f.reachability.doctest_count,
                "inline_test_count": f.reachability.inline_test_count,
                "harness_kinds": list(f.reachability.harness_kinds),
                "reason": f.reachability.reason,
            }

        rust_meta: dict[str, Any] | None = None
        if f.rust_analysis is not None:
            ra = f.rust_analysis
            rust_meta = {
                "total_lines": ra.total_lines,
                "production_code_lines": ra.production_code_lines,
                "inline_test_lines": ra.inline_test_lines,
                "inline_test_blocks": len(ra.inline_test_blocks),
                "external_test_mods": [m.name for m in ra.external_test_mods],
                "runnable_doctests": ra.runnable_doctest_count,
                "total_doctests": len(ra.doc_tests),
                "test_attr_count": ra.test_attr_count,
                "macro_harnesses": list(ra.macro_harnesses),
            }

        files_out.append(
            {
                "filename": f.filename,
                "status": f.status,
                "role": f.role,
                "crate": f.crate_name,
                "lines_total": f.lines_total if f.status == "measured" else None,
                "lines_covered": f.lines_covered if f.status == "measured" else None,
                "lines_missed": f.lines_missed if f.status == "measured" else None,
                "regions_total": f.summary.regions.count if f.status == "measured" else None,
                "regions_covered": f.summary.regions.covered if f.status == "measured" else None,
                "functions_total": f.summary.functions.count if f.status == "measured" else None,
                "functions_covered": f.summary.functions.covered if f.status == "measured" else None,
                "branches_total": f.summary.branches.count if f.status == "measured" else None,
                "branches_covered": f.summary.branches.covered if f.status == "measured" else None,
                "coverage_pct": f.coverage_pct,
                "functions": [
                    {
                        "name": fn.name,
                        "start_line": fn.start_line,
                        "count": fn.count,
                        "covered": fn.covered,
                        "instantiations": fn.instantiations,
                        "covered_instantiations": fn.covered_instantiations,
                    }
                    for fn in f.functions
                ],
                "reachability": reach_dict,
                "rust": rust_meta,
                "classification_reason": f.classification_reason,
            }
        )

    measured_count = sum(1 for f in report.files if f.status == "measured")
    unmeasured_count = sum(1 for f in report.files if f.status == "unmeasured")
    non_exec_count = sum(1 for f in report.files if f.status == "non_executable")
    prod_files = [f for f in report.files if f.role == "production"]
    reached_prod = sum(
        1
        for f in prod_files
        if f.reachability is not None and f.reachability.primary != "unreached"
    )

    summary_dict: dict[str, Any] = {
        "mode": report.mode,
        "source_format": report.source_format,
        "overall_coverage_pct": report.overall_coverage_pct,
        "files_total": len(report.files),
        "files_measured": measured_count,
        "files_unmeasured": unmeasured_count,
        "files_non_executable": non_exec_count,
        "production_files": len(prod_files),
        "production_files_reached": reached_prod,
        "lines": report.summary.lines.to_llvm_dict() if report.mode != "static_reachability" else None,
        "regions": report.summary.regions.to_llvm_dict() if report.mode != "static_reachability" else None,
        "functions": report.summary.functions.to_llvm_dict() if report.mode != "static_reachability" else None,
        "instantiations": (
            report.summary.instantiations.to_llvm_dict()
            if report.mode != "static_reachability"
            else None
        ),
        "branches": report.summary.branches.to_llvm_dict() if report.mode != "static_reachability" else None,
    }

    workspace_dict: dict[str, Any] | None = None
    if report.workspace is not None:
        workspace_dict = {
            "root": report.workspace.root,
            "is_workspace": report.workspace.is_workspace,
            "crate_count": len(report.workspace.crates),
            "crates": [
                {
                    "name": c.name,
                    "lib_name": c.lib_name,
                    "root_dir": c.root_dir,
                    "lib_path": c.lib_path,
                    "manifest_path": c.manifest_path,
                }
                for c in report.workspace.crates
            ],
        }

    paradigms_dict: dict[str, int] | None = None
    if report.paradigms is not None:
        p = report.paradigms
        paradigms_dict = {
            "inline_cfg_test_files": p.inline_cfg_test_files,
            "cfg_compound_test_files": p.cfg_compound_test_files,
            "external_test_mod_files": p.external_test_mod_files,
            "doctest_files": p.doctest_files,
            "runnable_doctests": p.runnable_doctests,
            "trybuild_ui_files": p.trybuild_ui_files,
            "benchmark_files": p.benchmark_files,
            "example_files": p.example_files,
            "fixture_or_corpus_files": p.fixture_or_corpus_files,
            "slt_files": p.slt_files,
            "insta_snapshot_files": p.insta_snapshot_files,
            "mdtest_files": p.mdtest_files,
            "rgtest_files": p.rgtest_files,
            "test_case_files": p.test_case_files,
        }

    return {
        "tool": "py-llvm-cov",
        "tool_version": __version__,
        "language": "rust",
        "mode": report.mode,
        "repo_root": report.repo_root,
        "summary": summary_dict,
        "workspace": workspace_dict,
        "paradigms": paradigms_dict,
        "files": files_out,
        "warnings": list(report.warnings),
    }
