"""Multi-artifact coverage report merging (LLVM JSON, LCOV, Cobertura, Tarpaulin, Codecov)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from py_llvm_cov.llvm_segments import aggregate_summaries, summarize_functions
from py_llvm_cov.models import (
    BranchCoverage,
    CoverageReport,
    CoverageSummary,
    FileCoverage,
    FunctionCoverage,
    MetricSummary,
)


def _merge_file_group(records: Sequence[FileCoverage]) -> FileCoverage:
    """Merge multiple ``FileCoverage`` records for the same normalized filename."""
    if len(records) == 1:
        return records[0]

    filename = records[0].filename
    measured = [r for r in records if r.status == "measured"]
    if not measured:
        return records[0]

    # 1. Line hits: sum execution counts across runs while preserving 0-hit executable lines.
    merged_line_hits: dict[int, int] = {}
    for rec in measured:
        for line_no, hits in rec.line_hits.items():
            merged_line_hits[line_no] = merged_line_hits.get(line_no, 0) + hits

    if merged_line_hits:
        lines_metric = MetricSummary(
            count=len(merged_line_hits),
            covered=sum(1 for c in merged_line_hits.values() if c > 0),
        )
    else:
        # Summary-only records (no per-line hits available): take max count & covered.
        max_count = max(r.summary.lines.count for r in measured)
        max_cov = min(max_count, max(r.summary.lines.covered for r in measured))
        lines_metric = MetricSummary(count=max_count, covered=max_cov)

    # 2. Functions: merge by (start_line, name) summing execution counts.
    fn_accum: dict[tuple[int, str], list[FunctionCoverage]] = defaultdict(list)
    for rec in measured:
        for fn in rec.functions:
            fn_accum[(fn.start_line, fn.name)].append(fn)

    merged_fns: list[FunctionCoverage] = []
    for (_, _), group in sorted(fn_accum.items()):
        first = group[0]
        total_count = sum(f.count for f in group)
        max_insts = max(f.instantiations for f in group)
        cov_insts = min(
            max_insts,
            max(f.covered_instantiations for f in group)
            if total_count > 0
            else 0,
        )
        if total_count > 0 and cov_insts == 0:
            cov_insts = 1
        merged_fns.append(
            FunctionCoverage(
                name=first.name,
                filename=filename,
                start_line=first.start_line,
                start_col=first.start_col,
                end_line=first.end_line,
                end_col=first.end_col,
                count=total_count,
                instantiations=max_insts,
                covered_instantiations=cov_insts,
            )
        )

    if merged_fns:
        fn_metric, inst_metric = summarize_functions(merged_fns)
    else:
        max_fn_c = max(r.summary.functions.count for r in measured)
        max_fn_cov = min(max_fn_c, max(r.summary.functions.covered for r in measured))
        fn_metric = MetricSummary(max_fn_c, max_fn_cov)
        max_inst_c = max(r.summary.instantiations.count for r in measured)
        max_inst_cov = min(max_inst_c, max(r.summary.instantiations.covered for r in measured))
        inst_metric = MetricSummary(max_inst_c, max_inst_cov)

    # 3. Branches: merge by (line_start, col_start, line_end, col_end).
    br_accum: dict[tuple[int, int, int, int], tuple[int, int, int]] = {}
    for rec in measured:
        for br in rec.branches:
            key = (br.line_start, br.col_start, br.line_end, br.col_end)
            prev_t, prev_f, _ = br_accum.get(key, (0, 0, br.kind))
            br_accum[key] = (prev_t + br.true_count, prev_f + br.false_count, br.kind)

    merged_branches = tuple(
        BranchCoverage(
            line_start=k[0],
            col_start=k[1],
            line_end=k[2],
            col_end=k[3],
            true_count=v[0],
            false_count=v[1],
            kind=v[2],
        )
        for k, v in sorted(br_accum.items())
    )
    if merged_branches:
        branches_metric = MetricSummary(
            count=sum(b.total_outcomes for b in merged_branches),
            covered=sum(b.covered_outcomes for b in merged_branches),
        )
    else:
        max_br_c = max(r.summary.branches.count for r in measured)
        max_br_cov = min(max_br_c, max(r.summary.branches.covered for r in measured))
        branches_metric = MetricSummary(max_br_c, max_br_cov)

    # 4. Regions: merge identical segment spans if available, otherwise take best summary.
    region_spans: dict[tuple[int, int], int] = {}
    for rec in measured:
        for seg in rec.segments:
            if seg.has_count and seg.is_region_entry and not seg.is_gap_region:
                key_r = (seg.line, seg.col)
                region_spans[key_r] = region_spans.get(key_r, 0) + seg.count
    if region_spans:
        regions_metric = MetricSummary(
            count=len(region_spans),
            covered=sum(1 for c in region_spans.values() if c > 0),
        )
    else:
        max_reg_c = max(r.summary.regions.count for r in measured)
        max_reg_cov = min(max_reg_c, max(r.summary.regions.covered for r in measured))
        regions_metric = MetricSummary(max_reg_c, max_reg_cov)

    summary = CoverageSummary(
        lines=lines_metric,
        regions=regions_metric,
        functions=fn_metric,
        instantiations=inst_metric,
        branches=branches_metric,
    )

    # Preserve static metadata if any record carried it.
    first_role = measured[0].role
    crate_name = next((r.crate_name for r in records if r.crate_name is not None), None)
    reachability = next((r.reachability for r in records if r.reachability is not None), None)
    rust_analysis = next((r.rust_analysis for r in records if r.rust_analysis is not None), None)

    return FileCoverage(
        filename=filename,
        status="measured",
        role=first_role,
        crate_name=crate_name,
        line_hits=merged_line_hits,
        summary=summary,
        functions=tuple(merged_fns),
        branches=merged_branches,
        segments=measured[0].segments if len(measured) == 1 else (),
        reachability=reachability,
        rust_analysis=rust_analysis,
    )


def merge_reports(reports: Sequence[CoverageReport]) -> CoverageReport:
    """Merge multiple ``CoverageReport`` instances deterministically into one report."""
    if not reports:
        return CoverageReport(files=(), summary=CoverageSummary(), mode="runtime", source_format="merged")
    if len(reports) == 1:
        return reports[0]

    grouped: dict[str, list[FileCoverage]] = defaultdict(list)
    warnings: list[str] = []
    formats: list[str] = []
    repo_root: str | None = None

    for rep in reports:
        if rep.repo_root and repo_root is None:
            repo_root = rep.repo_root
        if rep.source_format not in formats:
            formats.append(rep.source_format)
        warnings.extend(rep.warnings)
        for f in rep.files:
            grouped[f.filename].append(f)

    merged_files = tuple(
        _merge_file_group(grouped[name]) for name in sorted(grouped.keys())
    )
    measured_files = [f for f in merged_files if f.status == "measured"]
    total_summary = aggregate_summaries(f.summary for f in measured_files)

    has_measured = bool(measured_files)
    has_unmeasured = any(f.status == "unmeasured" for f in merged_files)
    if has_measured and has_unmeasured:
        mode = "hybrid"
    elif has_measured:
        mode = "runtime"
    else:
        mode = "static_reachability"

    source_format = formats[0] if len(formats) == 1 else "merged(" + "+".join(formats) + ")"
    return CoverageReport(
        files=merged_files,
        summary=total_summary,
        mode=mode,  # type: ignore[arg-type]
        source_format=source_format,
        repo_root=repo_root,
        warnings=tuple(warnings),
    )
