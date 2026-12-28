"""Zero-dependency parsers for Rust/LLVM coverage artifact formats.

Supported formats:
- ``llvm-cov export`` JSON (v2.0.0, v2.0.1, v3.1.0; full segments and ``--summary-only``)
- ``cargo-tarpaulin`` JSON (``--out Json``)
- Coveralls JSON (``cargo tarpaulin --out Coveralls`` / Coveralls API payloads)
- Codecov JSON (v1/v2 ``coverage`` map as uploaded by ``cargo-llvm-cov`` -> Codecov)
- LCOV (``lcov.info``)
- Cobertura XML (``cobertura.xml``)
"""

from __future__ import annotations

import contextlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from py_llvm_cov.llvm_segments import (
    MAX_LINE_NUMBER,
    aggregate_summaries,
    compute_function_group_summaries,
    expand_llvm_segments,
    parse_llvm_branches,
    parse_raw_segment,
    summarize_functions,
)
from py_llvm_cov.models import (
    BranchCoverage,
    CoverageReport,
    CoverageSegment,
    CoverageSummary,
    FileCoverage,
    FunctionCoverage,
    MetricSummary,
)
from py_llvm_cov.paths import is_external_rust_path, normalize_coverage_path
from py_llvm_cov.xml_safety import parse_xml_safe


def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"Invalid non-standard JSON numeric constant: {constant}")


def _strict_int(
    value: Any,
    *,
    field: str,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Validate that *value* is a true ``int`` (rejecting ``bool``, floats, and ``Infinity``)."""
    if type(value) is not int:
        raise ValueError(f"Expected integer for {field}, got {type(value).__name__}: {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"Value for {field} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"Value for {field} exceeds maximum {max_value}: {value}")
    return value


def _join_tarpaulin_path_components(components: Sequence[str]) -> str:
    """Join ``cargo-tarpaulin`` JSON path component arrays across POSIX and Windows roots."""
    if not components:
        return ""
    first = components[0].replace("\\", "/")
    # Windows drive root e.g. ["C:\\", "Users", "repo", "src", "lib.rs"] or ["C:", "Users", ...]
    if len(first) >= 2 and first[0].isalpha() and first[1] == ":":
        drive = first[:2]
        first_rest = first[2:].strip("/")
        rest_parts = [p.replace("\\", "/").strip("/") for p in components[1:]]
        cleaned = [p for p in (first_rest, *rest_parts) if p]
        return f"{drive}/" + "/".join(cleaned)
    has_leading_root = first in ("", "/") or first.startswith("/")
    parts = [p.replace("\\", "/").strip("/") for p in components]
    cleaned = [p for p in parts if p]
    if not cleaned:
        return "/" if has_leading_root else ""
    return ("/" if has_leading_root else "") + "/".join(cleaned)


def _load_json_input(path_or_data: Path | str | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(path_or_data, Mapping):
        return dict(path_or_data)
    if isinstance(path_or_data, Path):
        raw = json.loads(
            path_or_data.read_text(encoding="utf-8-sig"),
            parse_constant=_reject_json_constant,
        )
    else:
        stripped = path_or_data.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            raw = json.loads(path_or_data, parse_constant=_reject_json_constant)
        else:
            raw = json.loads(
                Path(path_or_data).read_text(encoding="utf-8-sig"),
                parse_constant=_reject_json_constant,
            )
    if not isinstance(raw, dict):
        raise ValueError("Expected top-level JSON object for coverage report")
    return raw


def _load_text_input(path_or_text: Path | str) -> str:
    if isinstance(path_or_text, Path):
        return path_or_text.read_text(encoding="utf-8-sig")
    if "\n" in path_or_text or "\r" in path_or_text or path_or_text.lstrip().startswith("<"):
        return path_or_text
    candidate = Path(path_or_text)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8-sig")
    return path_or_text


def _metric_from_dict(raw: Any) -> MetricSummary:
    if not isinstance(raw, Mapping):
        return MetricSummary()
    return MetricSummary(
        count=_strict_int(raw.get("count", 0), field="summary.count", min_value=0),
        covered=_strict_int(raw.get("covered", 0), field="summary.covered", min_value=0),
    )


def parse_llvm_cov_json(
    path_or_data: Path | str | Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Parse ``llvm-cov export`` / ``cargo llvm-cov --json`` output with full segment expansion.

    Supports LLVM JSON export versions 2.0.0, 2.0.1, and 3.1.0, as well as
    ``--summary-only`` JSON exports where ``segments`` is omitted.
    """
    payload = _load_json_input(path_or_data)
    data_entries = payload.get("data")
    if not isinstance(data_entries, list):
        raise ValueError("Invalid llvm-cov JSON: missing 'data' array")

    file_records: list[FileCoverage] = []
    warnings: list[str] = []

    for entry in data_entries:
        if not isinstance(entry, Mapping):
            continue
        raw_functions = entry.get("functions")
        fn_group_summaries = (
            compute_function_group_summaries(raw_functions)
            if isinstance(raw_functions, list)
            else {}
        )

        raw_files = entry.get("files")
        if not isinstance(raw_files, list):
            continue

        for raw_file in raw_files:
            if not isinstance(raw_file, Mapping):
                continue
            raw_filename = raw_file.get("filename")
            if not isinstance(raw_filename, str) or not raw_filename:
                continue
            if exclude_external and is_external_rust_path(raw_filename):
                continue

            norm_filename = normalize_coverage_path(
                raw_filename,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
            )

            raw_segments = raw_file.get("segments")
            raw_branches = raw_file.get("branches")
            branches = parse_llvm_branches(raw_branches) if isinstance(raw_branches, list) else ()
            fn_group = fn_group_summaries.get(raw_filename)
            file_fns = fn_group.functions if fn_group is not None else ()
            # Remap function filenames to match normalized filename.
            if file_fns and norm_filename != raw_filename:
                file_fns = tuple(
                    FunctionCoverage(
                        name=f.name,
                        filename=norm_filename,
                        start_line=f.start_line,
                        start_col=f.start_col,
                        end_line=f.end_line,
                        end_col=f.end_col,
                        count=f.count,
                        instantiations=f.instantiations,
                        covered_instantiations=f.covered_instantiations,
                    )
                    for f in file_fns
                )

            raw_summary = raw_file.get("summary")
            segments: tuple[CoverageSegment, ...] = ()

            if isinstance(raw_segments, list) and raw_segments:
                segments = tuple(parse_raw_segment(s) for s in raw_segments)
                expanded = expand_llvm_segments(segments, branches=branches)
                line_hits = expanded.line_hits

                if fn_group is not None and (
                    fn_group.lines.count > 0 or fn_group.regions.count > 0
                ):
                    # Exact LLVM FileCoverageSummary semantics from function instantiation
                    # groups (handles nested co-located regions and closures sharing a line).
                    lines_metric = fn_group.lines
                    regions_metric = fn_group.regions
                    fn_metric = fn_group.functions_metric
                    inst_metric = fn_group.instantiations_metric
                    branches_metric = (
                        fn_group.branches
                        if fn_group.branches.count > 0
                        else expanded.branches
                    )
                else:
                    lines_metric = expanded.lines
                    regions_metric = expanded.regions
                    branches_metric = expanded.branches
                    if file_fns:
                        fn_metric, inst_metric = summarize_functions(file_fns)
                    elif isinstance(raw_summary, Mapping):
                        fn_metric = _metric_from_dict(raw_summary.get("functions"))
                        inst_metric = _metric_from_dict(raw_summary.get("instantiations"))
                    else:
                        fn_metric = MetricSummary()
                        inst_metric = MetricSummary()

                if (
                    branches_metric.count == 0
                    and isinstance(raw_summary, Mapping)
                    and isinstance(raw_summary.get("branches"), Mapping)
                ):
                    branches_metric = _metric_from_dict(raw_summary.get("branches"))

                summary = CoverageSummary(
                    lines=lines_metric,
                    regions=regions_metric,
                    functions=fn_metric,
                    instantiations=inst_metric,
                    branches=branches_metric,
                )
            elif isinstance(raw_summary, Mapping):
                # Summary-only export (`cargo llvm-cov --json --summary-only`).
                line_hits = {}
                summary = CoverageSummary(
                    lines=_metric_from_dict(raw_summary.get("lines")),
                    regions=_metric_from_dict(raw_summary.get("regions")),
                    functions=_metric_from_dict(raw_summary.get("functions")),
                    instantiations=_metric_from_dict(raw_summary.get("instantiations")),
                    branches=_metric_from_dict(raw_summary.get("branches")),
                )
            else:
                line_hits = {}
                summary = CoverageSummary()
                warnings.append(f"File entry without segments or summary: {norm_filename}")

            file_records.append(
                FileCoverage(
                    filename=norm_filename,
                    status="measured",
                    line_hits=line_hits,
                    summary=summary,
                    functions=file_fns,
                    branches=branches,
                    segments=segments,
                )
            )

    # Deduplicate if multiple `data` objects cover the same file via merge_reports semantics.
    if len({f.filename for f in file_records}) != len(file_records):
        from py_llvm_cov.merger import merge_reports

        sub_reports = [
            CoverageReport(files=(f,), summary=f.summary, source_format="llvm-cov-json")
            for f in file_records
        ]
        merged = merge_reports(sub_reports)
        return CoverageReport(
            files=merged.files,
            summary=merged.summary,
            mode="runtime",
            source_format="llvm-cov-json",
            repo_root=str(repo_root) if repo_root else None,
            warnings=tuple(warnings) + merged.warnings,
        )

    file_records.sort(key=lambda f: f.filename)
    total_summary = aggregate_summaries(f.summary for f in file_records)
    return CoverageReport(
        files=tuple(file_records),
        summary=total_summary,
        mode="runtime",
        source_format="llvm-cov-json",
        repo_root=str(repo_root) if repo_root else None,
        warnings=tuple(warnings),
    )


def parse_tarpaulin_json(
    path_or_data: Path | str | Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Parse ``cargo-tarpaulin --out Json`` (or Tarpaulin Coveralls JSON)."""
    payload = _load_json_input(path_or_data)

    # Auto-delegate if caller passed Coveralls JSON produced by `cargo tarpaulin --out Coveralls`.
    if "source_files" in payload and "files" not in payload:
        return parse_coveralls_json(
            payload,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
            exclude_external=exclude_external,
        )

    raw_files = payload.get("files")
    if not isinstance(raw_files, list):
        raise ValueError("Invalid cargo-tarpaulin JSON: missing 'files' array")

    file_records: list[FileCoverage] = []
    for entry in raw_files:
        if not isinstance(entry, Mapping):
            continue
        raw_path_field = entry.get("path")
        if isinstance(raw_path_field, list):
            if not all(isinstance(p, str) for p in raw_path_field):
                continue
            raw_filename = _join_tarpaulin_path_components(raw_path_field)
        elif isinstance(raw_path_field, str):
            raw_filename = raw_path_field
        else:
            continue

        if not raw_filename or (exclude_external and is_external_rust_path(raw_filename)):
            continue

        norm_filename = normalize_coverage_path(
            raw_filename,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
        )

        line_hits: dict[int, int] = {}
        traces = entry.get("traces")
        if isinstance(traces, list):
            for trace in traces:
                if not isinstance(trace, Mapping):
                    continue
                line_no = _strict_int(
                    trace.get("line"),
                    field="tarpaulin.trace.line",
                    min_value=1,
                    max_value=MAX_LINE_NUMBER,
                )
                stats = trace.get("stats")
                hits = 0
                if isinstance(stats, Mapping):
                    if "Line" in stats:
                        hits = _strict_int(
                            stats["Line"], field="tarpaulin.trace.stats.Line", min_value=0
                        )
                    elif isinstance(stats.get("Condition"), list):
                        hits = 0
                        for cond in stats["Condition"]:
                            if isinstance(cond, Mapping):
                                th = _strict_int(
                                    cond.get("true_hits", 0),
                                    field="tarpaulin.condition.true_hits",
                                    min_value=0,
                                )
                                fh = _strict_int(
                                    cond.get("false_hits", 0),
                                    field="tarpaulin.condition.false_hits",
                                    min_value=0,
                                )
                                hits += th + fh
                elif stats is not None:
                    hits = _strict_int(stats, field="tarpaulin.trace.stats", min_value=0)
                # Multiple traces can map to the same line; keep max hits (same as tarpaulin).
                prev = line_hits.get(line_no)
                line_hits[line_no] = hits if prev is None else max(prev, hits)

        # Fallback if a minimal tarpaulin JSON only provides `covered` / `coverable` counts.
        if line_hits:
            lines_metric = MetricSummary(
                count=len(line_hits),
                covered=sum(1 for c in line_hits.values() if c > 0),
            )
        else:
            lines_metric = MetricSummary(
                count=_strict_int(
                    entry.get("coverable", 0), field="tarpaulin.coverable", min_value=0
                ),
                covered=_strict_int(
                    entry.get("covered", 0), field="tarpaulin.covered", min_value=0
                ),
            )

        summary = CoverageSummary(lines=lines_metric)
        file_records.append(
            FileCoverage(
                filename=norm_filename,
                status="measured",
                line_hits=line_hits,
                summary=summary,
            )
        )

    file_records.sort(key=lambda f: f.filename)
    return CoverageReport(
        files=tuple(file_records),
        summary=aggregate_summaries(f.summary for f in file_records),
        mode="runtime",
        source_format="tarpaulin-json",
        repo_root=str(repo_root) if repo_root else None,
    )


def parse_coveralls_json(
    path_or_data: Path | str | Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Parse Coveralls JSON (used by ``cargo tarpaulin --out Coveralls``, e.g. ``clap``)."""
    payload = _load_json_input(path_or_data)
    source_files = payload.get("source_files")
    if not isinstance(source_files, list):
        raise ValueError("Invalid Coveralls JSON: missing 'source_files' array")

    file_records: list[FileCoverage] = []
    for entry in source_files:
        if not isinstance(entry, Mapping):
            continue
        raw_filename = entry.get("name")
        if not isinstance(raw_filename, str) or not raw_filename:
            continue
        if exclude_external and is_external_rust_path(raw_filename):
            continue
        norm_filename = normalize_coverage_path(
            raw_filename,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
        )

        coverage_arr = entry.get("coverage")
        line_hits: dict[int, int] = {}
        if isinstance(coverage_arr, list):
            for idx, val in enumerate(coverage_arr, start=1):
                if val is None:
                    continue
                line_hits[idx] = _strict_int(val, field="coveralls.coverage", min_value=0)

        # Coveralls optional `branches`: flat 4-tuples [line, block, branch_no, hits].
        branches_arr = entry.get("branches")
        branches_list: list[BranchCoverage] = []
        if isinstance(branches_arr, list) and len(branches_arr) >= 4:
            # Group pairs by (line, block)
            grouped_br: dict[tuple[int, int], list[int]] = defaultdict(list)
            for i in range(0, len(branches_arr) - 3, 4):
                br_line = _strict_int(
                    branches_arr[i],
                    field="coveralls.branch.line",
                    min_value=1,
                    max_value=MAX_LINE_NUMBER,
                )
                br_block = _strict_int(
                    branches_arr[i + 1], field="coveralls.branch.block", min_value=0
                )
                br_hits = _strict_int(
                    branches_arr[i + 3], field="coveralls.branch.hits", min_value=0
                )
                grouped_br[(br_line, br_block)].append(br_hits)
            for (br_line, _), hits_pair in sorted(grouped_br.items()):
                true_c = hits_pair[0] if len(hits_pair) >= 1 else 0
                false_c = hits_pair[1] if len(hits_pair) >= 2 else 0
                branches_list.append(
                    BranchCoverage(
                        line_start=br_line,
                        col_start=1,
                        line_end=br_line,
                        col_end=1,
                        true_count=true_c,
                        false_count=false_c,
                    )
                )

        lines_metric = MetricSummary(
            count=len(line_hits),
            covered=sum(1 for c in line_hits.values() if c > 0),
        )
        branches_metric = MetricSummary(
            count=sum(b.total_outcomes for b in branches_list),
            covered=sum(b.covered_outcomes for b in branches_list),
        )
        summary = CoverageSummary(lines=lines_metric, branches=branches_metric)
        file_records.append(
            FileCoverage(
                filename=norm_filename,
                status="measured",
                line_hits=line_hits,
                summary=summary,
                branches=tuple(branches_list),
            )
        )

    file_records.sort(key=lambda f: f.filename)
    return CoverageReport(
        files=tuple(file_records),
        summary=aggregate_summaries(f.summary for f in file_records),
        mode="runtime",
        source_format="coveralls-json",
        repo_root=str(repo_root) if repo_root else None,
    )


def parse_codecov_json(
    path_or_data: Path | str | Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Parse Codecov JSON report format (used by ``cargo-llvm-cov`` -> Codecov, e.g. ``datafusion``)."""
    payload = _load_json_input(path_or_data)
    cov_map = payload.get("coverage")
    if not isinstance(cov_map, Mapping):
        raise ValueError("Invalid Codecov JSON: missing 'coverage' object")

    file_records: list[FileCoverage] = []
    for raw_filename, lines_obj in cov_map.items():
        if not isinstance(raw_filename, str) or not raw_filename:
            continue
        if exclude_external and is_external_rust_path(raw_filename):
            continue
        if not isinstance(lines_obj, Mapping):
            continue
        norm_filename = normalize_coverage_path(
            raw_filename,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
        )

        line_hits: dict[int, int] = {}
        br_total = 0
        br_covered = 0

        for line_key, val in lines_obj.items():
            try:
                line_no = int(line_key)
            except (TypeError, ValueError):
                continue
            if line_no <= 0 or line_no > MAX_LINE_NUMBER:
                raise ValueError(f"Invalid Codecov line number: {line_no}")
            if val is None:
                continue
            if type(val) is int:
                if val < 0:
                    raise ValueError(f"Negative Codecov hit count on line {line_no}: {val}")
                line_hits[line_no] = val
            elif isinstance(val, str) and "/" in val:
                # Partial branch string e.g. "1/2"
                parts = val.split("/", 1)
                try:
                    cov_b = int(parts[0])
                    tot_b = int(parts[1])
                except ValueError:
                    continue
                if cov_b < 0 or tot_b < 0:
                    raise ValueError(f"Negative Codecov branch count on line {line_no}: {val!r}")
                br_covered += cov_b
                br_total += tot_b
                line_hits[line_no] = 1 if cov_b > 0 else 0
            else:
                raise ValueError(
                    f"Unsupported Codecov coverage value on line {line_no}: {val!r}"
                )

        lines_metric = MetricSummary(
            count=len(line_hits),
            covered=sum(1 for c in line_hits.values() if c > 0),
        )
        branches_metric = MetricSummary(count=br_total, covered=br_covered)
        summary = CoverageSummary(lines=lines_metric, branches=branches_metric)
        file_records.append(
            FileCoverage(
                filename=norm_filename,
                status="measured",
                line_hits=line_hits,
                summary=summary,
            )
        )

    file_records.sort(key=lambda f: f.filename)
    return CoverageReport(
        files=tuple(file_records),
        summary=aggregate_summaries(f.summary for f in file_records),
        mode="runtime",
        source_format="codecov-json",
        repo_root=str(repo_root) if repo_root else None,
    )


def parse_lcov(
    path_or_text: Path | str,
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Parse LCOV ``lcov.info`` output (including ``cargo llvm-cov --lcov``)."""
    text = _load_text_input(path_or_text)
    file_records: list[FileCoverage] = []

    cur_sf: str | None = None
    line_hits: dict[int, int] = {}
    fn_lines: dict[str, int] = {}
    fn_hits: dict[str, int] = {}
    br_entries: list[tuple[int, int, str, int]] = []
    lf_decl: int | None = None
    lh_decl: int | None = None
    fnf_decl: int | None = None
    fnh_decl: int | None = None
    brf_decl: int | None = None
    brh_decl: int | None = None

    def _flush() -> None:
        nonlocal cur_sf, line_hits, fn_lines, fn_hits, br_entries
        nonlocal lf_decl, lh_decl, fnf_decl, fnh_decl, brf_decl, brh_decl
        if cur_sf is None:
            return
        if not (exclude_external and is_external_rust_path(cur_sf)):
            norm_filename = normalize_coverage_path(
                cur_sf,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
            )
            if line_hits:
                lines_metric = MetricSummary(
                    count=len(line_hits),
                    covered=sum(1 for c in line_hits.values() if c > 0),
                )
            elif lf_decl is not None:
                lines_metric = MetricSummary(count=lf_decl, covered=lh_decl or 0)
            else:
                lines_metric = MetricSummary()

            all_fn_names = sorted(set(fn_lines.keys()) | set(fn_hits.keys()))
            functions = tuple(
                FunctionCoverage(
                    name=name,
                    filename=norm_filename,
                    start_line=fn_lines.get(name, 0),
                    count=fn_hits.get(name, 0),
                    instantiations=1,
                    covered_instantiations=1 if fn_hits.get(name, 0) > 0 else 0,
                )
                for name in all_fn_names
            )
            if functions:
                fn_metric, inst_metric = summarize_functions(functions)
            elif fnf_decl is not None:
                fn_metric = MetricSummary(count=fnf_decl, covered=fnh_decl or 0)
                inst_metric = fn_metric
            else:
                fn_metric = MetricSummary()
                inst_metric = MetricSummary()

            if br_entries:
                br_total = len(br_entries)
                br_cov = sum(1 for _, _, _, taken in br_entries if taken > 0)
                branches_metric = MetricSummary(count=br_total, covered=br_cov)
            elif brf_decl is not None:
                branches_metric = MetricSummary(count=brf_decl, covered=brh_decl or 0)
            else:
                branches_metric = MetricSummary()

            summary = CoverageSummary(
                lines=lines_metric,
                functions=fn_metric,
                instantiations=inst_metric,
                branches=branches_metric,
            )
            file_records.append(
                FileCoverage(
                    filename=norm_filename,
                    status="measured",
                    line_hits=dict(line_hits),
                    summary=summary,
                    functions=functions,
                )
            )
        cur_sf = None
        line_hits = {}
        fn_lines = {}
        fn_hits = {}
        br_entries = []
        lf_decl = lh_decl = fnf_decl = fnh_decl = brf_decl = brh_decl = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "end_of_record":
            _flush()
            continue
        if line.startswith("SF:"):
            if cur_sf is not None:
                _flush()
            cur_sf = line[3:].strip()
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                try:
                    ln = int(parts[0])
                    hits = int(parts[1])
                except ValueError:
                    continue
                line_hits[ln] = line_hits.get(ln, 0) + hits
        elif line.startswith("FN:"):
            parts = line[3:].split(",", 1)
            if len(parts) == 2:
                try:
                    ln = int(parts[0])
                except ValueError:
                    ln = 0
                fn_lines[parts[1]] = ln
        elif line.startswith("FNDA:"):
            parts = line[5:].split(",", 1)
            if len(parts) == 2:
                try:
                    hits = int(parts[0])
                except ValueError:
                    continue
                fn_hits[parts[1]] = fn_hits.get(parts[1], 0) + hits
        elif line.startswith("BRDA:"):
            parts = line[5:].split(",")
            if len(parts) >= 4:
                try:
                    ln = int(parts[0])
                    blk = int(parts[1])
                    taken = 0 if parts[3] == "-" else int(parts[3])
                except ValueError:
                    continue
                br_entries.append((ln, blk, parts[2], taken))
        elif line.startswith("LF:"):
            with contextlib.suppress(ValueError):
                lf_decl = int(line[3:])
        elif line.startswith("LH:"):
            with contextlib.suppress(ValueError):
                lh_decl = int(line[3:])
        elif line.startswith("FNF:"):
            with contextlib.suppress(ValueError):
                fnf_decl = int(line[4:])
        elif line.startswith("FNH:"):
            with contextlib.suppress(ValueError):
                fnh_decl = int(line[4:])
        elif line.startswith("BRF:"):
            with contextlib.suppress(ValueError):
                brf_decl = int(line[4:])
        elif line.startswith("BRH:"):
            with contextlib.suppress(ValueError):
                brh_decl = int(line[4:])

    if cur_sf is not None:
        _flush()

    if len({f.filename for f in file_records}) != len(file_records):
        from py_llvm_cov.merger import merge_reports

        sub = [
            CoverageReport(files=(f,), summary=f.summary, source_format="lcov")
            for f in file_records
        ]
        merged = merge_reports(sub)
        return CoverageReport(
            files=merged.files,
            summary=merged.summary,
            mode="runtime",
            source_format="lcov",
            repo_root=str(repo_root) if repo_root else None,
        )

    file_records.sort(key=lambda f: f.filename)
    return CoverageReport(
        files=tuple(file_records),
        summary=aggregate_summaries(f.summary for f in file_records),
        mode="runtime",
        source_format="lcov",
        repo_root=str(repo_root) if repo_root else None,
    )


def parse_cobertura(
    path_or_text: Path | str,
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
    allow_cobertura_dtd: bool = True,
) -> CoverageReport:
    """Parse Cobertura XML coverage reports (including ``cargo llvm-cov --cobertura``)."""
    text = _load_text_input(path_or_text)
    root = parse_xml_safe(text, allow_cobertura_dtd=allow_cobertura_dtd)

    sources: list[str] = []
    for src_el in root.findall("./sources/source"):
        if src_el.text and src_el.text.strip():
            sources.append(src_el.text.strip().rstrip("/"))

    merged_lines: dict[str, dict[int, int]] = defaultdict(dict)
    merged_funcs: dict[str, dict[tuple[str, int], int]] = defaultdict(dict)
    merged_br: dict[str, list[tuple[int, int]]] = defaultdict(list)

    for cls in root.findall(".//class"):
        raw_filename = cls.attrib.get("filename", "").strip()
        if not raw_filename:
            continue
        candidate_path = raw_filename
        if sources and not raw_filename.startswith("/"):
            # Try joining with source root if repo_root doesn't directly contain raw_filename.
            joined = f"{sources[0]}/{raw_filename}"
            if repo_root is not None and not (repo_root / raw_filename).exists():
                candidate_path = joined
        if exclude_external and is_external_rust_path(candidate_path):
            continue
        norm_filename = normalize_coverage_path(
            candidate_path,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
        )

        file_lines = merged_lines[norm_filename]
        for line_el in cls.findall("./lines/line"):
            try:
                ln = int(line_el.attrib["number"])
                hits = int(line_el.attrib.get("hits", "0"))
            except (KeyError, ValueError):
                continue
            file_lines[ln] = max(file_lines.get(ln, 0), hits)
            cond_cov = line_el.attrib.get("condition-coverage", "")
            if "(" in cond_cov and "/" in cond_cov and ")" in cond_cov:
                inner = cond_cov[cond_cov.find("(") + 1 : cond_cov.find(")")]
                parts = inner.split("/", 1)
                with contextlib.suppress(ValueError):
                    merged_br[norm_filename].append((int(parts[0]), int(parts[1])))

        for method_el in cls.findall("./methods/method"):
            m_name = method_el.attrib.get("name", "").strip()
            if not m_name:
                continue
            m_lines = method_el.findall("./lines/line")
            start_ln = 0
            hits = 0
            if m_lines:
                try:
                    start_ln = int(m_lines[0].attrib.get("number", "0"))
                    hits = max(int(le.attrib.get("hits", "0")) for le in m_lines)
                except ValueError:
                    pass
            elif method_el.attrib.get("line-rate"):
                try:
                    hits = 1 if float(method_el.attrib["line-rate"]) > 0 else 0
                except ValueError:
                    hits = 0
            prev_h = merged_funcs[norm_filename].get((m_name, start_ln), 0)
            merged_funcs[norm_filename][(m_name, start_ln)] = max(prev_h, hits)

    file_records: list[FileCoverage] = []
    for norm_filename in sorted(merged_lines.keys()):
        line_hits = merged_lines[norm_filename]
        lines_metric = MetricSummary(
            count=len(line_hits),
            covered=sum(1 for c in line_hits.values() if c > 0),
        )
        fn_map = merged_funcs.get(norm_filename, {})
        functions = tuple(
            FunctionCoverage(
                name=name,
                filename=norm_filename,
                start_line=start_ln,
                count=hits,
                instantiations=1,
                covered_instantiations=1 if hits > 0 else 0,
            )
            for (name, start_ln), hits in sorted(fn_map.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        )
        fn_metric, inst_metric = summarize_functions(functions)
        br_pairs = merged_br.get(norm_filename, [])
        branches_metric = MetricSummary(
            count=sum(t for _, t in br_pairs),
            covered=sum(c for c, _ in br_pairs),
        )
        summary = CoverageSummary(
            lines=lines_metric,
            functions=fn_metric,
            instantiations=inst_metric,
            branches=branches_metric,
        )
        file_records.append(
            FileCoverage(
                filename=norm_filename,
                status="measured",
                line_hits=dict(line_hits),
                summary=summary,
                functions=functions,
            )
        )

    return CoverageReport(
        files=tuple(file_records),
        summary=aggregate_summaries(f.summary for f in file_records),
        mode="runtime",
        source_format="cobertura-xml",
        repo_root=str(repo_root) if repo_root else None,
    )


def parse_coverage_artifact(
    path: Path | str,
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
    exclude_external: bool = True,
) -> CoverageReport:
    """Auto-detect and parse any supported coverage artifact file."""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    stripped = text.lstrip()

    if stripped.startswith("<"):
        return parse_cobertura(
            text,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
            exclude_external=exclude_external,
        )

    if stripped.startswith("{"):
        data = json.loads(text, parse_constant=_reject_json_constant)
        if not isinstance(data, dict):
            raise ValueError(f"Unsupported JSON coverage artifact: {p}")
        if "data" in data and (
            data.get("type") == "llvm.coverage.json.export"
            or (isinstance(data["data"], list) and data["data"] and "files" in data["data"][0])
        ):
            return parse_llvm_cov_json(
                data,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
                exclude_external=exclude_external,
            )
        if "source_files" in data:
            return parse_coveralls_json(
                data,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
                exclude_external=exclude_external,
            )
        if "coverage" in data and isinstance(data["coverage"], dict):
            return parse_codecov_json(
                data,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
                exclude_external=exclude_external,
            )
        if "files" in data and isinstance(data["files"], list):
            return parse_tarpaulin_json(
                data,
                repo_root=repo_root,
                known_repo_files=known_repo_files,
                exclude_external=exclude_external,
            )
        raise ValueError(f"Unrecognized JSON coverage schema in {p}")

    # LCOV text format (TN:, SF:, DA:, end_of_record)
    if "SF:" in text or "end_of_record" in text:
        return parse_lcov(
            text,
            repo_root=repo_root,
            known_repo_files=known_repo_files,
            exclude_external=exclude_external,
        )

    raise ValueError(f"Unable to detect coverage artifact format for {p}")
