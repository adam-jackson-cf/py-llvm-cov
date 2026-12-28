"""Zero-dependency pure-Python 3.12+ port of ``cargo-llvm-cov`` and ``cargo-tarpaulin``."""

from __future__ import annotations

from py_llvm_cov.analyzer import analyze_repository, discover_coverage_artifacts
from py_llvm_cov.formatter import format_llvm_cov_report, to_enaible_json, to_lcov
from py_llvm_cov.llvm_segments import ExpandedFileStats, expand_llvm_segments
from py_llvm_cov.merger import merge_reports
from py_llvm_cov.models import (
    BranchCoverage,
    CargoCrate,
    CargoTarget,
    CargoWorkspace,
    CoverageMode,
    CoverageReport,
    CoverageSegment,
    CoverageSummary,
    DocTestBlock,
    FileCoverage,
    FileMeasurementStatus,
    FileRole,
    FunctionCoverage,
    InlineTestBlock,
    MetricSummary,
    ModDeclaration,
    ParadigmInventory,
    ReachabilityEvidence,
    ReachabilityKind,
    RustFileAnalysis,
    UseStatement,
)
from py_llvm_cov.parsers import (
    parse_cobertura,
    parse_codecov_json,
    parse_coverage_artifact,
    parse_coveralls_json,
    parse_lcov,
    parse_llvm_cov_json,
    parse_tarpaulin_json,
)
from py_llvm_cov.paths import is_external_rust_path, normalize_coverage_path
from py_llvm_cov.rust_lexer import RustToken, analyze_rust_source, tokenize_rust
from py_llvm_cov.workspace import RepoStaticAnalysis, analyze_rust_workspace, load_cargo_workspace
from py_llvm_cov.xml_safety import parse_xml_safe

__version__ = "0.1.2"

__all__ = [
    "BranchCoverage",
    "CargoCrate",
    "CargoTarget",
    "CargoWorkspace",
    "CoverageMode",
    "CoverageReport",
    "CoverageSegment",
    "CoverageSummary",
    "DocTestBlock",
    "ExpandedFileStats",
    "FileCoverage",
    "FileMeasurementStatus",
    "FileRole",
    "FunctionCoverage",
    "InlineTestBlock",
    "MetricSummary",
    "ModDeclaration",
    "ParadigmInventory",
    "ReachabilityEvidence",
    "ReachabilityKind",
    "RepoStaticAnalysis",
    "RustFileAnalysis",
    "RustToken",
    "UseStatement",
    "__version__",
    "analyze_repository",
    "analyze_rust_source",
    "analyze_rust_workspace",
    "discover_coverage_artifacts",
    "expand_llvm_segments",
    "format_llvm_cov_report",
    "is_external_rust_path",
    "load_cargo_workspace",
    "merge_reports",
    "normalize_coverage_path",
    "parse_cobertura",
    "parse_codecov_json",
    "parse_coverage_artifact",
    "parse_coveralls_json",
    "parse_lcov",
    "parse_llvm_cov_json",
    "parse_tarpaulin_json",
    "parse_xml_safe",
    "to_enaible_json",
    "to_lcov",
    "tokenize_rust",
]
