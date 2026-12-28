"""Exact LLVM ``CoverageMapping`` segment-span expansion and summary computation.

Implements both halves of LLVM's ``llvm-cov`` accounting from
``llvm/lib/ProfileData/Coverage/CoverageMapping.cpp`` and
``llvm/tools/llvm-cov/CoverageSummaryInfo.cpp``:

1. **Per-file segment-span expansion** (``LineCoverageIterator`` / ``LineCoverageStats``):
   Expands ``file["segments"]`` tuples ``[line, col, count, hasCount, isRegionEntry,
   isGapRegion]`` across interior lines of every covered and uncovered region, producing
   exact per-line execution counts matching ``llvm-cov export --format=lcov`` (``DA:``).
2. **Per-function instantiation-group summary accounting** (``FileCoverageSummary::get``):
   Groups generic/monomorphized instantiations in ``data[].functions[]`` by their primary
   source span, selects the best-covered instantiation representative, and aggregates
   per-function metrics into file and report totals matching ``llvm-cov report`` and
   ``cargo llvm-cov --summary-only`` to **0.00 pp**.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from py_llvm_cov.models import (
    BranchCoverage,
    CoverageSegment,
    CoverageSummary,
    FunctionCoverage,
    MetricSummary,
)

# Defensive upper bounds preventing crafted JSON OOM DoS during segment/region line expansion.
MAX_LINE_NUMBER = 2_000_000
MAX_SPAN_LINES = 500_000


def _require_strict_int(
    value: Any,
    *,
    field: str,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Validate that *value* is a true ``int`` (never ``bool`` or ``float``/``Infinity``)."""
    if type(value) is not int:
        raise ValueError(f"Expected integer for {field}, got {type(value).__name__}: {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"Value for {field} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"Value for {field} exceeds maximum {max_value}: {value}")
    return value


def _require_strict_bool(value: Any, *, field: str) -> bool:
    """Validate an LLVM JSON boolean flag (accepts ``bool`` or integer ``0``/``1``)."""
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(f"Expected boolean for {field}, got {type(value).__name__}: {value!r}")


@dataclass(frozen=True)
class ExpandedFileStats:
    """Result of expanding LLVM segments/branches for a single file."""

    line_hits: dict[int, int]
    lines: MetricSummary
    regions: MetricSummary
    branches: MetricSummary


@dataclass(frozen=True)
class FunctionGroupFileSummary:
    """LLVM ``FileCoverageSummary`` computed directly from ``data[].functions[]``."""

    functions: tuple[FunctionCoverage, ...]
    lines: MetricSummary
    regions: MetricSummary
    functions_metric: MetricSummary
    instantiations_metric: MetricSummary
    branches: MetricSummary


def parse_raw_segment(raw: Sequence[Any]) -> CoverageSegment:
    """Parse an LLVM JSON segment tuple (v2.0.0 5-tuple or v2.0.1+/v3.1.0 6-tuple)."""
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        raise ValueError(f"Invalid LLVM coverage segment (expected list/tuple): {raw!r}")
    if len(raw) < 5:
        raise ValueError(f"Invalid LLVM coverage segment (expected >=5 items): {raw!r}")
    line = _require_strict_int(raw[0], field="segment.line", min_value=1, max_value=MAX_LINE_NUMBER)
    col = _require_strict_int(raw[1], field="segment.col", min_value=0)
    count = _require_strict_int(raw[2], field="segment.count", min_value=0)
    has_count = _require_strict_bool(raw[3], field="segment.hasCount")
    is_region_entry = _require_strict_bool(raw[4], field="segment.isRegionEntry")
    is_gap_region = (
        _require_strict_bool(raw[5], field="segment.isGapRegion") if len(raw) >= 6 else False
    )
    return CoverageSegment(
        line=line,
        col=col,
        count=count,
        has_count=has_count,
        is_region_entry=is_region_entry,
        is_gap_region=is_gap_region,
    )


def _is_start_of_region(seg: CoverageSegment) -> bool:
    return (not seg.is_gap_region) and seg.has_count and seg.is_region_entry


def _is_start_of_skipped_region(seg: CoverageSegment) -> bool:
    return (not seg.has_count) and seg.is_region_entry


def _line_stats_from_segments(
    line_segments: Sequence[CoverageSegment],
    wrapped_segment: CoverageSegment | None,
) -> tuple[bool, int]:
    """Compute ``(is_mapped, execution_count)`` for one line using LLVM's exact rules."""
    has_wrapped = (
        wrapped_segment is not None
        and wrapped_segment.has_count
        and not wrapped_segment.is_gap_region
    )

    wrapped_ends_at_col1 = (
        bool(line_segments)
        and line_segments[0].col == 1
        and (not line_segments[0].has_count or line_segments[0].is_gap_region)
    )
    if wrapped_ends_at_col1:
        has_wrapped = False

    wrapped_replaced_at_col1 = (
        bool(line_segments)
        and line_segments[0].col == 1
        and line_segments[0].has_count
        and not line_segments[0].is_gap_region
    )

    region_entries = [s for s in line_segments if _is_start_of_region(s)]
    non_gap_counted = [s for s in line_segments if s.has_count and not s.is_gap_region]
    has_non_gap_continuation = any(
        s.has_count and not s.is_gap_region and not s.is_region_entry for s in line_segments
    )

    is_mapped = has_wrapped or bool(region_entries) or has_non_gap_continuation
    if not is_mapped:
        return False, 0

    if not has_wrapped and not region_entries and not non_gap_counted:
        return False, 0

    counts: list[int] = []
    if has_wrapped and not wrapped_replaced_at_col1 and wrapped_segment is not None:
        counts.append(wrapped_segment.count)
    for seg in non_gap_counted:
        counts.append(seg.count)

    if not counts:
        if wrapped_segment is not None and wrapped_segment.has_count:
            return True, wrapped_segment.count
        return False, 0

    return True, max(counts)


def expand_llvm_segments(
    segments: Iterable[CoverageSegment | Sequence[Any]],
    *,
    branches: Sequence[BranchCoverage] = (),
) -> ExpandedFileStats:
    """Expand LLVM coverage segments into per-line execution counts and summaries.

    Reproduces LLVM ``llvm-cov`` per-line execution counts (including interior lines of
    multi-line covered and uncovered regions) from raw ``segments[]`` entries while
    enforcing hard line/span bounds to prevent OOM DoS on crafted inputs.
    """
    parsed: list[CoverageSegment] = []
    for raw_seg in segments:
        if isinstance(raw_seg, CoverageSegment):
            _require_strict_int(
                raw_seg.line, field="segment.line", min_value=1, max_value=MAX_LINE_NUMBER
            )
            _require_strict_int(raw_seg.col, field="segment.col", min_value=0)
            _require_strict_int(raw_seg.count, field="segment.count", min_value=0)
            parsed.append(raw_seg)
        else:
            parsed.append(parse_raw_segment(raw_seg))

    if not parsed:
        branch_total = sum(b.total_outcomes for b in branches)
        branch_cov = sum(b.covered_outcomes for b in branches)
        return ExpandedFileStats(
            line_hits={},
            lines=MetricSummary(0, 0),
            regions=MetricSummary(0, 0),
            branches=MetricSummary(branch_total, branch_cov),
        )

    by_line: dict[int, list[CoverageSegment]] = defaultdict(list)
    region_total = 0
    region_covered = 0

    for seg in parsed:
        by_line[seg.line].append(seg)
        if _is_start_of_region(seg):
            region_total += 1
            if seg.count > 0:
                region_covered += 1

    sorted_seg_lines = sorted(by_line.keys())
    line_hits: dict[int, int] = {}
    wrapped: CoverageSegment | None = None

    for idx, cur_line in enumerate(sorted_seg_lines):
        if idx > 0 and wrapped is not None and wrapped.has_count and not wrapped.is_gap_region:
            prev_line = sorted_seg_lines[idx - 1]
            span = cur_line - prev_line
            if span > MAX_SPAN_LINES:
                raise ValueError(
                    f"LLVM segment span ({prev_line}..{cur_line}, {span} lines) "
                    f"exceeds maximum allowed span ({MAX_SPAN_LINES})"
                )
            for interior_line in range(prev_line + 1, cur_line):
                line_hits[interior_line] = wrapped.count

        cur_segs = by_line[cur_line]
        mapped, count = _line_stats_from_segments(cur_segs, wrapped)
        if mapped:
            line_hits[cur_line] = count

        wrapped = cur_segs[-1]
        if _is_start_of_skipped_region(wrapped):
            wrapped = CoverageSegment(
                line=wrapped.line,
                col=wrapped.col,
                count=0,
                has_count=False,
                is_region_entry=False,
                is_gap_region=False,
            )

    lines_total = len(line_hits)
    lines_covered = sum(1 for c in line_hits.values() if c > 0)

    branch_total = sum(b.total_outcomes for b in branches)
    branch_cov = sum(b.covered_outcomes for b in branches)

    return ExpandedFileStats(
        line_hits=line_hits,
        lines=MetricSummary(count=lines_total, covered=lines_covered),
        regions=MetricSummary(count=region_total, covered=region_covered),
        branches=MetricSummary(count=branch_total, covered=branch_cov),
    )


def parse_llvm_branches(raw_branches: Sequence[Any]) -> tuple[BranchCoverage, ...]:
    """Parse LLVM ``branches`` array entries.

    Each entry is ``[line_start, col_start, line_end, col_end, true_count,
    false_count, file_id, expanded_file_id, kind]``.
    """
    out: list[BranchCoverage] = []
    for entry in raw_branches:
        if not isinstance(entry, (list, tuple)) or len(entry) < 6:
            continue
        kind = (
            _require_strict_int(entry[8], field="branch.kind", min_value=0)
            if len(entry) >= 9
            else 4
        )
        if kind != 4:
            continue
        out.append(
            BranchCoverage(
                line_start=_require_strict_int(
                    entry[0], field="branch.line_start", min_value=1, max_value=MAX_LINE_NUMBER
                ),
                col_start=_require_strict_int(entry[1], field="branch.col_start", min_value=0),
                line_end=_require_strict_int(
                    entry[2], field="branch.line_end", min_value=1, max_value=MAX_LINE_NUMBER
                ),
                col_end=_require_strict_int(entry[3], field="branch.col_end", min_value=0),
                true_count=_require_strict_int(entry[4], field="branch.true_count", min_value=0),
                false_count=_require_strict_int(entry[5], field="branch.false_count", min_value=0),
                kind=kind,
            )
        )
    return tuple(out)


def compute_function_group_summaries(
    raw_functions: Sequence[Any],
) -> dict[str, FunctionGroupFileSummary]:
    """Compute exact LLVM ``FileCoverageSummary`` metrics from ``data[].functions[]``.

    Mirrors ``CoverageMapping::getInstantiationGroups`` + ``FunctionCoverageSummary::get``
    + ``FileCoverageSummary::addInstantiation``:
    - Instantiations of generic functions sharing ``(primary_filename, first_region_span)``
      are grouped into one logical function group, picking the best-covered instantiation
      representative for file-level summary accounting.
    - Enforces strict typing (no ``bool``/``Infinity``/non-dict entries) and hard bounds
      on region line spans to prevent OOM DoS.
    """
    groups_by_file: dict[
        str, dict[tuple[int, int, int, int], list[Mapping[str, Any]]]
    ] = defaultdict(lambda: defaultdict(list))

    for fn in raw_functions:
        if not isinstance(fn, Mapping):
            continue
        filenames = fn.get("filenames")
        if not isinstance(filenames, list) or not filenames or not isinstance(filenames[0], str):
            continue
        primary_file = filenames[0]
        if not primary_file:
            continue
        regions_raw = fn.get("regions")
        regions = regions_raw if isinstance(regions_raw, list) else []

        start_line = start_col = end_line = end_col = 0
        for reg in regions:
            if isinstance(reg, (list, tuple)) and len(reg) >= 6:
                fid = _require_strict_int(reg[5], field="region.file_id", min_value=0)
                if fid == 0:
                    start_line = _require_strict_int(
                        reg[0], field="region.line_start", min_value=1, max_value=MAX_LINE_NUMBER
                    )
                    start_col = _require_strict_int(reg[1], field="region.col_start", min_value=0)
                    end_line = _require_strict_int(
                        reg[2], field="region.line_end", min_value=1, max_value=MAX_LINE_NUMBER
                    )
                    end_col = _require_strict_int(reg[3], field="region.col_end", min_value=0)
                    break
        if (
            start_line == 0
            and regions
            and isinstance(regions[0], (list, tuple))
            and len(regions[0]) >= 4
        ):
            start_line = _require_strict_int(
                regions[0][0], field="region.line_start", min_value=1, max_value=MAX_LINE_NUMBER
            )
            start_col = _require_strict_int(regions[0][1], field="region.col_start", min_value=0)
            end_line = _require_strict_int(
                regions[0][2], field="region.line_end", min_value=1, max_value=MAX_LINE_NUMBER
            )
            end_col = _require_strict_int(regions[0][3], field="region.col_end", min_value=0)

        span_key = (start_line, start_col, end_line, end_col)
        groups_by_file[primary_file][span_key].append(fn)

    file_fn_records: dict[str, list[FunctionCoverage]] = defaultdict(list)
    file_reg_total: dict[str, int] = defaultdict(int)
    file_reg_cov: dict[str, int] = defaultdict(int)
    file_line_total: dict[str, int] = defaultdict(int)
    file_line_cov: dict[str, int] = defaultdict(int)
    file_br_total: dict[str, int] = defaultdict(int)
    file_br_cov: dict[str, int] = defaultdict(int)

    for primary_file, span_map in groups_by_file.items():
        for span_key in sorted(span_map.keys()):
            insts = span_map[span_key]
            raw_name = insts[0].get("name")
            rep_name = raw_name if isinstance(raw_name, str) else ""
            inst_counts: list[int] = []
            for inst in insts:
                raw_cnt = inst.get("count", 0)
                inst_counts.append(
                    _require_strict_int(raw_cnt, field="function.count", min_value=0)
                )
            total_fn_count = sum(inst_counts)
            covered_insts = sum(1 for c in inst_counts if c > 0)

            file_fn_records[primary_file].append(
                FunctionCoverage(
                    name=rep_name,
                    filename=primary_file,
                    start_line=span_key[0],
                    start_col=span_key[1],
                    end_line=span_key[2],
                    end_col=span_key[3],
                    count=total_fn_count,
                    instantiations=len(insts),
                    covered_instantiations=covered_insts,
                )
            )

            best_key: tuple[int, int, int, int] | None = None
            best_regs: dict[str, tuple[int, int]] = {}
            best_lines: dict[str, tuple[int, int]] = {}
            best_branches: dict[str, tuple[int, int]] = {}

            for idx, inst in enumerate(insts):
                raw_fnames = inst.get("filenames")
                fnames = (
                    [x if isinstance(x, str) else "" for x in raw_fnames]
                    if isinstance(raw_fnames, list)
                    else []
                )
                inst_reg_tot: dict[str, int] = defaultdict(int)
                inst_reg_cov: dict[str, int] = defaultdict(int)
                inst_line_hits: dict[str, dict[int, int]] = defaultdict(dict)
                inst_br_tot: dict[str, int] = defaultdict(int)
                inst_br_cov: dict[str, int] = defaultdict(int)

                inst_regions = inst.get("regions")
                for reg in inst_regions if isinstance(inst_regions, list) else ():
                    if not isinstance(reg, (list, tuple)) or len(reg) < 8:
                        continue
                    l1 = _require_strict_int(
                        reg[0], field="region.line_start", min_value=1, max_value=MAX_LINE_NUMBER
                    )
                    l2 = _require_strict_int(
                        reg[2], field="region.line_end", min_value=1, max_value=MAX_LINE_NUMBER
                    )
                    cnt = _require_strict_int(reg[4], field="region.count", min_value=0)
                    fid = _require_strict_int(reg[5], field="region.file_id", min_value=0)
                    kind = _require_strict_int(reg[7], field="region.kind", min_value=0)
                    if kind != 0 or fid >= len(fnames):
                        continue
                    target_file = fnames[fid]
                    if not target_file:
                        continue
                    if l2 < l1:
                        continue
                    span = l2 - l1
                    if span > MAX_SPAN_LINES:
                        raise ValueError(
                            f"LLVM region span ({l1}..{l2}, {span} lines) "
                            f"exceeds maximum allowed span ({MAX_SPAN_LINES})"
                        )
                    inst_reg_tot[target_file] += 1
                    if cnt > 0:
                        inst_reg_cov[target_file] += 1
                    lm = inst_line_hits[target_file]
                    for ln in range(l1, l2 + 1):
                        prev = lm.get(ln)
                        lm[ln] = cnt if prev is None else max(prev, cnt)

                inst_branches = inst.get("branches")
                for br in inst_branches if isinstance(inst_branches, list) else ():
                    if not isinstance(br, (list, tuple)) or len(br) < 9:
                        continue
                    kind = _require_strict_int(br[8], field="branch.kind", min_value=0)
                    if kind != 4:
                        continue
                    fid = _require_strict_int(br[6], field="branch.file_id", min_value=0)
                    if fid >= len(fnames):
                        continue
                    target_file = fnames[fid]
                    if not target_file:
                        continue
                    tc = _require_strict_int(br[4], field="branch.true_count", min_value=0)
                    fc = _require_strict_int(br[5], field="branch.false_count", min_value=0)
                    inst_br_tot[target_file] += 2
                    inst_br_cov[target_file] += int(tc > 0) + int(fc > 0)

                total_cov_regs = sum(inst_reg_cov.values())
                total_cov_lines = sum(
                    sum(1 for c in lm.values() if c > 0) for lm in inst_line_hits.values()
                )
                inst_count = inst_counts[idx]
                cand_key = (total_cov_regs, total_cov_lines, inst_count, -idx)
                if best_key is None or cand_key > best_key:
                    best_key = cand_key
                    best_regs = {
                        tf: (inst_reg_tot[tf], inst_reg_cov.get(tf, 0))
                        for tf in inst_reg_tot
                    }
                    best_lines = {
                        tf: (len(lm), sum(1 for c in lm.values() if c > 0))
                        for tf, lm in inst_line_hits.items()
                    }
                    best_branches = {
                        tf: (inst_br_tot[tf], inst_br_cov.get(tf, 0))
                        for tf in inst_br_tot
                    }

            for target_file, (rt, rc) in best_regs.items():
                file_reg_total[target_file] += rt
                file_reg_cov[target_file] += rc
            for target_file, (lt, lc) in best_lines.items():
                file_line_total[target_file] += lt
                file_line_cov[target_file] += lc
            for target_file, (bt, bc) in best_branches.items():
                file_br_total[target_file] += bt
                file_br_cov[target_file] += bc

    all_files = (
        set(file_fn_records.keys())
        | set(file_reg_total.keys())
        | set(file_line_total.keys())
        | set(file_br_total.keys())
    )
    out: dict[str, FunctionGroupFileSummary] = {}
    for filename in all_files:
        fns = tuple(file_fn_records.get(filename, ()))
        fn_metric, inst_metric = summarize_functions(fns)
        out[filename] = FunctionGroupFileSummary(
            functions=fns,
            lines=MetricSummary(file_line_total.get(filename, 0), file_line_cov.get(filename, 0)),
            regions=MetricSummary(file_reg_total.get(filename, 0), file_reg_cov.get(filename, 0)),
            functions_metric=fn_metric,
            instantiations_metric=inst_metric,
            branches=MetricSummary(file_br_total.get(filename, 0), file_br_cov.get(filename, 0)),
        )
    return out


def group_llvm_functions(
    raw_functions: Sequence[Any],
) -> dict[str, tuple[FunctionCoverage, ...]]:
    """Group LLVM function instantiations into deduplicated source functions per file."""
    summaries = compute_function_group_summaries(raw_functions)
    return {fn: s.functions for fn, s in summaries.items()}


def summarize_functions(
    functions: Sequence[FunctionCoverage],
) -> tuple[MetricSummary, MetricSummary]:
    """Compute ``(functions_summary, instantiations_summary)`` from grouped functions."""
    fn_total = len(functions)
    fn_covered = sum(1 for f in functions if f.covered)
    inst_total = sum(f.instantiations for f in functions)
    inst_covered = sum(f.covered_instantiations for f in functions)
    return (
        MetricSummary(count=fn_total, covered=fn_covered),
        MetricSummary(count=inst_total, covered=inst_covered),
    )


def aggregate_summaries(summaries: Iterable[CoverageSummary]) -> CoverageSummary:
    """Sum per-file ``CoverageSummary`` objects into a report-level total summary."""
    lines_c = lines_cov = 0
    reg_c = reg_cov = 0
    fn_c = fn_cov = 0
    inst_c = inst_cov = 0
    br_c = br_cov = 0

    for s in summaries:
        lines_c += s.lines.count
        lines_cov += s.lines.covered
        reg_c += s.regions.count
        reg_cov += s.regions.covered
        fn_c += s.functions.count
        fn_cov += s.functions.covered
        inst_c += s.instantiations.count
        inst_cov += s.instantiations.covered
        br_c += s.branches.count
        br_cov += s.branches.covered

    return CoverageSummary(
        lines=MetricSummary(lines_c, lines_cov),
        regions=MetricSummary(reg_c, reg_cov),
        functions=MetricSummary(fn_c, fn_cov),
        instantiations=MetricSummary(inst_c, inst_cov),
        branches=MetricSummary(br_c, br_cov),
    )
