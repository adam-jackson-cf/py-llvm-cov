"""Immutable data models for ``py-llvm-cov`` coverage and Rust workspace analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

CoverageMode = Literal["runtime", "static_reachability", "hybrid"]
FileMeasurementStatus = Literal["measured", "unmeasured", "non_executable"]
FileRole = Literal[
    "production",
    "test",
    "trybuild_ui",
    "benchmark",
    "example",
    "fixture_or_corpus",
    "slt_harness",
    "build_script",
    "non_rust",
]
ReachabilityKind = Literal[
    "inline_cfg_test",
    "doctest",
    "direct_import",
    "crate_facade",
    "fixture_or_slt_harness",
    "unreached",
]


@dataclass(frozen=True)
class CoverageSegment:
    """Single LLVM ``CoverageMapping`` segment entry.

    Matches LLVM export JSON ``[line, col, count, hasCount, isRegionEntry, isGapRegion]``.
    """

    line: int
    col: int
    count: int
    has_count: bool
    is_region_entry: bool
    is_gap_region: bool = False


@dataclass(frozen=True)
class MetricSummary:
    """Count/covered/notcovered/percent summary matching LLVM ``llvm-cov`` metrics."""

    count: int = 0
    covered: int = 0

    @property
    def notcovered(self) -> int:
        return max(0, self.count - self.covered)

    @property
    def percent(self) -> float | None:
        if self.count <= 0:
            return None
        return (self.covered / self.count) * 100.0

    def to_llvm_dict(self) -> dict[str, int | float]:
        pct = 0.0 if self.count <= 0 else (self.covered / self.count) * 100.0
        return {
            "count": self.count,
            "covered": self.covered,
            "notcovered": self.notcovered,
            "percent": pct,
        }


@dataclass(frozen=True)
class CoverageSummary:
    """Aggregated LLVM coverage summary metrics."""

    lines: MetricSummary = field(default_factory=MetricSummary)
    regions: MetricSummary = field(default_factory=MetricSummary)
    functions: MetricSummary = field(default_factory=MetricSummary)
    instantiations: MetricSummary = field(default_factory=MetricSummary)
    branches: MetricSummary = field(default_factory=MetricSummary)

    def to_llvm_dict(self) -> dict[str, dict[str, int | float]]:
        return {
            "lines": self.lines.to_llvm_dict(),
            "regions": self.regions.to_llvm_dict(),
            "functions": self.functions.to_llvm_dict(),
            "instantiations": self.instantiations.to_llvm_dict(),
            "branches": self.branches.to_llvm_dict(),
        }


@dataclass(frozen=True)
class FunctionCoverage:
    """Per-function (or instantiation-merged) execution record."""

    name: str
    filename: str
    start_line: int
    start_col: int = 1
    end_line: int = 0
    end_col: int = 0
    count: int = 0
    instantiations: int = 1
    covered_instantiations: int = 0

    @property
    def covered(self) -> bool:
        return self.count > 0


@dataclass(frozen=True)
class BranchCoverage:
    """Single LLVM branch region with true/false execution counts."""

    line_start: int
    col_start: int
    line_end: int
    col_end: int
    true_count: int
    false_count: int
    kind: int = 4

    @property
    def total_outcomes(self) -> int:
        return 2

    @property
    def covered_outcomes(self) -> int:
        return int(self.true_count > 0) + int(self.false_count > 0)


@dataclass(frozen=True)
class InlineTestBlock:
    """Detected inline test item or module inside a Rust source file."""

    kind: Literal["cfg_test", "cfg_compound_test", "test_attr", "external_mod_test"]
    attribute: str
    start_line: int
    end_line: int
    module_name: str | None = None
    external_path: str | None = None


@dataclass(frozen=True)
class DocTestBlock:
    """Detected fenced Rust doc-test block inside ``///``, ``//!``, ``/**``, or ``/*!``."""

    start_line: int
    end_line: int
    info_string: str
    runnable: bool
    reason: str = "runnable"


@dataclass(frozen=True)
class UseStatement:
    """Expanded Rust ``use`` or ``pub use`` path."""

    path: str
    is_pub: bool
    visibility: str
    line: int
    alias: str | None = None
    is_glob: bool = False


@dataclass(frozen=True)
class ModDeclaration:
    """Rust ``mod foo;`` external submodule declaration."""

    name: str
    is_pub: bool
    is_cfg_test: bool
    line: int
    explicit_path: str | None = None


@dataclass(frozen=True)
class RustFileAnalysis:
    """Lexical analysis summary for a single Rust source file."""

    path: str
    total_lines: int
    non_blank_lines: int
    production_code_lines: int
    inline_test_lines: int
    inline_test_blocks: tuple[InlineTestBlock, ...] = ()
    external_test_mods: tuple[ModDeclaration, ...] = ()
    mod_declarations: tuple[ModDeclaration, ...] = ()
    doc_tests: tuple[DocTestBlock, ...] = ()
    uses: tuple[UseStatement, ...] = ()
    test_attr_count: int = 0
    macro_harnesses: tuple[str, ...] = ()

    @property
    def has_inline_tests(self) -> bool:
        return bool(self.inline_test_blocks or self.external_test_mods or self.test_attr_count > 0)

    @property
    def runnable_doctest_count(self) -> int:
        return sum(1 for d in self.doc_tests if d.runnable)


@dataclass(frozen=True)
class ReachabilityEvidence:
    """Categorical static reachability evidence (never fabricated into a percentage)."""

    primary: ReachabilityKind
    signals: tuple[ReachabilityKind, ...] = ()
    linked_tests: tuple[str, ...] = ()
    doctest_count: int = 0
    inline_test_count: int = 0
    harness_kinds: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class RustTestLink:
    """Static test-to-production reachability link emitted by ``compute_rust_reachability``."""

    production_path: str
    test_path: str
    confidence: Literal["high", "medium"] = "high"
    reason: str = "import_match"


@dataclass(frozen=True)
class FileCoverage:
    """Normalized per-file coverage & Rust static-reachability record."""

    filename: str
    status: FileMeasurementStatus = "measured"
    role: FileRole = "production"
    crate_name: str | None = None
    line_hits: dict[int, int] = field(default_factory=dict)
    summary: CoverageSummary = field(default_factory=CoverageSummary)
    functions: tuple[FunctionCoverage, ...] = ()
    branches: tuple[BranchCoverage, ...] = ()
    segments: tuple[CoverageSegment, ...] = ()
    reachability: ReachabilityEvidence | None = None
    rust_analysis: RustFileAnalysis | None = None
    classification_reason: str = ""

    @property
    def lines_total(self) -> int:
        return self.summary.lines.count

    @property
    def lines_covered(self) -> int:
        return self.summary.lines.covered

    @property
    def lines_missed(self) -> int:
        return self.summary.lines.notcovered

    @property
    def coverage_pct(self) -> float | None:
        if self.status != "measured":
            return None
        return self.summary.lines.percent


@dataclass(frozen=True)
class CargoTarget:
    """Single Cargo target (lib, bin, test, bench, example)."""

    kind: Literal["lib", "bin", "test", "bench", "example"]
    name: str
    path: str


@dataclass(frozen=True)
class CargoCrate:
    """Parsed Cargo crate manifest inside a workspace or standalone package."""

    name: str
    lib_name: str
    manifest_path: str
    root_dir: str
    lib_path: str | None = None
    targets: tuple[CargoTarget, ...] = ()
    dependencies: tuple[str, ...] = ()
    dev_dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class CargoWorkspace:
    """Parsed Cargo workspace and all member crates."""

    root: str
    is_workspace: bool
    crates: tuple[CargoCrate, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParadigmInventory:
    """Counts of Rust ecosystem testing paradigms and denominator-hygiene exclusions."""

    inline_cfg_test_files: int = 0
    cfg_compound_test_files: int = 0
    external_test_mod_files: int = 0
    doctest_files: int = 0
    runnable_doctests: int = 0
    trybuild_ui_files: int = 0
    benchmark_files: int = 0
    example_files: int = 0
    fixture_or_corpus_files: int = 0
    slt_files: int = 0
    insta_snapshot_files: int = 0
    mdtest_files: int = 0
    rgtest_files: int = 0
    test_case_files: int = 0


@dataclass(frozen=True)
class CoverageReport:
    """Top-level normalized coverage and Rust repository analysis report."""

    files: tuple[FileCoverage, ...]
    summary: CoverageSummary
    mode: CoverageMode = "runtime"
    source_format: str = "llvm-cov-json"
    repo_root: str | None = None
    workspace: CargoWorkspace | None = None
    paradigms: ParadigmInventory | None = None
    warnings: tuple[str, ...] = ()

    @property
    def overall_coverage_pct(self) -> float | None:
        if self.mode == "static_reachability":
            return None
        return self.summary.lines.percent

    def by_filename(self) -> dict[str, FileCoverage]:
        return {f.filename: f for f in self.files}
