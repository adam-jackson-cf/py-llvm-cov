"""Zero-dependency CLI entrypoint for ``py-llvm-cov`` (``python -m py_llvm_cov``)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from py_llvm_cov import __version__
from py_llvm_cov.analyzer import analyze_repository
from py_llvm_cov.formatter import format_llvm_cov_report, to_enaible_json, to_lcov
from py_llvm_cov.merger import merge_reports
from py_llvm_cov.models import CoverageReport
from py_llvm_cov.parsers import parse_coverage_artifact


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="py-llvm-cov",
        description=(
            "Zero-dependency pure-Python port of cargo-llvm-cov (llvm-cov export) "
            "and cargo-tarpaulin coverage reporting with Rust workspace reachability."
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"py-llvm-cov {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # `report` subcommand: parse one or more artifacts and print llvm-cov table / JSON / LCOV.
    report_p = subparsers.add_parser(
        "report",
        help="Parse coverage artifact(s) (llvm-cov JSON, Tarpaulin, LCOV, Cobertura, Codecov) and render a report.",
    )
    report_p.add_argument(
        "artifacts",
        nargs="+",
        type=Path,
        help="Coverage artifact file path(s).",
    )
    report_p.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root used to remap absolute/CI paths to repo-relative paths.",
    )
    report_p.add_argument(
        "--include-external",
        action="store_true",
        help="Include ~/.cargo/registry and Rust stdlib paths instead of filtering them out.",
    )
    report_p.add_argument(
        "--summary-only",
        action="store_true",
        help="Show only the TOTAL summary row in text table output.",
    )
    report_p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit unified enaible JSON output.",
    )
    report_p.add_argument(
        "--lcov",
        action="store_true",
        dest="as_lcov",
        help="Emit LCOV lcov.info output.",
    )
    report_p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write output to a file instead of stdout.",
    )

    # `merge` subcommand: merge multiple coverage artifacts into one LCOV or JSON report.
    merge_p = subparsers.add_parser(
        "merge",
        help="Merge multiple coverage artifacts (LLVM JSON, LCOV, Cobertura, Tarpaulin, Codecov).",
    )
    merge_p.add_argument(
        "artifacts",
        nargs="+",
        type=Path,
        help="Two or more coverage artifact files to merge.",
    )
    merge_p.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root used to normalize and align file paths before merging.",
    )
    merge_p.add_argument(
        "--include-external",
        action="store_true",
        help="Include ~/.cargo/registry and Rust stdlib paths.",
    )
    merge_p.add_argument(
        "--format",
        choices=("table", "lcov", "json"),
        default="table",
        help="Output format for merged report (default: table).",
    )
    merge_p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write merged output to a file instead of stdout.",
    )

    # `analyze` subcommand: analyze a Rust repository (runtime artifacts + Rust workspace reachability).
    analyze_p = subparsers.add_parser(
        "analyze",
        help="Analyze a Rust repository with Cargo workspace graph, Rust lexer, and optional coverage artifacts.",
    )
    analyze_p.add_argument(
        "repo_root",
        nargs="?",
        type=Path,
        default=Path("."),
        help="Path to the Rust repository root (default: current directory).",
    )
    analyze_p.add_argument(
        "--artifact",
        action="append",
        type=Path,
        dest="artifacts",
        default=None,
        help="Coverage artifact file to incorporate (repeatable).",
    )
    analyze_p.add_argument(
        "--no-auto-discover",
        action="store_true",
        help="Do not auto-discover coverage artifacts in standard repo paths.",
    )
    analyze_p.add_argument(
        "--run-tests",
        action="store_true",
        help="Opt-in: run cargo llvm-cov (or cargo tarpaulin) in an isolated temp dir if no fresh JSON coverage exists.",
    )
    analyze_p.add_argument(
        "--timeout-seconds",
        type=float,
        default=300.0,
        help="Timeout in seconds for --run-tests coverage collection (default: 300).",
    )
    analyze_p.add_argument(
        "--prefer-tool",
        choices=("auto", "llvm-cov", "tarpaulin"),
        default="auto",
        help="Preferred coverage runner for --run-tests (default: auto).",
    )
    analyze_p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit unified enaible JSON output.",
    )
    analyze_p.add_argument(
        "--lcov",
        action="store_true",
        dest="as_lcov",
        help="Emit LCOV output for measured files.",
    )
    analyze_p.add_argument(
        "--summary-only",
        action="store_true",
        help="Show summary only in text output.",
    )
    analyze_p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write output to a file instead of stdout.",
    )

    return parser


def _render_report(
    report: CoverageReport,
    *,
    as_json: bool = False,
    as_lcov: bool = False,
    summary_only: bool = False,
) -> str:
    if as_json:
        return json.dumps(to_enaible_json(report), indent=2) + "\n"
    if as_lcov:
        return to_lcov(report)

    if report.mode == "static_reachability":
        prod = [f for f in report.files if f.role == "production"]
        reached = sum(
            1
            for f in prod
            if f.reachability is not None and f.reachability.primary != "unreached"
        )
        lines = [
            f"Repository: {report.repo_root or '.'}",
            "Mode: static_reachability (no runtime coverage artifact; coverage_pct=unmeasured)",
            f"Production Rust files: {len(prod)} (statically reached: {reached})",
        ]
        if report.workspace is not None:
            lines.append(f"Cargo crates: {len(report.workspace.crates)}")
        if report.paradigms is not None:
            p = report.paradigms
            lines.append(
                f"Paradigms: inline_cfg_test_files={p.inline_cfg_test_files}, "
                f"cfg_compound_test_files={p.cfg_compound_test_files}, "
                f"runnable_doctests={p.runnable_doctests}, "
                f"trybuild_ui={p.trybuild_ui_files}, "
                f"benchmarks={p.benchmark_files}, "
                f"slt={p.slt_files}, "
                f"insta_snaps={p.insta_snapshot_files}, "
                f"mdtest={p.mdtest_files}, "
                f"fixtures_excluded={p.fixture_or_corpus_files}"
            )
        return "\n".join(lines) + "\n"

    return format_llvm_cov_report(report, summary_only=summary_only)


def _write_output(rendered: str, output_path: Path | None, stdout: TextIO) -> None:
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        stdout.write(rendered)


def _cmd_report(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    reports: list[CoverageReport] = []
    for art in args.artifacts:
        if not art.is_file():
            print(f"error: Coverage artifact not found: {art}", file=stderr)
            return 2
        try:
            reports.append(
                parse_coverage_artifact(
                    art,
                    repo_root=args.repo_root,
                    exclude_external=not args.include_external,
                )
            )
        except (OSError, ValueError) as exc:
            print(f"error: Failed to parse {art}: {exc}", file=stderr)
            return 2

    merged = merge_reports(reports)
    rendered = _render_report(
        merged,
        as_json=args.as_json,
        as_lcov=args.as_lcov,
        summary_only=args.summary_only,
    )
    _write_output(rendered, args.output, stdout)
    return 0


def _cmd_merge(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    reports: list[CoverageReport] = []
    for art in args.artifacts:
        if not art.is_file():
            print(f"error: Coverage artifact not found: {art}", file=stderr)
            return 2
        try:
            reports.append(
                parse_coverage_artifact(
                    art,
                    repo_root=args.repo_root,
                    exclude_external=not args.include_external,
                )
            )
        except (OSError, ValueError) as exc:
            print(f"error: Failed to parse {art}: {exc}", file=stderr)
            return 2

    merged = merge_reports(reports)
    rendered = _render_report(
        merged,
        as_json=args.format == "json",
        as_lcov=args.format == "lcov",
    )
    _write_output(rendered, args.output, stdout)
    return 0


def _cmd_analyze(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    repo_root: Path = args.repo_root
    if not repo_root.is_dir():
        print(f"error: Repository directory not found: {repo_root}", file=stderr)
        return 2
    if args.artifacts:
        for art in args.artifacts:
            if not art.is_file():
                print(f"error: Coverage artifact not found: {art}", file=stderr)
                return 2

    report = analyze_repository(
        repo_root,
        artifacts=args.artifacts,
        auto_discover=not args.no_auto_discover,
        run_tests=bool(args.run_tests),
        timeout_seconds=float(args.timeout_seconds),
        prefer_tool=args.prefer_tool,
    )
    rendered = _render_report(
        report,
        as_json=args.as_json,
        as_lcov=args.as_lcov,
        summary_only=args.summary_only,
    )
    _write_output(rendered, args.output, stdout)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint returning a POSIX exit code."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    if args.command == "report":
        return _cmd_report(args, stdout=out_stream, stderr=err_stream)
    if args.command == "merge":
        return _cmd_merge(args, stdout=out_stream, stderr=err_stream)
    if args.command == "analyze":
        return _cmd_analyze(args, stdout=out_stream, stderr=err_stream)
    parser.error(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
